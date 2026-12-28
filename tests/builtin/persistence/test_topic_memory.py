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

from __future__ import annotations

import asyncio
import sqlite3
import struct
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Table, delete, event, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.artifacts.fusion import FusionSelection
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.search import AdmissionFloor, RecallChannelWeights, fts_match_query
from powercontext.builtin.artifacts.topic_memory import (
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    MAX_TOPIC_MEMORY_SEARCH_LIMIT,
    TOPIC_MEMORY_CHUNK_MAX_COUNT,
    TopicArtifactSearchRequest,
    TopicMemory,
    TopicMemoryBrowseCursor,
    TopicMemoryCapabilities,
    TopicMemoryCapabilityError,
    TopicMemoryChannelHit,
    TopicMemoryChunk,
    TopicMemoryContent,
    TopicMemoryDraft,
    TopicMemoryProjection,
    TopicMemoryProjectionError,
    TopicMemorySearchChannels,
    TopicMemorySearchRequest,
    TopicMemorySearchResult,
    TopicMemoryStorageInvariantError,
    prepare_topic_memory_projection,
)
from powercontext.builtin.persistence.artifact_readers import TopicMemoryArtifactListReader
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.errors import InvalidRepositoryArgumentError
from powercontext.builtin.persistence.family_management import FamilyManagementWriterRegistry
from powercontext.builtin.persistence.records import RelationalRecordService
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite import topic_memory_index as sqlite_topic_memory_index
from powercontext.builtin.persistence.sqlite.topic_memory_index import (
    SQLITE_TOPIC_MEMORY_FTS_MARKER_TABLE,
    SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE,
    SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE,
    SQLiteTopicMemoryFTSIndex,
    SQLiteTopicMemoryVectorIndex,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACTS_TABLE,
    BUILTIN_TABLES,
    TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE,
    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE,
    TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE,
)
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.persistence.topic_memory_index import (
    CompositeTopicMemoryIndex,
    TopicMemoryIndex,
    topic_memory_embedding_profile_fingerprint,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingFailureReason,
    ProcessingStage,
    classify_processing_error,
)
from powercontext.builtin.records import InvalidBaseAccessRequestError
from powercontext.sources import SourceMaterialization, SourceRef
from tests.builtin.persistence.contract import SOURCE_ADAPTERS, NoteSource


class _SwitchableIndex:
    def __init__(self, delegate: TopicMemoryIndex) -> None:
        self.delegate = delegate
        self.capabilities = delegate.capabilities
        self.tables = delegate.tables
        self.fail_replace = False

    async def initialize(self, connection: AsyncConnection, /) -> None:
        await self.delegate.initialize(connection)

    async def validate_current(self, connection: AsyncConnection, /, *, scope_ids: Sequence[str] | None = None) -> None:
        await self.delegate.validate_current(connection, scope_ids=scope_ids)

    async def replace(
        self,
        connection: AsyncConnection,
        scope_id: str,
        topic_ref: ArtifactRef,
        projection: TopicMemoryProjection,
        /,
    ) -> None:
        await self.delegate.replace(connection, scope_id, topic_ref, projection)
        if self.fail_replace:
            raise RuntimeError("injected projection failure")  # noqa: TRY003

    async def replace_many(
        self,
        connection: AsyncConnection,
        scope_id: str,
        items: Sequence[tuple[ArtifactRef, TopicMemoryProjection]],
        /,
    ) -> None:
        await self.delegate.replace_many(connection, scope_id, items)
        if self.fail_replace:
            raise RuntimeError("injected projection failure")  # noqa: TRY003

    async def search(
        self,
        connection: AsyncConnection,
        scope_id: str,
        request: TopicMemorySearchRequest,
        /,
    ) -> TopicMemorySearchChannels:
        return await self.delegate.search(connection, scope_id, request)


def _content(label: str, detail_term: str) -> TopicMemoryContent:
    return TopicMemoryContent(
        title=f"{label} recovery",
        summary=f"{label} leader state is durable.",
        detail=f"# {label}\n\nThe searchable detail contains {detail_term} evidence.",
    )


def _draft(
    content: TopicMemoryContent,
    *,
    sources: tuple[SourceRef, ...] = (),
    artifacts: tuple[ArtifactRef, ...] = (),
) -> TopicMemoryDraft:
    return TopicMemoryDraft(content=content, sources=sources, artifacts=artifacts)


def _fts_index() -> CompositeTopicMemoryIndex:
    return CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex())


def test_public_topic_search_keeps_signed_fts_metadata_and_exact_artifacts() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                content = _content("Needle", "needle")
                publication = await repository.publish_create(
                    connection, "scope-a", "topic-1", _draft(content), prepare_topic_memory_projection(content)
                )
                plain = await repository.search(
                    connection,
                    "scope-a",
                    "needle",
                    limit=10,
                    artifact_request=TopicArtifactSearchRequest(query="needle"),
                )
                scored = await repository.search(
                    connection,
                    "scope-a",
                    "needle",
                    limit=10,
                    artifact_request=TopicArtifactSearchRequest(query="needle", include_scores=True),
                )
                legacy = await repository.search(connection, "scope-a", "needle", limit=10)
                empty = await repository.search(
                    connection, "empty", "needle", limit=10, artifact_request=TopicArtifactSearchRequest(query="needle")
                )
            assert tuple(hit.artifact_ref for hit in plain.hits) == tuple(hit.artifact_ref for hit in scored.hits)
            assert plain.artifacts is not None
            assert plain.artifacts[0] == publication.topic
            assert plain.artifacts[0].as_ref() == scored.matches[0].artifact_ref
            assert tuple(hit.artifact_ref for hit in legacy.hits) == tuple(hit.artifact_ref for hit in plain.hits)
            assert empty.artifacts == ()
            assert plain.matches[0].channel_scores is None
            assert scored.matches[0].channel_scores is not None
            assert scored.matches[0].channel_scores["topic_fts"].raw < 0
            assert scored.matches[0].channel_scores["topic_fts"].metric == "sqlite_bm25"
            assert scored.matches[0].channel_scores["detail_fts"].raw < 0

    asyncio.run(scenario())


def test_topic_search_deployment_weights_change_results_and_request_fusion_replaces_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    embedding_profile = EmbeddingProfile(profile_id="topic-test-v1", model="test", dimension=2)
    lexical_ref = ArtifactRef(family="topic-memory", artifact_id="lexical", revision=1)
    semantic_ref = ArtifactRef(family="topic-memory", artifact_id="semantic", revision=1)
    channels = TopicMemorySearchChannels(
        topic_fts=(
            TopicMemoryChannelHit(
                artifact_ref=lexical_ref,
                title="Needle lexical topic",
                summary="Needle lexical evidence",
                channel="topic_fts",
            ),
        ),
        topic_vector=(
            TopicMemoryChannelHit(
                artifact_ref=semantic_ref,
                title="Semantic topic",
                summary="Semantic evidence",
                channel="topic_vector",
                distance=0.1,
            ),
        ),
    )

    class StaticIndex:
        capabilities = TopicMemoryCapabilities(
            fts=True,
            vector=True,
            hybrid=True,
            embedding_profile=embedding_profile,
        )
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
            return channels

    topics = {
        ref.artifact_id: TopicMemory(
            artifact_id=ref.artifact_id,
            revision=ref.revision,
            content=TopicMemoryContent(title=ref.artifact_id, summary="Evidence", detail="Evidence detail"),
        )
        for ref in (lexical_ref, semantic_ref)
    }
    default_repository = TopicMemoryRepository(index=StaticIndex())
    equal_repository = TopicMemoryRepository(
        index=StaticIndex(),
        recall_channel_weights=RecallChannelWeights(fts=1.0, vector=1.0),
    )
    fts_weighted_repository = TopicMemoryRepository(
        index=StaticIndex(),
        recall_channel_weights=RecallChannelWeights(fts=3.0, vector=1.0),
    )
    vector_weighted_repository = TopicMemoryRepository(
        index=StaticIndex(),
        recall_channel_weights=RecallChannelWeights(fts=1.0, vector=3.0),
    )

    async def get_topics(_connection: AsyncConnection, _scope_id: str, refs) -> tuple[TopicMemory, ...]:
        return tuple(topics[ref.artifact_id] for ref in refs)

    for repository in (
        default_repository,
        equal_repository,
        fts_weighted_repository,
        vector_weighted_repository,
    ):
        monkeypatch.setattr(repository.artifacts, "get_many", get_topics)

    async def scenario() -> None:
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            await default_repository.initialize(connection)

            async def search(
                repository: TopicMemoryRepository,
                *,
                artifact_request: TopicArtifactSearchRequest | None = None,
            ) -> TopicMemorySearchResult:
                return await repository.search(
                    connection,
                    "scope-a",
                    "needle",
                    limit=2,
                    mode="hybrid",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                    artifact_request=artifact_request,
                )

            default_result = await search(default_repository)
            equal_result = await search(equal_repository)
            fts_weighted_result = await search(fts_weighted_repository)
            vector_weighted_result = await search(vector_weighted_repository)
            request_weighted_result = await search(
                fts_weighted_repository,
                artifact_request=TopicArtifactSearchRequest(
                    query="needle",
                    mode="hybrid",
                    fusion=FusionSelection(
                        method="rrf",
                        params={
                            "weights": {
                                "topic_vector": 3.0,
                                "detail_vector": 3.0,
                            }
                        },
                    ),
                ),
            )

        default_scores = {hit.artifact_ref.artifact_id: hit.score for hit in default_result.hits}
        equal_scores = {hit.artifact_ref.artifact_id: hit.score for hit in equal_result.hits}
        fts_weighted_scores = {hit.artifact_ref.artifact_id: hit.score for hit in fts_weighted_result.hits}
        vector_weighted_scores = {hit.artifact_ref.artifact_id: hit.score for hit in vector_weighted_result.hits}
        request_weighted_scores = {hit.artifact_ref.artifact_id: hit.score for hit in request_weighted_result.hits}

        assert default_result.hits == equal_result.hits
        assert default_scores == {"lexical": 25.0, "semantic": 25.0}
        assert equal_scores == default_scores
        assert tuple(hit.artifact_ref for hit in fts_weighted_result.hits) == (lexical_ref, semantic_ref)
        assert fts_weighted_scores == {"lexical": 37.5, "semantic": 12.5}
        assert tuple(hit.artifact_ref for hit in vector_weighted_result.hits) == (semantic_ref, lexical_ref)
        assert vector_weighted_scores == {"lexical": 12.5, "semantic": 37.5}
        assert tuple(hit.artifact_ref for hit in request_weighted_result.hits) == (semantic_ref, lexical_ref)
        assert request_weighted_scores == vector_weighted_scores

    asyncio.run(scenario())


def test_public_topic_missing_selected_exact_revision_is_a_contract_failure(monkeypatch) -> None:
    from powercontext.artifacts.search import ArtifactSearchContractError
    from powercontext.builtin.artifacts.topic_memory import TopicArtifactSearchRequest
    from powercontext.builtin.persistence.errors import RepositoryNotFoundError

    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await repository.initialize(connection)
            content = _content("Needle", "needle")
            await repository.publish_create(
                connection, "scope-a", "topic-1", _draft(content), prepare_topic_memory_projection(content)
            )

            async def missing(connection, scope, ref):
                raise RepositoryNotFoundError("artifact", ref)

            monkeypatch.setattr(repository.artifacts, "get_many", missing)
            legacy = await repository.search(connection, "scope-a", "needle", limit=10)
            assert len(legacy.hits) == 1
            with pytest.raises(ArtifactSearchContractError):
                await repository.search(
                    connection,
                    "scope-a",
                    "needle",
                    limit=10,
                    artifact_request=TopicArtifactSearchRequest(query="needle"),
                )

    asyncio.run(scenario())


def test_public_topic_detail_score_belongs_to_the_selected_representative_chunk() -> None:
    from powercontext.builtin.artifacts.topic_memory import TopicArtifactSearchRequest

    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        content = TopicMemoryContent(
            title="Evidence", summary="Detailed search", detail="alpha " * 400 + "\n\n" + "alpha beta gamma " * 40
        )
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(
                    connection, "scope-a", "topic", _draft(content), prepare_topic_memory_projection(content)
                )
                query = "alpha beta gamma"
                channels = await index.search(
                    connection,
                    "scope-a",
                    TopicMemorySearchRequest(query=query, analyzed_query=query, candidate_limit=32, mode="fts"),
                )
                row_scores = (
                    await connection.execute(
                        text(
                            "SELECT chunk_ordinal, bm25(pc_topic_memory_chunk_fts) AS raw_score FROM pc_topic_memory_chunk_fts WHERE pc_topic_memory_chunk_fts MATCH :query AND scope_id = :scope"
                        ),
                        {"query": fts_match_query(query), "scope": "scope-a"},
                    )
                ).mappings()
                actual_scores = {int(row["chunk_ordinal"]): float(row["raw_score"]) for row in row_scores}
                scored = await repository.search(
                    connection,
                    "scope-a",
                    query,
                    limit=10,
                    artifact_request=TopicArtifactSearchRequest(query=query, include_scores=True),
                )
            representative = channels.detail_fts[0]
            assert representative.chunk_text is not None
            assert representative.chunk_ordinal is not None
            assert scored.matches[0].channel_scores is not None
            assert "beta" in representative.chunk_text and "gamma" in representative.chunk_text
            assert representative.raw_score == actual_scores[representative.chunk_ordinal]
            assert scored.matches[0].channel_scores["detail_fts"].raw == representative.raw_score

    asyncio.run(scenario())


def test_public_topic_vector_metadata_keeps_actual_l2_distance_and_direction() -> None:
    from powercontext.builtin.artifacts.topic_memory import TopicArtifactSearchRequest

    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(profile_id="topic-v1", model="test", dimension=2)
        index = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding_profile))
        repository = TopicMemoryRepository(index=index)
        content = _content("Vector", "detail")
        base = prepare_topic_memory_projection(content)
        projection = base.model_copy(
            update={
                "topic_embedding": (0.8, 0.6),
                "chunk_embeddings": tuple((1.0, 0.0) for _ in base.chunks),
                "embedding_profile": embedding_profile,
            }
        )
        async with SQLiteProfile.open(
            SQLiteConfig(), tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(connection, "scope-a", "topic", _draft(content), projection)
                request = TopicArtifactSearchRequest(query="semantic", mode="vector", include_scores=True)
                channels = await index.search(
                    connection,
                    "scope-a",
                    TopicMemorySearchRequest(
                        query="semantic",
                        candidate_limit=32,
                        mode="vector",
                        query_vector=(1.0, 0.0),
                        embedding_profile=embedding_profile,
                    ),
                )
                result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic",
                    limit=10,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                    artifact_request=request,
                )
            metadata = result.matches[0].channel_scores
            assert metadata is not None
            assert metadata["topic_vector"].raw == channels.topic_vector[0].distance
            assert metadata["detail_vector"].raw == 0.0
            assert metadata["topic_vector"].metric == "l2_distance"
            assert metadata["topic_vector"].higher_is_better is False
            assert "topic_fts" not in metadata

    asyncio.run(scenario())


def test_publication_retains_exact_revisions_and_searches_only_the_current_scope_head() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        sources = SourceRepository(SOURCE_ADAPTERS)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="note-1",
                        materialization=SourceMaterialization.CAPTURED,
                        body="Topic evidence",
                    ),
                )

            first_content = _content("Legacy", "saffron")
            first_draft = _draft(first_content, sources=(source.ref,))
            async with profile.database.transaction() as connection:
                first = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-1",
                    first_draft,
                    prepare_topic_memory_projection(first_content),
                )

            second_content = _content("Current", "zircon")
            second_draft = _draft(
                second_content,
                sources=(source.ref,),
                artifacts=(first.topic.as_ref(),),
            )
            async with profile.database.transaction() as connection:
                second = await repository.publish_revision(
                    connection,
                    "scope-a",
                    first.topic,
                    second_draft,
                    prepare_topic_memory_projection(second_content),
                )

            other_content = _content("Other", "zircon")
            async with profile.database.transaction() as connection:
                await repository.publish_create(
                    connection,
                    "scope-b",
                    "topic-other",
                    _draft(other_content),
                    prepare_topic_memory_projection(other_content),
                )

            async with profile.database.transaction() as connection:
                old = await repository.get_exact(connection, "scope-a", first.topic.as_ref())
                current = await repository.get_exact(connection, "scope-a", second.topic.as_ref())
                batch = await repository.get_exact_many(
                    connection, "scope-a", (second.topic.as_ref(), first.topic.as_ref(), second.topic.as_ref())
                )
                browse = await repository.browse_current(connection, "scope-a", limit=10)
                old_search = await repository.search(connection, "scope-a", "saffron", limit=10)
                current_search = await repository.search(connection, "scope-a", "zircon", limit=10)
                publications = int(
                    await connection.scalar(
                        select(func.count())
                        .select_from(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE)
                        .where(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == "scope-a")
                    )
                    or 0
                )

            assert old.topic == first.topic
            assert old.published_at.tzinfo == UTC
            assert not old.is_current
            assert old.current_artifact == second.topic.as_ref()
            assert current.is_current
            assert batch == (current, old, current)
            assert current.topic.lineage.sources == (source.ref,)
            assert current.topic.lineage.artifacts == (first.topic.as_ref(),)
            assert tuple(item.artifact_ref for item in browse) == (second.topic.as_ref(),)
            assert browse[0].source_count == 1
            assert old_search.hits == ()
            assert tuple(hit.artifact_ref for hit in current_search.hits) == (second.topic.as_ref(),)
            assert "detail_fts" in current_search.hits[0].matched_by
            assert publications == 2

    asyncio.run(scenario())


def test_revision_publication_records_the_exact_previous_head_in_lineage() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            first_content = _content("First", "amber")
            second_content = _content("Second", "cobalt")
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                first = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-1",
                    _draft(first_content),
                    prepare_topic_memory_projection(first_content),
                )
                second = await repository.publish_revision(
                    connection,
                    "scope-a",
                    first.topic,
                    _draft(second_content),
                    prepare_topic_memory_projection(second_content),
                )

            assert second.topic.lineage.artifacts == (first.topic.as_ref(),)

    asyncio.run(scenario())


def test_current_browse_uses_stable_exclusive_keyset_order() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for artifact_id in ("topic-c", "topic-a", "topic-b"):
                    content = _content(artifact_id, artifact_id)
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        artifact_id,
                        _draft(content),
                        prepare_topic_memory_projection(content),
                    )
                frozen_time = datetime(2026, 9, 5, 3, 4, 5, tzinfo=UTC)
                await connection.execute(
                    update(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE).values(published_at=frozen_time)
                )

            async with profile.database.transaction() as connection:
                first_page = await repository.browse_current(connection, "scope-a", limit=2)
                boundary = first_page[-1]
                second_page = await repository.browse_current(
                    connection,
                    "scope-a",
                    limit=2,
                    after=TopicMemoryBrowseCursor(
                        published_at=boundary.published_at,
                        artifact_id=boundary.artifact_ref.artifact_id,
                        revision=boundary.artifact_ref.revision,
                    ),
                )

            assert [item.artifact_ref.artifact_id for item in first_page] == ["topic-a", "topic-b"]
            assert [item.artifact_ref.artifact_id for item in second_page] == ["topic-c"]

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", [1, 100])
def test_standard_artifact_list_adapts_topic_memory_metadata_and_cursor(limit: int) -> None:
    async def scenario() -> None:
        index = _fts_index()
        sources = SourceRepository(SOURCE_ADAPTERS)
        artifacts = ArtifactRepository((TopicMemory,), sources=sources)
        repository = TopicMemoryRepository(artifacts=artifacts, index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            records = RelationalRecordService(
                profile.database,
                sources,
                artifacts,
                FamilyManagementWriterRegistry(()),
                cursor_secret=b"topic-memory-list-test-secret",
                topic_memory_list_reader=TopicMemoryArtifactListReader(
                    database=profile.database,
                    artifacts=artifacts,
                    topics=repository,
                ),
            )
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="note-1",
                        materialization=SourceMaterialization.CAPTURED,
                        body="Topic evidence",
                    ),
                )
                older = _content("Older", "amber")
                newer = _content("Newer", "cobalt")
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-older",
                    _draft(older, sources=(source.ref,)),
                    prepare_topic_memory_projection(older),
                )
                for number in range(limit):
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        "topic-newer" if number == 0 else f"topic-newer-{number:03d}",
                        _draft(newer, sources=(source.ref,)),
                        prepare_topic_memory_projection(newer),
                    )
                await connection.execute(
                    update(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE)
                    .where(
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == "scope-a",
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id == "topic-older",
                    )
                    .values(published_at=datetime(2026, 9, 5, 3, 4, 5, tzinfo=UTC))
                )
                await connection.execute(
                    update(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE)
                    .where(
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == "scope-a",
                        TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id != "topic-older",
                    )
                    .values(published_at=datetime(2026, 9, 6, 3, 4, 5, tzinfo=UTC))
                )

            first_page = await records.query_artifacts("scope-a", TopicMemory.family, limit=limit, cursor=None)
            second_page = await records.query_artifacts(
                "scope-a",
                TopicMemory.family,
                limit=limit,
                cursor=first_page.next_cursor,
            )

            with pytest.raises(InvalidBaseAccessRequestError):
                await records.query_artifacts("scope-a", TopicMemory.family, limit=101, cursor=None)

        assert len(first_page.items) == limit
        assert len({item.artifact_id for item in first_page.items}) == limit
        assert first_page.next_cursor is not None
        assert first_page.items[0].artifact_id == "topic-newer"
        assert first_page.items[0].title == "Newer recovery"
        assert first_page.items[0].summary == "Newer leader state is durable."
        assert first_page.items[0].published_at == datetime(2026, 9, 6, 3, 4, 5, tzinfo=UTC)
        assert first_page.items[0].source_count == 1
        assert [item.artifact_id for item in second_page.items] == ["topic-older"]
        assert second_page.next_cursor is None

    asyncio.run(scenario())


@pytest.mark.parametrize("term_count", [1_001, 1_100])
def test_fts_search_rejects_queries_above_the_distinct_analyzer_term_limit(term_count: int) -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        query = " ".join(f"t{position:x}" for position in range(term_count))
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await repository.initialize(connection)
            with pytest.raises(InvalidRepositoryArgumentError, match="at most 64 distinct Analyzer terms"):
                await repository.search(connection, "scope-a", query, limit=10)

    asyncio.run(scenario())


def test_fts_search_bounds_query_length_and_deduplicates_repeated_terms() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            content = _content("Repeated", "needle")
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-repeated",
                    _draft(content),
                    prepare_topic_memory_projection(content),
                )

            async with profile.database.transaction() as connection:
                repeated_query = ("needle " * 1_000).strip()
                repeated = await repository.search(
                    connection,
                    "scope-a",
                    repeated_query,
                    limit=1,
                )
                for repetitions in (20_000, 100_000):
                    with pytest.raises(InvalidRepositoryArgumentError, match="at most 8192 characters"):
                        await repository.search(
                            connection,
                            "scope-a",
                            ("needle " * repetitions).strip(),
                            limit=1,
                        )

            assert tuple(hit.artifact_ref.artifact_id for hit in repeated.hits) == ("topic-repeated",)
            assert len(repeated_query) <= MAX_TOPIC_MEMORY_QUERY_LENGTH
            assert fts_match_query(repeated_query) == '"needle"'

    asyncio.run(scenario())


def test_search_returns_the_full_public_candidate_limit() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for position in range(MAX_TOPIC_MEMORY_SEARCH_LIMIT):
                    content = _content(f"Topic {position}", "needle")
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        f"topic-{position:02d}",
                        _draft(content),
                        prepare_topic_memory_projection(content),
                    )

            async with profile.database.transaction() as connection:
                result = await repository.search(
                    connection,
                    "scope-a",
                    "needle",
                    limit=MAX_TOPIC_MEMORY_SEARCH_LIMIT,
                )

            assert len(result.hits) == MAX_TOPIC_MEMORY_SEARCH_LIMIT

    asyncio.run(scenario())


def test_topic_memory_search_threads_lowered_fts_floor_into_the_backend() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                content = _content("Single term", "alpha")
                published = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-1",
                    _draft(content),
                    prepare_topic_memory_projection(content),
                )

            async with profile.database.transaction() as connection:
                default = await repository.search(connection, "scope-a", "alpha beta gamma", limit=10)
                lowered = await repository.search(
                    connection,
                    "scope-a",
                    "alpha beta gamma",
                    limit=10,
                    admission=AdmissionFloor(lexical_coverage=0.0, lexical_min_matched_terms=1),
                )

        assert default.hits == ()
        assert default.admission is not None
        assert default.admission.retrieved >= 1
        assert default.admission.admitted == 0
        assert tuple(hit.artifact_ref for hit in lowered.hits) == (published.topic.as_ref(),)
        assert lowered.admission is not None
        assert lowered.admission.retrieved >= lowered.admission.admitted == 1

    asyncio.run(scenario())


def test_default_topic_memory_search_preserves_eligible_candidates_before_truncating_the_pool() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for position in range(60):
                    content = TopicMemoryContent(
                        title=f"Alpha distractor {position}",
                        summary="alpha single-term distractor",
                        detail="unrelated detail",
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        f"topic-alpha-distractor-{position:02d}",
                        _draft(content),
                        prepare_topic_memory_projection(content),
                    )
                for position in range(60):
                    content = TopicMemoryContent(
                        title=f"Beta distractor {position}",
                        summary="beta single-term distractor",
                        detail="unrelated detail",
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        f"topic-beta-distractor-{position:02d}",
                        _draft(content),
                        prepare_topic_memory_projection(content),
                    )
                target = TopicMemoryContent(
                    title="Target",
                    summary="alpha beta " + ("long summary filler " * 50),
                    detail="unrelated detail",
                )
                published = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-target",
                    _draft(target),
                    prepare_topic_memory_projection(target),
                )

            async with profile.database.transaction() as connection:
                result = await repository.search(connection, "scope-a", "alpha beta gamma", limit=8)

        assert tuple(hit.artifact_ref for hit in result.hits) == (published.topic.as_ref(),)
        assert result.admission is not None
        assert result.admission.admitted > 0
        assert result.admission.rejected is not None and result.admission.rejected > 0

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", [21, 25, 30, 100])
def test_search_rejects_limits_above_the_public_search_contract(limit: int) -> None:
    async def scenario() -> None:
        repository = TopicMemoryRepository(index=_fts_index())
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            with pytest.raises(InvalidRepositoryArgumentError, match="must be between 1 and 20"):
                await repository.search(connection, "scope-a", "bounded", limit=limit)

    asyncio.run(scenario())


def test_failed_projection_replace_rolls_back_revision_head_publication_and_fts_switch() -> None:
    async def scenario() -> None:
        index = _SwitchableIndex(_fts_index())
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            original_content = _content("Original", "amber")
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                original = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-1",
                    _draft(original_content),
                    prepare_topic_memory_projection(original_content),
                )

            index.fail_replace = True
            revised_content = _content("Revised", "cobalt")
            with pytest.raises(RuntimeError, match="injected projection failure"):
                async with profile.database.transaction() as connection:
                    await repository.publish_revision(
                        connection,
                        "scope-a",
                        original.topic,
                        _draft(revised_content),
                        prepare_topic_memory_projection(revised_content),
                    )
            index.fail_replace = False

            async with profile.database.transaction() as connection:
                latest = await repository.get_exact(connection, "scope-a", original.topic.as_ref())
                amber = await repository.search(connection, "scope-a", "amber", limit=10)
                cobalt = await repository.search(connection, "scope-a", "cobalt", limit=10)
                revision_count = int(
                    await connection.scalar(
                        select(func.count())
                        .select_from(ARTIFACTS_TABLE)
                        .where(
                            ARTIFACTS_TABLE.c.scope_id == "scope-a",
                            ARTIFACTS_TABLE.c.family == TopicMemory.family,
                            ARTIFACTS_TABLE.c.artifact_id == "topic-1",
                        )
                    )
                    or 0
                )
                publication_count = int(
                    await connection.scalar(
                        select(func.count())
                        .select_from(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE)
                        .where(
                            TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.scope_id == "scope-a",
                            TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE.c.artifact_id == "topic-1",
                        )
                    )
                    or 0
                )

            assert latest.is_current
            assert latest.current_artifact.revision == 1
            assert amber.hits[0].artifact_ref.revision == 1
            assert cobalt.hits == ()
            assert revision_count == publication_count == 1

    asyncio.run(scenario())


def test_detail_fts_limits_distinct_topics_after_selecting_each_best_chunk() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            heavy = TopicMemoryContent(
                title="Heavy recovery",
                summary="Many repeated detail matches.",
                detail="needle " * 13_000,
            )
            light = TopicMemoryContent(
                title="Light recovery",
                summary="One relevant detail match.",
                detail=f"{'unrelated ' * 120}needle",
            )
            assert len(prepare_topic_memory_projection(heavy).chunks) > 50
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for artifact_id, content in (("topic-heavy", heavy), ("topic-light", light)):
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        artifact_id,
                        _draft(content),
                        prepare_topic_memory_projection(content),
                    )

            async with profile.database.transaction() as connection:
                result = await repository.search(connection, "scope-a", "needle", limit=2)

            assert {hit.artifact_ref.artifact_id for hit in result.hits} == {"topic-heavy", "topic-light"}
            assert all(hit.matched_by == ("detail_fts",) for hit in result.hits)

    asyncio.run(scenario())


def test_detail_fts_applies_analyzer_coverage_before_collapsing_each_topic() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        target = TopicMemoryContent(
            title="Target recovery",
            summary="The qualifying evidence is in the second chunk.",
            detail=f"{'alpha ' * 170}\n\n{'beta gamma ' * 95}",
        )
        assert len(prepare_topic_memory_projection(target).chunks) == 2
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-target",
                    _draft(target),
                    prepare_topic_memory_projection(target),
                )
                for position in range(12):
                    distractor = TopicMemoryContent(
                        title=f"Distractor {position}",
                        summary="Common terms lower their lexical selectivity.",
                        detail="beta gamma " * 40,
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        f"topic-distractor-{position}",
                        _draft(distractor),
                        prepare_topic_memory_projection(distractor),
                    )

            async with profile.database.transaction() as connection:
                result = await repository.search(
                    connection,
                    "scope-a",
                    "alpha beta gamma delta",
                    limit=20,
                )

            target_hit = next(hit for hit in result.hits if hit.artifact_ref.artifact_id == "topic-target")
            assert target_hit.snippet is not None
            assert "beta gamma" in target_hit.snippet

    asyncio.run(scenario())


@pytest.mark.parametrize("term", ["x" * 500, "ß" * 500], ids=["ascii", "casefold-expansion"])
@pytest.mark.parametrize("surrounding", [False, True])
def test_detail_fts_snippet_handles_a_term_longer_than_the_excerpt(term: str, surrounding: bool) -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        detail = f"ordinary {term} ordinary" if surrounding else term
        content = TopicMemoryContent(title="Long token", summary="Bounded excerpt", detail=detail)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(
                    connection, "scope-a", "long-token", _draft(content), prepare_topic_memory_projection(content)
                )
            async with profile.database.transaction() as connection:
                result = await repository.search(connection, "scope-a", term, limit=1)
                if surrounding:
                    ordinary = await repository.search(connection, "scope-a", "ordinary", limit=1)
                    assert len(ordinary.hits) == 1
            assert len(result.hits) == 1
            hit = result.hits[0]
            assert hit.artifact_ref.artifact_id == "long-token"
            assert hit.matched_by == ("detail_fts",)
            assert hit.snippet is not None
            assert 0 < len(hit.snippet) <= 480
            assert term[:100] in hit.snippet
            assert hit.snippet.strip("…") in detail

    asyncio.run(scenario())


def test_publish_rejects_noncanonical_chunks_and_lexical_text_before_writes() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        content = TopicMemoryContent(
            title="Canonical projection",
            summary="Publication validates rebuildable fields.",
            detail="A" * 2_000,
        )
        canonical = prepare_topic_memory_projection(content)
        malformed = (
            TopicMemoryProjection(
                content=content,
                chunks=canonical.chunks[:-1],
                topic_searchable_text=canonical.topic_searchable_text,
            ),
            TopicMemoryProjection(
                content=content,
                chunks=(
                    TopicMemoryChunk(ordinal=0, start_offset=0, end_offset=900, text=content.detail[:900]),
                    TopicMemoryChunk(ordinal=1, start_offset=1_100, end_offset=2_000, text=content.detail[1_100:]),
                ),
                topic_searchable_text=canonical.topic_searchable_text,
            ),
            TopicMemoryProjection(
                content=content,
                chunks=(
                    TopicMemoryChunk(ordinal=0, start_offset=0, end_offset=1_200, text=content.detail[:1_200]),
                    TopicMemoryChunk(ordinal=1, start_offset=1_000, end_offset=2_000, text=content.detail[1_000:]),
                ),
                topic_searchable_text=canonical.topic_searchable_text,
            ),
            canonical.model_copy(update={"topic_searchable_text": f"{canonical.topic_searchable_text} forged"}),
        )
        expected_codes = ("chunks", "chunks", "chunks", "lexical")
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for position, (projection, code) in enumerate(zip(malformed, expected_codes, strict=True)):
                    with pytest.raises(TopicMemoryProjectionError, match=r"canonical|Analyzer") as caught:
                        await repository.publish_create(
                            connection,
                            "scope-a",
                            f"topic-{position}",
                            _draft(content),
                            projection,
                        )
                    assert caught.value.code == code
                artifact_count = int(await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) or 0)
                publication_count = int(
                    await connection.scalar(select(func.count()).select_from(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE))
                    or 0
                )

            assert artifact_count == publication_count == 0

    asyncio.run(scenario())


def test_empty_topic_database_allows_embedding_configuration_changes(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'empty-topics.db'}")
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1", model="test", dimension=2, distance="l2", normalization="unit"
        )
        indexes = (
            _fts_index(),
            CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding_profile)),
            CompositeTopicMemoryIndex(
                SQLiteTopicMemoryFTSIndex(),
                SQLiteTopicMemoryVectorIndex(embedding_profile.model_copy(update={"profile_id": "topic-test-v2"})),
            ),
            _fts_index(),
        )
        for index in indexes:
            async with (
                SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables, load_vector_extension=True) as profile,
                profile.database.transaction() as connection,
            ):
                await TopicMemoryRepository(index=index).initialize(connection)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "missing_table", [None, "pc_topic_memory_topic_fts", "pc_topic_memory_chunk_fts", "pc_topic_memory_fts_index"]
)
def test_sqlite_fts_reopen_preserves_search_without_reindexing(tmp_path: Path, missing_table: str | None) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fts-reopen.db'}")
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with (
            SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await repository.initialize(connection)
            content = _content("Peer", "survives")
            await repository.publish_create(
                connection, "scope-b", "peer-topic", _draft(content), prepare_topic_memory_projection(content)
            )
            if missing_table is not None:
                await connection.exec_driver_sql(f"DROP TABLE {missing_table}")
        async with (
            SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            # Test index idempotency separately from the repository's shape
            # fence, which deliberately obtains a write lock during startup.
            before = await connection.scalar(text("SELECT total_changes()"))
            await index.initialize(connection)
            if missing_table is None:
                assert await connection.scalar(text("SELECT total_changes()")) == before
            await repository.initialize(connection)
            result = await repository.search(connection, "scope-b", "survives", limit=10)
            assert [hit.artifact_ref.artifact_id for hit in result.hits] == ["peer-topic"]

    asyncio.run(scenario())


_SHARED_FTS_REQUEST = TopicMemorySearchRequest(query="shared amber", candidate_limit=20, mode="fts")


async def _publish_shared_topics(
    repository: TopicMemoryRepository, connection: AsyncConnection, scope_ids: Sequence[str], count: int
) -> dict[tuple[str, str], TopicMemory]:
    topics = {}
    for scope_id in scope_ids:
        for position in range(count):
            content = _content(f"Shared {scope_id} {position}", "amber")
            published = await repository.publish_create(
                connection, scope_id, f"topic-{position}", _draft(content), prepare_topic_memory_projection(content)
            )
            topics[scope_id, f"topic-{position}"] = published.topic
    return topics


async def _revise_shared_topic(
    repository: TopicMemoryRepository, connection: AsyncConnection, scope_id: str, current: TopicMemory
) -> TopicMemory:
    content = _content(f"Shared {scope_id} {current.artifact_id} r{current.revision + 1}", "amber")
    draft = _draft(content, artifacts=(current.as_ref(),))
    published = await repository.publish_revision(
        connection, scope_id, current, draft, prepare_topic_memory_projection(content)
    )
    return published.topic


def _fts_refs(channels: TopicMemorySearchChannels) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    return (
        sorted((hit.artifact_ref.artifact_id, hit.artifact_ref.revision) for hit in channels.topic_fts),
        sorted((hit.artifact_ref.artifact_id, hit.artifact_ref.revision) for hit in channels.detail_fts),
    )


def _ranked_fts(channels: TopicMemorySearchChannels) -> tuple[object, ...]:
    # bm25 statistics span the whole table, so another Scope's writes may move
    # raw scores; ranked identities and admission counts must not change.
    return (
        tuple((hit.artifact_ref, hit.chunk_ordinal, hit.chunk_text) for hit in channels.topic_fts),
        tuple((hit.artifact_ref, hit.chunk_ordinal, hit.chunk_text) for hit in channels.detail_fts),
        channels.topic_fts_retrieved,
        channels.detail_fts_retrieved,
        channels.topic_fts_eligible,
        channels.detail_fts_eligible,
    )


async def _assert_scope_rowid_ranges(connection: AsyncConnection, scope_ids: Sequence[str]) -> None:
    # Range bounds, not the scope_id filter, are what keep FTS5 from reading
    # other Scopes, so each test Scope's range must hold exactly its own rows.
    for statement in (
        "SELECT rowid, scope_id FROM pc_topic_memory_topic_fts",
        "SELECT rowid, scope_id FROM pc_topic_memory_chunk_fts",
    ):
        rows = (await connection.exec_driver_sql(statement)).all()
        for scope_id in scope_ids:
            first, last = sqlite_topic_memory_index._scope_rowid_range(scope_id)
            own = {rowid for rowid, owner in rows if owner == scope_id}
            assert own
            assert own == {rowid for rowid, _ in rows if first <= rowid <= last}


def test_sqlite_fts_replacements_leave_other_scopes_results_unchanged(tmp_path: Path) -> None:
    async def scenario() -> None:
        index = SQLiteTopicMemoryFTSIndex()
        repository = TopicMemoryRepository(index=CompositeTopicMemoryIndex(index))
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fts-scopes.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                topics = await _publish_shared_topics(repository, connection, ("scope-a", "scope-b"), 3)
                other_before = await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)
            for _ in range(3):
                for artifact_id in ("topic-0", "topic-2"):
                    async with profile.database.transaction() as connection:
                        topics["scope-a", artifact_id] = await _revise_shared_topic(
                            repository, connection, "scope-a", topics["scope-a", artifact_id]
                        )
            async with profile.database.transaction() as connection:
                other_after = await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)
                revised = await index.search(connection, "scope-a", _SHARED_FTS_REQUEST)
                await _assert_scope_rowid_ranges(connection, ("scope-a", "scope-b"))

        assert _ranked_fts(other_after) == _ranked_fts(other_before)
        assert _fts_refs(revised) == ([("topic-0", 4), ("topic-1", 1), ("topic-2", 4)],) * 2
        assert revised.topic_fts_retrieved == revised.detail_fts_retrieved == 3

    asyncio.run(scenario())


def test_sqlite_fts_version_1_database_stays_searchable_before_and_after_upgrade(tmp_path: Path) -> None:
    async def scenario() -> None:
        index = SQLiteTopicMemoryFTSIndex()
        repository = TopicMemoryRepository(index=CompositeTopicMemoryIndex(index))
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fts-v1.db'}")
        async with SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                topics = await _publish_shared_topics(repository, connection, ("scope-a", "scope-b"), 2)
                expected = {
                    scope_id: await index.search(connection, scope_id, _SHARED_FTS_REQUEST)
                    for scope_id in ("scope-a", "scope-b")
                }
                # Version 1 numbered every Scope's rows from one global sequence.
                for statement in (
                    "CREATE TEMP TABLE v1_topics AS SELECT * FROM pc_topic_memory_topic_fts",
                    "CREATE TEMP TABLE v1_chunks AS SELECT * FROM pc_topic_memory_chunk_fts",
                    "DELETE FROM pc_topic_memory_topic_fts",
                    "DELETE FROM pc_topic_memory_chunk_fts",
                    "INSERT INTO pc_topic_memory_topic_fts SELECT * FROM v1_topics",
                    "INSERT INTO pc_topic_memory_chunk_fts SELECT * FROM v1_chunks",
                ):
                    await connection.exec_driver_sql(statement)
                await connection.execute(update(SQLITE_TOPIC_MEMORY_FTS_MARKER_TABLE).values(schema_version=1))
            async with profile.database.transaction() as connection:
                # Managed startup validates only, so version-1 rows must stay usable unconverted.
                for scope_id, channels in expected.items():
                    assert await index.search(connection, scope_id, _SHARED_FTS_REQUEST) == channels
                topics["scope-a", "topic-0"] = await _revise_shared_topic(
                    repository, connection, "scope-a", topics["scope-a", "topic-0"]
                )
                assert (
                    _fts_refs(await index.search(connection, "scope-a", _SHARED_FTS_REQUEST))
                    == ([("topic-0", 2), ("topic-1", 1)],) * 2
                )
                assert _ranked_fts(await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)) == _ranked_fts(
                    expected["scope-b"]
                )
        async with (
            SQLiteProfile.open(config, tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await repository.initialize(connection)
            await _assert_scope_rowid_ranges(connection, ("scope-a", "scope-b"))
            upgraded = await index.search(connection, "scope-a", _SHARED_FTS_REQUEST)
            assert _ranked_fts(await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)) == _ranked_fts(
                expected["scope-b"]
            )
            topics["scope-a", "topic-1"] = await _revise_shared_topic(
                repository, connection, "scope-a", topics["scope-a", "topic-1"]
            )
            assert (
                _fts_refs(await index.search(connection, "scope-a", _SHARED_FTS_REQUEST))
                == ([("topic-0", 2), ("topic-1", 2)],) * 2
            )
            await _assert_scope_rowid_ranges(connection, ("scope-a", "scope-b"))
            assert _ranked_fts(await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)) == _ranked_fts(
                expected["scope-b"]
            )
        assert _fts_refs(upgraded) == ([("topic-0", 2), ("topic-1", 1)],) * 2

    asyncio.run(scenario())


def test_sqlite_fts_scope_keeps_replacing_topics_after_its_rowid_range_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Shrink each Scope's range so repeated appends exhaust it within the test.
    monkeypatch.setattr(sqlite_topic_memory_index, "_SCOPE_ROWID_BITS", 2)

    async def scenario() -> None:
        index = SQLiteTopicMemoryFTSIndex()
        repository = TopicMemoryRepository(index=CompositeTopicMemoryIndex(index))
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await repository.initialize(connection)
            topics = await _publish_shared_topics(repository, connection, ("scope-a", "scope-b"), 2)
            other = await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)
            for _ in range(3):
                for artifact_id in ("topic-0", "topic-1"):
                    topics["scope-a", artifact_id] = await _revise_shared_topic(
                        repository, connection, "scope-a", topics["scope-a", artifact_id]
                    )
                    current = sorted(
                        (topic.artifact_id, topic.revision)
                        for (scope, _), topic in topics.items()
                        if scope == "scope-a"
                    )
                    revised = await index.search(connection, "scope-a", _SHARED_FTS_REQUEST)
                    assert _fts_refs(revised) == (current, current)
            assert _ranked_fts(await index.search(connection, "scope-b", _SHARED_FTS_REQUEST)) == _ranked_fts(other)
            await _assert_scope_rowid_ranges(connection, ("scope-a", "scope-b"))
        assert _fts_refs(revised) == ([("topic-0", 4), ("topic-1", 4)],) * 2

    asyncio.run(scenario())


def test_retrieval_shape_is_persistent_and_rejects_bidirectional_downgrades(tmp_path: Path) -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        hybrid_index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        fts_index = _fts_index()

        hybrid_config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'hybrid.db'}")
        async with SQLiteProfile.open(
            hybrid_config,
            tables=BUILTIN_TABLES + hybrid_index.tables,
            load_vector_extension=True,
        ) as profile:
            repository = TopicMemoryRepository(index=hybrid_index)
            content = _content("Hybrid", "vector")
            base = prepare_topic_memory_projection(content)
            projection = base.model_copy(
                update={
                    "topic_embedding": (1.0, 0.0),
                    "chunk_embeddings": tuple((1.0, 0.0) for _chunk in base.chunks),
                    "embedding_profile": embedding_profile,
                }
            )
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(connection, "scope-a", "topic-1", _draft(content), projection)

        async with SQLiteProfile.open(hybrid_config, tables=BUILTIN_TABLES + fts_index.tables) as profile:
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction() as connection:
                    await TopicMemoryRepository(index=fts_index).initialize(connection)
            async with profile.database.transaction() as connection:
                assert int(await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) or 0) == 1

        changed_profile = embedding_profile.model_copy(update={"profile_id": "topic-test-v2"})
        changed_index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(changed_profile),
        )
        async with SQLiteProfile.open(
            hybrid_config,
            tables=BUILTIN_TABLES + changed_index.tables,
            load_vector_extension=True,
        ) as profile:
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction() as connection:
                    await TopicMemoryRepository(index=changed_index).initialize(connection)

        fts_config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fts.db'}")
        async with (
            SQLiteProfile.open(fts_config, tables=BUILTIN_TABLES + fts_index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            repository = TopicMemoryRepository(index=fts_index)
            await repository.initialize(connection)
            content = _content("FTS", "lexical")
            await repository.publish_create(
                connection, "scope-a", "topic-1", _draft(content), prepare_topic_memory_projection(content)
            )
            shape = await connection.scalar(select(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape))
            assert shape == "fts"

        async with SQLiteProfile.open(
            fts_config,
            tables=BUILTIN_TABLES + hybrid_index.tables,
            load_vector_extension=True,
        ) as profile:
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction() as connection:
                    await TopicMemoryRepository(index=hybrid_index).initialize(connection)

        async with (
            SQLiteProfile.open(fts_config, tables=BUILTIN_TABLES + fts_index.tables) as profile,
            profile.database.transaction() as connection,
        ):
            await TopicMemoryRepository(index=fts_index).initialize(connection)

    asyncio.run(scenario())


@pytest.mark.parametrize("initialized", [False, True])
def test_worker_initialization_requires_an_existing_shape_without_writing_it(initialized: bool) -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            if initialized:
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)
            async with profile.database.transaction() as connection:
                await connection.exec_driver_sql("PRAGMA query_only = ON")
                try:
                    if initialized:
                        await repository.initialize(connection, configure_retrieval_shape=False)
                    else:
                        with pytest.raises(TopicMemoryStorageInvariantError, match="missing-retrieval-shape"):
                            await repository.initialize(connection, configure_retrieval_shape=False)
                    assert (
                        await connection.scalar(select(func.count()).select_from(TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE))
                    ) == int(initialized)
                finally:
                    await connection.exec_driver_sql("PRAGMA query_only = OFF")

    asyncio.run(scenario())


def test_empty_shape_change_rejects_publication_from_an_already_open_runtime(tmp_path: Path) -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test", model="test", dimension=2, distance="l2", normalization="unit"
        )
        hybrid_index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding_profile)
        )
        old_repository = TopicMemoryRepository(index=_fts_index())
        new_repository = TopicMemoryRepository(index=hybrid_index)
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'shape-change.db'}")
        async with SQLiteProfile.open(
            config, tables=BUILTIN_TABLES + hybrid_index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await old_repository.initialize(connection)
            async with profile.database.transaction() as connection:
                await new_repository.initialize(connection)

            content = _content("New", "shape")
            projection = prepare_topic_memory_projection(content)
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction() as connection:
                    await old_repository.publish_create(connection, "scope-a", "stale", _draft(content), projection)
            async with profile.database.transaction() as connection:
                assert await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) == 0
                assert (
                    await connection.scalar(select(func.count()).select_from(TOPIC_MEMORY_REVISION_PUBLICATIONS_TABLE))
                    == 0
                )
                published = await new_repository.publish_create(
                    connection,
                    "scope-a",
                    "current",
                    _draft(content),
                    projection.model_copy(
                        update={
                            "topic_embedding": (1.0, 0.0),
                            "chunk_embeddings": tuple((1.0, 0.0) for _ in projection.chunks),
                            "embedding_profile": embedding_profile,
                        }
                    ),
                )
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction() as connection:
                    await old_repository.initialize(connection)
            async with profile.database.transaction() as connection:
                assert (
                    await new_repository.get_exact(connection, "scope-a", published.topic.as_ref())
                ).topic == published.topic

    asyncio.run(scenario())


def test_startup_rejects_a_topic_revision_without_publication_metadata() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        artifacts = ArtifactRepository((TopicMemory,))
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            content = _content("Legacy", "unpublished")
            async with profile.database.transaction() as connection:
                await artifacts.create(connection, "scope-a", "topic-1", _draft(content))

            with pytest.raises(TopicMemoryStorageInvariantError, match="missing-publication"):
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)

    asyncio.run(scenario())


def test_search_snapshot_excludes_a_concurrent_shape_switch_and_rejects_it_on_the_next_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="old", model="test", dimension=2, distance="l2", normalization="unit"
        )
        hybrid = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding_profile))
        current = TopicMemoryRepository(index=_fts_index())
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'read-race.db'}")
        async with SQLiteProfile.open(
            config, tables=BUILTIN_TABLES + hybrid.tables, load_vector_extension=True
        ) as profile:

            class SwitchDuringSearch(_SwitchableIndex):
                async def search(self, connection, scope_id, request, /):
                    # Reconfigure/first-publish on a second connection after
                    # search starts but before its index has returned results.
                    async with profile.database.transaction() as writer:
                        await current.initialize(writer)
                        content = _content("Current", "evidence")
                        await current.publish_create(
                            writer, scope_id, "new", _draft(content), prepare_topic_memory_projection(content)
                        )
                    return await super().search(connection, scope_id, request)

            old = TopicMemoryRepository(index=SwitchDuringSearch(hybrid))
            async with profile.database.transaction() as connection:
                await old.initialize(connection)
            async with profile.database.transaction(consistent_snapshot=True) as reader:
                result = await old.search(
                    reader,
                    "scope-a",
                    "evidence",
                    limit=2,
                    mode="hybrid",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )
                assert result.mode == "hybrid" and not result.hits
            with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
                async with profile.database.transaction(consistent_snapshot=True) as reader:
                    await old.search(reader, "scope-a", "evidence", limit=2)
            async with profile.database.transaction(consistent_snapshot=True) as reader:
                result = await current.search(reader, "scope-a", "evidence", limit=2)
                assert result.mode == "fts"
                assert [hit.artifact_ref.artifact_id for hit in result.hits] == ["new"]

    asyncio.run(scenario())


def test_sqlite_vector_candidates_filter_profiles_before_the_neighbor_budget() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="current", model="test", dimension=2, distance="l2", normalization="unit"
        )
        wrong_profile = embedding_profile.model_copy(update={"profile_id": "other-space"})
        vectors = SQLiteTopicMemoryVectorIndex(embedding_profile)
        index = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), vectors)
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(
            SQLiteConfig(), tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for label, vector in (("wrong", (1.0, 0.0)), ("valid", (0.96, 0.28))):
                    content = _content(label, "evidence")
                    projection = prepare_topic_memory_projection(content)
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        label,
                        _draft(content),
                        prepare_topic_memory_projection(
                            content,
                            topic_embedding=vector,
                            chunk_embeddings=(vector,) * len(projection.chunks),
                            embedding_profile=embedding_profile,
                        ),
                    )
                for table in (SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE, SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE):
                    await connection.execute(
                        update(table)
                        .where(table.c.artifact_id == "wrong")
                        .values(profile_fingerprint=topic_memory_embedding_profile_fingerprint(wrong_profile))
                    )

            async with profile.database.transaction() as connection:
                # A closer vector in another space must not consume the sole
                # candidate slot. The read guard itself must not write/lock.
                await connection.exec_driver_sql("PRAGMA query_only = ON")
                try:
                    for mode in ("vector", "hybrid"):
                        channels = await vectors.search(
                            connection,
                            "scope-a",
                            TopicMemorySearchRequest(
                                query="evidence",
                                mode=mode,
                                candidate_limit=1,
                                query_vector=(1.0, 0.0),
                                embedding_profile=embedding_profile,
                            ),
                        )
                        for hits in (channels.topic_vector, channels.detail_vector):
                            assert [hit.artifact_ref.artifact_id for hit in hits] == ["valid"]
                    result = await repository.search(
                        connection,
                        "scope-a",
                        "evidence",
                        limit=1,
                        mode="vector",
                        query_vector=(1.0, 0.0),
                        embedding_profile=embedding_profile,
                    )
                    assert [hit.artifact_ref.artifact_id for hit in result.hits] == ["valid"]
                    assert (await repository.get_exact(connection, "scope-a", result.hits[0].artifact_ref)).is_current
                    assert len(await repository.browse_current(connection, "scope-a", limit=2)) == 2
                    # Direct use of an old adapter also fails closed even if
                    # callers bypass the repository's persistent shape check.
                    stale = SQLiteTopicMemoryVectorIndex(embedding_profile.model_copy(update={"profile_id": "stale"}))
                    stale_channels = await stale.search(
                        connection,
                        "scope-a",
                        TopicMemorySearchRequest(
                            query="evidence",
                            mode="vector",
                            candidate_limit=1,
                            query_vector=(1.0, 0.0),
                            embedding_profile=stale.profile,
                        ),
                    )
                    assert stale_channels.topic_vector == stale_channels.detail_vector == ()
                finally:
                    await connection.exec_driver_sql("PRAGMA query_only = OFF")

    asyncio.run(scenario())


def test_startup_rejects_a_chunk_that_is_not_part_of_the_current_head() -> None:
    async def scenario() -> None:
        index = _fts_index()
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES + index.tables) as profile:
            first_content = _content("First", "amber")
            second_content = _content("Second", "cobalt")
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                first = await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-1",
                    _draft(first_content),
                    prepare_topic_memory_projection(first_content),
                )
                await repository.publish_revision(
                    connection,
                    "scope-a",
                    first.topic,
                    _draft(second_content),
                    prepare_topic_memory_projection(second_content),
                )
                await connection.execute(
                    insert(TOPIC_MEMORY_ACTIVE_CHUNKS_TABLE).values(
                        scope_id="scope-a",
                        family=TopicMemory.family,
                        artifact_id="topic-1",
                        revision=1,
                        chunk_ordinal=99,
                        start_offset=0,
                        end_offset=5,
                        chunk_text="stale",
                        searchable_text="stale",
                        policy_version="markdown-v1",
                    )
                )

            with pytest.raises(TopicMemoryStorageInvariantError, match="active-chunk-not-head"):
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)

    asyncio.run(scenario())


def test_publication_without_fts_reports_configuration_failure() -> None:
    async def scenario() -> None:
        repository = TopicMemoryRepository()
        content = _content("Missing", "FTS")
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            with pytest.raises(TopicMemoryProjectionError) as raised:
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-missing-fts",
                    _draft(content),
                    prepare_topic_memory_projection(content),
                )
            assert raised.value.code == "fts"
            diagnostics = classify_processing_error(raised.value)
            assert diagnostics is not None
            assert diagnostics.stage is ProcessingStage.PERSISTENCE
            assert diagnostics.reason is ProcessingFailureReason.CONFIGURATION
            assert diagnostics.failure_location == "fts"
            assert await connection.scalar(select(func.count()).select_from(ARTIFACTS_TABLE)) == 0

    asyncio.run(scenario())


def test_sqlite_vector_and_hybrid_require_complete_active_embeddings() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=BUILTIN_TABLES + index.tables,
            load_vector_extension=True,
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                incomplete_content = _content("Missing", "vector")
                with pytest.raises(
                    TopicMemoryProjectionError, match="requires the topic and every detail chunk"
                ) as raised:
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        "topic-missing",
                        _draft(incomplete_content),
                        prepare_topic_memory_projection(incomplete_content),
                    )
                diagnostics = classify_processing_error(raised.value)
                assert diagnostics is not None
                assert diagnostics.stage is ProcessingStage.BUSINESS_VALIDATION
                assert diagnostics.reason is ProcessingFailureReason.INVALID_OUTPUT
                assert diagnostics.failure_location == "vector-incomplete"
                assert (
                    int(
                        await connection.scalar(
                            select(func.count())
                            .select_from(ARTIFACTS_TABLE)
                            .where(ARTIFACTS_TABLE.c.artifact_id == "topic-missing")
                        )
                        or 0
                    )
                    == 0
                )
                for artifact_id, label, vector in (
                    ("topic-alpha", "Alpha", (1.0, 0.0)),
                    ("topic-beta", "Beta", (0.0, 1.0)),
                ):
                    content = _content(label, label.casefold())
                    base = prepare_topic_memory_projection(content)
                    projection = TopicMemoryProjection(
                        content=content,
                        chunks=base.chunks,
                        topic_searchable_text=base.topic_searchable_text,
                        topic_embedding=vector,
                        chunk_embeddings=tuple(vector for _chunk in base.chunks),
                        embedding_profile=embedding_profile,
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        artifact_id,
                        _draft(content),
                        projection,
                    )

            async with profile.database.transaction() as connection:
                vector_result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic alpha",
                    limit=10,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )
                hybrid_result = await repository.search(
                    connection,
                    "scope-a",
                    "alpha",
                    limit=10,
                    mode="hybrid",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )
                vector_without_lexical_terms = await repository.search(
                    connection,
                    "scope-a",
                    "!!!",
                    limit=10,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )

            assert vector_result.mode == "vector"
            assert vector_result.hits[0].artifact_ref.artifact_id == "topic-alpha"
            assert set(vector_result.hits[0].matched_by) == {"topic_vector", "detail_vector"}
            assert hybrid_result.mode == "hybrid"
            assert set(hybrid_result.hits[0].matched_by) == {
                "topic_fts",
                "topic_vector",
                "detail_fts",
                "detail_vector",
            }
            assert vector_without_lexical_terms.hits[0].artifact_ref.artifact_id == "topic-alpha"

            async with profile.database.transaction() as connection:
                await connection.execute(
                    update(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE)
                    .where(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.artifact_id == "topic-alpha")
                    .values(chunk_ordinal=99)
                )
            with pytest.raises(TopicMemoryStorageInvariantError, match="incomplete-vector"):
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)
            async with profile.database.transaction() as connection:
                await connection.execute(
                    update(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE)
                    .where(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.artifact_id == "topic-alpha")
                    .values(chunk_ordinal=0)
                )
                await connection.execute(
                    delete(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE).where(
                        SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.artifact_id == "topic-alpha"
                    )
                )
            with pytest.raises(TopicMemoryStorageInvariantError, match="incomplete-vector"):
                async with profile.database.transaction() as connection:
                    await index.validate_current(connection, scope_ids=("scope-a",))
            with pytest.raises(TopicMemoryStorageInvariantError, match="incomplete-vector"):
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)

    asyncio.run(scenario())


@pytest.mark.parametrize("channel", ["topic", "chunk"])
def test_startup_rejects_native_vector_scope_mapping_corruption(channel: str) -> None:
    async def scenario() -> None:
        embedding = EmbeddingProfile(profile_id="scope-mapping", model="fixture", dimension=2)
        index = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding))
        repository = TopicMemoryRepository(index=index)
        content = _content("Evidence", "scope")
        projection = prepare_topic_memory_projection(
            content,
            topic_embedding=(1.0, 0.0),
            chunk_embeddings=((1.0, 0.0),),
            embedding_profile=embedding,
        )
        async with SQLiteProfile.open(
            SQLiteConfig(), tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(connection, "scope-a", "topic-1", _draft(content), projection)
                native = f"pc_topic_memory_{channel}_vec"
                row = (await connection.exec_driver_sql(f"SELECT rowid, embedding FROM {native}")).one()  # noqa: S608
                await connection.exec_driver_sql(f"DELETE FROM {native} WHERE rowid=?", (row[0],))  # noqa: S608
                await connection.exec_driver_sql(
                    f"INSERT INTO {native} (rowid, scope_id, embedding) VALUES (?, ?, ?)",  # noqa: S608
                    (row[0], "foreign", row[1]),
                )
            with pytest.raises(TopicMemoryStorageInvariantError, match="incomplete-vector"):
                async with profile.database.transaction() as connection:
                    await repository.initialize(connection)

    asyncio.run(scenario())


def test_unit_vector_contract_is_applied_at_publication_and_query_boundaries() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=BUILTIN_TABLES + index.tables,
            load_vector_extension=True,
        ) as profile:
            content = _content("Normalized", "vector")
            base = prepare_topic_memory_projection(content)
            scaled = base.model_copy(
                update={
                    "topic_embedding": (3.0, 4.0),
                    "chunk_embeddings": tuple((3.0, 4.0) for _chunk in base.chunks),
                    "embedding_profile": embedding_profile,
                }
            )
            zero = scaled.model_copy(
                update={
                    "topic_embedding": (0.0, 0.0),
                    "chunk_embeddings": tuple((0.0, 0.0) for _chunk in base.chunks),
                }
            )
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                await repository.publish_create(connection, "scope-a", "topic-normalized", _draft(content), scaled)
                with pytest.raises(TopicMemoryProjectionError, match="invalid embedding"):
                    await repository.publish_create(connection, "scope-a", "topic-zero", _draft(content), zero)
                stored = await connection.scalar(
                    text("SELECT embedding FROM pc_topic_memory_topic_vec WHERE rowid = 1")
                )
                assert stored is not None
                assert struct.unpack("<2f", stored) == pytest.approx((0.6, 0.8))
                assert (
                    int(
                        await connection.scalar(
                            select(func.count())
                            .select_from(ARTIFACTS_TABLE)
                            .where(ARTIFACTS_TABLE.c.artifact_id == "topic-zero")
                        )
                        or 0
                    )
                    == 0
                )

            async with profile.database.transaction() as connection:
                result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic evidence",
                    limit=10,
                    mode="vector",
                    query_vector=(30.0, 40.0),
                    embedding_profile=embedding_profile,
                )
                with pytest.raises(TopicMemoryCapabilityError, match="embedding-vector"):
                    await repository.search(
                        connection,
                        "scope-a",
                        "semantic evidence",
                        limit=10,
                        mode="vector",
                        query_vector=(0.0, 0.0),
                        embedding_profile=embedding_profile,
                    )

            assert result.hits[0].artifact_ref.artifact_id == "topic-normalized"

    asyncio.run(scenario())


def test_sqlite_vector_work_budget_is_partitioned_by_scope() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=BUILTIN_TABLES + index.tables,
            load_vector_extension=True,
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                schema = await connection.scalar(
                    text("SELECT sql FROM sqlite_master WHERE name = 'pc_topic_memory_topic_vec'")
                )
                assert "scope_id TEXT partition key" in str(schema)
                local_content = _content("Local", "local")
                local_base = prepare_topic_memory_projection(local_content)
                local_projection = local_base.model_copy(
                    update={
                        "topic_embedding": (0.8, 0.6),
                        "chunk_embeddings": tuple((0.8, 0.6) for _chunk in local_base.chunks),
                        "embedding_profile": embedding_profile,
                    }
                )
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-local",
                    _draft(local_content),
                    local_projection,
                )
                for position in range(12):
                    foreign_content = _content(f"Foreign {position}", "foreign")
                    foreign_base = prepare_topic_memory_projection(foreign_content)
                    foreign_projection = foreign_base.model_copy(
                        update={
                            "topic_embedding": (1.0, 0.0),
                            "chunk_embeddings": tuple((1.0, 0.0) for _chunk in foreign_base.chunks),
                            "embedding_profile": embedding_profile,
                        }
                    )
                    await repository.publish_create(
                        connection,
                        "scope-b",
                        f"topic-foreign-{position}",
                        _draft(foreign_content),
                        foreign_projection,
                    )

            async with profile.database.transaction() as connection:
                result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic evidence",
                    limit=1,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )

            assert tuple(hit.artifact_ref.artifact_id for hit in result.hits) == ("topic-local",)

    asyncio.run(scenario())


def test_detail_vector_collapses_topics_for_adversarial_maximum_detail() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        repository = TopicMemoryRepository(index=index)
        dense_detail = (("x\n\n" + "y" * 1_801 + "\n\n") * 69).rstrip()
        dense_content = TopicMemoryContent(
            title="Dense vector topic",
            summary="Every canonical chunk is close to the query.",
            detail=dense_detail,
        )
        dense_base = prepare_topic_memory_projection(dense_content)
        assert len(dense_detail) == 124_612
        assert len(dense_base.chunks) <= TOPIC_MEMORY_CHUNK_MAX_COUNT
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=BUILTIN_TABLES + index.tables,
            load_vector_extension=True,
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for position in range(14):
                    content = dense_content.model_copy(update={"title": f"Dense vector topic {position}"})
                    base = prepare_topic_memory_projection(content)
                    projection = base.model_copy(
                        update={
                            "topic_embedding": (0.0, 1.0),
                            "chunk_embeddings": tuple((1.0, 0.0) for _chunk in base.chunks),
                            "embedding_profile": embedding_profile,
                        }
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        f"topic-dense-{position}",
                        _draft(content),
                        projection,
                    )
                target_content = _content("Target", "semantic")
                target_base = prepare_topic_memory_projection(target_content)
                target_projection = target_base.model_copy(
                    update={
                        "topic_embedding": (0.0, 1.0),
                        "chunk_embeddings": tuple((0.99, 0.141) for _chunk in target_base.chunks),
                        "embedding_profile": embedding_profile,
                    }
                )
                await repository.publish_create(
                    connection,
                    "scope-a",
                    "topic-target",
                    _draft(target_content),
                    target_projection,
                )

            async with profile.database.transaction() as connection:
                channels = await index.search(
                    connection,
                    "scope-a",
                    TopicMemorySearchRequest(
                        query="semantic",
                        analyzed_query="semantic",
                        candidate_limit=20,
                        mode="vector",
                        query_vector=(1.0, 0.0),
                        embedding_profile=embedding_profile,
                    ),
                )
                public_result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic",
                    limit=MAX_TOPIC_MEMORY_SEARCH_LIMIT,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )

            expected = {*(f"topic-dense-{position}" for position in range(14)), "topic-target"}
            assert {hit.artifact_ref.artifact_id for hit in channels.detail_vector} == expected
            assert {hit.artifact_ref.artifact_id for hit in public_result.hits} == expected

    asyncio.run(scenario())


def test_detail_vector_limits_distinct_topics_after_selecting_each_best_chunk() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=2,
            distance="l2",
            normalization="unit",
        )
        index = CompositeTopicMemoryIndex(
            SQLiteTopicMemoryFTSIndex(),
            SQLiteTopicMemoryVectorIndex(embedding_profile),
        )
        repository = TopicMemoryRepository(index=index)
        heavy = TopicMemoryContent(
            title="Heavy vector recovery",
            summary="Many equally close detail chunks.",
            detail="evidence " * 12_000,
        )
        light = _content("Light vector", "evidence")
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=BUILTIN_TABLES + index.tables,
            load_vector_extension=True,
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for artifact_id, content in (("topic-heavy", heavy), ("topic-light", light)):
                    base = prepare_topic_memory_projection(content)
                    assert artifact_id != "topic-heavy" or len(base.chunks) > 50
                    projection = base.model_copy(
                        update={
                            "topic_embedding": (0.0, 1.0),
                            "chunk_embeddings": tuple((1.0, 0.0) for _chunk in base.chunks),
                            "embedding_profile": embedding_profile,
                        }
                    )
                    await repository.publish_create(
                        connection,
                        "scope-a",
                        artifact_id,
                        _draft(content),
                        projection,
                    )

            async with profile.database.transaction() as connection:
                result = await repository.search(
                    connection,
                    "scope-a",
                    "semantic evidence",
                    limit=2,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding_profile,
                )

            assert {hit.artifact_ref.artifact_id for hit in result.hits} == {"topic-heavy", "topic-light"}
            assert all(hit.matched_by == ("detail_vector",) for hit in result.hits)

    asyncio.run(scenario())


def test_sqlite_vector_probe_rejects_a_detail_channel_dimension_mismatch() -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1",
            model="test",
            dimension=3,
            distance="l2",
            normalization="unit",
        )
        index = SQLiteTopicMemoryVectorIndex(embedding_profile)
        async with (
            SQLiteProfile.open(
                SQLiteConfig(),
                tables=index.tables,
                load_vector_extension=True,
            ) as profile,
            profile.database.transaction() as connection,
        ):
            await connection.exec_driver_sql(
                "CREATE VIRTUAL TABLE pc_topic_memory_topic_vec USING vec0(embedding float[3])"
            )
            await connection.exec_driver_sql(
                "CREATE VIRTUAL TABLE pc_topic_memory_chunk_vec USING vec0(embedding float[4])"
            )
            with pytest.raises(TopicMemoryCapabilityError, match="sqlite-vec probe failed"):
                await index.initialize(connection)

    asyncio.run(scenario())


def test_sqlite_topic_publication_without_returning_survives_revision_rollback_and_reopen(tmp_path: Path) -> None:
    """Publish and retrieve revisions when the driver does not use RETURNING."""

    def reject_returning(_connection, _cursor, statement, _parameters, _context, _executemany):
        if "RETURNING" in statement.upper():
            raise sqlite3.OperationalError('near "RETURNING": syntax error')  # noqa: TRY003

    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1", model="test", dimension=2, distance="l2", normalization="unit"
        )
        index = _SwitchableIndex(
            CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding_profile))
        )
        repository = TopicMemoryRepository(index=index)
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'topics.db'}")
        original = TopicMemoryContent(title="Original", summary="Recovery evidence", detail="evidence " * 700)
        revised = original.model_copy(update={"title": "Revised", "detail": "updated evidence " * 700})

        def projection(content: TopicMemoryContent) -> TopicMemoryProjection:
            base = prepare_topic_memory_projection(content)
            assert len(base.chunks) > 1
            return base.model_copy(
                update={
                    "topic_embedding": (1.0, 0.0),
                    "chunk_embeddings": tuple((1.0, 0.0) for _chunk in base.chunks),
                    "embedding_profile": embedding_profile,
                }
            )

        async with SQLiteProfile.open(
            config, tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            event.listen(profile.database.engine.sync_engine, "before_cursor_execute", reject_returning)
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                first = await repository.publish_create(
                    connection, "scope-a", "topic-1", _draft(original), projection(original)
                )
                await repository.publish_create(
                    connection, "scope-b", "topic-1", _draft(original), projection(original)
                )

            index.fail_replace = True
            with pytest.raises(RuntimeError, match="injected projection failure"):
                async with profile.database.transaction() as connection:
                    await repository.publish_revision(
                        connection, "scope-a", first.topic, _draft(revised), projection(revised)
                    )
            index.fail_replace = False
            async with profile.database.transaction() as connection:
                unchanged = await repository.get_exact(connection, "scope-a", first.topic.as_ref())
                assert unchanged.is_current
                await repository.initialize(connection)
                second = await repository.publish_revision(
                    connection, "scope-a", first.topic, _draft(revised), projection(revised)
                )

        async with SQLiteProfile.open(
            config, tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            event.listen(profile.database.engine.sync_engine, "before_cursor_execute", reject_returning)
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                old = await repository.get_exact(connection, "scope-a", first.topic.as_ref())
                current = await repository.get_exact(connection, "scope-a", second.topic.as_ref())
                assert old.topic.content == original
                assert not old.is_current
                assert current.topic.content == revised
                assert current.is_current
                for scope_id, expected in (("scope-a", second.topic.as_ref()), ("scope-b", first.topic.as_ref())):
                    for mode in ("fts", "vector", "hybrid"):
                        result = await repository.search(
                            connection,
                            scope_id,
                            "evidence",
                            limit=10,
                            mode=mode,
                            query_vector=(1.0, 0.0),
                            embedding_profile=embedding_profile,
                        )
                        assert tuple(hit.artifact_ref for hit in result.hits) == (expected,)
                        if mode in {"fts", "hybrid"}:
                            assert {"topic_fts", "detail_fts"} <= set(result.hits[0].matched_by)
                        if mode in {"vector", "hybrid"}:
                            assert {"topic_vector", "detail_vector"} <= set(result.hits[0].matched_by)

    asyncio.run(scenario())


@pytest.mark.parametrize("table_name", ["pc_topic_memory_vector_topics", "pc_topic_memory_vector_chunks"])
def test_sqlite_vector_probe_rejects_unwritable_metadata(table_name: str) -> None:
    async def scenario() -> None:
        embedding_profile = EmbeddingProfile(
            profile_id="topic-test-v1", model="test", dimension=2, distance="l2", normalization="unit"
        )
        index = SQLiteTopicMemoryVectorIndex(embedding_profile)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=index.tables, load_vector_extension=True) as profile,
            profile.database.transaction() as connection,
        ):
            await connection.exec_driver_sql(
                f"CREATE TRIGGER reject_metadata BEFORE INSERT ON {table_name} "
                "BEGIN SELECT RAISE(ABORT, 'metadata writes disabled'); END"
            )
            with pytest.raises(TopicMemoryCapabilityError, match="metadata writes disabled"):
                await index.initialize(connection)
            await connection.exec_driver_sql("DROP TRIGGER reject_metadata")
            await index.initialize(connection)
            await index.initialize(connection)
            for table in index.tables:
                assert await connection.scalar(select(func.count()).select_from(table)) == 0
            for query in (
                "SELECT count(*) FROM pc_topic_memory_topic_vec",
                "SELECT count(*) FROM pc_topic_memory_chunk_vec",
            ):
                assert (await connection.exec_driver_sql(query)).scalar_one() == 0

    asyncio.run(scenario())


def test_dense_detail_neighbors_do_not_hide_a_topic_after_chunk_collapse() -> None:
    import math

    async def scenario() -> None:
        embedding = EmbeddingProfile(profile_id="dense-topics", model="fixture", dimension=2)
        index = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding))
        repository = TopicMemoryRepository(index=index)
        async with SQLiteProfile.open(
            SQLiteConfig(), tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                dense = TopicMemoryContent(
                    title="Dense siblings",
                    summary="Many close detail chunks",
                    detail="\n\n".join(["small", "a" * 1801] * 44),
                )
                unembedded = prepare_topic_memory_projection(dense)
                projection = prepare_topic_memory_projection(
                    dense,
                    topic_embedding=(0.9, math.sqrt(0.19)),
                    chunk_embeddings=((1.0, 0.0),) * len(unembedded.chunks),
                    embedding_profile=embedding,
                )
                for number in range(32):
                    await repository.publish_create(
                        connection, "scope", f"dense-{number:02}", _draft(dense), projection
                    )
                background = TopicMemoryContent(title="Background", summary="Other evidence", detail="Other detail")
                projection = prepare_topic_memory_projection(
                    background,
                    topic_embedding=(0.95, math.sqrt(1 - 0.95**2)),
                    chunk_embeddings=((-1.0, 0.0),),
                    embedding_profile=embedding,
                )
                for number in range(40):
                    await repository.publish_create(
                        connection, "scope", f"background-{number:02}", _draft(background), projection
                    )
                target = TopicMemoryContent(title="Target", summary="Complementary evidence", detail="Target detail")
                await repository.publish_create(
                    connection,
                    "scope",
                    "target",
                    _draft(target),
                    prepare_topic_memory_projection(
                        target,
                        topic_embedding=(1.0, 0.0),
                        chunk_embeddings=((0.6, 0.8),),
                        embedding_profile=embedding,
                    ),
                )
            async with profile.database.transaction(consistent_snapshot=True) as connection:
                result = await repository.search(
                    connection,
                    "scope",
                    "semantic",
                    limit=20,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding,
                )
            assert result.hits[0].artifact_ref.artifact_id == "target"
            assert set(result.hits[0].matched_by) == {"topic_vector", "detail_vector"}

    asyncio.run(scenario())


@pytest.mark.parametrize("reverse", [False, True])
def test_vector_boundary_ties_preserve_capacity_and_strictly_nearer_topics(reverse: bool) -> None:
    async def scenario() -> None:
        embedding = EmbeddingProfile(profile_id="topic-ties", model="fixture", dimension=2)
        index = CompositeTopicMemoryIndex(SQLiteTopicMemoryFTSIndex(), SQLiteTopicMemoryVectorIndex(embedding))
        repository = TopicMemoryRepository(index=index)
        content = TopicMemoryContent(title="Equal topic", summary="Equal evidence", detail="Equal detail")
        projection = prepare_topic_memory_projection(
            content,
            topic_embedding=(0.6, 0.8),
            chunk_embeddings=((0.6, 0.8),),
            embedding_profile=embedding,
        )
        async with SQLiteProfile.open(
            SQLiteConfig(), tables=BUILTIN_TABLES + index.tables, load_vector_extension=True
        ) as profile:
            async with profile.database.transaction() as connection:
                await repository.initialize(connection)
                for number in reversed(range(100)) if reverse else range(100):
                    await repository.publish_create(
                        connection, "scope", f"topic-{number:03}", _draft(content), projection
                    )
                await repository.publish_create(
                    connection,
                    "scope",
                    "target",
                    _draft(content),
                    prepare_topic_memory_projection(
                        content,
                        topic_embedding=(1.0, 0.0),
                        chunk_embeddings=((1.0, 0.0),),
                        embedding_profile=embedding,
                    ),
                )
            async with profile.database.transaction(consistent_snapshot=True) as connection:
                result = await repository.search(
                    connection,
                    "scope",
                    "equal",
                    limit=8,
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding,
                )
            identities = [hit.artifact_ref.artifact_id for hit in result.hits]
            assert len(set(identities)) == 8
            assert identities[0] == "target"
            scores = [hit.score for hit in result.hits]
            assert scores == sorted(scores, reverse=True)
            assert all(identity.startswith("topic-") for identity in identities[1:])

    asyncio.run(scenario())
