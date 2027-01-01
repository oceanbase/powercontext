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
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryReconciliationContent,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
)
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from powercontext.sources import SourceSequenceLocator
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts, _write

CODEX = {"origin": "codex", "session_id": "shared-id"}
OPENCLAW = {"origin": "openclaw", "opaque_session_id": "shared-id"}
_STANDING_RULE = "The lending model uses monthly splits for validation."
_RUN_EXCEPTION = "The lending model uses quarterly splits for validation for this run only."
_NEXT_RELEASE_RULE = "Starting with the next release, the lending model uses quarterly splits for validation."


class RecordingExtractor:
    def __init__(self) -> None:
        self.inputs: list[AtomicMemoryExtractionInput] = []
        self.cross_group_citation = False

    async def generate(self, value: AtomicMemoryExtractionInput, /):
        self.inputs.append(value)
        sources = " and ".join(item.source_ref.source_id for item in value.evidence)
        evidence_ids = tuple(item.evidence_id for item in value.evidence)
        if self.cross_group_citation and value.evidence[0].source_ref.source_id == "openclaw":
            evidence_ids = (*evidence_ids, self.inputs[0].evidence[0].evidence_id)
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=f"The relevant records are {sources}.",
                        description=f"Records {sources}",
                        evidence_ids=evidence_ids,
                    ),
                )
            )
        )


class _UnexpectedConversation:
    async def generate(self, _turn, /):
        pytest.fail("Multiple extraction groups must use separate model inputs")


def _config(tmp_path: Path, mode: Literal["per_candidate", "one_pass"]) -> BuiltinConfig:
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'conversations.db'}"),
        runtime=RuntimeConfig(atomic_memory_processing_mode=mode, atomic_memory_related_mode="fts"),
    )


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_extraction_groups_authorized_sources_by_conversation(tmp_path: Path, mode) -> None:
    extractor = RecordingExtractor()
    input_sources = (
        ("codex-first", CODEX),
        ("openclaw", OPENCLAW),
        ("unknown", {}),
        ("codex-next", CODEX),
        ("codex-other", {"origin": "codex", "session_id": "shared-id "}),
        ("incomplete", {"origin": "openclaw", "session_id": "shared-id"}),
        ("malformed", {"origin": "codex", "session_id": 123}),
        ("unrecognized", {"origin": "another-host", "session_id": "shared-id"}),
    )
    expected_groups = [(1, 4), (2,), (3,), (5,), (6,), (7,), (8,)]

    async def scenario() -> None:
        pipeline = replace(atomic_memory_pipeline(extractor), conversation=_UnexpectedConversation())
        async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Shared Scope", summary="Conversation provenance", idempotency_key="shared")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            sources = runtime.sources.for_scope(scope.scope_id)
            for source_id, metadata in input_sources:
                await sources.capture(
                    CaptureSource(source_id=source_id, content=f"Record {source_id}.", metadata=metadata)
                )
            result = await memory.flush()
            assert result.current_cursor == len(input_sources)
            assert [
                tuple(item.journal_position for item in value.evidence) for value in extractor.inputs
            ] == expected_groups

            await sources.capture(CaptureSource(source_id="codex-later", content="A later record.", metadata=CODEX))
            await sources.capture(
                CaptureSource(source_id="openclaw-later", content="Another record.", metadata=OPENCLAW)
            )
            assert (await memory.flush()).current_cursor == 10
            assert [item.source_ref.source_id for item in extractor.inputs[-2].evidence] == ["codex-later"]
            published = {
                tuple((ref.source_id, ref.locator) for ref in item.artifact.lineage.sources)
                for item in (await memory.list(limit=100)).items
            }
            input_ids = [source_id for source_id, _ in input_sources] + ["codex-later", "openclaw-later"]
            assert published == {
                tuple((input_ids[position - 1], SourceSequenceLocator(sequence=position)) for position in group)
                for group in (*expected_groups, (9,), (10,))
            }

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_cross_conversation_citation_rejects_the_entire_window_and_can_retry(tmp_path: Path, mode) -> None:
    extractor = RecordingExtractor()
    extractor.cross_group_citation = True

    async def scenario() -> None:
        pipeline = replace(atomic_memory_pipeline(extractor), conversation=_UnexpectedConversation())
        async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Shared Scope", summary="Conversation provenance", idempotency_key="shared")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            sources = runtime.sources.for_scope(scope.scope_id)
            await sources.capture(CaptureSource(source_id="codex", content="First record.", metadata=CODEX))
            await sources.capture(CaptureSource(source_id="openclaw", content="Other record.", metadata=OPENCLAW))
            with pytest.raises(InvalidInferenceOutputError, match="unavailable Source evidence"):
                await memory.flush()
            assert len(extractor.inputs) == 2
            assert (await memory.cursor()).sequence == 0
            assert not (await memory.list()).items

            extractor.cross_group_citation = False
            assert (await memory.flush()).current_cursor == 2
            assert len(extractor.inputs) == 4
            assert (await memory.cursor()).sequence == 2
            assert not (await memory.flush()).processed
            assert len((await memory.list()).items) == 2

    asyncio.run(scenario())


class _RuleExtractor:
    async def generate(self, request: AtomicMemoryExtractionInput, /):
        (source,) = request.evidence
        text = memory_source_text(source)
        assert text is not None
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=text,
                        description="Lending validation splits",
                        evidence_ids=(source.evidence_id,),
                    ),
                )
            )
        )


class _RuleReconciler:
    def __init__(self) -> None:
        self.compared: dict[str, set[str]] = {}

    async def generate(self, request: AtomicMemoryReconciliationInput, /):
        proposal = request.proposal
        self.compared.setdefault(proposal.text, set()).update(item.text for item in request.related)
        revise = proposal.text == _NEXT_RELEASE_RULE and any(item.text == _STANDING_RULE for item in request.related)
        return GenerationResult(
            output=AtomicMemoryReconciliationOutput(
                action="revise" if revise else "create",
                compared_ids=tuple(item.item_id for item in request.related),
                target_ids=tuple(item.item_id for item in request.related if revise and item.text == _STANDING_RULE),
                content=AtomicMemoryReconciliationContent(
                    kind="fact", text=proposal.text, description="Lending validation splits"
                ),
                evidence_ids=proposal.evidence_ids,
                reason="Apply the fixture's applicability decision.",
            )
        )


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_publish_preserves_a_separate_exception_when_the_provider_applies_the_scope_rule(tmp_path: Path, mode) -> None:
    # The fixture chooses the decisions. The assertions check the stored results and lineage after publication.
    def create_exception(shown):
        assert _STANDING_RULE in {item["text"] for item in shown["existing_memories"]}
        return {"operations": [_write("create", _RUN_EXCEPTION, evidence_ids=["source:2"])]}

    def revise_standing_rule(shown):
        target = next(item["id"] for item in shown["existing_memories"] if item["text"] == _STANDING_RULE)
        return {"operations": [_write("revise", _NEXT_RELEASE_RULE, target, evidence_ids=["source:3"])]}

    query = _facts("lending model validation splits")
    conversation = _Conversation(
        query,
        {"operations": [_write("create", _STANDING_RULE, evidence_ids=["source:1"])]},
        query,
        create_exception,
        query,
        revise_standing_rule,
    )
    reconciler = _RuleReconciler()
    pipeline = replace(atomic_memory_pipeline(_RuleExtractor()), reconciler=reconciler, conversation=conversation)

    async def scenario() -> None:
        async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Lending validation", summary="Validation split rules", idempotency_key="lending")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            sources = runtime.sources.for_scope(scope.scope_id)
            await sources.capture(CaptureSource(source_id="standing", content=_STANDING_RULE, metadata=CODEX))
            assert (await memory.flush()).current_cursor == 1
            (standing,) = (await memory.list()).items

            exception_source = await sources.capture(
                CaptureSource(source_id="single-run", content=_RUN_EXCEPTION, metadata=OPENCLAW)
            )
            assert (await memory.flush()).current_cursor == 2
            assert (await memory.get(standing.ref.artifact_id)).ref == standing.ref
            by_text = {item.artifact.content.text: item for item in (await memory.list()).items}
            exception = by_text[_RUN_EXCEPTION]
            assert exception.artifact.lineage.sources == (
                exception_source.source_ref.model_copy(update={"locator": SourceSequenceLocator(sequence=2)}),
            )

            rule_source = await sources.capture(
                CaptureSource(source_id="next-release", content=_NEXT_RELEASE_RULE, metadata=OPENCLAW)
            )
            assert (await memory.flush()).current_cursor == 3
            revised = await memory.get(standing.ref.artifact_id)
            assert revised.ref.revision == standing.ref.revision + 1
            assert revised.artifact.content.text == _NEXT_RELEASE_RULE
            assert revised.artifact.lineage.artifacts == (standing.ref,)
            assert revised.artifact.lineage.sources == (
                rule_source.source_ref.model_copy(update={"locator": SourceSequenceLocator(sequence=3)}),
            )
            assert (
                await memory.get(standing.ref.artifact_id, revision=standing.ref.revision)
            ).artifact == standing.artifact
            assert (await memory.get(exception.ref.artifact_id)).ref == exception.ref

    asyncio.run(scenario())
    if mode == "one_pass":
        assert not conversation.replies
    else:
        assert _STANDING_RULE in reconciler.compared[_RUN_EXCEPTION]
        assert _STANDING_RULE in reconciler.compared[_NEXT_RELEASE_RULE]
