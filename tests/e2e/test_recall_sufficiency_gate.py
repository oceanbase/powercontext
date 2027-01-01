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

"""End-to-end runtime acceptance for the recall-sufficiency gate and parallel prepare.

Whitebox in-process gate mechanics live in ``tests/builtin/runtime/test_recall_sufficiency.py``;
this file keeps black-box runtime acceptance and cross-backend migration scenarios.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryDraft,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.search import bounded_topic_memory_query
from powercontext.builtin.inference import EmbeddingResult
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import RECALL_EFFORT_DAILY_TABLE
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    BuiltinConfig,
    PrepareContextRequest,
    PreparedContext,
    RuntimeConfig,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.application import (
    BuiltinRuntime,
    ExperienceSearchOutcome,
)
from powercontext.builtin.runtime.atomic_memory import ScopedAtomicMemory
from powercontext.builtin.runtime.topic_memory_search import TopicMemorySearcher
from powercontext.builtin.scope import ScopeDraft

# A three-term query is required: the round-zero floor only differs from the round-one floor
# once the query has more than two Analyzer terms (``fts_query_requirements`` clamps a short
# query to a single required match).
_QUERY = "alpha beta gamma"


def _embedded_body(text: str) -> str:
    """Atomic Memory embeds ``kind`` and body on separate lines; tests key vectors by body."""

    return text.split("\n", 1)[-1]


_MEMORY_ONLY = {"sections": [{"family": "memory", "limit": 8}]}
_TOPIC_MEMORY_ONLY = {"sections": [{"family": "topic-memory", "limit": 8}]}


def _embedded_body(text: str) -> str:
    """Atomic Memory embeds ``kind`` and body on separate lines; tests key vectors by body."""

    return text.split("\n", 1)[-1]


@asynccontextmanager
async def _runtime(
    database: Path,
    runtime: RuntimeConfig | None = None,
    *,
    in_memory: bool = False,
    embedding_model: Any = None,
) -> AsyncIterator[BuiltinRuntime]:
    config = BuiltinConfig(
        database=SQLiteConfig() if in_memory else SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
        runtime=runtime if runtime is not None else RuntimeConfig(),
    )
    async with open_builtin_runtime(config, embedding_model=embedding_model) as opened:
        yield opened


def _entry(text: str) -> AtomicMemoryContent:
    return AtomicMemoryContent(kind="fact", text=text)


async def _seed(runtime: BuiltinRuntime, scope_id: str, texts: list[str]) -> None:
    assert runtime.atomic_memory is not None
    await runtime.atomic_memory.for_scope(scope_id).create(tuple(_entry(text) for text in map(_embedded_body, texts)))


async def _seed_topic_memories(
    runtime: BuiltinRuntime, scope_id: str, count: int, *, embedding_model: Any = None
) -> None:
    for position in range(count):
        content = TopicMemoryContent(
            title=f"alpha beta topic {position:02d}",
            summary=f"Useful evidence {position}",
            detail="unrelated detail",
        )
        await _seed_topic_memory(runtime, scope_id, f"topic-over-cap-{position:02d}", content, embedding_model)


async def _seed_topic_memory(
    runtime: BuiltinRuntime, scope_id: str, key: str, content: TopicMemoryContent, embedding_model: Any = None
) -> None:
    provider = cast(Any, runtime._provider)
    projection = prepare_topic_memory_projection(content)
    if embedding_model is not None:
        chunks = chunk_topic_memory_detail(content.detail)
        embedded = await embedding_model.embed((f"{content.title}\n{content.summary}", *(c.text for c in chunks)))
        projection = prepare_topic_memory_projection(
            content,
            topic_embedding=embedded.vectors[0],
            chunk_embeddings=embedded.vectors[1:],
            embedding_profile=embedding_model.profile,
        )
    async with provider.database.transaction() as connection:
        await provider.repositories.topic_memories.publish_create(
            connection, scope_id, key, TopicMemoryDraft(content=content), projection
        )


async def _create_scope(runtime: BuiltinRuntime, key: str, *, references: tuple[str, ...] = ()) -> str:
    assert runtime.scopes is not None
    created = await runtime.scopes.create(
        ScopeDraft(
            title="Gate",
            summary="Recall gate acceptance",
            idempotency_key=key,
            context_references=references,
        )
    )
    return created.scope_id


def _memory_request(*, max_bytes: int = 8000, assembly: dict[str, Any] | None = None) -> PrepareContextRequest:
    payload: dict[str, Any] = {"query": _QUERY, "max_bytes": max_bytes}
    payload["assembly"] = _MEMORY_ONLY if assembly is None else assembly
    return PrepareContextRequest.model_validate(payload)


async def _effort_rows(runtime: BuiltinRuntime) -> list[dict[str, Any]]:
    provider = cast(Any, runtime._provider)
    async with provider.database.transaction() as connection:
        return [dict(row) for row in (await connection.execute(select(RECALL_EFFORT_DAILY_TABLE))).mappings()]


class _RecallFloorEmbedding:
    """Every document has cosine similarity 0.6 to the query."""

    profile = EmbeddingProfile(profile_id="recall-floor", model="fixture", dimension=2)

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return EmbeddingResult(vectors=tuple((1.0, 0.0) if text == _QUERY else (0.6, 0.8) for text in texts))


@pytest.mark.parametrize("family", ["atomic-memory", "topic-memory"])
def test_prepare_semantic_floor_filters_vector_only_hits_without_changing_search(tmp_path: Path, family: str) -> None:
    async def scenario() -> None:
        database = tmp_path / "floor.db"
        embedding = _RecallFloorEmbedding()
        request = _memory_request(assembly=_MEMORY_ONLY if family == "atomic-memory" else _TOPIC_MEMORY_ONLY)
        search = {"query": _QUERY, "mode": "vector"}
        async with _runtime(database, embedding_model=embedding) as runtime:
            shared = await _create_scope(runtime, "shared")
            scope = await _create_scope(runtime, "current", references=(shared,))
            if family == "atomic-memory":
                await _seed(runtime, scope, ["local travel plans"])
                await _seed(runtime, shared, ["shared travel plans"])
            else:
                topic = TopicMemoryContent(title="local travel plans", summary="Itinerary", detail="Winter break")
                await _seed_topic_memory(runtime, scope, "trip", topic, embedding)
            baseline = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(baseline, PreparedContext)
            assert baseline.content and "local travel plans" in baseline.content
            if family == "atomic-memory":
                assert "shared travel plans" in baseline.content
            explicit = await runtime.artifacts.for_scope(scope).search(family, search)
            assert len(explicit.matches) == 1

        for gate_enabled in (False, True):
            default = RuntimeConfig(recall_min_semantic_similarity=0.3, recall_gate_enabled=gate_enabled)
            async with _runtime(database, default, embedding_model=embedding) as runtime:
                prepared = await runtime.context.for_scope(scope).prepare(request)
                assert prepared.model_dump_json() == baseline.model_dump_json()

        strict = RuntimeConfig(recall_min_semantic_similarity=0.7)
        async with _runtime(database, strict, embedding_model=embedding) as runtime:
            prepared = await runtime.context.for_scope(scope).prepare(request)
            assert isinstance(prepared, PreparedContext)
            assert prepared.status == "empty" and prepared.content is None
            artifacts = runtime.artifacts.for_scope(scope)
            assert (await artifacts.search(family, search)).matches == explicit.matches
            stricter = {**search, "admission": {"min_semantic_similarity": 0.8}}
            assert not (await artifacts.search(family, stricter)).matches

        expanding = RuntimeConfig(
            recall_min_semantic_similarity=0.7,
            recall_gate_enabled=True,
            recall_gate_round1_min_semantic_similarity=0.5,
            recall_gate_max_rounds=1,
        )
        async with _runtime(database, expanding, embedding_model=embedding) as runtime:
            recovered = await runtime.context.for_scope(scope).prepare(
                request.model_copy(update={"include_receipt": True})
            )
            assert isinstance(recovered, PreparedContext) and recovered.receipt is not None
            assert [item.round for item in recovered.receipt.retrieval.rounds] == [0, 1]
            assert recovered.content == baseline.content

    asyncio.run(scenario())


def test_prepare_semantic_floor_preserves_lexical_matches_and_experience(tmp_path: Path) -> None:
    async def scenario() -> None:
        embedding = _RecallFloorEmbedding()
        config = RuntimeConfig(recall_min_semantic_similarity=1.0)
        async with _runtime(tmp_path / "lexical.db", config, embedding_model=embedding) as runtime:
            scope = await _seed_recall_scope(runtime, "local")
            await _seed_topic_memories(runtime, scope, 1, embedding_model=embedding)
            prepared = await runtime.context.for_scope(scope).prepare(PrepareContextRequest(query=_QUERY))
            assert isinstance(prepared, PreparedContext) and prepared.content is not None
            assert "local memory" in prepared.content
            assert "alpha beta topic" in prepared.content
            assert "Keep the local evidence" in prepared.content

    asyncio.run(scenario())


def test_atomic_vector_search_uses_the_provider_query_input(tmp_path) -> None:
    class QueryEmbedding:
        profile = EmbeddingProfile(profile_id="query-input", model="query-input", dimension=2)
        queries = 0

        async def embed(self, texts):
            return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

        async def embed_query(self, texts):
            self.queries += 1
            return EmbeddingResult(vectors=tuple((-1.0, 0.0) for _ in texts))

    async def scenario() -> None:
        embedding = QueryEmbedding()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'query-input.db'}")),
            embedding_model=embedding,
        ) as runtime:
            scope = await _create_scope(runtime, "query-input")
            await _seed(runtime, scope, ["alpha beta gamma evidence"])
            assert runtime.atomic_memory is not None
            result = await runtime.atomic_memory.for_scope(scope).search("unrelated query", mode="vector")
            assert result.mode == "vector" and result.hits == ()
            assert result.embedding_calls == 1 and embedding.queries == 1

    asyncio.run(scenario())


def test_prepare_overlaps_experience_with_one_shared_query_embedding(tmp_path) -> None:
    async def scenario():
        experience_ready = asyncio.Event()
        embedding_ready = asyncio.Event()

        class Embedding:
            profile = EmbeddingProfile(profile_id="shared", model="shared", dimension=2)
            queries = 0

            async def embed(self, texts):
                if texts == (_QUERY,):
                    self.queries += 1
                    embedding_ready.set()
                    await experience_ready.wait()
                return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

        async def experience(scope_id, query, limit, **_kwargs):
            experience_ready.set()
            await embedding_ready.wait()
            return ExperienceSearchOutcome(mode="fts")

        embedding = Embedding()
        async with _runtime(tmp_path / "shared.db", embedding_model=embedding) as runtime:
            shared = await _create_scope(runtime, "shared")
            root = await _create_scope(runtime, "root", references=(shared,))
            await _seed(runtime, root, ["alpha beta gamma primary"])
            await _seed(runtime, shared, ["alpha beta gamma secondary"])
            await _seed_topic_memories(runtime, root, 1, embedding_model=embedding)
            runtime._experience_recall = experience
            request = PrepareContextRequest(query=_QUERY, max_bytes=8000, include_receipt=True)
            async with asyncio.timeout(10):
                prepared = await runtime.context.for_scope(root).prepare(request)
            assert embedding.queries == 1
            assert isinstance(prepared, PreparedContext)
            assert prepared.content and "primary" in prepared.content and "secondary" in prepared.content
            assert prepared.receipt is not None
            assert {item.family for item in prepared.receipt.retrieval.searches if item.mode == "hybrid"} == {
                "atomic-memory",
                "topic-memory",
            }

    asyncio.run(scenario())


def test_prepare_drains_referenced_scope_reads_during_close_while_rejecting_new_requests(tmp_path) -> None:
    async def scenario() -> None:
        primary_started = asyncio.Event()
        release_primary = asyncio.Event()

        class PausingEmbedding:
            profile = EmbeddingProfile(profile_id="shared", model="shared", dimension=2)

            async def embed(self, texts):
                if texts == (_QUERY,):
                    primary_started.set()
                    await release_primary.wait()
                return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

        async with _runtime(tmp_path / "shutdown-drain.db", embedding_model=PausingEmbedding()) as runtime:
            shared = await _create_scope(runtime, "shared")
            root = await _create_scope(runtime, "root", references=(shared,))
            await _seed(runtime, root, ["alpha beta gamma primary"])
            await _seed(runtime, shared, ["alpha beta gamma secondary"])
            request = PrepareContextRequest(query=_QUERY, max_bytes=8000)

            preparing = asyncio.create_task(runtime.context.for_scope(root).prepare(request))
            await asyncio.wait_for(primary_started.wait(), timeout=5)

            closing = asyncio.create_task(runtime.close())
            await asyncio.sleep(0)
            assert runtime._closing

            with pytest.raises(RuntimeError, match="closed"):
                await runtime.context.for_scope(root).prepare(request)

            release_primary.set()
            prepared = await asyncio.wait_for(preparing, timeout=5)
            await asyncio.wait_for(closing, timeout=5)

            assert isinstance(prepared, PreparedContext)
            assert prepared.content and "primary" in prepared.content and "secondary" in prepared.content
            with pytest.raises(RuntimeError, match="closed"):
                await runtime.context.for_scope(root).prepare(request)

    asyncio.run(scenario())


@pytest.mark.parametrize("read", ["default", "profile", "code"])
def test_prepare_inside_in_memory_shared_transaction_does_not_deadlock(read: str) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url="sqlite+aiosqlite:///:memory:"),
            runtime=RuntimeConfig(artifact_processing_families=()),
        )
        async with open_builtin_runtime(config) as runtime:
            shared = await _create_scope(runtime, "shared")
            root = await _create_scope(runtime, "root", references=(shared,))
            await _seed(runtime, root, ["alpha beta gamma primary"])
            await _seed(runtime, shared, ["alpha beta gamma secondary"])
            payload = {"query": _QUERY, "include_receipt": True, "include_code": read == "code"}
            if read == "profile":
                payload["assembly"] = {
                    "sections": [{"family": "memory", "limit": 6}, {"family": "profile", "limit": 1}]
                }
            request = PrepareContextRequest.model_validate(payload)
            async with runtime.primary_database.transaction():
                async with asyncio.timeout(5):
                    prepared = await runtime.context.for_scope(root).prepare(request)
            assert isinstance(prepared, PreparedContext)
            assert prepared.content and "primary" in prepared.content and "secondary" in prepared.content

    asyncio.run(scenario())


def test_a_spent_budget_keeps_the_cached_memory_vector_for_expansion(tmp_path) -> None:
    """A spent budget stops new embedding requests, not the use of a query vector already obtained.

    Atomic Memory embeds the query at once. A query this long gets its own bounded Topic Memory embedding, which times
    out and spends the budget. The vector-only Memory below round zero's semantic floor must still be admitted by the
    expansion round through the cached Atomic vector, without another provider call.
    """

    query = " ".join((_QUERY, *(f"term{index:02d}" for index in range(70))))
    topic_query = bounded_topic_memory_query(query)
    assert topic_query != query
    vector_only = "unrelated vector evidence"
    profile = EmbeddingProfile(
        profile_id="spent-budget", model="deterministic", dimension=2, distance="l2", normalization="unit"
    )

    class AtomicFastTopicSlowEmbedding:
        def __init__(self) -> None:
            self.profile = profile
            self.query_calls = 0

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            if query in texts:
                self.query_calls += 1
                await asyncio.sleep(0.05)
            elif topic_query in texts:
                self.query_calls += 1
                await asyncio.sleep(5)
            similarities = tuple(
                1.0 if text == query else 0.2 if text == vector_only else 0.31 for text in map(_embedded_body, texts)
            )
            return EmbeddingResult(
                vectors=tuple((similarity, math.sqrt(1.0 - similarity**2)) for similarity in similarities)
            )

    embedding = AtomicFastTopicSlowEmbedding()

    async def scenario() -> Any:
        async with _runtime(
            tmp_path / "spent-budget.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=1),
            embedding_model=embedding,
        ) as runtime:
            scope_id = await _create_scope(runtime, "spent-budget")
            await _seed(runtime, scope_id, ["alpha beta gamma vector evidence", vector_only])
            await _seed_topic_memories(runtime, scope_id, 1, embedding_model=embedding)
            # SQLite's optional math functions are not part of the backend requirements.
            provider = cast(Any, runtime._provider)
            async with provider.database.transaction() as connection:
                driver = (await connection.get_raw_connection()).driver_connection
                assert driver is not None
                await driver.create_function("power", 2, None)
            request = PrepareContextRequest(query=query, max_bytes=8000, include_receipt=True)
            return await runtime.context.for_scope(scope_id).prepare(request)

    prepared = asyncio.run(scenario())

    assert prepared.receipt is not None
    assert any(
        search.family == "topic-memory" and search.fallback_reason == "inference_timeout"
        for search in prepared.receipt.retrieval.searches
    )
    assert vector_only in (prepared.content or "")
    # This is the external inference-attempt budget for one request: Atomic once, Topic once.
    assert embedding.query_calls == 2


class _ParallelEmbedding:
    profile = EmbeddingProfile(profile_id="parallel", model="deterministic", dimension=3)

    def __init__(self, barrier: asyncio.Barrier | None = None) -> None:
        self.barrier = barrier
        self.queries = 0

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        if texts == (_QUERY,):
            self.queries += 1
            if self.barrier is not None:
                await self.barrier.wait()
        return EmbeddingResult(vectors=((1.0, 0.0, 0.0),) * len(texts))


def test_prepare_shares_one_query_embedding_across_overlapping_family_reads(migration_backend, monkeypatch):
    """Exercise the two independent snapshots without a machine-dependent timing threshold."""

    async def scenario():
        model = _ParallelEmbedding()
        config = BuiltinConfig(
            database=migration_backend.config, runtime=RuntimeConfig(artifact_processing_families=())
        )
        async with open_builtin_runtime(config, embedding_model=model) as runtime:
            scope = await _create_scope(runtime, "parallel")
            await _seed(runtime, scope, ["alpha beta gamma evidence"])
            await _seed_topic_memories(runtime, scope, 1, embedding_model=model)
            prepare = runtime.context.for_scope(scope).prepare
            request = PrepareContextRequest(query=_QUERY, max_bytes=8000, include_receipt=True)
            provider = cast(Any, runtime._provider)
            atomic = provider.atomic_memory.index
            topic = provider.repositories.topic_memories.index
            search_atomic, search_topic = atomic.search, topic.search
            pooled = not isinstance(config.database, SQLiteConfig)
            reads = asyncio.Barrier(2)
            blocked = asyncio.Event()
            stopped = asyncio.Event()
            cancel = False

            async def atomic_read(*args):
                if pooled:
                    await reads.wait()
                return await search_atomic(*args)

            async def topic_read(*args):
                if pooled:
                    await reads.wait()
                if cancel:
                    try:
                        blocked.set()
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
                return await search_topic(*args)

            with monkeypatch.context() as patch:
                patch.setattr(atomic, "search", atomic_read)
                patch.setattr(topic, "search", topic_read)
                prepared = await asyncio.wait_for(prepare(request), timeout=20)
                assert isinstance(prepared, PreparedContext)
                assert model.queries == 1
                assert prepared.content is not None
                assert "alpha beta gamma evidence" in prepared.content
                assert "alpha beta topic" in prepared.content
                assert prepared.receipt is not None
                assert {s.family for s in prepared.receipt.retrieval.searches if s.mode == "hybrid"} == {
                    "atomic-memory",
                    "topic-memory",
                }
                if pooled:
                    cancel = True
                    pending = asyncio.create_task(prepare(request))
                    try:
                        await asyncio.wait_for(blocked.wait(), timeout=20)
                    finally:
                        pending.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await pending
                    assert stopped.is_set()

    asyncio.run(scenario())


async def _seed_recall_scope(runtime: BuiltinRuntime, label: str, *, references: tuple[str, ...] = ()) -> str:
    scope = await _create_scope(runtime, label, references=references)
    await _seed(runtime, scope, [f"alpha beta gamma {label} memory"])
    await runtime.records.for_scope(scope).create_artifact(
        "experience",
        ArtifactWrite(
            content={
                "situation": _QUERY,
                "action": "Check the evidence",
                "outcome": "Verified",
                "lesson": f"Keep the {label} evidence",
            }
        ),
    )
    return scope


def test_prepare_overlaps_experience_and_scope_reads_in_authorized_order(migration_backend, monkeypatch):
    """A faster referenced Scope must not displace the caller's evidence or require another embedding."""

    async def scenario():
        pooled = not isinstance(migration_backend.config, SQLiteConfig)
        inference_and_experience = asyncio.Barrier(2)
        model = _ParallelEmbedding(inference_and_experience if pooled else None)
        config = BuiltinConfig(
            database=migration_backend.config,
            runtime=RuntimeConfig(artifact_processing_families=(), recall_embedding_timeout_seconds=20),
        )
        async with open_builtin_runtime(config, embedding_model=model) as runtime:
            reference = await _seed_recall_scope(runtime, "shared")
            primary = await _seed_recall_scope(runtime, "local", references=(reference,))
            provider = cast(Any, runtime._provider)
            search_experience = provider.experience_index.search
            search_atomic = provider.atomic_memory.index.search
            scope_reads = asyncio.Barrier(2)
            reference_done = asyncio.Event()
            authorized: set[str] = set()

            async def authorize(scopes):
                assert scopes == (primary, reference)
                authorized.update(scopes)

            async def experience_read(connection, scope, *args, **kwargs):
                assert scope in authorized
                if pooled and scope == primary:
                    await inference_and_experience.wait()
                return await search_experience(connection, scope, *args, **kwargs)

            async def atomic_read(connection, scope, request):
                assert scope in authorized
                if pooled:
                    await scope_reads.wait()
                    if scope == primary:
                        await reference_done.wait()
                result = await search_atomic(connection, scope, request)
                reference_done.set()
                return result

            prepare = runtime.context.for_scope(primary).prepare
            request = PrepareContextRequest(query=_QUERY, include_receipt=True)
            with monkeypatch.context() as patch:
                patch.setattr(provider.experience_index, "search", experience_read)
                patch.setattr(provider.atomic_memory.index, "search", atomic_read)
                async with asyncio.timeout(20):
                    prepared = await prepare(request, authorize_scopes=authorize)
            assert model.queries == 1
            assert isinstance(prepared, PreparedContext) and prepared.content and prepared.receipt
            assert prepared.content.index("local memory") < prepared.content.index("shared memory")
            assert prepared.content.index("local evidence") < prepared.content.index("shared evidence")
            assert [(s.kind, s.artifact_address.scope_id) for s in prepared.receipt.selected if s.artifact_address] == [
                ("atomic-memory", primary),
                ("experience", primary),
                ("atomic-memory", reference),
                ("experience", reference),
            ]
            if pooled:
                model.barrier = None
                await _check_reference_cleanup(runtime, primary, reference, request, monkeypatch)

    asyncio.run(scenario())


async def _check_reference_cleanup(runtime, primary, reference, request, monkeypatch):
    """Cancellation and a failed primary read must both drain a pending reference."""
    prepare = runtime.context.for_scope(primary).prepare
    provider = runtime._provider
    search_atomic = provider.atomic_memory.index.search
    search_experience = provider.experience_index.search
    blocked = asyncio.Event()
    stopped = asyncio.Event()
    records = []

    async def capture(record):
        records.append(record)

    async def experience_read(connection, scope, *args, **kwargs):
        if scope == reference:
            try:
                blocked.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return await search_experience(connection, scope, *args, **kwargs)

    async def atomic_read(connection, scope, query):
        if scope == primary:
            await blocked.wait()
            raise RuntimeError("primary")
        return await search_atomic(connection, scope, query)

    monkeypatch.setattr(provider.experience_index, "search", experience_read)
    pending = asyncio.create_task(prepare(request))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=20)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert stopped.is_set()

    # Cancelling a sibling cannot overwrite the actual failure in diagnostics.
    stopped.clear()
    blocked.clear()
    monkeypatch.setattr(provider.atomic_memory.index, "search", atomic_read)
    async with asyncio.timeout(20):
        with pytest.raises(RuntimeError, match="primary"):
            await prepare(request, diagnostic_sink=capture)
    assert stopped.is_set()
    assert records[0]["diagnostics_payload"]["failed_stage"] == "atomic-memory.search"


def test_a_spent_budget_keeps_the_cached_vector_for_topic_memory(tmp_path) -> None:
    """Topic Memory keeps searching by vector with the query vector Atomic Memory obtained, after the budget is spent.

    The provider answers Atomic Memory's query embedding only as the budget runs out: the vector arrives, and the wait
    spends the budget. Topic Memory then searches with that cached vector instead of a new request, so a Topic Memory
    that only the vector channel finds still reaches the prepared content.
    """

    budget = 0.2
    vector_only = "orchard ledger"

    class SlowAnswerEmbedding:
        profile = EmbeddingProfile(profile_id="slow-answer", model="deterministic", dimension=2)

        def __init__(self) -> None:
            self.query_calls = 0

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            if texts == (_QUERY,):
                self.query_calls += 1
                # Not yielding lets the answer arrive after the deadline instead of being cancelled at it.
                time.sleep(budget * 1.5)  # noqa: ASYNC251
            similarities = tuple(1.0 if text == _QUERY else 0.9 if vector_only in text else 0.1 for text in texts)
            return EmbeddingResult(
                vectors=tuple((similarity, math.sqrt(1.0 - similarity**2)) for similarity in similarities)
            )

    embedding = SlowAnswerEmbedding()

    async def scenario() -> Any:
        async with _runtime(
            tmp_path / "spent-budget-topic.db",
            RuntimeConfig(recall_embedding_timeout_seconds=budget),
            embedding_model=embedding,
        ) as runtime:
            scope_id = await _create_scope(runtime, "spent-budget-topic")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            await _seed_topic_memory(
                runtime,
                scope_id,
                "vector-only-topic",
                TopicMemoryContent(title=vector_only, summary="Seasonal accounts", detail="unrelated detail"),
                embedding,
            )
            request = PrepareContextRequest(query=f"  {_QUERY}\t ", max_bytes=8000, include_receipt=True)
            return await runtime.context.for_scope(scope_id).prepare(request)

    prepared = asyncio.run(scenario())

    assert prepared.receipt is not None
    assert all(search.fallback_reason == "none" for search in prepared.receipt.retrieval.searches)
    assert vector_only in (prepared.content or "")
    # This is the external inference-attempt budget for one request: Topic Memory reuses Atomic Memory's vector.
    assert embedding.query_calls == 1


def test_prepare_delivers_final_recall_effort_to_the_optional_sink(tmp_path) -> None:
    async def scenario() -> None:
        observed = []

        async def sink(effort) -> None:
            observed.append(effort)

        database = tmp_path / "sink.db"
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(
                recall_gate_enabled=True,
                recall_gate_min_candidates=1,
                recall_gate_min_top_gap=0.0,
            ),
        )
        async with open_builtin_runtime(
            config,
            recall_effort_sink=sink,
        ) as runtime:
            scope_id = await _create_scope(runtime, "sink")
            await _seed(runtime, scope_id, ["alpha beta gamma " + "evidence " * 500])
            prepared = await runtime.context.for_scope(scope_id).prepare(_memory_request(max_bytes=800))
            assert isinstance(prepared, PreparedContext)
            assert await _effort_rows(runtime) == []

        assert prepared.status == "ready"
        assert len(observed) == 1
        assert observed[0].rounds == 1
        assert observed[0].truncated_items == 1
        assert observed[0].dropped_items == 0
        assert not hasattr(prepared, "recall_effort")

    asyncio.run(scenario())


def test_recall_effort_sink_failure_does_not_fail_prepare(tmp_path, caplog) -> None:
    async def scenario() -> None:
        async def sink(_effort) -> None:
            raise RuntimeError("sink failed")  # noqa: TRY003

        database = tmp_path / "sink-failure.db"
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(recall_gate_enabled=True),
        )
        async with open_builtin_runtime(
            config,
            recall_effort_sink=sink,
        ) as runtime:
            scope_id = await _create_scope(runtime, "sink-failure")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            prepared = await runtime.context.for_scope(scope_id).prepare(_memory_request())
            assert isinstance(prepared, PreparedContext)
            assert await _effort_rows(runtime) == []

        assert prepared.status == "ready"
        assert any(record.message == "Recall effort sink failed" for record in caplog.records)

    asyncio.run(scenario())


def test_disabled_gate_does_not_call_recall_effort_sink(tmp_path) -> None:
    async def scenario() -> None:
        calls = 0

        async def sink(_effort) -> None:
            nonlocal calls
            calls += 1

        database = tmp_path / "sink-disabled.db"
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(recall_gate_enabled=False),
        )
        async with open_builtin_runtime(
            config,
            recall_effort_sink=sink,
        ) as runtime:
            scope_id = await _create_scope(runtime, "sink-disabled")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            prepared = await runtime.context.for_scope(scope_id).prepare(_memory_request())
            assert isinstance(prepared, PreparedContext)

        assert prepared.status == "ready"
        assert calls == 0

    asyncio.run(scenario())


def test_default_recorder_is_a_noop_when_gate_is_disabled(tmp_path) -> None:
    async def scenario() -> None:
        async with _runtime(tmp_path / "effort-disabled.db") as runtime:
            scope_id = await _create_scope(runtime, "effort-disabled")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            prepared = await runtime.context.for_scope(scope_id).prepare(_memory_request())
            assert isinstance(prepared, PreparedContext)
            assert isinstance(prepared, PreparedContext)
            assert prepared.status == "ready"
            assert await _effort_rows(runtime) == []

    asyncio.run(scenario())


def test_parallel_prepare_keeps_topic_citation_when_a_write_precedes_the_atomic_read(migration_backend, monkeypatch):
    """Each family cites the revision it read, even if a writer committed between their snapshots."""

    def policy(summary):
        return ArtifactWrite(
            content={"title": "alpha beta gamma rollback policy", "summary": summary, "detail": summary}
        )

    async def scenario():
        config = BuiltinConfig(
            database=migration_backend.config, runtime=RuntimeConfig(artifact_processing_families=())
        )
        async with open_builtin_runtime(config, embedding_model=_ParallelEmbedding()) as runtime:
            scope = await _create_scope(runtime, "snapshots")
            records = runtime.records.for_scope(scope)
            topic = await records.create_artifact("topic-memory", policy("Ask the operator"))
            context = runtime.context.for_scope(scope)
            request = PrepareContextRequest.model_validate({
                "query": _QUERY,
                "include_receipt": True,
                "assembly": {"sections": [{"family": "memory", "limit": 1}, {"family": "topic-memory", "limit": 1}]},
            })
            topic_read = asyncio.Event()
            committed = asyncio.Event()
            search_topic = TopicMemorySearcher.search_legacy
            read_atomic = ScopedAtomicMemory._read

            async def read_before_write(*args, **kwargs):
                result = await search_topic(*args, **kwargs)
                topic_read.set()
                return result

            @asynccontextmanager
            async def read_after_write(*args, **kwargs):
                await committed.wait()
                async with read_atomic(*args, **kwargs) as connection:
                    yield connection

            with monkeypatch.context() as patch:
                if isinstance(config.database, SQLiteConfig):
                    # The events keep SQLite transactions disjoint while we exercise the pooled schedule.
                    patch.setattr(context, "_pooled_recall", lambda: True)
                patch.setattr(TopicMemorySearcher, "search_legacy", read_before_write)
                patch.setattr(ScopedAtomicMemory, "_read", read_after_write)
                async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
                    pending = tasks.create_task(context.prepare(request))
                    await topic_read.wait()
                    await records.replace_artifact(
                        "topic-memory", topic.artifact_id, '"revision:1"', policy("Roll back automatically")
                    )
                    fact = await records.create_artifact(
                        "atomic-memory",
                        ArtifactWrite(content={"kind": "fact", "text": "alpha beta gamma new policy is active"}),
                    )
                    committed.set()

            for prepared, revision, expected, absent in (
                (pending.result(), 1, "Ask the operator", "Roll back automatically"),
                (await context.prepare(request), 2, "Roll back automatically", "Ask the operator"),
            ):
                assert isinstance(prepared, PreparedContext) and prepared.content and prepared.receipt
                assert "new policy is active" in prepared.content
                assert f'family="atomic-memory", id="{fact.artifact_id}", revision=1' in prepared.content
                assert expected in prepared.content and absent not in prepared.content
                assert f'family="topic-memory", id="{topic.artifact_id}", revision={revision}' in prepared.content
                assert [
                    (address.scope_id, address.artifact.artifact_id, address.artifact.revision)
                    for item in prepared.receipt.selected
                    if item.kind == "topic-memory" and (address := item.artifact_address)
                ] == [(scope, topic.artifact_id, revision)]

    asyncio.run(scenario())
