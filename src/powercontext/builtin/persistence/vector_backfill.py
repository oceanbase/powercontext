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

"""Runtime-owned durable progress for single-Server historical vector backfill."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, TypeAdapter
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from .tables import VECTOR_BACKFILL_STATE_TABLE as STATE

VectorFamily = Literal["atomic-memory", "topic-memory"]
BackfillStatus = Literal["running", "verifying", "failed", "completed"]
BackfillCursor = tuple[str, str]
SkipReason = Literal["changed", "ineligible", "complete"]
VECTOR_FAMILIES: tuple[VectorFamily, ...] = ("atomic-memory", "topic-memory")
_CURSOR = TypeAdapter(BackfillCursor)


class VectorBackfillError(RuntimeError):
    """A safe error category; never expose model or database exception text."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class BackfillProgress(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    processed: int = Field(default=0, ge=0)
    written: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    skip_reasons: dict[SkipReason, NonNegativeInt] = Field(default_factory=dict)
    failed: int = Field(default=0, ge=0)


class BackfillState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    family: VectorFamily
    profile_fingerprint: str
    status: BackfillStatus
    cursor: BackfillCursor | None = None
    progress: BackfillProgress = Field(default_factory=BackfillProgress)
    last_error_code: str | None = None
    verified_at: datetime | None = None


class VectorBackfillRepository:
    """The caller commits progress together with vector writes, never ahead of them."""

    async def get(self, connection: AsyncConnection, family: VectorFamily) -> BackfillState | None:
        row = (await connection.execute(select(STATE).where(STATE.c.family == family))).mappings().one_or_none()
        if row is None:
            return None
        return BackfillState(
            family=row["family"],
            profile_fingerprint=row["profile_fingerprint"],
            status=row["status"],
            cursor=None if row["cursor_json"] is None else _CURSOR.validate_json(row["cursor_json"]),
            progress=BackfillProgress.model_validate_json(row["progress_json"]),
            last_error_code=row["last_error_code"],
            verified_at=row["verified_at"],
        )

    @classmethod
    def create_statement(cls, state: BackfillState):
        return insert(STATE).values(family=state.family, **cls._values(state))

    async def create(self, connection: AsyncConnection, state: BackfillState) -> None:
        await connection.execute(self.create_statement(state))

    async def save(self, connection: AsyncConnection, state: BackfillState) -> None:
        changed = await connection.execute(
            update(STATE)
            .where(STATE.c.family == state.family, STATE.c.profile_fingerprint == state.profile_fingerprint)
            .values(**self._values(state))
        )
        if changed.rowcount != 1:
            raise VectorBackfillError("backfill_state_conflict")

    @staticmethod
    def _values(state: BackfillState) -> dict[str, object]:
        return {
            "profile_fingerprint": state.profile_fingerprint,
            "status": state.status,
            # Native TEXT may inherit a GBK database default even for a Unicode Scope ID.
            "cursor_json": None if state.cursor is None else json.dumps(state.cursor, ensure_ascii=True),
            "progress_json": state.progress.model_dump_json(),
            "last_error_code": state.last_error_code,
            "verified_at": state.verified_at,
            "updated_at": datetime.now(UTC),
        }
