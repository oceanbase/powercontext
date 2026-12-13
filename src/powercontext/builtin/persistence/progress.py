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

"""Transactional, content-free progress observations for operational metrics.

Repository writes are buffered on their SQLAlchemy connection and become visible
only when the outermost database transaction commits. Savepoint rollbacks remove
the corresponding records. The module deliberately has no Prometheus dependency:
Server adapters and child-Worker IPC consume the serializable delta.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from powercontext.limits import MAX_ARTIFACT_FAMILY_LENGTH

# Source journal positions are nonnegative integers. These buckets describe the
# number of newly consumed positions in one committed cursor update, including
# positions held by a domain gate rather than reduced into an Artifact.
WINDOW_BUCKETS = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 5000)

CURSOR_BINDING_FAMILIES = {
    "memory-source-window": "memory",
    "experience-incubation": "experience",
    "profile-source-window": "profile",
    "topic-memory-source-window": "topic-memory",
    "skill.dream.v1": "skill",
    "handoff.dream.v1": "handoff",
    "prompt.dream.v1": "prompt",
}

_PENDING_KEY = "_powercontext_progress_pending"
_SAVEPOINTS_KEY = "_powercontext_progress_savepoints"
_OBSERVER_KEY = "_powercontext_progress_observer"
_CURRENT_COLLECTOR: ContextVar[ProgressCollector | None] = ContextVar("powercontext_progress_collector", default=None)
# Map active sync SQLAlchemy Connections to their pre-invalidation DBAPI info
# dict so rollback/savepoint hooks never re-resolve `connection.info` (which
# raises PendingRollbackError on an invalidated connection inside an active
# transaction).
_CONNECTION_INFO: WeakKeyDictionary[Any, dict[str, Any]] = WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class CursorProgress:
    """One Family's committed cursor advances and window-size histogram."""

    advances: int = 0
    distance: int = 0
    # Non-cumulative observation counts for WINDOW_BUCKETS plus +Inf.
    buckets: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ArtifactProgressDelta:
    """Bounded counters returned by one completed child Worker attempt."""

    cursors: tuple[tuple[str, CursorProgress], ...] = ()
    revisions: tuple[tuple[str, int], ...] = ()


class ProgressCollector:
    """Mutable accumulator for committed progress in one Worker process."""

    def __init__(self) -> None:
        self._cursors: dict[str, list[int]] = {}
        self._revisions: dict[str, int] = {}

    def record_cursor(self, family: str, distance: int) -> None:
        if distance <= 0 or not _valid_family(family):
            return
        values = self._cursors.setdefault(family, [0, 0, *([0] * (len(WINDOW_BUCKETS) + 1))])
        values[0] += 1
        values[1] += distance
        values[2 + _bucket_index(distance)] += 1

    def record_revisions(self, family: str, count: int) -> None:
        if count <= 0 or not _valid_family(family):
            return
        self._revisions[family] = self._revisions.get(family, 0) + count

    def add(self, delta: ArtifactProgressDelta) -> None:
        validated = validated_progress_delta(delta)
        if validated is None:
            return
        for family, cursor in validated.cursors:
            values = self._cursors.setdefault(family, [0, 0, *([0] * (len(WINDOW_BUCKETS) + 1))])
            values[0] += cursor.advances
            values[1] += cursor.distance
            for index, count in enumerate(cursor.buckets):
                values[2 + index] += count
        for family, count in validated.revisions:
            self._revisions[family] = self._revisions.get(family, 0) + count

    def snapshot(self) -> ArtifactProgressDelta:
        cursors = tuple(
            (
                family,
                CursorProgress(advances=values[0], distance=values[1], buckets=tuple(values[2:])),
            )
            for family, values in sorted(self._cursors.items())
            if values[0] > 0
        )
        revisions = tuple(sorted(self._revisions.items()))
        return ArtifactProgressDelta(cursors=cursors, revisions=revisions)


@contextmanager
def capture_progress() -> Any:
    """Capture commits in the current execution context for child-IPC reporting."""

    collector = ProgressCollector()
    token = _CURRENT_COLLECTOR.set(collector)
    try:
        yield collector
    finally:
        _CURRENT_COLLECTOR.reset(token)


def install_progress_events(engine: Engine) -> None:
    """Install transaction callbacks once on a SQLAlchemy sync Engine."""

    if event.contains(engine, "rollback", _rollback):
        return
    event.listen(engine, "savepoint", _savepoint)
    event.listen(engine, "release_savepoint", _release_savepoint)
    event.listen(engine, "rollback_savepoint", _rollback_savepoint)
    event.listen(engine, "rollback", _rollback)


def bind_progress_observer(connection: Any, observer: ProgressObserver | None) -> None:
    """Attach the observer to a newly checked-out connection and clear stale state."""

    info = _connection_info(connection, capture=True)
    if info is not None:
        info.pop(_PENDING_KEY, None)
        info.pop(_SAVEPOINTS_KEY, None)
        info[_OBSERVER_KEY] = observer


def progress_enabled(connection: Any) -> bool:
    """Whether this connection currently needs previous-cursor sequence data."""

    return _enabled(connection)


def record_cursor(connection: Any, binding_name: str, previous_sequence: int, sequence: int) -> None:
    """Buffer one actual forward journal movement, never an unchanged save."""

    distance = max(0, sequence - previous_sequence)
    if distance == 0:
        return
    info = _connection_info(connection, capture=True)
    if info is None or not _enabled_info(info):
        return
    family = CURSOR_BINDING_FAMILIES.get(binding_name, "other")
    _pending_info(info).append(("cursor", family, distance))


def record_revisions(connection: Any, families: list[str]) -> None:
    """Buffer immutable Artifact revision rows after their insert succeeds."""

    if not families:
        return
    info = _connection_info(connection, capture=True)
    if info is None or not _enabled_info(info):
        return
    counts: dict[str, int] = {}
    for family in families:
        normalized = family if _valid_family(family) else "other"
        counts[normalized] = counts.get(normalized, 0) + 1
    pending = _pending_info(info)
    pending.extend(("revision", family, count) for family, count in counts.items())


def _enabled(connection: Any) -> bool:
    info = _connection_info(connection)
    return _enabled_info(info)


def _enabled_info(info: dict[str, Any] | None) -> bool:
    return _CURRENT_COLLECTOR.get() is not None or (info is not None and info.get(_OBSERVER_KEY) is not None)


def _pending_info(info: dict[str, Any]) -> list[tuple[str, str, int]]:
    return info.setdefault(_PENDING_KEY, [])


def _savepoint(connection: Any, *_args: Any) -> None:
    info = _connection_info(connection, capture=True)
    if info is not None and _enabled_info(info):
        info.setdefault(_SAVEPOINTS_KEY, []).append(len(_pending_info(info)))


def _release_savepoint(connection: Any, *_args: Any) -> None:
    info = _connection_info(connection)
    if info is None:
        return
    savepoints = info.get(_SAVEPOINTS_KEY)
    if savepoints:
        savepoints.pop()


def _rollback_savepoint(connection: Any, *_args: Any) -> None:
    info = _connection_info(connection)
    if info is None:
        return
    savepoints = info.get(_SAVEPOINTS_KEY)
    pending = info.get(_PENDING_KEY)
    if savepoints and pending is not None:
        checkpoint = savepoints.pop()
        del pending[checkpoint:]


def _rollback(connection: Any, *_args: Any) -> None:
    discard_progress(connection)
    with suppress(TypeError):
        _CONNECTION_INFO.pop(_sync_connection(connection), None)


def discard_progress(target: Any) -> None:
    """Discard uncommitted observations after rollback or an uncertain commit."""

    info = _connection_info(target)
    if info is not None:
        info.pop(_PENDING_KEY, None)
        info.pop(_SAVEPOINTS_KEY, None)


def publish_progress(target: Any) -> None:
    """Publish only after the outermost database context has committed successfully."""

    info = _connection_info(target)
    if info is None:
        return
    pending = info.pop(_PENDING_KEY, [])
    info.pop(_SAVEPOINTS_KEY, None)
    if not pending:
        return
    collector = ProgressCollector()
    for kind, family, amount in pending:
        if kind == "cursor":
            collector.record_cursor(family, amount)
        else:
            collector.record_revisions(family, amount)
    delta = collector.snapshot()
    # A failed or malformed observation is deliberately undercounted rather than
    # changing the result of a committed business transaction, including during
    # startup or shutdown.
    with suppress(Exception):
        current = _CURRENT_COLLECTOR.get()
        if current is not None:
            current.add(delta)
            return
        observer = info.get(_OBSERVER_KEY)
        if observer is not None:
            observer(delta)


def _sync_connection(target: Any) -> Any:
    sync = getattr(target, "sync_connection", None)
    return sync if sync is not None else target


def _captured_info(sync: Any) -> dict[str, Any] | None:
    with suppress(TypeError):
        return _CONNECTION_INFO.get(sync)
    return None


def _connection_info(target: Any, *, capture: bool = False) -> dict[str, Any] | None:
    if isinstance(target, dict):
        return target
    sync = _sync_connection(target)
    if getattr(sync, "invalidated", False) or getattr(sync, "closed", False):
        return _captured_info(sync)
    try:
        info = getattr(sync, "info", None)
    except SQLAlchemyError:
        return _captured_info(sync)
    if not isinstance(info, dict):
        return _captured_info(sync)
    if capture:
        with suppress(TypeError):
            _CONNECTION_INFO[sync] = info
    return info


def _bucket_index(distance: int) -> int:
    for index, upper in enumerate(WINDOW_BUCKETS):
        if distance <= upper:
            return index
    return len(WINDOW_BUCKETS)


def validated_progress_delta(value: object) -> ArtifactProgressDelta | None:
    """Return a bounded canonical report, or reject the whole malformed report.

    Child IPC and custom launchers are protocol boundaries. Invalid entries must
    not create arbitrary Prometheus labels or partially mutate process counters.
    """

    if not isinstance(value, ArtifactProgressDelta):
        return None
    cursor_values: dict[str, list[int]] = {}
    revision_values: dict[str, int] = {}
    expected_buckets = len(WINDOW_BUCKETS) + 1
    try:
        for entry in value.cursors:
            family, cursor = entry
            if not isinstance(cursor, CursorProgress):
                return None
            advances, distance = cursor.advances, cursor.distance
            buckets = cursor.buckets
            if (
                type(advances) is not int
                or type(distance) is not int
                or advances <= 0
                or distance < advances
                or not isinstance(buckets, (tuple, list))
                or len(buckets) != expected_buckets
                or any(type(count) is not int or count < 0 for count in buckets)
                or sum(buckets) != advances
            ):
                return None
            normalized = family if isinstance(family, str) and _valid_family(family) else "other"
            values = cursor_values.setdefault(normalized, [0, 0, *([0] * expected_buckets)])
            values[0] += advances
            values[1] += distance
            for index, count in enumerate(buckets):
                values[2 + index] += count
        for family, count in value.revisions:
            if type(count) is not int or count <= 0:
                return None
            normalized = family if isinstance(family, str) and _valid_family(family) else "other"
            revision_values[normalized] = revision_values.get(normalized, 0) + count
    except (TypeError, ValueError):
        return None
    cursors = tuple(
        (
            family,
            CursorProgress(advances=values[0], distance=values[1], buckets=tuple(values[2:])),
        )
        for family, values in sorted(cursor_values.items())
    )
    revisions = tuple(sorted(revision_values.items()))
    return ArtifactProgressDelta(cursors=cursors, revisions=revisions)


def _valid_family(family: object) -> bool:
    return isinstance(family, str) and (
        family == "other"
        or (len(family) <= MAX_ARTIFACT_FAMILY_LENGTH and re.fullmatch(r"[a-z][a-z0-9-]*", family) is not None)
    )


ProgressObserver = Callable[[ArtifactProgressDelta], None]

__all__ = [
    "CURSOR_BINDING_FAMILIES",
    "WINDOW_BUCKETS",
    "ArtifactProgressDelta",
    "CursorProgress",
    "ProgressCollector",
    "ProgressObserver",
    "capture_progress",
    "discard_progress",
    "install_progress_events",
    "progress_enabled",
    "publish_progress",
    "record_cursor",
    "record_revisions",
    "validated_progress_delta",
]
