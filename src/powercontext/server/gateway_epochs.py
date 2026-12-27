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

"""Server-owned Gateway session state on the primary relational database."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_urlsafe
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    ColumnElement,
    LargeBinary,
    case,
    cast,
    delete,
    func,
    insert,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext._logging import log_safely
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.gateway_tools import cleanup_tools
from powercontext.builtin.persistence.schema import create_tables
from powercontext.builtin.persistence.tables import GATEWAY_CONVERSATIONS_TABLE as EPOCHS
from powercontext.builtin.persistence.tables import GATEWAY_EPOCH_ADMISSION_TABLE as EPOCH_ADMISSION
from powercontext.builtin.persistence.tables import GATEWAY_PERSISTENCE_TABLES

if TYPE_CHECKING:
    from powercontext.server.metrics import ServerMetrics

logger = logging.getLogger(__name__)

RECOVERY_SECONDS = 86400
CLEANUP_LIMIT = 100
# Fixed row metadata covers the bounded owner field and indexes; variable
# columns are charged separately as stored UTF-8 text.
_EPOCH_RECORD_OVERHEAD = 1536
_EPOCH_VARIABLE_COLUMNS = (
    "handle",
    "session_key",
    "active_key",
    "establishment_reference",
    "compatibility",
    "lifecycle",
    "execution_state",
    "process_generation",
    "last_transition_id",
    "request_hash",
)


class EpochConflict(Exception):
    """The requested session state is absent or no longer current."""


@dataclass(frozen=True, slots=True)
class Session:
    deployment: str
    principal: str
    scope: str
    conversation: str
    generation: str = ""

    @property
    def key(self) -> str:
        return sha256(
            json.dumps((self.deployment, self.principal, self.scope, self.conversation), separators=(",", ":")).encode()
        ).hexdigest()


class EpochSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    establishment_reference: str = Field(min_length=1, max_length=128)
    expires_at: int = Field(le=2**63 - 1)
    compatibility: str = Field(min_length=1, max_length=1024)


@dataclass(frozen=True, slots=True)
class EpochLimits:
    """Admission bounds for persisted Epoch metadata, including retained rows."""

    max_record_bytes: int = 8 * 1024
    max_session_records: int = 64
    max_session_bytes: int = 256 * 1024
    max_total_records: int = 16 * 1024
    max_total_bytes: int = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        if (
            min(
                self.max_record_bytes,
                self.max_session_records,
                self.max_session_bytes,
                self.max_total_records,
                self.max_total_bytes,
            )
            <= 0
            or self.max_record_bytes > self.max_session_bytes
            or self.max_session_bytes > self.max_total_bytes
            or self.max_session_records > self.max_total_records
        ):
            raise ValueError("Epoch limits must be positive and ordered by scope")  # noqa: TRY003


@dataclass(frozen=True, slots=True)
class Epoch:
    handle: str
    version: int
    execution_state: str
    compatibility: str


class Execution(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    handle: str
    version: int
    process_generation: str
    owner: str


Step = Literal["preparing", "sending", "before_release", "release_authorized", "completed", "failed", "unknown"]
_FROM = {
    "preparing": ("preparing",),
    "sending": ("preparing", "sending"),
    "before_release": ("sending",),
    "release_authorized": ("sending",),
    "completed": ("release_authorized",),
    "failed": ("preparing", "sending", "release_authorized"),
    "unknown": ("sending", "release_authorized"),
}


def _record_bytes(values: Mapping[str, object]) -> int:
    total = _EPOCH_RECORD_OVERHEAD
    for name in _EPOCH_VARIABLE_COLUMNS:
        value = values.get(name)
        if isinstance(value, str):
            total += len(value.encode("utf-8"))
    return total


def _record_bytes_expression(connection: AsyncConnection) -> ColumnElement[int]:
    expression: ColumnElement[int] = literal(_EPOCH_RECORD_OVERHEAD)
    for name in _EPOCH_VARIABLE_COLUMNS:
        column = EPOCHS.c[name]
        if connection.dialect.name == "sqlite":
            column = cast(column, LargeBinary)
        expression = expression + func.coalesce(func.length(column), 0)
    return expression


class EpochStore:
    def __init__(
        self,
        database: AsyncDatabase,
        *,
        clock: Callable[[], float] = time.time,
        limits: EpochLimits | None = None,
    ) -> None:
        self.database = database
        self.clock = clock
        self.limits = limits if limits is not None else EpochLimits()
        self.generation = token_urlsafe(24)

    async def initialize(self) -> None:
        async with self.database.transaction() as connection:
            if connection.dialect.name == "sqlite":
                await create_tables(connection, GATEWAY_PERSISTENCE_TABLES)
            else:
                await create_tables(connection, (EPOCH_ADMISSION, *GATEWAY_PERSISTENCE_TABLES))
                seed = mysql_insert(EPOCH_ADMISSION).values(singleton=1)
                await connection.execute(seed.on_duplicate_key_update(singleton=EPOCH_ADMISSION.c.singleton))
        await self.start_generation()

    async def start_generation(self) -> str:
        generation = token_urlsafe(24)
        columns = EPOCHS.c
        owned = columns.owner.is_not(None)
        async with self.database.transaction() as connection:
            await connection.execute(
                update(EPOCHS)
                .where(columns.lifecycle == "active")
                .ordered_values(
                    (columns.process_generation, generation),
                    (columns.execution_state, case((owned, "unknown"), else_=columns.execution_state)),
                    (columns.updated_at, case((owned, int(self.clock())), else_=columns.updated_at)),
                    (columns.version, columns.version + case((owned, 1), else_=0)),
                    (columns.owner, None),
                )
            )
        self.generation = generation
        return generation

    def _check_generation(self, session: Session) -> None:
        if session.generation and session.generation != self.generation:
            raise EpochConflict

    async def open(self, session: Session, spec: EpochSpec) -> Epoch:
        self._check_generation(session)
        async with self.database.transaction() as connection:
            await self._lock_admission(connection)
            now = int(self.clock())
            epoch, values = self._build_insert(session, spec, now, 1)
            if spec.expires_at <= now:
                raise EpochConflict
            await connection.execute(
                update(EPOCHS)
                .where(
                    EPOCHS.c.active_key == session.key,
                    EPOCHS.c.expires_at <= now,
                    EPOCHS.c.owner.is_(None),
                    EPOCHS.c.execution_state != "unknown",
                    EPOCHS.c.process_generation == self.generation,
                )
                .values(active_key=None, lifecycle="expired", updated_at=now)
            )
            return await self._insert(connection, session, epoch, values)

    def _build_insert(
        self,
        session: Session,
        spec: EpochSpec,
        now: int,
        version: int,
        transition_id: str | None = None,
        request_hash: str | None = None,
    ) -> tuple[Epoch, dict[str, object]]:
        epoch = Epoch(f"v1.{token_urlsafe(32)}", version, "idle", spec.compatibility)
        values = {
            **spec.model_dump(),
            "handle": epoch.handle,
            "session_key": session.key,
            "active_key": session.key,
            "lifecycle": "active",
            "execution_state": "idle",
            "process_generation": self.generation,
            "updated_at": now,
            "version": version,
            "last_transition_id": transition_id,
            "request_hash": request_hash,
            "result_version": version if transition_id else None,
        }
        return epoch, values

    @staticmethod
    async def _lock_admission(connection: AsyncConnection) -> None:
        """Serialize admissions even when there are no Epoch rows to lock.

        SQLite serializes writers on the predecessor update before the usage read.
        """
        if connection.dialect.name != "sqlite":
            key = EPOCH_ADMISSION.c.singleton
            if await connection.scalar(select(key).where(key == 1).with_for_update()) is None:
                raise EpochConflict

    async def _assert_capacity(
        self, connection: AsyncConnection, session_key: str, values: Mapping[str, object]
    ) -> None:
        record_bytes = _record_bytes(values)
        if record_bytes > self.limits.max_record_bytes:
            raise EpochConflict
        session_records, session_bytes, total_records, total_bytes = await self._usage(connection, session_key)
        if (
            session_records >= self.limits.max_session_records
            or session_bytes + record_bytes > self.limits.max_session_bytes
            or total_records >= self.limits.max_total_records
            or total_bytes + record_bytes > self.limits.max_total_bytes
        ):
            raise EpochConflict

    async def _insert(
        self,
        connection: AsyncConnection,
        session: Session,
        epoch: Epoch,
        values: Mapping[str, object],
    ) -> Epoch:
        latest_generation = await connection.scalar(
            select(EPOCHS.c.process_generation)
            .where(EPOCHS.c.session_key == session.key, EPOCHS.c.lifecycle == "active")
            .order_by(EPOCHS.c.updated_at.desc())
            .limit(1)
        )
        if latest_generation is not None and latest_generation != self.generation:
            raise EpochConflict
        await self._assert_capacity(connection, session.key, values)
        try:
            await connection.execute(insert(EPOCHS).values(**values))
        except IntegrityError as error:
            raise EpochConflict from error
        return epoch

    @staticmethod
    async def _usage(connection: AsyncConnection, session_key: str) -> tuple[int, int, int, int]:
        record_bytes = _record_bytes_expression(connection)
        session = EPOCHS.c.session_key == session_key
        statement = select(
            func.coalesce(func.sum(case((session, 1), else_=0)), 0),
            func.coalesce(func.sum(case((session, record_bytes), else_=0)), 0),
            func.count(),
            func.coalesce(func.sum(record_bytes), 0),
        ).select_from(EPOCHS)
        session_records, session_bytes, total_records, total_bytes = (
            await connection.execute(statement.with_for_update())
        ).one()
        return int(session_records), int(session_bytes), int(total_records), int(total_bytes)

    async def close(
        self, session: Session, handle: str, version: int, lifecycle: Literal["closed", "invalidated"]
    ) -> None:
        self._check_generation(session)
        columns = EPOCHS.c
        now = int(self.clock())
        async with self.database.transaction() as connection:
            result = await connection.execute(
                update(EPOCHS)
                .where(
                    columns.active_key == session.key,
                    columns.handle == handle,
                    columns.version == version,
                    (columns.expires_at > now) | (columns.execution_state == "unknown"),
                    columns.owner.is_(None),
                    columns.process_generation == self.generation,
                )
                .values(active_key=None, lifecycle=lifecycle, expires_at=now, updated_at=now)
            )
            if result.rowcount != 1:
                raise EpochConflict

    async def compaction_source(self, session: Session, handle: str) -> tuple[int, int, str, int]:
        """Pin a quiescent source without taking ownership during summarization."""
        self._check_generation(session)
        c = EPOCHS.c
        async with self.database.transaction() as connection:
            row = (
                await connection.execute(
                    select(c.version, c.snapshot_revision, c.compatibility, c.expires_at).where(
                        c.active_key == session.key,
                        c.handle == handle,
                        c.process_generation == self.generation,
                        c.expires_at > int(self.clock()),
                        c.owner.is_(None),
                        c.execution_state.in_(("idle", "completed", "failed")),
                    )
                )
            ).one_or_none()
            if row is None:
                raise EpochConflict
            return row.version, row.snapshot_revision, row.compatibility, row.expires_at

    async def transition(
        self,
        session: Session,
        predecessor_handle: str,
        expected_version: int,
        transition_id: str,
        spec: EpochSpec,
        *,
        expected_revision: int | None = None,
    ) -> Epoch:
        async with self.database.transaction() as connection:
            epoch, _ = await self.transition_in_transaction(
                connection,
                session,
                predecessor_handle,
                expected_version,
                transition_id,
                spec,
                expected_revision=expected_revision,
            )
            return epoch

    async def transition_in_transaction(
        self,
        connection: AsyncConnection,
        session: Session,
        predecessor_handle: str,
        expected_version: int,
        transition_id: str,
        spec: EpochSpec,
        *,
        expected_revision: int | None = None,
    ) -> tuple[Epoch, bool]:
        """Return (successor, created) inside the caller's transaction.

        Migrate replay state only when created is true. Let failures propagate
        out of the transaction so the predecessor and replay state roll back together.
        """
        if not connection.in_transaction():
            raise EpochConflict
        self._check_generation(session)
        await self._lock_admission(connection)
        columns = EPOCHS.c
        now = int(self.clock())
        request = json.dumps([predecessor_handle, expected_version, spec.model_dump()], sort_keys=True)
        if expected_revision is not None:
            request = json.dumps([request, expected_revision])
        request_hash = sha256(request.encode()).hexdigest()
        epoch, values = self._build_insert(session, spec, now, expected_version + 1, transition_id, request_hash)
        result = await connection.execute(
            update(EPOCHS)
            .where(
                columns.active_key == session.key,
                columns.handle == predecessor_handle,
                *(() if expected_revision is None else (columns.snapshot_revision == expected_revision,)),
                columns.version == expected_version,
                columns.expires_at > now,
                columns.owner.is_(None),
                columns.execution_state != "unknown",
                columns.process_generation == self.generation,
                columns.last_transition_id.is_(None) | (columns.last_transition_id != transition_id),
            )
            .values(active_key=None, lifecycle="closed", updated_at=now, expires_at=now)
        )
        if result.rowcount != 1:
            return await self._result(connection, session, transition_id, request_hash), False
        if spec.expires_at <= now:
            raise EpochConflict
        successor = await self._insert(connection, session, epoch, values)
        return successor, True

    async def transition_result(self, session: Session, transition_id: str) -> Epoch:
        self._check_generation(session)
        async with self.database.transaction() as connection:
            return await self._result(connection, session, transition_id)

    @staticmethod
    async def _result(
        connection: AsyncConnection, session: Session, transition_id: str, request_hash: str | None = None
    ) -> Epoch:
        columns = EPOCHS.c
        statement = select(columns.handle, columns.result_version, columns.compatibility, columns.request_hash).where(
            columns.session_key == session.key, columns.last_transition_id == transition_id
        )
        if request_hash is not None:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).one_or_none()
        if row is None or (request_hash is not None and row.request_hash != request_hash):
            raise EpochConflict
        return Epoch(row.handle, row.result_version, "idle", row.compatibility)

    @asynccontextmanager
    async def periodic_cleanup(
        self, *, metrics: ServerMetrics | None = None, idle_seconds: float = 60, backlog_seconds: float = 1
    ) -> AsyncIterator[None]:
        async def sweep() -> None:
            delay = idle_seconds
            while True:
                await asyncio.sleep(delay)
                try:
                    removed = await self.cleanup()
                except (SQLAlchemyError, PersistenceError, OSError):
                    removed = None
                if metrics is not None:
                    metrics.observe_epoch_reclaim(removed)
                if removed != 0:
                    log_safely(
                        logger,
                        logging.WARNING if removed is None else logging.INFO,
                        "Gateway Epoch reclaim sweep finished",
                        extra={
                            "event": "gateway_epoch.reclaim.completed",
                            "operation": "gateway_epoch.reclaim",
                            "unit": "background",
                            "outcome": "failure" if removed is None else "success",
                            "result_count": removed,
                        },
                    )
                delay = backlog_seconds if removed == CLEANUP_LIMIT else idle_seconds

        task = asyncio.create_task(sweep(), name="powercontext-epoch-cleanup")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def cleanup(self, limit: int = CLEANUP_LIMIT) -> int:
        columns = EPOCHS.c
        limit = min(max(limit, 0), CLEANUP_LIMIT)
        now = int(self.clock())
        cutoff = now - RECOVERY_SECONDS
        eligible = (columns.owner.is_(None), columns.expires_at <= cutoff, columns.updated_at <= cutoff)
        async with self.database.transaction() as connection:
            handles = await connection.scalars(
                select(columns.handle).where(*eligible).order_by(columns.expires_at).limit(limit)
            )
            expired = handles.all()
            removed = await cleanup_tools(connection, now, limit - len(expired)) if len(expired) < limit else 0
            if not expired:
                return removed
            batch = columns.handle.in_(expired)
            await connection.execute(
                update(EPOCHS)
                .where(batch, *eligible, columns.lifecycle == "active")
                .values(lifecycle="expired", active_key=None)
            )
            result = await connection.execute(delete(EPOCHS).where(batch, *eligible, columns.lifecycle != "active"))
            return removed + result.rowcount

    async def resolve(
        self, session: Session, *, handle: str | None = None, establishment_reference: str | None = None
    ) -> Epoch:
        self._check_generation(session)
        columns = EPOCHS.c
        statement = select(columns.handle, columns.version, columns.execution_state, columns.compatibility).where(
            columns.active_key == session.key,
            (columns.expires_at > int(self.clock())) | (columns.execution_state == "unknown"),
        )
        if handle is not None:
            statement = statement.where(columns.handle == handle)
        if establishment_reference is not None:
            statement = statement.where(columns.establishment_reference == establishment_reference)
        async with self.database.transaction() as connection:
            row = (await connection.execute(statement)).one_or_none()
            if row is None:
                raise EpochConflict
            return Epoch(*row)

    async def acquire(self, session: Session, handle: str, expected_version: int, owner: str) -> Execution:
        self._check_generation(session)
        columns = EPOCHS.c
        now = int(self.clock())
        execution = Execution(
            handle=handle, version=expected_version + 1, process_generation=self.generation, owner=owner
        )
        async with self.database.transaction() as connection:
            result = await connection.execute(
                update(EPOCHS)
                .where(
                    columns.active_key == session.key,
                    columns.handle == handle,
                    columns.version == expected_version,
                    columns.expires_at > now,
                    columns.owner.is_(None),
                    columns.execution_state.in_(("idle", "completed", "failed")),
                    columns.process_generation == self.generation,
                )
                .values(**execution.model_dump(), execution_state="preparing", updated_at=now)
            )
            if result.rowcount != 1:
                raise EpochConflict
        return execution

    async def assert_active(self, connection: AsyncConnection, session: Session, handle: str) -> int:
        """Return the snapshot revision for the active Epoch of this session."""
        self._check_generation(session)
        columns = EPOCHS.c
        revision = await connection.scalar(
            select(columns.snapshot_revision).where(
                columns.handle == handle,
                columns.active_key == session.key,
                columns.process_generation == self.generation,
                columns.expires_at > int(self.clock()),
            )
        )
        if revision is None:
            raise EpochConflict
        return revision

    def _execution_conditions(self, session: Session, execution: Execution, step: Step) -> list[ColumnElement[bool]]:
        self._check_generation(session)
        if execution.process_generation != self.generation:
            raise EpochConflict
        columns = EPOCHS.c
        return [
            columns.active_key == session.key,
            columns.lifecycle == "active",
            columns.handle == execution.handle,
            columns.version == execution.version,
            columns.process_generation == execution.process_generation,
            columns.owner == execution.owner,
            columns.execution_state.in_(_FROM[step]),
        ]

    async def assert_execution(self, connection: AsyncConnection, session: Session, execution: Execution) -> None:
        """Lock the preparing owner through the caller's Recall and progress writes.

        Use the same primary database transaction for all writes. SQLite needs
        a write to acquire the lock. Check expiry after any lock wait.
        """
        await self._lock_epoch(connection, self._execution_conditions(session, execution, "preparing"))

    async def lock_active(
        self, connection: AsyncConnection, session: Session, handle: str, *, completing_tool: bool = False
    ) -> None:
        self._check_generation(session)
        columns = EPOCHS.c
        await self._lock_epoch(
            connection,
            [
                columns.handle == handle,
                (columns.session_key if completing_tool else columns.active_key) == session.key,
                columns.process_generation == self.generation,
            ],
            require_live=not completing_tool,
        )

    async def _lock_epoch(
        self, connection: AsyncConnection, conditions: list[ColumnElement[bool]], *, require_live: bool = True
    ) -> None:
        if not connection.in_transaction():
            raise EpochConflict
        columns = EPOCHS.c
        if connection.dialect.name == "sqlite":
            statement = update(EPOCHS).where(*conditions).values(version=columns.version).returning(columns.expires_at)
        else:
            statement = select(columns.expires_at).where(*conditions).with_for_update()
        expires_at = await connection.scalar(statement)
        if expires_at is None or (require_live and expires_at <= int(self.clock())):
            raise EpochConflict

    async def advance(self, session: Session, execution: Execution, step: Step) -> None:
        conditions = self._execution_conditions(session, execution, step)
        columns = EPOCHS.c
        terminal = step in {"completed", "failed", "unknown"}
        async with self.database.transaction() as connection:
            if connection.dialect.name == "sqlite":
                lock = update(EPOCHS).where(*conditions).values(version=columns.version).returning(columns.expires_at)
            else:
                lock = select(columns.expires_at).where(*conditions).with_for_update()
            expires_at = await connection.scalar(lock)
            if expires_at is None:
                raise EpochConflict
            now = int(self.clock())
            if not terminal and expires_at <= now:
                raise EpochConflict
            if step in {"preparing", "before_release"}:
                return
            result = await connection.execute(
                update(EPOCHS)
                .where(*conditions)
                .values(execution_state=step, updated_at=now, owner=None if terminal else execution.owner)
            )
            if result.rowcount != 1:
                raise EpochConflict
