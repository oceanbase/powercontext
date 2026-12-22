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
import logging
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import delete, event, insert, select

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryReconciliationContent,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
)
from powercontext.builtin.artifacts.experience import (
    Experience,
    ExperienceContent,
    FailureRecord,
    FailureSignature,
    FailureVerification,
)
from powercontext.builtin.artifacts.experience.recurrence import (
    RecurrenceObservation,
    TaskOutcomeItemKind,
    TaskOutcomeItemRef,
    new_observation,
    signature_key,
)
from powercontext.builtin.artifacts.handoff import Handoff, HandoffArtifactCitation, HandoffContent, HandoffStatement
from powercontext.builtin.inference import GenerationResult, character_token_estimator
from powercontext.builtin.persistence import RecurrenceRepository
from powercontext.builtin.persistence.artifacts import ArtifactRepository, RepositoryArtifactDraft
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.tables import RECALL_TOKEN_DAILY_TABLE, SCOPES_TABLE
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    BuiltinRuntime,
    CaptureSource,
    PrepareContextRequest,
    PreparedContext,
    ProposeExperienceRequest,
    RuntimeCapabilities,
    RuntimeConfig,
    StatisticsPeriod,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.prepared_context import PreparedContextBuild, PreparedContextBuilder
from powercontext.builtin.runtime.recall import RecallTokenRecorder, RelationalRecallTokenEstimator
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.scope import ScopeDraft, ScopeSelection
from powercontext.builtin.statistics import MAX_RECURRENCE_TOP_REVISIONS, RecallTokenMeasurement
from powercontext.sources import SourceRef

RECURRENCE_CUE = "openapi contract changed without regenerating the client"
_CUE_KEY = signature_key(RECURRENCE_CUE)
_RECEIPT_REF = SourceRef(source_type="content", source_id="receipt-1")
_HANDOFF_REF = ArtifactRef(family="handoff", artifact_id="handoff-1", revision=1)
_FAILURE_DIGEST = "sha256:" + "a" * 64
_MATCH_DIGEST = "sha256:" + "b" * 64


class _ContentCandidatePipeline:
    async def generate(self, request: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        candidates = []
        for evidence in request.evidence:
            payload = evidence.content
            text = payload.get("content", payload.get("text")) if isinstance(payload, dict) else payload
            if isinstance(text, str):
                candidates.append(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=text,
                        evidence_ids=(evidence.evidence_id,),
                        description="Extracted fixture fact",
                    )
                )
        return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=tuple(candidates)))


class _IndependentMemoryReconciler:
    async def generate(
        self, request: AtomicMemoryReconciliationInput, /
    ) -> GenerationResult[AtomicMemoryReconciliationOutput]:
        return GenerationResult(
            output=AtomicMemoryReconciliationOutput(
                action="create",
                compared_ids=tuple(item.item_id for item in request.related),
                content=AtomicMemoryReconciliationContent(
                    kind=request.proposal.kind, text=request.proposal.text, description="Reconciled fixture fact"
                ),
                evidence_ids=request.proposal.evidence_ids,
                reason="Preserve each independent fixture fact with its exact Source evidence.",
            )
        )


async def _create_scope(runtime: BuiltinRuntime, idempotency_key: str) -> str:
    assert runtime.scopes is not None
    scope = await runtime.scopes.create(
        ScopeDraft(title="Statistics Test", summary="Runtime statistics test", idempotency_key=idempotency_key)
    )
    return scope.scope_id


def test_scoped_statistics_reports_current_inventory_and_recall_reduction() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            candidate_pipeline=AtomicMemoryGenerationPipeline(
                extractor=_ContentCandidatePipeline(),
                reconciler=_IndependentMemoryReconciler(),
                estimator=character_token_estimator(),
            ),
        ) as runtime:
            scope_id = await _create_scope(runtime, "statistics-inventory")
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-1", content="Remember the contract.", metadata={})
            )
            assert runtime.atomic_memory is not None
            await runtime.atomic_memory.for_scope(scope_id).flush()
            await runtime.atomic_memory.for_scope(scope_id).create((
                AtomicMemoryContent(
                    kind="project_note", text="Keep kinds open.", description="Explicit fixture memory"
                ),
            ))
            candidate = await runtime.experience.for_scope(scope_id).propose(
                ProposeExperienceRequest(
                    proposal=ExperienceContent(
                        situation="A statistics contract was needed.",
                        action="Define inventory and usage separately.",
                        outcome="The dashboard can project stable fields.",
                        lesson="Keep snapshots separate from period aggregates.",
                    ),
                    sources=(captured.source_ref,),
                )
            )
            await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(
                    candidate_id=candidate.candidate_id,
                    expected_version=candidate.version,
                )
            )
            statistics = runtime.statistics.for_scope(scope_id)
            prepared = await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="contract"))
            assert isinstance(prepared, PreparedContext)

            result = await statistics.overview(period=StatisticsPeriod.TODAY)

        assert result.inventory.sources.model_dump() == {
            "total": 2,
            "memory_processed": 1,
            "memory_pending": 1,
        }
        assert [(item.family, item.total) for item in result.inventory.artifacts.by_family] == [
            ("atomic-memory", 2),
            ("experience", 1),
        ]
        assert result.inventory.candidates.model_dump(exclude={"by_family"}) == {
            "total": 1,
            "pending": 0,
            "approved": 1,
            "rejected": 0,
        }
        assert [(item.kind, item.total) for item in result.inventory.memory.entries.by_kind] == [
            ("fact", 1),
            ("project_note", 1),
        ]
        assert prepared.status == "ready"
        assert prepared.content is not None
        assert '"kind":"experience"' in prepared.content
        assert '"family":"atomic-memory"' in prepared.content
        token_estimator = character_token_estimator()
        assert result.recall.estimator == token_estimator.profile
        assert result.recall.totals.preparations == 1
        assert result.recall.totals.ready_preparations == 1
        assert result.recall.totals.comparable_preparations == 1
        assert result.recall.totals.baseline_tokens == token_estimator.estimate("Remember the contract.")
        assert result.recall.totals.recalled_tokens == token_estimator.estimate(prepared.content)
        assert result.recall.totals.token_reduction == (
            result.recall.totals.baseline_tokens - result.recall.totals.recalled_tokens
        )
        assert result.recall.totals.token_reduction < 0

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["overview", "shutdown"])
def test_prepare_returns_before_recall_accounting_and_drains_at_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: Literal["overview", "shutdown"]
) -> None:
    original = RelationalRecallTokenEstimator.estimate

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        database = tmp_path / "recall-accounting.db"
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(recall_token_flush_timeout_seconds=5),
        )
        result = None

        async def paused_estimate(self, build):
            started.set()
            await release.wait()
            return await original(self, build)

        monkeypatch.setattr(RelationalRecallTokenEstimator, "estimate", paused_estimate)
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope_id = await _create_scope(runtime, "recall-accounting")
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="proof", content="Contract check passed.", metadata={})
            )
            candidate = await runtime.experience.for_scope(scope_id).propose(
                ProposeExperienceRequest(
                    proposal=ExperienceContent(
                        situation="A contract changed.",
                        action="Run the fixtures.",
                        outcome="All tests passed.",
                        lesson="Run the fixtures after contract changes.",
                    ),
                    sources=(captured.source_ref,),
                )
            )
            await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
            )
            try:
                prepared = await asyncio.wait_for(
                    runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="contract")),
                    timeout=5,
                )
                await asyncio.wait_for(started.wait(), timeout=5)
                assert isinstance(prepared, PreparedContext) and prepared.content is not None
            finally:
                release.set()
            if boundary == "overview":
                result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)

        if boundary == "shutdown":
            async with open_builtin_runtime(config, dispatch_processing=False) as restored:
                result = await restored.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)
        assert result is not None
        estimator = character_token_estimator()
        assert result.recall.totals.preparations == result.recall.totals.comparable_preparations == 1
        assert result.recall.totals.baseline_tokens == estimator.estimate("Contract check passed.")
        assert result.recall.totals.recalled_tokens == estimator.estimate(prepared.content)

    asyncio.run(scenario())


def test_delayed_recall_accounting_preserves_scope_retention_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    original = RelationalContexts.estimate_recall_tokens

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def paused_estimate(self, scope_id, build):
            started.set()
            await release.wait()
            return await original(self, scope_id, build)

        monkeypatch.setattr(RelationalContexts, "estimate_recall_tokens", paused_estimate)
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(scope_cache_size=1, recall_token_flush_timeout_seconds=5),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            contexts = runtime._provider
            assert isinstance(contexts, RelationalContexts)
            try:
                for index in range(12):
                    scope_id = await _create_scope(runtime, f"recall-retention-{index}")
                    await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="anything"))
                    if index == 0:
                        await asyncio.wait_for(started.wait(), timeout=5)
            finally:
                release.set()
            await contexts.recall_accounting.flush()
            async with contexts.database.transaction() as connection:
                preparations = (await connection.execute(select(RECALL_TOKEN_DAILY_TABLE.c.preparations))).scalars()
                assert sum(preparations) == 12
            assert len(contexts._scope_states) <= config.runtime.scope_cache_size
            await runtime.close()
            assert not contexts._scope_states

    asyncio.run(scenario())


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_prepare_isolates_accounting_failure_but_preserves_cancellation(
    caplog: pytest.LogCaptureFixture, error_type: type[BaseException]
) -> None:
    offered: list[PreparedContext] = []
    private_message = "private accounting payload"

    def failed_offer(_scope_id: str, build: PreparedContextBuild, _usage_date: date) -> None:
        offered.append(build.context)
        raise error_type(private_message)

    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), dispatch_processing=False) as owner:
            scope_id = await _create_scope(owner, "accounting-failure-isolation")
            captured = await owner.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="contract-check", content="The contract checks passed.", metadata={})
            )
            candidate = await owner.experience.for_scope(scope_id).propose(
                ProposeExperienceRequest(
                    proposal=ExperienceContent(
                        situation="A contract changed.",
                        action="Run the contract checks.",
                        outcome="The contract checks passed.",
                        lesson="Keep accounting failures separate from prepared context.",
                    ),
                    sources=(captured.source_ref,),
                )
            )
            await owner.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
            )
            contexts = owner._provider
            assert isinstance(contexts, RelationalContexts)
            async with BuiltinRuntime(
                provider=contexts,
                primary_database=contexts.database,
                capabilities=RuntimeCapabilities(memory_extraction=False, memory_search_modes=()),
                scope_application=contexts.scopes,
                experience_recall=contexts.search_experience_outcome,
                offer_recall_tokens=failed_offer,
            ) as runtime:
                request = PrepareContextRequest(query="contract")
                if error_type is asyncio.CancelledError:
                    with pytest.raises(asyncio.CancelledError):
                        await runtime.context.for_scope(scope_id).prepare(request)
                else:
                    prepared = await runtime.context.for_scope(scope_id).prepare(request)
                    assert isinstance(prepared, PreparedContext)
                    assert prepared == offered[0]
                    assert prepared.status == "ready"
                    assert prepared.content is not None and "Keep accounting failures separate" in prepared.content

    with caplog.at_level(logging.WARNING, logger="powercontext.builtin.runtime.application"):
        asyncio.run(scenario())
    if error_type is RuntimeError:
        failures = [
            record for record in caplog.records if getattr(record, "event", None) == "statistics.recall_tokens.failed"
        ]
        assert failures
        assert all(
            getattr(record, "exception_type", None) == "RuntimeError" and record.exc_info is None for record in failures
        )
        assert private_message not in caplog.text


def test_recall_accounting_shutdown_returns_within_bounded_budget_when_consumer_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def stalled_estimate(self, build):
            started.set()
            await release.wait()
            return None

        monkeypatch.setattr(RelationalRecallTokenEstimator, "estimate", stalled_estimate)
        runtime_cm = open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(),
                runtime=RuntimeConfig(
                    recall_token_write_timeout_seconds=0.1,
                    recall_token_flush_timeout_seconds=0.05,
                ),
            ),
            dispatch_processing=False,
        )
        runtime = await runtime_cm.__aenter__()
        try:
            scope_id = await _create_scope(runtime, "recall-stalled-shutdown")
            await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="anything"))
            await asyncio.wait_for(started.wait(), timeout=2)
            async with asyncio.timeout(1):
                await runtime_cm.__aexit__(None, None, None)
        finally:
            release.set()
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_recall_accounting_shutdown_skips_write_after_drain_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        writes = 0
        original_record_recall = StatisticsRepository.record_recall

        async def paused_estimate(self, build):
            started.set()
            await release.wait()
            return RecallTokenMeasurement(
                estimator=character_token_estimator().profile,
                ready=False,
                comparable=False,
                baseline_tokens=0,
                recalled_tokens=0,
            )

        async def counting_record_recall(self, *args, **kwargs):
            nonlocal writes
            writes += 1
            return await original_record_recall(self, *args, **kwargs)

        class _ReleaseOnDrainTimeout(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if "timed out while draining" in record.getMessage():
                    release.set()

        recall_logger = logging.getLogger("powercontext.builtin.runtime.recall")
        handler = _ReleaseOnDrainTimeout()
        recall_logger.addHandler(handler)
        monkeypatch.setattr(RelationalRecallTokenEstimator, "estimate", paused_estimate)
        monkeypatch.setattr(StatisticsRepository, "record_recall", counting_record_recall)
        runtime_cm = open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(),
                runtime=RuntimeConfig(
                    recall_token_write_timeout_seconds=0.05,
                    recall_token_flush_timeout_seconds=0.02,
                ),
            ),
            dispatch_processing=False,
        )
        runtime = await runtime_cm.__aenter__()
        try:
            scope_id = await _create_scope(runtime, "recall-skip-write-on-shutdown")
            await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="anything"))
            await asyncio.wait_for(started.wait(), timeout=2)
            async with asyncio.timeout(1):
                await runtime_cm.__aexit__(None, None, None)
        finally:
            release.set()
            recall_logger.removeHandler(handler)
        assert writes == 0

    asyncio.run(scenario())


def test_recall_accounting_consumer_cancellation_settles_pending_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def paused_estimate(self, build):
            started.set()
            await release.wait()
            return None

        monkeypatch.setattr(RelationalRecallTokenEstimator, "estimate", paused_estimate)
        async with open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(),
                runtime=RuntimeConfig(recall_token_flush_timeout_seconds=10.0),
            ),
            dispatch_processing=False,
        ) as runtime:
            try:
                scope_id = await _create_scope(runtime, "recall-consumer-cancel")
                await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="first"))
                await asyncio.wait_for(started.wait(), timeout=2)
                await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="second"))
                consumer = next(task for task in asyncio.all_tasks() if task.get_name() == "powercontext-recall-tokens")
                consumer.cancel()
                await asyncio.wait((consumer,), timeout=2)
                result = await asyncio.wait_for(
                    runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY),
                    timeout=1,
                )
                assert result.recall.totals.preparations == 0
            finally:
                release.set()

    asyncio.run(scenario())


def test_recall_token_recorder_rejects_nonpositive_bounds() -> None:
    async def noop_estimate(_scope_id: str, _build) -> RecallTokenMeasurement | None:
        return None

    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=()) as profile:
            for capacity, write_timeout, flush_timeout in (
                (0, 1.0, 0.5),
                (1, 0.0, 0.5),
                (1, 1.0, 0.0),
            ):
                with pytest.raises(ValueError, match="positive"):
                    RecallTokenRecorder(
                        profile.database,
                        StatisticsRepository(),
                        noop_estimate,
                        queue_capacity=capacity,
                        write_timeout_seconds=write_timeout,
                        flush_timeout_seconds=flush_timeout,
                    )

    asyncio.run(scenario())


def test_recall_accounting_drops_overflow_without_failing_prepare(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original = RelationalRecallTokenEstimator.estimate

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def paused_estimate(self, build):
            started.set()
            await release.wait()
            return await original(self, build)

        monkeypatch.setattr(RelationalRecallTokenEstimator, "estimate", paused_estimate)
        with caplog.at_level(logging.WARNING, logger="powercontext.builtin.runtime.recall"):
            async with open_builtin_runtime(
                BuiltinConfig(
                    database=SQLiteConfig(),
                    runtime=RuntimeConfig(recall_token_queue_capacity=1),
                ),
                dispatch_processing=False,
            ) as runtime:
                try:
                    scope_id = await _create_scope(runtime, "recall-overflow")
                    await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="first"))
                    await asyncio.wait_for(started.wait(), timeout=2)
                    # Capacity is 1: the second job fills the queue and the third overflows cleanly.
                    await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="second"))
                    third = await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="third"))
                    assert isinstance(third, PreparedContext)
                finally:
                    release.set()
                result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)

        assert result.recall.totals.preparations == 2
        assert any("Recall token queue full; record dropped" in record.getMessage() for record in caplog.records)

    asyncio.run(scenario())


def test_recall_accounting_retries_evidence_read_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        main_task = asyncio.current_task()
        original_get_many = SourceRepository.get_many
        delayed = False

        async def delayed_get_many(self, connection, scope_id, refs):
            nonlocal delayed
            if not delayed and asyncio.current_task() is not main_task:
                delayed = True
                await asyncio.sleep(1.1)
            return await original_get_many(self, connection, scope_id, refs)

        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'recall-read-expiry.db'}"),
            runtime=RuntimeConfig(
                recall_token_write_timeout_seconds=1.0,
                recall_token_flush_timeout_seconds=2.0,
            ),
        )
        with caplog.at_level(logging.WARNING, logger="powercontext.builtin.runtime.recall"):
            async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
                scope_id = await _create_scope(runtime, "recall-read-expiry")
                captured = await runtime.sources.for_scope(scope_id).capture(
                    CaptureSource(source_id="proof", content="Contract check passed.", metadata={})
                )
                candidate = await runtime.experience.for_scope(scope_id).propose(
                    ProposeExperienceRequest(
                        proposal=ExperienceContent(
                            situation="A contract changed.",
                            action="Run the fixtures.",
                            outcome="All tests passed.",
                            lesson="Run the fixtures after contract changes.",
                        ),
                        sources=(captured.source_ref,),
                    )
                )
                await runtime.review.for_scope(scope_id).approve(
                    ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
                )
                monkeypatch.setattr(SourceRepository, "get_many", delayed_get_many)
                await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="contract"))
                result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)
        assert delayed
        estimator = character_token_estimator()
        assert result.recall.totals.preparations == 1
        assert result.recall.totals.baseline_tokens == estimator.estimate("Contract check passed.")
        failures = [
            record
            for record in caplog.records
            if getattr(record, "event", None) == "statistics.recall_tokens.estimation_failed"
        ]
        assert failures == []

    asyncio.run(scenario())


def test_recall_accounting_coalesces_batched_counter_updates() -> None:
    async def scenario() -> None:
        profile = character_token_estimator().profile
        now = datetime.now(UTC)

        async def estimate(_scope_id: str, _build: PreparedContextBuild) -> RecallTokenMeasurement:
            return RecallTokenMeasurement(
                estimator=profile,
                ready=True,
                comparable=True,
                baseline_tokens=3,
                recalled_tokens=1,
            )

        async with SQLiteProfile.open(
            SQLiteConfig(), tables=(SCOPES_TABLE, RECALL_TOKEN_DAILY_TABLE)
        ) as database_profile:
            for scope_id in ("scp_batch_a", "scp_batch_b"):
                async with database_profile.database.transaction() as connection:
                    await connection.execute(
                        insert(SCOPES_TABLE).values(
                            scope_id=scope_id,
                            title="Batch Scope",
                            summary="Recall batching test.",
                            scope_id_search=scope_id,
                            title_search="batch scope",
                            summary_search="recall batching test",
                            version=1,
                        )
                    )
            writes = 0

            def observe_write(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
                nonlocal writes
                if statement.startswith("INSERT INTO pc_recall_token_daily"):
                    writes += 1

            event.listen(database_profile.database.engine.sync_engine, "before_cursor_execute", observe_write)
            recorder = RecallTokenRecorder(
                database_profile.database,
                StatisticsRepository(),
                estimate,
                queue_capacity=256,
                write_timeout_seconds=5.0,
                flush_timeout_seconds=5.0,
            )
            build = PreparedContextBuild(context=PreparedContextBuilder().empty(), origins=())
            day_one = now.date()
            day_two = date(2026, 1, 3)
            try:
                for _ in range(40):
                    recorder.offer("scp_batch_a", build, day_one)
                for _ in range(5):
                    recorder.offer("scp_batch_a", build, day_two)
                for _ in range(3):
                    recorder.offer("scp_batch_b", build, day_one)
                await recorder.flush()
            finally:
                await recorder.close()
                event.remove(database_profile.database.engine.sync_engine, "before_cursor_execute", observe_write)

            async with database_profile.database.transaction() as connection:
                rows = (await connection.execute(select(RECALL_TOKEN_DAILY_TABLE))).mappings()
                actual = {
                    (row["scope_id"], row["usage_date"]): (
                        row["preparations"],
                        row["ready_preparations"],
                        row["comparable_preparations"],
                        row["baseline_tokens"],
                        row["recalled_tokens"],
                    )
                    for row in rows
                }
            assert actual == {
                ("scp_batch_a", day_one): (40, 40, 40, 120, 40),
                ("scp_batch_a", day_two): (5, 5, 5, 15, 5),
                ("scp_batch_b", day_one): (3, 3, 3, 9, 3),
            }
            assert writes < 48

    asyncio.run(scenario())


def test_recall_accounting_does_not_resurrect_deleted_scope() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        scope_id = "scp_deleted_recall"
        now = datetime.now(UTC)

        async def paused_estimate(_scope_id: str, _build: PreparedContextBuild) -> RecallTokenMeasurement:
            started.set()
            await release.wait()
            return RecallTokenMeasurement(
                estimator=character_token_estimator().profile,
                ready=False,
                comparable=False,
                baseline_tokens=0,
                recalled_tokens=0,
            )

        async with SQLiteProfile.open(SQLiteConfig(), tables=(SCOPES_TABLE, RECALL_TOKEN_DAILY_TABLE)) as profile:
            async with profile.database.transaction() as connection:
                await connection.execute(
                    insert(SCOPES_TABLE).values(
                        scope_id=scope_id,
                        title="Deleted Scope",
                        summary="Deleted before recall write.",
                        scope_id_search=scope_id,
                        title_search="deleted scope",
                        summary_search="deleted before recall write.",
                        version=1,
                    )
                )
            recorder = RecallTokenRecorder(
                profile.database,
                StatisticsRepository(),
                paused_estimate,
                queue_capacity=4,
                write_timeout_seconds=1.0,
                flush_timeout_seconds=1.0,
            )
            try:
                build = PreparedContextBuild(context=PreparedContextBuilder().empty(), origins=())
                recorder.offer(scope_id, build, now.date())
                await asyncio.wait_for(started.wait(), timeout=2)
                async with profile.database.transaction() as connection:
                    await connection.execute(delete(SCOPES_TABLE).where(SCOPES_TABLE.c.scope_id == scope_id))
                release.set()
                await recorder.flush()
            finally:
                release.set()
                await recorder.close()

            async with profile.database.transaction() as connection:
                rows = (
                    await connection.execute(
                        select(RECALL_TOKEN_DAILY_TABLE).where(RECALL_TOKEN_DAILY_TABLE.c.scope_id == scope_id)
                    )
                ).all()
            assert rows == []

    asyncio.run(scenario())


def test_recall_estimates_each_source_as_complete_text() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            candidate_pipeline=AtomicMemoryGenerationPipeline(
                extractor=_ContentCandidatePipeline(),
                reconciler=_IndependentMemoryReconciler(),
                estimator=character_token_estimator(),
            ),
        ) as runtime:
            scope_id = await _create_scope(runtime, "statistics-recall")
            sources = runtime.sources.for_scope(scope_id)
            first = await sources.capture(CaptureSource(source_id="short-a", content="a", metadata={}))
            await sources.capture(CaptureSource(source_id="short-b", content="b", metadata={}))
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(scope_id)
            await memory.flush()
            originals = await memory.list()
            merged = await memory.merge(
                tuple(item.as_read() for item in originals.items),
                AtomicMemoryContent(kind="fact", text="Estimate each complete Source through ancestry."),
            )
            descendant = await runtime.experience.for_scope(scope_id).propose(
                ProposeExperienceRequest(
                    proposal=ExperienceContent(
                        situation="An ancestry baseline was needed.",
                        action="Estimate each complete Source through ancestry.",
                        outcome="Shared ancestry contributes each Source once.",
                        lesson="Preserve complete Source text and deduplicate shared ancestry.",
                    ),
                    sources=(first.source_ref,),
                    artifacts=(merged.primary.ref,),
                )
            )
            await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(
                    candidate_id=descendant.candidate_id,
                    expected_version=descendant.version,
                )
            )
            prepared = await runtime.context.for_scope(scope_id).prepare(PrepareContextRequest(query="ancestry"))
            assert isinstance(prepared, PreparedContext)
            result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)

        estimator = character_token_estimator()
        assert prepared.status == "ready"
        assert prepared.content is not None and "through ancestry" in prepared.content
        assert '"kind":"experience"' in prepared.content
        assert '"family":"atomic-memory"' in prepared.content
        assert result.recall.totals.comparable_preparations == 1
        assert result.recall.totals.baseline_tokens == estimator.estimate("a") + estimator.estimate("b") == 2

    asyncio.run(scenario())


def test_statistics_uses_the_same_all_exact_and_subtree_selection() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            assert runtime.scopes is not None
            root = await runtime.scopes.create(ScopeDraft(title="Root", summary="Root result", idempotency_key="root"))
            child = await runtime.scopes.create(
                ScopeDraft(
                    title="Child",
                    summary="Child result",
                    parent_scope_id=root.scope_id,
                    idempotency_key="child",
                )
            )
            other = await runtime.scopes.create(
                ScopeDraft(title="Other", summary="Other result", idempotency_key="other")
            )
            for scope_id in (root.scope_id, child.scope_id, other.scope_id):
                assert runtime.atomic_memory is not None
                await runtime.atomic_memory.for_scope(scope_id).create((
                    AtomicMemoryContent(
                        kind="fact", text=f"Fact for {scope_id}.", description="Explicit fixture memory"
                    ),
                ))

            all_statistics = await runtime.statistics.overview(
                ScopeSelection(mode="all"),
                period=StatisticsPeriod.TODAY,
            )
            subtree = await runtime.statistics.overview(
                ScopeSelection(mode="subtree", root_scope_id=root.scope_id),
                period=StatisticsPeriod.TODAY,
            )
            exact = await runtime.statistics.overview(
                ScopeSelection(mode="exact", scope_ids=(child.scope_id,)),
                period=StatisticsPeriod.TODAY,
            )

        assert set(all_statistics.scope_ids) >= {root.scope_id, child.scope_id, other.scope_id}
        assert all_statistics.inventory.memory.entries.total == 3
        assert subtree.scope_ids == (root.scope_id, child.scope_id)
        assert subtree.inventory.memory.entries.total == 2
        assert tuple(item.scope_id for item in subtree.by_scope) == (root.scope_id, child.scope_id)
        assert [item.inventory.memory.entries.total for item in subtree.by_scope] == [1, 1]
        assert exact.scope_ids == (child.scope_id,)
        assert exact.inventory.memory.entries.total == 1
        assert exact.by_scope[0].scope_id == child.scope_id
        assert exact.by_scope[0].inventory == exact.inventory

    asyncio.run(scenario())


def _database_url() -> str:
    """Return a private file-backed SQLite URL shared by one runtime and one ledger writer."""

    directory = Path(tempfile.mkdtemp())
    return f"sqlite+aiosqlite:///{directory.as_posix()}/powercontext.sqlite"


def _experience_ref(artifact_id: str, /) -> ArtifactRef:
    return ArtifactRef(family="experience", artifact_id=artifact_id, revision=1)


def _outcome_ref(name: str, /) -> SourceRef:
    return SourceRef(source_type="content", source_id=name)


def _item_ref(outcome_ref: SourceRef, /, *, kind: TaskOutcomeItemKind = "check") -> TaskOutcomeItemRef:
    return TaskOutcomeItemRef(
        task_outcome_ref=outcome_ref,
        item_kind=kind,
        item_index=0,
        item_digest=_FAILURE_DIGEST,
    )


def _selected(scope_id: str, artifact_ref: ArtifactRef, /, *, outcome: str, position: int) -> RecurrenceObservation:
    return new_observation(
        event="selected",
        scope_id=scope_id,
        artifact_ref=artifact_ref,
        signature_key=_CUE_KEY,
        task_outcome_ref=_outcome_ref(outcome),
        task_outcome_position=position,
        handoff_receipt_ref=_RECEIPT_REF,
        handoff_ref=_HANDOFF_REF,
    )


def _recurred(scope_id: str, artifact_ref: ArtifactRef, /, *, outcome: str, position: int) -> RecurrenceObservation:
    return new_observation(
        event="recurred",
        scope_id=scope_id,
        artifact_ref=artifact_ref,
        signature_key=_CUE_KEY,
        task_outcome_ref=_outcome_ref(outcome),
        task_outcome_position=position,
        failure_ref=_item_ref(_outcome_ref(outcome)),
        recurrence_match_digest=_MATCH_DIGEST,
    )


def _avoided(scope_id: str, artifact_ref: ArtifactRef, /, *, outcome: str, position: int) -> RecurrenceObservation:
    return new_observation(
        event="avoided",
        scope_id=scope_id,
        artifact_ref=artifact_ref,
        signature_key=_CUE_KEY,
        task_outcome_ref=_outcome_ref(outcome),
        task_outcome_position=position,
        handoff_receipt_ref=_RECEIPT_REF,
        handoff_ref=_HANDOFF_REF,
        condition_ref=_item_ref(_outcome_ref(outcome), kind="observation"),
        check_ref=_item_ref(_outcome_ref(outcome)),
    )


async def _append_observations(url: str, observations: tuple[RecurrenceObservation, ...], /) -> int:
    """Append ledger events through an independent connection and report the stored count."""

    repository = RecurrenceRepository()
    scope_id = observations[0].scope_id
    async with (
        SQLiteProfile.open(SQLiteConfig(url=url), tables=()) as profile,
        profile.database.transaction() as connection,
    ):
        for observation in observations:
            assert await repository.append_observation(connection, observation)
        return await repository.count_observations(connection, scope_id)


def _experience_draft() -> RepositoryArtifactDraft:
    return RepositoryArtifactDraft(
        family="experience",
        content=ExperienceContent(
            situation="An OpenAPI contract changed and the generated client went stale.",
            action="Regenerate the client as part of every contract change.",
            outcome="The client matched the contract after regeneration.",
            lesson="Regeneration is part of the contract change, not a follow-up.",
            failure=FailureRecord(
                signature=FailureSignature(
                    recall_cue=RECURRENCE_CUE,
                    symptom="Generated client drifted from the contract.",
                ),
                repair_surface="experience_content",
                verification=FailureVerification(
                    condition="the contract changed",
                    check_subject="regenerate the client",
                ),
            ),
        ),
    )


def _handoff_draft(cited: ArtifactRef, /) -> RepositoryArtifactDraft:
    return RepositoryArtifactDraft(
        family="handoff",
        content=HandoffContent(
            objective="Regenerate the client after every contract change",
            state=(
                HandoffStatement(
                    text="The Experience below was selected for this task.",
                    citations=(HandoffArtifactCitation(artifact_ref=cited),),
                ),
            ),
            disposition="continuable",
        ),
    )


async def _create_artifact(url: str, scope_id: str, artifact_id: str, draft: RepositoryArtifactDraft, /) -> ArtifactRef:
    """Create one Artifact revision through an independent connection."""

    repository = ArtifactRepository((Handoff, Experience))
    async with (
        SQLiteProfile.open(SQLiteConfig(url=url), tables=()) as profile,
        profile.database.transaction() as connection,
    ):
        artifact = await repository.create(connection, scope_id, artifact_id, draft)
    return artifact.as_ref()


def test_scoped_statistics_reports_recurrence_readings_from_the_ledger() -> None:
    async def scenario() -> None:
        url = _database_url()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig(url=url))) as runtime:
            scope_id = await _create_scope(runtime, "statistics-recurrence")
            reference = _experience_ref("experience-1")
            stored = await _append_observations(
                url,
                (
                    _selected(scope_id, reference, outcome="outcome-1", position=1),
                    _recurred(scope_id, reference, outcome="outcome-2", position=2),
                    _avoided(scope_id, reference, outcome="outcome-3", position=3),
                ),
            )
            result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)

        assert stored == 3
        recurrence = result.by_scope[0].recurrence
        assert recurrence.model_dump(exclude={"top_revisions"}) == {
            "selected": 1,
            "recurred": 1,
            "avoided": 1,
            "unknown": 1,
            "unlinked_handoff_citations": 0,
            "needing_review": 0,
        }
        assert [
            (item.artifact_ref.artifact_id, item.terminal_recurred_streak) for item in recurrence.top_revisions
        ] == [("experience-1", 0)]

    asyncio.run(scenario())


def test_recurrence_streaks_are_never_merged_across_scopes() -> None:
    async def scenario() -> None:
        url = _database_url()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig(url=url))) as runtime:
            first = await _create_scope(runtime, "statistics-recurrence-first")
            second = await _create_scope(runtime, "statistics-recurrence-second")
            await _append_observations(
                url,
                tuple(
                    _recurred(first, _experience_ref("experience-1"), outcome=f"outcome-1-{index}", position=index)
                    for index in (1, 2, 3)
                ),
            )
            await _append_observations(
                url,
                (_recurred(second, _experience_ref("experience-2"), outcome="outcome-2-1", position=1),),
            )
            result = await runtime.statistics.overview(ScopeSelection(mode="all"), period=StatisticsPeriod.TODAY)

        by_scope = {item.scope_id: item.recurrence for item in result.by_scope}
        assert by_scope[first].needing_review == 1
        assert by_scope[second].needing_review == 0
        assert [item.artifact_ref.artifact_id for item in by_scope[first].top_revisions] == ["experience-1"]
        assert [item.artifact_ref.artifact_id for item in by_scope[second].top_revisions] == ["experience-2"]
        assert [item.terminal_recurred_streak for item in by_scope[first].top_revisions] == [3]
        assert [item.terminal_recurred_streak for item in by_scope[second].top_revisions] == [1]

    asyncio.run(scenario())


def test_top_revisions_sort_before_truncation() -> None:
    async def scenario() -> None:
        url = _database_url()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig(url=url))) as runtime:
            scope_id = await _create_scope(runtime, "statistics-recurrence-truncation")
            groups = MAX_RECURRENCE_TOP_REVISIONS + 1
            observations = tuple(
                _recurred(
                    scope_id,
                    _experience_ref(f"experience-{index:02d}"),
                    outcome=f"outcome-{index:02d}-{step}",
                    position=step,
                )
                for index in range(1, groups + 1)
                for step in range(1, index + 1)
            )
            await _append_observations(url, observations)
            result = await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.TODAY)

        recurrence = result.by_scope[0].recurrence
        identifiers = [item.artifact_ref.artifact_id for item in recurrence.top_revisions]
        assert len(identifiers) == MAX_RECURRENCE_TOP_REVISIONS
        assert [item.terminal_recurred_streak for item in recurrence.top_revisions] == list(
            range(groups, groups - MAX_RECURRENCE_TOP_REVISIONS, -1)
        )
        assert identifiers == [f"experience-{index:02d}" for index in range(groups, 1, -1)]
        assert recurrence.needing_review == groups - 2

    asyncio.run(scenario())


def test_unlinked_handoff_citations_are_independent_of_selected() -> None:
    async def scenario() -> None:
        url = _database_url()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig(url=url))) as runtime:
            cited_scope = await _create_scope(runtime, "statistics-recurrence-unlinked")
            linked_scope = await _create_scope(runtime, "statistics-recurrence-linked")
            cited = await _create_artifact(url, cited_scope, "experience-cited", _experience_draft())
            await _create_artifact(url, cited_scope, "handoff-cited", _handoff_draft(cited))
            await _append_observations(
                url,
                (_selected(linked_scope, _experience_ref("experience-linked"), outcome="outcome-9", position=9),),
            )
            unlinked = await runtime.statistics.for_scope(cited_scope).overview(period=StatisticsPeriod.TODAY)
            linked = await runtime.statistics.for_scope(linked_scope).overview(period=StatisticsPeriod.TODAY)

        assert unlinked.by_scope[0].recurrence.unlinked_handoff_citations == 1
        assert unlinked.by_scope[0].recurrence.selected == 0
        assert unlinked.by_scope[0].recurrence.top_revisions == ()
        assert linked.by_scope[0].recurrence.unlinked_handoff_citations == 0
        assert linked.by_scope[0].recurrence.selected == 1
        assert linked.by_scope[0].recurrence.unknown == 1


async def _seed_selection(runtime: BuiltinRuntime, count: int, /) -> tuple[str, ...]:
    scope_ids = []
    for index in range(count):
        scope_id = await _create_scope(runtime, f"selection-{count}-{index}")
        assert runtime.atomic_memory is not None
        await runtime.atomic_memory.for_scope(scope_id).create(
            tuple(
                AtomicMemoryContent(
                    kind="fact", text=f"Scope {index} keeps fact {entry}.", description="Explicit fixture memory"
                )
                for entry in range(index + 1)
            )
        )
        scope_ids.append(scope_id)
    return tuple(scope_ids)


def test_statistics_selection_reports_the_same_scope_rows_as_scoped_overviews() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            scope_ids = await _seed_selection(runtime, 4)
            await runtime.sources.for_scope(scope_ids[2]).capture(
                CaptureSource(source_id="selection-source", content="Selection source.", metadata={})
            )

            selection = await runtime.statistics.overview(
                ScopeSelection(mode="exact", scope_ids=scope_ids),
                period=StatisticsPeriod.THIRTY_DAYS,
            )
            scoped = {
                scope_id: await runtime.statistics.for_scope(scope_id).overview(period=StatisticsPeriod.THIRTY_DAYS)
                for scope_id in scope_ids
            }

        batched = {item.scope_id: item for item in selection.by_scope}
        assert set(batched) == set(scope_ids)
        assert [batched[scope_id].inventory.memory.entries.total for scope_id in scope_ids] == [1, 2, 3, 4]
        assert [batched[scope_id].inventory.sources.total for scope_id in scope_ids] == [1, 2, 4, 4]
        for scope_id in scope_ids:
            assert batched[scope_id] == scoped[scope_id].by_scope[0]

    asyncio.run(scenario())
