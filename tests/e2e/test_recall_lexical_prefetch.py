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

"""Hybrid recall overlaps lexical lookup with query embedding when the backend supports it."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from types import MethodType
from typing import Any, cast

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryDraft,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.inference import EmbeddingResult
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.sqlite.topic_memory_index import SQLiteTopicMemoryFTSIndex
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.runtime.models import SearchTopicMemoryRequest
from powercontext.builtin.scope import ScopeDraft


class _GatedEmbedding:
    profile = EmbeddingProfile(
        profile_id="lexical-prefetch", model="test", dimension=3, distance="l2", normalization="unit"
    )

    def __init__(self, fts_started: asyncio.Event) -> None:
        self.fts_started = fts_started
        self.fts_overlapped = False

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return EmbeddingResult(vectors=((1.0, 0.0, 0.0),) * len(texts))

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        with suppress(TimeoutError):
            await asyncio.wait_for(self.fts_started.wait(), timeout=0.5)
        self.fts_overlapped = self.fts_started.is_set()
        return await self.embed(texts)


class _MutatingEmbedding:
    profile = _GatedEmbedding.profile

    def __init__(self, mutate: Any) -> None:
        self.mutate = mutate
        self.called = False

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return EmbeddingResult(
            vectors=tuple((0.0, 1.0, 0.0) if "concurrent" in text.casefold() else (1.0, 0.0, 0.0) for text in texts)
        )

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        if not self.called:
            self.called = True
            await self.mutate()
        return await self.embed(texts)


def _observe_lexical_start(index: Any, event: asyncio.Event) -> None:
    original = index.search

    async def observed(self: Any, connection: Any, scope_id: str, request: Any) -> Any:
        if request.mode in {"fts", "hybrid"}:
            event.set()
        return await original(connection, scope_id, request)

    index.search = MethodType(observed, index)


async def _open_runtime(tmp_path: Path, name: str, embedding: Any):
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / name}"),
        runtime=RuntimeConfig(artifact_processing_families=()),
    )
    return open_builtin_runtime(config, embedding_model=embedding)


def test_atomic_hybrid_recall_starts_fts_while_query_embedding_is_pending(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(SQLiteAtomicMemoryIndex, "speculative_fts", True, raising=False)
    fts_started = asyncio.Event()
    embedding = _GatedEmbedding(fts_started)

    async def scenario() -> None:
        async with await _open_runtime(tmp_path, "atomic-prefetch.db", embedding) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Atomic prefetch", summary="Overlap search", idempotency_key="atomic-prefetch")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            await memory.create((AtomicMemoryContent(kind="fact", text="Alpha beta durable memory."),))
            provider = cast(Any, runtime._provider)
            _observe_lexical_start(provider.atomic_memory.index, fts_started)

            result = await memory.search("alpha beta", mode="hybrid")

            assert result.mode == "hybrid"
            assert tuple(hit.text for hit in result.hits) == ("Alpha beta durable memory.",)
            assert embedding.fts_overlapped is True

    asyncio.run(scenario())


def test_topic_hybrid_recall_starts_fts_while_query_embedding_is_pending(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(SQLiteTopicMemoryFTSIndex, "speculative_fts", True, raising=False)
    fts_started = asyncio.Event()
    embedding = _GatedEmbedding(fts_started)

    async def scenario() -> None:
        async with await _open_runtime(tmp_path, "topic-prefetch.db", embedding) as runtime:
            assert runtime.scopes is not None and runtime.topic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Topic prefetch", summary="Overlap search", idempotency_key="topic-prefetch")
            )
            provider = cast(Any, runtime._provider)
            content = TopicMemoryContent(
                title="Alpha beta recovery",
                summary="Alpha beta durable summary.",
                detail="# Recovery\n\nAlpha beta durable detail.",
            )
            chunks = chunk_topic_memory_detail(content.detail)
            embedded = await embedding.embed((f"{content.title}\n{content.summary}", *(chunk.text for chunk in chunks)))
            projection = prepare_topic_memory_projection(
                content,
                topic_embedding=embedded.vectors[0],
                chunk_embeddings=embedded.vectors[1:],
                embedding_profile=embedding.profile,
            )
            async with provider.database.transaction() as connection:
                await provider.repositories.topic_memories.publish_create(
                    connection, scope.scope_id, "topic-prefetch", TopicMemoryDraft(content=content), projection
                )
            _observe_lexical_start(provider.topic_memory_index, fts_started)

            result = await runtime.topic_memory.for_scope(scope.scope_id).search(
                SearchTopicMemoryRequest(query="alpha beta", limit=5)
            )

            assert result.mode == "hybrid"
            assert len(result.hits) == 1
            assert embedding.fts_overlapped is True

    asyncio.run(scenario())


def test_atomic_hybrid_recall_revalidates_prefetched_lexical_candidates(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(SQLiteAtomicMemoryIndex, "speculative_fts", True, raising=False)

    async def scenario() -> None:
        holder: dict[str, Any] = {}

        async def mutate() -> None:
            _, memory = holder["runtime"], holder["memory"]
            await memory.create((AtomicMemoryContent(kind="fact", text="Alpha beta concurrent memory."),))

        embedding = _MutatingEmbedding(mutate)
        async with await _open_runtime(tmp_path, "atomic-validate.db", embedding) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            holder["runtime"] = runtime
            scope = await runtime.scopes.create(
                ScopeDraft(title="Atomic validate", summary="Revalidate search", idempotency_key="atomic-validate")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            holder["memory"] = memory
            await memory.create((AtomicMemoryContent(kind="fact", text="Alpha beta original memory."),))

            result = await memory.search("alpha beta", mode="hybrid")

            assert {hit.text for hit in result.hits} == {
                "Alpha beta original memory.",
                "Alpha beta concurrent memory.",
            }

    asyncio.run(scenario())


def test_topic_hybrid_recall_revalidates_prefetched_lexical_candidates(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(SQLiteTopicMemoryFTSIndex, "speculative_fts", True, raising=False)

    async def scenario() -> None:
        holder: dict[str, Any] = {}

        async def mutate() -> None:
            provider = holder["runtime"]._provider
            async with provider.database.transaction() as connection:
                await provider.repositories.topic_memories.publish_create(
                    connection,
                    holder["scope_id"],
                    "topic-concurrent",
                    holder["draft"],
                    holder["projection"],
                )

        embedding = _MutatingEmbedding(mutate)
        async with await _open_runtime(tmp_path, "topic-validate.db", embedding) as runtime:
            assert runtime.scopes is not None and runtime.topic_memory is not None
            holder["runtime"] = runtime
            scope = await runtime.scopes.create(
                ScopeDraft(title="Topic validate", summary="Revalidate search", idempotency_key="topic-validate")
            )
            holder["scope_id"] = scope.scope_id
            provider = cast(Any, runtime._provider)
            for key, quorum in (("topic-original", False), ("topic-concurrent", True)):
                content = TopicMemoryContent(
                    title="Alpha beta " + ("concurrent" if quorum else "original"),
                    summary="Alpha beta durable summary.",
                    detail="# Recovery\n\nAlpha beta durable detail.",
                )
                chunks = chunk_topic_memory_detail(content.detail)
                embedded = await embedding.embed((
                    f"{content.title}\n{content.summary}",
                    *(chunk.text for chunk in chunks),
                ))
                projection = prepare_topic_memory_projection(
                    content,
                    topic_embedding=embedded.vectors[0],
                    chunk_embeddings=embedded.vectors[1:],
                    embedding_profile=embedding.profile,
                )
                if quorum:
                    holder["draft"] = TopicMemoryDraft(content=content)
                    holder["projection"] = projection
                else:
                    async with provider.database.transaction() as connection:
                        await provider.repositories.topic_memories.publish_create(
                            connection, scope.scope_id, key, TopicMemoryDraft(content=content), projection
                        )

            result = await runtime.topic_memory.for_scope(scope.scope_id).search(
                SearchTopicMemoryRequest(query="alpha beta", limit=5)
            )

            assert result.mode == "hybrid"
            assert {hit.title for hit in result.hits} == {
                "Alpha beta original",
                "Alpha beta concurrent",
            }

    asyncio.run(scenario())
