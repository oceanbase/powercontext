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
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select

from powercontext._logging import log_safely
from powercontext.builtin.persistence.context_prepare_diagnostics import ContextPrepareDiagnosticsRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.tables import CONTEXT_PREPARE_DIAGNOSTICS_TABLE
from powercontext.builtin.runtime.application import BuiltinRuntime
from powercontext.server.context import current_principal, current_request_id
from powercontext.server.settings import DiagnosticsConfig

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 1000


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
    return sum(
        func.coalesce(func.length(table.c[name]), 0)
        for name in ("receipt_payload", "diagnostics_payload", "prepared_content", "query_text")
    )


class PrepareDiagnosticsRetention:
    """Age, row and byte bounds for the server-wide prepare diagnostic store.

    Deletes are oldest-first by the read path's (finished_at, record_id) key and
    chunked so one large backlog does not hold a long transaction.
    """

    def __init__(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")  # noqa: TRY003
        self._chunk_size = chunk_size

    async def sweep(  # noqa: C901 - one policy runner keeps age/rows/bytes ordering explicit
        self,
        database: AsyncDatabase,
        policy: DiagnosticsRetentionPolicy,
        *,
        dry_run: bool = False,
        max_chunks: int | None = None,
    ) -> DiagnosticsSweep:
        table = CONTEXT_PREPARE_DIAGNOSTICS_TABLE
        size = _payload_bytes()
        deleted_rows = 0
        deleted_bytes = 0
        chunks = 0
        cutoff = None if policy.retention_days is None else datetime.now(UTC) - timedelta(days=policy.retention_days)

        async def delete_oldest(where, remaining: int | None = None) -> int:
            nonlocal deleted_rows, deleted_bytes, chunks
            total = 0
            while max_chunks is None or chunks < max_chunks:
                limit = self._chunk_size if remaining is None else min(self._chunk_size, remaining - total)
                if limit <= 0:
                    break
                async with database.transaction() as connection:
                    rows = (
                        await connection.execute(
                            select(table.c.record_id, size.label("payload_bytes"))
                            .where(where)
                            .order_by(table.c.finished_at, table.c.record_id)
                            .limit(limit)
                        )
                    ).all()
                    if not rows:
                        break
                    if dry_run:
                        deleted_rows += len(rows)
                        deleted_bytes += sum(int(row.payload_bytes or 0) for row in rows)
                        chunks += 1
                        return total + len(rows)
                    identifiers = [row.record_id for row in rows]
                    result = await connection.execute(delete(table).where(table.c.record_id.in_(identifiers)))
                    deleted = int(result.rowcount or 0)
                    deleted_rows += deleted
                    deleted_bytes += sum(int(row.payload_bytes or 0) for row in rows[:deleted])
                    chunks += 1
                    total += deleted
                    if deleted < len(rows):
                        break
            return total

        if cutoff is not None:
            await delete_oldest(table.c.finished_at < cutoff)
        async with database.transaction() as connection:
            remaining_rows = int((await connection.execute(select(func.count()).select_from(table))).scalar_one())
            total_bytes = int((await connection.execute(select(func.coalesce(func.sum(size), 0)))).scalar_one())
        if policy.max_records is not None and remaining_rows > policy.max_records:
            await delete_oldest(table.c.record_id.is_not(None), remaining_rows - policy.max_records)
        if policy.max_bytes is not None and total_bytes > policy.max_bytes:
            # The byte bound is enforced oldest-first until the retained payload fits.
            excess = total_bytes - policy.max_bytes
            while excess > 0 and (max_chunks is None or chunks < max_chunks):
                async with database.transaction() as connection:
                    rows = (
                        await connection.execute(
                            select(table.c.record_id, size.label("payload_bytes"))
                            .order_by(table.c.finished_at, table.c.record_id)
                            .limit(self._chunk_size)
                        )
                    ).all()
                    if not rows:
                        break
                    selected = []
                    selected_bytes = 0
                    for row in rows:
                        selected.append(row.record_id)
                        selected_bytes += int(row.payload_bytes or 0)
                        if selected_bytes >= excess:
                            break
                    if dry_run:
                        deleted_rows += len(selected)
                        deleted_bytes += selected_bytes
                        chunks += 1
                        break
                    result = await connection.execute(delete(table).where(table.c.record_id.in_(selected)))
                    deleted = int(result.rowcount or 0)
                    deleted_rows += deleted
                    deleted_bytes += selected_bytes
                    excess -= selected_bytes
                    chunks += 1
                    if deleted < len(selected):
                        break
        async with database.transaction() as connection:
            remaining_rows = int((await connection.execute(select(func.count()).select_from(table))).scalar_one())
        return DiagnosticsSweep(
            deleted_rows=deleted_rows,
            deleted_bytes=deleted_bytes,
            remaining_rows=remaining_rows,
        )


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
            log_safely(logger, logging.WARNING, "prepare diagnostics startup sweep failed", exc_info=error)
        while True:
            await asyncio.sleep(sweep_seconds)
            try:
                report = await retention.sweep(database, policy)
                _log_sweep("scheduled", report)
            except Exception as error:
                log_safely(logger, logging.WARNING, "prepare diagnostics scheduled sweep failed", exc_info=error)

    task = asyncio.create_task(run(), name="powercontext-prepare-diagnostics")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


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
