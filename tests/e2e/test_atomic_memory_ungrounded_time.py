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

"""Exhausted correction of fabricated ISO dates degrades instead of stalling the window."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
    atomic_memory_extraction_instructions,
    validate_extraction_output,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryReconciliationContent,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
)
from powercontext.builtin.artifacts.memory.prompts import MemoryExtractionProfile
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError, character_token_estimator
from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_contexts
from tests.e2e.dream_support import memory_source_text

SCOPE = "project"
GROUNDED = "Rollout budget for the payments service is 100 requests per second."
FABRICATED_SOURCE = "Compare recent sessions for regressions."
FABRICATED_DATE = "2025-07-29 04:23:41 UTC"
OWNER = "Rollout owner for the payments service is the platform team."


class _DatingExtractor:
    def __init__(self, *, fabricate: bool = True) -> None:
        self.fabricate = fabricate

    async def generate(self, request: AtomicMemoryExtractionInput, /):
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=f"Pending since {FABRICATED_DATE}: {text}" if self.fabricate else text,
                        evidence_ids=(item.evidence_id,),
                        description="Extracted fixture fact",
                    )
                    for item in request.evidence
                    if (text := memory_source_text(item)) is not None
                )
            )
        )


class _FabricatedCreateReconciler:
    def __init__(self, *, fabricate: bool = True) -> None:
        self.fabricate = fabricate

    async def generate(self, request: AtomicMemoryReconciliationInput, /):
        text = f"{request.proposal.text} Pending since {FABRICATED_DATE}." if self.fabricate else request.proposal.text
        return GenerationResult(
            output=AtomicMemoryReconciliationOutput(
                action="create",
                compared_ids=tuple(item.item_id for item in request.related),
                content=AtomicMemoryReconciliationContent(
                    kind=request.proposal.kind,
                    text=text,
                    description="Reconciled fixture fact",
                ),
                evidence_ids=request.proposal.evidence_ids,
                reason="Retain the proposal facts.",
            )
        )


def _pipeline(extractor, reconciler) -> AtomicMemoryGenerationPipeline:
    return AtomicMemoryGenerationPipeline(
        extractor=extractor, reconciler=reconciler, estimator=character_token_estimator()
    )


def _config(tmp_path: Path) -> BuiltinConfig:
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'ungrounded.db'}"),
        runtime=RuntimeConfig(atomic_memory_related_mode="fts"),
    )


def test_extraction_exhaustion_drops_only_fabricated_candidates_and_advances(tmp_path: Path, caplog) -> None:
    pipeline = _pipeline(_DatingExtractor(), _FabricatedCreateReconciler())

    async def scenario() -> None:
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            memory = contexts.atomic_memory.for_scope(SCOPE)
            await contexts.records.capture_source(SCOPE, "content", "dated", f"shipped 2026-03-04: {GROUNDED}", {})
            await contexts.records.capture_source(SCOPE, "content", "dateless", FABRICATED_SOURCE, {})
            with caplog.at_level(logging.WARNING):
                result = await contexts.process_memory(SCOPE, 2)
            assert result.processed and result.current_cursor == 2
            (published,) = (await memory.list()).items
            assert published.artifact.content.text.startswith(f"Pending since {FABRICATED_DATE}:")
            assert FABRICATED_SOURCE not in published.artifact.content.text
            events = [
                record for record in caplog.records if getattr(record, "event", None) == "atomic_memory.ungrounded_time"
            ]
            assert events and events[0].outcome == "dropped" and events[0].dropped_count == 1

    asyncio.run(scenario())


def test_extraction_exhaustion_with_only_fabricated_candidates_advances_the_cursor(tmp_path: Path) -> None:
    pipeline = _pipeline(_DatingExtractor(), _FabricatedCreateReconciler())

    async def scenario() -> None:
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            memory = contexts.atomic_memory.for_scope(SCOPE)
            last = await contexts.records.capture_source(SCOPE, "content", "dateless", FABRICATED_SOURCE, {})
            result = await contexts.process_memory(SCOPE, 1)
            assert result.processed and result.current_cursor == last.position
            assert not (await memory.list()).items

    asyncio.run(scenario())


@pytest.mark.parametrize("has_related_memory", [False, True])
def test_extraction_recovery_keeps_the_source_of_an_uncited_candidate(tmp_path: Path, has_related_memory: bool) -> None:
    class UncitedExtractor(_DatingExtractor):
        async def generate(self, request: AtomicMemoryExtractionInput, /):
            candidates = (await super().generate(request)).output.candidates
            uncited = tuple(item.model_copy(update={"text": GROUNDED, "evidence_ids": ()}) for item in candidates)
            return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=(*candidates, *uncited)))

    async def scenario() -> None:
        pipeline = _pipeline(UncitedExtractor(), _FabricatedCreateReconciler(fabricate=False))
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            memory = contexts.atomic_memory.for_scope(SCOPE)
            if has_related_memory:
                await contexts.records.create_atomic_memories(SCOPE, ({"kind": "fact", "text": OWNER},))
                await contexts.process_memory(SCOPE, 1)
            captured = await contexts.records.capture_source(SCOPE, "content", "budget", GROUNDED, {})
            result = await contexts.process_memory(SCOPE, 1)
            assert result.processed and result.current_cursor == captured.position
            published = {item.artifact.content.text: item.artifact for item in (await memory.list()).items}
            assert published.keys() == ({GROUNDED, OWNER} if has_related_memory else {GROUNDED})
            lineage = published[GROUNDED].lineage
            assert [ref.source_id for ref in lineage.sources] == ["budget"]
            assert not lineage.artifacts

    asyncio.run(scenario())


def test_fabrication_does_not_hide_an_unavailable_citation(tmp_path: Path) -> None:
    class MixedExtractor(_DatingExtractor):
        async def generate(self, request: AtomicMemoryExtractionInput, /):
            (first,) = (await super().generate(request)).output.candidates
            invalid = first.model_copy(update={"text": GROUNDED, "evidence_ids": ("missing",)})
            return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=(first, invalid)))

    async def scenario() -> None:
        pipeline = _pipeline(MixedExtractor(), _FabricatedCreateReconciler())
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            await contexts.records.capture_source(SCOPE, "content", "dateless", FABRICATED_SOURCE, {})
            with pytest.raises(
                InvalidInferenceOutputError, match="each candidate must cite evidence_ids from the supplied Sources"
            ):
                await contexts.process_memory(SCOPE, 1)

    asyncio.run(scenario())


def test_reconciliation_exhaustion_keeps_the_proposal_without_the_rejected_text(tmp_path: Path, caplog) -> None:
    pipeline = _pipeline(_DatingExtractor(fabricate=False), _FabricatedCreateReconciler())

    async def scenario() -> None:
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            memory = contexts.atomic_memory.for_scope(SCOPE)
            await contexts.records.create_atomic_memories(SCOPE, ({"kind": "fact", "text": OWNER},))
            await contexts.process_memory(SCOPE, 1)
            await contexts.records.capture_source(SCOPE, "content", "budget", GROUNDED, {})
            with caplog.at_level(logging.WARNING):
                result = await contexts.process_memory(SCOPE, 1)
            assert result.processed and result.current_cursor == 2
            texts = {item.artifact.content.text for item in (await memory.list()).items}
            assert GROUNDED in texts and OWNER in texts
            assert not any(FABRICATED_DATE in text for text in texts)
            events = [
                record for record in caplog.records if getattr(record, "event", None) == "atomic_memory.ungrounded_time"
            ]
            assert events and events[0].outcome == "recovered"

    asyncio.run(scenario())


def test_pydantic_ai_bounded_correction_exhaustion_drops_fabricated_candidate(tmp_path: Path, caplog) -> None:
    calls = 0

    def model_reply(_messages, _info) -> ModelResponse:
        nonlocal calls
        calls += 1
        return ModelResponse(
            parts=[
                TextPart(
                    json.dumps({
                        "candidates": [
                            {
                                "kind": "fact",
                                "text": f"Shipped 2026-03-04: {GROUNDED}",
                                "description": "Rollout budget",
                                "evidence_ids": ["source:1"],
                            },
                            {
                                "kind": "working_note",
                                "text": f"Pending since {FABRICATED_DATE}: {FABRICATED_SOURCE}",
                                "description": "Fabricated note",
                                "evidence_ids": ["source:2"],
                            },
                        ]
                    })
                )
            ]
        )

    extractor = PydanticAIStructuredGenerator(
        model=FunctionModel(model_reply),
        instructions=atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING),
        input_type=AtomicMemoryExtractionInput,
        output_type=AtomicMemoryExtractionOutput,
        limits=InferenceLimits(max_requests=2),
        output_check=validate_extraction_output,
    )
    pipeline = _pipeline(extractor, _FabricatedCreateReconciler(fabricate=False))

    async def scenario() -> None:
        async with open_builtin_contexts(_config(tmp_path), candidate_pipeline=pipeline) as contexts:
            await contexts.get(SCOPE)
            memory = contexts.atomic_memory.for_scope(SCOPE)
            await contexts.records.capture_source(SCOPE, "content", "dated", f"shipped 2026-03-04: {GROUNDED}", {})
            await contexts.records.capture_source(SCOPE, "content", "dateless", FABRICATED_SOURCE, {})
            with caplog.at_level(logging.WARNING):
                result = await contexts.process_memory(SCOPE, 2)
            assert calls == 2
            assert result.processed and result.current_cursor == 2
            (published,) = (await memory.list()).items
            assert published.artifact.content.text == f"Shipped 2026-03-04: {GROUNDED}"
            assert FABRICATED_DATE not in published.artifact.content.text
            events = [
                record for record in caplog.records if getattr(record, "event", None) == "atomic_memory.ungrounded_time"
            ]
            assert events and events[0].outcome == "dropped" and events[0].dropped_count == 1

    asyncio.run(scenario())
