#!/usr/bin/env python3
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

"""Bind PowerContext MCP data-plane calls to the current Codex Session."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from time import monotonic
from urllib.error import URLError

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PLUGIN_ROOT))

_PREFIX = "mcp__powercontext__"
_BINDING_FAILURE_REASON = "PowerContext could not resolve the current Scope binding."


def _deny(reason: str = _BINDING_FAILURE_REASON) -> None:
    _decide({"permissionDecision": "deny", "permissionDecisionReason": reason})


def _decide(decision: dict[str, object]) -> None:
    # Encode before writing: a partial decision is not JSON, and Codex would run the call unbound.
    output = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}, separators=(",", ":"))
    sys.stdout.write(output + "\n")


# Codex runs a PowerContext tool call with the Agent's own arguments when this hook exits without a decision, so
# every failure the hook can observe, including failing to load, must end in a denial.
try:
    from codex_host import CODEX
    from powercontext_lifecycle.scope_binding import binding_keys, resolve_scope_id, session_binding_key
    from powercontext_lifecycle.scope_binding_errors import (
        ScopeBindingRejectedError,
        ScopeBindingResponseError,
        ScopeBindingStatusError,
        ScopeBindingUnavailableError,
    )
    from settings import CodexPluginSettings, host_bounded_http_budget
except Exception:
    if __name__ != "__main__":
        raise
    sys.stdin.buffer.read()
    _deny()
    raise SystemExit(0) from None

_AUTHENTICATION_FAILURE_REASON = (
    "PowerContext authentication failed (HTTP 401): the configured credential was rejected. "
    "Re-run powercontext setup codex or set POWERCONTEXT_CODEX_AUTHORIZATION."
)
_AUTHORIZATION_DENIED_REASON = (
    "PowerContext authorization denied (HTTP 403) while resolving the current Scope binding: "
    "the configured credential lacks permission."
)
_CONTROL_OPERATIONS = frozenset({"set_scope_binding", "clear_scope_binding"})
_RESOLVE_OPERATIONS = frozenset({"resolve_scope_binding"})
_HOST_OPERATIONS = frozenset({"create_scope", "get_scope", "list_scopes", "publish_artifact"})
_CURRENT_OPERATIONS = frozenset({
    "acknowledge_handoff",
    "activate_handoff",
    "approve_candidate",
    "capture_content_source",
    "capture_content_sources",
    "change_atomic_memory_lifecycle",
    "check_context",
    "capture_working_note",
    "commit_handoff",
    "continue_handoff",
    "create_remote_skill_target",
    "create_work_contract",
    "download_skill_package",
    "finalize_handoff",
    "flush_memory",
    "forget_artifact",
    "flush_topic_memory",
    "generate_experience",
    "generate_skill",
    "get_artifact",
    "get_artifact_governance",
    "get_artifact_processing_status",
    "get_candidate",
    "get_candidate_history",
    "get_artifact_revision",
    "get_atomic_memory_state",
    "get_experience",
    "get_memory_entry",
    "get_recall_manifest",
    "get_skill",
    "get_skill_package_manifest",
    "get_topic_memory",
    "get_topic_memory_processing_block",
    "get_topic_memory_processing_status",
    "handoff_current_work",
    "import_external_skill",
    "list_candidates",
    "list_atomic_memories",
    "list_external_skills",
    "list_managed_skills",
    "list_memory_entries",
    "list_remote_skill_targets",
    "merge_artifacts",
    "merge_atomic_memories",
    "prepare_context",
    "prepare_bootstrap_context",
    "prepare_handoff",
    "prepare_handoff_hint",
    "preview_atomic_memory_restoration",
    "propose_experience",
    "propose_skill",
    "propose_skill_package",
    "publish_remote_skill",
    "query_code",
    "record_skill_usage",
    "record_bootstrap_delivery",
    "record_task_outcome",
    "reject_candidate",
    "remember_memory",
    "replace_artifact",
    "rename_remote_skill_target",
    "resolve_external_skill",
    "restore_artifact",
    "restore_atomic_memory",
    "retry_topic_memory_processing",
    "revise_candidate",
    "revoke_remote_skill_target",
    "scan_external_skills",
    "search_atomic_memory",
    "search_memory",
    "search_topic_memory",
    "unpublish_remote_skill",
    "update_skill_lifecycle",
})
_SELECTION_OPERATIONS = frozenset({"get_handoff_report", "get_stats"})


def main(settings: CodexPluginSettings | None = None) -> int:
    try:
        stdin = sys.stdin
        payload = json.loads(stdin.buffer.read().decode("utf-8")) if hasattr(stdin, "buffer") else json.load(stdin)
        if not isinstance(payload, dict):
            _deny()
            return 0
        tool_name = payload.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name.startswith(_PREFIX):
            return 0
        tool_input = payload.get("tool_input")
        session_id = payload.get("session_id")
        cwd = payload.get("cwd")
        if not isinstance(tool_input, dict) or not isinstance(session_id, str) or not isinstance(cwd, str):
            _deny()
            return 0
        operation = tool_name.removeprefix(_PREFIX)
        if operation in _CONTROL_OPERATIONS:
            updated = dict(tool_input)
            updated["key"] = session_binding_key(CODEX, session_id)
            _allow(updated)
            return 0
        if operation in _RESOLVE_OPERATIONS:
            settings = CodexPluginSettings() if settings is None else settings
            _allow({
                "explicit_scope_id": settings.scope_id,
                "binding_keys": binding_keys(CODEX, cwd, session_id=session_id),
            })
            return 0
        if operation in _HOST_OPERATIONS:
            _allow(dict(tool_input))
            return 0
        # An operation outside the contract's current and selection modes may still take a Scope argument; bind any
        # Scope the Agent names rather than letting it pick one. A null argument names none, so such a call keeps its
        # unscoped meaning, such as listing collection runners.
        selection = operation in _SELECTION_OPERATIONS or (
            operation not in _CURRENT_OPERATIONS and tool_input.get("selection") is not None
        )
        if not selection and operation not in _CURRENT_OPERATIONS and tool_input.get("scope_id") is None:
            return 0
        settings = CodexPluginSettings() if settings is None else settings
        scope_id = resolve_scope_id(
            CODEX,
            cwd,
            session_id=session_id,
            settings=settings.scope_binding_settings(),
            retry_transient=True,
            deadline=monotonic() + host_bounded_http_budget(settings.http_budget_seconds),
        )
        _bind_current_scope(operation, tool_input, scope_id, selection=selection)
    except Exception as error:  # Any failure denies; an exit without a decision would run the call unbound.
        _deny(_denial_reason(error))
    return 0


def _bind_current_scope(operation: str, tool_input: dict[str, object], scope_id: str, *, selection: bool) -> None:
    supplied = tool_input.get("scope_id")
    if operation in {"continue_handoff", "acknowledge_handoff"} and supplied is not None and supplied != scope_id:
        _deny("PowerContext Handoff requires the current Scope. The requested Scope does not match.")
        return
    updated = dict(tool_input)
    if selection:
        updated["selection"] = {"mode": "exact", "scope_ids": [scope_id]}
    else:
        updated["scope_id"] = scope_id
    _allow(updated)


def _allow(updated_input: dict[str, object]) -> None:
    _decide({"permissionDecision": "allow", "updatedInput": updated_input})


def _unavailable_reason(error: ScopeBindingUnavailableError) -> str:
    cause = error.__cause__
    # An incomplete HTTP error body wraps the transport failure to preserve the status for retry decisions.
    if isinstance(cause, ScopeBindingUnavailableError):
        cause = cause.__cause__
    if isinstance(cause, URLError):
        cause = cause.reason
    if isinstance(cause, TimeoutError):
        return "PowerContext timed out while resolving the current Scope binding."
    if error.status is None:
        return "PowerContext is unavailable. Check the connection to the Server."
    return f"PowerContext is unavailable (HTTP {error.status}) while resolving the current Scope binding."


def _denial_reason(error: Exception) -> str:
    if isinstance(error, ScopeBindingRejectedError):
        return _AUTHENTICATION_FAILURE_REASON
    if isinstance(error, ScopeBindingResponseError):
        return "PowerContext returned an invalid response while resolving the current Scope binding."
    if isinstance(error, ScopeBindingUnavailableError):
        return _unavailable_reason(error)
    if isinstance(error, ScopeBindingStatusError):
        if error.status == 401:
            return _AUTHENTICATION_FAILURE_REASON
        if error.status == 403:
            return _AUTHORIZATION_DENIED_REASON
        if error.status == 404 and error.code == "scope_not_found":
            return "No Scope matched the current binding (HTTP 404). Check the configured Scope and bindings."
        if error.status == 409 and error.code == "scope_binding_target_missing":
            return "The saved binding points to a missing Scope (HTTP 409). Ask the operator to repair the binding."
        return f"PowerContext could not resolve the current Scope binding (HTTP {error.status})."
    return _BINDING_FAILURE_REASON


if __name__ == "__main__":
    raise SystemExit(main())
