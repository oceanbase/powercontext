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
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import SecretStr

from powercontext.builtin.artifacts.handoff import HandoffDraft, HandoffGenerationRequest, HandoffStatement
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import InferenceConfig
from powercontext.cli.antigravity import AntigravityInstaller
from powercontext.cli.installation import PluginSource
from powercontext.cli.transport import SetupTransport
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings
from tests.e2e.atomic_memory_models import independent_atomic_memory_model
from tests.e2e.server_startup import wait_for_server_startup

PROJECT_ROOT = Path(__file__).resolve().parents[2]
AUTH_TOKEN = "antigravity-e2e-token"  # noqa: S105 - non-secret test credential.
AUTHORIZATION = f"Bearer {AUTH_TOKEN}"


class _DeterministicHandoffPipeline:
    async def generate(self, request: HandoffGenerationRequest, /) -> HandoffDraft:
        citations = tuple(item.citation for item in request.evidence)
        return HandoffDraft(
            objective=request.objective,
            state=(
                HandoffStatement(
                    text="Antigravity MCP exposes the explicit Handoff lifecycle.",
                    citations=citations,
                ),
            ),
            disposition="continuable",
            next_action=HandoffStatement(text="Continue from the inspected Prepared Handoff.", citations=citations),
        )


def _install_antigravity_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_url: str,
    authentication_enabled: bool,
) -> tuple[Path, dict[str, str]]:
    clean_home = tmp_path / "clean-home"
    agy_cfg = clean_home / ".gemini" / "config"
    pc_home = tmp_path / "pc-home"
    plugin_data = tmp_path / "plugin-data"
    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: agy_cfg)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(pc_home))
    if authentication_enabled:
        monkeypatch.setenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", AUTHORIZATION)
    else:
        monkeypatch.delenv("POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION", raising=False)

    installer = AntigravityInstaller()
    installed = installer.install(PluginSource(str(PROJECT_ROOT)))
    plugin_dir = Path(installed["plugin_path"])
    installer.configure(SetupTransport(host="antigravity", server_url=base_url, allow_insecure_http=True))

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("POWERCONTEXT_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update({
        "HOME": str(clean_home),
        "USERPROFILE": str(clean_home),
        "POWERCONTEXT_HOME": str(pc_home),
        "PLUGIN_DATA": str(plugin_data),
        # The address from setup must win; nothing listens on this one.
        "POWERCONTEXT_CLIENT_SERVER_URL": "http://127.0.0.1:9",
        "POWERCONTEXT_ANTIGRAVITY_FLUSH_ON_CAPTURE": "true",
        "POWERCONTEXT_ANTIGRAVITY_HTTP_BUDGET_SECONDS": "10",
        "POWERCONTEXT_ANTIGRAVITY_REQUEST_TIMEOUT_SECONDS": "6",
    })
    return plugin_dir, env


def _run_antigravity_hook(
    plugin_dir: Path,
    event_name: str,
    payload: dict[str, object],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    script = "hooks/bind_tools.py" if event_name == "pre-tool-use" else "hooks/hook.py"
    cmd = [sys.executable, "-S", str(plugin_dir / script)]
    if event_name != "pre-tool-use":
        cmd.append(event_name)
    return subprocess.run(
        cmd,
        cwd=plugin_dir,
        env=env,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )


def _create_scope(base_url: str, *, authorization: str | None, key: str) -> str:
    headers = {"Authorization": authorization} if authorization is not None else None
    response = httpx.post(
        f"{base_url}/v1/scopes",
        headers=headers,
        json={
            "title": "Antigravity service chain",
            "summary": "End-to-end Antigravity hook and MCP verification.",
            "idempotency_key": key,
        },
        timeout=5,
    )
    response.raise_for_status()
    return response.json()["scope_id"]


@pytest.mark.parametrize("authentication_enabled", [False, True], ids=["public", "authenticated"])
def test_antigravity_hooks_replay_repeated_prompts_and_recall_shared_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_enabled: bool,
) -> None:
    monkeypatch.setattr(
        "pydantic_ai.models.infer_model",
        lambda _, **_kwargs: independent_atomic_memory_model("Use PowerContext as the shared project context service."),
    )
    db_path = tmp_path / "runtime.db"
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr(AUTH_TOKEN) if authentication_enabled else None),
            access=AccessControlConfig(mode="enforced" if authentication_enabled else "disabled"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=True),
        )
    )

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host, port = listener.getsockname()
    base_url = f"http://{host}:{port}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        wait_for_server_startup(server, thread)
        plugin_dir, base_env = _install_antigravity_plugin(
            tmp_path,
            monkeypatch,
            base_url=base_url,
            authentication_enabled=authentication_enabled,
        )
        scope_id = _create_scope(
            base_url,
            authorization=AUTHORIZATION if authentication_enabled else None,
            key="agy-repeated-turns",
        )
        env = {**base_env, "POWERCONTEXT_ANTIGRAVITY_SCOPE_ID": scope_id}
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        transcript = tmp_path / "transcript_full.jsonl"

        started = _run_antigravity_hook(
            plugin_dir,
            "session-start",
            {
                "conversationId": "agy-session-a",
                "cwd": str(workspace),
                "workspacePaths": [str(workspace)],
                "transcriptPath": str(transcript),
                "hookEventName": "SessionStart",
            },
            env=env,
        )
        assert json.loads(started.stdout) == {}
        assert AUTH_TOKEN not in started.stderr

        prompt_a = "Continue checking the shared project context service."
        prompt_b = "Remember the shared project context service."
        turns = [prompt_a, prompt_a, prompt_b, prompt_a]
        step_idx = 0
        for prompt in turns:
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({
                        "step_index": step_idx,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "content": prompt,
                    })
                    + "\n"
                )
            submitted = _run_antigravity_hook(
                plugin_dir,
                "pre-invocation",
                {
                    "conversationId": "agy-session-a",
                    "cwd": str(workspace),
                    "workspacePaths": [str(workspace)],
                    "transcriptPath": str(transcript),
                    "lastUserInput": prompt,
                    "invocationNum": 0,
                    "initialNumSteps": step_idx + 1,
                    "hookEventName": "PreInvocation",
                },
                env=env,
            )
            injected = json.loads(submitted.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "record_task_outcome" in injected
            assert AUTH_TOKEN not in submitted.stderr

            # Model step and an in-turn tool loop invocation must not store duplicate Sources.
            step_idx += 1
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({
                        "step_index": step_idx,
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "content": "ok",
                    })
                    + "\n"
                )
            step_idx += 1
            loop_call = _run_antigravity_hook(
                plugin_dir,
                "pre-invocation",
                {
                    "conversationId": "agy-session-a",
                    "cwd": str(workspace),
                    "workspacePaths": [str(workspace)],
                    "transcriptPath": str(transcript),
                    "lastUserInput": prompt,
                    "invocationNum": 1,
                    "initialNumSteps": step_idx,
                    "hookEventName": "PreInvocation",
                },
                env=env,
            )
            assert json.loads(loop_call.stdout) == {}

        # Verify all four turns (A, A, B, A) were persisted under distinct turn IDs.
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT payload FROM pc_sources WHERE scope_id = ? ORDER BY journal_position ASC",
                (scope_id,),
            ).fetchall()
        stored_values = [json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)["value"] for (raw,) in rows]
        assert [item["content"] for item in stored_values] == [prompt_a, prompt_a, prompt_b, prompt_a]
        turn_ids = [item["metadata"]["turn_id"] for item in stored_values]
        assert len(set(turn_ids)) == 4

        # A second Antigravity session recalls the extracted Atomic Memory alongside task-outcome guidance.
        transcript_b = tmp_path / "transcript_b_full.jsonl"
        transcript_b.write_text(
            json.dumps({
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>\nWhich shared project context service should we use?\n</USER_REQUEST>",
            })
            + "\n",
            encoding="utf-8",
        )
        recalled = _run_antigravity_hook(
            plugin_dir,
            "pre-invocation",
            {
                "conversationId": "agy-session-b",
                "workspacePaths": [workspace.as_uri()],
                "transcriptPath": str(transcript_b),
                "lastUserInput": "<USER_REQUEST>\nWhich shared project context service should we use?\n</USER_REQUEST>",
                "invocationNum": 0,
                "initialNumSteps": 1,
            },
            env=env,
        )
        recalled_text = json.loads(recalled.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "record_task_outcome" in recalled_text
        assert "Use PowerContext as the shared project context service." in recalled_text
        assert AUTH_TOKEN not in recalled.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()


@pytest.mark.parametrize("authentication_enabled", [False, True], ids=["public", "authenticated"])
def test_antigravity_plugin_mcp_and_pre_tool_use_support_explicit_workflows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_enabled: bool,
) -> None:
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr(AUTH_TOKEN) if authentication_enabled else None),
            access=AccessControlConfig(mode="enforced" if authentication_enabled else "disabled"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'mcp.db'}"),
            mcp=McpConfig(enabled=True),
        ),
        handoff_pipeline=_DeterministicHandoffPipeline(),
    )

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host, port = listener.getsockname()
    base_url = f"http://{host}:{port}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        wait_for_server_startup(server, thread)
        plugin_dir, base_env = _install_antigravity_plugin(
            tmp_path,
            monkeypatch,
            base_url=base_url,
            authentication_enabled=authentication_enabled,
        )
        scope_id = _create_scope(
            base_url,
            authorization=AUTHORIZATION if authentication_enabled else None,
            key="agy-mcp-workflow",
        )
        env = {**base_env, "POWERCONTEXT_ANTIGRAVITY_SCOPE_ID": scope_id}
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        bound = _run_antigravity_hook(
            plugin_dir,
            "pre-tool-use",
            {
                "conversationId": "agy-mcp-session",
                "cwd": str(workspace),
                "workspacePaths": [str(workspace)],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "powercontext_powercontext",
                        "ToolName": "remember_memory",
                        "Arguments": {
                            "scope_id": "wrong-agent-scope",
                            "kind": "decision",
                            "text": "Use Antigravity MCP for explicit operations.",
                            "reason": "E2E service chain verification.",
                        },
                    },
                },
            },
            env=env,
        )
        decision = json.loads(bound.stdout)
        assert decision["decision"] == "ask"
        bound_args: dict[str, Any] = decision["overwrite"]["Arguments"]
        assert bound_args["scope_id"] == scope_id

        mcp_entry = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"][
            "powercontext"
        ]
        endpoint = mcp_entry["url"]
        headers = mcp_entry.get("headers", {})
        result = asyncio.run(_exercise_explicit_mcp_workflows(endpoint, headers, scope_id, bound_args))
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()

    assert result == {
        "memory_state": "forgotten",
        "memory_text": "Use the Antigravity plugin MCP transport for explicit operations.",
        "temporary_selection": "prepared",
        "committed_family": "handoff",
        "latest_matches_commit": True,
    }


async def _exercise_explicit_mcp_workflows(
    endpoint: str,
    headers: dict[str, str],
    scope_id: str,
    remember_args: dict[str, Any],
) -> dict[str, object]:
    async with Client(StreamableHttpTransport(endpoint, headers=headers)) as client:
        remembered = (await client.call_tool("remember_memory", remember_args)).structured_content or {}
        memory = remembered["records"][0]["artifact"]
        target = {"scope_id": scope_id, "family": memory["family"], "artifact_id": memory["artifact_id"]}
        head = (await client.call_tool("get_artifact", target)).structured_content or {}
        revised = (
            await client.call_tool(
                "replace_artifact",
                {
                    **target,
                    "If-Match": head["etag"],
                    "content": {
                        "kind": "decision",
                        "text": "Use the Antigravity plugin MCP transport for explicit operations.",
                    },
                },
            )
        ).structured_content or {}
        state = (
            await client.call_tool(
                "get_atomic_memory_state",
                {"scope_id": scope_id, "artifact_id": memory["artifact_id"]},
            )
        ).structured_content or {}
        assert state["artifact"]["revision"] == revised["artifact"]["revision"]
        retired = (
            await client.call_tool(
                "change_atomic_memory_lifecycle",
                {
                    "scope_id": scope_id,
                    "target": {"artifact": state["artifact"], "state_version": state["state_version"]},
                    "state": "forgotten",
                },
            )
        ).structured_content or {}

        captured = (
            await client.call_tool(
                "capture_content_source",
                {
                    "scope_id": scope_id,
                    "source_id": "agy-mcp-handoff-boundary",
                    "content": "The Antigravity MCP integration completed its explicit workflow checks.",
                },
            )
        ).structured_content or {}
        activation = (
            await client.call_tool(
                "activate_handoff",
                {
                    "scope_id": scope_id,
                    "boundary_source": captured["source"],
                    "objective": "Transfer the verified Antigravity MCP integration state.",
                },
            )
        ).structured_content or {}
        prepared = (
            await client.call_tool(
                "finalize_handoff",
                {"scope_id": scope_id, "draft": activation["draft"]},
            )
        ).structured_content or {}
        temporary = (
            await client.call_tool(
                "continue_handoff",
                {"scope_id": scope_id, "selection": "prepared", "prepared": prepared},
            )
        ).structured_content or {}
        committed = (
            await client.call_tool(
                "commit_handoff",
                {"scope_id": scope_id, "handoff": prepared},
            )
        ).structured_content or {}
        latest = (
            await client.call_tool(
                "continue_handoff",
                {"scope_id": scope_id, "selection": "latest"},
            )
        ).structured_content or {}

    return {
        "memory_state": retired["records"][0]["state"],
        "memory_text": retired["records"][0]["text"],
        "temporary_selection": temporary["selection"],
        "committed_family": committed["reference"]["family"],
        "latest_matches_commit": latest["selected_revision"] == committed["reference"],
    }
