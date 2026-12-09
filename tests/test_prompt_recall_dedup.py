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

"""Unit tests for session-level prompt recall deduplication in powercontext_integration_lifecycle."""

from __future__ import annotations

import sys
from pathlib import Path
from time import monotonic
from typing import Literal

import pytest

from powercontext_integration_lifecycle import user_prompt_submit as prompt_flow
from powercontext_integration_lifecycle.bootstrap_state import BootstrapState
from powercontext_integration_lifecycle.diagnostics import DiagnosticThrottle
from powercontext_integration_lifecycle.host_profile import HostProfile
from powercontext_integration_lifecycle.scope_binding import ScopeBindingSettings
from powercontext_integration_lifecycle.user_prompt_submit import (
    PromptSettings,
    UserPromptEvent,
    run_user_prompt_submit,
)

ROOT = Path(__file__).parents[1]


def _host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostProfile:
    monkeypatch.setenv("POWERCONTEXT_TEST_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_DIAGNOSTIC_STATE_FILE", str(tmp_path / "diagnostics.json"))
    return HostProfile(
        integration="test-host",
        user_agent="powercontext-test/1.0",
        component="powercontext.test",
        prompt_id_field="prompt_id",
        diagnostics=DiagnosticThrottle("test-diagnostics.json"),
        bootstrap_state=BootstrapState("POWERCONTEXT_TEST_STATE_DIR", "POWERCONTEXT_TEST_PLUGIN_DATA"),
    )


def _settings(
    *,
    prompt_recall_mode: Literal["every-turn", "once"] = "every-turn",
    prompt_recall: bool = True,
) -> PromptSettings:
    return PromptSettings(
        scope_binding=ScopeBindingSettings(
            server_url="http://127.0.0.1:8000",
            authorization=None,
            scope_id="scope-1",
            request_timeout_seconds=1.0,
        ),
        include_code=False,
        context_assembly=None,
        prompt_recall=prompt_recall,
        capture_prompts=True,
        flush_on_capture=False,
        flush_max_calls=1,
        prompt_recall_mode=prompt_recall_mode,
    )


def test_bootstrap_state_recall_dedup_persists_and_stays_independent_of_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POWERCONTEXT_TEST_STATE_DIR", str(tmp_path))
    state = BootstrapState("POWERCONTEXT_TEST_STATE_DIR", "POWERCONTEXT_TEST_PLUGIN_DATA")

    assert not state.has_recalled("sess-1", "scope-1")
    state.save_receipt("sess-1", "scope-1", "rcpt_123")
    state.mark_recalled("sess-1", "scope-1")

    assert state.has_recalled("sess-1", "scope-1")
    assert not state.has_recalled("sess-1", "scope-2")
    assert not state.has_recalled("sess-2", "scope-1")

    # Clearing the one-shot bootstrap receipt must not erase the session recall marker.
    state.clear_receipt("sess-1")
    assert state.load_receipt("sess-1", "scope-1") is None
    assert state.has_recalled("sess-1", "scope-1")

    state.clear_recalled("sess-1")
    assert not state.has_recalled("sess-1", "scope-1")


def test_run_user_prompt_submit_every_turn_is_default_and_recalls_each_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _host(tmp_path, monkeypatch)
    calls: list[str] = []

    def fake_prepare(_host: HostProfile, query: str, scope_id: str, **_kwargs: object) -> dict[str, object]:
        calls.append(f"prepare:{query}")
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": f"ctx-{len(calls)}",
            "content_bytes": len(f"ctx-{len(calls)}"),
        }

    def fake_capture(_host: HostProfile, event: UserPromptEvent, **_kwargs: object) -> dict[str, object]:
        calls.append(f"capture:{event.prompt}")
        return {"status": "accepted", "position": 1}

    monkeypatch.setattr(prompt_flow, "resolve_scope_id", lambda *_args, **_kwargs: "scope-1")
    monkeypatch.setattr(prompt_flow, "_prepare_context", fake_prepare)
    monkeypatch.setattr(prompt_flow, "_capture_prompt", fake_capture)

    settings = _settings(prompt_recall_mode="every-turn")
    first = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 1", cwd="/repo", session_id="sess-1", prompt_id="p1"),
        settings,
        deadline=monotonic() + 5.0,
    )
    second = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 2", cwd="/repo", session_id="sess-1", prompt_id="p2"),
        settings,
        deadline=monotonic() + 5.0,
    )

    assert first is not None and first.context == "ctx-1"
    assert second is not None and second.context == "ctx-3"
    assert calls == ["prepare:turn 1", "capture:turn 1", "prepare:turn 2", "capture:turn 2"]


def test_run_user_prompt_submit_once_mode_deduplicates_per_session_while_keeping_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _host(tmp_path, monkeypatch)
    calls: list[str] = []

    def fake_prepare(_host: HostProfile, query: str, scope_id: str, **_kwargs: object) -> dict[str, object]:
        calls.append(f"prepare:{query}")
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": f"ctx-{query}",
            "content_bytes": len(f"ctx-{query}"),
        }

    def fake_capture(_host: HostProfile, event: UserPromptEvent, **_kwargs: object) -> dict[str, object]:
        calls.append(f"capture:{event.prompt}")
        return {"status": "accepted", "position": 1}

    monkeypatch.setattr(prompt_flow, "resolve_scope_id", lambda *_args, **_kwargs: "scope-1")
    monkeypatch.setattr(prompt_flow, "_prepare_context", fake_prepare)
    monkeypatch.setattr(prompt_flow, "_capture_prompt", fake_capture)

    settings = _settings(prompt_recall_mode="once")
    turn1 = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 1", cwd="/repo", session_id="sess-a", prompt_id="p1"),
        settings,
        deadline=monotonic() + 5.0,
    )
    turn2 = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 2", cwd="/repo", session_id="sess-a", prompt_id="p2"),
        settings,
        deadline=monotonic() + 5.0,
    )
    other_session = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="other", cwd="/repo", session_id="sess-b", prompt_id="p3"),
        settings,
        deadline=monotonic() + 5.0,
    )

    assert turn1 is not None and turn1.context == "ctx-turn 1"
    assert turn2 is not None and turn2.context is None
    assert other_session is not None and other_session.context == "ctx-other"
    assert calls == [
        "prepare:turn 1",
        "capture:turn 1",
        "capture:turn 2",
        "prepare:other",
        "capture:other",
    ]


def test_run_user_prompt_submit_once_mode_retries_after_prepare_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _host(tmp_path, monkeypatch)
    attempts = 0

    def flaky_prepare(_host: HostProfile, query: str, scope_id: str, **_kwargs: object) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise prompt_flow._ServerUnavailableError
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": "recovered",
            "content_bytes": len("recovered"),
        }

    monkeypatch.setattr(prompt_flow, "resolve_scope_id", lambda *_args, **_kwargs: "scope-1")
    monkeypatch.setattr(prompt_flow, "_prepare_context", flaky_prepare)
    monkeypatch.setattr(prompt_flow, "_capture_prompt", lambda *_args, **_kwargs: {"status": "accepted", "position": 1})

    settings = _settings(prompt_recall_mode="once")
    turn1 = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 1", cwd="/repo", session_id="sess-flaky", prompt_id="p1"),
        settings,
        deadline=monotonic() + 5.0,
    )
    turn2 = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 2", cwd="/repo", session_id="sess-flaky", prompt_id="p2"),
        settings,
        deadline=monotonic() + 5.0,
    )
    turn3 = run_user_prompt_submit(
        host,
        UserPromptEvent(prompt="turn 3", cwd="/repo", session_id="sess-flaky", prompt_id="p3"),
        settings,
        deadline=monotonic() + 5.0,
    )

    assert turn1 is not None and turn1.context is None
    assert turn2 is not None and turn2.context == "recovered"
    assert turn3 is not None and turn3.context is None
    assert attempts == 2


def test_claude_code_settings_parses_prompt_recall_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_root = str(ROOT / "integrations/claude-code/plugins/powercontext")
    monkeypatch.syspath_prepend(plugin_root)
    sys.modules.pop("claude_code_settings", None)
    import claude_code_settings

    monkeypatch.delenv("POWERCONTEXT_CLAUDE_PROMPT_RECALL_MODE", raising=False)
    assert claude_code_settings.ClaudeCodePluginSettings.from_environment().prompt_recall_mode == "every-turn"

    monkeypatch.setenv("POWERCONTEXT_CLAUDE_PROMPT_RECALL_MODE", "once")
    settings = claude_code_settings.ClaudeCodePluginSettings.from_environment()
    assert settings.prompt_recall_mode == "once"
    assert settings.prompt_settings().prompt_recall_mode == "once"

    monkeypatch.setenv("POWERCONTEXT_CLAUDE_PROMPT_RECALL_MODE", "invalid")
    with pytest.raises(ValueError, match="every-turn or once"):
        claude_code_settings.ClaudeCodePluginSettings.from_environment()
