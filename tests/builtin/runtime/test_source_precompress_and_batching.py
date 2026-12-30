# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Opt-in source pre-compression and background memory batch windowing."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryCandidate, AtomicMemoryExtractionOutput
from powercontext.builtin.artifacts.atomic_memory.temporal import source_time_literals
from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.inference import GenerationResult, InferenceTimeoutError, character_token_estimator
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.builtin.runtime.atomic_memory_processing import AtomicMemoryProcessingConfig
from powercontext.builtin.runtime.composition import _initialize_atomic_memory_authority
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS, process_family_invocation
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.runtime.source_precompress import precompress_source_text, precompress_source_value
from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryWindowSelector
from powercontext.builtin.scope import ScopeDraft
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_family_processing import MemoryPipeline
from tests.builtin.runtime.test_topic_memory_processing import _repositories
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.processing_claims import claim_intent


def _noisy_text() -> str:
    return (
        "User asked a question.\n"
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        '{"items": ["noise"]}\n'
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        "BEGIN_POWERCONTEXT_PREPARED_TEXT_V1\n"
        "# PowerContext historical context\n"
        "END_POWERCONTEXT_PREPARED_TEXT_V1\n"
        "```python\n" + ("x = 1\n" * 120) + "```\n"
        '{"tool_result": "' + ("A" * 1200) + '"}\n\n\n\n'
        "Final conclusion stays intact."
    )


def test_precompress_folds_both_prepared_families_and_keeps_prose() -> None:
    compacted = precompress_source_text(_noisy_text())
    assert "[PREPARED_CONTEXT]" in compacted
    assert "[PREPARED_TEXT]" in compacted
    assert "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1" not in compacted
    assert "BEGIN_POWERCONTEXT_PREPARED_TEXT_V1" not in compacted
    assert "[code_folded," in compacted
    assert "[line_folded," in compacted
    assert "User asked a question." in compacted
    assert "Final conclusion stays intact." in compacted
    assert "\n\n\n" not in compacted
    assert len(compacted) < len(_noisy_text()) // 2


def test_precompress_preserves_short_prose_unchanged() -> None:
    short = "User: keep this exact note.\nAssistant: acknowledged."
    assert precompress_source_text(short) == short


def test_precompress_is_deterministic_and_idempotent() -> None:
    text = _noisy_text()
    once = precompress_source_text(text)
    assert precompress_source_text(once) == once
    value = {"text": text, "nested": [text, 5, None, True]}
    compacted = precompress_source_value(value)
    assert precompress_source_value(compacted) == compacted


def test_precompress_value_preserves_structure_and_non_text_primitives() -> None:
    long_line = "prefix " + ("X" * 900) + " suffix"
    payload = {
        "text": long_line,
        "locator": {"kind": "line_range", "start": 1, "end": 42},
        "nested": [
            {"role": "user", "content": long_line, "tokens": 128, "ratio": 0.75, "pinned": True, "extra": None},
            ("short", 7, False, None, long_line),
        ],
    }
    original = copy.deepcopy(payload)

    compacted = precompress_source_value(payload)

    assert payload == original
    assert compacted["locator"] == {"kind": "line_range", "start": 1, "end": 42}
    assert "[line_folded," in compacted["text"]
    assert compacted["nested"][0]["role"] == "user"
    assert compacted["nested"][0]["tokens"] == 128
    assert compacted["nested"][0]["ratio"] == 0.75
    assert compacted["nested"][0]["pinned"] is True
    assert compacted["nested"][0]["extra"] is None
    assert "[line_folded," in compacted["nested"][0]["content"]
    assert compacted["nested"][1][:4] == ("short", 7, False, None)
    assert "[line_folded," in compacted["nested"][1][4]
    assert precompress_source_value(42) == 42
    assert precompress_source_value(None) is None


def test_precompress_value_keeps_json_string_carriers_parseable_and_time_qualified() -> None:
    carrier = json.dumps(
        {
            "statement": "Use quarterly splits. " + ("detail " * 200),
            "subject": "quarterly splits",
            "effective_at": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-02-01T00:00:00Z",
        },
        ensure_ascii=False,
    )
    compacted = precompress_source_value(carrier)
    parsed = json.loads(compacted)
    assert parsed["effective_at"] == "2026-01-01T00:00:00Z"
    assert parsed["recorded_at"] == "2026-02-01T00:00:00Z"
    assert parsed["subject"] == "quarterly splits"
    assert parsed["statement"].startswith("Use quarterly splits.")
    assert "[line_folded," in parsed["statement"]
    # Folding the carrier as prose would break this read and silently drop the time qualifier.
    assert source_time_literals(compacted) == ("2026-01-01T00:00:00Z",)
    assert source_time_literals({"content": compacted, "source_type": "content"}) == ("2026-01-01T00:00:00Z",)


def test_short_json_carrier_with_fenced_code_preserves_time_check_and_rejects_undated(tmp_path) -> None:
    fenced = "```yaml\n" + ("a=1; " * 78) + "\n```"
    carrier = json.dumps(
        {
            "statement": f"Cedar uses gzip. {fenced}",
            "effective_at": "2026-05-01",
        },
        ensure_ascii=False,
    )
    assert len(carrier) < 500
    assert len(fenced) > 400

    compacted = precompress_source_value(carrier)
    parsed = json.loads(compacted)
    assert parsed["effective_at"] == "2026-05-01"
    assert "[code_folded," in parsed["statement"]
    assert source_time_literals(compacted) == ("2026-05-01",)

    class _UndatedReplyPipeline:
        async def generate(self, request):
            return GenerationResult(
                output=AtomicMemoryExtractionOutput(
                    candidates=(
                        AtomicMemoryCandidate(
                            kind="fact",
                            text="Cedar uses gzip.",
                            evidence_ids=(request.evidence[0].evidence_id,),
                            description="Undated candidate",
                        ),
                    )
                )
            )

    from powercontext.builtin.inference.errors import InvalidInferenceOutputError

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'short-json-fence.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            contexts = await _atomic_contexts(profile, precompress=True, pipeline=_UndatedReplyPipeline())
            scope = (
                await contexts.scopes.create(ScopeDraft(title="Time", summary="Time", idempotency_key=str(uuid4())))
            ).scope_id
            await contexts.records.create_source(scope, "content", carrier)
            context = await contexts.get(scope)
            with pytest.raises(InvalidInferenceOutputError, match="time qualifiers"):
                await context.triggers.flush(limit=100)
            assert (await contexts.atomic_memory.for_scope(scope).list()).items == ()

    asyncio.run(scenario())


def test_precompress_value_terminates_on_deep_and_cyclic_containers() -> None:
    deep: dict[str, Any] = {"shallow": "A" * 600}
    node: dict[str, Any] = deep
    for _ in range(2000):
        node["next"] = {}
        node = node["next"]
    node["leaf"] = "B" * 600

    compacted = precompress_source_value(deep)

    assert "[line_folded," in compacted["shallow"]
    beyond: dict[str, Any] = compacted
    for _ in range(2000):
        beyond = beyond["next"]
    # Beyond the traversal bound the subtree stays unchanged for the bounded-source check.
    assert beyond["leaf"] == "B" * 600

    cyclic: dict[str, Any] = {"text": "C" * 600}
    cyclic["self"] = cyclic
    compacted_cyclic = precompress_source_value(cyclic)
    assert "[line_folded," in compacted_cyclic["text"]
    assert isinstance(compacted_cyclic["self"], dict)


def test_runtime_config_precompress_and_batch_defaults_and_bounds() -> None:
    default = RuntimeConfig()
    assert default.source_precompress_enabled is False
    assert default.memory_batch_window_limit is None

    custom = RuntimeConfig(source_precompress_enabled=True, memory_batch_window_limit=8)
    assert AtomicMemoryProcessingConfig.from_runtime(custom).source_precompress_enabled is True
    assert AtomicMemoryProcessingConfig.from_runtime(default).source_precompress_enabled is False

    with pytest.raises(ValidationError):
        RuntimeConfig(memory_batch_window_limit=0)
    with pytest.raises(ValidationError):
        RuntimeConfig(memory_batch_window_limit=101)


class _RecordingPipeline:
    def __init__(self) -> None:
        self.inputs = []

    async def generate(self, request):
        self.inputs.append(request)
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=tuple(
                    AtomicMemoryCandidate(
                        kind="fact", text=text, evidence_ids=(source.evidence_id,), description="Extracted fixture fact"
                    )
                    for source in request.evidence
                    if (text := memory_source_text(source)) is not None
                )
            )
        )


async def _atomic_contexts(profile, *, precompress: bool, pipeline):
    contexts = RelationalContexts(
        database=profile.database,
        candidate_pipeline=atomic_memory_pipeline(pipeline),
        atomic_memory_processing_config=AtomicMemoryProcessingConfig(source_precompress_enabled=precompress),
    )
    async with profile.database.transaction() as connection:
        await _initialize_atomic_memory_authority(connection)
        await contexts.atomic_memory.index.initialize(connection)
    return contexts


@pytest.mark.parametrize("precompress", [True, False])
def test_atomic_extraction_view_compacts_only_when_enabled_and_sources_stay_exact(tmp_path, precompress):
    noisy = _noisy_text()

    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'precompress.db'}")
        pipeline = _RecordingPipeline()
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            contexts = await _atomic_contexts(profile, precompress=precompress, pipeline=pipeline)
            scope = (
                await contexts.scopes.create(ScopeDraft(title="View", summary="View", idempotency_key=str(uuid4())))
            ).scope_id
            await contexts.records.create_source(scope, "content", noisy)
            context = await contexts.get(scope)
            result = await context.triggers.flush(limit=100)
            assert result.source_count == 1
            assert result.current_cursor == 1

            assert len(pipeline.inputs) == 1
            viewed = memory_source_text(pipeline.inputs[0].evidence[0])
            assert viewed is not None
            if precompress:
                assert "[line_folded," in viewed
                assert "[PREPARED_CONTEXT]" in viewed
                assert "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1" not in viewed
                assert "Final conclusion stays intact." in viewed
            else:
                assert viewed == noisy

            # The persisted Source keeps its exact body; compression is a model view only.
            async with profile.database.transaction() as connection:
                stored = await contexts.repositories.sources.list(connection, scope)
                materialized = await contexts.repositories.sources.read_value(stored[0].value)
            assert materialized.content == noisy
            assert len((await contexts.atomic_memory.for_scope(scope).list()).items) == 1

    asyncio.run(scenario())


async def _prepare_memory(profile, runtime):
    contexts = RelationalContexts(
        database=profile.database,
        candidate_pipeline=atomic_memory_pipeline(MemoryPipeline()),
        atomic_memory_processing_config=AtomicMemoryProcessingConfig.from_runtime(runtime),
    )
    async with profile.database.transaction() as connection:
        await _initialize_atomic_memory_authority(connection)
        await contexts.atomic_memory.index.initialize(connection)
    scope = (
        await contexts.scopes.create(ScopeDraft(title="Worker", summary="Worker", idempotency_key="worker"))
    ).scope_id
    await contexts.records.create_source(scope, "content", "Run the configuration tests.")
    async with profile.database.transaction() as connection:
        intent = await ArtifactProcessingIntentRepository().request(connection, scope, FAMILY_BINDINGS["memory"])
        await claim_intent(connection, scope, FAMILY_BINDINGS["memory"], "worker-1")
    assignment = ArtifactProcessingWorkAssignment(
        binding_name=FAMILY_BINDINGS["memory"],
        scope_id=scope,
        artifact_family="memory",
        claimed_request_generation=intent.requested_generation,
        worker_id="worker-1",
    )
    return contexts, assignment


def test_batch_target_raises_background_window_but_not_manual_flush(tmp_path):
    async def scenario():
        runtime = RuntimeConfig(source_window_limit=2, memory_batch_window_limit=4)
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'batch.db'}")
        config = BuiltinConfig(database=database, runtime=runtime)
        async with SQLiteProfile.open(database, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await _prepare_memory(profile, runtime)
            for index in range(3):
                await contexts.records.create_source(assignment.scope_id, "content", f"Additional fact {index}")
            # Four pending Sources: the batch target raises the configured window of two.
            assert (await process_family_invocation(contexts, assignment, config=config)).outcome == "succeeded"
            async with profile.database.transaction() as connection:
                cursor = await contexts.repositories.cursors.load(
                    connection, assignment.scope_id, FAMILY_BINDINGS["memory"]
                )
            assert cursor is not None and cursor.cursor.sequence == 4

            for index in range(2):
                await contexts.records.create_source(assignment.scope_id, "content", f"Later fact {index}")
            context = await contexts.get(assignment.scope_id)
            # An explicit manual flush limit is never overridden by the batch target.
            result = await context.triggers.flush(limit=1)
            assert result.source_count == 1
            assert result.current_cursor == 5

    asyncio.run(scenario())


def test_recovery_reduction_caps_the_batch_target_until_backlog_is_consumed(tmp_path, monkeypatch):
    windows: list[int] = []
    maximum = 1
    original = MemoryPipeline.generate

    async def bounded_extract(self, request):
        windows.append(len(request.evidence))
        if len(request.evidence) > maximum:
            raise InferenceTimeoutError("generate", 60)
        return await original(self, request)

    monkeypatch.setattr(MemoryPipeline, "generate", bounded_extract)

    async def scenario():
        runtime = RuntimeConfig(source_window_limit=2, memory_batch_window_limit=8)
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'reduction.db'}")
        config = BuiltinConfig(database=database, runtime=runtime)
        async with SQLiteProfile.open(database, tables=BUILTIN_TABLES) as profile:
            contexts, assignment = await _prepare_memory(profile, runtime)
            for index in range(3):
                await contexts.records.create_source(assignment.scope_id, "content", f"Additional fact {index}")

            async def reclaim():
                nonlocal assignment
                async with profile.database.transaction() as connection:
                    request = await ArtifactProcessingIntentRepository().request(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                    await claim_intent(connection, assignment.scope_id, assignment.binding_name, assignment.worker_id)
                assignment = replace(assignment, claimed_request_generation=request.requested_generation)

            # The first window takes the whole backlog; each timeout halves the recovery hint,
            # and the batch target must never re-expand a persisted reduction.
            for _ in range(2):
                with pytest.raises(InferenceTimeoutError):
                    await process_family_invocation(contexts, assignment, config=config)
            for position in range(1, 5):
                assert (await process_family_invocation(contexts, assignment, config=config)).outcome == "succeeded"
                async with profile.database.transaction() as connection:
                    cursor = await contexts.repositories.cursors.load(
                        connection, assignment.scope_id, assignment.binding_name
                    )
                assert cursor is not None and cursor.cursor.sequence == position
                if position < 4:
                    await reclaim()
            assert windows == [4, 2, 1, 1, 1, 1]

            # Once the backlog is consumed the hint clears and the batch target applies again.
            nonlocal maximum
            maximum = 2
            for index in range(2):
                await contexts.records.create_source(assignment.scope_id, "content", f"New fact {index}")
            await reclaim()
            assert (await process_family_invocation(contexts, assignment, config=config)).outcome == "succeeded"
            assert windows[-1] == 2

    asyncio.run(scenario())


async def _capture_note(profile, sources, number, body, *, flush):
    intents = ArtifactProcessingIntentRepository()
    async with profile.database.transaction() as connection:
        source = await sources.add(
            connection,
            "scope-a",
            NoteSource(name=f"note-{number}", materialization=SourceMaterialization.CAPTURED, body=body),
        )
        pending = ArtifactProcessingPendingRepository()
        await pending.raise_source(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, source.journal_position)
        if flush:
            await pending.request_flush(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            await intents.request(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)


def test_topic_window_selector_precompress_admits_noisy_source_within_budget():
    noisy = "Conclusion stays.\n" + ("B" * 8000) + "\n```python\n" + ("y = 2\n" * 800) + "```\n" + _noisy_text()

    async def scenario():
        manager, profile, sources, _topics = await _repositories()
        try:
            await _capture_note(profile, sources, 1, "short first source", flush=False)
            await _capture_note(profile, sources, 2, noisy, flush=True)
            estimator = character_token_estimator()
            selected = {}
            for precompress in (False, True):
                selector = TopicMemoryWindowSelector(
                    profile.database,
                    sources,
                    estimator,
                    context_window_tokens=100_000,
                    input_tokens_limit=1500,
                    precompress=precompress,
                )
                selected[precompress] = await selector.select("scope-a", 0, 2)
            # Without compression the noisy Source does not fit the probe budget; with it, both fit.
            assert selected[False] == 1
            assert selected[True] == 2
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())
