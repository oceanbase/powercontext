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

"""Fenced cluster recovery transitions. No transaction here includes model I/O."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.dependency_outcomes import (
    OBSERVATION_KINDS,
    CallResult,
    DependencyFailureKind,
    ObservationKind,
)

from .supervision import database_utc_now
from .tables import ARTIFACT_PROCESSING_LEASES_TABLE as leases

_KEY = re.compile(r"dep:v1:[a-z2-7]{52}")
_MAX_WAIT = 1800


class InvalidRecoveryState(ValueError):
    """The stored record cannot grant a permit."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"invalid dependency recovery record ({reason})")


class RecoveryState(BaseModel):
    """Only the evidence needed by the current phase is stored."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    v: Literal[1] = 1
    phase: Literal["healthy", "observing", "cooldown", "trial"]
    updated_at: datetime
    observation_id: UUID | None = None
    base_identity: str | None = Field(default=None, pattern=r"^(absent|[0-9a-f-]{36}:[1-9][0-9]*)$")
    kind: ObservationKind | None = None
    first_node: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    second_node: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cooldown_seconds: int | None = Field(default=None, ge=30, le=_MAX_WAIT)

    @model_validator(mode="after")
    def validate_phase(self) -> Self:
        observing = self.phase == "observing"
        fields = (self.observation_id, self.base_identity, self.kind, self.first_node)
        if any((item is not None) != observing for item in fields):
            raise InvalidRecoveryState("invalid_observation_evidence")
        if self.base_identity and self.base_identity != "absent":
            UUID(self.base_identity.split(":")[0])
        if self.second_node is not None and (not observing or self.first_node == self.second_node):
            raise InvalidRecoveryState("invalid_second_reporter")
        if (self.cooldown_seconds is not None) != (self.phase in {"cooldown", "trial"}):
            raise InvalidRecoveryState("invalid_cooldown_duration")
        if self.updated_at.tzinfo is not None:
            raise InvalidRecoveryState("expected_database_UTC")
        return self


@dataclass(frozen=True, slots=True)
class RecoveryRow:
    key: str
    holder: str
    generation: int
    expires: datetime | None
    state: RecoveryState

    @property
    def identity(self) -> str:
        return f"{self.holder}:{self.generation}" if self.generation else "absent"

    def due(self, now: datetime) -> bool:
        return self.expires is not None and self.expires <= now

    @classmethod
    def absent(cls, key: str) -> Self:
        return cls(key, "", 0, None, RecoveryState(phase="healthy", updated_at=datetime.min))  # noqa: DTZ901


def _decode(row) -> RecoveryRow:
    key, holder, generation, expires, payload = row
    if not _KEY.fullmatch(key) or not payload or generation < 1 or str(UUID(holder)) != holder:
        raise InvalidRecoveryState("invalid_recovery_identity")
    state = RecoveryState.model_validate_json(payload)
    if "v" not in state.model_fields_set or (expires is None) != (state.phase == "healthy"):
        raise InvalidRecoveryState("invalid_recovery_deadline_or_version")
    if state.phase in {"observing", "trial"} and expires <= state.updated_at:
        raise InvalidRecoveryState("invalid_recovery_interval")
    return RecoveryRow(key, holder, generation, expires, state)


async def read_states(connection: AsyncConnection, keys: tuple[str, ...]) -> tuple[dict[str, RecoveryRow], datetime]:
    """A malformed key fails closed without invalidating the rest of a batch."""
    rows = await connection.execute(select(leases).where(leases.c.supervisor_group.in_(keys)))
    result = {key: RecoveryRow.absent(key) for key in keys}
    for row in rows:
        try:
            result[row[0]] = _decode(row)
        except (ValueError, TypeError, AttributeError):
            result.pop(row[0], None)
    return result, await database_utc_now(connection)


async def _locked(connection: AsyncConnection, key: str) -> tuple[RecoveryRow, datetime]:
    if not _KEY.fullmatch(key):
        raise InvalidRecoveryState("invalid_dependency_key")
    where = leases.c.supervisor_group == key
    if connection.dialect.name == "sqlite":
        await connection.execute(
            update(leases).where(where, leases.c.recovery_state.is_not(None)).values(holder_id=leases.c.holder_id)
        )
    row = (await connection.execute(select(leases).where(where).with_for_update())).one_or_none()
    return (RecoveryRow.absent(key) if row is None else _decode(row)), await database_utc_now(connection)


def _version(row: RecoveryRow):
    return (
        (leases.c.supervisor_group == row.key)
        & (leases.c.supervisor_generation == row.generation)
        & (leases.c.holder_id == row.holder)
        & leases.c.recovery_state.is_not(None)
    )


async def _write(
    connection: AsyncConnection, row: RecoveryRow, state: RecoveryState, expires: datetime | None
) -> RecoveryRow:
    if expires and connection.dialect.name != "sqlite" and expires.microsecond:
        expires = expires.replace(microsecond=0) + timedelta(seconds=1)
    new = RecoveryRow(row.key, str(uuid4()), row.generation + 1, expires, state)
    values = {
        "holder_id": new.holder,
        "supervisor_generation": new.generation,
        "lease_expires_at": expires,
        "recovery_state": state.model_dump_json(exclude_none=True),
    }
    if row.generation:
        result = await connection.execute(update(leases).where(_version(row)).values(**values))
        if result.rowcount != 1:
            raise InvalidRecoveryState("concurrent_transition")
    else:
        await connection.execute(insert(leases).values(supervisor_group=row.key, **values))
    return new


async def _cooldown(
    connection: AsyncConnection, row: RecoveryRow, now: datetime, duration: int, *, until: datetime | None = None
) -> RecoveryRow:
    return await _write(
        connection,
        row,
        RecoveryState(phase="cooldown", updated_at=now, cooldown_seconds=duration),
        until or now + timedelta(seconds=duration),
    )


async def _healthy(connection: AsyncConnection, row: RecoveryRow, now: datetime) -> RecoveryRow:
    return await _write(connection, row, RecoveryState(phase="healthy", updated_at=now), None)


async def report(
    connection: AsyncConnection,
    key: str,
    *,
    result: CallResult | Literal["expire"],
    identity: str,
    observation: str | None = None,
    node: str | None = None,
    retry_after: float = 0,
) -> tuple[RecoveryRow, datetime]:
    """Serialize observation reports, counterevidence, expiration and trial settlement."""
    row, now = await _locked(connection, key)
    state = row.state
    if state.phase == "trial":
        if row.identity == identity and not row.due(now):
            row = await _settle(connection, row, now, result, retry_after)
    elif state.phase == "observing" and row.due(now):
        if state.second_node and row.expires:
            row = await _cooldown(connection, row, now, 30, until=row.expires + timedelta(seconds=30))
        else:
            row = await _healthy(connection, row, now)
    elif state.phase in {"healthy", "observing"}:
        same_round = observation is not None and str(state.observation_id) == observation
        if result == "success" and same_round:
            row = await _healthy(connection, row, now)
        elif identity in (row.identity, state.base_identity) or same_round:
            if result == DependencyFailureKind.SHARED:
                row = await _cooldown(connection, row, now, min(_MAX_WAIT, max(30, math.ceil(retry_after))))
            elif result in OBSERVATION_KINDS and node:
                row = await _observe(connection, row, now, result, node)
    return row, now


async def _observe(
    connection: AsyncConnection, row: RecoveryRow, now: datetime, kind: ObservationKind, node: str
) -> RecoveryRow:
    state = row.state
    if state.phase == "healthy":
        state = RecoveryState(
            phase="observing",
            updated_at=now,
            kind=kind,
            first_node=node,
            observation_id=uuid4(),
            base_identity=row.identity,
        )
        return await _write(connection, row, state, now + timedelta(seconds=30))
    if kind != state.kind or node == state.first_node or state.second_node is not None:
        return row
    confirmed = state.model_copy(update={"second_node": node, "updated_at": now})
    return await _write(connection, row, confirmed, now + timedelta(seconds=3))


async def claim_trial(
    connection: AsyncConnection, key: str, identity: str, duration: float
) -> tuple[RecoveryRow, datetime, bool]:
    """The caller may commit this transition together with a Topic reservation."""
    row, now = await _locked(connection, key)
    if row.identity != identity or not row.due(now) or row.state.phase not in {"cooldown", "trial"}:
        return row, now, False
    trial = RecoveryState(phase="trial", updated_at=now, cooldown_seconds=row.state.cooldown_seconds)
    # Reserve the worker control deadline for commit and pre-send verification,
    # separately from the 60 seconds reserved for reporting the final result.
    return await _write(connection, row, trial, now + timedelta(seconds=duration + 5 + 60)), now, True


async def _settle(
    connection: AsyncConnection,
    row: RecoveryRow,
    now: datetime,
    result: CallResult | Literal["expire"],
    retry_after: float,
) -> RecoveryRow:
    if result == "success":
        return await _healthy(connection, row, now)
    duration = row.state.cooldown_seconds or 30
    if result == DependencyFailureKind.SHARED:
        return await _cooldown(connection, row, now, min(_MAX_WAIT, max(2 * duration, math.ceil(retry_after))))
    if result in OBSERVATION_KINDS:
        return await _cooldown(connection, row, now, duration, until=now + timedelta(seconds=3))
    if result in ("unused", DependencyFailureKind.TRANSPORT, DependencyFailureKind.OTHER):
        return await _cooldown(connection, row, now, duration, until=now)
    return row


async def clean_healthy(connection: AsyncConnection, after: str = "", *, limit: int = 32) -> str:
    """Walk a bounded prefix page. Recheck under lock before deleting an idle healthy row."""
    rows = (
        await connection.execute(
            select(leases)
            .where(
                leases.c.supervisor_group.like("dep:v1:%"),
                leases.c.supervisor_group > after,
                leases.c.recovery_state.is_not(None),
                leases.c.lease_expires_at.is_(None),
            )
            .order_by(leases.c.supervisor_group)
            .limit(limit)
        )
    ).all()
    cutoff = await database_utc_now(connection) - timedelta(days=1)
    for item in rows:
        try:
            snapshot = _decode(item)
            if snapshot.state.updated_at > cutoff:
                continue
            row, now = await _locked(connection, snapshot.key)
        except (ValueError, TypeError, AttributeError):
            continue
        if row == snapshot and row.state.phase == "healthy" and row.state.updated_at <= now - timedelta(days=1):
            await connection.execute(delete(leases).where(_version(row)))
    return rows[-1][0] if len(rows) == limit else ""
