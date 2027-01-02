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

"""Scripted model replies exercise the actual coding prompts, processing modes and evidence lineage."""

from __future__ import annotations

import asyncio
import json
from typing import Literal

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from powercontext.builtin.artifacts.atomic_memory.extraction import atomic_memory_extraction_instructions
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.builtin.scope import ScopeDraft


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_mixed_coding_window_keeps_only_supported_constraint(
    monkeypatch, tmp_path, mode: Literal["per_candidate", "one_pass"]
) -> None:
    local = "The interpreter installed on this laptop is Python 3.9."
    fact = "For Linux builds the Atlas repository requires Python >=3.10 in pyproject.toml."
    content = {"kind": "constraint", "text": fact, "description": "Atlas Linux interpreter requirement"}
    evidence: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            part.content
            for message in reversed(messages)
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, str)
        )
        if prompt == "Reply with one token.":
            return ModelResponse(parts=[TextPart("ok")])
        request = json.loads(prompt.split("\n", 1)[0])
        if "evidence" in request:
            assert atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING) in (info.instructions or "")
            assert "installed version" in (info.instructions or "")
            observation, constraint = request["evidence"]
            assert local in json.dumps(observation) and fact in json.dumps(constraint)
            evidence.append(constraint["evidence_id"])
            if mode == "per_candidate":
                output = {"candidates": [{**content, "evidence_ids": evidence}]}
            else:
                output = {"items": [{"memory": "Atlas builds", "details": ["Linux Python range"], "query": "Atlas"}]}
        elif "proposal" in request:
            assert request["proposal"]["evidence_ids"] == evidence
            output = {
                "action": "create",
                "content": content,
                "compared_ids": [],
                "reason": "Documented requirement.",
                "evidence_ids": evidence,
            }
        else:
            assert request == {"existing_memories": []}
            output = {
                "operations": [
                    {
                        **content,
                        "action": "create",
                        "target_ids": [],
                        "reason": "Documented requirement.",
                        "evidence_ids": evidence,
                    }
                ]
            }
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    monkeypatch.setattr("pydantic_ai.models.infer_model", lambda _name, **_kwargs: FunctionModel(respond))

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'coding.db'}"),
            runtime=RuntimeConfig(atomic_memory_processing_mode=mode, atomic_memory_related_mode="fts"),
            inference=InferenceConfig(generation_model="provider:test-model"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes and runtime.atomic_memory
            scope = await runtime.scopes.create(ScopeDraft(title="Atlas", summary="Builds", idempotency_key="atlas"))
            for key, text in (("laptop", local), ("requirement", fact)):
                await runtime.sources.for_scope(scope.scope_id).capture(
                    CaptureSource(source_id=key, content=text, metadata={})
                )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            await memory.flush()
            (entry,) = (await memory.list()).items
            assert len(evidence) == 1
            assert entry.artifact.content.kind == "constraint"
            assert entry.artifact.content.text == fact
            assert [source.source_id for source in entry.artifact.lineage.sources] == ["requirement"]

    asyncio.run(scenario())
