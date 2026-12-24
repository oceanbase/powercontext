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


"""Drive the packaged Codex hooks and local marker with synthetic host events."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from .conftest import PLUGIN_ROOT, _load_module

DECISION = "Use calendar-month splits for future model reviews."
STATUS = "Is today's training run finished?"
AUTH = "Bearer synthetic-intent-test"
TOOL = "mcp__powercontext_intent__mark_turn"


def _server(state):
    class Server(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.paths.append(self.path)
            status = 200
            if self.headers.get("Authorization") != AUTH:
                status, result = 401, {}
            elif state.offline or state.failures_left:
                if state.failures_left:
                    state.failures_left -= 1
                status, result = 503, {}
            elif self.path == "/v1/scope-bindings/resolve":
                result = {"scope_id": state.scope}
            elif self.path == "/v1/sources/content":
                state.attempts.append(data)
                state.journal.setdefault(data["source_id"], data)
                if state.lost:
                    state.lost = False
                    self.close_connection = True
                    return
                status, result = 201, {"position": 1}
            else:
                result = {
                    "recall": {
                        "totals": {
                            "preparations": 0,
                            "ready_preparations": 0,
                            "comparable_preparations": 0,
                            "baseline_tokens": 0,
                            "recalled_tokens": 0,
                            "token_reduction": 0,
                        }
                    }
                }
            encoded = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return ThreadingHTTPServer(("127.0.0.1", 0), Server)


@pytest.fixture
def host(tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    shutil.copytree(PLUGIN_ROOT, plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    state = SimpleNamespace(scope="scope-A", offline=False, lost=False, attempts=[], journal={}, paths=[])
    state.failures_left = 0
    monkeypatch.setenv("POWERCONTEXT_CODEX_AUTHORIZATION", AUTH)
    monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_MODE", "intent")
    monkeypatch.setenv("POWERCONTEXT_CODEX_PROMPT_RECALL", "false")
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "client.json"))
    state.db = tmp_path / "intent-v1" / "capture.sqlite"

    http = _server(state)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    path = plugin / ".mcp.json"
    state.mcp_path = path
    state.cwd = str(tmp_path)
    config = json.loads(path.read_text())
    config["mcpServers"]["powercontext"]["url"] = f"http://127.0.0.1:{http.server_port}/mcp/"
    path.write_text(json.dumps(config))

    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]

    def invoke(script, payload, *, timeout=10):
        result = subprocess.run(
            [sys.executable, str(plugin / script)],
            input=json.dumps(payload) + "\n",
            capture_output=True,
            cwd=tmp_path,
            timeout=timeout,
            text=True,
            check=True,
        )
        assert AUTH not in result.stdout + result.stderr
        return json.loads(result.stdout) if result.stdout else {}

    def hook(name, turn="A", session="S", *, startup_seconds=0, **extra):
        script = {
            "UserPromptSubmit": "recall",
            "PostToolUse": "intent",
            "Stop": "token_savings",
            "Interrupt": "intent",
        }[name]
        # Account for command startup against the packaged host deadline without sleeping in the test.
        remaining = hooks[name][0]["hooks"][0]["timeout"] - startup_seconds
        if remaining <= 0:
            return {}
        return invoke(
            f"hooks/{script}.py",
            {"hook_event_name": name, "turn_id": turn, "session_id": session, "cwd": str(tmp_path), **extra},
            timeout=remaining,
        )

    def marker(turn="A", session="S", args=None, **extra):
        args = args or {"kind": "decision"}
        result = invoke(
            "intent_marker.py",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mark_turn", "arguments": args}},
        )
        hook(
            "PostToolUse",
            turn,
            session,
            tool_name=TOOL,
            tool_use_id="marker",
            tool_input=args,
            tool_response=result["result"],
            **extra,
        )
        return result["result"]

    state.hook, state.mark = hook, marker
    try:
        yield state
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)


def wait_for(host, count=1):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if len(host.attempts) >= count:
            with sqlite3.connect(host.db) as db:
                if not db.execute("SELECT 1 FROM deliveries WHERE payload IS NOT NULL").fetchone():
                    return
        time.sleep(0.05)
    pytest.fail(f"delivery did not settle: {host.paths}")


def test_marker_survives_slow_startup_but_receipt_alone_cannot_select(host):
    host.hook("UserPromptSubmit", "slow", prompt=DECISION)
    assert not host.mark("slow", startup_seconds=3.35)["isError"]
    with sqlite3.connect(host.db) as db:
        assert db.execute("SELECT kind FROM turns").fetchall() == [("decision",)]
    assert not host.attempts
    host.hook("Stop", "slow")
    wait_for(host)

    host.hook("UserPromptSubmit", "timeout", prompt=STATUS)
    assert not host.mark("timeout", startup_seconds=11)["isError"]
    host.hook("Stop", "timeout")
    with sqlite3.connect(host.db) as db:
        assert db.execute("SELECT count(*) FROM deliveries WHERE payload IS NULL AND attempts=0").fetchone() == (1,)
    assert [body["content"] for body in host.attempts] == ["User: " + DECISION]


def test_private_marker_is_current_turn_only_and_stop_is_idempotent(host):
    for turn, session, prompt in [("A", "S", DECISION), ("B", "S", STATUS), ("A", "T", STATUS)]:
        result = host.hook("UserPromptSubmit", turn, session, prompt=prompt)
        assert "mark_turn" in result["hookSpecificOutput"]["additionalContext"]
    paths = host.paths.copy()
    host.mark()
    host.mark()
    assert host.paths == paths
    host.hook("Stop", "B")
    host.hook("Stop", "A", "T")
    assert not host.attempts
    host.hook("Stop", last_assistant_message="excluded reply")
    wait_for(host)
    host.mark()
    host.hook("Stop")
    assert not host.hook("UserPromptSubmit", prompt=DECISION)
    assert len(host.attempts) == len(host.journal) == 1
    body = host.attempts[0]
    assert body["scope_id"] == "scope-A"
    assert body["content"] == "User: " + DECISION
    assert body["metadata"]["turn_id"] == "A"
    assert STATUS.encode() not in host.db.read_bytes()


@pytest.mark.parametrize("disabled", ["user_messages", "agent_replies", "tool_results", None])
def test_enabled_content_only_and_credential_filter_before_truncation(host, monkeypatch, disabled):
    for name in ("user_messages", "agent_replies", "tool_results"):
        monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_" + name.upper(), str(disabled != name))
    host.hook("UserPromptSubmit", prompt=DECISION)
    for number, result in enumerate(["reusable test result", "sensitive prefix" + "x" * 2100 + " password=private"]):
        host.hook(
            "PostToolUse",
            tool_name="mcp__filesystem__read_text_file",
            tool_use_id=str(number),
            tool_input={"path": "excluded command"},
            tool_response={"content": [{"type": "text", "text": result}]},
        )
    host.mark(args={"kind": "finding"})
    host.hook("Stop", last_assistant_message="final conclusion")
    wait_for(host)
    body = host.attempts[0]
    for name, value in [
        ("user_messages", DECISION),
        ("agent_replies", "final conclusion"),
        ("tool_results", "reusable test result"),
    ]:
        assert (value in body["content"]) == (name != disabled)
    assert "excluded command" not in json.dumps(body)
    assert "sensitive prefix" not in json.dumps(body)
    assert b"private" not in host.db.read_bytes()


def test_malformed_spoofed_expired_interrupted_and_rebound_turns_fail_closed(host, monkeypatch):
    host.hook("UserPromptSubmit", prompt=DECISION)
    assert host.mark(args={"kind": "decision", "scope_id": "scope-B"})["isError"]
    host.mark(agent_id="subagent")
    host.mark("wrong")
    host.mark(session="wrong")
    host.hook("Stop")
    assert not host.hook("UserPromptSubmit", "", prompt=DECISION, request_id="untrusted-fallback")
    for turn in ["expired", "interrupt", "owner", "scope"]:
        host.hook("UserPromptSubmit", turn, prompt=DECISION)
        host.mark(turn)
        if turn == "expired":
            with sqlite3.connect(host.db) as db:
                db.execute("UPDATE turns SET started=0")
        if turn == "interrupt":
            host.hook("Interrupt", turn)
        if turn == "scope":
            host.scope = "scope-B"
        with monkeypatch.context() as patch:
            if turn == "owner":
                patch.setenv("POWERCONTEXT_CODEX_AUTHORIZATION", "Bearer different-account")
            host.hook("Stop", turn)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        with sqlite3.connect(host.db) as db:
            if not db.execute("SELECT 1 FROM deliveries WHERE payload IS NOT NULL").fetchone():
                break
        time.sleep(0.05)
    assert not host.journal
    assert b"calendar-month" not in host.db.read_bytes()


def test_cached_outage_and_lost_acknowledgement_use_one_immutable_source(host):
    host.hook("UserPromptSubmit", "warm", prompt=STATUS)
    host.hook("Stop", "warm")
    host.offline = True
    assert not host.hook("UserPromptSubmit", "other", "cold", prompt=DECISION)
    assert host.hook("UserPromptSubmit", prompt=DECISION)
    host.mark()
    host.hook("Stop")
    assert not host.journal
    with sqlite3.connect(host.db) as db:
        assert db.execute("SELECT count(*) FROM deliveries WHERE payload IS NOT NULL").fetchone()[0] == 1
    host.lost = True
    host.offline = False
    host.hook("Stop")
    wait_for(host, 2)
    assert len(host.journal) == 1
    assert host.attempts[0] == host.attempts[1]
    assert AUTH.encode() not in host.db.read_bytes()


@pytest.mark.parametrize("recovery", ["online", "lost_ack", "rebound", "expired", "disabled"])
def test_background_delivery_after_six_failures_without_another_stop(host, monkeypatch, recovery):
    host.hook("UserPromptSubmit", prompt=DECISION)
    host.mark()
    monkeypatch.syspath_prepend(str(PLUGIN_ROOT))
    capture = _load_module("codex_intent_capture", PLUGIN_ROOT / "intent_capture.py")
    monkeypatch.setattr(sys.modules[capture.CodexPluginSettings.__module__], "_MCP_CONFIGURATION_PATH", host.mcp_path)
    settings = capture.CodexPluginSettings()
    # Drive the worker in process so only its clock advances, leaving the real HTTP server and SQLite in place.
    with monkeypatch.context() as worker:
        worker.setattr(capture.subprocess, "Popen", lambda *args, **kwargs: None)
        capture.finish({"hook_event_name": "Stop", "session_id": "S", "turn_id": "A", "cwd": host.cwd}, settings)
    host.failures_left = 6
    host.lost = recovery == "lost_ack"
    now = time.time()

    def advance(seconds):
        nonlocal now
        now += seconds
        if not host.failures_left:
            if recovery == "rebound":
                host.scope = "scope-B"
            if recovery == "expired":
                now += 86400
            if recovery == "disabled":
                monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_PROMPTS", "false")

    monkeypatch.setattr(capture, "time", lambda: now)
    monkeypatch.setattr(capture, "sleep", advance)
    capture.drain(settings)
    assert not host.failures_left
    if recovery in {"rebound", "expired", "disabled"}:
        assert not host.attempts
        if recovery != "disabled":
            assert DECISION.encode() not in host.db.read_bytes()
        return
    assert len(host.journal) == 1
    assert len(host.attempts) == (2 if recovery == "lost_ack" else 1)
    assert host.attempts[0] == host.attempts[-1]
    assert host.attempts[0]["content"] == "User: " + DECISION
    assert host.attempts[0]["scope_id"] == "scope-A"
    assert DECISION.encode() not in host.db.read_bytes()


def test_no_capture_with_master_disabled_or_unverified_identity(host, monkeypatch):
    monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_PROMPTS", "false")
    assert not host.hook("UserPromptSubmit", prompt=DECISION)
    host.mark()
    host.hook("Stop")
    monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_PROMPTS", "true")
    monkeypatch.delenv("POWERCONTEXT_CODEX_AUTHORIZATION")
    assert not host.hook("UserPromptSubmit", "cold", prompt=DECISION)
    assert not host.journal
