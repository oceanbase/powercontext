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

from sqlalchemy import Table, and_, or_, select, true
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

    async def validate_current(self, connection: AsyncConnection, /) -> None: ...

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

    async def validate_current(self, _connection: AsyncConnection, /) -> None:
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
        fts_index = fts_indexes[0]
        self.capabilities = TopicMemoryCapabilities(
            fts=True,
            vector=bool(vector_indexes),
            hybrid=bool(vector_indexes),
            embedding_profile=profile,
            speculative_fts=bool(
                getattr(fts_index, "speculative_fts", False) and callable(getattr(fts_index, "snapshot_token", None))
            ),
        )
        self.tables = tuple(table for index in indexes for table in index.tables)

    async def initialize(self, connection: AsyncConnection, /) -> None:
        for index in self.indexes:
            await index.initialize(connection)

    async def validate_current(self, connection: AsyncConnection, /) -> None:
        for index in self.indexes:
            await index.validate_current(connection)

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

    async def snapshot_token(self, connection: AsyncConnection, scope_id: str, /) -> object:
        for index in self.indexes:
            token = getattr(index, "snapshot_token", None)
            if index.capabilities.fts and callable(token):
                return await token(connection, scope_id)
        return None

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
            channels = combine_topic_memory_channels(channels, result)
        return channels


def combine_topic_memory_channels(
    left: TopicMemorySearchChannels, right: TopicMemorySearchChannels
) -> TopicMemorySearchChannels:
    return TopicMemorySearchChannels(
        topic_fts=left.topic_fts + right.topic_fts,
        topic_vector=left.topic_vector + right.topic_vector,
        detail_fts=left.detail_fts + right.detail_fts,
        detail_vector=left.detail_vector + right.detail_vector,
        topic_fts_retrieved=_combine_retrieved(left.topic_fts_retrieved, right.topic_fts_retrieved),
        topic_vector_retrieved=_combine_retrieved(left.topic_vector_retrieved, right.topic_vector_retrieved),
        detail_fts_retrieved=_combine_retrieved(left.detail_fts_retrieved, right.detail_fts_retrieved),
        detail_vector_retrieved=_combine_retrieved(left.detail_vector_retrieved, right.detail_vector_retrieved),
        topic_fts_eligible=_combine_retrieved(left.topic_fts_eligible, right.topic_fts_eligible),
        topic_vector_eligible=_combine_retrieved(left.topic_vector_eligible, right.topic_vector_eligible),
        detail_fts_eligible=_combine_retrieved(left.detail_fts_eligible, right.detail_fts_eligible),
        detail_vector_eligible=_combine_retrieved(left.detail_vector_eligible, right.detail_vector_eligible),
    )


async def topic_memory_lexical_snapshot_token(connection: AsyncConnection, scope_id: str, /) -> object:
    """Enumerate active lexical projection identities for optimistic prefetch validation."""

    topics = tuple(
        (str(row[0]), int(row[1]))
        for row in await connection.execute(
            select(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id, TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision)
            .where(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id == scope_id)
            .order_by(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id)
        )
    )
    chunks = tuple(
        (str(row[0]), int(row[1]), int(row[2]))
        for row in await connection.execute(
            select(
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.revision,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.chunk_ordinal,
            )
            .where(TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.scope_id == scope_id)
            .order_by(
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.revision,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.chunk_ordinal,
            )
        )
    )
    return (topics, chunks)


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
    invalid = (
        await connection.execute(
            select(active.c.scope_id, active.c.artifact_id, active.c.revision)
            .where(or_(~topic_complete, ~has_chunks, missing_chunk, extra_chunk))
            .limit(1)
        )
    ).one_or_none()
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
