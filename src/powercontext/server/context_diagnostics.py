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

"""Server-owned persistence and retention for Runtime prepare diagnostics."""

from __future__ import annotations

import asyncio
import errno
import heapq
import logging
import os
import sqlite3
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.types import LargeBinary

from powercontext._logging import log_safely
from powercontext.builtin.persistence.context_prepare_diagnostics import ContextPrepareDiagnosticsRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.sqlite.profile import sqlite_effective_target
from powercontext.builtin.persistence.tables import CONTEXT_PREPARE_DIAGNOSTICS_TABLE
from powercontext.builtin.runtime.application import BuiltinRuntime
from powercontext.server.context import current_principal, current_request_id
from powercontext.server.settings import DiagnosticsConfig

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 1000
_REFILL_PAGE_SIZE = 128
# Keep one DELETE below SQLite's conservative 999-variable default as well as
# larger MySQL/OceanBase limits; a cleanup chunk may be configured up to 100k.
_DELETE_PARAMETER_BATCH = 900


@dataclass(frozen=True, slots=True)
class DiagnosticsRetentionPolicy:
    retention_days: int | None = None
    max_records: int | None = None
    max_bytes: int | None = None

    @classmethod
    def from_config(cls, config: DiagnosticsConfig) -> DiagnosticsRetentionPolicy:
        return cls(
            retention_days=config.retention_days,
            max_records=config.max_records,
            max_bytes=config.max_bytes,
        )


@dataclass(frozen=True, slots=True)
class DiagnosticsSweep:
    deleted_rows: int = 0
    deleted_bytes: int = 0
    remaining_rows: int = 0


def _payload_bytes():
    table = CONTEXT_PREPARE_DIAGNOSTICS_TABLE
    # CAST to a binary type so SQLite's length() counts UTF-8 bytes rather than characters.
    # MySQL/OceanBase already count bytes for LENGTH(), so one expression stays consistent.
    return sum(
        func.coalesce(func.length(func.cast(table.c[name], LargeBinary)), 0)
        for name in ("receipt_payload", "diagnostics_payload", "prepared_content", "query_text")
    )


_SWEEP_LOCKS: dict[str, threading.Lock] = {}
_SWEEP_LOCKS_GUARD = threading.Lock()


def _sqlite_lock_path(url) -> Path | None:
    """Return the effective SQLite filename, or None for non-file databases."""

    filename, _, kind = sqlite_effective_target(url)
    if kind != "persistent":
        return None
    return Path(filename).resolve()


def _sqlite_memory_identity(url) -> str | None:
    """Identify a shared-memory URI; private :memory: uses the wrapper identity."""

    filename, uri_mode, kind = sqlite_effective_target(url)
    if kind != "memory" or not uri_mode:
        return None
    if filename in {"", ":memory:"}:
        return ":memory:"
    # Effective URI filenames normalize file:/name, file:///name and
    # file://localhost/name to the same path; resolve relative names too.
    return str(Path(filename).resolve())


def _process_sweep_lock(key: str) -> threading.Lock:
    with _SWEEP_LOCKS_GUARD:
        return _SWEEP_LOCKS.setdefault(key, threading.Lock())


def _open_sqlite_lock_file(path: str):
    handle = open(path, "a+b")  # noqa: SIM115 - held open while the sweep lock is held
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    return handle


def _try_lock_sqlite_file(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        # Only "held by another process" is contention. ENOLCK/ENOTSUP must
        # reach the sanitized failure handler instead of spinning forever.
        if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or getattr(error, "winerror", None) in {32, 33}:
            return False
        raise
    return True


def _release_sqlite_file_lock(handle) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


class DiagnosticsSweepCapacityError(RuntimeError):
    """The database pool cannot hold the serialization lock and a work connection."""


def _require_sweep_pool_capacity(database: AsyncDatabase) -> None:
    pool = database.engine.pool
    size = getattr(pool, "size", None)
    overflow = getattr(pool, "_max_overflow", None)
    if callable(size) and isinstance(overflow, int) and overflow >= 0 and size() + overflow < 2:
        raise DiagnosticsSweepCapacityError(  # noqa: TRY003
            "prepare diagnostics cleanup requires at least two database pool connections "
            "(pool_size + max_overflow >= 2)"
        )


@asynccontextmanager
async def _sweep_serialization(  # noqa: C901
    database: AsyncDatabase,
    *,
    preview: bool = False,
) -> AsyncIterator[None]:
    """Keep one sweep budget active per database across processes."""

    if preview:
        # A dry run is read-only and must work in a read-only directory without
        # creating the SQLite lock sidecar or holding a second pool connection.
        yield
        return
    dialect = database.engine.dialect.name
    if dialect == "sqlite":
        database_path = _sqlite_lock_path(database.engine.url)
        if database_path is None:
            memory_identity = _sqlite_memory_identity(database.engine.url)
            lock = _process_sweep_lock(
                f"memory:{memory_identity}" if memory_identity is not None else f"memory:{id(database)}"
            )
            while not lock.acquire(blocking=False):  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            try:
                yield
            finally:
                lock.release()
            return
        lock_path = str(database_path.with_name(database_path.name + ".prepare-diagnostics.lock"))
        handle = _open_sqlite_lock_file(lock_path)
        acquired = False
        try:
            # Non-blocking attempts in this task make cancellation unable to
            # leave a background thread holding the lock without its owner.
            while not acquired:
                acquired = _try_lock_sqlite_file(handle)
                if not acquired:
                    await asyncio.sleep(0.05)
            yield
        finally:
            if acquired:
                _release_sqlite_file_lock(handle)
            else:
                handle.close()
        return
    if dialect in {"mysql", "oceanbase"}:
        _require_sweep_pool_capacity(database)
        # Lock a schema-revision row as a portable mutex; OceanBase GET_LOCK
        # can allow two sessions to acquire the same fresh lock name. The row
        # lock is released automatically when this transaction closes.
        async with database.engine.connect() as connection, connection.begin():
            if connection.dialect.name == "mysql":
                # MySQL's begin hook is a no-op; start the native transaction
                # explicitly so autocommit=true still holds the row lock.
                await connection.exec_driver_sql("START TRANSACTION")
            locked = await connection.execute(
                text("SELECT version_num FROM pc_schema_revision ORDER BY version_num LIMIT 1 FOR UPDATE")
            )
            if locked.first() is None:
                raise RuntimeError("prepare diagnostics sweep lock row is missing")  # noqa: TRY003
            yield
        return
    # Unknown dialects fall back to process serialization.
    lock = _process_sweep_lock(f"dialect:{dialect}:{id(database)}")
    while not lock.acquire(blocking=False):  # noqa: ASYNC110
        await asyncio.sleep(0.05)
    try:
        yield
    finally:
        lock.release()


class _ScopeStream:
    """One Scope's keyset cursor over (finished_at, record_id)."""

    def __init__(self, scope_id: str) -> None:
        self.scope_id = scope_id
        self.cursor: tuple[datetime, str] | None = None
        self.rows: list[Any] = []
        self.exhausted = False


class PrepareDiagnosticsRetention:
    """Age, row and byte bounds for the server-wide prepare diagnostic store.

    Cleanup walks each Scope with the existing (scope_id, finished_at, record_id)
    index and merges the per-Scope streams by (finished_at, record_id), so a
    global oldest-first delete never needs an unindexed sort over the whole table.
    """

    def __init__(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")  # noqa: TRY003
        self._chunk_size = chunk_size

    async def sweep(
        self,
        database: AsyncDatabase,
        policy: DiagnosticsRetentionPolicy,
        *,
        dry_run: bool = False,
        max_chunks: int | None = None,
    ) -> DiagnosticsSweep:
        async with _sweep_serialization(database, preview=dry_run):
            return await self._sweep(database, policy, dry_run=dry_run, max_chunks=max_chunks)

    async def _sweep(
        self,
        database: AsyncDatabase,
        policy: DiagnosticsRetentionPolicy,
        *,
        dry_run: bool = False,
        max_chunks: int | None = None,
    ) -> DiagnosticsSweep:
        table = CONTEXT_PREPARE_DIAGNOSTICS_TABLE
        size = _payload_bytes()
        state = _SweepState()
        initial_rows = await self._count(database, table)
        initial_bytes = await self._total_bytes(database, size)
        scopes = await self._scopes(database)
        cutoff = None if policy.retention_days is None else datetime.now(UTC) - timedelta(days=policy.retention_days)

        if cutoff is not None:
            await self._delete_oldest(
                database,
                table,
                size,
                [_ScopeStream(scope_id) for scope_id in scopes],
                extra=table.c.finished_at < cutoff,
                initial_rows=initial_rows,
                initial_bytes=initial_bytes,
                row_limit=None,
                byte_limit=None,
                state=state,
                dry_run=dry_run,
                max_chunks=max_chunks,
            )

        if policy.max_records is not None:
            await self._delete_oldest(
                database,
                table,
                size,
                [_ScopeStream(scope_id) for scope_id in scopes],
                initial_rows=initial_rows,
                initial_bytes=initial_bytes,
                row_limit=policy.max_records,
                byte_limit=None,
                state=state,
                dry_run=dry_run,
                max_chunks=max_chunks,
            )

        if policy.max_bytes is not None:
            await self._delete_oldest(
                database,
                table,
                size,
                [_ScopeStream(scope_id) for scope_id in scopes],
                initial_rows=initial_rows,
                initial_bytes=initial_bytes,
                row_limit=None,
                byte_limit=policy.max_bytes,
                state=state,
                dry_run=dry_run,
                max_chunks=max_chunks,
            )

        remaining = max(0, initial_rows - state.deleted_rows) if dry_run else await self._count(database, table)
        return DiagnosticsSweep(
            deleted_rows=state.deleted_rows,
            deleted_bytes=state.deleted_bytes,
            remaining_rows=remaining,
        )

    async def _scopes(self, database: AsyncDatabase) -> list[str]:
        table = CONTEXT_PREPARE_DIAGNOSTICS_TABLE
        async with database.transaction() as connection:
            return list((await connection.execute(select(table.c.scope_id).distinct())).scalars())

    async def _count(self, database: AsyncDatabase, table) -> int:
        async with database.transaction() as connection:
            return int((await connection.execute(select(func.count()).select_from(table))).scalar_one())

    async def _total_bytes(self, database: AsyncDatabase, size) -> int:
        async with database.transaction() as connection:
            return int((await connection.execute(select(func.coalesce(func.sum(size), 0)))).scalar_one())

    async def _delete_oldest(
        self,
        database: AsyncDatabase,
        table,
        size,
        streams: list[_ScopeStream],
        *,
        extra=None,
        initial_rows: int,
        initial_bytes: int,
        row_limit: int | None,
        byte_limit: int | None,
        state: _SweepState,
        dry_run: bool,
        max_chunks: int | None,
    ) -> None:
        while max_chunks is None or state.chunks < max_chunks:
            async with database.transaction() as connection:
                if row_limit is not None:
                    # One sweep holds the serialization lock; new appends may
                    # arrive but cannot reduce the budget. Compute totals once
                    # and decrement by the rows this sweep actually deletes.
                    current = initial_rows - state.deleted_rows
                    excess = max(0, current - row_limit)
                    if excess == 0:
                        break
                    batch_limit = min(self._chunk_size, excess)
                    byte_excess = None
                elif byte_limit is not None:
                    current = initial_bytes - state.deleted_bytes
                    byte_excess = max(0, current - byte_limit)
                    if byte_excess == 0:
                        break
                    batch_limit = self._chunk_size
                else:
                    batch_limit = self._chunk_size
                    byte_excess = None

                selected = await self._take(
                    connection,
                    table,
                    size,
                    streams,
                    extra=extra,
                    limit=batch_limit,
                    byte_target=byte_excess,
                    after=state.boundary if dry_run else None,
                )
                if not selected:
                    break
                selected_bytes = sum(int(row.payload_bytes or 0) for row in selected)
                if dry_run:
                    deleted = len(selected)
                    deleted_bytes = selected_bytes
                else:
                    deleted, deleted_bytes = await self._delete_rows(connection, table, selected)
                    if deleted == 0:
                        # Another sweep removed the rows we selected; do not turn
                        # its progress into a second deletion budget.
                        break
                state.deleted_rows += deleted
                state.deleted_bytes += deleted_bytes
                state.update_boundary(selected)
                state.chunks += 1
                if not dry_run and deleted < len(selected):
                    # A concurrent sweep removed part of this batch. Stop here;
                    # the next sweep recomputes the remaining budget.
                    break

    async def _delete_rows(
        self,
        connection: AsyncConnection,
        table,
        selected: list[Any],
    ) -> tuple[int, int]:
        if connection.dialect.name == "sqlite" and sqlite3.sqlite_version_info >= (3, 35, 0):
            # RETURNING identifies exactly which selected rows this transaction
            # removed when an overlapping sweep already took part of the batch.
            by_id = {row.record_id: int(row.payload_bytes or 0) for row in selected}
            deleted = 0
            deleted_bytes = 0
            record_ids = list(by_id)
            for start in range(0, len(record_ids), _DELETE_PARAMETER_BATCH):
                ids = record_ids[start : start + _DELETE_PARAMETER_BATCH]
                result = await connection.execute(
                    delete(table).where(table.c.record_id.in_(ids)).returning(table.c.record_id)
                )
                removed = [str(row[0]) for row in result]
                deleted += len(removed)
                deleted_bytes += sum(by_id[record_id] for record_id in removed)
            return deleted, deleted_bytes

        by_id = {row.record_id: int(row.payload_bytes or 0) for row in selected}
        deleted = 0
        deleted_bytes = 0
        record_ids = list(by_id)
        for start in range(0, len(record_ids), _DELETE_PARAMETER_BATCH):
            ids = record_ids[start : start + _DELETE_PARAMETER_BATCH]
            present = (
                await connection.execute(select(table.c.record_id).where(table.c.record_id.in_(ids)).with_for_update())
            ).scalars()
            present_ids = [str(record_id) for record_id in present]
            if not present_ids:
                continue
            result = await connection.execute(delete(table).where(table.c.record_id.in_(present_ids)))
            removed = int(result.rowcount or 0)
            deleted += removed
            if removed == len(present_ids):
                # Locks make all present selected rows this transaction's
                # deletions; if a backend returned a partial count, do not
                # attribute another sweep's rows to this report.
                deleted_bytes += sum(by_id[record_id] for record_id in present_ids)
        return deleted, deleted_bytes

    async def _refill_stream(
        self,
        connection: AsyncConnection,
        table,
        size,
        stream: _ScopeStream,
        extra,
        after: tuple[datetime, str] | None = None,
    ) -> None:
        statement = select(
            table.c.scope_id,
            table.c.record_id,
            table.c.finished_at,
            size.label("payload_bytes"),
        ).where(table.c.scope_id == stream.scope_id)
        if extra is not None:
            statement = statement.where(extra)
        if after is not None:
            finished_at, record_id = after
            statement = statement.where(tuple_(table.c.finished_at, table.c.record_id) > (finished_at, record_id))
        if stream.cursor is not None:
            finished_at, record_id = stream.cursor
            statement = statement.where(tuple_(table.c.finished_at, table.c.record_id) > (finished_at, record_id))
        page_size = min(self._chunk_size, _REFILL_PAGE_SIZE)
        rows = list(
            (
                await connection.execute(statement.order_by(table.c.finished_at, table.c.record_id).limit(page_size))
            ).all()
        )
        stream.rows = rows
        stream.exhausted = len(rows) < page_size

    async def _refill(
        self,
        connection: AsyncConnection,
        table,
        size,
        streams: list[_ScopeStream],
        extra,
        after: tuple[datetime, str] | None = None,
    ) -> bool:
        any_rows = False
        for stream in streams:
            if stream.rows or stream.exhausted:
                any_rows = any_rows or bool(stream.rows)
                continue
            await self._refill_stream(connection, table, size, stream, extra, after)
            any_rows = any_rows or bool(stream.rows)
        return any_rows

    async def _take(
        self,
        connection: AsyncConnection,
        table,
        size,
        streams: list[_ScopeStream],
        *,
        extra,
        limit: int | None,
        byte_target: int | None,
        after: tuple[datetime, str] | None = None,
    ) -> list[Any]:
        selected: list[Any] = []
        selected_bytes = 0
        await self._refill(connection, table, size, streams, extra, after)
        # Exactly one buffered head per Scope. Pop the oldest, then refill only
        # that Scope's page; never rescan every Scope for each selected row.
        heap = [
            (stream.rows[0].finished_at, stream.rows[0].record_id, index)
            for index, stream in enumerate(streams)
            if stream.rows
        ]
        heapq.heapify(heap)
        while heap and (limit is None or len(selected) < limit):
            _, _, index = heapq.heappop(heap)
            stream = streams[index]
            row = stream.rows.pop(0)
            selected.append(row)
            selected_bytes += int(row.payload_bytes or 0)
            stream.cursor = (row.finished_at, row.record_id)
            if (limit is not None and len(selected) >= limit) or (
                byte_target is not None and selected_bytes >= byte_target
            ):
                break
            if stream.rows:
                next_row = stream.rows[0]
                heapq.heappush(heap, (next_row.finished_at, next_row.record_id, index))
            elif not stream.exhausted:
                await self._refill_stream(connection, table, size, stream, extra, after)
                if stream.rows:
                    next_row = stream.rows[0]
                    heapq.heappush(heap, (next_row.finished_at, next_row.record_id, index))
            if len(selected) % 128 == 0:
                # The SQL cursor is keyset-paged, so yielding between these
                # local heap steps cannot change the selection boundary.
                await asyncio.sleep(0)
        return selected


class _SweepState:
    def __init__(self) -> None:
        self.deleted_rows = 0
        self.deleted_bytes = 0
        self.chunks = 0
        # Dry-run planned deletions form an oldest-first prefix of the global
        # (finished_at, record_id) order. Later phases resume after this bounded
        # cursor instead of passing every planned record_id to NOT IN.
        self.boundary: tuple[datetime, str] | None = None

    def update_boundary(self, rows: list[Any]) -> None:
        for row in rows:
            key = (row.finished_at, row.record_id)
            if self.boundary is None or key > self.boundary:
                self.boundary = key


@asynccontextmanager
async def retention_monitor(database: AsyncDatabase, config: DiagnosticsConfig) -> AsyncIterator[None]:
    sweep_seconds = config.sweep_seconds
    if not config.has_bounds or sweep_seconds is None or sweep_seconds <= 0:
        yield
        return
    policy = DiagnosticsRetentionPolicy.from_config(config)
    retention = PrepareDiagnosticsRetention()

    async def run() -> None:
        try:
            report = await retention.sweep(database, policy, max_chunks=1)
            _log_sweep("startup", report)
        except Exception as error:
            log_safely(
                logger,
                logging.WARNING,
                "prepare diagnostics startup sweep failed",
                extra={"error_category": _sweep_error_category(error)},
            )
        while True:
            await asyncio.sleep(sweep_seconds)
            try:
                report = await retention.sweep(database, policy)
                _log_sweep("scheduled", report)
            except Exception as error:
                log_safely(
                    logger,
                    logging.WARNING,
                    "prepare diagnostics scheduled sweep failed",
                    extra={"error_category": _sweep_error_category(error)},
                )

    task = asyncio.create_task(run(), name="powercontext-prepare-diagnostics")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _sweep_error_category(error: Exception) -> str:
    # Keep failure records content-free: paths and driver messages are not logged.
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(error, DiagnosticsSweepCapacityError):
        return "configuration"
    if isinstance(error, PermissionError):
        return "configuration"
    return "internal"


def _log_sweep(trigger: str, report: DiagnosticsSweep) -> None:
    log_safely(
        logger,
        logging.INFO,
        "prepare diagnostics sweep",
        extra={
            "trigger": trigger,
            "deleted_rows": report.deleted_rows,
            "deleted_bytes": report.deleted_bytes,
            "remaining_rows": report.remaining_rows,
        },
    )


def diagnostic_sink(application, *, enabled: bool = True):
    if not enabled or not isinstance(application, BuiltinRuntime):
        return None
    principal = current_principal()
    request_id = current_request_id()
    from opentelemetry import trace

    span = trace.get_current_span().get_span_context()
    trace_id = format(span.trace_id, "032x") if span.is_valid else None

    async def persist(record):
        record.update(
            principal_type=None if principal is None else principal.type,
            principal_id=None if principal is None else principal.id,
            request_id=request_id,
            trace_id=trace_id,
        )
        async with application.primary_database.transaction() as connection:
            await ContextPrepareDiagnosticsRepository().append(connection, record)

    return persist
