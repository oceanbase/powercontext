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

"""Durable, pre-I/O reservations for one unadvanced Topic Memory frontier."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryGenerationError
from powercontext.builtin.inference.budget import TOPIC_MEMORY_STAGES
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
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)

# Server-owned ceilings, shared by ALL attempts and stages at the same Cursor.
MAX_TOPIC_MEMORY_WORK_ATTEMPTS = 3
MAX_TOPIC_MEMORY_WORK_REQUESTS = 512
MAX_TOPIC_MEMORY_WORK_TOKENS = 64_000_000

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


_INTERRUPTION = "dependency_interrupted"
_INTERRUPTED_STAGES = {
    stage: f"{_INTERRUPTION}_{stage}" for stage in (*TOPIC_MEMORY_STAGES, "query_embedding", "document_embedding")
}
_STAGE_BY_ERROR = {code: stage for stage, code in _INTERRUPTED_STAGES.items()}


def spent_attempts(row: Mapping[Any, Any]) -> int:
    """Hand one settled attempt back, retaining every provider reservation."""
    code = row.get("last_error_code")
    interrupted = row.get("finished_at") is not None and (code == _INTERRUPTION or code in _STAGE_BY_ERROR)
    return int(row["attempts"]) - (code == TOPIC_MEMORY_HEAD_CONFLICT or interrupted)


def _interrupted_stage(row: Mapping[Any, Any] | None, through: int) -> str | None:
    if row is None or row["finished_at"] is None or row["attempt_source_through"] != through:
        return None
    return _STAGE_BY_ERROR.get(row["last_error_code"])


def exhausted_reason(row: Mapping[Any, Any]) -> str:
    """Why this frontier stops, or "" while another attempt may still be spent.

    A recorded rejection ends the frontier only when this window's own input decided
    it. A recoverable one is reported for diagnosis but keeps spending from the
    attempt and provider ceilings, so the retries it allows stay bounded.
    """
    code = str(row["failure_code"])
    if code and code not in RECOVERABLE_TOPIC_MEMORY_REJECTIONS:
        return code
    if spent_attempts(row) >= MAX_TOPIC_MEMORY_WORK_ATTEMPTS:
        # A recoverable code survives only the attempt that recorded it (``begin``
        # clears it), so it is named only when the final attempt ended with it;
        # the ceiling only says how many attempts were spent on it.
        return code or "window_attempt_limit"
    if row["requests"] >= MAX_TOPIC_MEMORY_WORK_REQUESTS or row["tokens"] >= MAX_TOPIC_MEMORY_WORK_TOKENS:
        return "window_provider_budget_exceeded"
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


def _ceiling_dimension(requests: int, tokens: int) -> bool | None:
    """Infer a limiting dimension only when committed charges establish it.

    Rejected proposed charges are absent on readback; both counters below
    their ceilings (or both at their ceilings) leave the dimension unknown.
    """
    if requests < MAX_TOPIC_MEMORY_WORK_REQUESTS and tokens >= MAX_TOPIC_MEMORY_WORK_TOKENS:
        return True  # token ceiling
    if requests >= MAX_TOPIC_MEMORY_WORK_REQUESTS and tokens < MAX_TOPIC_MEMORY_WORK_TOKENS:
        return False  # request ceiling
    return None


def _topic_memory_budget_error(
    reason: str, *, tokens: int | None = None, token_ceiling: bool | None = None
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
        # None → cannot tell which ceiling was crossed from the persisted state
        # alone (a rejected reservation's proposed charges are not stored).
        # True → token ceiling; False → request ceiling.
        attach_diagnostics(
            error,
            ProcessingDiagnostics(
                stage=ProcessingStage.GENERATION,
                reason=ProcessingFailureReason.USAGE_LIMIT,
                estimated_input_tokens=tokens if token_ceiling else None,
                effective_budget=MAX_TOPIC_MEMORY_WORK_TOKENS if token_ceiling else None,
                failure_location=reason,
            ),
        )
    return error


async def require_topic_memory_work_available(
    connection: AsyncConnection, scope_id: str, binding_name: str, source_after: int
) -> Mapping[Any, Any] | None:
    """Worker-side guard before Source materialization and projection."""
    row = await load_topic_memory_work_budget(connection, scope_id, binding_name, source_after)
    if row is not None and (reason := exhausted_reason(row)):
        raise _topic_memory_budget_error(
            reason,
            tokens=int(row["tokens"]),
            token_ceiling=_ceiling_dimension(int(row["requests"]), int(row["tokens"])),
        )
    return row


async def record_topic_memory_interruption(
    connection: AsyncConnection,
    scope_id: str,
    binding_name: str,
    *,
    claim_token: str,
    attempt_id: str,
    stage: str | None,
) -> None:
    """Settle only the interrupted attempt, in the transaction releasing its claim.

    A lost commit response can leave the cursor advanced, an older attempt on
    disk, or no row at all. None of these authorizes a refund on another attempt.
    """
    await lock_source_head(connection, scope_id)
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name, for_update=True)
    await ArtifactProcessingIntentRepository().require_claim(connection, scope_id, binding_name, claim_token)
    table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
    await connection.execute(
        update(table)
        .where(
            table.c.scope_id == scope_id,
            table.c.binding_name == binding_name,
            table.c.source_after == (0 if cursor is None else cursor.cursor.sequence),
            table.c.holder_id == claim_token,
            table.c.attempt_id == attempt_id,
            table.c.started_at.is_not(None),
            table.c.finished_at.is_(None),
            table.c.last_error_code.is_(None),
            table.c.failure_code == "",
        )
        .values(
            finished_at=await database_utc_now(connection),
            last_error_code=_INTERRUPTED_STAGES.get(stage or "", _INTERRUPTION),
        )
    )


async def record_topic_memory_work_failure(
    connection: AsyncConnection, scope_id: str, binding_name: str, error_code: str, *, attempt_id: str | None = None
) -> None:
    """Settle a failed attempt after Worker exit without changing its allowance."""
    await lock_source_head(connection, scope_id)
    cursor = await SourceCursorRepository().load(connection, scope_id, binding_name, for_update=True)
    row = await load_topic_memory_work_budget(
        connection, scope_id, binding_name, 0 if cursor is None else cursor.cursor.sequence, for_update=True
    )
    if row is None or (attempt_id is not None and row["attempt_id"] != attempt_id):
        return
    blocks = TOPIC_MEMORY_WORK_BLOCKS_TABLE
    if await connection.scalar(
        select(blocks.c.block_id).where(
            blocks.c.scope_id == scope_id,
            blocks.c.binding_name == binding_name,
            blocks.c.source_after == row["source_after"],
            blocks.c.attempt_id == row["attempt_id"],
        )
    ):
        return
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
            finished_at=row["finished_at"] or await database_utc_now(connection),
            last_error_code=row["last_error_code"] or error_code,
        )
    )


class TopicMemoryWorkBudget:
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
        claim_token: str,
    ) -> None:
        self.database = database
        self.scope_id = scope_id
        self.binding_name = binding_name
        self.source_after = source_after
        self.source_through = source_through
        self.cursor_generation = cursor_generation
        self.claim_token = claim_token
        self.attempt_id = str(uuid4())
        self.started = False
        self._inspection: tuple[str | None, str | None] | None = None

    async def inspect_window(self, connection: AsyncConnection) -> str | None:
        """Read the last interruption hint while materializing this exact window."""
        row = await require_topic_memory_work_available(connection, self.scope_id, self.binding_name, self.source_after)
        stage = _interrupted_stage(row, self.source_through)
        self._inspection = (None if row is None else row["attempt_id"], stage)
        return stage

    def _revalidate(self, row: Mapping[Any, Any] | None) -> None:
        if self._inspection is not None and self._inspection != (
            None if row is None else row["attempt_id"],
            _interrupted_stage(row, self.source_through),
        ):
            raise TopicMemoryGenerationError("window_attempt_superseded")

    def _key(self):
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        return (
            table.c.scope_id == self.scope_id,
            table.c.binding_name == self.binding_name,
            table.c.source_after == self.source_after,
        )

    async def _lock(self, connection: AsyncConnection) -> None:
        # Same lock order as publication. This also starts SQLite's write txn.
        await lock_source_head(connection, self.scope_id)
        cursor = await SourceCursorRepository().load(connection, self.scope_id, self.binding_name, for_update=True)
        if (0 if cursor is None else cursor.cursor.sequence) != self.source_after or (
            None if cursor is None else cursor.generation
        ) != self.cursor_generation:
            raise GenerationConflictError(
                self.binding_name, self.cursor_generation, None if cursor is None else cursor.generation
            )
        # After the Source head and the Cursor, as content writes order them. Only the claim holder
        # may spend or settle the budget of this window.
        await ArtifactProcessingIntentRepository().require_claim(
            connection, self.scope_id, self.binding_name, self.claim_token
        )

    async def begin(self) -> None:
        """Open an attempt with no provider charges (e.g. a local rejection)."""
        async with self.database.transaction() as connection:
            await self._lock(connection)
            error = await self._begin(connection)
        if error is not None:
            raise error
        self.started = True

    async def _begin(self, connection: AsyncConnection) -> TopicMemoryGenerationError | None:
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        row = await load_topic_memory_work_budget(
            connection, self.scope_id, self.binding_name, self.source_after, for_update=True
        )
        if row is not None and (reason := exhausted_reason(row)):
            await connection.execute(update(table).where(*self._key()).values(failure_code=reason))
            return _topic_memory_budget_error(
                reason,
                tokens=int(row["tokens"]),
                token_ceiling=_ceiling_dimension(int(row["requests"]), int(row["tokens"])),
            )
        self._revalidate(row)
        values = {
            "attempts": 1 if row is None else spent_attempts(row) + 1,
            "attempt_id": self.attempt_id,
            "source_through": self.source_through if row is None else max(self.source_through, row["source_through"]),
            "failure_code": "",
            "attempt_source_through": self.source_through,
            "started_at": await database_utc_now(connection),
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
                    requests=0,
                    tokens=0,
                    **values,
                )
            )
        else:
            await connection.execute(update(table).where(*self._key()).values(**values))
        return None

    async def _current(self, connection: AsyncConnection):
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        row = (await connection.execute(select(table).where(*self._key()).with_for_update())).mappings().one_or_none()
        if row is None or row["attempt_id"] != self.attempt_id:
            raise TopicMemoryGenerationError("window_attempt_superseded")
        return row

    async def reserve(
        self,
        *,
        requests: int,
        tokens: int,
        authorize: Callable[[AsyncConnection], Awaitable[None]] | None = None,
    ) -> None:
        """Start and reserve together, locking recovery rows only after budget validation."""
        if requests < 1 or tokens < 1:
            raise TopicMemoryGenerationError("invalid_work_reservation")
        async with self.database.transaction() as connection:
            await self._lock(connection)
            error = None if self.started else await self._begin(connection)
            opened = error is None
            if opened:
                error = await self._reserve(connection, requests, tokens)
                if error is None and authorize is not None:
                    # A lost trial race rolls back both the attempt and this reservation.
                    await authorize(connection)
        self.started = opened
        # A business rejection must commit its terminal marker before it escapes.
        if error is not None:
            raise error

    async def _reserve(
        self, connection: AsyncConnection, requests: int, tokens: int
    ) -> TopicMemoryGenerationError | None:
        table = TOPIC_MEMORY_WORK_BUDGETS_TABLE
        row = await self._current(connection)
        reason = str(row["failure_code"])
        if reason and reason not in RECOVERABLE_TOPIC_MEMORY_REJECTIONS:
            return _topic_memory_budget_error(
                reason,
                tokens=row["tokens"],
                token_ceiling=_ceiling_dimension(row["requests"], row["tokens"]),
            )
        requests_after = row["requests"] + requests
        tokens_after = row["tokens"] + tokens
        if requests_after > MAX_TOPIC_MEMORY_WORK_REQUESTS or tokens_after > MAX_TOPIC_MEMORY_WORK_TOKENS:
            reason = "window_provider_budget_exceeded"
            await connection.execute(update(table).where(*self._key()).values(failure_code=reason))
            return _topic_memory_budget_error(
                reason,
                tokens=tokens_after,
                token_ceiling=_ceiling_dimension(requests_after, tokens_after),
            )
        await connection.execute(update(table).where(*self._key()).values(requests=requests_after, tokens=tokens_after))
        return None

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
            await record_topic_memory_work_failure(
                connection, self.scope_id, self.binding_name, code, attempt_id=self.attempt_id
            )

    async def complete(self, connection: AsyncConnection) -> None:
        """Called only inside the atomic publisher, before its Cursor CAS."""
        if self.started:
            row = await self._current(connection)
            code = str(row["failure_code"])
        else:
            # A shorter window may contain only lineage entries. Retire any
            # old allowance with the cursor, without opening another attempt.
            if self._inspection is None:
                raise TopicMemoryGenerationError("window_attempt_superseded")
            row = await load_topic_memory_work_budget(
                connection, self.scope_id, self.binding_name, self.source_after, for_update=True
            )
            self._revalidate(row)
            if row is None:
                return
            code = exhausted_reason(row)
        if code and code not in RECOVERABLE_TOPIC_MEMORY_REJECTIONS:
            raise _topic_memory_budget_error(
                code,
                tokens=int(row["tokens"]),
                token_ceiling=_ceiling_dimension(int(row["requests"]), int(row["tokens"])),
            )
        await connection.execute(delete(TOPIC_MEMORY_WORK_BUDGETS_TABLE).where(*self._key()))
