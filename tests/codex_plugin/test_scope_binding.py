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
from typing import Any
from urllib.error import HTTPError, URLError

import pytest
from fastmcp import Client

from powercontext.http._generated import operations as generated_operations
from powercontext.server.app import create_app
from powercontext.server.mcp import create_mcp_server
from tests.git_worktree_support import (
    ScopeBindings,
    check_shared_workspace_precedence,
    check_worktree_fallback,
    make_git_layout,
)


def _operations_with_scope_mode(scope_mode: str) -> frozenset[str]:
    return frozenset(
        value.operation_id
        for value in vars(generated_operations).values()
        if isinstance(value, generated_operations.Operation) and value.scope_mode == scope_mode
    )


PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "integrations" / "codex" / "plugins" / "powercontext"
CURRENT_OPERATIONS = _operations_with_scope_mode("current")
SELECTION_OPERATIONS = _operations_with_scope_mode("selection")


def test_pre_tool_hook_overwrites_agent_scope_with_session_binding(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bind_tools_module,
        "resolve_scope_id",
        lambda _host, _cwd, *, session_id, **_kwargs: f"scope-for-{session_id}",
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": "mcp__powercontext__remember_memory",
                "tool_input": {"scope_id": "agent-selected", "kind": "decision", "text": "Use Scope binding."},
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    result = json.loads(output.getvalue())["hookSpecificOutput"]
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"]["scope_id"] == "scope-for-session-a"
    assert result["updatedInput"]["text"] == "Use Scope binding."


@pytest.mark.parametrize("tool_input", [{}, {"scope_id": "agent-selected"}], ids=["omitted", "supplied"])
@pytest.mark.parametrize("operation", sorted(CURRENT_OPERATIONS))
def test_pre_tool_hook_binds_every_current_scope_operation(
    operation: str,
    tool_input: dict[str, str],
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_input = (
        {"scope_id": "bound-scope"}
        if tool_input and operation in {"continue_handoff", "acknowledge_handoff"}
        else tool_input
    )
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": f"mcp__powercontext__{operation}",
                "tool_input": payload_input,
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated["scope_id"] == "bound-scope"


@pytest.mark.parametrize("operation", sorted(SELECTION_OPERATIONS))
def test_pre_tool_hook_binds_every_selection_scope_operation(
    operation: str,
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": f"mcp__powercontext__{operation}",
                "tool_input": {"selection": {"mode": "all"}},
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated["selection"] == {"mode": "exact", "scope_ids": ["bound-scope"]}


def test_pre_tool_hook_binds_every_mcp_tool_that_takes_a_scope(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool whose Scope the hook leaves to the Agent could read or write a Scope the Session is not bound to."""

    async def list_tools() -> list[Any]:
        async with Client(create_mcp_server(create_app())) as client:
            return await client.list_tools()

    explicit = (
        bind_tools_module._HOST_OPERATIONS
        | bind_tools_module._CONTROL_OPERATIONS
        | bind_tools_module._RESOLVE_OPERATIONS
    )
    scoped = {
        tool.name: set(tool.inputSchema.get("properties", {})) & {"scope_id", "selection"}
        for tool in asyncio.run(list_tools())
        if tool.name not in explicit
    }
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    unbound = []
    for name, fields in sorted(scoped.items()):
        if not fields:
            continue
        tool_input = {"scope_id": "agent-selected"} if "scope_id" in fields else {"selection": {"mode": "all"}}
        payload = {"session_id": "session-a", "cwd": "/workspace", "tool_name": f"mcp__powercontext__{name}"}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**payload, "tool_input": tool_input})))
        output = io.StringIO()
        monkeypatch.setattr(sys, "stdout", output)
        assert bind_tools_module.main() == 0
        decision = json.loads(output.getvalue() or "{}").get("hookSpecificOutput", {})
        if name in {"continue_handoff", "acknowledge_handoff"}:
            assert decision.get("permissionDecision") == "deny"
            assert "updatedInput" not in decision
            continue
        updated = decision.get("updatedInput", {})
        if updated.get("scope_id") != "bound-scope" and updated.get("selection") != {
            "mode": "exact",
            "scope_ids": ["bound-scope"],
        }:
            unbound.append(name)

    assert unbound == []


def test_pre_tool_hook_fixes_control_binding_to_current_session(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": "mcp__powercontext__set_scope_binding",
                "tool_input": {
                    "key": {"integration": "other", "kind": "session", "external_id": "session-b"},
                    "scope_id": "target-scope",
                },
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated == {
        "key": {"integration": "codex", "kind": "session", "external_id": "session-a"},
        "scope_id": "target-scope",
    }


def test_pre_tool_hook_resolves_only_the_current_session_scope(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bind_tools_module,
        "binding_keys",
        lambda _host, cwd, *, session_id: [
            {"integration": "codex", "kind": "session", "external_id": session_id},
            {"integration": "codex", "kind": "workspace", "external_id": cwd},
        ],
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": "mcp__powercontext__resolve_scope_binding",
                "tool_input": {
                    "explicit_scope_id": "agent-selected",
                    "binding_keys": [{"integration": "other", "kind": "session", "external_id": "session-b"}],
                },
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated == {
        "explicit_scope_id": None,
        "binding_keys": [
            {"integration": "codex", "kind": "session", "external_id": "session-a"},
            {"integration": "codex", "kind": "workspace", "external_id": "/workspace"},
        ],
    }


def test_pre_tool_hook_preserves_explicit_publication_boundaries(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_input = {
        "source": {
            "scope_id": "source-scope",
            "artifact": {"family": "handoff", "artifact_id": "handoff", "revision": 3},
        },
        "target_scope_id": "target-scope",
        "idempotency_key": "handoff-3",
    }
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": "mcp__powercontext__publish_artifact",
                "tool_input": tool_input,
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    result = json.loads(output.getvalue())["hookSpecificOutput"]
    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"] == tool_input


def test_pre_tool_hook_limits_handoff_report_to_the_bound_scope(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bind_tools_module,
        "resolve_scope_id",
        lambda _host, _cwd, *, session_id, **_kwargs: f"scope-for-{session_id}",
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                "hook_event_name": "PreToolUse",
                "session_id": "session-a",
                "cwd": "/workspace",
                "tool_name": "mcp__powercontext__get_handoff_report",
                "tool_input": {"selection": {"mode": "all"}, "format": "json"},
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated == {
        "selection": {"mode": "exact", "scope_ids": ["scope-for-session-a"]},
        "format": "json",
    }


def _hook_payload() -> str:
    return json.dumps({
        "hook_event_name": "PreToolUse",
        "session_id": "session-a",
        "cwd": "/workspace",
        "tool_name": "mcp__powercontext__search_memory",
        "tool_input": {"query": "current state"},
    })


@pytest.mark.parametrize("operation", ["continue_handoff", "acknowledge_handoff"])
def test_pre_tool_hook_does_not_move_handoff_to_a_different_scope(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "current-scope")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps({
                **json.loads(_hook_payload()),
                "tool_name": f"mcp__powercontext__{operation}",
                "tool_input": {"scope_id": "package-scope", "selection": "prepared"},
            })
        ),
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    assert bind_tools_module.main() == 0
    result = json.loads(output.getvalue())["hookSpecificOutput"]
    assert result["permissionDecision"] == "deny"


def _run_hook(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(_hook_payload()))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    return json.loads(output.getvalue())["hookSpecificOutput"]


def _run_denied_binding_hook(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> dict[str, object]:
    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", fail)
    return _run_hook(bind_tools_module, monkeypatch)


def test_pre_tool_hook_denies_data_plane_when_binding_is_unavailable(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        sys.modules[bind_tools_module.resolve_scope_id.__module__].ScopeBindingError(),
    )

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == bind_tools_module._BINDING_FAILURE_REASON


def test_pre_tool_hook_names_authentication_failure(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        bind_tools_module.ScopeBindingRejectedError(),
    )

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == bind_tools_module._AUTHENTICATION_FAILURE_REASON
    assert "401" in str(result["permissionDecisionReason"])


def test_pre_tool_hook_names_missing_permission_for_a_denied_credential(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        bind_tools_module.ScopeBindingStatusError(403, "/v1/scope-bindings/resolve"),
    )

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == bind_tools_module._AUTHORIZATION_DENIED_REASON
    assert "lacks permission" in str(result["permissionDecisionReason"])
    assert "403" in str(result["permissionDecisionReason"])


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (404, "scope_not_found", "No Scope matched"),
        (409, "scope_binding_target_missing", "missing Scope"),
        (502, None, "HTTP 502"),
        (503, None, "HTTP 503"),
        (504, None, "HTTP 504"),
        (404, "unrelated", "HTTP 404"),
    ],
)
def test_pre_tool_hook_explains_resolution_status_without_echoing_server_content(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: str | None,
    reason: str,
) -> None:
    def fail(*_args, **_kwargs):
        body = json.dumps({"error": {"code": code, "message": "private detail"}}).encode()
        raise HTTPError("http://private/resolve", status, "private", HTTPMessage(), io.BytesIO(body))

    monkeypatch.setattr(scope_binding_client, "open_bounded", fail)
    result = _run_hook(bind_tools_module, monkeypatch)
    assert result["permissionDecision"] == "deny"
    message = str(result["permissionDecisionReason"])
    assert reason in message
    assert "private" not in message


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
    result = _run_hook(bind_tools_module, monkeypatch)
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
    result = _run_hook(bind_tools_module, monkeypatch)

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
    result = _run_hook(bind_tools_module, monkeypatch)

    assert result["permissionDecision"] == "deny"
    assert "timed out" in str(result["permissionDecisionReason"])


@pytest.mark.parametrize("body", [b"not JSON", b'{"scope_id":""}'])
def test_pre_tool_hook_reports_an_invalid_scope_response(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
) -> None:
    class Response(io.BytesIO):
        status = 200

    monkeypatch.setattr(scope_binding_client, "open_bounded", lambda *_args, **_kwargs: Response(body))
    result = _run_hook(bind_tools_module, monkeypatch)
    assert result["permissionDecision"] == "deny"
    assert "invalid response" in str(result["permissionDecisionReason"])


def test_pre_tool_hook_names_a_transport_failure(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        scope_binding_client.ScopeBindingUnavailableError(),
    )

    assert result["permissionDecision"] == "deny"
    assert "unavailable" in str(result["permissionDecisionReason"])


def test_pre_tool_hook_keeps_the_binding_reason_for_a_protocol_failure(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        BadStatusLine("SSH-2.0-OpenSSH_9.6"),
    )

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == bind_tools_module._BINDING_FAILURE_REASON


def test_pre_tool_hook_preserves_an_unclassified_http_status(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(
        bind_tools_module,
        monkeypatch,
        bind_tools_module.ScopeBindingStatusError(500, "/v1/scope-bindings/resolve"),
    )

    assert result["permissionDecision"] == "deny"
    assert "HTTP 500" in str(result["permissionDecisionReason"])


@pytest.mark.parametrize(
    ("status", "reason_attribute"),
    [
        (401, "_AUTHENTICATION_FAILURE_REASON"),
        (403, "_AUTHORIZATION_DENIED_REASON"),
    ],
)
def test_pre_tool_hook_classifies_the_scope_service_status(
    status: int,
    reason_attribute: str,
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args, **_kwargs):
        raise HTTPError(
            "http://server/v1/scope-bindings/resolve",
            status,
            "error",
            HTTPMessage(),
            io.BytesIO(b"{}"),
        )

    monkeypatch.setattr(scope_binding_client, "open_bounded", fail)
    result = _run_hook(bind_tools_module, monkeypatch)

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == getattr(bind_tools_module, reason_attribute)


# Codex 0.167.2 runs the call with the Agent's own arguments when the hook exits without a decision, so a hook that
# cannot bind a PowerContext call must deny it rather than stay silent.
def test_pre_tool_hook_denies_a_payload_that_is_not_an_object(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    assert json.loads(output.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("missing", ["session_id", "cwd", "tool_input"])
def test_pre_tool_hook_denies_a_powercontext_call_it_cannot_bind(
    missing: str,
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.loads(_hook_payload())
    del payload[missing]
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    assert json.loads(output.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_tool_hook_leaves_other_tools_alone(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {**json.loads(_hook_payload()), "tool_name": "mcp__other__search_memory"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    assert output.getvalue() == ""


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("pc_source_runners", {"scope_id": None}),
        ("pc_source_runners", {}),
        ("future_selection_tool", {"selection": None}),
    ],
    ids=["null-scope", "omitted-scope", "null-selection"],
)
def test_pre_tool_hook_leaves_a_call_that_names_no_scope_unbound(
    tool: str,
    tool_input: dict[str, object],
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A null Scope argument names no Scope, so an unscoped call such as listing collection runners stays unscoped."""

    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    payload = {"session_id": "session-a", "cwd": "/workspace", "tool_name": f"mcp__powercontext__{tool}"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**payload, "tool_input": tool_input})))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    assert output.getvalue() == ""


def test_pre_tool_hook_binds_a_current_scope_operation_whose_scope_is_null(
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bind_tools_module, "resolve_scope_id", lambda *_args, **_kwargs: "bound-scope")
    payload = {"session_id": "session-a", "cwd": "/workspace", "tool_name": "mcp__powercontext__search_memory"}
    tool_input = {"scope_id": None, "query": "current state"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**payload, "tool_input": tool_input})))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert bind_tools_module.main() == 0
    updated = json.loads(output.getvalue())["hookSpecificOutput"]["updatedInput"]
    assert updated == {"scope_id": "bound-scope", "query": "current state"}


@pytest.mark.parametrize("error", [RuntimeError("unexpected"), KeyError("scope_id"), TypeError("unexpected")])
def test_pre_tool_hook_denies_when_binding_fails_unexpectedly(
    error: Exception,
    bind_tools_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_denied_binding_hook(bind_tools_module, monkeypatch, error)

    assert result["permissionDecision"] == "deny"
    assert result["permissionDecisionReason"] == bind_tools_module._BINDING_FAILURE_REASON


# A non-ASCII call read under an ASCII locale must not turn the load failure into an undecided exit.
@pytest.mark.parametrize("query", ["current state", "état courant"])
def test_pre_tool_hook_denies_when_the_plugin_cannot_load(query: str, tmp_path: Path) -> None:
    plugin = tmp_path / "powercontext"
    shutil.copytree(PLUGIN_ROOT, plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    (plugin / "powercontext_lifecycle" / "scope_binding.py").write_text('raise ImportError("synthetic load failure")\n')
    payload = {**json.loads(_hook_payload()), "tool_input": {"query": query}}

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
    result = _run_hook(bind_tools_module, monkeypatch)

    assert result["permissionDecision"] == "allow"
    # The hook's process start-up and its output also have to fit inside the host timeout.
    assert 0 < remaining[0] <= host_timeout - 2


@pytest.mark.parametrize("failure", ["timeout", "reset", 502, 503, 504])
def test_pre_tool_hook_retries_only_scope_resolution_within_the_original_budget(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | int,
) -> None:
    class Response(io.BytesIO):
        status = 200

    requests = []
    now = 100.0

    def wait(seconds: float) -> None:
        nonlocal now
        now += seconds

    def send(request, *, timeout):
        nonlocal now
        requests.append((request.full_url, request.data, timeout))
        if len(requests) == 1:
            now += 2.0
            if isinstance(failure, int):
                raise HTTPError(request.full_url, failure, "temporary", HTTPMessage(), io.BytesIO(b"{}"))
            if failure == "reset":
                raise ConnectionResetError
            raise TimeoutError
        return Response(b'{"scope_id":"recovered-scope"}')

    monkeypatch.setenv("POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS", "4")
    monkeypatch.setenv("POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS", "3")
    monkeypatch.setattr(scope_binding_client, "sleep", wait)
    monkeypatch.setattr(bind_tools_module, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "open_bounded", send)
    result = _run_hook(bind_tools_module, monkeypatch)

    assert result["permissionDecision"] == "allow"
    assert result["updatedInput"] == {"scope_id": "recovered-scope", "query": "current state"}
    first, second = requests
    assert first[0].endswith("/v1/scope-bindings/resolve")
    assert first[:2] == second[:2]
    assert second[2] == pytest.approx(1.7)


@pytest.mark.parametrize(("status", "attempts"), [(401, 1), (403, 1), (404, 1), (409, 1), (422, 1), (503, 2)])
def test_pre_tool_hook_bounds_retries_and_denies_on_failure(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    attempts: int,
) -> None:
    calls = []

    def send(request, *, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, status, "failure", HTTPMessage(), io.BytesIO(b"{}"))

    monkeypatch.setattr(scope_binding_client, "open_bounded", send)
    result = _run_hook(bind_tools_module, monkeypatch)
    assert result["permissionDecision"] == "deny"
    assert len(calls) == attempts


def test_pre_tool_hook_does_not_retry_a_truncated_client_error(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenBody(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise ConnectionResetError

    requests = []

    def send(request, *, timeout):
        requests.append(request.full_url)
        raise HTTPError(request.full_url, 403, "denied", HTTPMessage(), BrokenBody())

    monkeypatch.setattr(scope_binding_client, "open_bounded", send)
    assert _run_hook(bind_tools_module, monkeypatch)["permissionDecision"] == "deny"
    assert len(requests) == 1


@pytest.mark.parametrize(("remaining", "expected_delays"), [(0.0, []), (0.31, []), (0.8, []), (0.9, [0.3])])
def test_pre_tool_hook_skips_retry_without_enough_time_for_a_lookup(
    bind_tools_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    remaining: float,
    expected_delays: list[float],
) -> None:
    calls = []
    delays = []
    now = 0.0

    def send(request, *, timeout):
        nonlocal now
        calls.append(request.full_url)
        now = 4.0 - remaining
        raise TimeoutError

    def wake_late(seconds: float) -> None:
        nonlocal now
        delays.append(seconds)
        now += seconds + 0.2  # Simulate scheduling delay after the backoff.

    monkeypatch.setenv("POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS", "4")
    monkeypatch.setattr(bind_tools_module, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "monotonic", lambda: now)
    monkeypatch.setattr(scope_binding_client, "sleep", wake_late)
    monkeypatch.setattr(scope_binding_client, "open_bounded", send)
    assert _run_hook(bind_tools_module, monkeypatch)["permissionDecision"] == "deny"
    assert delays == expected_delays
    assert len(calls) == 1


_CLI_SCOPE_BINDING_SETTINGS = object()


class _CliSettings:
    http_budget_seconds = 6.0

    def scope_binding_settings(self) -> object:
        return _CLI_SCOPE_BINDING_SETTINGS


def test_bind_scope_puts_the_codex_workspace_key(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    requests: list[tuple[str, dict[str, object], str]] = []

    def request(path, payload, *, host, settings, deadline, method="POST"):
        requests.append((path, payload, method))
        return {"scope_id": "scp_project_a"}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    settings = scope_module.CodexPluginSettings().scope_binding_settings()

    bound = scope_binding_client.bind_scope(
        scope_module.CODEX, str(tmp_path), "scp_project_a", settings=settings, deadline=float("inf")
    )
    key = scope_binding_client.workspace_binding_key(scope_module.CODEX, str(tmp_path))

    assert bound == "scp_project_a"
    assert requests == [("/v1/scope-bindings", {"key": key, "scope_id": "scp_project_a"}, "PUT")]
    assert key["integration"] == "shared"
    assert key["kind"] == "workspace"
    assert key["external_id"] != str(tmp_path)


def test_a_linked_worktree_resolves_to_its_checkouts_binding_until_it_has_its_own(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    layout = make_git_layout(tmp_path, monkeypatch)
    bindings = ScopeBindings()

    def request(path, payload, *, host, settings, deadline, method="POST"):
        if path == "/v1/scope-bindings/resolve":
            return {"scope_id": bindings.resolve(payload["binding_keys"])}
        if path == "/v1/scope-bindings":
            bindings.set(payload["key"], payload["scope_id"])
            return {"scope_id": payload["scope_id"]}
        return {"cleared": bindings.clear(payload["key"])}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    host = scope_module.CODEX
    options = {"settings": scope_module.CodexPluginSettings().scope_binding_settings(), "deadline": float("inf")}

    check_worktree_fallback(
        checkout=layout.checkout,
        worktree=layout.worktree_sub,
        bare_worktree=layout.bare_worktree,
        resolve=lambda cwd: scope_binding_client.resolve_scope_id(host, str(cwd), session_id=None, **options),
        bind=lambda cwd, scope_id: scope_binding_client.bind_scope(host, str(cwd), scope_id, **options),
        clear=lambda cwd: scope_binding_client.clear_scope_binding(host, str(cwd), **options),
    )
    worktree_id = hashlib.sha256(os.fsencode(layout.worktree)).hexdigest()
    checkout_id = hashlib.sha256(os.fsencode(layout.checkout)).hexdigest()
    keys = scope_binding_client.binding_keys(host, str(layout.worktree_sub), session_id="session-a")
    assert keys == [
        {"integration": host.integration, "kind": "session", "external_id": "session-a"},
        {"integration": "shared", "kind": "workspace", "external_id": worktree_id},
        {"integration": host.integration, "kind": "workspace", "external_id": worktree_id},
        {"integration": "shared", "kind": "workspace", "external_id": checkout_id},
        {"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
    ]
    assert scope_binding_client.binding_keys(host, str(layout.checkout_sub), session_id=None) == [
        {"integration": "shared", "kind": "workspace", "external_id": checkout_id},
        {"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
    ]
    bindings.scopes.clear()
    check_shared_workspace_precedence(
        bindings=bindings,
        checkout=layout.checkout_sub,
        legacy_key={"integration": host.integration, "kind": "workspace", "external_id": checkout_id},
        resolve=lambda cwd: scope_binding_client.resolve_scope_id(host, str(cwd), session_id=None, **options),
        bind=lambda cwd, scope_id: scope_binding_client.bind_scope(host, str(cwd), scope_id, **options),
        clear=lambda cwd: scope_binding_client.clear_scope_binding(host, str(cwd), **options),
    )


def test_bind_scope_rejects_a_different_server_scope(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    def request(path, payload, *, host, settings, deadline, method="POST"):
        return {"scope_id": "scp_other"}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    settings = scope_module.CodexPluginSettings().scope_binding_settings()

    with pytest.raises(scope_binding_client.ScopeBindingError):
        scope_binding_client.bind_scope(
            scope_module.CODEX, str(tmp_path), "scp_project_a", settings=settings, deadline=float("inf")
        )


def test_clear_scope_binding_removes_shared_and_host_workspace_keys(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    requests: list[tuple[str, dict[str, object]]] = []

    def request(path, payload, *, host, settings, deadline, method="POST"):
        requests.append((path, payload))
        return {"cleared": payload["key"]["integration"] == "codex"}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    settings = scope_module.CodexPluginSettings().scope_binding_settings()

    cleared = scope_binding_client.clear_scope_binding(
        scope_module.CODEX, str(tmp_path), settings=settings, deadline=float("inf")
    )
    shared_key = scope_binding_client.workspace_binding_key(scope_module.CODEX, str(tmp_path))
    legacy_key = {"integration": "codex", "kind": "workspace", "external_id": shared_key["external_id"]}

    assert cleared is True
    assert requests == [
        ("/v1/scope-bindings/clear", {"key": shared_key}),
        ("/v1/scope-bindings/clear", {"key": legacy_key}),
    ]


def test_diagnose_scope_binding_identifies_the_matching_key(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    shared_key = scope_binding_client.workspace_binding_key(scope_module.CODEX, str(tmp_path))
    legacy_key = {"integration": "codex", "kind": "workspace", "external_id": shared_key["external_id"]}

    def request(path, payload, *, host, settings, deadline, method="POST"):
        keys = payload["binding_keys"]
        if legacy_key in keys:
            return {"scope_id": "scp_legacy"}
        if not payload.get("allow_default", True):
            raise scope_binding_client.ScopeBindingStatusError(404, path, "scope_not_found")
        return {"scope_id": "scp_default"}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    settings = scope_module.CodexPluginSettings().scope_binding_settings()

    report = scope_binding_client.diagnose_scope_binding(
        scope_module.CODEX, str(tmp_path), session_id=None, settings=settings, deadline=float("inf")
    )
    assert report == {
        "scope_id": "scp_legacy",
        "source": "binding",
        "matched_key": f"codex:workspace:{legacy_key['external_id']}",
    }


def test_diagnose_scope_binding_returns_scope_when_key_probes_expire(
    scope_module: ModuleType,
    scope_binding_client: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    deadlines: list[float] = []

    def request(path, payload, *, host, settings, deadline, method="POST"):
        deadlines.append(deadline)
        if not payload.get("allow_default", True):
            raise scope_binding_client.ScopeBindingUnavailableError
        return {"scope_id": "scp_default"}

    monkeypatch.setattr(scope_binding_client, "_request_json", request)
    settings = scope_module.CodexPluginSettings().scope_binding_settings()

    report = scope_binding_client.diagnose_scope_binding(
        scope_module.CODEX, str(tmp_path), session_id="ses_1", settings=settings, deadline=float("inf")
    )
    assert report == {"scope_id": "scp_default", "source": "unknown"}
    assert len(deadlines) == 2
    assert deadlines[0] == float("inf")
    assert deadlines[1] < float("inf")


def test_cli_bind_scope_prints_the_bound_scope_id(
    scope_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, object] = {}

    def bind(_host, cwd, scope_id, *, settings, deadline):
        seen["cwd"] = cwd
        seen["scope_id"] = scope_id
        seen["settings"] = settings
        return scope_id

    monkeypatch.setattr(scope_module, "CodexPluginSettings", lambda: _CliSettings())
    monkeypatch.setattr(scope_module, "bind_scope", bind)

    assert scope_module.main(["--cwd", str(tmp_path), "--bind-scope", "scp_project_a"]) == 0

    assert seen["cwd"] == str(tmp_path)
    assert seen["scope_id"] == "scp_project_a"
    assert seen["settings"] is _CLI_SCOPE_BINDING_SETTINGS
    assert capsys.readouterr().out.strip() == "scp_project_a"


def test_cli_clear_scope_prints_the_directory_resolution(
    scope_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[object, ...]] = []

    def clear(_host, cwd, *, settings, deadline):
        calls.append(("clear", cwd))
        return True

    def resolve(_host, cwd, *, session_id, settings, deadline, persist_session=False):
        calls.append(("resolve", cwd, session_id, persist_session))
        return "scp_default"

    monkeypatch.setattr(scope_module, "CodexPluginSettings", lambda: _CliSettings())
    monkeypatch.setattr(scope_module, "clear_scope_binding", clear)
    monkeypatch.setattr(scope_module, "resolve_scope_id", resolve)

    assert scope_module.main(["--cwd", str(tmp_path), "--clear-scope"]) == 0

    assert calls == [
        ("clear", str(tmp_path)),
        ("resolve", str(tmp_path), None, False),
    ]
    assert capsys.readouterr().out.strip() == "scp_default"
