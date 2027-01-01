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

"""Storage contracts and values for the built-in scoped Source journal."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, Field, ModelWrapValidatorHandler, PrivateAttr, field_serializer, model_validator

from powercontext.limits import MAX_SCOPE_ID_LENGTH
from powercontext.sources import Source, SourceRef


def validate_scope_id(value: str) -> str:
    """Validate an opaque built-in family scope."""

    if not isinstance(value, str) or not value.strip():
        raise ValueError("scope_id must not be empty")  # noqa: TRY003
    if len(value) > MAX_SCOPE_ID_LENGTH:
        raise ValueError(f"scope_id must not exceed {MAX_SCOPE_ID_LENGTH} characters")  # noqa: TRY003
    return value


MAX_PENDING_ORIGINS = 64
MAX_PENDING_POSITIONS = 256
# Reserve the other half of the 32 KiB cursor for bounded 64-bit positions,
# retry metadata and one continuation per origin, including after a failure.
MAX_ORIGIN_BYTES = 16 * 1024
# Reserve room at registration for a failure time and a safe error code
# on every origin. Existing v2 checkpoints keep their original read limit.
ORIGIN_FAILURE_RESERVE = 76
_Counter = Annotated[int, Field(ge=0, le=2**63 - 1, strict=True)]


def origin_bytes(origin: str) -> int:
    return len(json.dumps(origin, ensure_ascii=False).encode())


class PendingOrigin(BaseModel, extra="forbid", frozen=True):
    """An exact batch followed by an optional, unprocessed journal suffix."""

    positions: tuple[_Counter, ...]
    attempts: _Counter = Field(default=0, exclude_if=lambda n: not n)
    retry_at: _Counter = Field(default=0, exclude_if=lambda n: not n)
    failed_at: _Counter = Field(default=0, exclude_if=lambda n: not n)
    error_code: str | None = Field(
        default=None,
        pattern="^(invalid_model_output|model_timeout|inference_budget_exceeded|processing_failed)$",
        exclude_if=lambda value: value is None,
    )
    resume_from: _Counter = Field(default=0, exclude_if=lambda n: not n)
    remaining: _Counter = Field(default=0, exclude_if=lambda n: not n)
    # Keep a reduced batch size only until this origin drains its registered backlog.
    batch_limit: int = Field(default=0, ge=0, le=MAX_PENDING_POSITIONS, strict=True, exclude_if=lambda n: not n)

    @property
    def first(self) -> int:
        return self.positions[0] if self.positions else self.resume_from


class OriginProgress(BaseModel, extra="forbid", frozen=True):
    """Scanned prefix with only its unfinished work retained."""

    v: Literal[2]
    through: _Counter
    # A Dream shares the request queue. Only resume pages admitted to a worker.
    background: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    pending: dict[str, PendingOrigin] = Field(min_length=1, max_length=MAX_PENDING_ORIGINS)

    @property
    def free_positions(self) -> int:
        # A compressed suffix needs a slot to make progress even at capacity.
        return MAX_PENDING_POSITIONS - sum(max(1, len(row.positions)) for row in self.pending.values())

    @property
    def free_bytes(self) -> int:
        return MAX_ORIGIN_BYTES - sum(map(origin_bytes, self.pending))

    @property
    def registration_budget(self) -> int:
        return self.free_bytes - len(self.pending) * ORIGIN_FAILURE_RESERVE

    @property
    def first(self) -> int:
        return min(row.first for row in self.pending.values())

    @property
    def processed_count(self) -> int:
        return self.through - sum(len(row.positions) + row.remaining for row in self.pending.values())

    @property
    def next_retry(self) -> PendingOrigin | None:
        waiting = (row for row in self.pending.values() if row.attempts)
        return min(waiting, key=lambda row: (row.retry_at, row.first), default=None)

    def ready(self, now: int) -> str | None:
        available = (key for key, row in self.pending.items() if row.retry_at <= now)
        # Drain a bounded page before retrying it. Among failures, give the
        # oldest deadline priority even when every retry is already due.
        return min(available, key=lambda key: (self.pending[key].retry_at, self.pending[key].first), default=None)

    def can_scan(self) -> bool:
        # A future Scope id can consume six JSON bytes per character.
        return (
            len(self.pending) < MAX_PENDING_ORIGINS
            and self.free_positions > 0
            and self.registration_budget >= 6 * MAX_SCOPE_ID_LENGTH + 2 + ORIGIN_FAILURE_RESERVE
        )

    @model_validator(mode="after")
    def _validate_work(self) -> Self:
        if self.free_positions < 0 or self.free_bytes < 0 or self.processed_count < self.first - 1:
            raise ValueError("inconsistent Source cursor capacity")  # noqa: TRY003
        seen: set[int] = set()
        for origin, row in self.pending.items():
            validate_scope_id(origin)
            last = 0
            for position in row.positions:
                if not last < position <= self.through or position in seen:
                    raise ValueError("invalid Source cursor position")  # noqa: TRY003
                seen.add(position)
                last = position
            if (
                not row.first
                or bool(row.remaining) != bool(row.resume_from)
                or (row.remaining and (row.resume_from <= last or row.resume_from + row.remaining - 1 > self.through))
            ):
                raise ValueError("invalid Source cursor continuation")  # noqa: TRY003
        return self


class SourceCursor(BaseModel, extra="forbid"):
    """Keep the public sequence scalar even while a split window has gaps."""

    sequence: _Counter = 0
    _progress: OriginProgress | None = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def _decode(cls, value: object, handler: ModelWrapValidatorHandler[Self]) -> Self:
        if isinstance(value, dict) and isinstance(raw := value.get("sequence"), (dict, OriginProgress)):
            progress = OriginProgress.model_validate(raw)
            cursor = handler({**value, "sequence": progress.first - 1})
            cursor._progress = progress
            return cursor
        return handler(value)

    @field_serializer("sequence")
    def _encode(self, sequence: int) -> int | OriginProgress:
        # Old readers must reject a split checkpoint rather than lose its unfinished work.
        return self._progress or sequence

    @property
    def progress(self) -> OriginProgress | None:
        return self._progress

    @property
    def through(self) -> int:
        return self._progress.through if self._progress else self.sequence

    @property
    def processed_count(self) -> int:
        return self._progress.processed_count if self._progress else self.sequence

    def runnable(self, head: int, now: int) -> bool:
        progress = self.progress
        if progress is None:
            return self.sequence < head
        return progress.ready(now) is not None or (progress.through < head and progress.can_scan())


@dataclass(frozen=True, slots=True)
class SourceJournalEntry:
    """One canonical Source paired with its stable scoped journal position."""

    source_ref: SourceRef
    source: Source
    position: int


@runtime_checkable
class SourceJournal(Protocol):
    """Read stable positions from one scoped Source catalog."""

    async def entry(self, ref: SourceRef, /) -> SourceJournalEntry | None: ...

    async def position(self, source: Source, /) -> int: ...

    async def entries(self) -> tuple[SourceJournalEntry, ...]: ...
