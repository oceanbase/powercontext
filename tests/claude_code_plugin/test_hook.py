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

"""Claude Code prompt payloads and host output."""

from __future__ import annotations

import json

import pytest

from tests.lifecycle_support import CAPTURE, PREPARE, LifecycleServer, Reply, prepared, run_hook
from tests.lifecycle_support import lifecycle_server as lifecycle_server

PROMPT = {
    "hook_event_name": "UserPromptSubmit",
    "cwd": "/workspace",
    "session_id": "session-1",
    "prompt_id": "prompt-2",
}


@pytest.fixture
def server(lifecycle_server: LifecycleServer, monkeypatch: pytest.MonkeyPatch) -> LifecycleServer:
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_SERVER_URL", lifecycle_server.url)
    return lifecycle_server


@pytest.mark.parametrize("field", ["prompt", "user_prompt"])
def test_claude_prompt_preserves_utf8_and_prompt_identity(server, hook_module, field, task_outcome_guidance):
    event = {**PROMPT, field: "查看当前记忆"}
    server.routes[PREPARE] = Reply(200, prepared("已准备"))
    for _ in range(2):
        out, err = run_hook(hook_module, event)
        assert not err
        assert json.loads(out) == {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": task_outcome_guidance + "\n\n已准备",
            }
        }
    first, replay = server.bodies(CAPTURE)
    assert first == replay
    assert first["source_id"].startswith("claude-code-user-prompt:")
    assert first["content"] == "查看当前记忆"
    assert first["metadata"] == {
        "origin": "claude-code",
        "event": "user_prompt_submit",
        "cwd": "/workspace",
        "session_id": "session-1",
        "prompt_id": "prompt-2",
    }


def test_capture_failure_keeps_context_and_throttles_host_message(server, hook_module, task_outcome_guidance):
    server.routes[CAPTURE] = Reply(409, {"error": {"code": "source_conflict", "message": "private"}})
    event = dict(PROMPT, prompt="Recall context")
    first, err = run_hook(hook_module, event)
    assert not err
    result = json.loads(first)
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "capture_source",
        "outcome": "invalid_response",
        "http_status": 409,
        "error_code": "source_conflict",
    }
    assert result["hookSpecificOutput"]["additionalContext"] == task_outcome_guidance + "\n\nprepared context"
    second, err = run_hook(hook_module, event)
    assert not err
    assert json.loads(second) == {"hookSpecificOutput": result["hookSpecificOutput"]}


@pytest.mark.parametrize(("recall", "capture"), [(False, False), (False, True), (True, False)])
def test_claude_recall_and_capture_switches(server, hook_module, monkeypatch, recall, capture, task_outcome_guidance):
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_PROMPT_RECALL", str(recall))
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS", str(capture))
    server.routes[PREPARE] = Reply(200, prepared(None, status="empty"))
    out, err = run_hook(hook_module, dict(PROMPT, prompt="Recall context"))
    assert bool(server.bodies(PREPARE)) == recall
    assert bool(server.bodies(CAPTURE)) == capture
    if not recall and not capture:
        assert not server.requests
        assert not out and not err
    else:
        assert json.loads(out)["hookSpecificOutput"]["additionalContext"] == task_outcome_guidance
