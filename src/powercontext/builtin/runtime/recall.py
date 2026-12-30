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

"""Estimate token reduction for one final prepared context."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import Context
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext._logging import current_log_context, log_context, log_safely
from powercontext.artifacts import ArtifactAddress, ArtifactLineage, ArtifactRef
from powercontext.builtin.inference import TokenEstimator
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.database import (
    AsyncDatabase,
    ModelUsageAttemptExpired,
    is_transaction_contention,
)
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.tables import SCOPES_TABLE
from powercontext.builtin.runtime.prepared_context import PreparedContextBuild, PreparedContextOrigin
from powercontext.builtin.sources import ContentSource, ExternalSkillSnapshotSource
from powercontext.builtin.statistics import RecallTokenMeasurement
from powercontext.sources import Source, SourceRef

_LOGGER = logging.getLogger(__name__)

# Preparations in one Scope share most of their evidence, so each of them costs less in a larger batch. This lets a
# backlog over many Scopes shrink instead of growing until the queue is full.
_BATCH_SIZE = 128
_CONTENTION_BACKOFF_SECONDS = 0.02


class RecallTokenEstimationError(RuntimeError):
    """Report a Source type without a stable primary-text projection."""

    def __init__(self, source: Source) -> None:
        super().__init__(f"no recall token projection is registered for {type(source).__name__}")


SourceAddress = tuple[str, str, str]
# ``None`` means that the attempt ended before it reached the preparation.
RecallEstimate = RecallTokenMeasurement | Exception | None


class _RecallOriginResolver:
    """Resolve origins to exact Sources, reading a revision that several preparations share once."""

    def __init__(self, *, connection: AsyncConnection, artifacts: ArtifactRepository) -> None:
        self._connection = connection
        self._artifacts = artifacts
        self._lineages: dict[tuple[str, str, str, int], ArtifactLineage] = {}
        self._artifact_sources: dict[tuple[str, str, str, int], frozenset[SourceAddress]] = {}
        self._resolving_artifacts: set[tuple[str, str, str, int]] = set()

    async def resolve(
        self,
        current_scope_id: str,
        origins: tuple[PreparedContextOrigin, ...],
        lineages: tuple[tuple[ArtifactAddress, ArtifactLineage], ...],
        /,
    ) -> tuple[frozenset[SourceAddress], ...]:
        self._lineages.update(
            (_artifact_identity(address.scope_id, address.artifact), lineage) for address, lineage in lineages
        )
        roots = tuple(
            (origin.scope_id, origin.artifact) if isinstance(origin, ArtifactAddress) else (current_scope_id, origin)
            for origin in origins
        )
        pending = roots
        expanded: set[tuple[str, str, str, int]] = set()
        while pending:
            grouped: dict[str, list[ArtifactRef]] = defaultdict(list)
            for scope_id, ref in pending:
                if _artifact_identity(scope_id, ref) not in self._lineages:
                    grouped[scope_id].append(ref)
            for scope_id, refs in grouped.items():
                artifacts = await self._artifacts.get_many(self._connection, scope_id, refs)
                for artifact in artifacts:
                    self._lineages[_artifact_identity(scope_id, artifact.as_ref())] = artifact.lineage
            expanded.update(_artifact_identity(scope_id, ref) for scope_id, ref in pending)
            parents = {
                _artifact_identity(scope_id, parent): (scope_id, parent)
                for scope_id, ref in pending
                for parent in self._lineages[_artifact_identity(scope_id, ref)].artifacts
                if _artifact_identity(scope_id, parent) not in expanded
            }
            pending = tuple(parents.values())
        return tuple(self._artifact(scope_id, ref) for scope_id, ref in roots)

    def _artifact(self, scope_id: str, artifact_ref: ArtifactRef) -> frozenset[SourceAddress]:
        identity = _artifact_identity(scope_id, artifact_ref)
        if identity in self._artifact_sources:
            return self._artifact_sources[identity]
        if identity in self._resolving_artifacts:
            return frozenset()
        self._resolving_artifacts.add(identity)
        lineage = self._lineages[identity]
        resolved = _source_identities(scope_id, lineage.sources)
        for parent in lineage.artifacts:
            resolved.update(self._artifact(scope_id, parent))
        self._resolving_artifacts.remove(identity)
        result = frozenset(resolved)
        self._artifact_sources[identity] = result
        return result


class RelationalRecallTokenEstimator:
    """Resolve exact recall lineage and estimate its token reduction."""

    def __init__(
        self,
        *,
        database: AsyncDatabase,
        sources: SourceRepository,
        artifacts: ArtifactRepository,
        estimator: TokenEstimator,
        read_timeout_seconds: float,
    ) -> None:
        self._database = database
        self._sources = sources
        self._artifacts = artifacts
        self._estimator = estimator
        self._read_timeout_seconds = read_timeout_seconds

    async def estimate(self, builds: Sequence[tuple[str, PreparedContextBuild]], /) -> tuple[RecallEstimate, ...]:
        """Estimate preparations in order, within one bounded read transaction.

        A result is a measurement, the error that this preparation's own evidence caused, or ``None``. An attempt that
        reaches no preparation raises its error.
        """

        results: list[RecallEstimate] = [
            None if build.context.status == "ready" and build.origins else self._incomparable(build)
            for _, build in builds
        ]
        if None not in results:
            return tuple(results)
        try:
            async with self._database.statistics_transaction(self._read_timeout_seconds) as connection:
                resolver = _RecallOriginResolver(connection=connection, artifacts=self._artifacts)
                source_tokens: dict[SourceAddress, int] = {}
                for index, (scope_id, build) in enumerate(builds):
                    if results[index] is None:
                        try:
                            results[index] = await self._measure(connection, resolver, source_tokens, scope_id, build)
                        except (RecallTokenEstimationError, RepositoryNotFoundError) as error:
                            results[index] = error
        except Exception:
            # Sources and Artifact revisions never change, so what this attempt measured is exact even if the
            # transaction expired afterwards.
            if all(result is None for result in results):
                raise
        return tuple(results)

    async def _measure(
        self,
        connection: AsyncConnection,
        resolver: _RecallOriginResolver,
        source_tokens: dict[SourceAddress, int],
        scope_id: str,
        build: PreparedContextBuild,
        /,
    ) -> RecallTokenMeasurement:
        source_refs: set[SourceAddress] = set()
        for origin_sources in await resolver.resolve(scope_id, build.origins, build.lineages):
            if not origin_sources:
                return self._incomparable(build)
            source_refs.update(origin_sources)

        unread: dict[str, list[SourceRef]] = defaultdict(list)
        for source_scope_id, source_type, source_id in sorted(
            source_refs - source_tokens.keys(),
            key=lambda ref: (ref[0].encode(), ref[1].encode(), ref[2].encode()),
        ):
            unread[source_scope_id].append(SourceRef(source_type=source_type, source_id=source_id))
        read = []
        for source_scope_id, refs in unread.items():
            for offset in range(0, len(refs), 100):
                stored = await self._sources.get_many(connection, source_scope_id, refs[offset : offset + 100])
                read.extend((source_scope_id, source) for source in stored)
        # Estimate after the last read, so that a slow estimator cannot use up the time of this preparation's reads.
        for source_scope_id, source in read:
            address = (source_scope_id, source.ref.source_type, source.ref.source_id)
            source_tokens[address] = self._estimator.estimate(_source_text(source.value))

        return RecallTokenMeasurement(
            estimator=self._estimator.profile,
            ready=True,
            comparable=True,
            baseline_tokens=sum(source_tokens[ref] for ref in source_refs),
            recalled_tokens=self._estimator.estimate(build.context.content or ""),
        )

    def _incomparable(self, build: PreparedContextBuild, /) -> RecallTokenMeasurement:
        return RecallTokenMeasurement(
            estimator=self._estimator.profile,
            ready=build.context.status == "ready",
            comparable=False,
            baseline_tokens=0,
            recalled_tokens=0,
        )


@dataclass(frozen=True, slots=True)
class _RecallTokenJob:
    scope_id: str
    usage_date: date
    build: PreparedContextBuild
    log_fields: Mapping[str, str | int | None]
    settled: asyncio.Future[None]


class RecallTokenRecorder:
    """Estimate and record recall tokens on one owned, bounded consumer.

    The consumer takes the jobs that are already waiting as one batch and never waits for more. A failed attempt drops
    at most one job, and the others get another attempt, unless a commit may already have counted them.
    """

    def __init__(
        self,
        database: AsyncDatabase,
        repository: StatisticsRepository,
        estimate: Callable[[Sequence[tuple[str, PreparedContextBuild]]], Awaitable[Sequence[RecallEstimate] | None]],
        *,
        queue_capacity: int,
        write_timeout_seconds: float,
        flush_timeout_seconds: float,
    ) -> None:
        if queue_capacity < 1 or write_timeout_seconds <= 0 or flush_timeout_seconds <= 0:
            raise ValueError("recall token queue capacity and timeouts must be positive")  # noqa: TRY003
        self._database = database
        self._repository = repository
        self._estimate = estimate
        self._write_timeout_seconds = write_timeout_seconds
        self._flush_timeout_seconds = flush_timeout_seconds
        self._pending: asyncio.Queue[_RecallTokenJob | None] = asyncio.Queue(maxsize=queue_capacity)
        self._consumer: asyncio.Task[None] | None = None
        self._last: asyncio.Future[None] | None = None
        self._closed = False
        self._stopping = False

    def offer(self, scope_id: str, build: PreparedContextBuild, usage_date: date, /) -> None:
        """Capture just the final text and its exact evidence, without database I/O."""

        if self._closed:
            return
        if self._pending.full():
            _log_recall_failure("Recall token queue full; record dropped", lost=1)
            return
        try:
            loop = asyncio.get_running_loop()
            # The public PreparedContext is frozen, but its exact references are mutable models.
            snapshot = PreparedContextBuild(
                context=build.context,
                origins=tuple(ref.model_copy(deep=True) for ref in build.origins),
                lineages=tuple(
                    (address.model_copy(deep=True), lineage.model_copy(deep=True))
                    for address, lineage in build.lineages
                ),
            )
            context = current_log_context()
            fields: dict[str, str | int | None] = {
                key: context[key]
                for key in ("request_id", "trace_id", "span_id", "worker_id", "binding", "request_generation")
                if key in context
            }
            fields["scope"] = scope_id
            settled = loop.create_future()
            if self._consumer is None:
                self._consumer = loop.create_task(self._consume(), name="powercontext-recall-tokens", context=Context())
                self._consumer.add_done_callback(self._consumer_finished, context=Context())
            self._pending.put_nowait(_RecallTokenJob(scope_id, usage_date, snapshot, fields, settled))
            self._last = settled
        except Exception as error:
            _log_recall_failure("Recall token record could not be queued", error, lost=1)

    async def flush(self) -> None:
        """Bound the wait to the jobs accepted before the statistics read."""

        await self._wait_accepted(self._flush_timeout_seconds, "Recall token flush timed out")

    async def _wait_accepted(self, timeout_seconds: float, timeout_message: str) -> None:
        last = self._last
        if last is None or last.done():
            return
        try:
            async with asyncio.timeout(timeout_seconds):
                await asyncio.shield(last)
        except TimeoutError:
            _log_recall_failure(timeout_message)

    def _drop_pending(self, message: str) -> None:
        dropped = []
        while not self._pending.empty():
            job = self._pending.get_nowait()
            if job is not None:
                dropped.append(job)
        if dropped:
            _log_recall_failure(message, lost=len(dropped))
            _settle(dropped)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        consumer = self._consumer
        if consumer is None:
            return
        try:
            await self._wait_accepted(
                self._write_timeout_seconds + self._flush_timeout_seconds,
                "Recall token shutdown timed out while draining",
            )
        finally:
            self._stopping = True
            self._drop_pending("Recall token shutdown dropped queued records")
            if not consumer.done():
                self._pending.put_nowait(None)
            # Let the in-flight bounded database operation release its driver before closing it,
            # without cancelling SQLite or blocking shutdown indefinitely on a stalled driver.
            _, pending = await asyncio.wait((consumer,), timeout=self._write_timeout_seconds)
            if pending:
                _log_recall_failure("Recall token shutdown cleanup timed out")

    async def _next_batch(self) -> list[_RecallTokenJob]:
        """Wait for a job and take those queued behind it, or return nothing after ``close`` has ended the queue."""

        jobs = [await self._pending.get()]
        while len(jobs) < _BATCH_SIZE and not self._pending.empty():
            jobs.append(self._pending.get_nowait())
        return [job for job in jobs if job is not None]

    async def _consume(self) -> None:
        try:
            while jobs := await self._next_batch():
                try:
                    with log_context(_shared_log_fields(jobs)):
                        # Shield bounded database operations from external task cancellation so
                        # SQLite driver cleanup finishes without invalidating a shared pool.
                        await asyncio.shield(self._record(jobs))
                finally:
                    _settle(jobs)
                    del jobs
        finally:
            self._closed = True
            self._stopping = True
            self._drop_pending("Recall token consumer stopped; queued records dropped")

    def _consumer_finished(self, consumer: asyncio.Task[None]) -> None:
        if consumer.cancelled():
            return
        error = consumer.exception()
        if isinstance(error, Exception):
            _log_recall_failure("Recall token consumer stopped unexpectedly", error)

    async def _record(self, jobs: Sequence[_RecallTokenJob], /) -> None:
        while jobs and not self._stopping:
            try:
                estimates = await self._estimate([(job.scope_id, job.build) for job in jobs])
            except Exception as error:
                # The attempt reached no job, so only the oldest one has used up its read budget.
                estimates = [error, *[None] * (len(jobs) - 1)]
            if estimates is None:
                return
            measured = []
            unreached = []
            for job, estimate in zip(jobs, estimates, strict=True):
                if estimate is None:
                    unreached.append(job)
                elif isinstance(estimate, RecallTokenMeasurement):
                    measured.append((job, estimate))
                else:
                    with log_context(job.log_fields):
                        _log_recall_failure(
                            "Recall token estimation failed",
                            estimate,
                            event="statistics.recall_tokens.estimation_failed",
                            lost=1,
                        )
            await self._write(measured)
            jobs = unreached
        if jobs:
            _log_recall_failure("Recall token shutdown dropped unmeasured records", lost=len(jobs))

    async def _write(self, measured: Sequence[tuple[_RecallTokenJob, RecallTokenMeasurement]], /) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._write_timeout_seconds
        batches = [measured] if measured else []
        while batches and not self._stopping:
            batch = batches[0]
            by_scope: defaultdict[str, list[tuple[_RecallTokenJob, RecallTokenMeasurement]]] = defaultdict(list)
            for job, measurement in batch:
                by_scope[job.scope_id].append((job, measurement))
            added = False
            try:
                async with self._database.statistics_transaction(deadline - loop.time()) as connection:
                    # Serialize with Scope deletion so a delayed job cannot recreate deleted statistics.
                    locked = await connection.scalars(
                        select(SCOPES_TABLE.c.scope_id)
                        .where(SCOPES_TABLE.c.scope_id.in_(sorted(by_scope)))
                        .order_by(SCOPES_TABLE.c.scope_id)
                        .with_for_update()
                    )
                    existing = set(locked)
                    await self._repository.record_recall(
                        connection,
                        [
                            (job.scope_id, job.usage_date, measurement)
                            for job, measurement in batch
                            if job.scope_id in existing
                        ],
                    )
                    added = True
            except Exception as error:
                contended = isinstance(error, OperationalError) and is_transaction_contention(error)
                if contended and (remaining := deadline - loop.time()) > 0:
                    # A concurrent writer can invalidate SQLite's read snapshot before the upsert.
                    await asyncio.sleep(min(_CONTENTION_BACKOFF_SECONDS, remaining))
                    continue
                if added and not contended and not isinstance(error, ModelUsageAttemptExpired):
                    # The commit may have been applied. Repeating it could count these preparations twice.
                    lost, retry = batch, []
                elif len(by_scope) > 1:
                    # Nothing was applied. One locked Scope can hold up all the others, so write each on its own.
                    lost, retry = [], list(by_scope.values())
                else:
                    # Nothing was applied, so only the oldest job has used up its write budget.
                    lost, retry = batch[:1], [batch[1:]] if len(batch) > 1 else []
                if lost:
                    with log_context(_shared_log_fields([job for job, _ in lost])):
                        _log_recall_failure("Recall token recording failed", error, lost=len(lost))
                batches[:1] = retry
            else:
                del batches[0]
            deadline = loop.time() + self._write_timeout_seconds
        if batches:
            _log_recall_failure("Recall token shutdown dropped unwritten records", lost=sum(map(len, batches)))


def _settle(jobs: Sequence[_RecallTokenJob], /) -> None:
    for job in jobs:
        if not job.settled.done():
            job.settled.set_result(None)


def _shared_log_fields(jobs: Sequence[_RecallTokenJob], /) -> dict[str, str | int | None]:
    """Keep the identity that every job has in common; a single job keeps all of its own."""

    first, *others = (job.log_fields for job in jobs)
    return {key: value for key, value in first.items() if all(fields.get(key) == value for fields in others)}


def _log_recall_failure(
    message: str,
    error: Exception | None = None,
    *,
    event: str = "statistics.recall_tokens.failed",
    lost: int | None = None,
) -> None:
    """Report a failure, with the number of preparations that it leaves uncounted if it drops any."""

    log_safely(
        _LOGGER,
        logging.WARNING,
        message,
        extra={
            "event": event,
            "outcome": "failure",
            "unit": "statistics",
            "exception_type": None if error is None else type(error).__name__,
            **({} if lost is None else {"input_item_count": lost}),
        },
    )


def _source_identities(scope_id: str, sources: tuple[SourceRef, ...], /) -> set[SourceAddress]:
    return {(scope_id, source.source_type, source.source_id) for source in sources}


def _artifact_identity(scope_id: str, artifact: ArtifactRef, /) -> tuple[str, str, str, int]:
    return scope_id, artifact.family, artifact.artifact_id, artifact.revision


def _source_text(source: Source, /) -> str:
    if isinstance(source, ContentSource):
        return source.content
    if isinstance(source, ExternalSkillSnapshotSource):
        return source.snapshot.manifest
    raise RecallTokenEstimationError(source)


__all__ = ["RecallEstimate", "RecallTokenEstimationError", "RecallTokenRecorder", "RelationalRecallTokenEstimator"]
