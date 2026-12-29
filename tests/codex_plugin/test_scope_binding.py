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
import io
import json
import os
import shutil
import subprocess
import sys
import time
from http.client import BadStatusLine, HTTPMessage
from pathlib import Path
from types import ModuleType
from urllib.error import HTTPError, URLError

import pytest
from fastmcp import Client

from powercontext.http._generated import operations as generated_operations
from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server
from tests.codex_plugin.lifecycle import codex_server as codex_server
from tests.codex_plugin.lifecycle import lifecycle_server as lifecycle_server
from tests.lifecycle_support import BIND, CLEAR, RESOLVE, Reply, run_hook


def _operations_with_scope_mode(scope_mode: str) -> frozenset[str]:
    return frozenset(
        value.operation_id
        for value in vars(generated_operations).values()
        if isinstance(value, generated_operations.Operation) and value.scope_mode == scope_mode
    )


PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "integrations" / "codex" / "plugins" / "powercontext"
CURRENT_OPERATIONS = _operations_with_scope_mode("current")
SELECTION_OPERATIONS = _operations_with_scope_mode("selection")


SESSION = {"integration": "codex", "kind": "session", "external_id": "session-a"}


def _payload(tool="search_memory", tool_input=None):
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "session-a",
        "cwd": "/workspace",
        "tool_name": f"mcp__powercontext__{tool}",
        "tool_input": {"query": "current state"} if tool_input is None else tool_input,
    }


def _decision(module, tool="search_memory", tool_input=None):
    output, err = run_hook(module, _payload(tool, tool_input))
    assert not err
    return json.loads(output)["hookSpecificOutput"]


@pytest.fixture
def bound_hook(bind_tools_module, monkeypatch):
    # Keep the operation matrix independent of the network. The lookup and retry cases use HTTP below.
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    return bind_tools_module


@pytest.mark.parametrize("tool_input", [{}, {"scope_id": "agent-selected"}], ids=["omitted", "supplied"])
@pytest.mark.parametrize("operation", sorted(CURRENT_OPERATIONS))
def test_pre_tool_hook_binds_every_current_scope_operation(bound_hook, operation, tool_input):
    if tool_input and operation in {"continue_handoff", "acknowledge_handoff"}:
        tool_input = {"scope_id": "bound-scope"}
    result = _decision(bound_hook, operation, tool_input)
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"]["scope_id"] == "bound-scope"


@pytest.mark.parametrize("operation", sorted(SELECTION_OPERATIONS))
@pytest.mark.parametrize("tool_input", [{}, {"selection": {"mode": "all"}}], ids=["omitted", "supplied"])
def test_pre_tool_hook_binds_every_selection_scope_operation(bound_hook, operation, tool_input):
    result = _decision(bound_hook, operation, tool_input)
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"]["selection"] == {"mode": "exact", "scope_ids": ["bound-scope"]}


def test_pre_tool_hook_binds_every_mcp_tool_that_takes_a_scope(bound_hook):
    async def list_tools():
        async with Client(create_mcp_server(create_app())) as client:
            return await client.list_tools()

    explicit = {
        "create_scope",
        "get_scope",
        "list_scopes",
        "publish_artifact",
        "set_scope_binding",
        "clear_scope_binding",
        "resolve_scope_binding",
    }
    for tool in asyncio.run(list_tools()):
        if tool.name in explicit:
            continue
        fields = tool.inputSchema.get("properties", {})
        if "scope_id" in fields:
            payload = {"scope_id": "agent-selected"}
        elif "selection" in fields:
            payload = {"selection": {"mode": "all"}}
        else:
            continue
        result = _decision(bound_hook, tool.name, payload)
        if tool.name in {"continue_handoff", "acknowledge_handoff"}:
            assert result["permissionDecision"] == "deny"
            assert "updatedInput" not in result
            continue
        updated = result["updatedInput"]
        assert updated.get("scope_id") == "bound-scope" or updated.get("selection") == {
            "mode": "exact",
            "scope_ids": ["bound-scope"],
        }, tool.name


@pytest.mark.parametrize("operation", ["continue_handoff", "acknowledge_handoff"])
def test_pre_tool_hook_does_not_move_handoff_to_a_different_scope(bound_hook, operation):
    result = _decision(bound_hook, operation, {"scope_id": "package-scope", "selection": "prepared"})
    assert result["permissionDecision"] == "deny"
    assert "updatedInput" not in result


@pytest.mark.parametrize("operation", ["continue_handoff", "acknowledge_handoff"])
def test_handoff_preserves_the_exact_resolved_scope(codex_server, bind_tools_module, operation):
    scope_id = " 项目 space "
    codex_server.routes[RESOLVE] = Reply(200, {"scope_id": scope_id})
    payload = {"scope_id": scope_id, "selection": "prepared"}
    result = _decision(bind_tools_module, operation, payload)
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"] == payload
    changed = _decision(bind_tools_module, operation, dict(payload, scope_id=scope_id.strip()))
    assert changed["permissionDecision"] == "deny"


def test_pre_tool_hook_uses_current_session_for_control_and_resolution(bind_tools_module, tmp_path):
    foreign = {"integration": "other", "kind": "session", "external_id": "session-b"}
    control = _decision(bind_tools_module, "set_scope_binding", {"key": foreign, "scope_id": "target-scope"})
    assert control["updatedInput"] == {"key": SESSION, "scope_id": "target-scope"}
    payload = _payload("resolve_scope_binding", {"explicit_scope_id": "agent-selected", "binding_keys": [foreign]})
    output, _ = run_hook(bind_tools_module, dict(payload, cwd=str(tmp_path)))
    updated = json.loads(output)["hookSpecificOutput"]["updatedInput"]
    assert updated["explicit_scope_id"] is None
    session, shared, legacy = updated["binding_keys"]
    assert session == SESSION
    assert shared["kind"] == "workspace"
    assert shared["integration"] == "shared"
    assert legacy == dict(shared, integration="codex")


def test_pre_tool_hook_preserves_explicit_publication_boundaries(bind_tools_module):
    payload = {
        "source": {
            "scope_id": "source-scope",
            "artifact": {"family": "handoff", "artifact_id": "handoff", "revision": 3},
        },
        "target_scope_id": "target-scope",
        "idempotency_key": "handoff-3",
    }
    result = _decision(bind_tools_module, "publish_artifact", payload)
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"] == payload


@pytest.mark.parametrize(
    ("tool", "payload", "expected"),
    [
        (
            "remember_memory",
            {"scope_id": "agent-selected", "kind": "decision", "text": "Use Scope binding."},
            {"scope_id": "scope:test", "kind": "decision", "text": "Use Scope binding."},
        ),
        (
            "get_handoff_report",
            {"selection": {"mode": "all"}, "format": "json"},
            {"selection": {"mode": "exact", "scope_ids": ["scope:test"]}, "format": "json"},
        ),
        (
            "search_memory",
            {"scope_id": None, "query": "current state"},
            {"scope_id": "scope:test", "query": "current state"},
        ),
    ],
)
def test_pre_tool_hook_recovers_only_the_current_session_scope(
    codex_server, bind_tools_module, tool, payload, expected
):
    def resolve(request):
        return Reply(503, {}) if len(codex_server.requests) == 1 else Reply(200, {"scope_id": "scope:test"})

    codex_server.routes[RESOLVE] = resolve
    result = _decision(bind_tools_module, tool, payload)
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"] == expected
    first, retry = codex_server.bodies(RESOLVE)
    assert first == retry
    assert first["binding_keys"][0] == SESSION
    assert not codex_server.bodies(BIND)


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (401, None, "401"),
        (403, None, "lacks permission"),
        (404, "scope_not_found", "No Scope matched"),
        (409, "scope_binding_target_missing", "missing Scope"),
        (422, None, "HTTP 422"),
        (500, None, "HTTP 500"),
        (502, None, "HTTP 502"),
        (503, None, "HTTP 503"),
        (504, None, "HTTP 504"),
        (404, "unrelated", "HTTP 404"),
    ],
)
def test_failed_scope_lookup_denies_without_disclosing_server_content(
    codex_server, bind_tools_module, status, code, reason
):
    codex_server.routes[RESOLVE] = Reply(status, {"error": {"code": code, "message": "private detail"}})
    result = _decision(bind_tools_module)
    assert result["permissionDecision"] == "deny"
    message = result["permissionDecisionReason"]
    assert reason in message
    assert str(status) in message
    assert "private" not in message
    assert len(codex_server.requests) == (2 if status in {502, 503, 504} else 1)


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (Reply(200, b"not JSON"), "invalid response"),
        (Reply(200, {"scope_id": ""}), "invalid response"),
        (Reply(200, {"scope_id": "　 "}), "invalid response"),
        (Reply(200, {"scope_id": "😀" * 257}), "invalid response"),
        (Reply(403, b'{"error":', truncated="content-length"), "unavailable"),
    ],
)
def test_bad_scope_response_denies_without_retry(codex_server, bind_tools_module, reply, reason):
    codex_server.routes[RESOLVE] = reply
    result = _decision(bind_tools_module)
    assert result["permissionDecision"] == "deny"
    assert reason in result["permissionDecisionReason"]
    assert len(codex_server.requests) == 1


@pytest.mark.parametrize("failure", [TimeoutError("private"), URLError(TimeoutError("private"))])
def test_pre_tool_hook_reports_a_lookup_timeout(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    failure: OSError,
) -> None:
    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(scope_binding_client, "open_bounded", fail)
    result = _decision(bind_tools_module)
    assert result["permissionDecision"] == "deny"
    assert "timed out" in str(result["permissionDecisionReason"])
    assert "private" not in str(result["permissionDecisionReason"])


@pytest.mark.parametrize("status", [403, 502])
def test_pre_tool_hook_reports_timeout_reading_error_body(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    class StalledBody(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise TimeoutError("private")

    def fail(*_args, **_kwargs):
        raise HTTPError("http://private/resolve", status, "private", HTTPMessage(), StalledBody())

    monkeypatch.setattr(scope_binding_client, "open_bounded", fail)
    result = _decision(bind_tools_module)

    assert result["permissionDecision"] == "deny"
    assert "timed out" in str(result["permissionDecisionReason"])
    assert "private" not in str(result["permissionDecisionReason"])


def test_pre_tool_hook_reports_timeout_before_dispatch(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0

    def slow_workspace_locations(cwd, **_kwargs):
        nonlocal now
        now += 0.6
        return [(Path(cwd), Path(cwd))]

    monkeypatch.setenv("POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS", "0.25")
    monkeypatch.setattr(bind_tools_module, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "workspace_locations", slow_workspace_locations)
    monkeypatch.setattr(
        scope_binding_client, "open_bounded", lambda *_args, **_kwargs: pytest.fail("unexpected request")
    )
    result = _decision(bind_tools_module)

    assert result["permissionDecision"] == "deny"
    assert "timed out" in str(result["permissionDecisionReason"])


@pytest.mark.parametrize("error", [RuntimeError("private"), BadStatusLine("SSH-2.0-private")])
def test_unexpected_binding_failure_still_denies(bind_tools_module, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", fail)
    result = _decision(bind_tools_module)
    assert result["permissionDecision"] == "deny"
    assert "could not resolve" in result["permissionDecisionReason"]
    assert "private" not in result["permissionDecisionReason"]


@pytest.mark.parametrize("missing", [None, "session_id", "cwd", "tool_input"])
def test_pre_tool_hook_denies_invalid_payloads(bind_tools_module, missing):
    payload = _payload()
    if missing:
        del payload[missing]
    output, _ = run_hook(bind_tools_module, payload if missing else [])
    assert json.loads(output)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "payload",
    [
        dict(_payload(), tool_name="mcp__other__search_memory"),
        _payload("pc_source_runners", {"scope_id": None}),
        _payload("pc_source_runners", {}),
        _payload("future_selection_tool", {"selection": None}),
    ],
)
def test_unscoped_and_other_tools_are_untouched(bind_tools_module, payload):
    assert run_hook(bind_tools_module, payload) == ("", "")


# A non-ASCII call read under an ASCII locale must not turn the load failure into an undecided exit.
@pytest.mark.parametrize("query", ["current state", "état courant"])
def test_pre_tool_hook_denies_when_the_plugin_cannot_load(query: str, tmp_path: Path) -> None:
    plugin = tmp_path / "powercontext"
    shutil.copytree(PLUGIN_ROOT, plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    (plugin / "powercontext_lifecycle" / "scope_binding.py").write_text('raise ImportError("synthetic load failure")\n')
    payload = {**_payload(), "tool_input": {"query": query}}

    completed = subprocess.run(
        [sys.executable, str(plugin / "hooks" / "bind_tools.py")],
        input=json.dumps(payload, ensure_ascii=False).encode(),
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    assert json.loads(completed.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_tool_hook_resolves_within_the_host_timeout(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hook still resolving at the host deadline is killed without a decision, and Codex runs the call unbound."""
    configuration = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    host_timeout = configuration["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
    monkeypatch.setenv("POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS", str(host_timeout * 3))
    remaining: list[float] = []

    def resolve(*_args: object, deadline: float, **_kwargs: object) -> str:
        remaining.append(deadline - time.monotonic())
        return "bound-scope"

    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", resolve)
    result = _decision(bind_tools_module)

    assert result["permissionDecision"] == "allow"
    # The hook's process start-up and its output also have to fit inside the host timeout.
    assert 0 < remaining[0] <= host_timeout - 2


def test_workspace_cli_binds_and_clears_both_keys_before_resolving(codex_server, scope_module, tmp_path, capsys):
    args = ["--cwd", str(tmp_path)]
    assert scope_module.main([*args, "--bind-scope", "scope:test"]) == 0
    assert capsys.readouterr().out.strip() == "scope:test"
    (binding,) = codex_server.requests
    key = {
        "integration": "shared",
        "kind": "workspace",
        "external_id": hashlib.sha256(os.fsencode(tmp_path.resolve())).hexdigest(),
    }
    assert (binding.method, binding.path, binding.body) == ("PUT", BIND, {"key": key, "scope_id": "scope:test"})
    codex_server.routes[CLEAR] = Reply(200, {"cleared": True})
    codex_server.routes[RESOLVE] = Reply(200, {"scope_id": "scope:default"})
    assert scope_module.main([*args, "--clear-scope"]) == 0
    assert capsys.readouterr().out.strip() == "scope:default"
    assert codex_server.bodies(CLEAR) == [{"key": key}, {"key": dict(key, integration="codex")}]
    assert codex_server.requests[-1].path == RESOLVE
    assert all(k["kind"] == "workspace" for k in codex_server.requests[-1].body["binding_keys"])
