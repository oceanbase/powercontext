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

"""Single-Server historical backfill, independent of request and health readiness."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path

from filelock import FileLock, SoftFileLock, Timeout
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from powercontext._logging import log_safely
from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.inference import EmbeddingModel
from powercontext.builtin.inference.budget import EmbeddingBudget, plan_embedding_batches
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferenceConfigurationError,
    InferencePrivacyError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.tokens import resolve_token_estimator
from powercontext.builtin.inference.usage import bind_usage_reporter
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.oceanbase.profile import vector_backfill_guard
from powercontext.builtin.persistence.sqlite import is_sqlite_lock_error
from powercontext.builtin.persistence.vector_backfill import (
    VECTOR_FAMILIES,
    BackfillCursor,
    BackfillProgress,
    BackfillState,
    VectorBackfillError,
    VectorBackfillRepository,
    VectorFamily,
)
from powercontext.builtin.runtime.config import DatabaseConfig
from powercontext.builtin.runtime.vector_backfill_config import VectorBackfillConfig
from powercontext.builtin.runtime.vector_backfill_projection import BackfillInput, BackfillPage, BackfillProjections
from powercontext.builtin.runtime.vector_readiness import VectorReadiness
from powercontext.builtin.statistics import ModelUsagePurpose

logger = logging.getLogger(__name__)

_VERIFY_PAGE_SIZE = {"atomic-memory": 200, "topic-memory": 20}
_SQLITE_LOCK_BACKOFF = (0.05, 0.10)


def _log_progress(family, event, *, level=logging.INFO):
    log_safely(
        logger,
        level,
        "Historical vector backfill state changed",
        extra={"event": event, "operation": "vector_backfill", "unit": "stage", "outcome": "success", "family": family},
    )


def _failure_code(error: Exception) -> str:
    if isinstance(error, VectorBackfillError):
        return error.code
    if isinstance(error, ExceptionGroup):
        codes = {_failure_code(child) for child in error.exceptions}
        if len(codes) == 1:
            return codes.pop()
    for kind, code in (
        (InferenceTimeoutError, "inference_timeout"),
        (InferenceUnavailableError, "inference_unavailable"),
        (InferenceConfigurationError, "inference_configuration_invalid"),
        (InvalidInferenceOutputError, "invalid_inference_output"),
        (InferencePrivacyError, "inference_privacy_blocked"),
        (InferenceBudgetExceededError, "inference_budget_exceeded"),
        (SQLAlchemyError, "backfill_storage_failed"),
    ):
        if isinstance(error, kind):
            return code
    return "backfill_execution_failed"


@dataclass(frozen=True)
class _Batch:
    identities: tuple[BackfillCursor, ...]
    inputs: tuple[BackfillInput, ...]
    ineligible: frozenset[BackfillCursor]


@dataclass(frozen=True)
class _BatchResult:
    sequence: int
    batch: _Batch
    computed: list[tuple[BackfillInput, tuple[tuple[float, ...], ...]]]
    error: Exception | None = None


class VectorBackfillManager:
    """Own tasks and their durable progress; only this Server writes task rows."""

    def __init__(
        self,
        database,
        projections: BackfillProjections,
        model_factory: Callable[[], EmbeddingModel],
        readiness: VectorReadiness,
        *,
        config: VectorBackfillConfig,
        embedding_batch_size: int,
        embedding_budget: EmbeddingBudget,
        usage_reporter=None,
    ):
        self.database = database
        self.projections = projections
        self._model_factory = model_factory
        self.readiness = readiness
        self.config = config
        self.usage_reporter = usage_reporter
        self.embedding_batch_size = embedding_batch_size
        self.embedding_budget = embedding_budget
        self.estimator = resolve_token_estimator(embedding_budget.estimator)
        self.repository = VectorBackfillRepository()
        self._semaphore = asyncio.Semaphore(self.config.concurrency)
        self._rate_lock = asyncio.Lock()
        self._next_request = 0.0
        self._states: dict[str, BackfillState] = {}
        self._verify_owner = None
        self._write_lock = asyncio.Lock() if database.engine.dialect.name == "sqlite" else None

    @cached_property
    def model(self) -> EmbeddingModel:
        # Empty stores and verification-only restarts need no background client.
        return self._model_factory()

    async def prepare(self, *, read_only: bool = False, verify_only: bool = False) -> None:
        """Inspect new families. Only the Server may record progress or retry a failure."""
        for family in VECTOR_FAMILIES:
            async with self.database.transaction(consistent_snapshot=True) as connection:
                state = await self.repository.get(connection, family)
                if state is not None and state.profile_fingerprint != self.projections.fingerprints[family]:
                    raise VectorBackfillError("embedding_profile_mismatch")
                # Migration registers nonempty projections before acceptance. A fresh
                # task may already have complete vectors; never reset a checkpoint.
                initial = state is None or (
                    state.status == "running" and state.cursor is None and state.progress == BackfillProgress()
                )
                missing = await self._verify(connection, family, stop_on_missing=True) if initial else None
            # An unqualified Server may finish verifying a registered initial
            # task. It cannot compute vectors or take over an unfinished cursor.
            if verify_only and (missing or (not initial and state.status != "completed")):
                raise VectorBackfillError("vector_backfill_unsupported")
            if state is None or missing is False:
                create = state is None
                state = BackfillState(
                    family=family,
                    profile_fingerprint=self.projections.fingerprints[family],
                    status="running" if missing else "completed",
                    verified_at=None if missing else datetime.now(UTC),
                )
                if not read_only and not (verify_only and create):
                    async with self._write_transaction() as connection:
                        if create:
                            await self.repository.create(connection, state)
                        else:
                            await self.repository.save(connection, state)
                    if state.status == "completed":
                        _log_progress(family, "vector_backfill.completed")
            elif state.status == "failed" and not read_only:
                state = state.model_copy(update={"status": "running", "last_error_code": None})
                async with self._write_transaction() as connection:
                    await self.repository.save(connection, state)
                _log_progress(family, "vector_backfill.retry", level=logging.WARNING)
            self._publish(state)

    async def _claim_owner(self, storage: DatabaseConfig, owner: AsyncExitStack) -> bool:
        """Unqualified backends may verify existing vectors, but not start work."""
        if storage.kind == "oceanbase":
            try:
                self._verify_owner = await owner.enter_async_context(
                    vector_backfill_guard(storage, self.database.engine.url)
                )
            except SQLAlchemyError:
                raise VectorBackfillError("backfill_storage_failed") from None
            return self._verify_owner is not None
        if storage.kind == "seekdb" or storage.is_persistent:
            path = storage.path.expanduser() if storage.kind == "seekdb" else Path(self.database.engine.url.database)
            lock = FileLock(str(path.resolve()) + ".pc-vector-backfill.lock", timeout=0, mode=0o600)
            try:
                owner.enter_context(lock)
            except Timeout:
                raise VectorBackfillError("vector_backfill_requires_single_server") from None
            if isinstance(lock, SoftFileLock):
                raise VectorBackfillError("vector_backfill_lock_unsupported")
        return True

    @asynccontextmanager
    async def running(self, storage: DatabaseConfig):
        # Acquire before prepare can retry failed tasks or change progress.
        async with AsyncExitStack() as owner:
            allow_backfill = await self._claim_owner(storage, owner)
            owner.callback(setattr, self, "_verify_owner", None)
            await self.prepare(verify_only=not allow_backfill)
            pending = [state for state in self._states.values() if state.status != "completed"]
            if not pending:
                await owner.aclose()
                yield self
                return

            tasks = [asyncio.create_task(self._run(state), name=f"vector-backfill:{state.family}") for state in pending]

            async def settle():
                await asyncio.gather(*tasks, return_exceptions=True)
                # A failed family still belongs to this live Server. Only a
                # restart may retry it, or the replicas would disagree on readiness.
                if all(state.status == "completed" for state in self._states.values()):
                    await owner.aclose()

            waiter = asyncio.create_task(settle())
            try:
                yield self
            finally:
                for task in tasks:
                    task.cancel()
                await waiter

    def _publish(self, state):
        self._states[state.family] = state
        self.readiness.publish(state)

    @asynccontextmanager
    async def _write_transaction(self):
        # The two families share SQLite's one writer. Acquire this before
        # borrowing a connection; model calls and write pauses never hold it.
        async with (
            self._write_lock if self._write_lock is not None else nullcontext(),
            self.database.transaction() as connection,
        ):
            if self._verify_owner is not None:
                await self._verify_owner()
            yield connection
            if self._verify_owner is not None:
                await self._verify_owner()

    async def _save(self, state):
        async with self._write_transaction() as connection:
            await self.repository.save(connection, state)
        self._publish(state)

    async def _verify(self, connection, family: VectorFamily, *, stop_on_missing: bool = False) -> bool:
        """One consistent snapshot, traversed from authority rather than vector tables."""
        after = None
        missing = False
        limit = 1 if stop_on_missing else _VERIFY_PAGE_SIZE[family]
        while True:
            page = await self.projections.read_page(
                connection, family, after, limit, phase="startup" if stop_on_missing else "verify"
            )
            if not page.identities:
                break
            if page.pending:
                if stop_on_missing:
                    return True
                missing = True
            after = page.identities[-1]
            limit = _VERIFY_PAGE_SIZE[family]
        await self.projections.verify_membership(connection, family)
        return missing

    async def _run(self, initial):
        _log_progress(initial.family, "vector_backfill.started")
        state = initial
        try:
            while True:
                if state.status == "verifying":
                    async with self.database.transaction(consistent_snapshot=True) as connection:
                        missing = await self._verify(connection, state.family)
                    state = state.model_copy(
                        update={
                            "status": "running" if missing else "completed",
                            "cursor": None if missing else state.cursor,
                            "verified_at": None if missing else datetime.now(UTC),
                        }
                    )
                    await self._save(state)
                    if state.status == "completed":
                        _log_progress(state.family, "vector_backfill.completed")
                        return
                if self.config.concurrency == 1:
                    async for batch in self._scan(state):
                        computed = await self._compute(batch.inputs)
                        state = await self._commit_batch(state, batch, computed)
                else:
                    state = await self._pipeline(state)
                state = state.model_copy(update={"status": "verifying"})
                await self._save(state)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._fail(initial.family, error)

    async def _record_failure(self, failed: BackfillState) -> BackfillState:
        delays = iter(_SQLITE_LOCK_BACKOFF)
        while True:
            committing = False
            try:
                async with self._write_transaction() as connection:
                    # A previous slice may have committed even if its reply was lost.
                    # Re-read its checkpoint on every attempt after rollback.
                    durable = await self.repository.get(connection, failed.family)
                    if durable is None or durable.profile_fingerprint != failed.profile_fingerprint:
                        raise VectorBackfillError("backfill_state_conflict")
                    state = failed.model_copy(
                        update={
                            "cursor": durable.cursor,
                            "progress": durable.progress.model_copy(update={"failed": durable.progress.failed + 1}),
                        }
                    )
                    await self.repository.save(connection, state)
                    committing = True
            except OperationalError as error:
                # Back off outside the transaction and writer lock. Never replay
                # a commit with an unknown outcome or count a failure twice.
                delay = next(delays, None)
                if committing or delay is None or not is_sqlite_lock_error(error):
                    raise
                await asyncio.sleep(delay)
            else:
                return state

    async def _fail(self, family, error):
        code = _failure_code(error)
        failed = self._states[family].model_copy(
            update={"status": "failed", "last_error_code": code, "verified_at": None}
        )
        message = "Historical vector backfill failed"
        try:
            failed = await self._record_failure(failed)
        except Exception:
            # Keep recall closed even when the database cannot record failure.
            message = "Historical vector backfill failed and could not confirm persistence of the failure state"
        self._publish(failed)
        log_safely(
            logger,
            logging.ERROR,
            message,
            extra={
                "event": "vector_backfill.failed",
                "operation": "vector_backfill",
                "unit": "stage",
                "outcome": "failure",
                "family": family,
                "error_code": code,
            },
        )

    async def _read_batch(self, state) -> BackfillPage:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            return await self.projections.read_page(
                connection, state.family, state.cursor, self.config.batch_size, phase="scan"
            )

    async def _scan(self, initial: BackfillState) -> AsyncIterator[_Batch]:
        state = initial
        while True:
            page = await self._read_batch(state)
            if not page.identities:
                return
            for batch in self._batches(page):
                yield batch
            # This is only the scanner's position. Durable progress belongs to
            # the writer and is advanced atomically with each committed slice.
            state = state.model_copy(update={"cursor": page.identities[-1]})

    def _batches(self, page: BackfillPage) -> Iterator[_Batch]:
        inputs = {item.cursor: item for item in page.pending}
        pending_ids: list[BackfillCursor] = []
        pending_inputs: list[BackfillInput] = []
        token_limit = self.embedding_budget.max_input_tokens_per_batch
        items = tokens = 0
        for identity in page.identities:
            item = inputs.get(identity)
            item_count = 0 if item is None else len(item.texts)
            item_tokens = 0
            if token_limit is not None and item is not None:
                item_tokens = sum(self.estimator.estimate(value) for value in item.texts)
            if pending_ids and (
                identity[0] != pending_ids[0][0]
                or items + item_count > self.embedding_batch_size
                or (token_limit is not None and tokens + item_tokens > token_limit)
            ):
                yield _Batch(tuple(pending_ids), tuple(pending_inputs), page.ineligible.intersection(pending_ids))
                pending_ids, pending_inputs = [], []
                items = tokens = 0
            pending_ids.append(identity)
            if item is not None:
                pending_inputs.append(item)
            items += item_count
            tokens += item_tokens
        if pending_ids:
            # A large Topic stays in one job. Its worker may make multiple
            # requests, but publication always includes its complete revision.
            yield _Batch(tuple(pending_ids), tuple(pending_inputs), page.ineligible.intersection(pending_ids))

    async def _pipeline(self, initial: BackfillState) -> BackfillState:
        count = self.config.concurrency
        window = asyncio.Semaphore(2 * count)
        inputs: asyncio.Queue[tuple[int, _Batch] | None] = asyncio.Queue(maxsize=2 * count)
        outputs: asyncio.Queue[_BatchResult | None] = asyncio.Queue(maxsize=2 * count)

        async with asyncio.TaskGroup() as group:
            group.create_task(self._scan_pipeline(initial, window, inputs))
            for _ in range(count):
                group.create_task(self._compute_pipeline(inputs, outputs))
            writer = group.create_task(self._write_pipeline(initial, window, outputs))
        return writer.result()

    async def _scan_pipeline(self, initial, window, inputs):
        sequence = 0
        async for batch in self._scan(initial):
            # Credits are released only after commit, not when a worker
            # takes a job. This also bounds out-of-order completed results.
            await window.acquire()
            await inputs.put((sequence, batch))
            sequence += 1
        for _ in range(self.config.concurrency):
            await inputs.put(None)

    async def _compute_pipeline(self, inputs, outputs):
        while (job := await inputs.get()) is not None:
            sequence, batch = job
            try:
                result = _BatchResult(sequence, batch, await self._compute(batch.inputs))
            except Exception as error:
                result = _BatchResult(sequence, batch, [], error)
            await outputs.put(result)
        await outputs.put(None)

    async def _write_pipeline(self, initial, window, outputs):
        state = initial
        next_sequence = finished = 0
        ready: dict[int, _BatchResult] = {}
        while finished < self.config.concurrency:
            result = await outputs.get()
            if result is None:
                finished += 1
                continue
            ready[result.sequence] = result
            while next_sequence in ready:
                result = ready.pop(next_sequence)
                if result.error is not None:
                    raise result.error
                state = await self._commit_batch(state, result.batch, result.computed)
                window.release()
                next_sequence += 1
        if ready:
            raise VectorBackfillError("backfill_sequence_gap")
        return state

    async def _commit_batch(self, state, batch: _Batch, computed):
        values = {item.cursor: (item, vectors) for item, vectors in computed}
        pending: list[BackfillCursor] = []
        vector_count = 0
        for identity in batch.identities:
            result = values.get(identity)
            count = 0 if result is None else len(result[1])
            if pending and vector_count + count > self.config.commit_max_vectors:
                state = await self._commit_slice(state, pending, values, batch.ineligible)
                pending, vector_count = [], 0
            pending.append(identity)
            vector_count += count
        if pending:
            state = await self._commit_slice(state, pending, values, batch.ineligible)
        return state

    async def _commit_slice(self, state, identities, values, ineligible):
        # A batch never crosses a Scope. Acquire the entire slice in deterministic
        # order before any projection reads or writes, including on a retry.
        scope_id = identities[0][0]
        pending = {key: values[key] for key in identities if key in values}
        delays = iter(_SQLITE_LOCK_BACKOFF)
        while True:
            if self._write_lock is not None:
                # Prefer a gap between online transactions. Under sustained
                # traffic allow progress even if the database never goes idle.
                await self.database.wait_for_idle(timeout_seconds=0.25)
            acquiring_heads = False
            try:
                async with self._write_transaction() as connection:
                    if pending:
                        refs = [item.ref for item, _ in pending.values()]
                        acquiring_heads = True
                        await self.projections.artifacts.lock_heads(connection, scope_id, refs)
                        acquiring_heads = False
                    committed = await self._write_locked_slice(connection, state, identities, pending, ineligible)
                break
            except OperationalError as error:
                # Only a failed SQLite lock acquisition is safe to replay.
                # Never retry a write or an uncertain commit.
                delay = next(delays, None)
                if not acquiring_heads or delay is None or not is_sqlite_lock_error(error):
                    raise
                await asyncio.sleep(delay)
            except RepositoryNotFoundError as error:
                if error.kind != "artifact-head" or not isinstance(error.identity, tuple):
                    raise
                scope, family, artifact_id = error.identity
                key = (scope, artifact_id)
                if family != state.family or key not in pending:
                    raise
                # The transaction rolled back. Reuse model results for surviving
                # heads and count the deletion only when the whole slice commits.
                del pending[key]
                ineligible = ineligible | {key}
        self._publish(committed)
        # Both transaction and shared SQLite writer lock have been released.
        if self.config.write_pause_ms:
            await asyncio.sleep(self.config.write_pause_ms / 1000)
        return committed

    async def _write_locked_slice(self, connection, state, identities, values, ineligible):
        skipped = await self.projections.publish_locked(
            connection, state.family, identities[0][0], tuple(values.values())
        )
        written = len(values) - len(skipped)
        reasons = Counter(state.progress.skip_reasons)
        reasons.update(skipped.values())
        for identity in identities:
            if identity not in values:
                reasons["ineligible" if identity in ineligible else "complete"] += 1
        progress = state.progress.model_copy(
            update={
                "processed": state.progress.processed + len(identities),
                "written": state.progress.written + written,
                "skipped": state.progress.skipped + len(identities) - written,
                "skip_reasons": dict(reasons),
            }
        )
        state = state.model_copy(update={"cursor": identities[-1], "progress": progress})
        await self.repository.save(connection, state)
        return state

    async def _compute(self, items):
        # Plan before rate limiting so every request, including parts of a large
        # Topic, acquires its own slot. Publish the complete revision together.
        texts = tuple(value for item in items for value in item.texts)
        vectors = []
        for batch in plan_embedding_batches(self.embedding_budget, texts, self.embedding_batch_size):
            vectors.extend(await self._request(items[0], batch))
        results = []
        offset = 0
        for item in items:
            end = offset + len(item.texts)
            results.append((item, tuple(vectors[offset:end])))
            offset = end
        return results

    async def _request(self, item, texts):
        purpose = (
            ModelUsagePurpose.MEMORY_INDEXING
            if item.ref.family == "atomic-memory"
            else ModelUsagePurpose.TOPIC_MEMORY_INDEXING
        )
        attempt = 0
        while True:
            try:
                async with self._semaphore:
                    async with self._rate_lock:
                        loop = asyncio.get_running_loop()
                        delay = self._next_request - loop.time()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        self._next_request = loop.time() + 1.0 / self.config.requests_per_second
                    if self._verify_owner is not None:
                        await self._verify_owner()
                    with (
                        nullcontext()
                        if self.usage_reporter is None
                        else bind_usage_reporter(self.usage_reporter(item.scope_id), embedding_purpose=purpose)
                    ):
                        result = await self.model.embed(texts)
                break
            except (InferenceUnavailableError, InferenceTimeoutError):
                if attempt == 3:
                    raise
                # Retried physical requests must pass the same global limits;
                # the backoff itself owns neither a model slot nor a DB lock.
                await asyncio.sleep(0.25 * 2**attempt)
                attempt += 1
        if len(result.vectors) != len(texts):
            raise VectorBackfillError("invalid_embedding_result")
        profile = self.projections.profile
        try:
            return tuple(
                canonical_embedding(v, dimension=profile.dimension, normalization=profile.normalization)
                for v in result.vectors
            )
        except (TypeError, ValueError):
            raise VectorBackfillError("invalid_embedding_result") from None
