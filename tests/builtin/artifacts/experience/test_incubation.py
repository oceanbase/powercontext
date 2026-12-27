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

import pytest

from powercontext.builtin.artifacts.experience import (
    MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS,
    ExperienceContent,
    ExperienceIncubationCandidate,
    ExperienceIncubationInput,
    ExperienceIncubationOutput,
    FailureRecord,
    FailureSignature,
    FailureVerification,
    LLMExperienceCandidatePipeline,
)
from powercontext.builtin.inference import GenerationResult, InferenceBudgetExceededError, InvalidInferenceOutputError
from powercontext.builtin.sources import ContentSource
from powercontext.sources import SourceMaterialization, SourceRef


class _Generator:
    def __init__(self, output: ExperienceIncubationOutput) -> None:
        self.output = output
        self.inputs: list[ExperienceIncubationInput] = []

    async def generate(self, value: ExperienceIncubationInput, /) -> GenerationResult[ExperienceIncubationOutput]:
        self.inputs.append(value)
        return GenerationResult(output=self.output)


def _source(
    source_id: str,
    *,
    content: str = "The verified repair passed.",
    kind: str = "task-outcome",
) -> ContentSource:
    return ContentSource(
        name=source_id,
        materialization=SourceMaterialization.CAPTURED,
        content=content,
        metadata={"kind": kind},
    )


def _proposal() -> ExperienceContent:
    return ExperienceContent(
        situation="A strict configuration fixture failed.",
        action="Set the mode to strict and ran the fixture.",
        outcome="The independently observed check passed.",
        lesson="Run the strict fixture after changing configuration.",
    )


def _failure_proposal() -> ExperienceContent:
    failure = FailureRecord(
        signature=FailureSignature(recall_cue="strict configuration check"),
        repair_surface="acceptance_check",
        verification=FailureVerification(condition="Configuration changed", check_subject="strict configuration check"),
    )
    return _proposal().model_copy(update={"failure": failure})


def test_narrative_lesson_keeps_its_text_and_sources_without_duplicate_failure_tracking() -> None:
    proposal = _failure_proposal()
    generator = _Generator(
        ExperienceIncubationOutput(
            candidates=(
                ExperienceIncubationCandidate(proposal=proposal),
                ExperienceIncubationCandidate(proposal=_proposal(), evidence_ids=("source:content/task-1",)),
            )
        )
    )
    pipeline = LLMExperienceCandidatePipeline(generator)
    (candidate,) = asyncio.run(pipeline.incubate((_source("task-1"),)))
    assert len(generator.inputs) == 1
    assert candidate.proposal == _proposal()
    assert candidate.sources == (SourceRef(source_type="content", source_id="task-1"),)


@pytest.mark.parametrize("structured", ['  {"status":"failed"}', '{"broken":', ' \ufeff{"broken":', "schema-tagged"])
def test_only_the_cited_narratives_can_omit_failure_tracking(structured) -> None:
    task = _source("task-2", content=structured)
    if structured == "schema-tagged":
        task.metadata["schema"] = "powercontext.task-outcome.v1"
    first, second = "source:content/task-1", "source:content/task-2"
    proposal = _failure_proposal()
    generator = _Generator(
        ExperienceIncubationOutput(
            candidates=tuple(
                ExperienceIncubationCandidate(proposal=proposal, evidence_ids=ids)
                for ids in ((first,), (second,), (first, second))
            )
        )
    )
    pipeline = LLMExperienceCandidatePipeline(generator)
    narrative, structured_only, mixed = asyncio.run(pipeline.incubate((_source("task-1"), task)))
    assert narrative.proposal == _proposal()
    assert structured_only.proposal == mixed.proposal == proposal


def test_pipeline_maps_only_bounded_task_outcomes_to_exact_source_refs() -> None:
    async def scenario() -> None:
        generator = _Generator(
            ExperienceIncubationOutput(
                candidates=(
                    ExperienceIncubationCandidate(
                        proposal=_proposal(),
                        evidence_ids=(
                            "source:content/task-1",
                            "source:content/task-1",
                        ),
                    ),
                )
            )
        )
        pipeline = LLMExperienceCandidatePipeline(generator)

        candidates = await pipeline.incubate((
            _source("ordinary", kind="prompt"),
            _source("task-1", content="x" * (MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS - 1)),
        ))

        assert len(generator.inputs) == 1
        assert generator.inputs[0].evidence[0].evidence_id == "source:content/task-1"
        assert len(generator.inputs[0].evidence[0].content) == MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS - 1
        assert candidates[0].proposal == _proposal()
        assert candidates[0].sources == (SourceRef(source_type="content", source_id="task-1"),)

    asyncio.run(scenario())


def test_pipeline_rejects_a_task_outcome_that_exceeds_the_case_bound() -> None:
    async def scenario() -> None:
        generator = _Generator(ExperienceIncubationOutput(candidates=()))
        pipeline = LLMExperienceCandidatePipeline(generator)

        with pytest.raises(InferenceBudgetExceededError) as rejected:
            await pipeline.incubate((_source("task-1", content="x" * (MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS + 1)),))

        assert rejected.value.decision.operation == "experience.incubate"
        assert rejected.value.decision.dimension == "input_bytes"
        assert rejected.value.decision.estimated_value == MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS + 1
        assert generator.inputs == []

    asyncio.run(scenario())


def test_pipeline_skips_generation_when_the_window_has_no_task_outcomes() -> None:
    async def scenario() -> None:
        generator = _Generator(ExperienceIncubationOutput())
        pipeline = LLMExperienceCandidatePipeline(generator)

        candidates = await pipeline.incubate((_source("ordinary", kind="prompt"),))

        assert candidates == ()
        assert generator.inputs == []

    asyncio.run(scenario())


def test_pipeline_rejects_evidence_outside_the_current_window() -> None:
    async def scenario() -> None:
        generator = _Generator(
            ExperienceIncubationOutput(
                candidates=(
                    ExperienceIncubationCandidate(
                        proposal=_proposal(),
                        evidence_ids=("source:content/not-in-window",),
                    ),
                )
            )
        )
        pipeline = LLMExperienceCandidatePipeline(generator)

        with pytest.raises(InvalidInferenceOutputError):
            await pipeline.incubate((_source("task-1"),))

    asyncio.run(scenario())
