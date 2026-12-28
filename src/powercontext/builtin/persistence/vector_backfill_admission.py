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

from sqlalchemy import select

from .tables import VECTOR_BACKFILL_STATE_TABLE
from .vector_backfill import VECTOR_FAMILIES, VectorBackfillError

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


def vector_fingerprints(profile):
    from .atomic_memory_index import atomic_memory_profile_fingerprint
    from .experience_vectors import experience_profile_fingerprint
    from .topic_memory_index import topic_memory_embedding_profile_fingerprint

    return {
        "atomic-memory": atomic_memory_profile_fingerprint(profile),
        "topic-memory": topic_memory_embedding_profile_fingerprint(profile),
        "experience": experience_profile_fingerprint(profile),
    }


def pending_vector_families(connection, profile):
    """Called only after the registered draft layout has been admitted."""
    if profile is None:
        return ()
    expected = vector_fingerprints(profile)
    rows = connection.execute(select(VECTOR_BACKFILL_STATE_TABLE)).mappings().all()
    completed = set()
    for row in rows:
        if row["profile_fingerprint"] != expected[row["family"]]:
            raise VectorBackfillError("embedding_profile_mismatch")
        if row["status"] == "completed":
            completed.add(row["family"])
    return tuple(family for family in VECTOR_FAMILIES if family not in completed)
