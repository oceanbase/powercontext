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

"""Durable Dream idempotency, keyset paging and Supervisor-owned execution attempts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import Text, and_, cast, func, insert, or_, select, update
from sqlalchemy.dialects.mysql import CHAR
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.dream.bindings import FAMILY_DREAM_BINDINGS, binding_for_request, operations_for_binding
from powercontext.builtin.dream.models import (
    CreateDreamRunRequest,
    DreamError,
    DreamRecord,
    DreamRun,
    DreamRunPage,
    ListDreamRunsRequest,
)
from powercontext.builtin.evidence.models import content_digest
from powercontext.builtin.persistence.codec import dump_model, load_model, stored_bytes
from powercontext.builtin.persistence.tables import DREAM_RUNS_TABLE as RUNS


def ticks(value: datetime) -> int:
    return int(value.timestamp() * 1_000_000)


async def database_now(connection: AsyncConnection) -> datetime:
    if connection.dialect.name == "mysql":
        value = await connection.scalar(select(func.utc_timestamp(6)))
    else:
        value = await connection.scalar(select(func.strftime("%Y-%m-%dT%H:%M:%f", "now")))
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=UTC)


def _payload(record: DreamRecord) -> bytes:
    return dump_model(record, kind="dream", name="record")


def _decode(value: object) -> DreamRecord:
    return load_model(DreamRecord, stored_bytes(value, column="dream"), kind="dream", name="record")


class DreamRepository:
    async def find_request(
        self,
        connection: AsyncConnection,
        scope_id: str,
        principal_id: str,
        request: CreateDreamRunRequest,
        *,
        current: bool = False,
    ) -> DreamRecord | None:
        statement = select(RUNS.c.payload, RUNS.c.request_digest).where(
            RUNS.c.scope_id == scope_id,
            RUNS.c.principal_key == content_digest(principal_id.encode())[7:],
            RUNS.c.idempotency_key == request.idempotency_key,
        )
        if current:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).one_or_none()
        if row is None:
            return None
        record = _decode(row.payload)
        # A historical run keeps only the digest of the request it accepted.
        accepted_digest = row.request_digest if record.request is None else record.request.digest()
        if accepted_digest != request.digest():
            raise DreamError("idempotency_conflict")
        return record

    async def create(self, connection: AsyncConnection, record: DreamRecord) -> DreamRecord:
        run = record.run
        if record.request is None:
            raise DreamError("dream_request_unavailable")
        # Admission already holds the Scope write lock and rechecks the durable key.
        # A plain insert avoids driver-dependent nested transaction semantics.
        await connection.execute(
            insert(RUNS).values(
                scope_id=run.scope_id,
                run_id=run.run_id,
                principal_key=content_digest(record.principal_id.encode())[7:],
                idempotency_key=record.request.idempotency_key,
                request_digest=record.request.digest(),
                proposal_fingerprint=record.proposal_fingerprint,
                operation=run.operation,
                status=run.status,
                accepted_at=ticks(run.accepted_at),
                generation=0,
                request_generation=record.request_generation,
                payload=_payload(record),
            )
        )
        return record

    async def matching_proposals(self, connection: AsyncConnection, record: DreamRecord) -> tuple[DreamRecord, ...]:
        """Read earlier results for this principal without transferring ownership."""
        if record.proposal_fingerprint is None:
            return ()
        rows = await connection.scalars(
            select(RUNS.c.payload)
            .where(
                RUNS.c.scope_id == record.run.scope_id,
                RUNS.c.principal_key == content_digest(record.principal_id.encode())[7:],
                RUNS.c.proposal_fingerprint == record.proposal_fingerprint,
                RUNS.c.status == "succeeded",
                RUNS.c.run_id != record.run.run_id,
            )
            .order_by(RUNS.c.accepted_at.desc(), RUNS.c.run_id.desc())
        )
        return tuple(_decode(row) for row in rows)

    async def get(
        self,
        connection: AsyncConnection,
        scope_id: str,
        run_id: str,
        *,
        current: bool = False,
    ) -> DreamRecord:
        statement = select(RUNS.c.payload).where(
            RUNS.c.scope_id == scope_id,
            RUNS.c.run_id == run_id,
        )
        if current:
            statement = statement.with_for_update()
        value = await connection.scalar(statement)
        if value is None:
            raise DreamError("dream_not_found")
        return _decode(value)

    async def list(
        self,
        connection: AsyncConnection,
        scope_id: str,
        request: ListDreamRunsRequest,
    ) -> DreamRunPage:
        statement = select(RUNS.c.payload).where(RUNS.c.scope_id == scope_id)
        if request.status is not None:
            statement = statement.where(RUNS.c.status == request.status)
        if request.operation is not None:
            statement = statement.where(RUNS.c.operation == request.operation)
        if request.cursor is not None:
            stamp, run_id = _parse_cursor(request.cursor)
            statement = statement.where(
                or_(
                    RUNS.c.accepted_at < stamp,
                    and_(RUNS.c.accepted_at == stamp, RUNS.c.run_id < run_id),
                )
            )
        rows = (
            await connection.scalars(
                statement.order_by(
                    RUNS.c.accepted_at.desc(),
                    RUNS.c.run_id.desc(),
                ).limit(request.limit + 1)
            )
        ).all()
        runs = tuple(_decode(row).run for row in rows[: request.limit])
        cursor = None
        if len(rows) > request.limit and runs:
            cursor = f"{ticks(runs[-1].accepted_at)}:{runs[-1].run_id}"
        return DreamRunPage(runs=runs, next_cursor=cursor)

    async def pending_count(self, connection: AsyncConnection, scope_id: str) -> int:
        value = await connection.scalar(
            select(func.count())
            .select_from(RUNS)
            .where(
                RUNS.c.scope_id == scope_id,
                RUNS.c.status.in_(("queued", "running")),
            )
        )
        return int(value or 0)

    async def has_pending(
        self,
        connection: AsyncConnection,
        scope_id: str,
        binding: str,
        *,
        through_generation: int | None = None,
    ) -> bool:
        operations = operations_for_binding(binding)
        if not operations:
            return False
        matching = RUNS.c.operation.in_(tuple(op for op in operations if op != "revise_tags"))
        tag_families = tuple(family for family, owner in FAMILY_DREAM_BINDINGS.items() if owner == binding)
        if tag_families:
            # Only Tag requests use a dynamic Family. Project that field without loading the request.
            mysql = connection.dialect.name == "mysql"
            encoding = CHAR(charset="utf8mb4") if mysql else Text()
            family = func.json_extract(cast(RUNS.c.payload, encoding), "$.request.tag_target.target.family")
            if mysql:
                family = func.json_unquote(family)
            matching = or_(matching, and_(RUNS.c.operation == "revise_tags", family.in_(tag_families)))
        statement = select(RUNS.c.run_id).where(
            RUNS.c.scope_id == scope_id,
            RUNS.c.operation.in_(operations),
            RUNS.c.status.in_(("queued", "running")),
            matching,
        )
        if through_generation is not None:
            statement = statement.where(RUNS.c.request_generation <= through_generation)
        return await connection.scalar(statement.limit(1)) is not None

    async def pending_for_binding(
        self,
        connection: AsyncConnection,
        scope_id: str,
        operation: str | tuple[str, ...],
        *,
        through_generation: int | None = None,
        binding: str | None = None,
    ) -> tuple[DreamRecord, ...]:
        operations = (operation,) if isinstance(operation, str) else operation
        if not operations:
            return ()
        statement = select(RUNS.c.payload).where(
            RUNS.c.scope_id == scope_id,
            RUNS.c.operation.in_(operations),
            RUNS.c.status.in_(("queued", "running")),
        )
        if through_generation is not None:
            statement = statement.where(RUNS.c.request_generation <= through_generation)
        # A Tag operation can belong to any existing Family binding. Pending
        # admission is bounded per Scope; filter the exact owner before claiming.
        rows = await connection.scalars(statement.order_by(RUNS.c.accepted_at, RUNS.c.run_id))
        pending: list[DreamRecord] = []
        for payload in rows:
            record = _decode(payload)
            if record.request is None:
                raise DreamError("dream_request_unavailable")
            if binding is None or binding_for_request(record.request) == binding:
                pending.append(record)
        return tuple(pending)

    async def next_pending(
        self,
        connection: AsyncConnection,
        scope_id: str,
        operation: str | tuple[str, ...],
        *,
        through_generation: int | None = None,
        binding: str | None = None,
    ) -> DreamRecord | None:
        pending = await self.pending_for_binding(
            connection,
            scope_id,
            operation,
            through_generation=through_generation,
            binding=binding,
        )
        return pending[0] if pending else None

    async def fail_pending(
        self,
        connection: AsyncConnection,
        record: DreamRecord,
        *,
        error: str,
        completed_at: datetime,
    ) -> DreamRecord:
        failed = record.model_copy(
            update={
                "run": record.run.model_copy(update={"status": "failed", "error": error, "completed_at": completed_at}),
                "generation": record.generation + 1,
            }
        )
        await self._store(connection, failed)
        return failed

    async def claim(
        self,
        connection: AsyncConnection,
        record: DreamRecord,
        *,
        model_config_id: str | None,
    ) -> DreamRecord:
        """Start an attempt inside the caller's fenced Scope invocation."""

        now = await database_now(connection)
        deadline = record.deadline_at or now + timedelta(seconds=record.run.budget.timeout_seconds)
        run = record.run.model_copy(
            update={
                "status": "running",
                "started_at": record.run.started_at or now,
                "model_config_id": record.run.model_config_id or model_config_id,
            }
        )
        if now >= deadline or run.attempt_count >= run.budget.max_model_calls:
            run = run.model_copy(update={"status": "failed", "error": "budget_exceeded", "completed_at": now})
        else:
            run = run.model_copy(update={"attempt_count": run.attempt_count + 1})
        claimed = record.model_copy(
            update={
                "run": run,
                "generation": record.generation + 1,
                "deadline_at": deadline,
            }
        )
        await self._store(connection, claimed)
        return claimed

    async def lock_owned(self, connection: AsyncConnection, record: DreamRecord) -> None:
        """Protect one attempt; the enclosing transaction must also fence its Supervisor."""

        result = await connection.execute(
            update(RUNS)
            .where(
                RUNS.c.scope_id == record.run.scope_id,
                RUNS.c.run_id == record.run.run_id,
                RUNS.c.status == "running",
                RUNS.c.generation == record.generation,
            )
            .values(generation=RUNS.c.generation)
        )
        if result.rowcount != 1:
            raise DreamError("attempt_conflict")

    async def checkpoint(self, connection: AsyncConnection, record: DreamRecord) -> None:
        await self.lock_owned(connection, record)
        await self._store(connection, record)

    async def finish(self, connection: AsyncConnection, record: DreamRecord, run: DreamRun) -> None:
        await self.lock_owned(connection, record)
        await self._store(connection, record.model_copy(update={"run": run}))

    async def _store(self, connection: AsyncConnection, record: DreamRecord) -> None:
        await connection.execute(
            update(RUNS)
            .where(
                RUNS.c.scope_id == record.run.scope_id,
                RUNS.c.run_id == record.run.run_id,
            )
            .values(
                status=record.run.status,
                generation=record.generation,
                request_generation=record.request_generation,
                proposal_fingerprint=record.proposal_fingerprint,
                payload=_payload(record),
            )
        )


def _parse_cursor(cursor: str) -> tuple[int, str]:
    try:
        stamp, run_id = cursor.split(":", 1)
        value = int(stamp)
    except ValueError as error:
        raise DreamError("invalid_cursor") from error
    if value < 0 or not run_id or len(run_id) > 64:
        raise DreamError("invalid_cursor")
    return value, run_id
