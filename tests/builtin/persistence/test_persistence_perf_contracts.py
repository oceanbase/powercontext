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

"""Contract, query-budget, and differential tests for PR 2 persistence optimizations."""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
from collections import defaultdict
from typing import Any

import pytest
import rfc8785
from sqlalchemy import event, insert, select, text, update

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.search import (
    DEFAULT_ADMISSION_FLOOR,
    AdmissionFloor,
    admits_fts_text,
    analyze_text,
    fts_query_requirements,
)
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryProjection,
    chunk_topic_memory_detail,
)
from powercontext.builtin.artifacts.topic_memory.errors import TopicMemoryCapabilityError
from powercontext.builtin.artifacts.topic_memory.fusion import admits_topic_memory_vector_distance
from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProposal
from powercontext.builtin.artifacts.topic_memory.relatedness import (
    topic_memory_lexical_signature,
    topic_memory_related_components,
)
from powercontext.builtin.persistence.atomic_memory_index import (
    AtomicMemoryIndexError,
    AtomicMemoryIndexFilter,
    AtomicMemoryProjection,
    AtomicMemorySearchRequest,
    PreparedAtomicMemoryProjection,
    atomic_memory_embedding_input_hash,
    atomic_memory_profile_fingerprint,
    atomic_memory_vector_probe_distance_bounds,
)
from powercontext.builtin.persistence.errors import IdentityMismatchError, InvalidStoredPayloadError
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.sqlite.topic_memory_index import (
    SQLITE_TOPIC_MEMORY_FTS_TABLES,
    SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE,
    SQLITE_TOPIC_MEMORY_VECTOR_TABLES,
    SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE,
    SQLiteTopicMemoryVectorIndex,
)
from powercontext.builtin.persistence.tables import BUILTIN_TABLES, SOURCES_TABLE
from powercontext.builtin.persistence.tags import RelationalTagService
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime.relational import RelationalContexts
from powercontext.builtin.sources.content import CONTENT_SOURCE_ADAPTER, ContentSource
from powercontext.builtin.tags import ArtifactTagTarget, TagFilter, TagQuery
from powercontext.sources import SourceMaterialization, SourceObservation


class _SQLCounter:
    def __init__(self, sync_engine: Any) -> None:
        self._engine = sync_engine
        self.count = 0

    def _listener(self, *_args: object) -> None:
        self.count += 1

    def __enter__(self) -> _SQLCounter:
        self.count = 0
        event.listen(self._engine, "before_cursor_execute", self._listener)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._listener)


def _clamped_sim(distance: float) -> float:
    return max(-1.0, min(1.0, 1.0 - (distance * distance) / 2.0))


def _unit_vec(rng: random.Random, dim: int) -> tuple[float, ...]:
    vals = [rng.gauss(0.0, 1.0) for _ in range(dim)]
    norm = math.sqrt(sum(v * v for v in vals))
    return tuple(v / norm for v in vals)


def _mix_unit_vec(base: tuple[float, ...], ortho: tuple[float, ...], target_cos: float) -> tuple[float, ...]:
    dot = sum(a * b for a, b in zip(base, ortho, strict=True))
    perp = [b - dot * a for a, b in zip(base, ortho, strict=True)]
    pnorm = math.sqrt(sum(v * v for v in perp))
    perp_u = [v / pnorm for v in perp]
    s = math.sqrt(max(0.0, 1.0 - target_cos * target_cos))
    mixed = [target_cos * a + s * b for a, b in zip(base, perp_u, strict=True)]
    mnorm = math.sqrt(sum(v * v for v in mixed))
    return tuple(v / mnorm for v in mixed)


def _probe_oracle(
    specs: list[tuple[str, str, str, tuple[str, ...], tuple[float, ...]]],
    texts: dict[str, str],
    req: AtomicMemorySearchRequest,
    floor: AdmissionFloor,
) -> bool:
    current_floor = DEFAULT_ADMISSION_FLOOR if req.admission is None else req.admission
    eligible = [
        (aid, texts[aid], vec)
        for sid, aid, kind, tags, vec in specs
        if sid == "scope-a"
        and (req.filters.kind is None or kind == req.filters.kind)
        and _matches_tag_filter(tags, req.filters.tag_filter)
    ]
    if req.mode in {"fts", "hybrid"} and _oracle_fts_recoverable(eligible, req.query, current_floor, floor):
        return True
    if req.mode in {"vector", "hybrid"}:
        assert req.query_vector is not None
        return _oracle_vector_recoverable(eligible, req.query_vector, current_floor, floor)
    return False


def _matches_tag_filter(tags: tuple[str, ...], tag_filter: TagFilter | None) -> bool:
    if tag_filter is None:
        return True
    tag_set = set(tags)
    keys = set(tag_filter.keys)
    return keys.issubset(tag_set) if tag_filter.match == "all" else bool(keys & tag_set)


def _oracle_fts_recoverable(
    eligible: list[tuple[str, str, tuple[float, ...]]],
    query: str,
    current_floor: AdmissionFloor,
    floor: AdmissionFloor,
) -> bool:
    terms, cur_req = fts_query_requirements(query, floor=current_floor)
    _, low_req = fts_query_requirements(query, floor=floor)
    if not terms or low_req >= cur_req or low_req > len(terms):
        return False
    term_set = set(terms)
    return any(low_req <= len(term_set & set(analyze_text(body).split())) < cur_req for _, body, _ in eligible)


def _oracle_vector_recoverable(
    eligible: list[tuple[str, str, tuple[float, ...]]],
    query_vector: tuple[float, ...],
    current_floor: AdmissionFloor,
    floor: AdmissionFloor,
) -> bool:
    for _, _, vec in eligible:
        distance = math.sqrt(sum((a - b) ** 2 for a, b in zip(vec, query_vector, strict=True)))
        sim = _clamped_sim(distance)
        if floor.min_semantic_similarity <= sim < current_floor.min_semantic_similarity:
            return True
    return False


def _reference_related_components(
    proposals: tuple[TopicMemoryProposal, ...],
    secondary: tuple[frozenset[str], ...],
    vectors: tuple[tuple[float, ...], ...],
) -> tuple[tuple[int, ...], ...]:
    parents = list(range(len(proposals)))

    def find(idx: int) -> int:
        while parents[idx] != idx:
            parents[idx] = parents[parents[idx]]
            idx = parents[idx]
        return idx

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parents[max(ra, rb)] = min(ra, rb)

    sigs = tuple(topic_memory_lexical_signature(p.content) for p in proposals)
    for left in range(len(proposals)):
        for right in range(left + 1, len(proposals)):
            if _pair_related_ref(proposals, secondary, vectors, sigs, left, right):
                union(left, right)
    groups: dict[int, list[int]] = {}
    for idx in range(len(proposals)):
        groups.setdefault(find(idx), []).append(idx)
    return tuple(tuple(v) for _, v in sorted(groups.items()))


def _pair_related_ref(
    proposals: tuple[TopicMemoryProposal, ...],
    secondary: tuple[frozenset[str], ...],
    vectors: tuple[tuple[float, ...], ...],
    sigs: tuple[str, ...],
    left: int,
    right: int,
) -> bool:
    if proposals[left].candidate_id is not None and proposals[left].candidate_id == proposals[right].candidate_id:
        return True
    if secondary[left] & secondary[right]:
        return True
    lt = f"{proposals[left].content.title}\n{proposals[left].content.summary}\n{proposals[left].content.detail}"
    rt = f"{proposals[right].content.title}\n{proposals[right].content.summary}\n{proposals[right].content.detail}"
    lex = bool(sigs[left] and sigs[right]) and admits_fts_text(sigs[left], rt) and admits_fts_text(sigs[right], lt)
    dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(vectors[left], vectors[right], strict=True)))
    return lex or admits_topic_memory_vector_distance(dist)


def test_vector_probe_distance_bounds_exact_equivalence() -> None:
    thresholds = (
        -1.5,
        -1.0,
        math.nextafter(-1.0, 1.0),
        -0.5,
        0.0,
        0.3,
        0.5,
        0.85,
        math.nextafter(1.0, 0.0),
        1.0,
        1.5,
    )
    rng = random.Random(7)  # noqa: S311
    sample_distances = [0.0, math.sqrt(math.ulp(1.0)), 1e-6, 0.5, 1.0, math.sqrt(2.0), 1.9, 2.0, 2.00001]
    sample_distances.extend(rng.uniform(0.0, 2.1) for _ in range(100))

    for current in thresholds:
        for lower in thresholds:
            bounds = atomic_memory_vector_probe_distance_bounds(current, lower)
            if bounds is None:
                for d in sample_distances:
                    sim = _clamped_sim(d)
                    assert not (lower <= sim < current), f"Missed match for d={d}, current={current}, lower={lower}"
                continue
            min_d, max_d = bounds
            assert min_d >= 0.0
            assert min_d <= max_d
            edge_points = [min_d]
            if min_d > 0.0:
                edge_points.append(math.nextafter(min_d, 0.0))
            if math.isfinite(max_d):
                edge_points.extend([max_d, math.nextafter(max_d, math.inf)])
            else:
                edge_points.extend([2.0, 2.5, 10.0])
            for d in (*edge_points, *sample_distances):
                sim = _clamped_sim(d)
                expected = lower <= sim < current
                actual = min_d <= d <= max_d
                assert actual == expected, f"Mismatch at d={d}, current={current}, lower={lower}, bounds={bounds}"


def test_sqlite_probe_recoverable_differential_and_edge_cases() -> None:
    async def scenario() -> None:
        dim = 16
        rng = random.Random(123)  # noqa: S311
        profile_meta = EmbeddingProfile(
            profile_id="diff-16",
            model="diff-16",
            dimension=dim,
            normalization="unit",
        )
        fingerprint = atomic_memory_profile_fingerprint(profile_meta)
        q_vec = _unit_vec(rng, dim)
        specs: list[tuple[str, str, str, tuple[str, ...], tuple[float, ...]]] = [
            ("scope-a", "mem-0", "fact", ("alpha",), _mix_unit_vec(q_vec, _unit_vec(rng, dim), 0.92)),
            ("scope-a", "mem-1", "fact", ("alpha", "beta"), _mix_unit_vec(q_vec, _unit_vec(rng, dim), 0.55)),
            ("scope-a", "mem-2", "preference", ("beta",), _mix_unit_vec(q_vec, _unit_vec(rng, dim), 0.25)),
            ("scope-a", "mem-3", "fact", (), tuple(-x for x in q_vec)),
            ("scope-b", "mem-other", "fact", ("alpha",), _mix_unit_vec(q_vec, _unit_vec(rng, dim), 0.45)),
        ]
        texts = {
            "mem-0": "orchid cedar quartz",
            "mem-1": "orchid velvet",
            "mem-2": "orchid",
            "mem-3": "unrelated basalt granite",
            "mem-other": "orchid cedar",
        }
        index = SQLiteAtomicMemoryIndex(profile_meta)
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES, load_vector_extension=True) as prof:
            async with prof.database.transaction() as conn:
                await index.initialize(conn)
                await _seed_probe_projections(conn, index, specs, texts, profile_meta, fingerprint)
            await _assert_probe_matrix(prof, index, specs, texts, q_vec, profile_meta)
            await _assert_probe_corrupt_vector_raises(prof, index, q_vec, profile_meta)

    asyncio.run(scenario())


async def _seed_probe_projections(
    conn: Any,
    index: SQLiteAtomicMemoryIndex,
    specs: list[tuple[str, str, str, tuple[str, ...], tuple[float, ...]]],
    texts: dict[str, str],
    profile_meta: EmbeddingProfile,
    fingerprint: str,
) -> None:
    by_scope: dict[str, list[AtomicMemoryProjection]] = defaultdict(list)
    for sid, aid, kind, tags, vec in specs:
        body = texts[aid]
        by_scope[sid].append(
            AtomicMemoryProjection(
                artifact_ref=ArtifactRef(family="atomic-memory", artifact_id=aid, revision=1),
                state_version=1,
                tag_keys=tags,
                prepared=PreparedAtomicMemoryProjection(
                    content_hash=hashlib.sha256(body.encode()).hexdigest(),
                    kind=kind,
                    text=body,
                    description="",
                    searchable_text=analyze_text(body),
                    embedding=vec,
                    embedding_profile=profile_meta,
                    profile_fingerprint=fingerprint,
                    embedding_input_hash=atomic_memory_embedding_input_hash(kind, body),
                ),
            )
        )
    for sid, projs in by_scope.items():
        await index.replace_many(conn, sid, projs)


async def _assert_probe_matrix(
    prof: SQLiteProfile,
    index: SQLiteAtomicMemoryIndex,
    specs: list[tuple[str, str, str, tuple[str, ...], tuple[float, ...]]],
    texts: dict[str, str],
    q_vec: tuple[float, ...],
    profile_meta: EmbeddingProfile,
) -> None:
    queries = (
        "orchid cedar quartz amber topaz",
        "orchid velvet",
        "absentone absenttwo absentthree",
        "!!!",
    )
    filters = (
        AtomicMemoryIndexFilter(),
        AtomicMemoryIndexFilter(kind="fact"),
        AtomicMemoryIndexFilter(tag_filter=TagFilter(tags=("alpha",))),
        AtomicMemoryIndexFilter(tag_filter=TagFilter(tags=("alpha", "beta"), match="any")),
    )
    floor_pairs = (
        (
            AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=0.80),
            AdmissionFloor(lexical_coverage=0.2, lexical_min_matched_terms=1, min_semantic_similarity=0.40),
        ),
        (
            AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=0.40),
            AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=0.40),
        ),
        (
            AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=-0.5),
            AdmissionFloor(lexical_coverage=0.2, lexical_min_matched_terms=1, min_semantic_similarity=-1.0),
        ),
        (
            AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=1.0),
            AdmissionFloor(lexical_coverage=0.2, lexical_min_matched_terms=1, min_semantic_similarity=0.85),
        ),
    )
    async with prof.database.transaction() as conn:
        for mode in ("fts", "vector", "hybrid"):
            for query in queries:
                for flt in filters:
                    for cur_f, low_f in floor_pairs:
                        req = AtomicMemorySearchRequest(
                            query=query,
                            filters=flt,
                            mode=mode,
                            limit=5,
                            query_vector=None if mode == "fts" else q_vec,
                            embedding_profile=None if mode == "fts" else profile_meta,
                            admission=cur_f,
                        )
                        actual = await index.probe_recoverable(conn, "scope-a", req, low_f)
                        expected = _probe_oracle(specs, texts, req, low_f)
                        assert actual == expected, f"mode={mode} q={query!r} flt={flt} cur={cur_f} low={low_f}"


async def _assert_probe_corrupt_vector_raises(
    prof: SQLiteProfile,
    index: SQLiteAtomicMemoryIndex,
    q_vec: tuple[float, ...],
    profile_meta: EmbeddingProfile,
) -> None:
    async with prof.database.transaction() as conn:
        await conn.execute(
            update(index.table)
            .where(index.table.c.scope_id == "scope-a", index.table.c.artifact_id == "mem-3")
            .values(embedding=None, profile_fingerprint=None, embedding_input_hash=None)
        )
        noop_vec_req = AtomicMemorySearchRequest(
            query="orchid",
            filters=AtomicMemoryIndexFilter(),
            mode="vector",
            limit=5,
            query_vector=q_vec,
            embedding_profile=profile_meta,
            admission=AdmissionFloor(min_semantic_similarity=0.3),
        )
        with pytest.raises(AtomicMemoryIndexError, match="incomplete"):
            await index.probe_recoverable(conn, "scope-a", noop_vec_req, AdmissionFloor(min_semantic_similarity=0.3))
        hybrid_fts_hit_req = AtomicMemorySearchRequest(
            query="orchid cedar quartz amber topaz",
            filters=AtomicMemoryIndexFilter(),
            mode="hybrid",
            limit=5,
            query_vector=q_vec,
            embedding_profile=profile_meta,
            admission=AdmissionFloor(lexical_coverage=0.6, lexical_min_matched_terms=2, min_semantic_similarity=0.8),
        )
        with pytest.raises(AtomicMemoryIndexError, match="incomplete"):
            await index.probe_recoverable(
                conn,
                "scope-a",
                hybrid_fts_hit_req,
                AdmissionFloor(lexical_coverage=0.2, lexical_min_matched_terms=1, min_semantic_similarity=0.4),
            )


def test_tag_query_and_list_scopes_stay_within_constant_sql_budget() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as prof:
            counters: defaultdict[str, int] = defaultdict(int)

            def new_id(kind: str) -> str:
                counters[kind] += 1
                return f"{kind}-{counters[kind]:04d}"

            contexts = RelationalContexts(
                database=prof.database,
                atomic_memory_index=SQLiteAtomicMemoryIndex(),
                id_factory=new_id,
                cursor_secret=b"perf-contract-secret-at-least-32-bytes",
            )
            async with prof.database.transaction() as conn:
                await contexts.atomic_memory_index.initialize(conn)
            records = contexts.records
            tags = RelationalTagService(
                prof.database,
                contexts.repositories.artifacts,
                cursor_secret=b"perf-tag-contract-secret-32-bytes-ok",
            )

            for i in range(25):
                created = await records.create_artifact(
                    "scope-tags",
                    "atomic-memory",
                    ArtifactWrite(content={"kind": "fact", "text": f"Fact {i}"}),
                )
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=created.artifact_id)
                empty = await tags.get("scope-tags", target)
                await tags.replace(
                    "scope-tags",
                    target,
                    ("alpha", "beta") if i % 2 == 0 else ("alpha",),
                    expected_etag=empty.etag,
                )

            with _SQLCounter(prof.database.engine.sync_engine) as counter:
                page = await tags.query("scope-tags", TagQuery(tags=("alpha",), limit=25))
            assert len(page.items) == 25
            assert page.next_cursor is None
            assert counter.count <= 6

            for s_idx in range(15):
                sid = f"scope-list-{s_idx:02d}"
                await records.create_source(sid, "content", {"s": s_idx})
                if s_idx % 2 == 0:
                    await records.create_artifact(
                        sid,
                        "atomic-memory",
                        ArtifactWrite(content={"kind": "fact", "text": f"Scope {s_idx}"}),
                    )

            with _SQLCounter(prof.database.engine.sync_engine) as counter:
                first_page = await records.list_scopes(limit=10, cursor=None)
            assert len(first_page.items) == 10
            assert first_page.next_cursor is not None
            assert counter.count <= 4

            second_page = await records.list_scopes(limit=10, cursor=first_page.next_cursor)
            all_scopes = {item.scope_id: item for item in (*first_page.items, *second_page.items)}
            assert all_scopes["scope-list-00"].source_count == 2
            assert all_scopes["scope-list-00"].artifact_count == 1
            assert all_scopes["scope-list-01"].source_count == 1
            assert all_scopes["scope-list-01"].artifact_count == 0

    asyncio.run(scenario())


def test_source_duplicate_batch_budget_legacy_header_upgrade_and_decode_errors() -> None:
    async def scenario() -> None:
        repo = SourceRepository((CONTENT_SOURCE_ADAPTER,))
        async with SQLiteProfile.open(SQLiteConfig(), tables=BUILTIN_TABLES) as prof:
            batch = tuple(
                ContentSource(
                    name=f"dup-{i:02d}",
                    materialization=SourceMaterialization.CAPTURED,
                    content=f"Body {i}",
                    metadata={"idx": i},
                )
                for i in range(20)
            )
            async with prof.database.transaction() as conn:
                created = await repo.add_many_with_status(conn, "scope-src", batch)
                assert all(is_new for _, is_new in created)

            with _SQLCounter(prof.database.engine.sync_engine) as counter:
                async with prof.database.transaction() as conn:
                    replayed = await repo.add_many_with_status(conn, "scope-src", batch)
            assert all(not is_new for _, is_new in replayed)
            assert counter.count <= 5

            legacy_src = ContentSource(
                name="legacy-1",
                materialization=SourceMaterialization.CAPTURED,
                content="Legacy body",
            )
            legacy_payload = rfc8785.dumps({
                "encoding": "powercontext-source-v1",
                "representation": "native",
                "value": legacy_src.model_dump(mode="json", by_alias=True),
            })
            async with prof.database.transaction() as conn:
                await conn.execute(
                    insert(SOURCES_TABLE).values(
                        scope_id="scope-legacy",
                        source_type="content",
                        source_id="legacy-1",
                        payload=legacy_payload,
                        journal_position=1,
                    )
                )
                res = await repo.add_many_with_status(conn, "scope-legacy", (legacy_src,))
                assert res[0][1] is False
                assert res[0][0].value == legacy_src

                obs = SourceObservation(
                    name="obs-1",
                    source_type="external-obs",
                    materialization=SourceMaterialization.CAPTURED,
                    definition_fingerprint="sha256:" + ("0" * 64),
                    payload={
                        "name": "obs-1",
                        "definition_version": "1",
                        "materialization": "captured",
                        "k": "v",
                    },
                )
                saved_obs, obs_new = await repo.add_with_status(conn, "scope-obs", obs)
                assert obs_new
                raw_obs = (
                    (await conn.execute(select(SOURCES_TABLE).where(SOURCES_TABLE.c.scope_id == "scope-obs")))
                    .mappings()
                    .one()
                )
                assert repo.decode_source(raw_obs).value == saved_obs.value

            with pytest.raises(InvalidStoredPayloadError):
                repo.decode_source({
                    "source_type": "content",
                    "source_id": "bad",
                    "payload": b"{not json",
                    "journal_position": 1,
                })
            with pytest.raises(IdentityMismatchError):
                repo.decode_source({
                    "source_type": "content",
                    "source_id": "wrong-id",
                    "payload": legacy_payload,
                    "journal_position": 1,
                })

    asyncio.run(scenario())


def test_sqlite_topic_vector_replace_many_batches_and_caches_chunk_analysis() -> None:
    async def scenario() -> None:
        dim = 16
        rng = random.Random(55)  # noqa: S311
        profile_meta = EmbeddingProfile(
            profile_id="topic-16",
            model="topic-16",
            dimension=dim,
            normalization="unit",
        )
        items: list[tuple[ArtifactRef, TopicMemoryProjection]] = []
        for i in range(10):
            para = f"Topic {i} section notes about consensus and storage. " * 25
            detail = f"# A\n\n{para}\n\n# B\n\n{para}"
            content = TopicMemoryContent(title=f"Topic {i}", summary=f"Summary {i}", detail=detail)
            chunks = chunk_topic_memory_detail(detail)
            proj = TopicMemoryProjection(
                content=content,
                chunks=chunks,
                topic_searchable_text=analyze_text(f"{content.title}\n{content.summary}"),
                topic_embedding=_unit_vec(rng, dim),
                chunk_embeddings=tuple(_unit_vec(rng, dim) for _ in chunks),
                embedding_profile=profile_meta,
            )
            dumped_before = proj.model_dump()
            analyzed_first = proj.chunk_searchable_texts()
            analyzed_second = proj.chunk_searchable_texts()
            assert analyzed_first is analyzed_second
            assert analyzed_first == tuple(analyze_text(chunk.text) for chunk in chunks)
            assert proj.model_dump() == dumped_before
            items.append((ArtifactRef(family="topic-memory", artifact_id=f"topic-{i:02d}", revision=1), proj))

        vec_index = SQLiteTopicMemoryVectorIndex(profile_meta)
        async with SQLiteProfile.open(
            SQLiteConfig(),
            tables=(*BUILTIN_TABLES, *SQLITE_TOPIC_MEMORY_FTS_TABLES, *SQLITE_TOPIC_MEMORY_VECTOR_TABLES),
            load_vector_extension=True,
        ) as prof:
            async with prof.database.transaction() as conn:
                await vec_index.initialize(conn)
                await vec_index.replace_many(conn, "scope-topic", items)

            updated_ref = ArtifactRef(family="topic-memory", artifact_id="topic-00", revision=2)
            replace_batch = [*items, (updated_ref, items[0][1])]
            with _SQLCounter(prof.database.engine.sync_engine) as counter:
                async with prof.database.transaction() as conn:
                    await vec_index.replace_many(conn, "scope-topic", replace_batch)
            assert counter.count <= 12

            async with prof.database.transaction() as conn:
                topic_rows = (
                    (
                        await conn.execute(
                            select(
                                SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE.c.artifact_id,
                                SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE.c.revision,
                                SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE.c.vector_id,
                            ).where(SQLITE_TOPIC_MEMORY_VECTOR_TOPICS_TABLE.c.scope_id == "scope-topic")
                        )
                    )
                    .mappings()
                    .all()
                )
                assert len(topic_rows) == 10
                by_id = {row["artifact_id"]: row for row in topic_rows}
                assert by_id["topic-00"]["revision"] == 2
                chunk_rows = (
                    (
                        await conn.execute(
                            select(
                                SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.artifact_id,
                                SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.revision,
                            ).where(SQLITE_TOPIC_MEMORY_VECTOR_CHUNKS_TABLE.c.scope_id == "scope-topic")
                        )
                    )
                    .mappings()
                    .all()
                )
                assert len(chunk_rows) == sum(len(proj.chunks) for _, proj in items)
                assert all(row["revision"] == 2 for row in chunk_rows if row["artifact_id"] == "topic-00")

                vec_count = await conn.scalar(text("SELECT COUNT(*) FROM pc_topic_memory_topic_vec"))
                assert vec_count == 10
                chunk_vec_count = await conn.scalar(text("SELECT COUNT(*) FROM pc_topic_memory_chunk_vec"))
                assert chunk_vec_count == len(chunk_rows)

                incomplete = items[0][1].model_copy(update={"topic_embedding": None, "embedding_profile": None})
                with pytest.raises(TopicMemoryCapabilityError, match="incomplete"):
                    await vec_index.replace_many(conn, "scope-topic", [(updated_ref, incomplete)])

    asyncio.run(scenario())


def test_topic_memory_related_components_matches_reference() -> None:
    rng = random.Random(321)  # noqa: S311
    dim = 16
    base_vec = _unit_vec(rng, dim)
    proposals = tuple(
        TopicMemoryProposal(
            candidate_id="cand-a" if i in (0, 1) else None,
            content=TopicMemoryContent(
                title=f"Group {i // 3} Item {i} shared_tok_{i // 3}",
                summary=f"Summary shared_tok_{i // 3} extra_{i}",
                detail=f"Detail body shared_tok_{i // 3} token_{i % 3} unique_{i} " * 10,
            ),
        )
        for i in range(9)
    )
    secondary = tuple(frozenset({"sec-x"}) if i in (2, 5) else frozenset() for i in range(len(proposals)))
    vectors = tuple(
        base_vec if i in (6, 8) else _mix_unit_vec(base_vec, _unit_vec(rng, dim), 0.0) for i in range(len(proposals))
    )
    actual = topic_memory_related_components(proposals, secondary_candidates=secondary, vectors=vectors)
    expected = _reference_related_components(proposals, secondary, vectors)
    assert actual == expected
