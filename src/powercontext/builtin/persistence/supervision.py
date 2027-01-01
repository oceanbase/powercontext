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

"""Persistent leadership and automatic-wave scheduling state."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from pydantic import BaseModel
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.errors import (
    ArtifactProcessingLeadershipLostError,
    InvalidRepositoryArgumentError,
)
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
    ARTIFACT_PROCESSING_LEASES_TABLE,
)
from powercontext.limits import MAX_BINDING_NAME_LENGTH

GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP = "global"
ArtifactProcessingLeaseMode = Literal["single-process", "oceanbase"]


class ArtifactProcessingFence(BaseModel):
    """The exact Supervisor leadership term carried by a Worker assignment."""

    supervisor_group: str
    holder_id: str
    supervisor_generation: int
    lease_mode: ArtifactProcessingLeaseMode


class StoredArtifactProcessingLease(BaseModel):
    """One persisted Supervisor leadership term."""

    supervisor_group: str
    holder_id: str
    supervisor_generation: int
    lease_expires_at: datetime | None

    def fence(self, lease_mode: ArtifactProcessingLeaseMode) -> ArtifactProcessingFence:
        """Freeze this term into a Worker-safe fencing token."""

        return ArtifactProcessingFence(
            supervisor_group=self.supervisor_group,
            holder_id=self.holder_id,
            supervisor_generation=self.supervisor_generation,
            lease_mode=lease_mode,
        )


class StoredArtifactProcessingBindingState(BaseModel):
    """The persisted scheduling baseline for one registered binding."""

    binding_name: str
    last_auto_wave_completed_at: datetime | None = None
    last_schedule_checkpoint_at: datetime | None = None
    scan_generation: int = 0
    scan_in_progress: bool = False
    scan_upper_pending_sequence: int | None = None


class ArtifactProcessingLeaseRepository:
    """Acquire, renew, and fence scheduling terms independently of dependency recovery."""

    async def load(
        self,
        connection: AsyncConnection,
        supervisor_group: str = GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP,
        /,
        *,
        for_update: bool = False,
    ) -> StoredArtifactProcessingLease | None:
        _require_identifier("supervisor_group", supervisor_group, 64)
        family = supervisor_group.removeprefix("artifact:")
        if supervisor_group != GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP and (
            family == supervisor_group or not family or family.strip() != family
        ):
            raise InvalidRepositoryArgumentError("supervisor_group", "expected global or artifact:<family>")
        if for_update and connection.dialect.name == "sqlite":
            # FOR UPDATE is omitted by SQLite. Obtain its real write lock
            # BEFORE reading the term, also when the row does not exist yet.
            await connection.execute(
                update(ARTIFACT_PROCESSING_LEASES_TABLE)
                .where(
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == supervisor_group,
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.recovery_state.is_(None),
                )
                .values(holder_id=ARTIFACT_PROCESSING_LEASES_TABLE.c.holder_id)
            )
        statement = select(ARTIFACT_PROCESSING_LEASES_TABLE).where(
            ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == supervisor_group
        )
        if for_update:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).mappings().one_or_none()
        if row is not None and (row["recovery_state"] is not None or row["supervisor_group"] != supervisor_group):
            raise InvalidRepositoryArgumentError("supervisor_group", "invalid scheduling lease identity or state")
        return None if row is None else _decode_lease(row)

    async def start_single_process_term(
        self,
        connection: AsyncConnection,
        holder_id: str,
        /,
        *,
        supervisor_group: str = GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP,
    ) -> StoredArtifactProcessingLease:
        """Start a new non-expiring SQLite/embedded term."""

        _require_identifier("holder_id", holder_id, 36)
        current = await self.load(connection, supervisor_group, for_update=True)
        generation = 1 if current is None else current.supervisor_generation + 1
        if current is None:
            await connection.execute(
                insert(ARTIFACT_PROCESSING_LEASES_TABLE).values(
                    supervisor_group=supervisor_group,
                    holder_id=holder_id,
                    supervisor_generation=generation,
                    lease_expires_at=None,
                )
            )
        else:
            result = await connection.execute(
                update(ARTIFACT_PROCESSING_LEASES_TABLE)
                .where(
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == supervisor_group,
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.recovery_state.is_(None),
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.holder_id == current.holder_id,
                    ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_generation == current.supervisor_generation,
                )
                .values(
                    holder_id=holder_id,
                    supervisor_generation=generation,
                    lease_expires_at=None,
                )
            )
            if result.rowcount != 1:
                raise _leadership_lost(current.fence("single-process"))
        return StoredArtifactProcessingLease(
            supervisor_group=supervisor_group,
            holder_id=holder_id,
            supervisor_generation=generation,
            lease_expires_at=None,
        )

    async def try_acquire(
        self,
        connection: AsyncConnection,
        holder_id: str,
        lease_seconds: float,
        /,
        *,
        supervisor_group: str = GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP,
    ) -> StoredArtifactProcessingLease | None:
        """Atomically acquire an absent or expired OceanBase Lease."""

        _require_identifier("holder_id", holder_id, 36)
        _require_positive("lease_seconds", lease_seconds)
        current = await self.load(connection, supervisor_group, for_update=True)
        if current is None:
            now = await database_utc_now(connection)
            lease = StoredArtifactProcessingLease(
                supervisor_group=supervisor_group,
                holder_id=holder_id,
                supervisor_generation=1,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
            )
            try:
                async with connection.begin_nested():
                    await connection.execute(insert(ARTIFACT_PROCESSING_LEASES_TABLE).values(**lease.model_dump()))
            except IntegrityError:
                current = await self.load(connection, supervisor_group, for_update=True)
                if current is None:
                    raise
            else:
                return lease
        now = await database_utc_now(connection)
        if current is None or current.lease_expires_at is None or current.lease_expires_at > now:
            return None
        generation = current.supervisor_generation + 1
        expires_at = now + timedelta(seconds=lease_seconds)
        result = await connection.execute(
            update(ARTIFACT_PROCESSING_LEASES_TABLE)
            .where(
                ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == supervisor_group,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.holder_id == current.holder_id,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_generation == current.supervisor_generation,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.lease_expires_at == current.lease_expires_at,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.recovery_state.is_(None),
            )
            .values(
                holder_id=holder_id,
                supervisor_generation=generation,
                lease_expires_at=expires_at,
            )
        )
        if result.rowcount != 1:
            return None
        return StoredArtifactProcessingLease(
            supervisor_group=supervisor_group,
            holder_id=holder_id,
            supervisor_generation=generation,
            lease_expires_at=expires_at,
        )

    async def renew(
        self,
        connection: AsyncConnection,
        fence: ArtifactProcessingFence,
        lease_seconds: float,
        /,
    ) -> StoredArtifactProcessingLease:
        """Renew an unexpired OceanBase Lease without changing its generation."""

        if fence.lease_mode != "oceanbase":
            raise InvalidRepositoryArgumentError("lease_mode", "only OceanBase leases are renewable")
        _require_positive("lease_seconds", lease_seconds)
        current = await self.load(connection, fence.supervisor_group, for_update=True)
        if (
            current is None
            or current.holder_id != fence.holder_id
            or current.supervisor_generation != fence.supervisor_generation
            or current.lease_expires_at is None
        ):
            raise _leadership_lost(fence)
        now = await database_utc_now(connection)
        if current.lease_expires_at <= now:
            raise _leadership_lost(fence)
        expires_at = now + timedelta(seconds=lease_seconds)
        result = await connection.execute(
            update(ARTIFACT_PROCESSING_LEASES_TABLE)
            .where(
                ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == fence.supervisor_group,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.holder_id == fence.holder_id,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_generation == fence.supervisor_generation,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.lease_expires_at == current.lease_expires_at,
                ARTIFACT_PROCESSING_LEASES_TABLE.c.recovery_state.is_(None),
            )
            .values(lease_expires_at=expires_at)
        )
        if result.rowcount != 1:
            raise _leadership_lost(fence)
        return StoredArtifactProcessingLease(
            supervisor_group=fence.supervisor_group,
            holder_id=fence.holder_id,
            supervisor_generation=fence.supervisor_generation,
            lease_expires_at=expires_at,
        )

    async def revoke(
        self, connection: AsyncConnection, fence: ArtifactProcessingFence, revoked_holder_id: str, /
    ) -> None:
        """Expire this exact term. A successor's lease must survive a late shutdown."""

        _require_identifier("holder_id", revoked_holder_id, 36)
        await self.require_fence(connection, fence)
        leases = ARTIFACT_PROCESSING_LEASES_TABLE
        result = await connection.execute(
            update(leases)
            .where(
                leases.c.supervisor_group == fence.supervisor_group,
                leases.c.holder_id == fence.holder_id,
                leases.c.supervisor_generation == fence.supervisor_generation,
                leases.c.recovery_state.is_(None),
            )
            .values(
                holder_id=revoked_holder_id,
                supervisor_generation=fence.supervisor_generation + 1,
                lease_expires_at=datetime(1970, 1, 1, tzinfo=UTC).replace(tzinfo=None),
            )
        )
        if result.rowcount != 1:
            raise _leadership_lost(fence)

    async def require_fence(
        self,
        connection: AsyncConnection,
        fence: ArtifactProcessingFence,
        /,
    ) -> StoredArtifactProcessingLease:
        """Lock and validate the authoritative term inside a publication transaction."""

        current = await self.load(connection, fence.supervisor_group, for_update=True)
        return await self._validate_term(connection, fence, current)

    async def check_read_fence(self, connection: AsyncConnection, fence: ArtifactProcessingFence, /) -> None:
        """Detect a stale read-only scan. This check never authorizes a write."""

        current = await self.load(connection, fence.supervisor_group)
        await self._validate_term(connection, fence, current)

    @staticmethod
    async def _validate_term(
        connection: AsyncConnection, fence: ArtifactProcessingFence, current: StoredArtifactProcessingLease | None
    ) -> StoredArtifactProcessingLease:
        if (
            current is None
            or current.holder_id != fence.holder_id
            or current.supervisor_generation != fence.supervisor_generation
        ):
            raise _leadership_lost(fence)
        if fence.lease_mode == "single-process":
            if current.lease_expires_at is not None:
                raise _leadership_lost(fence)
            return current
        now = await database_utc_now(connection)
        if current.lease_expires_at is None or current.lease_expires_at <= now:
            raise _leadership_lost(fence)
        return current


class ArtifactProcessingBindingStateRepository:
    """Persist the database-time completion baseline for automatic waves."""

    async def load(
        self,
        connection: AsyncConnection,
        binding_name: str,
        /,
        *,
        for_update: bool = False,
    ) -> StoredArtifactProcessingBindingState | None:
        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        if for_update and connection.dialect.name == "sqlite":
            await connection.execute(
                update(ARTIFACT_PROCESSING_BINDING_STATES_TABLE)
                .where(ARTIFACT_PROCESSING_BINDING_STATES_TABLE.c.binding_name == binding_name)
                .values(scan_generation=ARTIFACT_PROCESSING_BINDING_STATES_TABLE.c.scan_generation)
            )
        table = ARTIFACT_PROCESSING_BINDING_STATES_TABLE
        statement = select(
            table.c.binding_name,
            table.c.last_auto_wave_completed_at,
            table.c.last_schedule_checkpoint_at,
            table.c.scan_generation,
            table.c.scan_in_progress,
            table.c.scan_upper_pending_sequence,
        ).where(table.c.binding_name == binding_name)
        if for_update:
            statement = statement.with_for_update()
        row = (await connection.execute(statement)).mappings().one_or_none()
        return None if row is None else _decode_binding_state(row)

    async def start_scan(
        self,
        connection: AsyncConnection,
        binding_name: str,
        checkpoint_at: datetime | None = None,
        /,
    ) -> StoredArtifactProcessingBindingState:
        """Freeze a bounded admission scan; caller must hold its valid fence."""

        current = await self.load(connection, binding_name, for_update=True)
        if current is not None and current.scan_in_progress:
            return current
        checkpoint = await database_utc_now(connection) if checkpoint_at is None else checkpoint_at
        if checkpoint.tzinfo is not None:
            checkpoint = checkpoint.astimezone(UTC).replace(tzinfo=None)
        values = {
            "last_schedule_checkpoint_at": checkpoint,
            "scan_generation": 1 if current is None else current.scan_generation + 1,
            "scan_in_progress": True,
            "scan_upper_pending_sequence": await ArtifactProcessingIntentRepository().max_sequence(
                connection, binding_name
            ),
        }
        table = ARTIFACT_PROCESSING_BINDING_STATES_TABLE
        if current is None:
            await connection.execute(insert(table).values(binding_name=binding_name, **values))
        else:
            await connection.execute(update(table).where(table.c.binding_name == binding_name).values(**values))
        return cast(StoredArtifactProcessingBindingState, await self.load(connection, binding_name))

    async def finish_scan(self, connection: AsyncConnection, binding_name: str, /) -> None:
        """End discovery without waiting for Workers; caller holds its fence."""

        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        table = ARTIFACT_PROCESSING_BINDING_STATES_TABLE
        await connection.execute(
            update(table).where(table.c.binding_name == binding_name).values(scan_in_progress=False)
        )

    async def mark_auto_wave_completed(
        self,
        connection: AsyncConnection,
        binding_name: str,
        /,
    ) -> StoredArtifactProcessingBindingState:
        """Set a binding's completion baseline from authoritative database UTC."""

        _require_identifier("binding_name", binding_name, MAX_BINDING_NAME_LENGTH)
        completed_at = await database_utc_now(connection)
        current = await self.load(connection, binding_name, for_update=True)
        if current is None:
            try:
                async with connection.begin_nested():
                    await connection.execute(
                        insert(ARTIFACT_PROCESSING_BINDING_STATES_TABLE).values(
                            binding_name=binding_name,
                            last_auto_wave_completed_at=completed_at,
                        )
                    )
            except IntegrityError:
                await connection.execute(
                    update(ARTIFACT_PROCESSING_BINDING_STATES_TABLE)
                    .where(ARTIFACT_PROCESSING_BINDING_STATES_TABLE.c.binding_name == binding_name)
                    .values(last_auto_wave_completed_at=completed_at)
                )
        else:
            await connection.execute(
                update(ARTIFACT_PROCESSING_BINDING_STATES_TABLE)
                .where(ARTIFACT_PROCESSING_BINDING_STATES_TABLE.c.binding_name == binding_name)
                .values(last_auto_wave_completed_at=completed_at)
            )
        return StoredArtifactProcessingBindingState(
            binding_name=binding_name,
            last_auto_wave_completed_at=completed_at,
        )


async def database_utc_now(connection: AsyncConnection) -> datetime:
    """Read current UTC from the authoritative database connection."""

    if connection.dialect.name == "sqlite":
        value = await connection.scalar(select(func.strftime("%Y-%m-%d %H:%M:%f", "now")))
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        raise InvalidRepositoryArgumentError("database_time", "database did not return a timestamp")
    expression = func.utc_timestamp(6) if connection.dialect.name == "mysql" else func.current_timestamp()
    value = await connection.scalar(select(expression))
    if not isinstance(value, datetime):
        raise InvalidRepositoryArgumentError("database_time", "database did not return a datetime")
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _decode_lease(row: Mapping[Any, Any]) -> StoredArtifactProcessingLease:
    return StoredArtifactProcessingLease(
        supervisor_group=str(row["supervisor_group"]),
        holder_id=str(row["holder_id"]),
        supervisor_generation=int(row["supervisor_generation"]),
        lease_expires_at=row["lease_expires_at"],
    )


def _decode_binding_state(row: Mapping[Any, Any]) -> StoredArtifactProcessingBindingState:
    return StoredArtifactProcessingBindingState(
        binding_name=str(row["binding_name"]),
        last_auto_wave_completed_at=row["last_auto_wave_completed_at"],
        last_schedule_checkpoint_at=row["last_schedule_checkpoint_at"],
        scan_generation=int(row["scan_generation"]),
        scan_in_progress=bool(row["scan_in_progress"]),
        scan_upper_pending_sequence=row["scan_upper_pending_sequence"],
    )


def _leadership_lost(fence: ArtifactProcessingFence) -> ArtifactProcessingLeadershipLostError:
    return ArtifactProcessingLeadershipLostError(
        fence.supervisor_group,
        fence.holder_id,
        fence.supervisor_generation,
    )


def _require_identifier(field: str, value: object, maximum: int) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise InvalidRepositoryArgumentError(field, "must be a non-empty trimmed string")
    if len(value) > maximum:
        raise InvalidRepositoryArgumentError(field, f"must not exceed {maximum} characters")


def _require_positive(field: str, value: float) -> None:
    if value <= 0:
        raise InvalidRepositoryArgumentError(field, "must be positive")


__all__ = [
    "GLOBAL_ARTIFACT_PROCESSING_SUPERVISOR_GROUP",
    "ArtifactProcessingBindingStateRepository",
    "ArtifactProcessingFence",
    "ArtifactProcessingLeaseMode",
    "ArtifactProcessingLeaseRepository",
    "StoredArtifactProcessingBindingState",
    "StoredArtifactProcessingLease",
    "database_utc_now",
]
