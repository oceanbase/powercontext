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
from pathlib import Path

import pytest

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    BuiltinConfig,
    RuntimeConfig,
    open_builtin_contexts,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import InferenceConfig


def _config(tmp_path: Path) -> BuiltinConfig:
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'default-off.db'}"),
        runtime=RuntimeConfig(decision_assistance_enabled=False),
    )


@pytest.mark.parametrize(
    ("runtime_config", "inference_config"),
    [
        pytest.param(RuntimeConfig(), InferenceConfig(), id="default-off"),
        pytest.param(RuntimeConfig(decision_assistance_enabled=False), InferenceConfig(), id="explicit-off"),
        pytest.param(
            RuntimeConfig(decision_assistance_enabled=False),
            InferenceConfig(decision_model="openai-chat:decision-model"),
            id="explicit-off-with-configured-model",
        ),
    ],
)
def test_disabled_decision_builds_no_backend_and_no_readiness_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_config: RuntimeConfig,
    inference_config: InferenceConfig,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'decision-off.db'}"),
        runtime=runtime_config,
        inference=inference_config,
    )

    async def scenario() -> None:
        async with open_builtin_runtime(config) as runtime:
            assert runtime.decision_model is None
            decision_probe = next(
                dep for dep in runtime.readiness_snapshot().dependencies if dep.name == "inference.decision"
            )
            assert decision_probe.blocking is False
            assert decision_probe.status == "disabled"

    asyncio.run(scenario())


def test_disabled_decision_leaves_the_ordinary_memory_path_unchanged(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with open_builtin_contexts(_config(tmp_path)) as contexts:
            await contexts.get("project")
            stored = await contexts.records.create_artifact(
                "project", "atomic-memory", ArtifactWrite(content={"kind": "decision", "text": "Baseline memory."})
            )
            assert stored.family == "atomic-memory" and stored.revision == 1
            result = await contexts.atomic_memory.for_scope("project").search("baseline", mode="text")

            assert [hit.text for hit in result.hits] == ["Baseline memory."]

    asyncio.run(scenario())
