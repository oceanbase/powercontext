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

from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.error import HTTPError

import pytest
from fastmcp import Client

from powercontext.http._generated import operations as generated_operations
from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server
from tests.git_worktree_support import ScopeBindings, check_shared_workspace_precedence, make_git_layout

_PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "integrations" / "antigravity" / "plugins" / "powercontext"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "recorded_antigravity_payloads.json"
_HOOKS_DIR = _PLUGIN_ROOT / "hooks"
_PLUGIN_MODULE_NAMES = (
    "antigravity_host",
    "antigravity_settings",
    "bind_tools",
    "hook",
    "plugin_version",
    "scope_binding",
    "powercontext_lifecycle",
    "powercontext_lifecycle.bootstrap_context",
    "powercontext_lifecycle.bootstrap_state",
    "powercontext_lifecycle.client_config",
    "powercontext_lifecycle.diagnostics",
    "powercontext_lifecycle.git_worktree",
    "powercontext_lifecycle.host_profile",
    "powercontext_lifecycle.prepared_context",
    "powercontext_lifecycle.prompt_privacy",
    "powercontext_lifecycle.scope_binding",
    "powercontext_lifecycle.scope_binding_errors",
    "powercontext_lifecycle.session_start",
    "powercontext_lifecycle.transport",
    "powercontext_lifecycle.user_prompt_submit",
)

if TYPE_CHECKING:
    import antigravity_host
    import bind_tools
    import hook
    from antigravity_settings import (
        PRE_TOOL_USE_HOST_TIMEOUT_SECONDS,
        AntigravityPluginSettings,
        host_bounded_http_budget,
    )
    from powercontext_lifecycle.scope_binding_errors import ScopeBindingStatusError
else:
    antigravity_host = cast("Any", None)
    bind_tools = cast("Any", None)
    hook = cast("Any", None)
    PRE_TOOL_USE_HOST_TIMEOUT_SECONDS = 0.0
    AntigravityPluginSettings = cast("Any", None)
    host_bounded_http_budget = cast("Any", None)
    ScopeBindingStatusError = Exception


@pytest.fixture(autouse=True)
def _isolated_antigravity_imports() -> Iterator[None]:
    previous_path = list(sys.path)
    tracked_names = set(_PLUGIN_MODULE_NAMES) | {
        name for name in sys.modules if name.startswith("powercontext_lifecycle.")
    }
    previous_modules = {name: sys.modules.get(name) for name in tracked_names}
    for name in tracked_names:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(_HOOKS_DIR))
    sys.path.insert(0, str(_PLUGIN_ROOT))
    try:
        ah = importlib.import_module("antigravity_host")
        asettings = importlib.import_module("antigravity_settings")
        bt = importlib.import_module("bind_tools")
        hk = importlib.import_module("hook")
        sbe = importlib.import_module("powercontext_lifecycle.scope_binding_errors")
        globals().update(
            antigravity_host=ah,
            bind_tools=bt,
            hook=hk,
            PRE_TOOL_USE_HOST_TIMEOUT_SECONDS=asettings.PRE_TOOL_USE_HOST_TIMEOUT_SECONDS,
            AntigravityPluginSettings=asettings.AntigravityPluginSettings,
            host_bounded_http_budget=asettings.host_bounded_http_budget,
            ScopeBindingStatusError=sbe.ScopeBindingStatusError,
        )
        yield
    finally:
        sys.path[:] = previous_path
        cleanup_names = tracked_names | {name for name in sys.modules if name.startswith("powercontext_lifecycle.")}
        for name in cleanup_names:
            sys.modules.pop(name, None)
        for name, module in previous_modules.items():
            if module is not None:
                sys.modules[name] = module
        globals().update(
            antigravity_host=None,
            bind_tools=None,
            hook=None,
            PRE_TOOL_USE_HOST_TIMEOUT_SECONDS=0.0,
            AntigravityPluginSettings=None,
            host_bounded_http_budget=None,
            ScopeBindingStatusError=Exception,
        )


def _operations_with_scope_mode(scope_mode: str) -> frozenset[str]:
    return frozenset(
        value.operation_id
        for value in vars(generated_operations).values()
        if isinstance(value, generated_operations.Operation) and value.scope_mode == scope_mode
    )


CURRENT_OPERATIONS = _operations_with_scope_mode("current")
SELECTION_OPERATIONS = _operations_with_scope_mode("selection")


def _settings(*, bootstrap_context: bool = False, capture_prompts: bool = True) -> AntigravityPluginSettings:
    return AntigravityPluginSettings(
        server_url="http://127.0.0.1:8000",
        bootstrap_context=bootstrap_context,
        capture_prompts=capture_prompts,
    )


def _start_scripted_server(
    recorded_requests: list[tuple[str, dict[str, object]]],
) -> tuple[ThreadingHTTPServer, Thread]:
    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            recorded_requests.append((self.path, body))
            status = 200
            if self.path in {"/v1/scope-bindings/resolve", "/v1/scope-bindings"}:
                result: dict[str, object] = {"scope_id": "scp_char_123"}
            elif self.path == "/v1/context/prepare":
                text = "Retained server trust policy and historical context."
                result = {
                    "schema": "powercontext.prepared-context.v1",
                    "status": "ready",
                    "content": text,
                    "content_bytes": len(text.encode("utf-8")),
                }
            elif self.path == "/v1/sources/content":
                status = 202
                result = {
                    "status": "accepted",
                    "source": {"name": "content", "source_id": body["source_id"]},
                    "position": 1,
                }
            else:
                self.send_error(404)
                return
            raw = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_resolve_cwd_prioritizes_workspace_paths_and_never_falls_back_to_getcwd(tmp_path: Path) -> None:
    uri = (tmp_path / "my repo").as_uri()
    assert antigravity_host.resolve_cwd({"workspacePaths": [uri, "/other"], "cwd": "/fallback"}) == str(
        tmp_path / "my repo"
    )
    assert antigravity_host.resolve_cwd({"cwd": str(tmp_path)}) == str(tmp_path)
    assert antigravity_host.resolve_cwd({}) is None


def test_workspace_resolution_keeps_existing_antigravity_bindings_behind_shared_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scope_binding = importlib.import_module("powercontext_lifecycle.scope_binding")
    layout = make_git_layout(tmp_path, monkeypatch)
    bindings = ScopeBindings()

    def request(path, payload, *, host, settings, deadline, method="POST"):
        if path == "/v1/scope-bindings/resolve":
            return {"scope_id": bindings.resolve(payload["binding_keys"])}
        if path == "/v1/scope-bindings":
            bindings.set(payload["key"], payload["scope_id"])
            return {"scope_id": payload["scope_id"]}
        return {"cleared": bindings.clear(payload["key"])}

    monkeypatch.setattr(scope_binding, "_request_json", request)
    host = antigravity_host.ANTIGRAVITY
    settings = AntigravityPluginSettings.from_environment().scope_binding_settings()
    deadline = float("inf")
    worktree_id = hashlib.sha256(os.fsencode(layout.worktree)).hexdigest()
    checkout_id = hashlib.sha256(os.fsencode(layout.checkout)).hexdigest()

    # A binding that --bind-scope wrote before shared keys stays reachable behind each level's shared key.
    assert scope_binding.binding_keys(host, str(layout.worktree_sub), session_id="conversation-a") == [
        {"integration": "antigravity", "kind": "session", "external_id": "conversation-a"},
        {"integration": "shared", "kind": "workspace", "external_id": worktree_id},
        {"integration": "antigravity", "kind": "workspace", "external_id": worktree_id},
        {"integration": "shared", "kind": "workspace", "external_id": checkout_id},
        {"integration": "antigravity", "kind": "workspace", "external_id": checkout_id},
    ]
    check_shared_workspace_precedence(
        bindings=bindings,
        checkout=layout.checkout_sub,
        legacy_key={"integration": "antigravity", "kind": "workspace", "external_id": checkout_id},
        resolve=lambda cwd: scope_binding.resolve_scope_id(
            host, str(cwd), session_id=None, settings=settings, deadline=deadline
        ),
        bind=lambda cwd, scope_id: scope_binding.bind_scope(
            host, str(cwd), scope_id, settings=settings, deadline=deadline
        ),
        clear=lambda cwd: scope_binding.clear_scope_binding(host, str(cwd), settings=settings, deadline=deadline),
    )


def test_settings_defaults_bootstrap_false_and_native_capture_prompts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native_cfg = tmp_path / "powercontext.json"
    native_cfg.write_text(
        json.dumps({"server_url": "http://127.0.0.1:8000", "allow_insecure_http": False, "capture_prompts": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr("antigravity_settings._PLUGIN_SETTINGS_PATH", native_cfg)
    for var in (
        "POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_CONTEXT",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS",
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    loaded = AntigravityPluginSettings.from_environment()
    assert loaded.bootstrap_context is False
    assert loaded.capture_prompts is False
    assert loaded.prompt_settings().prompt_recall is True

    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS", "true")
    overridden = AntigravityPluginSettings.from_environment()
    assert overridden.capture_prompts is True


def test_prompt_recall_setting_prefers_the_environment_over_the_plugin_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native_cfg = tmp_path / "powercontext.json"
    native_cfg.write_text(json.dumps({"prompt_recall": False}), encoding="utf-8")
    monkeypatch.setattr("antigravity_settings._PLUGIN_SETTINGS_PATH", native_cfg)
    monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL", raising=False)
    assert AntigravityPluginSettings.from_environment().prompt_settings().prompt_recall is False

    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL", "true")
    assert AntigravityPluginSettings.from_environment().prompt_settings().prompt_recall is True


@pytest.mark.parametrize(
    ("prompt_recall", "capture_prompts", "paths"),
    [
        (True, True, ["/v1/scope-bindings/resolve", "/v1/context/prepare", "/v1/sources/content"]),
        (True, False, ["/v1/scope-bindings/resolve", "/v1/context/prepare"]),
        (False, True, ["/v1/scope-bindings/resolve", "/v1/sources/content"]),
        (False, False, []),
    ],
)
def test_prompt_recall_and_capture_are_switched_separately(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    prompt_recall: bool,
    capture_prompts: bool,
    paths: list[str],
) -> None:
    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    try:
        monkeypatch.setattr("antigravity_settings._PLUGIN_SETTINGS_PATH", tmp_path / "powercontext.json")
        monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_SERVER_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL", str(prompt_recall))
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS", str(capture_prompts))
        payload = {
            "conversationId": "recall-switch",
            "invocationNum": 0,
            "lastUserInput": "Which service owns the retry budget?",
            "workspacePaths": [str(tmp_path)],
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
        assert hook.main() == 0
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert [path for path, _body in requests] == paths
    output = capsys.readouterr().out
    assert ("Retained server trust policy and historical context." in output) is prompt_recall
    assert ("record_task_outcome" in output) is (prompt_recall or capture_prompts)


def test_session_start_emits_inject_steps_single_line_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def _fake_run(_host: object, _event: object, *, connect: object, emit: Callable[[str], None]) -> None:
        print('{"diagnostic":"should_not_leak_to_stdout"}', file=sys.stderr)
        emit("Bootstrap context body")

    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook, "run_session_start", _fake_run)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"conversationId": "abc", "workspacePaths": [str(tmp_path)]}))
    )
    monkeypatch.setattr(sys, "argv", ["hook.py", "session-start"])
    monkeypatch.setattr(
        hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings(bootstrap_context=True))
    )

    assert hook.main() == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    msg = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert '<powercontext-context source="session-start">' in msg
    assert "Bootstrap context body" in msg


def test_pre_invocation_dedup_wakeup_and_inject_steps(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        "\n".join([
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>hello</USER_REQUEST>",
            }),
            json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "response": "hi"}),
        ])
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))

    # 1. invocationNum > 0 -> no-op
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c1",
                "invocationNum": 1,
                "lastUserInput": "hello",
                "workspacePaths": [str(tmp_path)],
                "transcriptPath": str(transcript),
            })
        ),
    )
    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {}

    # 2. wakeup after MODEL step with same lastUserInput -> no-op
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c1",
                "invocationNum": 0,
                "initialNumSteps": 2,
                "lastUserInput": "hello",
                "workspacePaths": [str(tmp_path)],
                "transcriptPath": str(transcript),
            })
        ),
    )
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {}

    # 3. new lastUserInput differing from recorded step -> injects agent_context (task-outcome guidance + context)
    monkeypatch.setattr(
        hook,
        "run_user_prompt_submit",
        lambda *_a, **_kw: SimpleNamespace(
            scope_id="scp_1",
            context="Recalled decision",
            agent_context="record_task_outcome guidance\n\nRecalled decision",
            diagnostics=[],
        ),
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c1",
                "invocationNum": 0,
                "initialNumSteps": 2,
                "lastUserInput": "<USER_REQUEST>new question</USER_REQUEST>",
                "workspacePaths": [str(tmp_path)],
                "transcriptPath": str(transcript),
            })
        ),
    )
    assert hook.main() == 0
    parsed = json.loads(capsys.readouterr().out)
    assert (
        '<powercontext-context source="pre-invocation">' in parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
    )


def test_bind_tools_rewrites_lazy_and_eager_and_ignores_other_servers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seen_persist_flags: list[bool] = []

    def _resolve_without_persist(*_a: object, **kw: object) -> str:
        seen_persist_flags.append(bool(kw.get("persist_session", False)))
        return "scp_bound_123"

    monkeypatch.setattr(bind_tools, "resolve_scope_id", _resolve_without_persist)

    # 1. Lazy call_mcp_tool for powercontext
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c2",
                "workspacePaths": [str(tmp_path)],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "powercontext_powercontext",
                        "ToolName": "search_memory",
                        "Arguments": {"query": "x", "scope_id": "placeholder"},
                    },
                },
            })
        ),
    )
    assert bind_tools.main(settings=_settings()) == 0
    assert json.loads(capsys.readouterr().out) == {
        "decision": "ask",
        "overwrite": {"Arguments": {"query": "x", "scope_id": "scp_bound_123"}},
    }

    # 2. Eager mcp_powercontext_search_memory
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c2",
                "workspacePaths": [str(tmp_path)],
                "toolCall": {"name": "mcp_powercontext_search_memory", "args": {"query": "x"}},
            })
        ),
    )
    assert bind_tools.main(settings=_settings()) == 0
    assert json.loads(capsys.readouterr().out) == {
        "decision": "ask",
        "overwrite": {"query": "x", "scope_id": "scp_bound_123"},
    }
    assert seen_persist_flags == [False, False]

    # 3. Non-powercontext server passthrough
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c2",
                "workspacePaths": [str(tmp_path)],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "openviking", "ToolName": "find", "Arguments": {"query": "x"}},
                },
            })
        ),
    )
    assert bind_tools.main(settings=_settings()) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}

    # 4. 401/unavailable denies
    def _fail_401(*_a: object, **_kw: object) -> str:
        raise ScopeBindingStatusError(401, "unauthorized")

    monkeypatch.setattr(bind_tools, "resolve_scope_id", _fail_401)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c2",
                "workspacePaths": [str(tmp_path)],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "powercontext", "ToolName": "search_memory", "Arguments": {"query": "x"}},
                },
            })
        ),
    )
    assert bind_tools.main(settings=_settings()) == 0
    denied = json.loads(capsys.readouterr().out)
    assert denied["decision"] == "deny"
    assert "401" in denied["reason"]


@pytest.mark.parametrize("fixture", ["PreToolUseLazySearch", "CliPreToolUseEagerSearch"])
@pytest.mark.parametrize("failure", ["timeout", "reset", 502, 503, 504])
def test_pre_tool_use_recovers_within_the_original_scope_budget(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    fixture: str,
    failure: str | int,
) -> None:
    class Response(io.BytesIO):
        status = 200

    client = importlib.import_module("powercontext_lifecycle.scope_binding")
    now = 100.0
    requests = []

    def wait(seconds: float) -> None:
        nonlocal now
        now += seconds

    def send(request, *, timeout):
        requests.append((request.full_url, request.data, timeout))
        if len(requests) == 1:
            if isinstance(failure, int):
                raise HTTPError(request.full_url, failure, "temporary", HTTPMessage(), io.BytesIO(b"{}"))
            if failure == "reset":
                raise ConnectionResetError
            wait(timeout)
            raise TimeoutError
        return Response(b'{"scope_id":"scp_bound_123"}')

    payload = json.loads(_FIXTURES.read_text(encoding="utf-8"))[fixture]
    stdin = json.dumps(payload).replace("$WORKSPACE_URI", tmp_path.as_uri()).replace("$WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    monkeypatch.setattr(bind_tools, "monotonic", lambda: now)
    monkeypatch.setattr(client, "monotonic", lambda: now)
    monkeypatch.setattr(client, "sleep", wait, raising=False)
    monkeypatch.setattr(client, "open_bounded", send)
    settings = _settings()
    assert bind_tools.main(settings=settings) == 0

    updated = {"mode": "hybrid", "query": "retry budget owner", "scope_id": "scp_bound_123"}
    assert json.loads(capsys.readouterr().out) == {
        "decision": "ask",
        "overwrite": {"Arguments": updated} if fixture == "PreToolUseLazySearch" else updated,
    }
    first, second = requests
    assert first[0].endswith("/v1/scope-bindings/resolve")
    assert first[:2] == second[:2]
    assert first[2] == 3.0
    assert second[2] == pytest.approx(2.7 if failure == "timeout" else 3.0)
    assert settings.scope_binding_settings().request_timeout_seconds == 6.0


@pytest.mark.parametrize(
    ("status", "budget", "expected_delays", "attempts"),
    [(401, 6, [], 1), (403, 6, [], 1), (503, 6, [0.3], 2), (503, 0.8, [], 1), (503, 1.0, [0.3], 1)],
)
def test_pre_tool_use_denies_without_replaying_permanent_or_exhausted_requests(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    status: int,
    budget: float,
    expected_delays: list[float],
    attempts: int,
) -> None:
    class TruncatedBody(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise ConnectionResetError

    client = importlib.import_module("powercontext_lifecycle.scope_binding")
    timeouts = []
    delays = []
    now = 0.0

    def wake_late(seconds: float) -> None:
        nonlocal now
        delays.append(seconds)
        # A 200 ms scheduling delay leaves exactly 500 ms of a 1 s budget.
        now += seconds + 0.2

    def send(request, *, timeout):
        timeouts.append(timeout)
        # A truncated denial must not become a retryable transport error.
        body = TruncatedBody() if status == 403 else io.BytesIO(b"{}")
        raise HTTPError(request.full_url, status, "failure", HTTPMessage(), body)

    payload = json.loads(_FIXTURES.read_text(encoding="utf-8"))["PreToolUseLazySearch"]
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload).replace("$WORKSPACE_URI", tmp_path.as_uri())))
    monkeypatch.setattr(bind_tools, "monotonic", lambda: now)
    monkeypatch.setattr(client, "monotonic", lambda: now)
    monkeypatch.setattr(client, "sleep", wake_late)
    monkeypatch.setattr(client, "open_bounded", send)
    settings = AntigravityPluginSettings(http_budget_seconds=budget, request_timeout_seconds=0.5)
    assert bind_tools.main(settings=settings) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["decision"] == "deny"
    assert "overwrite" not in result
    assert delays == expected_delays
    assert len(timeouts) == attempts
    assert all(0 < timeout <= 0.5 for timeout in timeouts)


def test_stdlib_recorded_desktop_and_cli_payloads(tmp_path: Path) -> None:
    """Run copied plugin hooks with python -S (stdlib only) against recorded Desktop and CLI Antigravity payloads."""

    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": "<USER_REQUEST>\nWhich service owns the retry budget?\n</USER_REQUEST>",
        })
        + "\n",
        encoding="utf-8",
    )
    cli_transcript = tmp_path / "cli_transcript_full.jsonl"
    cli_transcript.write_text(
        json.dumps({
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": "Which service owns the retry budget?",
        })
        + "\n",
        encoding="utf-8",
    )

    recorded = json.loads(_FIXTURES.read_text(encoding="utf-8"))
    replacements = {
        "$WORKSPACE_URI": workspace.as_uri(),
        "$WORKSPACE_PATH": str(workspace),
        "$TRANSCRIPT_PATH": str(transcript),
        "$CLI_TRANSCRIPT_FULL_PATH": str(cli_transcript),
        "$ARTIFACT_DIR": str(tmp_path / "artifacts"),
    }

    def _sub(node: object) -> object:
        if isinstance(node, str):
            return replacements.get(node, node)
        if isinstance(node, list):
            return [_sub(item) for item in node]
        if isinstance(node, dict):
            return {k: _sub(v) for k, v in node.items()}
        return node

    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    mcp_cfg_path = plugin_copy / "mcp_config.json"
    mcp_cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
    mcp_cfg["mcpServers"]["powercontext"]["url"] = f"http://127.0.0.1:{server.server_port}/mcp/"
    mcp_cfg_path.write_text(json.dumps(mcp_cfg), encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
    })
    try:
        # 1. SessionStart with stdlib-only python -S resolves scope and injects nothing when bootstrap=false
        ss = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "session-start"],
            input=json.dumps(_sub(recorded["SessionStart"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(ss.stdout) == {}
        assert any(path == "/v1/scope-bindings/resolve" for path, _ in requests)

        # 2. PreInvocation initial turn calls prepare + capture and emits injectSteps
        requests.clear()
        pi = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(_sub(recorded["PreInvocationInitial"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        pi_out = json.loads(pi.stdout)
        msg = pi_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert '<powercontext-context source="pre-invocation">' in msg
        assert "record_task_outcome" in msg
        assert "Retained server trust policy and historical context." in msg
        assert [p for p, _ in requests] == ["/v1/scope-bindings/resolve", "/v1/context/prepare", "/v1/sources/content"]

        # 3. PreInvocation with invocationNum=1 is a local no-op (0 HTTP calls)
        requests.clear()
        loop_run = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(_sub(recorded["PreInvocationToolLoop"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(loop_run.stdout) == {}
        assert requests == []

        # 4. PreToolUse lazy MCP call rewrites scope_id to resolved scope with python -S
        ptu = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/bind_tools.py")],
            input=json.dumps(_sub(recorded["PreToolUseLazySearch"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(ptu.stdout) == {
            "decision": "ask",
            "overwrite": {"Arguments": {"mode": "hybrid", "query": "retry budget owner", "scope_id": "scp_char_123"}},
        }

        # 5. CLI surface payloads (plain cwd/workspacePaths, unwrapped lastUserInput, transcript_full.jsonl)
        requests.clear()
        cli_ss = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "session-start"],
            input=json.dumps(_sub(recorded["CliSessionStart"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(cli_ss.stdout) == {}

        requests.clear()
        cli_pi = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(_sub(recorded["CliPreInvocationInitial"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        cli_msg = json.loads(cli_pi.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "record_task_outcome" in cli_msg
        assert "Retained server trust policy and historical context." in cli_msg
        assert [p for p, _ in requests] == ["/v1/scope-bindings/resolve", "/v1/context/prepare", "/v1/sources/content"]

        requests.clear()
        cli_loop = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(_sub(recorded["CliPreInvocationToolLoop"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(cli_loop.stdout) == {}
        assert requests == []

        cli_ptu = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/bind_tools.py")],
            input=json.dumps(_sub(recorded["CliPreToolUseEagerSearch"])),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(cli_ptu.stdout) == {
            "decision": "ask",
            "overwrite": {"mode": "hybrid", "query": "retry budget owner", "scope_id": "scp_char_123"},
        }
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_pre_invocation_scrubs_credentials_before_capture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    captured: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(captured)
    try:
        settings = AntigravityPluginSettings(
            server_url=f"http://127.0.0.1:{server.server_port}",
            capture_prompts=True,
        )
        monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
        monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: settings))
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({
                    "conversationId": "c5",
                    "invocationNum": 0,
                    "lastUserInput": "Use key sk-1234567890abcdef123456 to deploy.",
                    "workspacePaths": [str(tmp_path)],
                })
            ),
        )
        monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
        assert hook.main() == 0
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    out = json.loads(capsys.readouterr().out)
    assert (
        "Retained server trust policy and historical context."
        in out["injectSteps"][0]["systemMessage"]["systemMessage"]
    )
    assert not any(path == "/v1/sources/content" for path, _body in captured)
    assert "sk-1234567890abcdef123456" not in json.dumps(captured)


def test_antigravity_cli_installer_configure_and_verify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.system import DiagnosticStatus
    from powercontext.cli.transport import SetupTransport

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))

    installer = AntigravityInstaller()
    install_res = installer.install(PluginSource(str(repo_root)))
    dest = Path(install_res["plugin_path"])
    assert (dest / ".powercontext-owned").is_file()
    assert (dest / "hooks.json").is_file()
    assert not (dest / ".venv").exists()

    conn = SetupTransport(host="antigravity", server_url="http://127.0.0.1:8000", allow_insecure_http=True)
    cfg_res = installer.configure(conn)
    assert cfg_res["server_url"] == "http://127.0.0.1:8000"
    assert (
        json.loads((dest / "mcp_config.json").read_text())["mcpServers"]["powercontext"]["url"]
        == "http://127.0.0.1:8000/mcp/"
    )
    saved_cfg = json.loads((dest / "powercontext.json").read_text())
    assert saved_cfg["capture_prompts"] is True
    assert "prompt_recall" not in saved_cfg

    checks = installer.verify()
    assert checks["plugin"].status is DiagnosticStatus.OK
    assert "bootstrap_context" not in (checks["plugin"].checks or {})
    assert "prompt_recall" not in (checks["plugin"].checks or {})
    assert checks["plugin_runtime"].status is DiagnosticStatus.OK
    assert "stdlib" in checks["plugin_runtime"].detail
    assert checks["plugin_memory_protocol"].status is DiagnosticStatus.OK
    assert checks["hooks"].status is DiagnosticStatus.OK
    assert checks["mcp_configuration"].status is DiagnosticStatus.OK
    assert "hook_diagnostics" not in checks

    (dest / "powercontext.json").write_text(json.dumps({**saved_cfg, "prompt_recall": False}))
    installer.install(PluginSource(str(repo_root)))
    installer.configure(conn)
    assert json.loads((dest / "powercontext.json").read_text()) == {**saved_cfg, "prompt_recall": False}


def test_unwrap_user_request_strips_trailing_metadata_and_dedups_unindexed_prompts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    raw = "<USER_REQUEST>\nTrack port 28461\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime=now\n</ADDITIONAL_METADATA>"
    assert hook._unwrap_user_request(raw) == "Track port 28461"

    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_DEBUG", raising=False)
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))
    seen_prompts: list[str] = []

    def _fake_submit(_host: object, event: Any, *_a: object, **_kw: object) -> object:
        seen_prompts.append(event.prompt)
        return SimpleNamespace(scope_id="scp_1", context="ctx", agent_context="ctx", diagnostics=[])

    monkeypatch.setattr(hook, "run_user_prompt_submit", _fake_submit)
    payload = {
        "conversationId": "unindexed",
        "invocationNum": 0,
        "lastUserInput": raw,
        "workspacePaths": [str(tmp_path)],
    }

    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    assert "ctx" in capsys.readouterr().out

    # Second wakeup with identical unindexed prompt must dedup when transcriptPath is absent.
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert seen_prompts == ["Track port 28461"]
    assert not (tmp_path / "antigravity-hooks.log").exists()


def test_pre_invocation_keeps_context_tags_the_user_typed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    quoted = 'Why does my log show <powercontext-context source="pre-invocation">ctx</powercontext-context>?'
    pasted = "<powercontext-context>pasted block</powercontext-context>\nExplain this block."
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))
    seen_prompts: list[str] = []

    def _fake_submit(_host: object, event: Any, *_a: object, **_kw: object) -> object:
        seen_prompts.append(event.prompt)
        return SimpleNamespace(scope_id="scp_1", context="ctx", agent_context="ctx", diagnostics=[])

    monkeypatch.setattr(hook, "run_user_prompt_submit", _fake_submit)
    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
    # Desktop wraps lastUserInput in <USER_REQUEST>; the CLI sends it bare. Both transcripts wrap it.
    for conversation_id, last_user_input, prompt in (
        ("c-desktop", f"<USER_REQUEST>\n{quoted}\n</USER_REQUEST>", quoted),
        ("c-cli", quoted, quoted),
        ("c-cli-leading-block", pasted, pasted),
    ):
        transcript = tmp_path / f"{conversation_id}.jsonl"
        transcript.write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            })
            + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": conversation_id,
            "invocationNum": 0,
            "initialNumSteps": 1,
            "lastUserInput": last_user_input,
            "workspacePaths": [str(tmp_path)],
            "transcriptPath": str(transcript),
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert hook.main() == 0
        assert "injectSteps" in json.loads(capsys.readouterr().out)

    assert seen_prompts == [quoted, quoted, pasted]
    # The hook's own framing ahead of the request is still left out of recall and capture.
    framing = '<powercontext-context source="pre-invocation">\nrecalled\n</powercontext-context>\n'
    assert hook._unwrap_user_request(f"{framing}<USER_REQUEST>\n{quoted}\n</USER_REQUEST>") == quoted


def test_transcript_truncated_content_falls_back_to_full_transcript(tmp_path: Path) -> None:
    compact = tmp_path / "transcript.jsonl"
    full = tmp_path / "transcript_full.jsonl"
    compact.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "truncated_fields": ["content"]})
        + "\n",
        encoding="utf-8",
    )
    full.write_text(
        json.dumps({
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": "<USER_REQUEST>full prompt</USER_REQUEST>",
        })
        + "\n",
        encoding="utf-8",
    )
    resolved = hook._transcript_path(str(compact))
    assert resolved is not None
    assert resolved == full
    assert hook._resolve_turn_step(resolved.read_text(encoding="utf-8"), 1, "full prompt") == 1


def test_settings_rejects_ipv4_mapped_ipv6_loopback_and_bounds_pre_tool_use() -> None:
    with pytest.raises(ValueError, match="loopback"):
        AntigravityPluginSettings(server_url="http://[::ffff:127.0.0.1]:8000")
    assert (
        AntigravityPluginSettings(
            server_url="http://[::ffff:127.0.0.1]:8000", allow_insecure_http=True
        ).allow_insecure_http
        is True
    )
    assert host_bounded_http_budget(9.0, host_timeout=PRE_TOOL_USE_HOST_TIMEOUT_SECONDS) == 6.0


def test_bind_tools_denies_403_and_native_transport_detects_url_drift(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def _fail_403(*_a: object, **_kw: object) -> str:
        raise ScopeBindingStatusError(403, "forbidden")

    monkeypatch.setattr(bind_tools, "resolve_scope_id", _fail_403)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c3",
                "workspacePaths": [str(tmp_path)],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "powercontext", "ToolName": "search_memory", "Arguments": {"query": "x"}},
                },
            })
        ),
    )
    assert bind_tools.main(settings=_settings()) == 0
    denied = json.loads(capsys.readouterr().out)
    assert denied["decision"] == "deny"
    assert "403" in denied["reason"]

    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.native_transport import resolve_host_transport
    from powercontext.cli.transport import SetupTransport

    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))
    installer = AntigravityInstaller(capture_prompts=False)
    res = installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))
    installer.configure(
        SetupTransport(host="antigravity", server_url="http://127.0.0.1:8000", allow_insecure_http=True)
    )
    dest = Path(res["plugin_path"])
    cfg = json.loads((dest / "powercontext.json").read_text(encoding="utf-8"))
    assert cfg["capture_prompts"] is False
    assert "prompt_recall" not in cfg

    mcp_path = dest / "mcp_config.json"
    mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
    mcp["mcpServers"]["powercontext"]["url"] = "http://127.0.0.1:9999/mcp/"
    mcp_path.write_text(json.dumps(mcp), encoding="utf-8")
    with pytest.raises(ValueError, match="Antigravity Hook and MCP URLs differ"):
        resolve_host_transport("antigravity")


def test_verify_flags_global_mcp_duplicate_bad_cred_perms_header_drift_and_broken_hook(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.authorization import credential_path
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.system import DiagnosticStatus
    from powercontext.cli.transport import SetupTransport

    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))
    installer = AntigravityInstaller()
    res = installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))
    dest = Path(res["plugin_path"])
    installer.configure(
        SetupTransport(host="antigravity", server_url="http://127.0.0.1:8000", allow_insecure_http=True)
    )

    # 1. Duplicate global mcp_config.json -> DEGRADED
    global_mcp = tmp_path / "agy-cfg" / "mcp_config.json"
    global_mcp.write_text(
        json.dumps({"mcpServers": {"powercontext": {"url": "http://127.0.0.1:8000/mcp/"}}}), encoding="utf-8"
    )
    assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.DEGRADED
    global_mcp.unlink()

    # 2. Credential header mismatch + unsafe 0o644 permissions -> FAILED
    cred = credential_path("antigravity")
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps({"version": 1, "server_url": "http://127.0.0.1:8000", "authorization": "Bearer secret-tok"}),
        encoding="utf-8",
    )
    os.chmod(cred, 0o600)
    assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.FAILED
    os.chmod(cred, 0o644)
    assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.FAILED
    cred.unlink()

    # 3. Broken hook script fails -S smoke probe -> FAILED
    (dest / "hooks" / "bind_tools.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    assert installer.verify()["hooks"].status is DiagnosticStatus.FAILED


def test_pre_invocation_re_recalls_when_prompt_edited_in_place_at_same_step_index(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 5,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": "<USER_REQUEST>initial prompt v1</USER_REQUEST>",
        })
        + "\n",
        encoding="utf-8",
    )
    calls: list[str] = []
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))

    def _record_submit(_host: object, event: Any, *_a: object, **_kw: object) -> object:
        calls.append(event.prompt)
        return SimpleNamespace(
            scope_id="scp_1",
            context=f"ctx:{event.prompt}",
            agent_context=f"ctx:{event.prompt}",
            diagnostics=[],
        )

    monkeypatch.setattr(hook, "run_user_prompt_submit", _record_submit)
    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])

    payload = {
        "conversationId": "c-edit",
        "invocationNum": 0,
        "initialNumSteps": 6,
        "lastUserInput": "<USER_REQUEST>initial prompt v1</USER_REQUEST>",
        "workspacePaths": [str(tmp_path)],
        "transcriptPath": str(transcript),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    assert "ctx:initial prompt v1" in capsys.readouterr().out

    # Same step and same text -> deduped.
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {}

    # Same step_index=5 with edited text -> must recall and capture the edited prompt.
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "step_index": 5,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>edited prompt v2</USER_REQUEST>",
            })
            + "\n"
        )
    edited_payload = {**payload, "lastUserInput": "<USER_REQUEST>edited prompt v2</USER_REQUEST>"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(edited_payload)))
    assert hook.main() == 0
    assert "ctx:edited prompt v2" in capsys.readouterr().out
    assert calls == ["initial prompt v1", "edited prompt v2"]


def test_isolated_home_credentials_and_installed_host_md_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import re

    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.transport import SetupTransport

    auth_seen: list[str | None] = []
    expected_auth = "Bearer custom-root-secret"

    class AuthHandler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            auth_seen.append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") != expected_auth:
                self.send_error(401)
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else {}
            status = 200
            if self.path in {"/v1/scope-bindings/resolve", "/v1/scope-bindings"}:
                result: dict[str, object] = {"scope_id": "scp_char_123"}
            elif self.path == "/v1/context/prepare":
                text = "Authenticated context."
                result = {
                    "schema": "powercontext.prepared-context.v1",
                    "status": "ready",
                    "content": text,
                    "content_bytes": len(text.encode("utf-8")),
                }
            elif self.path == "/v1/sources/content":
                status = 202
                result = {
                    "status": "accepted",
                    "source": {"name": "content", "source_id": body["source_id"]},
                    "position": 1,
                }
            else:
                self.send_error(404)
                return
            raw = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), AuthHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    isolated_home = tmp_path / "isolated-home"
    custom_cfg = isolated_home / ".gemini" / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        server_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: custom_cfg)
        monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", expected_auth)

        installer = AntigravityInstaller()
        res = installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))
        dest = Path(res["plugin_path"])
        installer.configure(SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=True))

        # Re-install (upgrade) preserves guidance and keeps valid stdlib interpreter.
        installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))

        hook_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
        }
        hook_env.update({
            "HOME": str(isolated_home),
            "USERPROFILE": str(isolated_home),
            "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        })
        tool_payload = json.dumps({
            "conversationId": "c-auth",
            "workspacePaths": [workspace.as_uri()],
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "powercontext_powercontext",
                    "ToolName": "search_memory",
                    "Arguments": {"query": "q"},
                },
            },
        })
        ptu = subprocess.run(
            [sys.executable, "-S", str(dest / "hooks/bind_tools.py")],
            input=tool_payload,
            capture_output=True,
            text=True,
            env=hook_env,
            cwd=dest,
            check=True,
            timeout=15,
        )
        assert json.loads(ptu.stdout) == {
            "decision": "ask",
            "overwrite": {"Arguments": {"query": "q", "scope_id": "scp_char_123"}},
        }

        # Also works when HOME points elsewhere (resolved via installed .powercontext-owned plugin parent root).
        env_other_home = {
            **hook_env,
            "HOME": str(tmp_path / "other-home"),
            "USERPROFILE": str(tmp_path / "other-home"),
        }
        pi = subprocess.run(
            [sys.executable, "-S", str(dest / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps({
                "conversationId": "c-auth",
                "invocationNum": 0,
                "lastUserInput": "Check custom credentials",
                "workspacePaths": [workspace.as_uri()],
            }),
            capture_output=True,
            text=True,
            env=env_other_home,
            cwd=dest,
            check=True,
            timeout=15,
        )
        assert "Authenticated context." in json.loads(pi.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert auth_seen and all(item == expected_auth for item in auth_seen)

        # Validate the documented command inside references/host.md against the freshly installed plugin.
        import shlex

        host_md = (dest / "skills/powercontext-project-context/references/host.md").read_text(encoding="utf-8")
        assert "${PLUGIN_ROOT}/.venv" not in host_md
        match = re.search(r"```sh\n(.*?)\n```", host_md, re.DOTALL)
        assert match is not None
        cmd = (
            match
            .group(1)
            .replace('--bind-scope "SCOPE_ID"', '--bind-scope "scp_char_123"')
            .replace("${PLUGIN_ROOT}", str(dest))
            .replace("$PWD", str(workspace))
        )
        cmd_res = subprocess.run(
            shlex.split(cmd, posix=(os.name != "nt")),
            capture_output=True,
            text=True,
            env=hook_env,
            cwd=workspace,
            check=True,
            timeout=15,
        )
        assert cmd_res.stdout.strip() == "scp_char_123"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("is_lazy", [False, True], ids=["eager", "lazy"])
@pytest.mark.parametrize("tool_input", [{}, {"scope_id": "agent-selected"}], ids=["omitted", "supplied"])
@pytest.mark.parametrize("operation", sorted(CURRENT_OPERATIONS))
def test_pre_tool_hook_binds_every_current_scope_operation(
    operation: str,
    tool_input: dict[str, str],
    is_lazy: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bind_tools, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(bind_tools, "_require_aligned_mcp_endpoint", lambda _loaded: None)
    tool_call = (
        {
            "name": "call_mcp_tool",
            "args": {"ServerName": "powercontext_powercontext", "ToolName": operation, "Arguments": tool_input},
        }
        if is_lazy
        else {"name": f"mcp_powercontext_powercontext_{operation}", "args": tool_input}
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({"conversationId": "session-a", "workspacePaths": ["/workspace"], "toolCall": tool_call})
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools.main(settings=_settings()) == 0
    decision = json.loads(output.getvalue())
    assert decision["decision"] == "ask"
    updated = decision["overwrite"]["Arguments"] if is_lazy else decision["overwrite"]
    assert updated["scope_id"] == "bound-scope"


@pytest.mark.parametrize("operation", sorted(SELECTION_OPERATIONS))
def test_pre_tool_hook_binds_every_selection_scope_operation(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bind_tools, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(bind_tools, "_require_aligned_mcp_endpoint", lambda _loaded: None)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "session-a",
                "workspacePaths": ["/workspace"],
                "toolCall": {
                    "name": f"mcp_powercontext_powercontext_{operation}",
                    "args": {"selection": {"mode": "all"}},
                },
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools.main(settings=_settings()) == 0
    decision = json.loads(output.getvalue())
    assert decision["decision"] == "ask"
    assert decision["overwrite"]["selection"] == {"mode": "exact", "scope_ids": ["bound-scope"]}


def test_pre_tool_hook_binds_every_mcp_tool_that_takes_a_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def list_tools() -> list[Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return await client.list_tools()

    explicit = bind_tools._HOST_OPERATIONS | bind_tools._CONTROL_OPERATIONS | bind_tools._RESOLVE_OPERATIONS
    scoped = {
        tool.name: set(tool.inputSchema.get("properties", {})) & {"scope_id", "selection"}
        for tool in asyncio.run(list_tools())
        if tool.name not in explicit
    }
    monkeypatch.setattr(bind_tools, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(bind_tools, "_require_aligned_mcp_endpoint", lambda _loaded: None)
    unbound = []
    for name, fields in sorted(scoped.items()):
        if not fields:
            continue
        tool_input = {"scope_id": "agent-selected"} if "scope_id" in fields else {"selection": {"mode": "all"}}
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({
                    "conversationId": "session-a",
                    "workspacePaths": ["/workspace"],
                    "toolCall": {"name": f"mcp_powercontext_powercontext_{name}", "args": tool_input},
                })
            ),
        )
        output = io.StringIO()
        monkeypatch.setattr(sys, "stdout", output)
        assert bind_tools.main(settings=_settings()) == 0
        updated = json.loads(output.getvalue() or "{}").get("overwrite", {})
        if updated.get("scope_id") != "bound-scope" and updated.get("selection") != {
            "mode": "exact",
            "scope_ids": ["bound-scope"],
        }:
            unbound.append(name)

    assert unbound == []


def test_settings_endpoint_bound_insecure_http_consent_and_env_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    approved_url = "http://198.51.100.10:8000"
    other_url = "http://198.51.100.99:8000"
    native_cfg = tmp_path / "powercontext.json"
    native_cfg.write_text(
        json.dumps({"server_url": approved_url, "allow_insecure_http": True}),
        encoding="utf-8",
    )
    clients_cfg = tmp_path / "clients.json"
    clients_cfg.write_text(
        json.dumps({
            "version": 1,
            "hosts": {"antigravity": {"server_url": approved_url, "allow_insecure_http": True}},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr("antigravity_settings._PLUGIN_SETTINGS_PATH", native_cfg)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(clients_cfg))
    for var in (
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL",
        "POWERCONTEXT_CLIENT_SERVER_URL",
        "POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP",
        "POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP",
    ):
        monkeypatch.delenv(var, raising=False)

    accepted = AntigravityPluginSettings.from_environment()
    assert accepted.server_url == approved_url
    assert accepted.allow_insecure_http is True

    # Explicit environment refusal must override saved native + shared consent.
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP", "false")
    with pytest.raises(ValueError, match="loopback"):
        AntigravityPluginSettings.from_environment()

    monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", "false")
    with pytest.raises(ValueError, match="loopback"):
        AntigravityPluginSettings.from_environment()
    monkeypatch.delenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP")

    # Changing endpoint must not inherit saved plaintext HTTP consent.
    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_SERVER_URL", other_url)
    with pytest.raises(ValueError, match="loopback"):
        AntigravityPluginSettings.from_environment()

    monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP", "true")
    explicitly_allowed = AntigravityPluginSettings.from_environment()
    assert explicitly_allowed.server_url == other_url
    assert explicitly_allowed.allow_insecure_http is True


def test_setup_normalizes_bare_mcp_authorization_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from urllib.request import Request, urlopen

    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.system import DiagnosticStatus
    from powercontext.cli.transport import SetupTransport

    expected_header = "Bearer bare-mcp-secret"

    class StrictMcpHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.headers.get("Authorization") != expected_header:
                self.send_error(401)
                return
            body = b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), StrictMcpHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        server_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
        monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))
        monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", raising=False)
        monkeypatch.setenv("POWERCONTEXT_CLIENT_API_TOKEN", "bare-mcp-secret")

        installer = AntigravityInstaller()
        res = installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))
        dest = Path(res["plugin_path"])
        installer.configure(SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=True))

        mcp_entry = json.loads((dest / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["powercontext"]
        assert mcp_entry["headers"]["Authorization"] == expected_header
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.OK

        req = Request(  # noqa: S310 - local test server.
            mcp_entry["url"],
            data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            headers={"Content-Type": "application/json", **mcp_entry["headers"]},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:  # noqa: S310 - local test server.
            assert resp.status == 200
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_pre_invocation_preserves_significant_whitespace_in_prompt_dedup(tmp_path: Path) -> None:
    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({
            "step_index": 3,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": '<USER_REQUEST>\nprint("a b")\n</USER_REQUEST>',
        })
        + "\n",
        encoding="utf-8",
    )

    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
    })
    try:
        base_payload = {
            "conversationId": "c-ws",
            "invocationNum": 0,
            "initialNumSteps": 4,
            "workspacePaths": [workspace.as_uri()],
            "transcriptPath": str(transcript),
        }
        first = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps({**base_payload, "lastUserInput": '<USER_REQUEST>\nprint("a b")\n</USER_REQUEST>'}),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert "Retained server trust policy" in first.stdout

        # In-place edit at the same step_index changing only internal whitespace must recall and capture again.
        transcript.write_text(
            json.dumps({
                "step_index": 3,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": '<USER_REQUEST>\nprint("a  b")\n</USER_REQUEST>',
            })
            + "\n",
            encoding="utf-8",
        )
        second = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps({**base_payload, "lastUserInput": '<USER_REQUEST>\nprint("a  b")\n</USER_REQUEST>'}),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert "Retained server trust policy" in second.stdout

        captured_contents = [body["content"] for path, body in requests if path == "/v1/sources/content"]
        assert captured_contents == ['print("a b")', 'print("a  b")']
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_pre_invocation_emits_diagnostics_in_user_only_metadata(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    diag_item = {
        "component": "powercontext.antigravity.recall",
        "event": "scope_resolve",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))
    monkeypatch.setattr(
        hook,
        "run_user_prompt_submit",
        lambda *_a, **_kw: SimpleNamespace(scope_id=None, context=None, agent_context=None, diagnostics=[diag_item]),
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "conversationId": "c-diag",
                "invocationNum": 0,
                "lastUserInput": "hello",
                "workspacePaths": [str(tmp_path)],
            })
        ),
    )
    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
    assert hook.main() == 0

    parsed = json.loads(capsys.readouterr().out)
    steps = parsed["injectSteps"]
    assert len(steps) == 1
    msg = steps[0]["systemMessage"]
    assert msg["systemMessage"] == ""
    assert json.dumps(diag_item, ensure_ascii=False, separators=(",", ":")) in msg["metadata"]["user_markdown"]


def test_normalize_workspace_path_handles_windows_drive_percent_colon_and_unc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(antigravity_host.os, "name", "nt")
    assert antigravity_host.normalize_workspace_path("file:///c:/Users/alice/my%20repo") == r"c:\Users\alice\my repo"
    assert antigravity_host.normalize_workspace_path("file:///C%3A/Users/alice/my%20repo") == r"C:\Users\alice\my repo"
    assert antigravity_host.normalize_workspace_path("file://localhost/D:/work/repo") == r"D:\work\repo"
    assert (
        antigravity_host.normalize_workspace_path("file://fileserver/team%20share/repo")
        == r"\\fileserver\team share\repo"
    )

    monkeypatch.setattr(antigravity_host.os, "name", "posix")
    assert antigravity_host.normalize_workspace_path("file:///Users/alice/my%20repo") == "/Users/alice/my repo"


@pytest.mark.parametrize("legacy_encoding", ["cp1252", "gbk"])
def test_hooks_preserve_utf8_stdin_and_stdout_under_legacy_codepages(tmp_path: Path, legacy_encoding: str) -> None:
    plugin_copy = tmp_path / f"plugin-{legacy_encoding}"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    captured_requests: list[tuple[str, dict[str, object]]] = []

    class UnicodeHandler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_requests.append((self.path, body))
            status = 200
            if self.path == "/v1/scope-bindings/resolve":
                result: dict[str, object] = {"scope_id": "scp_utf8_123"}
            elif self.path == "/v1/context/prepare":
                text = "历史记忆 Windows 11 中文测试 🚀 €"
                result = {
                    "schema": "powercontext.prepared-context.v1",
                    "status": "ready",
                    "content": text,
                    "content_bytes": len(text.encode("utf-8")),
                }
            elif self.path == "/v1/sources/content":
                status = 202
                result = {
                    "status": "accepted",
                    "source": {"name": "content", "source_id": body["source_id"]},
                    "position": 1,
                }
            else:
                self.send_error(404)
                return
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            self._handle()

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), UnicodeHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / f"plugin-data-{legacy_encoding}"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
        "PYTHONUTF8": "0",
        "PYTHONIOENCODING": legacy_encoding,
    })
    try:
        # 1. Unrelated MCP tool with UTF-8 bytes invalid in cp1252/gbk must pass through as "ask"
        ptu = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/bind_tools.py")],
            input=json.dumps(
                {
                    "conversationId": "c-utf8",
                    "workspacePaths": [workspace.as_uri()],
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "openviking", "ToolName": "find", "Arguments": {"query": "能不能 🚀"}},
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(ptu.stdout.decode("utf-8")) == {"decision": "ask"}

        # 2. PreInvocation with UTF-8 Chinese + emoji recalls and captures losslessly as UTF-8
        pi = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(
                {
                    "conversationId": "c-utf8",
                    "invocationNum": 0,
                    "lastUserInput": "<USER_REQUEST>\n查一下 Windows 中文编码 🚀\n</USER_REQUEST>",
                    "workspacePaths": [workspace.as_uri()],
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            capture_output=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        pi_out = json.loads(pi.stdout.decode("utf-8"))
        injected_msg = pi_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "历史记忆 Windows 11 中文测试 🚀 €" in injected_msg
        captured = [body["content"] for path, body in captured_requests if path == "/v1/sources/content"]
        assert captured == ["查一下 Windows 中文编码 🚀"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_configure_replaces_case_insensitive_authorization_headers_and_doctor_detects_duplicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from http.client import HTTPConnection

    from powercontext.cli.antigravity import AntigravityInstaller
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.system import DiagnosticStatus
    from powercontext.cli.transport import SetupTransport

    expected_headers = ["Bearer fresh-header-v1"]

    class StrictSingleAuthMcpHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            auth_values = self.headers.get_all("Authorization") or []
            if auth_values != [expected_headers[0]] or self.headers.get("X-Custom") != "keep":
                self.send_error(401)
                return
            body = b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
            pass

    def _post_mcp_wire_headers(port: int, headers: dict[str, str]) -> int:
        payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/mcp/")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(payload)))
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders(payload)
            resp = conn.getresponse()
            resp.read()
            return resp.status
        finally:
            conn.close()

    server = ThreadingHTTPServer(("127.0.0.1", 0), StrictSingleAuthMcpHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        server_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
        monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))
        monkeypatch.delenv("POWERCONTEXT_CLIENT_API_TOKEN", raising=False)

        installer = AntigravityInstaller()
        res = installer.install(PluginSource(str(Path(__file__).resolve().parents[2])))
        dest = Path(res["plugin_path"])
        mcp_path = dest / "mcp_config.json"

        # Seed existing mcp_config.json with stale lowercase authorization + custom header.
        seeded = json.loads(mcp_path.read_text(encoding="utf-8"))
        seeded["mcpServers"]["powercontext"]["headers"] = {
            "authorization": "Bearer stale-token",
            "AUTHORIZATION": "Bearer older-token",
            "X-Custom": "keep",
        }
        mcp_path.write_text(json.dumps(seeded, indent=2) + "\n", encoding="utf-8")

        # Duplicate case-variant Authorization keys must be flagged by verify() even before credentials.json exists.
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.FAILED

        # 1. Reconfiguring with a fresh credential removes all case-insensitive authorization keys.
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", "fresh-header-v1")
        installer.configure(SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=True))

        mcp_entry = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]["powercontext"]
        assert mcp_entry["headers"] == {"X-Custom": "keep", "Authorization": "Bearer fresh-header-v1"}
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.OK
        assert _post_mcp_wire_headers(server.server_port, mcp_entry["headers"]) == 200

        # 2. Doctor catches coexist of canonical Authorization + stale lowercase authorization, and lowercase-only drift.
        drifted = json.loads(mcp_path.read_text(encoding="utf-8"))
        drifted["mcpServers"]["powercontext"]["headers"] = {
            "Authorization": "Bearer fresh-header-v1",
            "authorization": "Bearer stale-token",
            "X-Custom": "keep",
        }
        mcp_path.write_text(json.dumps(drifted, indent=2) + "\n", encoding="utf-8")
        assert _post_mcp_wire_headers(server.server_port, drifted["mcpServers"]["powercontext"]["headers"]) == 401
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.FAILED

        lowercase_only = json.loads(mcp_path.read_text(encoding="utf-8"))
        lowercase_only["mcpServers"]["powercontext"]["headers"] = {
            "authorization": "Bearer fresh-header-v1",
            "X-Custom": "keep",
        }
        mcp_path.write_text(json.dumps(lowercase_only, indent=2) + "\n", encoding="utf-8")
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.FAILED

        # 3. Rotating credentials on an existing installation replaces stale headers cleanly.
        expected_headers[0] = "Bearer rotated-header-v2"
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", "rotated-header-v2")
        installer.configure(SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=True))

        rotated_entry = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]["powercontext"]
        assert rotated_entry["headers"] == {"X-Custom": "keep", "Authorization": "Bearer rotated-header-v2"}
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.OK
        assert _post_mcp_wire_headers(server.server_port, rotated_entry["headers"]) == 200

        # 4. Reconfiguring without env var (reusing stored credentials.json) also strips lowercase authorization.
        monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", raising=False)
        stale_again = json.loads(mcp_path.read_text(encoding="utf-8"))
        stale_again["mcpServers"]["powercontext"]["headers"] = {
            "authorization": "Bearer stale-token",
            "X-Custom": "keep",
        }
        mcp_path.write_text(json.dumps(stale_again, indent=2) + "\n", encoding="utf-8")
        installer.configure(SetupTransport(host="antigravity", server_url=server_url, allow_insecure_http=True))

        preserved_entry = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]["powercontext"]
        assert preserved_entry["headers"] == {"X-Custom": "keep", "Authorization": "Bearer rotated-header-v2"}
        assert installer.verify()["mcp_configuration"].status is DiagnosticStatus.OK
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_wakeup_does_not_recapture_prompt_with_trailing_blank_lines(tmp_path: Path) -> None:
    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    transcript = tmp_path / "transcript.jsonl"
    wrapped_prompt = "<USER_REQUEST>\n归档项目\n\n\n清理旧记忆\n\n\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nt=1\n</ADDITIONAL_METADATA>"
    host_last_user_input = "归档项目\n\n\n清理旧记忆"
    transcript.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": wrapped_prompt})
        + "\n",
        encoding="utf-8",
    )

    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
    })
    try:
        first = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps({
                "conversationId": "c-trailing-nl",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": host_last_user_input,
                "workspacePaths": [workspace.as_uri()],
                "transcriptPath": str(transcript),
            }),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert "Retained server trust policy" in first.stdout

        # Model responds and starts a background task; later reactive wakeup arrives with no new user prompt.
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "working"})
                + "\n"
            )

        wakeup = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps({
                "conversationId": "c-trailing-nl",
                "invocationNum": 0,
                "initialNumSteps": 2,
                "lastUserInput": host_last_user_input,
                "workspacePaths": [workspace.as_uri()],
                "transcriptPath": str(transcript),
            }),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        assert json.loads(wakeup.stdout) == {}
        captured_contents = [body["content"] for path, body in requests if path == "/v1/sources/content"]
        assert captured_contents == ["归档项目\n\n\n清理旧记忆"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_replacing_recognized_dev_symlink_preserves_capture_opt_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from powercontext.cli.antigravity import AntigravityInstaller, antigravity_plugin_dir
    from powercontext.cli.installation import PluginSource
    from powercontext.cli.transport import SetupTransport

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "agy-cfg")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "pc-home"))

    dev_checkout = tmp_path / "dev-checkout-plugin"
    shutil.copytree(_PLUGIN_ROOT, dev_checkout, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    (dev_checkout / "powercontext.json").write_text(
        json.dumps({
            "server_url": "http://127.0.0.1:8000",
            "allow_insecure_http": True,
            "capture_prompts": False,
        }),
        encoding="utf-8",
    )
    destination = antigravity_plugin_dir()
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        destination.symlink_to(dev_checkout, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("symbolic links are unavailable in this Windows environment")
        raise

    installer = AntigravityInstaller()
    installer.install(PluginSource(str(repo_root)))
    assert not destination.is_symlink()
    installer.configure(
        SetupTransport(host="antigravity", server_url="http://127.0.0.1:8000", allow_insecure_http=True)
    )
    saved = json.loads((destination / "powercontext.json").read_text(encoding="utf-8"))
    assert saved["capture_prompts"] is False
    assert "prompt_recall" not in saved


def test_unindexed_fallback_dedup_advances_across_turn_boundaries(tmp_path: Path) -> None:
    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server.server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
    })

    def _run(payload: dict[str, object]) -> dict[str, object]:
        completed = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        return json.loads(completed.stdout)

    try:
        # 1. Initial unindexed turn (initialNumSteps=1, invocationNum=0) recalls and captures.
        out1 = _run({
            "conversationId": "c-unindexed-turns",
            "invocationNum": 0,
            "initialNumSteps": 1,
            "lastUserInput": "<USER_REQUEST>\ncontinue\n</USER_REQUEST>",
            "workspacePaths": [workspace.as_uri()],
        })
        assert "injectSteps" in out1
        # Same-turn repeat before model runs still deduplicates.
        assert (
            _run({
                "conversationId": "c-unindexed-turns",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": "<USER_REQUEST>\ncontinue\n</USER_REQUEST>",
                "workspacePaths": [workspace.as_uri()],
            })
            == {}
        )

        # 2. Intervening model invocation (invocationNum=1), then later identical prompt at initialNumSteps=4.
        assert (
            _run({
                "conversationId": "c-unindexed-turns",
                "invocationNum": 1,
                "initialNumSteps": 2,
                "lastUserInput": "continue",
                "workspacePaths": [workspace.as_uri()],
            })
            == {}
        )
        out2 = _run({
            "conversationId": "c-unindexed-turns",
            "invocationNum": 0,
            "initialNumSteps": 4,
            "lastUserInput": "<USER_REQUEST>\ncontinue\n</USER_REQUEST>",
            "workspacePaths": [workspace.as_uri()],
        })
        assert "injectSteps" in out2
        captured_ids = [str(body["source_id"]) for path, body in requests if path == "/v1/sources/content"]
        assert len(captured_ids) == 2
        assert captured_ids[0] != captured_ids[1]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("unusable_transcript", ["missing", "empty"])
def test_pre_invocation_keeps_turn_identity_when_transcript_arrives_late(
    unusable_transcript: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(hook.AntigravityPluginSettings, "from_environment", classmethod(lambda cls: _settings()))
    prompt_ids: list[str] = []

    def _fake_submit(_host: object, event: Any, *_a: object, **_kw: object) -> object:
        prompt_ids.append(event.prompt_id)
        return SimpleNamespace(scope_id="scp_1", context="ctx", agent_context="ctx", diagnostics=[])

    monkeypatch.setattr(hook, "run_user_prompt_submit", _fake_submit)
    monkeypatch.setattr(sys, "argv", ["hook.py", "pre-invocation"])
    user = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\ncontinue\n</USER_REQUEST>"}
    model = {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "done"}

    def _callback(conversation_id: str, initial_num_steps: int | None, *steps: dict[str, str]) -> dict[str, object]:
        transcript = tmp_path / f"{conversation_id}.jsonl"
        if steps:
            lines = [json.dumps({"step_index": index, **step}) + "\n" for index, step in enumerate(steps)]
            transcript.write_text("".join(lines), encoding="utf-8")
        elif unusable_transcript == "empty":
            transcript.write_text("", encoding="utf-8")
        payload: dict[str, object] = {
            "conversationId": conversation_id,
            "invocationNum": 0,
            "lastUserInput": "continue",
            "workspacePaths": [str(tmp_path)],
            "transcriptPath": str(transcript),
        }
        if initial_num_steps is not None:
            payload["initialNumSteps"] = initial_num_steps
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert hook.main() == 0
        return json.loads(capsys.readouterr().out)

    # The host repeats a turn's callback after the transcript has recorded it: no second recall or capture.
    assert "injectSteps" in _callback("c-late", 1)
    assert _callback("c-late", 1, user) == {}
    # The next turn with the same text is still recalled and captured.
    assert "injectSteps" in _callback("c-late", 3, user, model, user)
    # Without initialNumSteps a repeat can't be told from a new turn, so the later identical turn is kept.
    assert "injectSteps" in _callback("c-no-steps", None)
    assert "injectSteps" in _callback("c-no-steps", None, user, model, user)
    assert len(prompt_ids) == len(set(prompt_ids)) == 4


def test_pre_tool_use_denies_when_installed_mcp_url_drifts_from_hook_url(tmp_path: Path) -> None:
    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    try:
        (plugin_copy / "powercontext.json").write_text(
            json.dumps({
                "server_url": f"http://127.0.0.1:{server.server_port}",
                "allow_insecure_http": True,
                "capture_prompts": True,
            }),
            encoding="utf-8",
        )
        mcp_cfg_path = plugin_copy / "mcp_config.json"
        mcp_cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
        mcp_cfg["mcpServers"]["powercontext"]["url"] = "http://127.0.0.1:9999/mcp/"
        mcp_cfg_path.write_text(json.dumps(mcp_cfg), encoding="utf-8")

        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
        }
        env.update({"HOME": str(tmp_path), "PLUGIN_DATA": str(tmp_path / "plugin-data")})
        recorded = json.loads(_FIXTURES.read_text(encoding="utf-8"))
        payload = json.loads(json.dumps(recorded["PreToolUseLazySearch"]).replace("$WORKSPACE_URI", workspace.as_uri()))

        completed = subprocess.run(
            [sys.executable, "-S", str(plugin_copy / "hooks/bind_tools.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=plugin_copy,
            check=True,
            timeout=15,
        )
        decision = json.loads(completed.stdout)
        assert decision["decision"] == "deny"
        assert "Hook and MCP Server URLs differ" in decision["reason"]
        assert "overwrite" not in decision
        assert requests == []
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_bind_tools_import_failure_allows_other_mcp_servers_and_denies_powercontext(tmp_path: Path) -> None:
    broken_plugin = tmp_path / "broken-plugin"
    shutil.copytree(_PLUGIN_ROOT, broken_plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    (broken_plugin / "antigravity_settings.py").unlink()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)})

    def _run(payload: dict[str, object]) -> dict[str, object]:
        completed = subprocess.run(
            [sys.executable, "-S", str(broken_plugin / "hooks/bind_tools.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=broken_plugin,
            check=True,
            timeout=10,
        )
        return json.loads(completed.stdout)

    assert _run({
        "toolCall": {
            "name": "call_mcp_tool",
            "args": {"ServerName": "other_mcp_server", "ToolName": "ping", "Arguments": {}},
        }
    }) == {"decision": "ask"}
    assert _run({"toolCall": {"name": "mcp_other_ping", "args": {}}}) == {"decision": "ask"}
    assert (
        _run({
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "powercontext_powercontext", "ToolName": "search_memory", "Arguments": {}},
            }
        })["decision"]
        == "deny"
    )
    assert _run({"toolCall": {"name": "mcp_powercontext_search_memory", "args": {}}})["decision"] == "deny"
    assert _run({})["decision"] == "deny"


_QUOTE_META_INTRO = (
    "The current local time is: 2026-12-27T00:00:00Z.\n\n"
    "The user has mentioned some items in the form @[ITEM]. Here is extra information about the items "
    "that were mentioned by the user, in the order that they appear:\n\n"
)


def _wrap_quote_meta(req: str, meta_body: str) -> str:
    return f"<USER_REQUEST>\n{req}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n{meta_body}\n</ADDITIONAL_METADATA>"


def _copy_plugin_and_env(tmp_path: Path, server_port: int, *, auth: str | None = None) -> tuple[Path, dict[str, str]]:
    plugin_copy = tmp_path / "plugin"
    shutil.copytree(_PLUGIN_ROOT, plugin_copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(tmp_path),
        "PLUGIN_DATA": str(tmp_path / "plugin-data"),
        "POWERCONTEXT_ANTIGRAVITY_SERVER_URL": f"http://127.0.0.1:{server_port}",
        "POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS": "true",
    })
    if auth is not None:
        env["POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION"] = auth
    return plugin_copy, env


def _run_pre_invocation_stdlib(
    plugin_copy: Path, payload: dict[str, object], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-S", str(plugin_copy / "hooks/hook.py"), "pre-invocation"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        env=env,
        cwd=plugin_copy,
        check=True,
        timeout=15,
    )


def test_stdlib_desktop_quote_fixtures_reach_recall_and_capture_without_dup(tmp_path: Path) -> None:
    recorded = json.loads(_FIXTURES.read_text(encoding="utf-8"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    plugin_copy, env = _copy_plugin_and_env(tmp_path, server.server_port)

    expected_by_case = {
        "DesktopQuoteOne": (
            "Keep this step. \n\n> Install the rename helper and stop gate alongside the rules?\n\n looks good to enable too.",
            "2026-12-25T23:57:56-08:00",
        ),
        "DesktopQuoteTwo": (
            "First item: \n\n> Issue A: local HTML preview avoids running the frontend bundle step.\n\n can we skip the build step?\n\n"
            "> Issue B: shard timeout during the 18:01-18:30 window.\n\n also happens often.",
            "2026-12-25T20:34:39+08:00",
        ),
    }

    try:
        for case_name, (expected_text, timestamp_marker) in expected_by_case.items():
            case = recorded[case_name]
            case_dir = tmp_path / case_name
            case_dir.mkdir()
            compact = case_dir / "transcript.jsonl"
            full = case_dir / "transcript_full.jsonl"
            compact.write_text(
                json.dumps({
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "truncated_fields": ["content"],
                })
                + "\n",
                encoding="utf-8",
            )
            full.write_text(json.dumps(case["transcriptStep"], ensure_ascii=False) + "\n", encoding="utf-8")
            payload = {
                **case["preInvocation"],
                "workspacePaths": [workspace.as_uri()],
                "transcriptPath": str(compact),
            }

            requests.clear()
            first = _run_pre_invocation_stdlib(plugin_copy, payload, env)
            assert "injectSteps" in json.loads(first.stdout)
            assert [p for p, _ in requests] == [
                "/v1/scope-bindings/resolve",
                "/v1/context/prepare",
                "/v1/sources/content",
            ]
            prepare_body = requests[1][1]
            capture_body = requests[2][1]
            assert prepare_body["query"] == expected_text
            assert capture_body["content"] == expected_text
            metadata = cast("dict[str, object]", capture_body["metadata"])
            assert metadata["turn_id"] == f"ag-{payload['conversationId']}:1"
            assert timestamp_marker not in str(prepare_body["query"])
            assert timestamp_marker not in str(capture_body["content"])

            # Repeated callback for the same turn and reactive wakeup after MODEL must not recall or capture again.
            requests.clear()
            repeat = _run_pre_invocation_stdlib(plugin_copy, payload, env)
            assert json.loads(repeat.stdout) == {}
            assert requests == []

            with full.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "done"})
                    + "\n"
                )
            wakeup = _run_pre_invocation_stdlib(plugin_copy, {**payload, "initialNumSteps": 2}, env)
            assert json.loads(wakeup.stdout) == {}
            assert requests == []

        # Delayed transcript arriving between two invocationNum=0 callbacks of the same turn still deduplicates.
        late_dir = tmp_path / "late-transcript"
        late_dir.mkdir()
        late_transcript = late_dir / "transcript_full.jsonl"
        late_payload = {
            **recorded["DesktopQuoteOne"]["preInvocation"],
            "conversationId": "55555555-6666-7777-8888-999999999999",
            "workspacePaths": [workspace.as_uri()],
            "transcriptPath": str(late_transcript),
        }
        requests.clear()
        first_late = _run_pre_invocation_stdlib(plugin_copy, late_payload, env)
        assert "injectSteps" in json.loads(first_late.stdout)
        assert requests[2][1]["content"] == "Keep this step. @[Quote] looks good to enable too."

        late_transcript.write_text(
            json.dumps(recorded["DesktopQuoteOne"]["transcriptStep"], ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        requests.clear()
        repeat_late = _run_pre_invocation_stdlib(plugin_copy, late_payload, env)
        assert json.loads(repeat_late.stdout) == {}
        assert requests == []
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_quote_resolution_excludes_non_quote_metadata_and_handles_payload_source(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    plugin_copy, env = _copy_plugin_and_env(tmp_path, server.server_port)

    raw_payload_prompt = (
        _wrap_quote_meta(
            "建议先做@[Quote] 即可 /goal 看下 @[Quote]",
            f"{_QUOTE_META_INTRO}"
            "/goal is a [Slash Command]:\n"
            "SLASH_ONLY_MARKER_SHOULD_NOT_LEAK\n"
            "@[Quote] is a [Text Block]:\n"
            "Para 1 mentions @[Quote] and <ADDITIONAL_METADATA> inline\n\n"
            "Para 2 keeps indentation\n"
            "@[repo#1:title] is a [Link]:\n"
            "LINK_ONLY_MARKER_SHOULD_NOT_LEAK\n"
            '@[conversation:"old"] is a [Conversation]:\n'
            "CONV_ONLY_MARKER_SHOULD_NOT_LEAK\n"
            "@[/tmp/spec.md] is a [File]:\n"
            "FILE_ONLY_MARKER_SHOULD_NOT_LEAK\n"
            "@[Quote] is a [Text Block]:\n"
            "Second quoted block\n\n"
            "The user has uploaded 1 image(s):\n"
            "- /tmp/UPLOADED_IMAGE_MARKER.png\n"
            "You can embed this image in an artifact if you need the USER to review it.\n\n"
            "The user's current state is as follows:\n"
            "Active Document: ACTIVE_DOC_MARKER",
        )
        + "\n<USER_SETTINGS_CHANGE>\nSETTINGS_ONLY_MARKER\n</USER_SETTINGS_CHANGE>"
    )
    expected = (
        "建议先做\n\n"
        "> Para 1 mentions @[Quote] and <ADDITIONAL_METADATA> inline\n"
        "> \n"
        "> Para 2 keeps indentation\n\n"
        " 即可 /goal 看下 \n\n"
        "> Second quoted block"
    )
    try:
        completed = _run_pre_invocation_stdlib(
            plugin_copy,
            {
                "conversationId": "c-meta-filter",
                "invocationNum": 0,
                "lastUserInput": raw_payload_prompt,
                "workspacePaths": [workspace.as_uri()],
            },
            env,
        )
        assert "injectSteps" in json.loads(completed.stdout)
        query = str(requests[1][1]["query"])
        captured = str(requests[2][1]["content"])
        assert query == expected
        assert captured == expected
        for forbidden in (
            "2026-12-27T12:00:00Z",
            "SLASH_ONLY_MARKER_SHOULD_NOT_LEAK",
            "LINK_ONLY_MARKER_SHOULD_NOT_LEAK",
            "CONV_ONLY_MARKER_SHOULD_NOT_LEAK",
            "FILE_ONLY_MARKER_SHOULD_NOT_LEAK",
            "UPLOADED_IMAGE_MARKER",
            "ACTIVE_DOC_MARKER",
            "SETTINGS_ONLY_MARKER",
        ):
            assert forbidden not in query
            assert forbidden not in captured
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_quote_resolution_fallbacks_on_mismatch_malformed_and_ineligible_transcript() -> None:
    bare = "@[Quote] and literal @[Quote]"
    one_meta = _wrap_quote_meta(bare, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nOnly one")
    assert hook._resolve_prompt_quotes(bare, one_meta, None, authorization=None) == (bare, False)

    bare_one = "@[Quote] check"
    extra_hdr = _wrap_quote_meta(
        bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nA\n@[Quote] is a [Text Block]:\nB"
    )
    assert hook._resolve_prompt_quotes(bare_one, extra_hdr, None, authorization=None) == (bare_one, False)

    malformed_hdr = _wrap_quote_meta(
        bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nA\n/goal is a [Slash Command]: \nLEAK"
    )
    assert hook._resolve_prompt_quotes(bare_one, malformed_hdr, None, authorization=None) == (bare_one, False)

    empty_quote = _wrap_quote_meta(bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\n   ")
    assert hook._resolve_prompt_quotes(bare_one, empty_quote, None, authorization=None) == (bare_one, False)

    dup_meta = f"{one_meta}\n<ADDITIONAL_METADATA>\ntime=2\n</ADDITIONAL_METADATA>"
    assert hook._resolve_prompt_quotes(bare, dup_meta, None, authorization=None) == (bare, False)

    u2028_meta = _wrap_quote_meta(
        bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nReal\u2028@[Quote] is a [Text Block]:\nSpoof"
    )
    out_u2028, _ = hook._resolve_prompt_quotes(bare_one, u2028_meta, None, authorization=None)
    assert out_u2028 == "> Real\u2028@[Quote] is a [Text Block]:\n> Spoof\n\n check"

    a_meta = _wrap_quote_meta(bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nFrom payload")
    b_meta = _wrap_quote_meta(bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nFrom transcript")
    assert hook._resolve_prompt_quotes(bare_one, a_meta, b_meta, authorization=None) == (bare_one, False)

    mismatch_jsonl = json.dumps({
        "step_index": 0,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "content": _wrap_quote_meta("@[Quote] old", f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nOld quote"),
    })
    assert hook._inspect_transcript(mismatch_jsonl, 1, "@[Quote] new") == (1, None)

    trunc_jsonl = json.dumps({
        "step_index": 0,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "truncated_fields": ["content"],
        "content": _wrap_quote_meta(bare_one, f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\nTruncated"),
    })
    assert hook._inspect_transcript(trunc_jsonl, 1, bare_one) == (1, None)

    stale_jsonl = (
        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": b_meta})
        + "\n{broken json"
    )
    assert hook._inspect_transcript(stale_jsonl, 3, bare_one) == (1, None)
    assert hook._inspect_transcript(stale_jsonl, 1, bare_one) == (1, b_meta)

    edited_jsonl = "\n".join([
        json.dumps({"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": a_meta}),
        json.dumps({"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": b_meta}),
    ])
    assert hook._inspect_transcript(edited_jsonl, 6, bare_one) == (6, b_meta)


def test_quote_resolution_utf8_byte_budgets_and_water_filling() -> None:
    from powercontext_lifecycle.prepared_context import bounded_recall_query

    def _run(req: str, quotes: list[str]) -> str:
        items = "\n".join(f"@[Quote] is a [Text Block]:\n{q}" for q in quotes)
        raw = _wrap_quote_meta(req, f"{_QUOTE_META_INTRO}{items}")
        out, redacted = hook._resolve_prompt_quotes(req, raw, None, authorization=None)
        assert redacted is False
        return out

    exact = _run("@[Quote]", ["a" * 2046])
    assert exact == "> " + "a" * 2046
    assert len(exact.encode("utf-8")) == 2048

    over = _run("@[Quote]", ["a" * 2047])
    assert over == "> " + "a" * 2043 + "\u2026"
    assert len(over.encode("utf-8")) == 2048

    dense = "x\n" * 1023 + "xx"
    two_dense = _run("USER\n\n@[Quote]\n\n@[Quote]", [dense, dense])
    blocks = two_dense.split("\n\n")[1:]
    assert len(blocks) == 2
    for block in blocks:
        assert len(block.encode("utf-8")) <= 2048
        assert block.endswith("\u2026")
        assert all(line.startswith("> ") for line in block.split("\n"))
    assert len(two_dense.encode("utf-8")) <= 4096 + len(b"USER\n\n\n\n")
    assert "USER" in bounded_recall_query(two_dense)

    unicode_out = _run("@[Quote]", ["中文🚀" * 400])
    assert len(unicode_out.encode("utf-8")) <= 2048
    assert unicode_out.endswith("\u2026")

    three_long = _run("@[Quote]@[Quote]@[Quote]", ["a" * 3000, "b" * 3000, "c" * 3000])
    assert len(three_long.encode("utf-8")) == 4096
    assert [len(b.encode("utf-8")) for b in three_long.split("\n\n")] == [1364, 1364, 1364]

    two_long_one_short = _run("@[Quote]@[Quote]@[Quote]", ["a" * 3000, "b" * 3000, "c"])
    assert len(two_long_one_short.encode("utf-8")) == 4096
    assert [len(b.encode("utf-8")) for b in two_long_one_short.split("\n\n")] == [2044, 2045, 3]

    many_req = "@[Quote]" * 900
    assert _run(many_req, ["z"] * 900) == many_req


def test_pre_invocation_quote_privacy_scrubs_multiline_and_clipped_secrets(tmp_path: Path) -> None:
    corpus_path = Path(__file__).resolve().parents[1] / "fixtures" / "automatic_prompt_privacy.json"
    cases = {c["id"]: c for c in json.loads(corpus_path.read_text(encoding="utf-8"))["cases"]}
    known_case = cases["known-server-token"]
    known_auth = str(known_case["authorization"])
    known_value = known_auth.split(" ", 1)[1]
    clipped_known_quote = ("z" * 2030) + known_value + "tail"

    scenarios = [
        ("yaml", cases["yaml-continuation-value"]["prompt"], "synthetic-value-2084"),
        ("folded-cookie", cases["placeholder-header-folded-cookie"]["prompt"], "synthetic-value-2084"),
        ("folded-auth", cases["folded-authorization-header"]["prompt"], "synthetic-value-2084"),
        ("clipped-known", clipped_known_quote, known_value[:10]),
    ]

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    requests: list[tuple[str, dict[str, object]]] = []
    server, thread = _start_scripted_server(requests)
    plugin_copy, env = _copy_plugin_and_env(tmp_path, server.server_port, auth=known_auth)

    try:
        for cid, secret_quote, leak_fragment in scenarios:
            requests.clear()
            raw = _wrap_quote_meta(
                "@[Quote] explain this config", f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\n{secret_quote}"
            )
            completed = _run_pre_invocation_stdlib(
                plugin_copy,
                {
                    "conversationId": f"c-priv-{cid}",
                    "invocationNum": 0,
                    "lastUserInput": raw,
                    "workspacePaths": [workspace.as_uri()],
                },
                env,
            )
            assert "injectSteps" in json.loads(completed.stdout)
            assert [p for p, _ in requests] == ["/v1/scope-bindings/resolve", "/v1/context/prepare"]
            query = str(requests[1][1]["query"])
            assert "[REDACTED]" in query
            assert leak_fragment not in query
            diag_lines = [json.loads(line) for line in completed.stderr.splitlines() if line.strip()]
            sensitive_events = [d for d in diag_lines if d.get("reason") == "sensitive_content"]
            assert len(sensitive_events) == 1
            assert sensitive_events[0]["event"] == "capture_source"
            assert sensitive_events[0]["outcome"] == "skipped"

        requests.clear()
        both_raw = _wrap_quote_meta(
            "@[Quote] deploy with sk-1234567890abcdef123456",
            f"{_QUOTE_META_INTRO}@[Quote] is a [Text Block]:\n{cases['yaml-continuation-value']['prompt']}",
        )
        completed_both = _run_pre_invocation_stdlib(
            plugin_copy,
            {
                "conversationId": "c-priv-both",
                "invocationNum": 0,
                "lastUserInput": both_raw,
                "workspacePaths": [workspace.as_uri()],
            },
            env,
        )
        assert [p for p, _ in requests] == ["/v1/scope-bindings/resolve", "/v1/context/prepare"]
        diag_both = [json.loads(line) for line in completed_both.stderr.splitlines() if line.strip()]
        assert len([d for d in diag_both if d.get("reason") == "sensitive_content"]) == 1
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
