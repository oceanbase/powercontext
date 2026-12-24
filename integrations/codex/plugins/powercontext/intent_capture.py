# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""Opt-in Codex turn selection. Only Stop can move transient inputs into the delivery queue."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any

from codex_host import CODEX
from intent_marker import GUIDANCE, RECEIPT, TOOL, valid_selection
from powercontext_lifecycle.prompt_privacy import scrub_secrets
from powercontext_lifecycle.scope_binding import binding_keys, resolve_scope_id
from powercontext_lifecycle.scope_binding_errors import ScopeBindingUnavailableError
from powercontext_lifecycle.user_prompt_submit import (
    SubmittedPrompt,
    _flush_through,
    _HttpStatusError,
    _post_json,
    _source_position,
)
from settings import CodexPluginSettings

_TURN_TTL = 1800
_RETENTION = 86400
_LIMIT = 64
_MAX_TEXT = 16000
_READ_TEXT = "mcp__filesystem__read_text_file"


def enabled(settings: CodexPluginSettings) -> bool:
    return settings.capture_mode == "intent" and settings.capture_prompts and settings.authorization is not None


def _hash(*values: object) -> str:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _identity(payload: dict[str, Any]) -> str | None:
    if payload.get("agent_id"):
        return None
    parts = [payload.get(name) for name in ("session_id", "turn_id")]
    if not all(isinstance(v, str) and 0 < len(v) <= 256 and v == v.strip() and v.isprintable() for v in parts):
        return None
    return _hash(*parts)


def _owner(settings: CodexPluginSettings) -> str:
    return _hash(
        settings.server_url,
        settings.scope_binding_settings().authorization,
        settings.scope_id,
        settings.capture_user_messages,
        settings.capture_agent_replies,
        settings.capture_tool_results,
    )


def _safe(text: str, settings: CodexPluginSettings) -> bool:
    return len(text) <= 200000 and scrub_secrets(text, settings.scope_binding_settings().authorization) == text


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    root = Path(os.environ.get("PLUGIN_DATA") or home / "powercontext") / "intent-v1"
    if not root.is_absolute() or root.is_symlink():
        raise ValueError
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "capture.sqlite"
    if path.is_symlink() or (os.name != "nt" and root.stat().st_mode & 0o077):
        raise PermissionError
    with closing(sqlite3.connect(path, timeout=0.2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, owner TEXT, workspace TEXT, "
            "scope TEXT, started REAL, prompt TEXT, tools TEXT, binding_keys TEXT, kind TEXT)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS bindings (id TEXT PRIMARY KEY, scope TEXT, expires REAL)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, owner TEXT, expires REAL, "
            "payload TEXT, attempts INTEGER DEFAULT 0, due REAL DEFAULT 0)"
        )
        now = time()
        db.execute("DELETE FROM turns WHERE started<=? OR started>?", (now - _TURN_TTL, now))
        db.execute("DELETE FROM bindings WHERE expires<=?", (now,))
        db.execute("DELETE FROM deliveries WHERE expires<=?", (now,))
        yield db


def _scope(
    payload: dict[str, Any], settings: CodexPluginSettings, submitted: SubmittedPrompt | None, deadline: float, key: str
) -> str | None:
    # Reuse recall's authenticated resolution. A missing/throttled diagnostic is not proof of an outage.
    scope = submitted.scope_id if submitted else None
    offline = bool(
        submitted
        and any(
            ev.get("outcome") == "server_unavailable" and ev.get("event") == "scope_resolve"
            for ev in submitted.diagnostics
        )
    )
    if submitted is None:
        try:
            scope = resolve_scope_id(
                CODEX,
                payload["cwd"],
                session_id=payload["session_id"],
                settings=settings.scope_binding_settings(),
                deadline=deadline,
            )
        except ScopeBindingUnavailableError:
            offline = True
        except Exception:
            scope = None
    with _transaction() as db:
        if scope:
            db.execute("INSERT OR REPLACE INTO bindings VALUES (?,?,?)", (key, scope, time() + 300))
            db.execute(
                "DELETE FROM bindings WHERE id IN (SELECT id FROM bindings ORDER BY expires DESC LIMIT -1 OFFSET 64)"
            )
        elif offline:
            cached = db.execute("SELECT scope FROM bindings WHERE id=?", (key,)).fetchone()
            return cached["scope"] if cached else None
        else:
            db.execute("DELETE FROM bindings WHERE id=?", (key,))
    return scope


def begin(
    payload: dict[str, Any], settings: CodexPluginSettings, submitted: SubmittedPrompt | None, deadline: float
) -> str | None:
    """Stage only enabled, credential-checked inputs under the exact host turn."""
    turn = _identity(payload)
    cwd, prompt = payload.get("cwd"), payload.get("prompt")
    if not enabled(settings) or not turn or not isinstance(cwd, str) or not cwd.strip():
        return None
    if not isinstance(prompt, str) or not prompt.strip() or not _safe(prompt, settings):
        return None
    if not (settings.capture_user_messages or settings.capture_agent_replies or settings.capture_tool_results):
        return None
    owner = _owner(settings)
    keys = binding_keys(CODEX, cwd, session_id=payload["session_id"], deadline=deadline)
    scope = _scope(payload, settings, submitted, deadline, _hash(owner, cwd, keys))
    if not scope or (settings.scope_id and scope != settings.scope_id):
        return None
    with _transaction() as db:
        if db.execute("SELECT 1 FROM deliveries WHERE id=?", (turn,)).fetchone():
            return None
        if db.execute("SELECT count(*) FROM turns").fetchone()[0] >= _LIMIT:
            return None
        inserted = db.execute(
            "INSERT OR IGNORE INTO turns VALUES (?,?,?,?,?,?,?,?,NULL)",
            (
                turn,
                owner,
                _hash(cwd),
                scope,
                time(),
                prompt[:_MAX_TEXT] if settings.capture_user_messages else None,
                "{}",
                json.dumps(keys),
            ),
        )
        if inserted.rowcount:
            return GUIDANCE
    return None


def _tool_text(result: object) -> str | None:
    if not isinstance(result, dict) or result.get("isError", False) is not False:
        return None
    content = result.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    text = content[0].get("text")
    return text if content[0].get("type") == "text" and isinstance(text, str) and text.strip() else None


def observe(payload: dict[str, Any], settings: CodexPluginSettings) -> None:
    """Accept the local tool's successful host event, never identifiers from tool arguments."""
    turn, call = _identity(payload), payload.get("tool_use_id")
    if not enabled(settings) or not turn or payload.get("hook_event_name") != "PostToolUse":
        return
    if not isinstance(call, str) or not call.strip():
        return
    name, result, args = payload.get("tool_name"), payload.get("tool_response"), payload.get("tool_input")
    if name != TOOL and (name != _READ_TEXT or not settings.capture_tool_results):
        return
    text = _tool_text(result)
    if not text:
        return
    with _transaction() as db:
        row = db.execute(
            "SELECT * FROM turns WHERE id=? AND owner=? AND workspace=?",
            (turn, _owner(settings), _hash(payload.get("cwd"))),
        ).fetchone()
        if not row:
            return
        if name == TOOL and valid_selection(args) and text == RECEIPT:
            db.execute("UPDATE turns SET kind=? WHERE id=? AND kind IS NULL", (args["kind"], turn))
        elif name == _READ_TEXT and settings.capture_tool_results:
            tools = json.loads(row["tools"])
            if len(tools) < 8 and _safe(text, settings):
                tools.setdefault(_hash(call), text[:2000])
                db.execute("UPDATE turns SET tools=? WHERE id=?", (json.dumps(tools), turn))


def _delivery(row: sqlite3.Row, payload: dict[str, Any], settings: CodexPluginSettings) -> str | None:
    parts = []
    if row["prompt"] and settings.capture_user_messages:
        parts.append("User: " + row["prompt"])
    if settings.capture_tool_results:
        parts.extend("Tool: " + text for text in json.loads(row["tools"]).values())
    reply = payload.get("last_assistant_message")
    if settings.capture_agent_replies and isinstance(reply, str) and reply.strip() and _safe(reply, settings):
        parts.append("Assistant: " + reply[:_MAX_TEXT])
    if not parts:
        return None
    body = {
        "scope_id": row["scope"],
        "source_id": "codex-intent:" + row["id"],
        "content": "\n".join(parts),
        "metadata": {
            "origin": "codex",
            "event": "intent",
            "kind": row["kind"],
            "session_id": payload["session_id"],
            "turn_id": payload["turn_id"],
            "timestamp": datetime.fromtimestamp(row["started"], UTC).isoformat(),
        },
    }
    return json.dumps({"body": body, "keys": json.loads(row["binding_keys"])})


def finish(payload: dict[str, Any], settings: CodexPluginSettings) -> None:
    """Consume exactly one selection atomically, even for an empty, unmarked or interrupted turn."""
    turn = _identity(payload)
    event = payload.get("hook_event_name")
    if not turn or event not in ("Stop", "Interrupt"):
        return
    owner = _owner(settings)
    with _transaction() as db:
        row = db.execute("SELECT * FROM turns WHERE id=?", (turn,)).fetchone()
        if row:
            db.execute("DELETE FROM turns WHERE id=?", (turn,))
            data = None
            if (
                enabled(settings)
                and event == "Stop"
                and row["kind"]
                and row["owner"] == owner
                and row["workspace"] == _hash(payload.get("cwd"))
                and db.execute("SELECT count(*) FROM deliveries WHERE payload IS NOT NULL").fetchone()[0] < _LIMIT
            ):
                with suppress(Exception):
                    data = _delivery(row, payload, settings)
            # Keep a content-free receipt to fence repeated lifecycle events.
            db.execute(
                "INSERT OR IGNORE INTO deliveries(id,owner,expires,payload) VALUES (?,?,?,?)",
                (turn, owner, time() + _RETENTION, data),
            )
            db.execute(
                "DELETE FROM deliveries WHERE id IN (SELECT id FROM deliveries WHERE payload IS NULL "
                "ORDER BY expires DESC LIMIT -1 OFFSET 1024)"
            )
        pending = db.execute(
            "SELECT 1 FROM deliveries WHERE owner=? AND payload IS NOT NULL AND due<=?", (owner, time())
        ).fetchone()
    if pending and enabled(settings) and event == "Stop":
        subprocess.Popen(  # noqa: S603 - fixed interpreter and plugin path, no model arguments.
            [sys.executable, str(Path(__file__).resolve())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _send(data: dict[str, Any], settings: CodexPluginSettings) -> None:
    body = data["body"]
    if not _safe(body["content"], settings):
        return
    prompt = settings.prompt_settings()
    deadline = monotonic() + 2 * settings.request_timeout_seconds
    binding = _post_json(
        "/v1/scope-bindings/resolve",
        {"binding_keys": data["keys"], "explicit_scope_id": settings.scope_id},
        host=CODEX,
        settings=prompt,
        deadline=deadline,
        expected_status=200,
    )
    if binding.get("scope_id") != body["scope_id"]:
        return
    response = _post_json("/v1/sources/content", body, host=CODEX, settings=prompt, deadline=deadline)
    position = _source_position(response)
    if settings.flush_on_capture:
        with suppress(Exception):
            _flush_through(CODEX, body["scope_id"], position, settings=prompt, deadline=deadline)


def drain(settings: CodexPluginSettings) -> None:
    """Lease a bounded batch, recheck the original Scope, and retry the identical payload after transient failures."""
    if not enabled(settings):
        return
    owner = _owner(settings)
    for remaining in reversed(range(16)):
        with _transaction() as db:
            row = db.execute(
                "SELECT * FROM deliveries WHERE owner=? AND payload IS NOT NULL AND due<=? "
                "ORDER BY due, expires LIMIT 1",
                (owner, time()),
            ).fetchone()
            if not row:
                return
            lease = time() + max(30, 3 * settings.request_timeout_seconds)
            db.execute("UPDATE deliveries SET due=? WHERE id=?", (lease, row["id"]))
        retry = False
        try:
            _send(json.loads(row["payload"]), settings)
        except _HttpStatusError as error:
            retry = error.status in (408, 429) or error.status >= 500
        except Exception:
            retry = True
        delay = min(300, 2 ** min(row["attempts"], 9))
        with _transaction() as db:
            due = time() + delay
            updated = db.execute(
                "UPDATE deliveries SET payload=?, attempts=attempts+1, due=? WHERE id=? AND due=?",
                (row["payload"] if retry else None, due, row["id"], lease),
            )
        # Longer backoffs still belong to this bounded batch. Never wait inside the transaction.
        if retry and remaining and updated.rowcount:
            sleep(max(0, min(due, row["expires"]) - time()))
            settings = CodexPluginSettings()
            if not enabled(settings) or _owner(settings) != owner:
                return


if __name__ == "__main__":
    with suppress(Exception):
        drain(CodexPluginSettings())
