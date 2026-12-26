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

"""Codex Source collectors use the current Server runner and SourcePlugin APIs."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

from tests.e2e.plugin_server import create_scope, running_server, wait_for

ROOT = Path(__file__).resolve().parents[2]
ROBOT = "codex-source-runner-token"


async def grant_scope_contribution(admin, scope: str) -> None:
    response = await admin.post(
        "/v1/access/bindings/create",
        json={
            "subject": {"type": "service", "id": "admin"},
            "resource": {"type": "scope", "scope_id": scope},
            "role": "scope.contributor",
            "idempotency_key": f"{scope}-admin",
        },
    )
    assert response.status_code == 201, response.text


async def add_target(admin, scope: str, capability: str, parameters: dict[str, str]) -> str:
    response = await admin.post(
        f"/v1/scopes/{scope}/source-targets",
        json={"runner": "codex-device", "capability": capability, "parameters": parameters},
    )
    assert response.status_code == 201, response.text
    return response.json()["target_id"]


async def run_agent(admin, plugins: Path, codex_home: Path) -> dict[str, object]:
    executable = Path(sys.executable).with_name("powercontext")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(executable),
        "source-agent",
        "--server",
        str(admin.base_url),
        "--plugins",
        str(plugins),
        "--name",
        "codex-device",
        "--once",
        env={**os.environ, "POWERCONTEXT_SOURCE_AGENT_TOKEN": ROBOT, "CODEX_HOME": str(codex_home)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), 120)
    assert process.returncode == 0, stderr.decode()
    return json.loads(stdout.decode().strip().splitlines()[-1])


async def source_types(admin, scope: str) -> set[str]:
    response = await admin.get(f"/v1/scopes/{scope}/sources", params={"limit": 100})
    assert response.status_code == 200, response.text
    return {item["source_type"] for item in response.json()["items"]}


def test_codex_session_and_memory_plugins_collect_with_device_runner(tmp_path: Path) -> None:
    asyncio.run(_collect(tmp_path))


async def _collect(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    session = home / "sessions" / "2026" / "rollout.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": {"session_id": "s1", "cwd": "/project"}}),
            json.dumps({"type": "turn_context", "payload": {"turn_id": "t1"}}),
            json.dumps({
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "keep this decision"},
            }),
        ])
        + "\n",
        encoding="utf-8",
    )
    oversized = session.with_name("oversized.jsonl")
    oversized.write_text(
        session.read_text(encoding="utf-8")
        + json.dumps({
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "x" * 200_001},
        })
        + "\n",
        encoding="utf-8",
    )
    for name, cwd, texts in [
        ("first.jsonl", "/first", ["continue"]),
        ("second.jsonl", "/second", ["continue", "later prompt"]),
    ]:
        (session.parent / name).write_text(
            "\n".join(
                json.dumps(record)
                for record in [
                    {"type": "session_meta", "payload": {"cwd": cwd}},
                    *[
                        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text}}
                        for text in texts
                    ],
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    memories = home / "memories"
    memories.mkdir(parents=True)
    (memories / "MEMORY.md").write_text("A derived memory note.\n", encoding="utf-8")
    (memories / "extra.md").write_text("A second derived memory note.\n", encoding="utf-8")

    plugins = tmp_path / "plugins"
    shutil.copytree(ROOT / "integrations/codex/source_plugin", plugins / "codex-history")
    shutil.copytree(ROOT / "integrations/codex/memory_source_plugin", plugins / "codex-memory-history")
    # Exercise two pages without hundreds of HTTP submissions.
    entry = plugins / "codex-memory-history" / "plugin.py"
    entry.write_text(
        entry.read_text(encoding="utf-8").replace(
            "Collect(schedule=Interval(seconds=60))", "Collect(schedule=Interval(seconds=60), max_items=1)"
        ),
        encoding="utf-8",
    )
    async with running_server(
        tmp_path, plugins, extra_env={"CODEX_HOME": str(home)}, identities={"robot": ROBOT}
    ) as admin:
        scope = await create_scope(admin, "codex-source-plugins")
        await grant_scope_contribution(admin, scope)
        robot_grant = await admin.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": "service", "id": "robot"},
                "resource": {"type": "scope", "scope_id": scope},
                "role": "scope.contributor",
                "idempotency_key": f"{scope}-robot",
            },
        )
        assert robot_grant.status_code == 201, robot_grant.text
        await run_agent(admin, plugins, home)  # Register the device runner before assigning targets.
        history_id = await add_target(admin, scope, "codex-history", {"session_file": "2026/rollout.jsonl"})
        missing_ids = [
            await add_target(admin, scope, "codex-history", {"session_file": f"2026/{name}.jsonl"})
            for name in ["first", "second"]
        ]
        oversized_id = await add_target(admin, scope, "codex-history", {"session_file": "2026/oversized.jsonl"})
        bad_id = await add_target(admin, scope, "codex-memory-history", {"path": "/outside.md"})
        memory_id = await add_target(admin, scope, "codex-memory-history", {"path": "."})
        await run_agent(admin, plugins, home)

        await wait_for(
            lambda: source_types(admin, scope),
            lambda types: {"codex-session-prompt", "codex-memory-snapshot"} <= types,
            log=tmp_path / "server.log",
        )
        response = await admin.get(f"/v1/scopes/{scope}/source-targets")
        targets = {item["target_id"]: item for item in response.json()["items"]}
        assert targets[history_id]["status"]["last_success_at"] is not None
        for target_id in missing_ids:
            assert targets[target_id]["status"]["last_error_code"] is None
            assert targets[target_id]["status"]["has_more"] is False
        prompts = await admin.get(f"/v1/scopes/{scope}/sources", params={"limit": 100})
        captured = [item for item in prompts.json()["items"] if item["source_type"] == "codex-session-prompt"]
        assert len(captured) == 4
        rejected = targets[oversized_id]["status"]
        assert rejected["last_error_code"] == "session_prompt_too_large", rejected
        assert rejected["last_success_at"] is None
        assert rejected["has_more"] is True
        assert "200000" in rejected["last_error_message"]
        assert targets[memory_id]["status"]["last_success_at"] is not None
        assert targets[memory_id]["status"]["has_more"] is True
        assert targets[bad_id]["status"]["last_error_code"] == "invalid_memory_path"

        await run_agent(admin, plugins, home)
        response = await admin.get(f"/v1/scopes/{scope}/source-targets")
        assert response.status_code == 200, response.text
        targets = {item["target_id"]: item for item in response.json()["items"]}
        assert targets[memory_id]["status"]["last_success_at"] is not None
        assert targets[memory_id]["status"]["last_error_code"] is None
        assert targets[memory_id]["status"]["has_more"] is False
        assert targets[oversized_id]["status"]["last_error_code"] == "session_prompt_too_large"
        assert targets[oversized_id]["status"]["has_more"] is True

        replay = await admin.get(f"/v1/scopes/{scope}/sources", params={"limit": 100})
        assert sum(item["source_type"] == "codex-session-prompt" for item in replay.json()["items"]) == 4

        # Correcting the rejected input allows a later attempt to confirm completion.
        oversized.write_text(session.read_text(encoding="utf-8"), encoding="utf-8")
        await run_agent(admin, plugins, home)
        response = await admin.get(f"/v1/scopes/{scope}/source-targets")
        targets = {item["target_id"]: item for item in response.json()["items"]}
        assert targets[oversized_id]["status"]["last_error_code"] is None
        assert targets[oversized_id]["status"]["last_success_at"] is not None
        assert targets[oversized_id]["status"]["has_more"] is False
        response = await admin.get(f"/v1/scopes/{scope}/sources", params={"limit": 100})
        assert response.status_code == 200, response.text
        assert sum(item["source_type"] == "codex-memory-snapshot" for item in response.json()["items"]) == 2
