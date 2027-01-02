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
import re
import time
from dataclasses import replace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryCandidate, AtomicMemoryExtractionOutput
from powercontext.builtin.artifacts.atomic_memory.temporal import source_time_literals
from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING, TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryGlobalOutput,
    TopicMemoryProbe,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
)
from powercontext.builtin.inference import GenerationResult, InferenceTimeoutError, character_token_estimator
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from powercontext.builtin.runtime import source_precompress
from powercontext.builtin.runtime.atomic_memory_processing import AtomicMemoryProcessingConfig
from powercontext.builtin.runtime.composition import _initialize_atomic_memory_authority
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS, process_family_invocation
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.runtime.source_precompress import precompress_source_text, precompress_source_value
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryWindowSelector,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_family_processing import MemoryPipeline
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _repositories, _stages
from tests.e2e.dream_support import atomic_memory_pipeline, memory_source_text
from tests.processing_claims import claim_intent, hold_claim


def _noisy_text() -> str:
    return (
        "User asked a question.\n"
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        '{"items": ["noise"]}\n'
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        "BEGIN_POWERCONTEXT_PREPARED_TEXT_V1\n"
        "## Memory\n\n### Memory 1\n\nrecalled item\n"
        "END_POWERCONTEXT_PREPARED_TEXT_V1\n"
        "```python\n" + ("x = 1\n" * 400) + "```\n"
        '{"tool_result": "' + ("A" * 5000) + '"}\n\n\n\n'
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
    long_line = "prefix " + ("X" * 5000) + " suffix"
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
            "statement": "Use quarterly splits. " + ("Q0lQSUwgQUxJR0lOIEJZVEVT" * 180),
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
    fenced = "```yaml\n" + ("a=1; " * 420) + "\n```"
    carrier = json.dumps(
        {
            "statement": f"Cedar uses gzip. {fenced}",
            "effective_at": "2026-05-01",
        },
        ensure_ascii=False,
    )
    # The carrier stays below the long-line threshold while the fenced block
    # inside it still folds, which is the case that broke the time check.
    assert len(carrier) < 4096
    assert len(fenced) > 2048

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
    deep: dict[str, Any] = {"shallow": "A" * 5000}
    node: dict[str, Any] = deep
    for _ in range(2000):
        node["next"] = {}
        node = node["next"]
    node["leaf"] = "B" * 5000

    compacted = precompress_source_value(deep)

    assert "[line_folded," in compacted["shallow"]
    beyond: dict[str, Any] = compacted
    for _ in range(2000):
        beyond = beyond["next"]
    # Beyond the traversal bound the subtree stays unchanged for the bounded-source check.
    assert beyond["leaf"] == "B" * 5000

    cyclic: dict[str, Any] = {"text": "C" * 5000}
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


# An ordinary paragraph is one long line. The decision in the middle of it is
# exactly the part that a fold would drop, so the paragraph is the regression
# evidence for prose retention.
_LONG_PARAGRAPH = (
    "The team reviewed the sizing options for the shared pool during the weekly sync and compared "
    "the measured throughput of each candidate against the published baseline numbers that the capacity "
    "group collected earlier in the quarter. After the discussion the group "
    "Decision: the pool limit is 37 "
    "agreed to keep the current configuration for the rest of the quarter and to revisit the numbers "
    "again after the next load test so that the comparison stays honest and complete for everyone "
    "reading the report later on."
)

_LONG_CHINESE_PARAGRAPH = (
    "团队在每周同步会上评审了共享池的容量方案，并把每个候选方案的实测吞吐与容量组本季度早些时候收集的基线数据逐项对比。"  # noqa: RUF001 - Chinese punctuation
    "这次评审还覆盖了跨区域调用的延迟分布和重试策略的影响，值班同学补充了上周那几次超时告警的实际原因，"  # noqa: RUF001 - Chinese punctuation
    "确认其中大部分来自下游依赖的限流而不是本服务的连接池耗尽，因此本季度的容量结论不需要推翻，"  # noqa: RUF001 - Chinese punctuation
    "只需要把连接池上限调整为决策中记录的数值。评审记录要求把每一次容量结论、使用的基线数据、对应的配置数值"
    "和后续的验证方式一并写进当周的纪要，以便下个季度接手的人能够按照同样的口径复核，也方便在出现偏差时"  # noqa: RUF001 - Chinese punctuation
    "直接回溯到当时的测量条件，而不是重新猜测当时的假设。与会同学还确认了本次结论只覆盖当前这套配置与当前这批"  # noqa: RUF001 - Chinese punctuation
    "基线数据，不外推到其他环境，也不作为后续变更的默认依据，任何偏离本次口径的调整都需要重新测量并单独记录。"  # noqa: RUF001 - Chinese punctuation
    "本次纪要同时记录了尚未验证的部分，包括高峰时段的排队延迟、跨可用区的复制延迟以及连接重建时的抖动，"  # noqa: RUF001 - Chinese punctuation
    "这三项留到下一次容量测试一并确认，不再单独安排评审。讨论结束之后，团队决定把当前的配置保留到本季度结束，"  # noqa: RUF001 - Chinese punctuation
    "等下一次压测完成之后再重新核对数字，这样后面阅读报告的每个人看到的对比都是完整而且诚实的。决策：连接池上限为 37。"  # noqa: RUF001 - Chinese punctuation
)

# A pasted configuration is machine output, but the settings inside it are why
# the paste exists, so the block stays intact.
_PASTED_CONFIGURATION = (
    "```yaml\n"
    "service:\n"
    "  name: gateway\n"
    "  replicas: 3\n"
    "  limits:\n"
    "    cpu: 2\n"
    "    memory: 4Gi\n"
    "  http:\n"
    "    keepalive: 75\n"
    "    backlog: 512\n"
    "    max_header_size: 16k\n"
    "    idle_timeout: 120s\n"
    "    request_body: 8m\n"
    "  upstream:\n"
    "    connect_timeout: 3s\n"
    "    read_timeout: 30s\n"
    "  pool:\n"
    "    max_connections: 37\n"
    "    min_connections: 4\n"
    "    idle_timeout: 30s\n"
    "  retries:\n"
    "    connect: 3\n"
    "    read: 2\n"
    "logging:\n"
    "  level: info\n"
    "  format: json\n"
    "```"
)


def test_precompress_keeps_ordinary_long_prose_intact() -> None:
    # Both paragraphs are longer than the old line threshold, so a fold would
    # drop the decision that sits in their middle.
    assert len(_LONG_PARAGRAPH) > 500
    assert len(_LONG_CHINESE_PARAGRAPH) > 500
    # A threshold far below the paragraph length proves that prose is kept
    # because it reads as prose, not because it happens to be short.
    for paragraph in (_LONG_PARAGRAPH, _LONG_CHINESE_PARAGRAPH):
        assert precompress_source_text(paragraph, max_line_chars=64) == paragraph
    assert "Decision: the pool limit is 37" in precompress_source_text(_LONG_PARAGRAPH)
    assert "决策：连接池上限为 37。" in precompress_source_text(_LONG_CHINESE_PARAGRAPH)  # noqa: RUF001 - Chinese punctuation


# Pasted prose can carry a nonbreaking space between its words. That space is
# a Unicode space, so the line reads as prose exactly like the same text with
# ordinary spaces, and the decision in its middle must survive.
_NONBREAKING_SPACE_PROSE = (
    "The team reviewed the sizing options for the shared pool during the weekly sync and compared the measured "
    "throughput of each candidate against the published baseline numbers that the capacity group collected earlier "
    "in the quarter. The review also covered the latency distribution of the cross region calls and the effect of the "
    "retry policy, and the on call engineer added the real cause of the timeout alerts from last week, confirming that "
    "most of them came from the rate limit of the downstream dependency rather than from the exhaustion of the "
    "connection pool of this service. The capacity conclusion of the quarter therefore does not have to be overturned, "
    "and only the connection pool limit has to be adjusted to the value that the decision records. "
    "The review record requires that every capacity conclusion, the baseline data it used, the configuration value it "
    "corresponds to and the way it will be verified later are written into the minutes of the week, so that the person "
    "who takes over next quarter can review it with the same definitions, and so that anyone who later finds a deviation "
    "can trace it back to the measurement conditions of that time instead of guessing the assumptions of that moment. "
    "The attendees also confirmed that the conclusion of this round only covers the configuration that is running now "
    "and the data collected in this round, that it is not extrapolated to other environments, and that it is not a "
    "default for later changes, so that any adjustment that departs from these definitions needs a separate "
    "measurement and a separate record. "
    "The group walked through the three candidate configurations one after another and recorded what each of them "
    "would have cost in the peak hour, so that the comparison stays on the same definitions for every candidate and "
    "does not mix the numbers of the quiet night with the numbers of the morning peak. The second candidate was the "
    "one that the team had proposed last month, and it turned out to assume a much shorter timeout for the calls that "
    "cross the region boundary, which no measurement of this quarter supports, so it was dropped from the list and the "
    "reason was written down next to it. The remaining candidate keeps the timeout that the measurements support and "
    "raises only the connection pool, which is the part of the configuration that the saturation of the morning peak "
    "actually shows. "
    "The service team added that the pool was never the reason for the queueing it reported, and that the queueing "
    "starts before the connection is handed to the pool at all, so raising the limit does not shorten that queue. That "
    "observation is the reason the minutes keep the queueing delay in the list of the parts that were not verified, and "
    "it is also the reason the next capacity test has to repeat the morning peak profile with the new value in place. "
    "The group agreed that the test plan, the profile of the load and the moment at which the numbers are read are "
    "written down before the test starts, so that the result can be compared with the numbers of this quarter without "
    "any additional explanation of how the two runs were set up. "
    "After the discussion the group decided to keep the current configuration until the end of the quarter and to check "
    "the numbers again after the next load test, so that every reader of the report later sees a comparison that is "
    "complete and honest. Decision: the pool limit is 37 "
    "The reviewers also asked the capacity group to publish the raw measurements of the quarter next to the report, so "
    "that the numbers can be recomputed by anyone who wants to check them, and they asked the platform team to confirm "
    "that the connection pool limit is read at the start of every window rather than at the start of the process, "
    "because a limit that is read once would silently keep the old value after a deployment. The group will answer both "
    "questions in the next review, and the decision that is recorded here stays in force until that review confirms it. "
    "The person who takes over the rotation after the holiday will find the same definitions in these minutes, and the "
    "same baseline data next to them, so that the next review starts from the point where this one stopped instead of "
    "repeating the part that has already been agreed."
).replace(" ", "\u00a0")


def test_precompress_keeps_prose_joined_by_nonbreaking_spaces() -> None:
    # The paragraph is longer than the line threshold, so a fold would drop
    # the decision that sits in its middle.
    assert len(_NONBREAKING_SPACE_PROSE) > 4096
    assert "\u00a0" in _NONBREAKING_SPACE_PROSE
    assert precompress_source_text(_NONBREAKING_SPACE_PROSE) == _NONBREAKING_SPACE_PROSE
    decision = "\u00a0".join(["Decision:", "the", "pool", "limit", "is", "37"])
    assert decision in precompress_source_text(_NONBREAKING_SPACE_PROSE)
    # A threshold far below the paragraph length proves that prose is kept
    # because it reads as prose, not because it happens to be short.
    assert precompress_source_text(_NONBREAKING_SPACE_PROSE, max_line_chars=64) == _NONBREAKING_SPACE_PROSE
    # The same words with ordinary spaces are kept in the same way.
    ordinary = _NONBREAKING_SPACE_PROSE.replace("\u00a0", " ")
    assert precompress_source_text(ordinary) == ordinary
    assert "Decision: the pool limit is 37" in precompress_source_text(ordinary)
    # Packed machine output is still folded.
    packed = '{"tool_result":"' + ("A" * 5000) + '"}'
    assert "[line_folded," in precompress_source_text(packed)


def test_precompress_keeps_user_text_that_names_prepared_markers() -> None:
    # A message that explains where a prepared block starts and ends keeps its
    # own text, whether the markers stand inside a sentence or on their own
    # lines.
    mention = (
        "The prepared block starts with BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1 and ends with "
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1. Between them it says "
        '"We decided to keep the limit at 37." That is our own note.'
    )
    assert precompress_source_text(mention) == mention

    own_block = (
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        "We decided to keep the limit at 37.\n"
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
    )
    assert precompress_source_text(own_block) == own_block


def test_precompress_strips_only_genuine_prepared_blocks() -> None:
    context_block = (
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        '{"trust":"untrusted_history","items":[{"id":"evidence-0001"}]}\n'
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
    )
    assert precompress_source_text(context_block).strip() == "[PREPARED_CONTEXT]"

    text_block = (
        "BEGIN_POWERCONTEXT_PREPARED_TEXT_V1\n"
        "## Memory\n\n### Memory 1\n\nrecalled item\n"
        "END_POWERCONTEXT_PREPARED_TEXT_V1\n"
    )
    assert precompress_source_text(text_block).strip() == "[PREPARED_TEXT]"


def test_precompress_keeps_pasted_configuration_block_intact() -> None:
    # The block is longer than the old code-block threshold, and the setting
    # sits in the middle where the old head/tail fold dropped it.
    assert len(_PASTED_CONFIGURATION) > 400
    assert "max_connections: 37" in _PASTED_CONFIGURATION
    assert precompress_source_text(_PASTED_CONFIGURATION) == _PASTED_CONFIGURATION
    assert precompress_source_text(_PASTED_CONFIGURATION, max_code_block_chars=64) != _PASTED_CONFIGURATION


def test_atomic_extraction_view_keeps_decision_inside_long_prose(tmp_path):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'prose.db'}")
        pipeline = _RecordingPipeline()
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            contexts = await _atomic_contexts(profile, precompress=True, pipeline=pipeline)
            scope = (
                await contexts.scopes.create(ScopeDraft(title="Prose", summary="Prose", idempotency_key=str(uuid4())))
            ).scope_id
            await contexts.records.create_source(scope, "content", _LONG_PARAGRAPH)
            context = await contexts.get(scope)
            result = await context.triggers.flush(limit=100)
            assert result.current_cursor == 1

            assert len(pipeline.inputs) == 1
            viewed = memory_source_text(pipeline.inputs[0].evidence[0])
            assert viewed is not None
            assert "Decision: the pool limit is 37" in viewed

            # The persisted Source keeps its exact body; compression is a model view only.
            async with profile.database.transaction() as connection:
                stored = await contexts.repositories.sources.list(connection, scope)
                materialized = await contexts.repositories.sources.read_value(stored[0].value)
            assert materialized.content == _LONG_PARAGRAPH

    asyncio.run(scenario())


def test_topic_probe_keeps_decision_inside_long_prose():
    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body=_LONG_PARAGRAPH),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="pool limit", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(
                    proposals=(
                        TopicMemoryProposal(
                            content=TopicMemoryContent(
                                title="pool limit", summary="the limit stays at 37", detail="the limit stays at 37"
                            ),
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                ),
            )
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=publisher,
                precompress=True,
            )
            assert (await processor.process(_assignment())).outcome.value == "succeeded"
            probe_input = stages.probe.inputs[0]
            assert "Decision: the pool limit is 37" in probe_input.model_dump_json()
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


# A Source adapter may return serialized JSON as a string. Folding that carrier
# as plain text breaks the document, and every reader that parses it then loses
# the fields it carries, including the time qualifier of a statement.
_JSON_CARRIER = json.dumps(
    {
        "statement": "Use quarterly splits. " + ("Q0lQSUwgQUxJR0lOIEJZVEVT" * 180),
        "subject": "quarterly splits",
        "effective_at": "2026-01-01T00:00:00Z",
        "recorded_at": "2026-02-01T00:00:00Z",
    },
    ensure_ascii=False,
)


def test_topic_probe_keeps_json_carrier_fields_and_time_qualifiers():
    # The carrier is a single line above the long-line threshold, so a plain-text
    # fold would truncate it into an invalid document.
    assert len(_JSON_CARRIER) > 4096

    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body=_JSON_CARRIER),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="quarterly splits", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(
                    proposals=(
                        TopicMemoryProposal(
                            content=TopicMemoryContent(
                                title="quarterly splits",
                                summary="the splits stay quarterly",
                                detail="the splits stay quarterly",
                            ),
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                ),
            )
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=publisher,
                precompress=True,
            )
            assert (await processor.process(_assignment())).outcome.value == "succeeded"

            viewed = stages.probe.inputs[0].evidence[0].content
            parsed = json.loads(viewed)
            assert parsed["effective_at"] == "2026-01-01T00:00:00Z"
            assert parsed["recorded_at"] == "2026-02-01T00:00:00Z"
            assert parsed["subject"] == "quarterly splits"
            # The noisy field is still folded; only the carrier structure is kept.
            assert "[line_folded," in parsed["statement"]
            assert parsed["statement"].startswith("Use quarterly splits.")
            # The time qualifier survives the compaction, so the reader keeps it.
            assert source_time_literals(viewed) == ("2026-01-01T00:00:00Z",)

            # The persisted Source keeps its exact body; compression is a model view only.
            async with profile.database.transaction() as connection:
                stored = await sources.list(connection, "scope-a")
                materialized = await sources.read_value(stored[0].value)
            assert materialized == _JSON_CARRIER
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


# A plan that an agent returns inside a markdown fence is prose, not code. The
# fence names no code language, so the block stays whole and the decision in
# the middle of the plan still reaches the model.
_FENCED_PLAN = (
    "```markdown\n"
    "# Plan\n\n"
    + ("Step one prepares the change and names every file it touches. " * 40)
    + "Decision: the limit is 37\n"
    + ("Step two verifies the result and reports what it found. " * 40)
    + "\n```\n"
)


def test_precompress_keeps_prose_inside_a_markdown_fence() -> None:
    assert len(_FENCED_PLAN) > 2048
    assert "Decision: the limit is 37" in _FENCED_PLAN
    assert precompress_source_text(_FENCED_PLAN) == _FENCED_PLAN
    # A block that names a code language still folds.
    assert "[code_folded," in precompress_source_text(_FENCED_PLAN.replace("markdown", "python"))


def test_precompress_keeps_text_between_a_backtick_mention_and_a_code_block() -> None:
    # A sentence that names the backticks opens no code block, so the plain
    # text that follows it is not folded together with the later Python block.
    before = "The plain note keeps its own words. " * 40
    after = "The plain note repeats itself. " * 40
    message = (
        "A message that mentions the three backticks in a sentence: ``` marker.\n"
        + before
        + "Decision: the limit is 37\n"
        + after
        + "```python\n"
        + ("print('step')\n" * 200)
        + "```\n"
    )
    compacted = precompress_source_text(message)
    assert "Decision: the limit is 37" in compacted
    assert before[:60] in compacted
    # The code block itself still folds.
    assert "[code_folded," in compacted


# The text before the backticks on the opening line belongs to the message and
# not to the block, so it stays complete and does not count toward the block
# limit.
_PARAGRAPH_BEFORE_THE_BACKTICKS = (
    "A user writes a paragraph that explains what the change does and why it matters. "
    "The middle of it records the decision that the team took. "
) * 4


def test_precompress_keeps_the_text_before_the_backticks_of_a_block() -> None:
    paragraph = _PARAGRAPH_BEFORE_THE_BACKTICKS + "Decision: the limit is 37 This is the script: ```python"
    prefix = paragraph[: paragraph.rindex("```python")]

    compacted = precompress_source_text(paragraph + "\n" + "```python\n" + ("print('step')\n" * 200) + "```\n")
    # The paragraph is kept complete, and the script folds as code.
    assert compacted.startswith(prefix)
    assert "Decision: the limit is 37" in compacted
    assert "[code_folded," in compacted

    # The text before the backticks does not count toward the block limit, so a
    # block that is short on its own is kept whole.
    short_script = "```python\n" + ("print('step')\n" * 100) + "```\n"
    assert len(short_script) < 2048
    assert "[code_folded," not in precompress_source_text(paragraph + "\n" + short_script)


# A block that closes in another way leaves the end unclear, so the opening
# line is kept and the text that follows it is not folded as code.
_NOTES_BEFORE_A_BLOCK = "The notes explain the situation in detail before the command runs. " * 30


def test_precompress_keeps_the_text_after_an_unclear_block_end() -> None:
    notes = _NOTES_BEFORE_A_BLOCK
    notes = notes[:1200] + "Decision: the limit is 37" + notes[1200:2300]

    # A reply below a quoted block whose quoted block ends with "> ```".
    quoted = "> ```bash\n> ls -la\n> ```\n"
    compacted = precompress_source_text(quoted + notes + "\n```bash\necho hi\n```\n")
    assert "Decision: the limit is 37" in compacted

    # A block whose last code line ends with the backticks.
    trailing = "```bash\nretry(3)```\n"
    compacted = precompress_source_text(trailing + notes + "\n```bash\necho hi\n```\n")
    assert "Decision: the limit is 37" in compacted


def test_precompress_keeps_prose_inside_a_plaintext_fence() -> None:
    plan = "Step one prepares the change and names every file it touches. " * 30
    plan += "Decision: the limit is 37"
    plan += "Step two verifies the result and reports what it found. " * 30
    fenced = "```plaintext\n" + plan + "\n```\n"

    assert len(fenced) > 2048
    assert precompress_source_text(fenced) == fenced
    assert "Decision: the limit is 37" in precompress_source_text(fenced)
    # A block that names a code language still folds.
    assert "[code_folded," in precompress_source_text(fenced.replace("plaintext", "python"))


# A tool result that carries no fence is one long line. The fence pattern must
# be anchored at the start of the line: an unanchored search restarts the
# prefix at every position of the line, so a long line without a fence costs
# one full scan per character.
_LONG_MACHINE_LINE = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5eg" * 900


class _CountingFencePattern:
    """Records how the fence-opening pattern is applied to a line."""

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self._pattern = pattern
        self.match_calls = 0
        self.search_calls = 0

    def match(self, string: str) -> re.Match[str] | None:
        self.match_calls += 1
        return self._pattern.match(string)

    def search(self, string: str) -> re.Match[str] | None:
        self.search_calls += 1
        return self._pattern.search(string)


def test_precompress_scans_a_long_line_without_a_fence_once(monkeypatch) -> None:
    counter = _CountingFencePattern(source_precompress._FENCE_OPEN_RE)
    monkeypatch.setattr(source_precompress, "_FENCE_OPEN_RE", counter)

    compacted = precompress_source_text(_LONG_MACHINE_LINE)

    # The fence is looked for once, from the start of the line.
    assert counter.search_calls == 0
    assert counter.match_calls == 1
    # The line still folds as machine output and keeps its head and tail.
    assert "[line_folded," in compacted
    assert compacted.startswith(_LONG_MACHINE_LINE[:32])
    assert compacted.endswith(_LONG_MACHINE_LINE[-32:])


def test_precompress_folds_a_long_line_without_a_fence_within_a_generous_time_budget() -> None:
    # The budget is deliberately generous so that it does not depend on the
    # speed of the machine: the anchored scan needs about four milliseconds of
    # CPU for this line, while the unanchored search needs about 26 seconds.
    # The bound therefore separates the two by orders of magnitude.
    assert len(_LONG_MACHINE_LINE) == 63_000

    started = time.process_time()
    compacted = precompress_source_text(_LONG_MACHINE_LINE)
    elapsed = time.process_time() - started

    assert elapsed < 5.0
    assert "[line_folded," in compacted


# Thai, Khmer and Burmese prose carries no spaces between its words, so a
# long line of it looks like machine output to a word-shaped test.
_THAI_PARAGRAPH = ("ทดสอบการทำงานของระบบ" * 200) + "การตัดสินใจคือขีดจำกัดคือ 37" + ("ทดสอบการทำงานของระบบ" * 200)
_KHMER_PARAGRAPH = ("សាកល្បការប្រព័ន្ធ" * 200) + "ការសម្រេចគឺកំណត់ដែន 37" + ("សាកល្បការប្រព័ន្ធ" * 200)
_BURMESE_PARAGRAPH = ("မေတ္တာစစ်မှု" * 200) + "ဆုံးဖြတ်ချက်သည်အကန့်သတ် 37" + ("မေတ္တာစစ်မှု" * 200)


def test_precompress_keeps_prose_in_scripts_without_word_separators() -> None:
    for paragraph in (_THAI_PARAGRAPH, _KHMER_PARAGRAPH, _BURMESE_PARAGRAPH):
        # The line is long enough that a fold would drop its middle.
        assert len(paragraph) > 4096
        assert precompress_source_text(paragraph) == paragraph


# A tool that cuts text by length can split an emoji, and the carrier then
# holds half of a surrogate pair. Writing that half as a raw character
# produces text that no encoder accepts, so every run of the Source failed.
_SPLIT_EMOJI_CARRIER = json.dumps({
    "statement": "\ud83d split emoji " + ("Q0lQSUwgQUxJR0lOIEJZVEVT" * 180),
    "subject": "quarterly splits",
    "effective_at": "2026-01-01T00:00:00Z",
    "recorded_at": "2026-02-01T00:00:00Z",
})


def test_precompress_writes_a_json_carrier_that_stays_encodable() -> None:
    compacted = precompress_source_value(_SPLIT_EMOJI_CARRIER)
    assert compacted.encode("utf-8")
    parsed = json.loads(compacted)
    assert parsed["statement"].startswith("\ud83d split emoji")
    assert parsed["effective_at"] == "2026-01-01T00:00:00Z"
    # The noisy field is still folded; only the carrier structure is kept.
    assert "[line_folded," in parsed["statement"]


def test_topic_probe_survives_a_json_carrier_with_a_split_emoji():
    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="note-1", materialization=SourceMaterialization.CAPTURED, body=_SPLIT_EMOJI_CARRIER
                    ),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="quarterly splits", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(
                    proposals=(
                        TopicMemoryProposal(
                            content=TopicMemoryContent(
                                title="quarterly splits",
                                summary="the splits stay quarterly",
                                detail="the splits stay quarterly",
                            ),
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                ),
            )
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=publisher,
                precompress=True,
            )
            assert (await processor.process(_assignment())).outcome.value == "succeeded"

            viewed = stages.probe.inputs[0].evidence[0].content
            assert viewed.encode("utf-8")
            parsed = json.loads(viewed)
            assert parsed["statement"].startswith("\ud83d split emoji")
            assert parsed["effective_at"] == "2026-01-01T00:00:00Z"
            assert "[line_folded," in parsed["statement"]
            # The time qualifier survives the compaction, so the reader keeps it.
            assert source_time_literals(viewed) == ("2026-01-01T00:00:00Z",)

            # The persisted Source keeps its exact body; compression is a model view only.
            async with profile.database.transaction() as connection:
                stored = await sources.list(connection, "scope-a")
                materialized = await sources.read_value(stored[0].value)
            assert materialized == _SPLIT_EMOJI_CARRIER
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_atomic_extraction_view_survives_a_json_carrier_with_a_split_emoji(tmp_path):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'split-emoji.db'}")
        pipeline = _RecordingPipeline()
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES) as profile:
            contexts = await _atomic_contexts(profile, precompress=True, pipeline=pipeline)
            scope = (
                await contexts.scopes.create(ScopeDraft(title="Emoji", summary="Emoji", idempotency_key=str(uuid4())))
            ).scope_id
            await contexts.records.create_source(scope, "content", _SPLIT_EMOJI_CARRIER)
            context = await contexts.get(scope)
            result = await context.triggers.flush(limit=100)
            assert result.current_cursor == 1

            assert len(pipeline.inputs) == 1
            viewed = memory_source_text(pipeline.inputs[0].evidence[0])
            assert viewed is not None
            assert viewed.encode("utf-8")
            parsed = json.loads(viewed)
            assert parsed["statement"].startswith("\ud83d split emoji")
            assert parsed["effective_at"] == "2026-01-01T00:00:00Z"
            assert "[line_folded," in parsed["statement"]

            # The persisted Source keeps its exact body; compression is a model view only.
            async with profile.database.transaction() as connection:
                stored = await contexts.repositories.sources.list(connection, scope)
                materialized = await contexts.repositories.sources.read_value(stored[0].value)
            assert materialized.content == _SPLIT_EMOJI_CARRIER

    asyncio.run(scenario())
