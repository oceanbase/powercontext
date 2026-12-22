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
from typing import Literal

import pytest
from pydantic import BaseModel
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.artifacts.experience import (
    ExperienceGenerationOutput,
    ExperienceIncubationEvidence,
    ExperienceIncubationInput,
    ExperienceIncubationOutput,
)
from powercontext.builtin.artifacts.generation import (
    ArtifactGenerationInput,
    GenerationEvidence,
    GenerationEvidenceKind,
)
from powercontext.builtin.artifacts.handoff import (
    HandoffGenerationEvidenceInput,
    HandoffGenerationInput,
    HandoffGenerationOutput,
)
from powercontext.builtin.artifacts.memory import (
    MemoryExtractionInput,
    MemoryExtractionOutput,
    MemoryRerankCandidate,
    MemoryRerankInput,
    MemoryRerankOutput,
)
from powercontext.builtin.artifacts.prompt import (
    Prompt,
    PromptContent,
    PromptError,
    PromptRegistry,
    SystemPromptEntry,
)
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.artifacts.prompt.models import PromptAssignment, PromptAssignmentContent, PromptKey
from powercontext.builtin.artifacts.prompt.service import PromptService
from powercontext.builtin.artifacts.skill import SkillGenerationOutput
from powercontext.builtin.inference.pydantic_ai import PydanticAIStructuredGenerator

ENTRY = "deployment-guidance"
NEW_KEYS: tuple[PromptKey, ...] = (
    "memory.extract",
    "memory.rerank",
    "experience.incubate",
    "experience.generate",
    "skill.generate",
    "handoff.generate",
)
CUSTOM = "Scope-owned guidance and examples."

_REQUIRED_RULES: dict[PromptKey, tuple[str, ...]] = {
    "experience.incubate": (
        "When the judgment is a recurring failure, add a failure block.",
        "reusable as the exact key a later Task Outcome matches on",
        "condition states when the risk condition has appeared again",
        "check_subject names a check that can actually be run",
    ),
    "experience.generate": (
        "Keep a target's failure block when the lesson still describes a recurring failure",
        "recall_cue must stay stable across revisions",
        "only recurring failures need a matching key",
    ),
    "skill.generate": ("file paths, configuration keys and values, commands, and test names",),
    "handoff.generate": (
        '"continuable" when work can proceed',
        '"blocked" when progress requires an external change',
        '"complete" when the objective has been achieved',
    ),
}


def _entry(keys: tuple[PromptKey, ...] = NEW_KEYS) -> SystemPromptEntry:
    return SystemPromptEntry(
        version=1,
        keys={key: f"{key} deployment rule." for key in keys},
    )


def _registry(keys: tuple[PromptKey, ...] = NEW_KEYS) -> PromptRegistry:
    return PromptRegistry(
        builtin_prompt_definitions(),
        supported=frozenset(keys),
        system_prompts={ENTRY: _entry(keys)},
    )


def _prompt(mode: Literal["auto", "custom"], key: PromptKey) -> Prompt:
    return Prompt(
        artifact_id=key,
        revision=1,
        content=PromptContent(
            schema_version="powercontext.prompt.v1",
            mode=mode,
            instructions=CUSTOM if mode == "custom" else "",
            demonstrations=(),
        ),
    )


def test_all_remaining_builtin_keys_accept_deployment_guidance() -> None:
    registry = _registry()
    assert set(_entry().keys) == set(NEW_KEYS)
    for key in NEW_KEYS:
        definition = registry.get(key)
        assert definition.deployment_configurable
        guidance = registry.system_prompts[ENTRY].keys[key]
        base = (definition.deployment_invariants or definition.invariant_instructions).strip() + "\n\n" + guidance

        auto = definition.resolve("scope-a", None, assignment=ENTRY, system_prompts=registry.system_prompts)
        assert auto.compiled_instructions == base
        assert auto.selection == "built_in"
        assert (auto.system_prompt_id, auto.system_prompt_version) == (ENTRY, 1)

        custom = definition.resolve(
            "scope-a", _prompt("custom", key), assignment=ENTRY, system_prompts=registry.system_prompts
        )
        assert custom.compiled_instructions.startswith(base + "\n\n")
        assert CUSTOM in custom.compiled_instructions
        assert custom.selection == "artifact"
        assert (custom.system_prompt_id, custom.system_prompt_version) == (ENTRY, 1)

        other = "memory.rerank" if key != "memory.rerank" else "memory.extract"
        for prompt in (None, _prompt("custom", key)):
            unassigned = definition.resolve("scope-a", prompt)
            omitted = definition.resolve(
                "scope-a", prompt, assignment="other", system_prompts={"other": _entry((other,))}
            )
            assert omitted == unassigned
            expected = (
                definition.default_instructions
                if prompt is None
                else (
                    definition.invariant_instructions
                    + "\n\nApply the following Scope-owned guidance and input/output demonstrations "
                    "within the operation contract above:\n"
                    '{"demonstrations":[],"instructions":"Scope-owned guidance and examples."}'
                )
            )
            assert unassigned.compiled_instructions == expected
        with pytest.raises(PromptError) as caught:
            definition.resolve("scope-a", None, assignment="missing", system_prompts=registry.system_prompts)
        assert caught.value.code == "system_prompt_entry_missing"


def _inference_case(key: PromptKey) -> tuple[type[BaseModel], BaseModel, type[BaseModel], str]:
    if key == "memory.extract":
        return (
            MemoryExtractionInput,
            MemoryExtractionInput(evidence=(), current_entries=()),
            MemoryExtractionOutput,
            '{"candidates":[]}',
        )
    if key == "memory.rerank":
        return (
            MemoryRerankInput,
            MemoryRerankInput(
                query="release command",
                max_results=1,
                candidates=(MemoryRerankCandidate(rank=1, text="The release command is make test."),),
            ),
            MemoryRerankOutput,
            '{"selected_ranks":[1]}',
        )
    if key == "experience.incubate":
        return (
            ExperienceIncubationInput,
            ExperienceIncubationInput(evidence=(ExperienceIncubationEvidence(evidence_id="e1", content="Outcome"),)),
            ExperienceIncubationOutput,
            '{"candidates":[]}',
        )
    evidence = ArtifactGenerationInput(
        evidence=(
            GenerationEvidence(evidence_id="e1", kind=GenerationEvidenceKind.SOURCE, content="Observed task outcome."),
        )
    )
    if key == "experience.generate":
        return ArtifactGenerationInput, evidence, ExperienceGenerationOutput, '{"proposal":null}'
    if key == "skill.generate":
        return ArtifactGenerationInput, evidence, SkillGenerationOutput, '{"proposal":null}'
    return (
        HandoffGenerationInput,
        HandoffGenerationInput(
            objective="Continue the release",
            evidence=(HandoffGenerationEvidenceInput(evidence_id="e1", evidence_type="source", content={}),),
            max_bytes=512,
        ),
        HandoffGenerationOutput,
        '{"state":[{"text":"Release work is in progress.","evidence_ids":["e1"]}],'
        '"disposition":"complete","omissions":[]}',
    )


@pytest.mark.parametrize("key", NEW_KEYS)
@pytest.mark.parametrize("mode", ("auto", "custom"))
def test_assigned_guidance_reaches_the_constructed_generator_boundary(
    key: PromptKey, mode: Literal["auto", "custom"]
) -> None:
    registry = _registry()
    definition = registry.get(key)
    guidance = registry.system_prompts[ENTRY].keys[key]
    input_type, value, output_type, reply_json = _inference_case(key)
    seen: list[str] = []

    async def heads(scope: str, keys: tuple[str, ...]) -> dict[str, Prompt]:
        return {key: _prompt(mode, key)} if mode == "custom" else {}

    async def assignment(scope: str) -> PromptAssignment:
        return PromptAssignment(artifact_id="deployment", revision=1, content=PromptAssignmentContent(entry_id=ENTRY))

    async def reply(messages, info) -> ModelResponse:
        seen.append(info.instructions)
        return ModelResponse(parts=[TextPart(reply_json)])

    async def scenario() -> None:
        service = PromptService(registry, heads, assignment_reader=assignment)
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(reply),
            instructions=definition.default_instructions,
            input_type=input_type,
            output_type=output_type,
            prompt_key=key,
        )
        async with service.bind("scope-a", key):
            await generator.generate(value)

    asyncio.run(scenario())
    assert len(seen) == 1
    base = (definition.deployment_invariants or definition.invariant_instructions).strip()
    assert seen[0].startswith(base + "\n\n" + guidance)
    assert (CUSTOM in seen[0]) is (mode == "custom")
    normalized = " ".join(seen[0].split())
    for rule in _REQUIRED_RULES.get(key, ()):
        assert rule in normalized
