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
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from powercontext.sources import SourceSequenceLocator
from tests.e2e.dream_support import atomic_memory_pipeline

CODEX = {"origin": "codex", "session_id": "shared-id"}
OPENCLAW = {"origin": "openclaw", "opaque_session_id": "shared-id"}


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
