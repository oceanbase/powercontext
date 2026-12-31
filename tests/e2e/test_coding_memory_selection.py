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
"""Coding guidance in both processing modes, checked with a controlled model fixture.

The fixture answers with prepared statements, so these tests say nothing about how well a real model follows the
guidance; ``evaluation/memory/atomic_extraction`` compares that. What they establish is that the built-in coding
guidance is what a request carries in each mode, that Scope guidance is added to it while a deployment system prompt
replaces it, that Core itself filters no statement, and that a kept fact is stored with its exact text and only the
Source that states it.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.artifacts.atomic_memory.extraction import atomic_memory_extraction_instructions
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.artifacts.prompt import PromptContent, PromptKey, PromptRegistry, SystemPromptEntry
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, composition, open_builtin_contexts
from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from powercontext.builtin.tags import ArtifactTagTarget

SCOPE = "kestrel"
KEY: PromptKey = "atomic_memory.extract"
REQUIREMENT = 'Kestrel declares `requires-python = ">=3.11"` in `pyproject.toml`.'
VARIABLE = "Kestrel integration tests are skipped without an error when `KESTREL_BROKER_URL` is unset."
LOCAL = "The machine at hand has Python 3.9.18 and no `hadolint`; the checkout is at `/srv/checkouts/kestrel-wt2`."
CUSTOM_GUIDANCE = "Keep every statement about the environment."
# The mixed session: a request, what one machine happens to have, and what the project needs.
SESSION = {
    "request": "Get the Kestrel integration tests running in this checkout.",
    "machine": LOCAL,
    "project": f"{REQUIREMENT} {VARIABLE}",
}
STATEMENTS = {REQUIREMENT: "constraint", VARIABLE: "fact", LOCAL: "fact"}


class _GuidanceFollowingModel:
    """Propose every statement of the evidence, leaving out the local one only when told by the coding guidance."""

    def __init__(self) -> None:
        self.instructions: list[str] = []
        self.evidence: dict[str, str] = {}

    async def respond(self, messages, info) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        instructions = request.instructions or ""
        prompt = next(part.content for part in request.parts if isinstance(part, UserPromptPart))
        assert isinstance(prompt, str)
        payload = json.loads(prompt.split("\n", 1)[0])
        return ModelResponse(parts=[TextPart(json.dumps(self._reply(payload, instructions)))])

    def _reply(self, payload: dict[str, Any], instructions: str) -> dict[str, Any]:
        if "proposal" in payload:
            # Per-candidate reconciliation compares facts of the same window; each one stands on its own.
            proposal = payload["proposal"]
            content = {name: proposal[name] for name in ("kind", "text", "description")}
            return {
                "action": "create",
                "compared_ids": [item["item_id"] for item in payload["related"]],
                "content": content,
                "evidence_ids": proposal["evidence_ids"],
                "reason": "The statements are independent.",
            }
        self.instructions.append(instructions)
        if "evidence" in payload:
            self.evidence = {
                item["evidence_id"]: json.dumps(item["content"], ensure_ascii=False) for item in payload["evidence"]
            }
        guided = atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING) in instructions
        proposals = [
            {
                "kind": kind,
                "text": text,
                "description": "Kestrel session statement",
                "evidence_ids": [key for key, value in self.evidence.items() if json.dumps(text)[1:-1] in value],
            }
            for text, kind in STATEMENTS.items()
            if text != LOCAL or not guided
        ]
        if "existing_memories" in payload:
            return {"operations": [{**item, "action": "create", "reason": "New statement."} for item in proposals]}
        if "Step 1" in instructions:
            return {"items": [{"memory": item["text"], "query": item["text"]} for item in proposals]}
        return {"candidates": proposals}


@pytest.fixture
def model(monkeypatch) -> _GuidanceFollowingModel:
    fixture = _GuidanceFollowingModel()

    async def open_model(*args, **kwargs):
        function = FunctionModel(fixture.respond)
        return function, function

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    return fixture


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
@pytest.mark.parametrize("guidance", ["built-in", "scope", "deployment"])
def test_mixed_session_stores_project_facts_and_no_machine_facts_under_built_in_guidance(
    tmp_path: Path,
    model: _GuidanceFollowingModel,
    mode: Literal["per_candidate", "one_pass"],
    guidance: Literal["built-in", "scope", "deployment"],
) -> None:
    async def run() -> None:
        runtime = RuntimeConfig(atomic_memory_processing_mode=mode, atomic_memory_related_mode="fts")
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'selection.db'}"), runtime=runtime
        )
        registry = PromptRegistry(
            builtin_prompt_definitions(),
            supported=frozenset({KEY}),
            system_prompts={"environment": SystemPromptEntry(version=1, keys={KEY: CUSTOM_GUIDANCE})},
        )
        async with AsyncExitStack() as resources:
            # The composed pipeline sends the instructions that a Server with this configuration sends.
            pipelines = await composition._generation_pipelines(
                InferenceConfig(generation_model="test"), runtime, resources, None, BUILTIN_SOURCE_REGISTRY
            )
            contexts = await resources.enter_async_context(
                open_builtin_contexts(config, candidate_pipeline=pipelines[1], prompt_registry=registry)
            )
            await contexts.get(SCOPE)
            if guidance == "scope":
                content = PromptContent(
                    schema_version="powercontext.prompt.v1",
                    mode="custom",
                    instructions=CUSTOM_GUIDANCE,
                    demonstrations=(),
                )
                await contexts.records.create_artifact(
                    SCOPE, "prompt", ArtifactWrite(content=content.model_dump(mode="json"), prompt_key=KEY)
                )
            if guidance == "deployment":
                await contexts.prompts.write_assignment(SCOPE, "environment", 0)
            for source_id, text in SESSION.items():
                await contexts.records.capture_source(SCOPE, "content", source_id, text, {})
            assert (await contexts.process_memory(SCOPE, 10)).processed

            stored = (await contexts.atomic_memory.for_scope(SCOPE).list(limit=20)).items
            expected = {REQUIREMENT: "project", VARIABLE: "project"}
            if guidance == "deployment":
                expected[LOCAL] = "machine"
            assert {
                item.artifact.content.text: [ref.source_id for ref in item.artifact.lineage.sources] for item in stored
            } == {text: [source_id] for text, source_id in expected.items()}
            assert {item.artifact.content.kind for item in stored} == {"constraint", "fact"}
            for item in stored:
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=item.ref.artifact_id)
                assert (await contexts.records.get_tags(SCOPE, target)).tags == ()

    asyncio.run(run())
    assert model.instructions
    assert all((CUSTOM_GUIDANCE in item) is (guidance != "built-in") for item in model.instructions)
    assert all("Exclude credentials, secrets" in item for item in model.instructions)
    assert all("reusable procedure is not Atomic Memory" in item for item in model.instructions)
