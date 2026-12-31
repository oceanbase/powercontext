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

"""Bounded per-origin work within one receiving Scope's Source journal."""

from __future__ import annotations

from dataclasses import dataclass

from powercontext.builtin.sources.journal import (
    MAX_ORIGIN_BYTES,
    MAX_PENDING_ORIGINS,
    OriginProgress,
    PendingOrigin,
    SourceCursor,
    origin_bytes,
)


def _cursor(through: int, pending: dict[str, PendingOrigin]) -> SourceCursor:
    if not pending:
        return SourceCursor(sequence=through)
    return SourceCursor.model_validate({"sequence": OriginProgress(v=2, through=through, pending=pending)})


def register_page(cursor: SourceCursor, origins: tuple[str, ...]) -> SourceCursor:
    """Register a contiguous prefix. An origin waiting for retry keeps its exact batch."""

    parked = cursor.progress.pending if cursor.progress else {}
    pending = parked.copy()
    budget = cursor.progress.free_bytes if cursor.progress else MAX_ORIGIN_BYTES
    through = cursor.through
    fresh: dict[str, list[int]] = {}
    for key in origins:
        if key in parked:
            current = pending[key]
            pending[key] = current.model_copy(
                update={"remaining": current.remaining + 1, "resume_from": current.resume_from or through + 1}
            )
        else:
            if key not in fresh:
                budget -= origin_bytes(key)
                if budget < 0 or len(parked) + len(fresh) == MAX_PENDING_ORIGINS:
                    break
                fresh[key] = []
            fresh[key].append(through + 1)
        through += 1
    pending.update((key, PendingOrigin(positions=tuple(positions))) for key, positions in fresh.items())
    return _cursor(through, pending)


def recover_page(progress: OriginProgress, origin: str, origins: tuple[str, ...], limit: int) -> SourceCursor:
    """Expand only this origin's suffix, checkpointing sparse lookups even on a miss."""

    row = progress.pending[origin]
    start, remaining = row.resume_from, row.remaining
    take = min(limit, progress.free_positions + 1)
    positions: list[int] = []
    for key in origins:
        start += 1
        if key == origin:
            positions.append(start - 1)
            remaining -= 1
            if remaining == 0 or len(positions) == take:
                break
    current = PendingOrigin(
        positions=tuple(positions),
        resume_from=start if remaining else 0,
        remaining=remaining,
        batch_limit=row.batch_limit,
    )
    return _cursor(progress.through, {**progress.pending, origin: current})


@dataclass(frozen=True, slots=True)
class OriginWindow:
    """Checkpoint containing the current batch and all other unfinished origins."""

    cursor: SourceCursor
    origin_scope_id: str | None = None
    positions: tuple[int, ...] = ()
    attempts: int = 0

    def consume(self) -> SourceCursor:
        """Remove exactly this successful batch and forget caught-up origins."""

        progress, key = self.cursor.progress, self.origin_scope_id
        if progress is None or key is None or not self.positions:
            raise ValueError("cannot consume an empty Source batch")  # noqa: TRY003
        pending = progress.pending.copy()
        row = pending.pop(key)
        rest = row.positions[len(self.positions) :]
        if rest or row.remaining:
            pending[key] = PendingOrigin(
                positions=rest, resume_from=row.resume_from, remaining=row.remaining, batch_limit=row.batch_limit
            )
        return _cursor(progress.through, pending)

    def park(self, retry_at: int, *, shrink: bool = False) -> SourceCursor:
        """Freeze a retry prefix. Later arrivals cannot change the next attempt."""

        progress, key = self.cursor.progress, self.origin_scope_id
        if progress is None or key is None or not self.positions:
            raise ValueError("cannot park an empty Source batch")  # noqa: TRY003
        row = progress.pending[key]
        count = max(1, len(self.positions) // 2) if shrink else len(self.positions)
        rest = row.positions[count:]
        parked = PendingOrigin(
            positions=row.positions[:count],
            attempts=row.attempts + 1,
            retry_at=retry_at,
            resume_from=rest[0] if rest else row.resume_from,
            remaining=len(rest) + row.remaining,
            batch_limit=count if shrink else row.batch_limit,
        )
        return _cursor(progress.through, {**progress.pending, key: parked})
