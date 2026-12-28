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

"""Topic Memory active-projection index contracts."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Protocol

from sqlalchemy import Table, and_, false, or_, select, true
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemory,
    TopicMemoryCapabilities,
    TopicMemoryProjection,
    TopicMemorySearchChannels,
    TopicMemorySearchRequest,
    TopicMemoryStorageInvariantError,
)
from powercontext.builtin.persistence.tables import TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE, TOPIC_MEMORY_ACTIVE_TOPICS_TABLE


class TopicMemoryIndex(Protocol):
    """Backend projection participating in the publication transaction."""

    capabilities: TopicMemoryCapabilities
    tables: tuple[Table, ...]

    async def initialize(self, connection: AsyncConnection, /) -> None: ...

    async def validate_current(
        self, connection: AsyncConnection, /, *, scope_ids: Sequence[str] | None = None
    ) -> None: ...

    async def replace(
        self,
        connection: AsyncConnection,
        scope_id: str,
        topic_ref: ArtifactRef,
        projection: TopicMemoryProjection,
        /,
    ) -> None: ...

    async def replace_many(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[ArtifactRef, TopicMemoryProjection]],
        /,
    ) -> None: ...

    async def search(
        self,
        connection: AsyncConnection,
        scope_id: str,
        request: TopicMemorySearchRequest,
        /,
    ) -> TopicMemorySearchChannels: ...


class NoTopicMemoryIndex:
    """Support exact audit reads without claiming searchable publication."""

    capabilities = TopicMemoryCapabilities(fts=False)
    tables: tuple[Table, ...] = ()

    async def initialize(self, _connection: AsyncConnection, /) -> None:
        pass

    async def validate_current(
        self, _connection: AsyncConnection, /, *, scope_ids: Sequence[str] | None = None
    ) -> None:
        pass

    async def replace(
        self,
        _connection: AsyncConnection,
        _scope_id: str,
        _topic_ref: ArtifactRef,
        _projection: TopicMemoryProjection,
        /,
    ) -> None:
        pass

    async def replace_many(
        self,
        _connection: AsyncConnection,
        _scope_id: str,
        _items: Sequence[tuple[ArtifactRef, TopicMemoryProjection]],
        /,
    ) -> None:
        pass

    async def search(
        self,
        _connection: AsyncConnection,
        _scope_id: str,
        _request: TopicMemorySearchRequest,
        /,
    ) -> TopicMemorySearchChannels:
        return TopicMemorySearchChannels()


class CompositeTopicMemoryIndex:
    """Compose one FTS adapter and an optional matching vector adapter."""

    def __init__(self, *indexes: TopicMemoryIndex) -> None:
        if any(not callable(getattr(index, "replace_many", None)) for index in indexes):
            raise ValueError("Topic Memory indexes must implement replace_many")  # noqa: TRY003
        self.indexes = indexes
        fts_indexes = tuple(index for index in indexes if index.capabilities.fts)
        vector_indexes = tuple(index for index in indexes if index.capabilities.vector)
        if len(fts_indexes) != 1 or len(vector_indexes) > 1:
            raise ValueError("Topic Memory requires exactly one FTS index and at most one vector index")  # noqa: TRY003
        profile = vector_indexes[0].capabilities.embedding_profile if vector_indexes else None
        self.capabilities = TopicMemoryCapabilities(
            fts=True,
            vector=bool(vector_indexes),
            hybrid=bool(vector_indexes),
            embedding_profile=profile,
        )
        self.tables = tuple(table for index in indexes for table in index.tables)

    async def initialize(self, connection: AsyncConnection, /) -> None:
        for index in self.indexes:
            await index.initialize(connection)

    async def validate_current(self, connection: AsyncConnection, /, *, scope_ids: Sequence[str] | None = None) -> None:
        for index in self.indexes:
            await index.validate_current(connection, scope_ids=scope_ids)

    async def replace(
        self,
        connection: AsyncConnection,
        scope_id: str,
        topic_ref: ArtifactRef,
        projection: TopicMemoryProjection,
        /,
    ) -> None:
        await self.replace_many(connection, scope_id, ((topic_ref, projection),))

    async def replace_many(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[ArtifactRef, TopicMemoryProjection]],
        /,
    ) -> None:
        for index in self.indexes:
            await index.replace_many(connection, scope_id, items)

    async def search(
        self,
        connection: AsyncConnection,
        scope_id: str,
        request: TopicMemorySearchRequest,
        /,
    ) -> TopicMemorySearchChannels:
        channels = TopicMemorySearchChannels()
        for index in self.indexes:
            result = await index.search(connection, scope_id, request)
            channels = TopicMemorySearchChannels(
                topic_fts=channels.topic_fts + result.topic_fts,
                topic_vector=channels.topic_vector + result.topic_vector,
                detail_fts=channels.detail_fts + result.detail_fts,
                detail_vector=channels.detail_vector + result.detail_vector,
                topic_fts_retrieved=_combine_retrieved(channels.topic_fts_retrieved, result.topic_fts_retrieved),
                topic_vector_retrieved=_combine_retrieved(
                    channels.topic_vector_retrieved,
                    result.topic_vector_retrieved,
                ),
                detail_fts_retrieved=_combine_retrieved(channels.detail_fts_retrieved, result.detail_fts_retrieved),
                detail_vector_retrieved=_combine_retrieved(
                    channels.detail_vector_retrieved,
                    result.detail_vector_retrieved,
                ),
                topic_fts_eligible=_combine_retrieved(channels.topic_fts_eligible, result.topic_fts_eligible),
                topic_vector_eligible=_combine_retrieved(
                    channels.topic_vector_eligible,
                    result.topic_vector_eligible,
                ),
                detail_fts_eligible=_combine_retrieved(channels.detail_fts_eligible, result.detail_fts_eligible),
                detail_vector_eligible=_combine_retrieved(
                    channels.detail_vector_eligible,
                    result.detail_vector_eligible,
                ),
            )
        return channels


def _combine_retrieved(left: int | None, right: int | None) -> int | None:
    if left is None and right is None:
        return None
    return (left or 0) + (right or 0)


async def validate_current_topic_vectors(
    connection: AsyncConnection,
    topic_vectors: Table,
    chunk_vectors: Table,
    fingerprint: str,
    *,
    scope_ids: Sequence[str] | None = None,
    topic_present: ColumnElement[bool] | None = None,
    chunk_present: ColumnElement[bool] | None = None,
) -> None:
    """Check current vector projections in one statement snapshot, including RC.

    Never carry an active Revision into a later query: publication removes its
    old projection atomically. Both directions of ordinal membership matter;
    equal counts alone would accept a missing ordinal replaced by an extra one.
    """

    active = TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.alias("active")
    expected = TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.alias("expected")
    expected_for_active = and_(
        expected.c.scope_id == active.c.scope_id,
        expected.c.family == active.c.family,
        expected.c.artifact_id == active.c.artifact_id,
        expected.c.revision == active.c.revision,
    )
    expected_for_vector = and_(
        expected.c.scope_id == chunk_vectors.c.scope_id,
        expected.c.artifact_id == chunk_vectors.c.artifact_id,
        expected.c.revision == chunk_vectors.c.revision,
        expected.c.chunk_ordinal == chunk_vectors.c.chunk_ordinal,
    )
    topic_complete = (
        select(topic_vectors.c.artifact_id)
        .where(
            topic_vectors.c.scope_id == active.c.scope_id,
            topic_vectors.c.artifact_id == active.c.artifact_id,
            topic_vectors.c.revision == active.c.revision,
            topic_vectors.c.profile_fingerprint == fingerprint,
            true() if topic_present is None else topic_present,
        )
        .correlate(active)
        .exists()
    )
    chunk_complete = (
        select(chunk_vectors.c.chunk_ordinal)
        .where(
            expected_for_vector,
            chunk_vectors.c.profile_fingerprint == fingerprint,
            true() if chunk_present is None else chunk_present,
        )
        .correlate(expected)
        .exists()
    )
    has_chunks = select(expected.c.chunk_ordinal).where(expected_for_active).correlate(active).exists()
    missing_chunk = (
        select(expected.c.chunk_ordinal).where(expected_for_active, ~chunk_complete).correlate(active).exists()
    )
    extra_chunk = (
        select(chunk_vectors.c.chunk_ordinal)
        .where(
            chunk_vectors.c.scope_id == active.c.scope_id,
            chunk_vectors.c.artifact_id == active.c.artifact_id,
            chunk_vectors.c.revision == active.c.revision,
            ~select(expected.c.chunk_ordinal).where(expected_for_vector).correlate(chunk_vectors).exists(),
        )
        .correlate(active)
        .exists()
    )
    from .vector_backfill_admission import permits_missing_vectors

    invalid_condition = or_(~topic_complete, ~has_chunks, missing_chunk, extra_chunk)
    if permits_missing_vectors("topic-memory"):
        # Absence is backfillable. A present vector must still name the exact
        # current revision/profile and have its backend helper entry.
        existing_topic = (
            select(topic_vectors.c.artifact_id)
            .where(topic_vectors.c.scope_id == active.c.scope_id, topic_vectors.c.artifact_id == active.c.artifact_id)
            .correlate(active)
            .exists()
        )
        invalid_chunk = (
            select(chunk_vectors.c.chunk_ordinal)
            .where(
                chunk_vectors.c.scope_id == active.c.scope_id,
                chunk_vectors.c.artifact_id == active.c.artifact_id,
                or_(
                    chunk_vectors.c.revision != active.c.revision,
                    chunk_vectors.c.profile_fingerprint != fingerprint,
                    false() if chunk_present is None else ~chunk_present,
                ),
            )
            .correlate(active)
            .exists()
        )
        invalid_condition = or_(~has_chunks, extra_chunk, existing_topic & ~topic_complete, invalid_chunk)
    statement = select(active.c.scope_id, active.c.artifact_id, active.c.revision).where(invalid_condition)
    if scope_ids is not None:
        statement = statement.where(active.c.scope_id.in_(scope_ids))
    invalid = (await connection.execute(statement.limit(1))).one_or_none()
    if invalid is not None:
        ref = ArtifactRef(
            family=TopicMemory.family, artifact_id=str(invalid.artifact_id), revision=int(invalid.revision)
        )
        raise TopicMemoryStorageInvariantError("incomplete-vector", (str(invalid.scope_id), ref))


def topic_memory_embedding_profile_fingerprint(profile: EmbeddingProfile, /) -> str:
    """Return the backend-independent identity of one immutable retrieval profile."""

    payload = (
        f"{profile.profile_id}\0{profile.model}\0{profile.dimension}\0{profile.distance}\0{profile.normalization}"
    ).encode()
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "CompositeTopicMemoryIndex",
    "NoTopicMemoryIndex",
    "TopicMemoryIndex",
    "topic_memory_embedding_profile_fingerprint",
]
