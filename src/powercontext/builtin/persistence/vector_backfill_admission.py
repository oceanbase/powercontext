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

"""Narrow admission of absent historical vectors after registered storage preparation."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from sqlalchemy import select, table

from .atomic_memory_index_schema import ATOMIC_MEMORY_CURRENT_TABLE_NAME
from .tables import TOPIC_MEMORY_ACTIVE_TOPICS_TABLE, VECTOR_BACKFILL_STATE_TABLE
from .vector_backfill import VECTOR_FAMILIES, BackfillState, VectorBackfillError, VectorBackfillRepository

_pending: ContextVar[frozenset[str]] = ContextVar("pending_vector_admission", default=frozenset())


def permits_missing_vectors(family: str) -> bool:
    return family in _pending.get()


@contextmanager
def admit_pending_vectors(families):
    token = _pending.set(frozenset(families))
    try:
        yield
    finally:
        _pending.reset(token)


def _vector_state(connection, profile):
    if profile is None:
        return {}, {}
    from .atomic_memory_index import atomic_memory_profile_fingerprint
    from .topic_memory_index import topic_memory_embedding_profile_fingerprint

    expected = {
        "atomic-memory": atomic_memory_profile_fingerprint(profile),
        "topic-memory": topic_memory_embedding_profile_fingerprint(profile),
    }
    columns = VECTOR_BACKFILL_STATE_TABLE.c
    statuses = {}
    for family, fingerprint, status in connection.execute(
        select(columns.family, columns.profile_fingerprint, columns.status)
    ):
        if fingerprint != expected.get(family):
            raise VectorBackfillError("embedding_profile_mismatch")
        statuses[family] = status
    return expected, statuses


def pending_vector_families(connection, profile):
    """Called only after the registered draft layout has been admitted."""
    expected, statuses = _vector_state(connection, profile)
    return tuple(family for family in expected if statuses.get(family) != "completed")


def needs_vector_backfill_state(connection, profile) -> bool:
    """Ordinary startup only inspects the two task rows."""
    expected, statuses = _vector_state(connection, profile)
    return any(family not in statuses for family in expected)


def ensure_vector_backfill(connection, profile):
    """Register work in the caller's upgrade transaction, preserving all previous progress."""
    expected, statuses = _vector_state(connection, profile)
    for family in VECTOR_FAMILIES:
        if family not in expected or family in statuses:
            continue
        # Nonempty projections require the runtime's existing integrity checks.
        # Avoid a vector scan or model work while holding the migration lock.
        projection = (
            table(ATOMIC_MEMORY_CURRENT_TABLE_NAME) if family == "atomic-memory" else TOPIC_MEMORY_ACTIVE_TOPICS_TABLE
        )
        has_history = connection.scalar(select(1).select_from(projection).limit(1)) is not None
        state = BackfillState(
            family=family,
            profile_fingerprint=expected[family],
            status="running" if has_history else "completed",
            verified_at=None if has_history else datetime.now(UTC),
        )
        connection.execute(VectorBackfillRepository.create_statement(state))
        statuses[family] = state.status
    return tuple(family for family in expected if statuses[family] != "completed")
