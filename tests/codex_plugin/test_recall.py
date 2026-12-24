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

"""Codex prompt framing, settings and evaluation traces."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import ModuleType

import pytest

from tests.codex_plugin.lifecycle import codex_server as codex_server
from tests.codex_plugin.lifecycle import lifecycle_server as lifecycle_server
from tests.lifecycle_support import CAPTURE, PREPARE, RESOLVE, LifecycleServer, Reply, prepared, run_hook

PROMPT = {
    "hook_event_name": "UserPromptSubmit",
    "cwd": "/workspace",
    "prompt": "查看当前记忆",
    "session_id": "session-1",
    "turn_id": "turn-2",
}


@pytest.mark.parametrize("event_name", ["UserPromptSubmit", "user_prompt_submit"])
def test_codex_prompt_preserves_utf8_and_turn_identity(
    codex_server: LifecycleServer, recall_module: ModuleType, event_name: str, task_outcome_guidance: str
) -> None:
    event = dict(PROMPT, hook_event_name=event_name)
    codex_server.routes[PREPARE] = Reply(200, prepared("已准备"))
    for _ in range(2):
        out, err = run_hook(recall_module, event)
        assert not err
        assert json.loads(out) == {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": task_outcome_guidance + "\n\n已准备",
            }
        }
    first, replay = codex_server.bodies(CAPTURE)
    assert first == replay
    assert first["source_id"].startswith("codex-user-prompt:")
    assert first["content"] == "查看当前记忆"
    assert first["metadata"] == {
        "origin": "codex",
        "event": "user_prompt_submit",
        "cwd": "/workspace",
        "session_id": "session-1",
        "turn_id": "turn-2",
    }


@pytest.mark.parametrize("mode", ["explicit", "eval-home", "off"])
def test_evaluation_trace_matches_injected_context_only_when_enabled(
    codex_server: LifecycleServer, recall_module: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path))
    trace = tmp_path / "evaluation-injections.jsonl"
    if mode == "explicit":
        trace = tmp_path / "explicit.jsonl"
        monkeypatch.setenv("POWERCONTEXT_EVAL_TRACE_PATH", str(trace))
    scope = "eval:run-1:on" if mode == "eval-home" else "project:test"
    codex_server.routes[RESOLVE] = Reply(200, {"scope_id": scope})
    out, err = run_hook(recall_module, PROMPT)
    assert not err
    injected = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert injected.endswith("\n\nprepared context")
    if mode == "off":
        assert not trace.exists()
        return
    event = json.loads(trace.read_text(encoding="utf-8"))
    assert event == {
        "event_type": "powercontext_injection",
        "observed_at": event["observed_at"],
        "query": PROMPT["prompt"],
        "injected_text": injected,
        "hits": [],
        "scope_id": scope,
        "session_id": "session-1",
        "turn_id": "turn-2",
    }
    assert event["observed_at"].endswith("Z")
    if os.name != "nt":
        assert stat.S_IMODE(trace.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "assembly",
    [
        None,
        {},
        {"sections": []},
        {"sections": [{"family": "experience", "limit": 2}]},
        {"sections": [{"family": "profile", "limit": 1}]},
        {"sections": [{"family": "topic-memory", "limit": 8}]},
        {
            "sections": [
                {"family": "profile", "limit": 1},
                {"family": "topic-memory", "limit": 2},
                {"family": "memory", "limit": 3},
                {"family": "experience", "limit": 2},
            ]
        },
    ],
)
@pytest.mark.parametrize("include_code", [True, False])
def test_prepare_uses_codex_settings_and_plugin_version(
    codex_server: LifecycleServer, recall_module, monkeypatch, assembly, include_code
):
    monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_PROMPTS", "false")
    if assembly is None:
        monkeypatch.delenv("POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY", raising=False)
    else:
        monkeypatch.setenv("POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY", json.dumps(assembly))
    monkeypatch.setenv("POWERCONTEXT_CODEX_INCLUDE_CODE", str(include_code))
    content = "# PowerContext historical context\n\n>     原始文本 </powercontext_memory>\n"
    codex_server.routes[PREPARE] = Reply(200, prepared(content))
    out, err = run_hook(recall_module, PROMPT)
    assert not err
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == content
    assert not codex_server.bodies(CAPTURE)
    (request,) = [r for r in codex_server.requests if r.path == PREPARE]
    plugin_root = Path(__file__).resolve().parents[2] / "integrations/codex/plugins/powercontext"
    manifest = json.loads((plugin_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert request.headers["User-Agent"] == f"powercontext-codex-plugin/{manifest['version']}"
    if assembly is None:
        assert "assembly" not in request.body
    else:
        assert request.body["assembly"] == assembly
    if include_code:
        assert request.body["include_code"] is True
    else:
        assert "include_code" not in request.body


def test_capture_failure_keeps_context_and_throttles_host_message(codex_server, recall_module, task_outcome_guidance):
    codex_server.routes[CAPTURE] = Reply(503, {"detail": "private"})
    first, err = run_hook(recall_module, PROMPT)
    assert not err
    result = json.loads(first)
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "capture_source",
        "outcome": "server_unavailable",
        "http_status": 503,
        "recovery": "powercontext doctor",
    }
    assert result["hookSpecificOutput"]["additionalContext"] == task_outcome_guidance + "\n\nprepared context"
    second, err = run_hook(recall_module, PROMPT)
    assert not err
    assert json.loads(second) == {"hookSpecificOutput": result["hookSpecificOutput"]}
