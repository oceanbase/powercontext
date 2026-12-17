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

"""Atomic Topic Memory publication and bounded current-head retrieval."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import and_, delete, func, insert, or_, select, tuple_, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactAddress, ArtifactRef
from powercontext.artifacts.fusion import RrfParameters
from powercontext.artifacts.search import ArtifactSearchContractError, ArtifactSearchMatch
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.artifacts.search import (
    DEFAULT_RECALL_CHANNEL_WEIGHTS,
    AdmissionCounts,
    AdmissionFloor,
    RecallChannelWeights,
    analyze_fts_query,
    analyze_text,
)
from powercontext.builtin.artifacts.topic_memory import (
    MAX_TOPIC_MEMORY_CHANNEL_CANDIDATES,
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    MAX_TOPIC_MEMORY_QUERY_TERMS,
    MAX_TOPIC_MEMORY_SEARCH_LIMIT,
    PublishedTopicMemory,
    TopicArtifactSearchRequest,
    TopicMemory,
    TopicMemoryBrowseCursor,
    TopicMemoryCapabilityError,
    TopicMemoryCurrentItem,
    TopicMemoryDraft,
    TopicMemoryProjection,
    TopicMemoryProjectionError,
    TopicMemorySearchChannels,
    TopicMemorySearchMode,
    TopicMemorySearchRequest,
    TopicMemorySearchResult,
    TopicMemoryStorageInvariantError,
    TopicMemoryUsedSearchMode,
    chunk_topic_memory_detail,
)
from powercontext.builtin.artifacts.topic_memory.fusion import _fuse_topic_memory_rankings
from powercontext.builtin.artifacts.topic_memory.search import topic_fusion_parameters, validate_topic_weights
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.errors import InvalidRepositoryArgumentError, RepositoryNotFoundError
from powercontext.builtin.persistence.sources import StoredSource
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    ARTIFACTS_TABLE,
    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE,
    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE,
    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE,
    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE,
)
from powercontext.builtin.persistence.tags import tag_predicate
from powercontext.builtin.persistence.topic_memory_index import (
    NoTopicMemoryIndex,
    TopicMemoryIndex,
    combine_topic_memory_channels,
    topic_memory_embedding_profile_fingerprint,
)
from powercontext.builtin.tags import TagFilter


@dataclass(frozen=True)
class TopicLexicalPrefetch:
    """Lexical channels read before query inference and their validated projection token."""

    channels: TopicMemorySearchChannels
    token: object
    query: str
    admission: AdmissionFloor | None
    candidate_limit: int


class TopicMemoryRepository:
    """Store complete searchable Topic Revisions through one caller transaction."""

    def __init__(
        self,
        *,
        artifacts: ArtifactRepository | None = None,
        index: TopicMemoryIndex | None = None,
        recall_channel_weights: RecallChannelWeights = DEFAULT_RECALL_CHANNEL_WEIGHTS,
    ) -> None:
        self.artifacts = ArtifactRepository((TopicMemory,)) if artifacts is None else artifacts
        self.index = NoTopicMemoryIndex() if index is None else index
        if not callable(getattr(self.index, "replace_many", None)):
            raise InvalidRepositoryArgumentError("index", "Topic Memory indexes must implement replace_many")
        self.recall_channel_weights = recall_channel_weights

    async def initialize(
        self, connection: AsyncConnection, /, *, configure_retrieval_shape: bool = True, validate_only: bool = False
    ) -> None:
        """Initialize indexes and reject incomplete historical Topic projections.

        Only deployment startup may configure an empty store. Workers must
        reuse an existing shape and fail closed if it is absent or mismatched.
        """

        missing_publication = (
            await connection.execute(
                select(
                    ARTIFACTS_TABLE.c.scope_id,
                    ARTIFACTS_TABLE.c.artifact_id,
                    ARTIFACTS_TABLE.c.revision,
                )
                .outerjoin(
                    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE,
                    (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == ARTIFACTS_TABLE.c.scope_id)
                    & (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.family == ARTIFACTS_TABLE.c.family)
                    & (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id == ARTIFACTS_TABLE.c.artifact_id)
                    & (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.revision == ARTIFACTS_TABLE.c.revision),
                )
                .where(
                    ARTIFACTS_TABLE.c.family == TopicMemory.family,
                    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id.is_(None),
                )
                .limit(1)
            )
        ).one_or_none()
        if missing_publication is not None:
            raise TopicMemoryStorageInvariantError("missing-publication", tuple(missing_publication))

        if configure_retrieval_shape and not validate_only:
            await self._ensure_retrieval_shape(connection, allow_empty_change=True)
        else:
            await self.check_retrieval_shape(connection)
        if not validate_only:
            await self.index.initialize(connection)

        orphan_active = (
            await connection.execute(
                select(
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id,
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id,
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision,
                )
                .outerjoin(
                    ARTIFACT_HEADS_TABLE,
                    (ARTIFACT_HEADS_TABLE.c.scope_id == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id)
                    & (ARTIFACT_HEADS_TABLE.c.family == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family)
                    & (ARTIFACT_HEADS_TABLE.c.artifact_id == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id)
                    & (ARTIFACT_HEADS_TABLE.c.revision == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision),
                )
                .where(ARTIFACT_HEADS_TABLE.c.artifact_id.is_(None))
                .limit(1)
            )
        ).one_or_none()
        if orphan_active is not None:
            raise TopicMemoryStorageInvariantError("active-topic-not-head", tuple(orphan_active))

        orphan_chunk = (
            await connection.execute(
                select(
                    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.scope_id,
                    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id,
                    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.revision,
                    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.chunk_ordinal,
                )
                .outerjoin(
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE,
                    (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id == TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.scope_id)
                    & (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family == TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.family)
                    & (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id == TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id)
                    & (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision == TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.revision),
                )
                .where(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id.is_(None))
                .limit(1)
            )
        ).one_or_none()
        if orphan_chunk is not None:
            raise TopicMemoryStorageInvariantError("active-chunk-not-head", tuple(orphan_chunk))

        # Check each Head and its chunks in the same statement snapshot. A
        # Worker may use READ COMMITTED (or SQLite legacy SELECT mode), where a
        # later query could otherwise see an already-replaced active Revision.
        chunk_count = (
            select(func.count())
            .select_from(TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE)
            .where(
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.scope_id == ARTIFACT_HEADS_TABLE.c.scope_id,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.family == ARTIFACT_HEADS_TABLE.c.family,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id == ARTIFACT_HEADS_TABLE.c.artifact_id,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.revision == ARTIFACT_HEADS_TABLE.c.revision,
            )
            .correlate(ARTIFACT_HEADS_TABLE)
            .scalar_subquery()
        )
        invalid_head = (
            (
                await connection.execute(
                    select(
                        ARTIFACT_HEADS_TABLE.c.scope_id,
                        ARTIFACT_HEADS_TABLE.c.artifact_id,
                        ARTIFACT_HEADS_TABLE.c.revision,
                        TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision.label("active_revision"),
                    )
                    .outerjoin(
                        TOPIC_MEMORY_ACTIVE_TOPICS_TABLE,
                        (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id == ARTIFACT_HEADS_TABLE.c.scope_id)
                        & (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family == ARTIFACT_HEADS_TABLE.c.family)
                        & (TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id == ARTIFACT_HEADS_TABLE.c.artifact_id),
                    )
                    .where(
                        ARTIFACT_HEADS_TABLE.c.family == TopicMemory.family,
                        or_(
                            TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision.is_(None),
                            TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision != ARTIFACT_HEADS_TABLE.c.revision,
                            chunk_count == 0,
                        ),
                    )
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        if invalid_head is not None:
            row = invalid_head
            ref = ArtifactRef(
                family=TopicMemory.family,
                artifact_id=str(row["artifact_id"]),
                revision=int(row["revision"]),
            )
            if row["active_revision"] is None or int(row["active_revision"]) != ref.revision:
                raise TopicMemoryStorageInvariantError("head-not-active", (str(row["scope_id"]), ref))
            raise TopicMemoryStorageInvariantError("missing-active-chunks", (str(row["scope_id"]), ref))

        await self.index.validate_current(connection)

        if not configure_retrieval_shape:
            await self.check_retrieval_shape(connection)

    async def publish_create(
        self,
        connection: AsyncConnection,
        scope_id: str,
        artifact_id: str,
        draft: TopicMemoryDraft,
        projection: TopicMemoryProjection,
        /,
    ) -> PublishedTopicMemory:
        """Create Revision 1 and activate every configured channel atomically."""

        return (await self.publish_creates(connection, scope_id, ((artifact_id, draft, projection),)))[0]

    async def publish_creates(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[str, TopicMemoryDraft, TopicMemoryProjection]],
        /,
        *,
        known_sources: Sequence[StoredSource] = (),
    ) -> tuple[PublishedTopicMemory, ...]:
        """Publish independent new Topics from one window with shared lineage and projection writes."""

        if not items:
            return ()
        projections = tuple(self._validate_projection(draft, projection) for _, draft, projection in items)
        await self._ensure_retrieval_shape(connection)
        source_repository = self.artifacts.source_repository
        source_read_set = None
        if source_repository is not None:
            source_read_set = await source_repository.preload(
                connection,
                scope_id,
                tuple(source for _, draft, _ in items for source in draft.sources),
                known=known_sources,
            )
        validated = []
        for artifact_id, draft, _ in items:
            validated.append(
                await self.artifacts.validate_lineage_sources(
                    connection,
                    scope_id,
                    ArtifactRef(family=TopicMemory.family, artifact_id=artifact_id, revision=1),
                    draft.sources,
                    source_read_set=source_read_set,
                )
            )
        created = await self.artifacts.create_many(
            connection,
            scope_id,
            tuple(
                (artifact_id, draft, source_check)
                for (artifact_id, draft, _), source_check in zip(items, validated, strict=True)
            ),
        )
        topics = []
        for artifact in created:
            if not isinstance(artifact, TopicMemory):
                raise TopicMemoryStorageInvariantError("artifact-type", artifact.as_ref())
            topics.append(artifact)
        published_at = await self._activate(connection, scope_id, tuple(zip(topics, projections, strict=True)))
        return tuple(
            PublishedTopicMemory(
                topic=topic,
                published_at=_aware_utc(published_at),
                is_current=True,
                current_artifact=topic.as_ref(),
            )
            for topic in topics
        )

    async def publish_revision(
        self,
        connection: AsyncConnection,
        scope_id: str,
        current: TopicMemory,
        draft: TopicMemoryDraft,
        projection: TopicMemoryProjection,
        /,
    ) -> PublishedTopicMemory:
        """CAS the current Head and atomically replace its complete active projection."""

        projection = self._validate_projection(draft, projection)
        await self._ensure_retrieval_shape(connection)
        previous = current.as_ref()
        if previous not in draft.artifacts:
            draft = draft.model_copy(update={"artifacts": (previous, *draft.artifacts)})
        topic = await self.artifacts.revise(connection, scope_id, current, draft)
        if not isinstance(topic, TopicMemory):
            raise TopicMemoryStorageInvariantError("artifact-type", topic.as_ref())
        published_at = await self._activate(connection, scope_id, ((topic, projection),))
        return PublishedTopicMemory(
            topic=topic,
            published_at=_aware_utc(published_at),
            is_current=True,
            current_artifact=topic.as_ref(),
        )

    async def publish_copy(
        self,
        connection: AsyncConnection,
        target_scope_id: str,
        target_artifact_id: str,
        source_address: ArtifactAddress,
        content_digest: str,
        projection: TopicMemoryProjection,
    ) -> TopicMemory:
        """Copy an exact published revision and activate its complete target state."""

        source = (await self.get_exact(connection, source_address.scope_id, source_address.artifact)).topic
        projection = self._validate_projection(TopicMemoryDraft(content=source.content), projection)
        topic = await self.artifacts.copy_exact(
            connection, target_scope_id, target_artifact_id, source_address, source, content_digest
        )
        if not isinstance(topic, TopicMemory):
            raise TopicMemoryStorageInvariantError("artifact-type", topic.as_ref())
        await self._activate(connection, target_scope_id, ((topic, projection),))
        return topic

    async def get_exact(
        self,
        connection: AsyncConnection,
        scope_id: str,
        ref: ArtifactRef,
        /,
    ) -> PublishedTopicMemory:
        """Read one exact immutable Revision even after its active Head changes."""

        return (await self.get_exact_many(connection, scope_id, (ref,)))[0]

    async def get_exact_many(
        self,
        connection: AsyncConnection,
        scope_id: str,
        refs: tuple[ArtifactRef, ...],
        /,
    ) -> tuple[PublishedTopicMemory, ...]:
        """Read exact revisions, publication evidence and active identities in bounded batches."""
        if any(ref.family != TopicMemory.family for ref in refs):
            raise InvalidRepositoryArgumentError("artifact_ref", "must reference topic-memory")
        if not refs:
            return ()
        await self.check_retrieval_shape(connection)
        topics = await self.artifacts.get_many(connection, scope_id, refs)
        publications, active = TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE, TOPIC_MEMORY_ACTIVE_TOPICS_TABLE
        keys = tuple(dict.fromkeys((ref.artifact_id, ref.revision) for ref in refs))
        published = {}
        for offset in range(0, len(keys), 100):
            rows = (
                await connection.execute(
                    select(
                        publications.c.artifact_id,
                        publications.c.revision,
                        publications.c.published_at,
                        active.c.revision.label("active_revision"),
                    )
                    .outerjoin(
                        active,
                        and_(
                            *(active.c[name] == publications.c[name] for name in ("scope_id", "family", "artifact_id"))
                        ),
                    )
                    .where(
                        publications.c.scope_id == scope_id,
                        publications.c.family == TopicMemory.family,
                        tuple_(publications.c.artifact_id, publications.c.revision).in_(keys[offset : offset + 100]),
                    )
                )
            ).mappings()
            published.update({(row["artifact_id"], row["revision"]): row for row in rows})
        result = []
        for ref, topic in zip(refs, topics, strict=True):
            if not isinstance(topic, TopicMemory):
                raise TopicMemoryStorageInvariantError("artifact-type", ref)
            row = published.get((ref.artifact_id, ref.revision))
            if row is None or not isinstance(row["published_at"], datetime):
                raise TopicMemoryStorageInvariantError("missing-publication", (scope_id, ref))
            if row["active_revision"] is None:
                raise TopicMemoryStorageInvariantError("missing-active-head", (scope_id, ref.artifact_id))
            current = ArtifactRef(
                family=TopicMemory.family, artifact_id=ref.artifact_id, revision=int(row["active_revision"])
            )
            result.append(
                PublishedTopicMemory(
                    topic=topic,
                    published_at=_aware_utc(row["published_at"]),
                    is_current=current == ref,
                    current_artifact=current,
                )
            )
        await self.check_retrieval_shape(connection)
        return tuple(result)

    async def browse_current(
        self,
        connection: AsyncConnection,
        scope_id: str,
        /,
        *,
        limit: int,
        after: TopicMemoryBrowseCursor | None = None,
        tag_filter: TagFilter | None = None,
    ) -> tuple[TopicMemoryCurrentItem, ...]:
        """Return an exclusive, bounded current-head page in stable publication order."""

        # Public readers cap pages at 100; one extra row determines whether a cursor is needed.
        if not 1 <= limit <= 101:
            raise InvalidRepositoryArgumentError("limit", "must be between 1 and 101")
        await self.check_retrieval_shape(connection)
        statement = (
            select(
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.title,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.summary,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.source_count,
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.published_at,
            )
            .join(
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE,
                (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id)
                & (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.family == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family)
                & (
                    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id
                    == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id
                )
                & (TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.revision == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision),
            )
            .join(
                ARTIFACT_HEADS_TABLE,
                (ARTIFACT_HEADS_TABLE.c.scope_id == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id)
                & (ARTIFACT_HEADS_TABLE.c.family == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family)
                & (ARTIFACT_HEADS_TABLE.c.artifact_id == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id)
                & (ARTIFACT_HEADS_TABLE.c.revision == TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision),
            )
            .where(
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id == scope_id,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.family == TopicMemory.family,
                ARTIFACT_HEADS_TABLE.c.merged_into_id.is_(None),
                ARTIFACT_HEADS_TABLE.c.lifecycle_state != "retired",
            )
        )
        if tag_filter is not None:
            statement = statement.where(
                tag_predicate(
                    scope_id,
                    TopicMemory.family,
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id,
                    "artifact",
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id,
                    tag_filter,
                )
            )
        if after is not None:
            boundary = _stored_utc(after.published_at)
            statement = statement.where(
                or_(
                    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.published_at < boundary,
                    and_(
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.published_at == boundary,
                        TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id > after.artifact_id,
                    ),
                    and_(
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.published_at == boundary,
                        TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id == after.artifact_id,
                        TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision < after.revision,
                    ),
                )
            )
        rows = (
            await connection.execute(
                statement.order_by(
                    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.published_at.desc(),
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id,
                    TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.revision.desc(),
                ).limit(limit)
            )
        ).mappings()
        await self.check_retrieval_shape(connection)
        return tuple(
            TopicMemoryCurrentItem(
                artifact_ref=ArtifactRef(
                    family=TopicMemory.family,
                    artifact_id=str(row["artifact_id"]),
                    revision=int(row["revision"]),
                ),
                title=str(row["title"]),
                summary=str(row["summary"]),
                published_at=_aware_utc(row["published_at"]),
                source_count=int(row["source_count"]),
            )
            for row in rows
        )

    async def prefetch_lexical(
        self,
        connection: AsyncConnection,
        scope_id: str,
        query: str,
        /,
        *,
        limit: int,
        admission: AdmissionFloor | None = None,
    ) -> TopicLexicalPrefetch:
        """Read only the lexical channels in the caller's snapshot for later validation."""

        if not 1 <= limit <= MAX_TOPIC_MEMORY_SEARCH_LIMIT:
            raise InvalidRepositoryArgumentError(
                "limit",
                f"must be between 1 and {MAX_TOPIC_MEMORY_SEARCH_LIMIT}",
            )
        if query != query.strip() or not query:
            raise InvalidRepositoryArgumentError("query", "must be a non-empty trimmed string")
        if len(query) > MAX_TOPIC_MEMORY_QUERY_LENGTH:
            raise InvalidRepositoryArgumentError(
                "query",
                f"must contain at most {MAX_TOPIC_MEMORY_QUERY_LENGTH} characters",
            )
        if len(set(analyze_text(query).split())) > MAX_TOPIC_MEMORY_QUERY_TERMS:
            raise InvalidRepositoryArgumentError(
                "query",
                f"must contain at most {MAX_TOPIC_MEMORY_QUERY_TERMS} distinct Analyzer terms",
            )
        candidate_limit = min(MAX_TOPIC_MEMORY_CHANNEL_CANDIDATES, max(limit * 4, 32))
        query_terms = tuple(sorted(set(analyze_fts_query(query).split())))
        await self.check_retrieval_shape(connection)
        if not query_terms:
            channels = TopicMemorySearchChannels()
        else:
            channels = await self.index.search(
                connection,
                scope_id,
                TopicMemorySearchRequest(
                    query=query,
                    analyzed_query=" ".join(query_terms),
                    candidate_limit=candidate_limit,
                    mode="fts",
                    admission=admission,
                ),
            )
        token_method = getattr(self.index, "snapshot_token", None)
        token = None if not callable(token_method) else await token_method(connection, scope_id)
        return TopicLexicalPrefetch(
            channels=channels,
            token=token,
            query=query,
            admission=admission,
            candidate_limit=candidate_limit,
        )

    async def search(
        self,
        connection: AsyncConnection,
        scope_id: str,
        query: str,
        /,
        *,
        limit: int,
        mode: TopicMemorySearchMode = "auto",
        query_vector: tuple[float, ...] | None = None,
        embedding_profile: EmbeddingProfile | None = None,
        admission: AdmissionFloor | None = None,
        artifact_request: TopicArtifactSearchRequest | None = None,
        lexical_prefetch: TopicLexicalPrefetch | None = None,
    ) -> TopicMemorySearchResult:
        """Search current complete projections and fuse two or four logical channels.

        The caller owns a consistent read snapshot across shape, channels and exact results.
        ``admission=None`` applies the historical fusion-time thresholds bit for bit.
        """

        if not 1 <= limit <= MAX_TOPIC_MEMORY_SEARCH_LIMIT:
            raise InvalidRepositoryArgumentError(
                "limit",
                f"must be between 1 and {MAX_TOPIC_MEMORY_SEARCH_LIMIT}",
            )
        if query != query.strip() or not query:
            raise InvalidRepositoryArgumentError("query", "must be a non-empty trimmed string")
        if len(query) > MAX_TOPIC_MEMORY_QUERY_LENGTH:
            raise InvalidRepositoryArgumentError(
                "query",
                f"must contain at most {MAX_TOPIC_MEMORY_QUERY_LENGTH} characters",
            )
        used_mode = self._select_mode(mode, query_vector, embedding_profile)
        if artifact_request is not None:
            admission = artifact_request.admission.as_floor()
        fusion = self._search_fusion_parameters(used_mode, artifact_request)
        query_terms: tuple[str, ...] = ()
        if used_mode in {"fts", "hybrid"}:
            if len(set(analyze_text(query).split())) > MAX_TOPIC_MEMORY_QUERY_TERMS:
                raise InvalidRepositoryArgumentError(
                    "query",
                    f"must contain at most {MAX_TOPIC_MEMORY_QUERY_TERMS} distinct Analyzer terms",
                )
            query_terms = tuple(sorted(set(analyze_fts_query(query).split())))
        query_vector = self._canonical_query_vector(used_mode, query_vector)
        await self.check_retrieval_shape(connection)
        if not query_terms and used_mode == "fts":
            return TopicMemorySearchResult(mode=used_mode)
        candidate_limit = min(MAX_TOPIC_MEMORY_CHANNEL_CANDIDATES, max(limit * 4, 32))
        request = TopicMemorySearchRequest(
            query=query,
            analyzed_query=" ".join(query_terms),
            candidate_limit=candidate_limit,
            mode=used_mode,
            query_vector=query_vector,
            embedding_profile=embedding_profile,
            admission=admission,
        )
        channels = await self._search_channels(
            connection,
            scope_id,
            request,
            query=query,
            admission=admission,
            candidate_limit=candidate_limit,
            used_mode=used_mode,
            lexical_prefetch=lexical_prefetch,
        )
        outcome = _fuse_topic_memory_rankings(
            query,
            channels,
            limit,
            mode=used_mode,
            admission=admission,
            fusion=fusion,
            min_score=None if artifact_request is None else artifact_request.min_score,
            include_scores=artifact_request is not None and artifact_request.include_scores,
        )
        artifacts: tuple[TopicMemory, ...] = ()
        if artifact_request is not None:
            try:
                artifacts = cast(
                    tuple[TopicMemory, ...],
                    await self.artifacts.get_many(
                        connection, scope_id, tuple(hit.artifact_ref for hit in outcome.hits)
                    ),
                )
            except RepositoryNotFoundError as error:
                raise ArtifactSearchContractError(TopicMemory.family, "selected exact Artifact is missing") from error
        return TopicMemorySearchResult(
            mode=used_mode,
            hits=outcome.hits,
            artifacts=artifacts,
            matches=tuple(
                ArtifactSearchMatch(hit.artifact_ref, cast(float, hit.retrieval_score), hit.channel_scores)
                for hit in outcome.hits
            )
            if artifact_request is not None
            else (),
            admission=AdmissionCounts(
                family=TopicMemory.family,
                scope_id=scope_id,
                retrieved=outcome.retrieved,
                admitted=outcome.admitted,
                rejected=outcome.rejected,
            ),
        )

    async def _search_channels(
        self,
        connection: AsyncConnection,
        scope_id: str,
        request: TopicMemorySearchRequest,
        /,
        *,
        query: str,
        admission: AdmissionFloor | None,
        candidate_limit: int,
        used_mode: TopicMemoryUsedSearchMode,
        lexical_prefetch: TopicLexicalPrefetch | None,
    ) -> TopicMemorySearchChannels:
        token_method = getattr(self.index, "snapshot_token", None)
        if (
            lexical_prefetch is not None
            and used_mode == "hybrid"
            and lexical_prefetch.query == query
            and lexical_prefetch.admission == admission
            and lexical_prefetch.candidate_limit == candidate_limit
            and callable(token_method)
            and await token_method(connection, scope_id) == lexical_prefetch.token
        ):
            vector_request = request.model_copy(update={"mode": "vector"})
            vector_channels = await self.index.search(connection, scope_id, vector_request)
            return combine_topic_memory_channels(lexical_prefetch.channels, vector_channels)
        return await self.index.search(connection, scope_id, request)

    async def _activate(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[TopicMemory, TopicMemoryProjection]],
    ) -> datetime:
        published_at = await database_utc_now(connection)
        await connection.execute(
            insert(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE),
            [
                {
                    "scope_id": scope_id,
                    "family": TopicMemory.family,
                    "artifact_id": topic.artifact_id,
                    "revision": topic.revision,
                    "published_at": published_at,
                }
                for topic, _ in items
            ],
        )
        await self._replace_current(connection, scope_id, items)
        return published_at

    async def rebuild_current(
        self,
        connection: AsyncConnection,
        scope_id: str,
        topic: TopicMemory,
        projection: TopicMemoryProjection,
        /,
    ) -> None:
        """Replace one current Topic Memory's target-local search projection."""

        projection = self._validate_projection(TopicMemoryDraft(content=topic.content), projection)
        ref = topic.as_ref()
        current_revision = await connection.scalar(
            select(ARTIFACT_HEADS_TABLE.c.revision).where(
                ARTIFACT_HEADS_TABLE.c.scope_id == scope_id,
                ARTIFACT_HEADS_TABLE.c.family == TopicMemory.family,
                ARTIFACT_HEADS_TABLE.c.artifact_id == ref.artifact_id,
            )
        )
        publication = await connection.scalar(
            select(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.revision).where(
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == scope_id,
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.family == TopicMemory.family,
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id == ref.artifact_id,
                TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.revision == ref.revision,
            )
        )
        if current_revision != ref.revision or publication != ref.revision:
            raise TopicMemoryStorageInvariantError("projection-source", (scope_id, ref))
        await self._replace_current(connection, scope_id, ((topic, projection),))

    async def _replace_current(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[TopicMemory, TopicMemoryProjection]],
    ) -> None:
        index_items = tuple((topic.as_ref(), projection) for topic, projection in items)
        await self.index.replace_many(connection, scope_id, index_items)
        ids = tuple(topic.artifact_id for topic, _ in items)
        await connection.execute(
            delete(TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE).where(
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.scope_id == scope_id,
                TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE.c.artifact_id.in_(ids),
            )
        )
        await connection.execute(
            delete(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE).where(
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.scope_id == scope_id,
                TOPIC_MEMORY_ACTIVE_TOPICS_TABLE.c.artifact_id.in_(ids),
            )
        )
        await connection.execute(
            insert(TOPIC_MEMORY_ACTIVE_TOPICS_TABLE),
            [
                {
                    "scope_id": scope_id,
                    "family": TopicMemory.family,
                    "artifact_id": topic.artifact_id,
                    "revision": topic.revision,
                    "title": topic.content.title,
                    "summary": topic.content.summary,
                    "searchable_text": projection.topic_searchable_text,
                    "source_count": len(topic.lineage.sources),
                }
                for topic, projection in items
            ],
        )
        chunks = [
            {
                "scope_id": scope_id,
                "family": TopicMemory.family,
                "artifact_id": topic.artifact_id,
                "revision": topic.revision,
                "chunk_ordinal": chunk.ordinal,
                "start_offset": chunk.start_offset,
                "end_offset": chunk.end_offset,
                "chunk_text": chunk.text,
                "searchable_text": analyze_text(chunk.text),
                "policy_version": chunk.policy_version,
            }
            for topic, projection in items
            for chunk in projection.chunks
        ]
        if chunks:
            await connection.execute(insert(TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE), chunks)

    def _validate_projection(
        self,
        draft: TopicMemoryDraft,
        projection: TopicMemoryProjection,
    ) -> TopicMemoryProjection:
        if projection.content != draft.content:
            raise TopicMemoryProjectionError("content")
        if projection.chunks != chunk_topic_memory_detail(draft.content.detail):
            raise TopicMemoryProjectionError("chunks")
        if projection.topic_searchable_text != analyze_text(f"{draft.content.title}\n{draft.content.summary}"):
            raise TopicMemoryProjectionError("lexical")
        capabilities = self.index.capabilities
        if not capabilities.fts:
            raise TopicMemoryProjectionError("fts")
        return self._canonical_vector_projection(projection)

    def _canonical_vector_projection(self, projection: TopicMemoryProjection) -> TopicMemoryProjection:
        capabilities = self.index.capabilities
        has_vectors = projection.topic_embedding is not None or bool(projection.chunk_embeddings)
        if not capabilities.vector:
            if has_vectors or projection.embedding_profile is not None:
                raise TopicMemoryProjectionError("vector-unconfigured")
            return projection
        if projection.topic_embedding is None or len(projection.chunk_embeddings) != len(projection.chunks):
            raise TopicMemoryProjectionError("vector-incomplete")
        if projection.embedding_profile != capabilities.embedding_profile:
            raise TopicMemoryProjectionError("embedding-profile")
        profile = capabilities.embedding_profile
        if profile is None:
            raise TopicMemoryProjectionError("embedding-profile")
        try:
            topic_embedding = canonical_embedding(
                projection.topic_embedding,
                dimension=profile.dimension,
                normalization=profile.normalization,
            )
            chunk_embeddings = tuple(
                canonical_embedding(
                    embedding,
                    dimension=profile.dimension,
                    normalization=profile.normalization,
                )
                for embedding in projection.chunk_embeddings
            )
        except ValueError:
            raise TopicMemoryProjectionError("embedding-values") from None
        return projection.model_copy(
            update={
                "topic_embedding": topic_embedding,
                "chunk_embeddings": chunk_embeddings,
            }
        )

    def _configured_retrieval_shape(self) -> tuple[str, str | None]:
        capabilities = self.index.capabilities
        shape = "hybrid" if capabilities.vector else "fts"
        profile = capabilities.embedding_profile
        fingerprint = None if profile is None else topic_memory_embedding_profile_fingerprint(profile)
        return shape, fingerprint

    def _require_retrieval_shape(self, stored_shape: str, stored_fingerprint: str | None) -> None:
        shape, fingerprint = self._configured_retrieval_shape()
        if (stored_shape, stored_fingerprint) != (shape, fingerprint):
            stored_label = stored_shape if stored_fingerprint is None else f"{stored_shape}:{stored_fingerprint[:12]}"
            configured_label = shape if fingerprint is None else f"{shape}:{fingerprint[:12]}"
            raise TopicMemoryCapabilityError(
                "retrieval-shape",
                f"database requires {stored_label}; runtime configured {configured_label}",
            )

    async def check_retrieval_shape(self, connection: AsyncConnection) -> None:
        """Verify the configured retrieval shape against its stored singleton."""

        # Reads must neither initialize/reconfigure the store nor take its write
        # lock. Search holds a snapshot; other reads check again after hydration
        # because legacy SQLite SELECT need not begin one. A published Topic
        # freezes the shape, preventing results from being labeled with another
        # profile's startup capabilities.
        if not self.index.capabilities.fts:
            return
        stored = (
            await connection.execute(
                select(
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape,
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.profile_fingerprint,
                ).where(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.singleton == 1)
            )
        ).one_or_none()
        if stored is None:
            raise TopicMemoryStorageInvariantError("missing-retrieval-shape", 1)
        self._require_retrieval_shape(str(stored[0]), None if stored[1] is None else str(stored[1]))

    async def _ensure_retrieval_shape(self, connection: AsyncConnection, *, allow_empty_change: bool = False) -> None:
        if not self.index.capabilities.fts:
            return
        shape, fingerprint = self._configured_retrieval_shape()
        # Serialize empty-store reconfiguration with publication. An already
        # open runtime must not publish its old shape after another one changes
        # it. SQLite needs a write lock; SELECT FOR UPDATE is a no-op there.
        await connection.execute(
            update(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE)
            .where(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.singleton == 1)
            .values(shape=TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape)
        )
        stored = (
            await connection.execute(
                select(
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape,
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.profile_fingerprint,
                )
                .where(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.singleton == 1)
                .with_for_update()
            )
        ).one_or_none()
        if stored is None:
            existing = int(
                await connection.scalar(
                    select(func.count())
                    .select_from(ARTIFACTS_TABLE)
                    .where(ARTIFACTS_TABLE.c.family == TopicMemory.family)
                )
                or 0
            )
            if existing:
                raise TopicMemoryStorageInvariantError("missing-retrieval-shape", existing)
            values = {
                "singleton": 1,
                "shape": shape,
                "profile_fingerprint": fingerprint,
            }
            if connection.dialect.name == "sqlite":
                statement = sqlite_insert(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE).values(**values).on_conflict_do_nothing()
            elif connection.dialect.name == "mysql":
                statement = mysql_insert(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE).values(**values).prefix_with("IGNORE")
            else:
                statement = insert(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE).values(**values)
            await connection.execute(statement)
            stored = (
                await connection.execute(
                    select(
                        TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape,
                        TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.profile_fingerprint,
                    ).where(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.singleton == 1)
                )
            ).one_or_none()
            if stored is None:
                raise TopicMemoryStorageInvariantError("missing-retrieval-shape", 1)
        stored_shape = str(stored[0])
        stored_fingerprint = None if stored[1] is None else str(stored[1])
        if (stored_shape, stored_fingerprint) != (shape, fingerprint):
            if allow_empty_change:
                # A locking read sees publications committed before we obtained
                # the shape lock even on MySQL REPEATABLE READ connections.
                existing = await connection.scalar(
                    select(ARTIFACTS_TABLE.c.artifact_id)
                    .where(ARTIFACTS_TABLE.c.family == TopicMemory.family)
                    .limit(1)
                    .with_for_update()
                )
                if existing is None:
                    await connection.execute(
                        update(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE)
                        .where(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.singleton == 1)
                        .values(shape=shape, profile_fingerprint=fingerprint)
                    )
                    return
            self._require_retrieval_shape(stored_shape, stored_fingerprint)

    def _select_mode(
        self,
        mode: TopicMemorySearchMode,
        query_vector: object,
        embedding_profile: object,
    ) -> TopicMemoryUsedSearchMode:
        capabilities = self.index.capabilities
        selected = "hybrid" if mode == "auto" and capabilities.hybrid and query_vector is not None else mode
        if selected == "auto":
            selected = "fts"
        if selected in {"vector", "hybrid"}:
            if not capabilities.vector:
                raise TopicMemoryCapabilityError(selected)
            if query_vector is None or embedding_profile != capabilities.embedding_profile:
                raise TopicMemoryCapabilityError("embedding-profile")
        if selected not in {"fts", "vector", "hybrid"}:
            raise TopicMemoryCapabilityError(selected)
        return selected

    def _search_fusion_parameters(
        self,
        mode: TopicMemoryUsedSearchMode,
        request: TopicArtifactSearchRequest | None,
    ) -> RrfParameters | None:
        """Use an explicit request policy or the deployment's hybrid default."""

        if request is not None and request.fusion is not None:
            params = topic_fusion_parameters(request.fusion)
        elif mode == "hybrid":
            params = RrfParameters(
                weights={
                    "topic_fts": self.recall_channel_weights.fts,
                    "detail_fts": self.recall_channel_weights.fts,
                    "topic_vector": self.recall_channel_weights.vector,
                    "detail_vector": self.recall_channel_weights.vector,
                }
            )
        else:
            return None
        validate_topic_weights(mode, params)
        return params

    def _canonical_query_vector(
        self,
        mode: TopicMemoryUsedSearchMode,
        query_vector: tuple[float, ...] | None,
    ) -> tuple[float, ...] | None:
        if mode == "fts":
            return None
        profile = self.index.capabilities.embedding_profile
        if profile is None or query_vector is None:
            raise TopicMemoryCapabilityError("embedding-profile")
        try:
            return canonical_embedding(
                query_vector,
                dimension=profile.dimension,
                normalization=profile.normalization,
            )
        except ValueError:
            raise TopicMemoryCapabilityError("embedding-vector", "query vector is invalid") from None


def _aware_utc(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TopicMemoryStorageInvariantError("publication-time", value)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _stored_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


__all__ = ["TopicMemoryRepository"]
