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

"""Durable reservations for Source windows, including legacy Topic Memory blocks."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from typing_extensions import override

from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryGenerationError
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import GenerationConflictError
from powercontext.builtin.persistence.processing import lock_source_head
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import (
    TOPIC_MEMORY_WORK_BLOCKS_TABLE,
    TOPIC_MEMORY_WORK_BUDGETS_TABLE,
)
from powercontext.builtin.persistence.window_policy import WindowPolicy
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)
from powercontext.builtin.processing_policy import DEFAULT_WINDOW_LIMITS, WindowLimits
from powercontext.builtin.records import BaseValueConflictError

# Existing frontiers without a policy retain their original allowance and manual retry semantics.
_LEGACY_LIMITS = DEFAULT_WINDOW_LIMITS
MAX_TOPIC_MEMORY_WORK_ATTEMPTS = _LEGACY_LIMITS.attempts
MAX_TOPIC_MEMORY_WORK_REQUESTS = _LEGACY_LIMITS.requests
MAX_TOPIC_MEMORY_WORK_TOKENS = _LEGACY_LIMITS.tokens

# Recorded rejections a later attempt can still clear. ``related_history_limit`` is
# measured against the *generated* proposals' secondary candidates, so the next
# generation can be narrow enough to fit the stage limit. Invalid generated content
# must leave the Window pending, and a fresh bounded attempt may generate valid content.
# Such a code is kept on the row for diagnosis until the next attempt begins, but must
# not end the frontier: the window that hit it is the only way forward for every later
# Source in the Scope. The ceilings above still bound how many retries it may spend.
RECOVERABLE_TOPIC_MEMORY_REJECTIONS = frozenset({
    "related_history_limit",
    "invalid_topic_placeholder",
    "invalid_topic_coordination_content",
})


# The last error of an attempt whose publication lost the Topic head CAS to a concurrent
# replace or Dream. The next attempt rereads the head and recomputes (RFC 1614 section 5.3).
TOPIC_MEMORY_HEAD_CONFLICT = "head_conflict"


def _spent_attempts(row: Mapping[Any, Any]) -> int:
    """Attempts charged to the ceiling; a head conflict hands its attempt to the recomputation.

    The conflicted attempt's provider reservations stay charged, so the request and token
    ceilings still bound how often a moving head can make the window recompute.
    """
    return int(row["attempts"]) - (row.get("last_error_code") == TOPIC_MEMORY_HEAD_CONFLICT)


def exhausted_reason(row: Mapping[Any, Any], *, now: datetime | None = None) -> str:
    """Identify the block a Worker must honor, or its retained reason when verifying a manual retry.

    Time can lift only a policy-backed cooldown. The previous attempt and its diagnostic
    remain intact until a claim holder starts another attempt under the cursor lock.
    """
    code = str(row["failure_code"])
    provider_limit = "window_provider_budget_exceeded"
    if code and code not in RECOVERABLE_TOPIC_MEMORY_REJECTIONS and code != provider_limit:
        return code
    policy = WindowPolicy.from_row(row)
    if policy is not None and now is not None and (due := policy.retry_at(row)) is not None and now >= due:
        return ""
    limits = _LEGACY_LIMITS if policy is None else policy.limits
    if code == provider_limit:
        return code
    # A head conflict during an automatic trial can recompute even after the ordinary attempts.
    recomputing = policy is not None and row.get("last_error_code") == TOPIC_MEMORY_HEAD_CONFLICT
    if not recomputing and _spent_attempts(row) >= limits.attempts:
        return code or "window_attempt_limit"
    if (policy or WindowPolicy(_LEGACY_LIMITS)).exceeds(row["requests"] + 1, row["tokens"] + 1):
        return provider_limit
    return ""


async def load_topic_memory_work_budget(
    connection: AsyncConnection, scope_id: str, binding_name: str, source_after: int, *, for_update: bool = False
) -> Mapping[Any, Any] | None:
    """Read one authoritative frontier's metadata without changing its allowance."""
    table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
    statement = select(table).where(
        table.c.scope_id == scope_id,
        table.c.binding_name == binding_name,
        table.c.source_after == source_after,
    )
    if for_update:
        statement = statement.with_for_update()
    return (await connection.execute(statement)).mappings().one_or_none()


def _topic_memory_budget_error(
    reason: str, row: Mapping[Any, Any], *, extra_requests: int = 0, extra_tokens: int = 0
) -> TopicMemoryGenerationError:
    error = TopicMemoryGenerationError(reason)
    if reason == "window_attempt_limit":
        # The attempt ceiling ended the window; charged tokens are not the limiting budget.
        attach_diagnostics(
            error,
            ProcessingDiagnostics(
                stage=ProcessingStage.GENERATION,
                reason=ProcessingFailureReason.USAGE_LIMIT,
                failure_location=reason,
            ),
        )
    elif reason == "window_provider_budget_exceeded":
        # Rejected charges are absent on readback. Attribute a token ceiling only
        # when this period's counters unambiguously identify it as the limiting resource.
        policy = WindowPolicy.from_row(row) or WindowPolicy(_LEGACY_LIMITS)
        requests = row["requests"] - policy.base_requests + extra_requests
        tokens = row["tokens"] - policy.base_tokens + extra_tokens
        token_ceiling = requests < policy.limits.requests and tokens >= policy.limits.tokens
        attach_diagnostics(
            error,
            ProcessingDiagnostics(
                stage=ProcessingStage.GENERATION,
                reason=ProcessingFailureReason.USAGE_LIMIT,
                estimated_input_tokens=tokens if token_ceiling else None,
                effective_budget=policy.limits.tokens if token_ceiling else None,
                failure_location=reason,
            ),
        )
    return error


async def require_topic_memory_work_available(
    connection: AsyncConnection, scope_id: str, binding_name: str, source_after: int
) -> None:
    """Worker-side guard before Source materialization and projection."""
    row = await load_topic_memory_work_budget(connection, scope_id, binding_name, source_after)
    if row is not None and (reason := exhausted_reason(row, now=await database_utc_now(connection))):
        raise _topic_memory_budget_error(reason, row)


async def record_topic_memory_work_failure(
    connection: AsyncConnection, scope_id: str, binding_name: str, error_code: str, *, attempt_id: str | None = None
) -> None:
    """Allow the next Topic admission check to materialize an administrator retry receipt."""
    await record_source_window_failure(connection, scope_id, binding_name, error_code, attempt_id=attempt_id)


async def record_source_window_failure(
    connection: AsyncConnection, scope_id: str, binding_name: str, error_code: str, *, attempt_id: str | None = None
) -> datetime | None:
    """Settle a failed attempt after Worker exit without changing its allowance."""
    await lock_source_head(connection, scope_id)
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name, for_update=True)
    row = await load_topic_memory_work_budget(
        connection, scope_id, binding_name, 0 if cursor is None else cursor.cursor.sequence, for_update=True
    )
    if row is None or (attempt_id is not None and row["attempt_id"] != attempt_id):
        return None
    policy = WindowPolicy.from_row(row)
    if attempt_id is None and policy is not None:
        # A synchronous flush can replace a Worker's attempt without taking
        # its claim. Only the owner may settle the replacement. The scheduler
        # can still observe an existing cooldown on that cursor.
        intent = await ArtifactProcessingIntentRepository().schedule(
            connection, scope_id, binding_name, for_update=True
        )
        if intent is None or row["holder_id"] is None or row["holder_id"] != intent.claim_token:
            return policy.retry_at(row)
    blocks = TOPIC_MEMORY_WORK_BLOCKS_TABLE
    if await connection.scalar(
        select(blocks.c.block_id).where(
            blocks.c.scope_id == scope_id,
            blocks.c.binding_name == binding_name,
            blocks.c.source_after == row["source_after"],
            blocks.c.attempt_id == row["attempt_id"],
        )
    ):
        return None
    finished_at = row["finished_at"] or await database_utc_now(connection)
    table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
    await connection.execute(
        update(table)
        .where(
            table.c.scope_id == scope_id,
            table.c.binding_name == binding_name,
            table.c.source_after == row["source_after"],
            table.c.attempt_id == row["attempt_id"],
        )
        .values(
            finished_at=finished_at,
            last_error_code=row["last_error_code"] or error_code,
        )
    )
    return None if policy is None else policy.retry_at({**row, "finished_at": finished_at})


class SourceWindowWorkBudget(ABC):
    """Commit worst-case charges before I/O; never refund ambiguous/failed work.

    Identity excludes Worker, lease term, flush generation and window end: none
    of those can reset the allowance before the authoritative Cursor advances.
    A fresh attempt supersedes old same-term work, including its publication.
    """

    def __init__(
        self,
        database: AsyncDatabase,
        *,
        scope_id: str,
        binding_name: str,
        source_after: int,
        source_through: int,
        cursor_generation: int | None,
        claim_token: str | None,
        limits: WindowLimits = _LEGACY_LIMITS,
    ) -> None:
        self.database = database
        self.scope_id = scope_id
        self.binding_name = binding_name
        self.source_after = source_after
        self.source_through = source_through
        self.cursor_generation = cursor_generation
        self.claim_token = claim_token
        self.limits = limits
        self.attempt_id = str(uuid4())

    @staticmethod
    @abstractmethod
    def _error(reason: str, row: Mapping[Any, Any], *, extra_requests: int = 0, extra_tokens: int = 0) -> Exception:
        raise NotImplementedError

    def _key(self):
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        return (
            table.c.scope_id == self.scope_id,
            table.c.binding_name == self.binding_name,
            table.c.source_after == self.source_after,
        )

    async def lock_cursor(self, connection: AsyncConnection) -> None:
        """Lock the journal and cursor before intents, reservations or publication."""
        await lock_source_head(connection, self.scope_id)
        cursor = await SourceCursorRepository().load(connection, self.scope_id, self.binding_name, for_update=True)
        if (0 if cursor is None else cursor.cursor.sequence) != self.source_after or (
            None if cursor is None else cursor.generation
        ) != self.cursor_generation:
            raise GenerationConflictError(
                self.binding_name, self.cursor_generation, None if cursor is None else cursor.generation
            )

    async def _lock(self, connection: AsyncConnection) -> None:
        await self.lock_cursor(connection)
        if self.claim_token is not None:
            await ArtifactProcessingIntentRepository().require_claim(
                connection, self.scope_id, self.binding_name, self.claim_token
            )

    async def begin(
        self, *, check_previous: Callable[[str], Awaitable[None]] | None = None, first_tokens: int = 0
    ) -> None:
        # Do not call the admission controller while holding a database write
        # lock. Revalidate both the claim and the deferred stage on re-entry.
        checked = "" if check_previous is not None else None
        while pending := await self._begin(checked, first_tokens=first_tokens):
            if check_previous is not None:
                await check_previous(pending)
            checked = pending

    async def _begin(self, checked: str | None, *, first_tokens: int = 0) -> str | None:
        """Atomically start an attempt and optionally reserve its first dispatch."""
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        async with self.database.transaction() as connection:
            await self._lock(connection)
            row = await load_topic_memory_work_budget(
                connection, self.scope_id, self.binding_name, self.source_after, for_update=True
            )
            now = await database_utc_now(connection)
            policy: WindowPolicy | None = WindowPolicy(self.limits)
            if row is not None:
                if reason := exhausted_reason(row, now=now):
                    raise self._error(reason, row)
                previous = row["last_error_code"]
                if checked is not None and previous and previous.startswith("deferred_") and previous != checked:
                    return str(previous)
                policy = WindowPolicy.from_row(row)
                if policy is not None:
                    policy = policy.renew(row, now, self.limits, first_tokens=first_tokens)

            requests = (row["requests"] if row else 0) + int(bool(first_tokens))
            tokens = (row["tokens"] if row else 0) + first_tokens
            if first_tokens and policy is not None and policy.exceeds(requests, tokens):
                # An oversized first request cannot fit even after a refill. Keep
                # the cursor available for a corrected input or deployment limit.
                if row is None:
                    raise self._error(
                        "window_provider_budget_exceeded",
                        {"window_policy": policy.encode(), "tokens": 0, "requests": 0},
                        extra_requests=1,
                        extra_tokens=first_tokens,
                    )
                rejection = self._error(
                    "window_provider_budget_exceeded", row, extra_requests=1, extra_tokens=first_tokens
                )
                # A denied first reservation does not own the previous attempt.
                # An in-flight publisher must still be able to spend its balance and commit.
                if row["finished_at"] is None:
                    raise rejection
                await connection.execute(
                    update(table)
                    .where(*self._key())
                    .values(failure_code="window_provider_budget_exceeded", finished_at=now)
                )
            else:
                values = {
                    "attempts": 1 if row is None else _spent_attempts(row) + 1,
                    "window_policy": None if policy is None else policy.encode(),
                    "requests": requests,
                    "tokens": tokens,
                    "attempt_id": self.attempt_id,
                    "source_through": self.source_through
                    if row is None
                    else max(self.source_through, row["source_through"]),
                    "failure_code": "",
                    "attempt_source_through": self.source_through,
                    "started_at": now,
                    "finished_at": None,
                    "last_error_code": None,
                    "supervisor_group": None,
                    "supervisor_generation": None,
                    "holder_id": self.claim_token,
                }
                if row is None:
                    await connection.execute(
                        insert(table).values(
                            scope_id=self.scope_id,
                            binding_name=self.binding_name,
                            source_after=self.source_after,
                            **values,
                        )
                    )
                else:
                    await connection.execute(update(table).where(*self._key()).values(**values))
                return None
        # Commit the cooldown before reporting a rejected reservation.
        raise rejection

    def _superseded(self) -> Exception:
        return BaseValueConflictError("source_window_attempt", (self.scope_id, self.binding_name, self.source_after))

    async def _current(self, connection: AsyncConnection):
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        row = (await connection.execute(select(table).where(*self._key()).with_for_update())).mappings().one_or_none()
        if row is None or row["attempt_id"] != self.attempt_id:
            raise self._superseded()
        return row

    async def reserve(self, *, requests: int, tokens: int) -> None:
        if requests < 1 or tokens < 1:
            raise TopicMemoryGenerationError("invalid_work_reservation")
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        reason = ""
        async with self.database.transaction() as connection:
            await self._lock(connection)
            row = await self._current(connection)
            reason = str(row["failure_code"])
            requests_after = row["requests"] + requests
            tokens_after = row["tokens"] + tokens
            policy = WindowPolicy.from_row(row) or WindowPolicy(_LEGACY_LIMITS)
            if reason in RECOVERABLE_TOPIC_MEMORY_REJECTIONS:
                reason = ""
            rejected = not reason and policy.exceeds(requests_after, tokens_after)
            if rejected:
                reason = "window_provider_budget_exceeded"
            values = {"failure_code": reason} if reason else {"requests": requests_after, "tokens": tokens_after}
            await connection.execute(update(table).where(*self._key()).values(**values))
        # Commit the exhaustion marker before reporting the rejected reservation.
        if reason:
            raise self._error(
                reason,
                row,
                extra_requests=requests if rejected else 0,
                extra_tokens=tokens if rejected else 0,
            )

    async def fail(self, reason: str) -> None:
        """Record a rejection cause on the frontier without storing source text.

        Recording is not terminality: ``exhausted_reason`` keeps a recoverable code
        as diagnosis only, so the attempt ceiling still bounds the retries.
        """
        async with self.database.transaction() as connection:
            await self._lock(connection)
            await self._current(connection)
            await connection.execute(
                update(TOPIC_MEMORY_WORK_BUDGETS_TABLE)
                .where(*self._key())
                .values(
                    failure_code=reason,
                )
            )
            await record_topic_memory_work_failure(
                connection, self.scope_id, self.binding_name, reason, attempt_id=self.attempt_id
            )

    async def record_failure(self, code: str) -> None:
        """Keep a last-error category separately from deterministic rejection policy."""
        async with self.database.transaction() as connection:
            await self._lock(connection)
            await record_source_window_failure(
                connection, self.scope_id, self.binding_name, code, attempt_id=self.attempt_id
            )

    async def discard(self, connection: AsyncConnection) -> None:
        """Retire prior charges when a window advances without any new dispatch."""
        await connection.execute(delete(TOPIC_MEMORY_WORK_BUDGETS_TABLE).where(*self._key()))

    async def complete(self, connection: AsyncConnection) -> None:
        """Called only inside the atomic publisher, before its Cursor CAS."""
        row = await self._current(connection)
        code = str(row["failure_code"])
        if code and code not in RECOVERABLE_TOPIC_MEMORY_REJECTIONS:
            raise self._error(code, row)
        await self.discard(connection)


class TopicMemoryWorkBudget(SourceWindowWorkBudget):
    """Topic processing requires a live claim for every reservation."""

    @override
    def _superseded(self) -> Exception:
        return TopicMemoryGenerationError("window_attempt_superseded")

    @staticmethod
    @override
    def _error(reason: str, row: Mapping[Any, Any], *, extra_requests: int = 0, extra_tokens: int = 0) -> Exception:
        return _topic_memory_budget_error(reason, row, extra_requests=extra_requests, extra_tokens=extra_tokens)

    @override
    async def _lock(self, connection: AsyncConnection) -> None:
        if self.claim_token is None:
            raise TopicMemoryGenerationError("missing_claim")
        await super()._lock(connection)
