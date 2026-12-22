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

"""Runtime acceptance for the recall-sufficiency gate and its bounded expansion.

These tests exercise the real SQLite FTS recall path through the in-process runtime seam
(``ScopedContextApplication._prepare_build``) rather than the pure gate module: a three-term
query lets the round-zero admission floor reject a candidate that the lower round-one floor
re-admits, which is exactly the behaviour the gate exists to drive.
"""

from __future__ import annotations

import asyncio
import gc
import math
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.errors import AtomicMemoryConflictError
from powercontext.builtin.artifacts.experience import ExperienceSearchOutcome
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.search import AdmissionCounts
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryDraft,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.search import bounded_topic_memory_query
from powercontext.builtin.inference import EmbeddingResult, InferenceUnavailableError
from powercontext.builtin.persistence.database import ModelUsageAttemptExpired
from powercontext.builtin.persistence.records import RelationalRecordService
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE, ARTIFACTS_TABLE, RECALL_EFFORT_DAILY_TABLE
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
    ScopedContextApplication,
    _RecallRoundOutcome,
)
from powercontext.builtin.runtime.atomic_memory import ScopedAtomicMemory
from powercontext.builtin.runtime.prepared_context import (
    PreparedContextBuild,
    PreparedContextBuilder,
    PreparedMemoryCandidates,
)
from powercontext.builtin.runtime.recall_sufficiency import (
    MEMORY_FAMILY,
    REASON_AT_MAX_ROUNDS,
    REASON_BUDGET_FLOOR,
    REASON_EXPANSION_FAILED,
    REASON_NO_CONTENT,
    REASON_SUFFICIENT,
    RecallSufficiencyGate,
    recall_effort_measurement,
)
from powercontext.builtin.runtime.statistics import RelationalScopedStatistics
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


class _RecallRoundLog:
    """Record every ``_recall_round`` invocation and optionally starve a later round."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.empty_from: int | None = None
        self.force_recoverable_family: str | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = ScopedContextApplication._recall_round
        log = self

        async def counted(
            application: ScopedContextApplication,
            request: PrepareContextRequest,
            scope_ids: Any,
            families: set[str],
            builder: Any,
            *,
            admission: Any,
            reuse: Any,
            topic_reuse: Any,
            embedding_budget: Any,
            excluded_memory: Any,
        ) -> Any:
            log.calls.append({"families": set(families), "admission": admission})
            if log.empty_from is not None and len(log.calls) >= log.empty_from:
                return _RecallRoundOutcome()
            result = await original(
                application,
                request,
                scope_ids,
                families,
                builder,
                admission=admission,
                reuse=reuse,
                topic_reuse=topic_reuse,
                embedding_budget=embedding_budget,
                excluded_memory=excluded_memory,
            )
            log.calls[-1]["memory_recoverable"] = result.memory_recoverable
            log.calls[-1]["memory_texts"] = tuple(hit.text for group in result.memory for hit in group.hits)
            if log.force_recoverable_family is None:
                return result
            return _RecallRoundOutcome(
                memory=result.memory,
                experience=result.experience,
                topic_memory=result.topic_memory,
                admissions=(
                    AdmissionCounts(
                        family=log.force_recoverable_family,
                        scope_id=scope_ids[0],
                        retrieved=2,
                        admitted=1,
                    ),
                ),
                embedding_calls=result.embedding_calls,
                generation_calls=result.generation_calls,
            )

        monkeypatch.setattr(ScopedContextApplication, "_recall_round", counted)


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


async def _prepare_build(
    runtime: BuiltinRuntime,
    scope_id: str,
    request: PrepareContextRequest,
) -> tuple[PreparedContextBuild, Any]:
    application = runtime.context.for_scope(scope_id)
    async with runtime._scope_operation(scope_id) as scope:
        return await application._prepare_build(request, scope)


async def _effort_rows(runtime: BuiltinRuntime) -> list[dict[str, Any]]:
    provider = cast(Any, runtime._provider)
    async with provider.database.transaction() as connection:
        return [dict(row) for row in (await connection.execute(select(RECALL_EFFORT_DAILY_TABLE))).mappings()]


async def _revision_state(runtime: BuiltinRuntime, scope_id: str) -> tuple[list[Any], ...]:
    provider = cast(Any, runtime._provider)
    async with provider.database.transaction() as connection:
        snapshots = []
        for table in (ARTIFACTS_TABLE, ARTIFACT_HEADS_TABLE):
            snapshots.append((await connection.execute(select(table).where(table.c.scope_id == scope_id))).all())
        return tuple(snapshots)


def test_default_off_matches_a_sufficient_round_zero_byte_for_byte(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "e1.db"
        request = _memory_request()

        async with _runtime(database) as disabled:
            scope_id = await _create_scope(disabled, "e1")
            await _seed(disabled, scope_id, [f"alpha beta gamma memory {index}" for index in range(8)])
            disabled_build = await _prepare_build(disabled, scope_id, request)
        disabled_build, disabled_effort = disabled_build
        assert disabled_effort is None
        assert len(log.calls) == 1

        log.calls.clear()
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_top_gap=0.0),
        ) as enabled:
            enabled_build = await _prepare_build(enabled, scope_id, request)

        enabled_build, effort = enabled_build
        assert effort is not None
        assert len(log.calls) == 1
        assert effort.rounds == 1
        assert effort.assessment == REASON_SUFFICIENT
        assert len(effort.candidates_by_round) == 1
        assert enabled_build.context.status == "ready"
        assert enabled_build.context.content == disabled_build.context.content
        assert enabled_build.context.content_bytes == disabled_build.context.content_bytes
        assert enabled_build.origins == disabled_build.origins

    asyncio.run(scenario())


def test_sqlite_vector_prepare_reports_cosine_and_expands_past_a_weak_top(tmp_path, monkeypatch) -> None:
    embedding_profile = EmbeddingProfile(
        profile_id="recall-gate-vector", model="deterministic", dimension=2, distance="l2", normalization="unit"
    )

    class DeterministicEmbedding:
        profile = embedding_profile

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            similarities = tuple(
                1.0 if text == _QUERY else 0.2 if text == "unrelated vector evidence" else 0.31
                for text in map(_embedded_body, texts)
            )
            return EmbeddingResult(
                vectors=tuple((similarity, math.sqrt(1.0 - similarity**2)) for similarity in similarities)
            )

    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "vector-gate.db"
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=1),
            embedding_model=DeterministicEmbedding(),
        ) as runtime:
            scope_id = await _create_scope(runtime, "vector-gate")
            await _seed(runtime, scope_id, ["alpha beta gamma vector evidence", "unrelated vector evidence"])
            # SQLite's optional math functions are not part of the backend requirements.
            provider = cast(Any, runtime._provider)
            async with provider.database.transaction() as connection:
                driver = (await connection.get_raw_connection()).driver_connection
                assert driver is not None
                await driver.create_function("power", 2, None)
            build, effort = await _prepare_build(runtime, scope_id, _memory_request())

        # weak-top-1 is not terminal: the recoverable below-floor hit is re-admitted by one
        # expansion round, and the reason stays weak-top-1 once nothing remains recoverable.
        assert effort is not None
        assert effort.assessment == "weak-top-1"
        assert effort.rounds == 2
        assert effort.candidates_by_round == (1, 2)
        assert effort.signals is not None
        assert effort.signals.top_score == pytest.approx(0.31, abs=0.005)
        assert len(log.calls) == 2
        assert "unrelated vector evidence" in (build.context.content or "")
        # Atomic Memory reports recoverability as an existence probe, not pre-admission counts.
        assert effort.admission_by_family == ()
        assert [call["memory_recoverable"] for call in log.calls] == [True, False]

    asyncio.run(scenario())


def test_bounded_expansion_surfaces_a_strong_hit_hidden_by_the_fusion_limit(tmp_path, monkeypatch) -> None:
    """The fused window is capped before the gate sees hits, so a weak top cannot be
    declared unimprovable: a strong vector-only hit outside the window gains an FTS
    channel under the lowered floor and RRF moves it into view."""
    embedding_profile = EmbeddingProfile(
        profile_id="recall-gate-hidden", model="deterministic", dimension=2, distance="l2", normalization="unit"
    )
    weak_texts = tuple(f"beta gamma weak {index:02d}" for index in range(16))
    strong_text = "alpha window hidden"
    cosines = {_QUERY: 1.0, strong_text: 0.90}
    cosines.update({text: 0.31 + index * 0.001 for index, text in enumerate(weak_texts)})

    class DeterministicEmbedding:
        profile = embedding_profile

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            return EmbeddingResult(
                vectors=tuple(
                    (cosine := cosines.get(text, 0.0), math.sqrt(1.0 - cosine * cosine))
                    for text in map(_embedded_body, texts)
                )
            )

    log = _RecallRoundLog()
    log.install(monkeypatch)

    # Capture the committed candidates handed to the Builder: the verdict's evidence must
    # be inside the delivery cap, not trailing the round-zero prefix. The section render
    # limit (<= 8 items) is a separate request-level display cap and may still clip it.
    delivered: list[PreparedMemoryCandidates] = []
    original_build = PreparedContextBuilder.build_scopes_result

    def spying_build(self: PreparedContextBuilder, **kwargs: Any) -> PreparedContextBuild:
        delivered.extend(kwargs["memory_candidates"])
        return original_build(self, **kwargs)

    monkeypatch.setattr(PreparedContextBuilder, "build_scopes_result", spying_build)

    async def scenario() -> None:
        database = tmp_path / "hidden-hit.db"
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True),
            embedding_model=DeterministicEmbedding(),
        ) as runtime:
            scope_id = await _create_scope(runtime, "hidden-hit")
            # Each channel is capped at sixteen. The weakest vector row and the
            # strong vector-only row tie for the last fused slot; stable IDs put
            # the FTS-only weak row first. Under the lower lexical floor, the
            # strong row's rare alpha term ranks first and gives it both channels.
            records = cast(RelationalRecordService, runtime._records())
            original_id_factory = records._id_factory
            ids = iter(f"hidden-memory-{index:02d}" for index in range(17))
            monkeypatch.setattr(
                records,
                "_id_factory",
                lambda kind: next(ids) if kind == "atomic-memory" else original_id_factory(kind),
            )
            await _seed(runtime, scope_id, [*weak_texts, strong_text])
            _, effort = await _prepare_build(runtime, scope_id, _memory_request())

        # Round 0: fifteen dual-channel and one FTS-only weak hit fill the window and truncate
        # the vector-only 0.90 hit, so the gate sees a weak top. Round 1's lower lexical
        # floor admits the strong hit's FTS row; the dual-channel hit then enters the
        # window, the top score reflects it, and the committed candidates keep the latest
        # round's fused order so the surfaced hit is actually delivered to the Builder.
        assert effort is not None
        assert effort.assessment == REASON_SUFFICIENT
        assert effort.rounds == 2
        assert effort.candidates_by_round == (16, 17)
        assert effort.signals is not None
        assert effort.signals.top_score == pytest.approx(0.90, abs=0.005)
        assert len(log.calls) == 2
        assert strong_text not in log.calls[0]["memory_texts"]
        assert strong_text in log.calls[1]["memory_texts"]
        assert any(strong_text in hit.text for group in delivered for hit in group.hits)
        assert [call["memory_recoverable"] for call in log.calls] == [True, False]

    asyncio.run(scenario())


def test_expansion_fts_only_hit_preserves_round_zero_scored_family(tmp_path, monkeypatch) -> None:
    embedding_profile = EmbeddingProfile(
        profile_id="recall-gate-first-hit", model="deterministic", dimension=2, distance="l2", normalization="unit"
    )

    class DeterministicEmbedding:
        profile = embedding_profile

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            vectors = {_QUERY: (1.0, 0.0), "alpha beta gamma evidence": (0.5, math.sqrt(0.75))}
            return EmbeddingResult(vectors=tuple(vectors.get(text, (0.0, 1.0)) for text in map(_embedded_body, texts)))

    original = ScopedContextApplication._recall_round
    expansion_first_relevance = []

    async def fts_first_expansion(*args: Any, **kwargs: Any) -> _RecallRoundOutcome:
        result = await original(*args, **kwargs)
        if kwargs["admission"] is None:
            return result
        # Put the new FTS-only hit first in the returned round. Accumulation must still append it
        # after round zero's vector-backed first hit rather than replace the family's first hit.
        memory = tuple(replace(group, hits=tuple(reversed(group.hits))) for group in result.memory)
        expansion_first_relevance.extend(group.hits[0].relevance for group in memory if group.hits)
        return replace(result, memory=memory)

    monkeypatch.setattr(ScopedContextApplication, "_recall_round", fts_first_expansion)

    async def scenario() -> None:
        database = tmp_path / "first-hit.db"
        request = _memory_request()
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_max_rounds=0),
            embedding_model=DeterministicEmbedding(),
        ) as runtime:
            scope_id = await _create_scope(runtime, "first-hit")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo evidence"])
            _before_build, before_effort = await _prepare_build(runtime, scope_id, request)

        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True),
            embedding_model=DeterministicEmbedding(),
        ) as runtime:
            after_build, after_effort = await _prepare_build(runtime, scope_id, request)

        assert before_effort is not None
        assert before_effort.candidates_by_round == (1,)
        assert before_effort.signals is not None
        assert before_effort.signals.top_score == pytest.approx(0.5, abs=0.005)
        assert expansion_first_relevance == [None]
        assert after_effort is not None
        assert after_effort.rounds == 2
        assert after_effort.candidates_by_round == (1, 2)
        assert after_effort.signals is not None
        assert after_effort.signals.top_score == before_effort.signals.top_score
        assert after_effort.assessment == REASON_SUFFICIENT
        assert "alpha solo evidence" in (after_build.context.content or "")

    asyncio.run(scenario())


def test_scoped_first_hit_rule_applies_per_scope_through_the_runtime(tmp_path, monkeypatch) -> None:
    embedding_profile = EmbeddingProfile(
        profile_id="recall-gate-scopes", model="deterministic", dimension=2, distance="l2", normalization="unit"
    )

    class DeterministicEmbedding:
        profile = embedding_profile

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            vectors = {_QUERY: (1.0, 0.0), "alpha beta gamma vector evidence": (0.31, math.sqrt(1 - 0.31**2))}
            return EmbeddingResult(vectors=tuple(vectors.get(text, (0.0, 1.0)) for text in map(_embedded_body, texts)))

    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "scoped-first-hit.db"
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=1),
            embedding_model=DeterministicEmbedding(),
        ) as runtime:
            referenced = await _create_scope(runtime, "referenced")
            await _seed(runtime, referenced, ["alpha beta gamma vector evidence"])
            # The primary Scope's fused top is FTS-only; the referenced Scope's fused top
            # carries cosine 0.31. Each Scope's first hit must be judged on its own fusion
            # run, so the verdict is weak-top-1 on the referenced evidence rather than the
            # whole family going unscored. weak-top-1 is not terminal: the lowered floor
            # still re-admits the primary Scope's floor-dropped "alpha solo" entry.
            primary = await _create_scope(runtime, "primary", references=(referenced,))
            await _seed(runtime, primary, ["alpha beta gamma fts evidence", "alpha solo fts evidence"])
            build, effort = await _prepare_build(runtime, primary, _memory_request())

        assert effort is not None
        assert effort.assessment == "weak-top-1"
        # After round one re-admits "alpha solo", the recoverability probe finds no row the
        # lower round-two floor would add, so expansion stops; the weak-top-1 reason is kept.
        assert effort.rounds == 2
        assert effort.candidates_by_round == (2, 3)
        assert [call["memory_recoverable"] for call in log.calls] == [True, False]
        assert effort.signals is not None
        assert effort.signals.scored_families == 1
        assert effort.signals.top_score == pytest.approx(0.31, abs=0.005)
        assert "alpha solo fts evidence" in (build.context.content or "")

    asyncio.run(scenario())


def test_one_expansion_round_re_admits_a_candidate_blocked_at_round_zero(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "e2.db"
        async with _runtime(
            database,
            RuntimeConfig(
                recall_gate_enabled=True,
                recall_gate_min_candidates=2,
                recall_gate_min_top_score=0.0,
                recall_gate_min_top_gap=0.0,
                recall_gate_min_lexical_overlap=0.0,
            ),
        ) as runtime:
            scope_id = await _create_scope(runtime, "e2")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo marker"])
            build, effort = await _prepare_build(runtime, scope_id, _memory_request())

        assert effort is not None
        assert effort.rounds == 2
        assert effort.expansion_actions == ("admission",)
        assert len(effort.candidates_by_round) == 2
        assert effort.candidates_by_round[1] > effort.candidates_by_round[0]
        assert len(log.calls) == 2
        assert build.context.content is not None
        assert "alpha beta gamma evidence" in build.context.content
        assert "alpha solo marker" in build.context.content

    asyncio.run(scenario())


def test_fully_admitted_memory_does_not_expand_when_no_candidate_can_be_recovered(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "fully-admitted.db"
        async with _runtime(
            database,
            RuntimeConfig(
                recall_gate_enabled=True,
                recall_gate_min_candidates=2,
                recall_gate_min_top_score=0.0,
                recall_gate_min_top_gap=0.0,
                recall_gate_min_lexical_overlap=0.0,
            ),
        ) as runtime:
            scope_id = await _create_scope(runtime, "fully-admitted")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            build, effort = await _prepare_build(runtime, scope_id, _memory_request())

        assert effort is not None
        assert effort.rounds == 1
        assert effort.expansion_actions == ()
        assert effort.candidates_by_round == (1,)
        assert len(log.calls) == 1
        assert build.context.content is not None
        assert "alpha beta gamma evidence" in build.context.content

    asyncio.run(scenario())


@pytest.mark.parametrize("excluded", ["forgotten", "other-scope", "limit"])
def test_atomic_recovery_probe_respects_scope_state_and_candidate_limit(tmp_path, monkeypatch, excluded) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        async with _runtime(
            tmp_path / "qualified-recovery.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            scope = await _create_scope(runtime, "qualified-recovery")
            if excluded == "limit":
                await _seed(runtime, scope, [f"alpha beta gamma evidence {index}" for index in range(24)])
            elif excluded == "other-scope":
                other = await _create_scope(runtime, "foreign-recovery")
                await _seed(runtime, other, ["alpha evidence"])
            else:
                await _seed(runtime, scope, ["alpha evidence"])
                assert runtime.atomic_memory is not None
                memories = runtime.atomic_memory.for_scope(scope)
                record = (await memories.list()).items[0]
                await memories.forget(
                    record.ref.artifact_id,
                    expected_revision=record.ref.revision,
                    expected_state_version=record.state.state_version,
                )
            build, effort = await _prepare_build(runtime, scope, _memory_request())
            assert effort.rounds == 1 and effort.expansion_actions == ()
            assert len(log.calls) == 1
            if excluded == "limit":
                assert effort.candidates_by_round == (16,)
                assert build.context.status == "ready"
            else:
                assert effort.assessment == REASON_NO_CONTENT
                assert effort.candidates_by_round == (0,)
                assert build.context.status == "empty"

    asyncio.run(scenario())


def test_recoverability_is_refreshed_after_an_expansion_round(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "recoverability-refresh.db"
        async with _runtime(
            database,
            RuntimeConfig(
                recall_gate_enabled=True,
                recall_gate_min_candidates=2,
                recall_gate_min_top_score=0.0,
                recall_gate_min_top_gap=0.0,
                recall_gate_min_lexical_overlap=0.0,
            ),
        ) as runtime:
            scope_id = await _create_scope(runtime, "recoverability-refresh")
            await _seed(runtime, scope_id, ["alpha evidence"])
            build, effort = await _prepare_build(runtime, scope_id, _memory_request())

        assert effort is not None
        assert effort.rounds == 2
        assert effort.expansion_actions == ("admission",)
        assert effort.candidates_by_round == (0, 1)
        assert len(log.calls) == 2
        assert build.context.content is not None
        assert "alpha evidence" in build.context.content

    asyncio.run(scenario())


def test_two_expansion_rounds_stop_at_max_rounds(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.force_recoverable_family = MEMORY_FAMILY
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "e3.db"
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_max_rounds=2, recall_gate_min_candidates=100),
        ) as runtime:
            scope_id = await _create_scope(runtime, "e3")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo marker", "beta gamma marker"])
            _build, effort = await _prepare_build(runtime, scope_id, _memory_request())

        assert effort is not None
        assert effort.rounds == 3
        assert effort.assessment == REASON_AT_MAX_ROUNDS
        assert effort.expansion_actions == ("admission", "policy-floor")
        assert len(log.calls) == 3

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


@pytest.mark.parametrize("failure", ["unavailable", "stalled"])
def test_atomic_optional_query_embedding_is_attempted_once_per_prepare(tmp_path, monkeypatch, failure) -> None:
    class OptionalEmbedding:
        profile = EmbeddingProfile(profile_id="optional", model="optional", dimension=2)
        queries = 0

        async def embed(self, texts):
            return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

        async def embed_query(self, texts):
            self.queries += 1
            if failure == "stalled":
                await asyncio.sleep(20)
            raise InferenceUnavailableError("embed")

    log = _RecallRoundLog()
    log.force_recoverable_family = MEMORY_FAMILY
    log.install(monkeypatch)

    async def scenario() -> None:
        embedding = OptionalEmbedding()
        async with open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'optional.db'}"),
                runtime=RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
            ),
            embedding_model=embedding,
        ) as runtime:
            scope = await _create_scope(runtime, "optional")
            await _seed(runtime, scope, ["alpha beta gamma evidence", "alpha evidence"])
            async with asyncio.timeout(2):
                build, effort = await _prepare_build(runtime, scope, _memory_request())
            assert effort.rounds == 3 and len(log.calls) == 3
            assert build.context.content is not None and "alpha evidence" in build.context.content
            assert embedding.queries == 1

    asyncio.run(scenario())


def test_topic_embedding_timeout_is_paid_once_per_prepare(tmp_path, monkeypatch) -> None:
    class SlowEmbedding:
        profile = EmbeddingProfile(profile_id="slow", model="slow", dimension=2)
        attempts = 0

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            self.attempts += 1
            await asyncio.sleep(20)
            return EmbeddingResult(vectors=((1.0, 0.0),))

    log = _RecallRoundLog()
    log.force_recoverable_family = "topic-memory"
    log.install(monkeypatch)
    embedding = SlowEmbedding()

    async def scenario() -> None:
        async with _runtime(
            tmp_path / "topic-timeout.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_max_rounds=2, recall_gate_min_candidates=100),
        ) as runtime:
            scope_id = await _create_scope(runtime, "topic-timeout")
            await _seed_topic_memories(runtime, scope_id, 1)
            assert runtime._topic_memory_search is not None
            runtime._topic_memory_searcher = TopicMemorySearcher(
                search=runtime._topic_memory_search,
                embedding_model=embedding,
                observer=runtime._topic_memory_search_observer,
            )
            request = _memory_request(assembly=_TOPIC_MEMORY_ONLY)
            for attempt in (1, 2):
                build, effort = await _prepare_build(runtime, scope_id, request)
                assert effort.rounds == 3
                assert effort.expansion_actions == ("admission", "policy-floor")
                assert effort.added_embeddings == 0
                assert build.context.content is not None
                assert "alpha beta topic" in build.context.content
                # This is the external inference-attempt budget for one request.
                assert embedding.attempts == attempt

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


def test_prepare_inside_in_memory_shared_transaction_does_not_deadlock() -> None:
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
            request = PrepareContextRequest(
                query=_QUERY,
                max_bytes=8000,
                include_receipt=True,
            )
            async with runtime.primary_database.transaction():
                async with asyncio.timeout(5):
                    prepared = await runtime.context.for_scope(root).prepare(request)
            assert isinstance(prepared, PreparedContext)
            assert prepared.content and "primary" in prepared.content and "secondary" in prepared.content

    asyncio.run(scenario())


def test_work_between_embedding_waits_does_not_spend_the_preparation_budget(tmp_path) -> None:
    """Only waiting for a query embedding is charged to ``recall_embedding_timeout_seconds``.

    Atomic Memory and Topic Memory each embed the query here, and a slow Experience recall runs between them. Both
    providers answer well inside the budget; charging the Experience recall too would leave Topic Memory nothing and
    drop its semantic channel.
    """

    class SlowQueryEmbedding:
        profile = EmbeddingProfile(profile_id="query", model="query", dimension=2)

        def __init__(self) -> None:
            self.answered = False

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            if _QUERY in texts:
                await asyncio.sleep(0.15)
                self.answered = True
            return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

    async def slow_experience(_scope_id: str, _query: str, _limit: int, **_kwargs: Any) -> ExperienceSearchOutcome:
        await asyncio.sleep(0.3)
        return ExperienceSearchOutcome(mode="fts")

    memory_embedding = SlowQueryEmbedding()
    topic_embedding = SlowQueryEmbedding()

    async def scenario() -> Any:
        async with _runtime(
            tmp_path / "embedding-budget.db",
            RuntimeConfig(recall_embedding_timeout_seconds=0.4),
            embedding_model=memory_embedding,
        ) as runtime:
            scope_id = await _create_scope(runtime, "embedding-budget")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            await _seed_topic_memories(runtime, scope_id, 1, embedding_model=memory_embedding)
            assert runtime._topic_memory_search is not None
            runtime._topic_memory_searcher = TopicMemorySearcher(
                search=runtime._topic_memory_search,
                embedding_model=topic_embedding,
                observer=runtime._topic_memory_search_observer,
            )
            # A separate Topic Memory model makes it embed the query itself instead of reusing the Atomic vector.
            runtime._topic_memory_embedding_model = topic_embedding
            runtime._experience_recall = slow_experience
            request = PrepareContextRequest(query=_QUERY, max_bytes=8000, include_receipt=True)
            return await runtime.context.for_scope(scope_id).prepare(request)

    prepared = asyncio.run(scenario())

    assert memory_embedding.answered
    assert topic_embedding.answered
    assert prepared.receipt is not None
    assert all(search.fallback_reason == "none" for search in prepared.receipt.retrieval.searches)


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


@pytest.mark.parametrize(
    ("atomic_failure", "experience_fails", "stage"),
    [
        ("reference", False, "atomic-memory.search"),
        ("primary", False, "atomic-memory.search"),
        ("reference", True, "experience.search"),
    ],
)
def test_prepare_reports_the_propagated_scope_failure(tmp_path, monkeypatch, atomic_failure, experience_fails, stage):
    """Another Scope can enter Experience after an Atomic failure but before the caller observes it."""

    async def scenario():
        other_ready = asyncio.Event()
        atomic_failed = asyncio.Event()
        records = []

        async def capture(record):
            records.append(record)

        async with _runtime(tmp_path / "scope-failure.db") as runtime:
            reference = await _create_scope(runtime, "reference")
            primary = await _create_scope(runtime, "primary", references=(reference,))
            failing_scope = reference if atomic_failure == "reference" else primary
            search = ScopedAtomicMemory.search

            async def atomic_read(self, *args, **kwargs):
                if self.scope_id == failing_scope:
                    await other_ready.wait()
                    atomic_failed.set()
                    raise RuntimeError("atomic")
                result = await search(self, *args, **kwargs)
                other_ready.set()
                await atomic_failed.wait()
                return result

            async def experience_read(scope_id, *args, **kwargs):
                if scope_id == primary and failing_scope == primary:
                    # The primary failure must drain this pending sibling before propagating.
                    await asyncio.Event().wait()
                if experience_fails:
                    await atomic_failed.wait()
                    raise RuntimeError("experience")
                return ExperienceSearchOutcome()

            # Exercise the pooled schedule without overlapping SQLite transactions.
            context = runtime.context.for_scope(primary)
            monkeypatch.setattr(context, "_pooled_recall", lambda: True)
            monkeypatch.setattr(ScopedAtomicMemory, "search", atomic_read)
            monkeypatch.setattr(runtime, "_experience_recall", experience_read)
            async with asyncio.timeout(10):
                with pytest.raises(RuntimeError, match="experience" if experience_fails else "atomic"):
                    await context.prepare(PrepareContextRequest(query=_QUERY), diagnostic_sink=capture)
            (record,) = records
            assert record["status"] == "failed"
            assert record["diagnostics_payload"]["failed_stage"] == stage

    asyncio.run(scenario())


@pytest.mark.parametrize("pending_scope", ["primary", "reference"])
def test_cancelled_atomic_read_keeps_its_stage_after_another_scope_finishes(tmp_path, monkeypatch, pending_scope):
    async def scenario():
        blocked = asyncio.Event()
        finished = asyncio.Event()
        stopped = asyncio.Event()
        records = []

        async def capture(record):
            records.append(record)

        async with _runtime(tmp_path / "cancel-atomic.db") as runtime:
            reference = await _create_scope(runtime, "reference")
            primary = await _create_scope(runtime, "primary", references=(reference,))
            pending = primary if pending_scope == "primary" else reference
            context = runtime.context.for_scope(primary)
            search = ScopedAtomicMemory.search
            recall = context._recall_scope

            async def atomic_read(self, *args, **kwargs):
                if self.scope_id == pending:
                    blocked.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
                await blocked.wait()
                return await search(self, *args, **kwargs)

            async def read_scope(*args, **kwargs):
                result = await recall(*args, **kwargs)
                finished.set()
                return result

            monkeypatch.setattr(context, "_pooled_recall", lambda: True)
            monkeypatch.setattr(ScopedAtomicMemory, "search", atomic_read)
            monkeypatch.setattr(context, "_recall_scope", read_scope)
            task = asyncio.create_task(context.prepare(PrepareContextRequest(query=_QUERY), diagnostic_sink=capture))
            try:
                await asyncio.wait_for(finished.wait(), timeout=10)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert stopped.is_set()
            (record,) = records
            assert record["status"] == "cancelled"
            assert record["diagnostics_payload"]["failed_stage"] == "atomic-memory.search"
            assert all(search["outcome"] != "failed" for search in record["diagnostics_payload"]["searches"])

    asyncio.run(scenario())


@pytest.mark.parametrize("experience_only", [False, True], ids=["default", "experience-only"])
def test_cancelled_experience_read_reports_the_interrupted_stage(tmp_path, monkeypatch, experience_only):
    async def scenario():
        entered = asyncio.Event()
        records = []

        async def capture(record):
            records.append(record)

        async def pending_experience(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        async with _runtime(tmp_path / "cancel-experience.db", in_memory=True) as runtime:
            scope_id = await _create_scope(runtime, "cancel-experience")
            monkeypatch.setattr(runtime, "_experience_recall", pending_experience)
            request = PrepareContextRequest(query=_QUERY)
            if experience_only:
                request = _memory_request(assembly={"sections": [{"family": "experience", "limit": 2}]})
            prepare = runtime.context.for_scope(scope_id).prepare
            pending = asyncio.create_task(prepare(request, diagnostic_sink=capture))
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            (record,) = records
            assert record["status"] == "cancelled"
            assert record["diagnostics_payload"]["failed_stage"] == "experience.search"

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


def test_empty_scope_is_no_content_and_does_not_expand(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "e4.db"
        async with _runtime(database, RuntimeConfig(recall_gate_enabled=True)) as runtime:
            scope_id = await _create_scope(runtime, "e4")
            monkeypatch.setattr(runtime, "_experience_recall", None)
            monkeypatch.setattr(runtime, "_topic_memory_search", None)
            build, effort = await _prepare_build(runtime, scope_id, PrepareContextRequest(query=_QUERY))

        assert effort is not None
        assert effort.assessment == REASON_NO_CONTENT
        assert effort.rounds == 1
        assert len(log.calls) == 1
        assert build.context.status == "empty"

    asyncio.run(scenario())


def test_configured_experience_with_no_retrieved_rows_does_not_expand(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def no_experience(scope_id: str, _query: str, _limit: int, **_kwargs: Any) -> ExperienceSearchOutcome:
        return ExperienceSearchOutcome(
            admission=AdmissionCounts(family="experience", scope_id=scope_id, retrieved=0, admitted=0)
        )

    async def scenario() -> None:
        database = tmp_path / "empty-experience.db"
        async with _runtime(database, RuntimeConfig(recall_gate_enabled=True)) as runtime:
            scope_id = await _create_scope(runtime, "empty-experience")
            monkeypatch.setattr(runtime, "_experience_recall", no_experience)
            monkeypatch.setattr(runtime, "_topic_memory_search", None)
            build, effort = await _prepare_build(
                runtime,
                scope_id,
                PrepareContextRequest.model_validate({
                    "query": _QUERY,
                    "assembly": {"sections": [{"family": "experience", "limit": 2}]},
                }),
            )

        assert effort is not None
        assert effort.assessment == REASON_NO_CONTENT
        assert effort.rounds == 1
        assert len(log.calls) == 1
        assert build.context.status == "empty"

    asyncio.run(scenario())


def test_expansion_never_widens_the_selected_family_set(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.force_recoverable_family = MEMORY_FAMILY
    log.install(monkeypatch)

    async def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an unselected family must never be searched")  # noqa: TRY003

    async def scenario() -> None:
        database = tmp_path / "e5.db"
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            scope_id = await _create_scope(runtime, "e5")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo marker", "beta gamma marker"])
            monkeypatch.setattr(runtime, "_experience_recall", unavailable)
            monkeypatch.setattr(runtime, "_topic_memory_search", unavailable)
            build, _effort = await _prepare_build(runtime, scope_id, _memory_request())

        assert build.context.status == "ready"
        assert len(log.calls) == 3
        assert {frozenset(call["families"]) for call in log.calls} == {frozenset({"memory"})}

    asyncio.run(scenario())


def test_memory_head_change_during_expansion_fails_open_to_round_zero(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        database = tmp_path / "head-change.db"
        request = _memory_request()

        async with _runtime(database) as disabled:
            scope_id = await _create_scope(disabled, "head-change")
            await _seed(disabled, scope_id, ["alpha beta gamma evidence", "alpha solo marker"])
            baseline, _baseline_effort = await _prepare_build(disabled, scope_id, request)

        original = ScopedContextApplication._recall_round
        calls = 0

        async def changed_head(
            application: ScopedContextApplication,
            request: PrepareContextRequest,
            scope_ids: Any,
            families: set[str],
            builder: Any,
            *,
            admission: Any,
            reuse: Any,
            topic_reuse: Any,
            embedding_budget: Any,
            excluded_memory: Any,
        ) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                return await original(
                    application,
                    request,
                    scope_ids,
                    families,
                    builder,
                    admission=admission,
                    reuse=reuse,
                    topic_reuse=topic_reuse,
                    embedding_budget=embedding_budget,
                    excluded_memory=excluded_memory,
                )
            raise AtomicMemoryConflictError("Memory changed while expanding retrieval")  # noqa: TRY003

        monkeypatch.setattr(ScopedContextApplication, "_recall_round", changed_head)
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            build, effort = await _prepare_build(runtime, scope_id, request)

        assert effort is not None
        assert effort.assessment == REASON_EXPANSION_FAILED
        assert effort.rounds == 1
        assert calls == 2
        assert build.context.content == baseline.context.content
        assert build.origins == baseline.origins

    asyncio.run(scenario())


def test_later_rounds_never_remove_an_accumulated_candidate(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        database = tmp_path / "e6.db"
        request = _memory_request()

        async with _runtime(database) as disabled:
            scope_id = await _create_scope(disabled, "e6")
            await _seed(disabled, scope_id, ["alpha beta gamma evidence", "alpha solo marker", "beta gamma marker"])
            baseline, _baseline_effort = await _prepare_build(disabled, scope_id, request)

        log = _RecallRoundLog()
        log.force_recoverable_family = MEMORY_FAMILY
        log.empty_from = 3  # the round-two lookup returns no new candidates at all
        log.install(monkeypatch)
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            build, effort = await _prepare_build(runtime, scope_id, request)

        assert effort is not None
        assert effort.rounds == 3
        assert len(log.calls) == 3
        # Round zero admits the two entries covering >= 2 query terms; round one lowers the floor
        # and re-admits the one-term entry (3 total); the starved round two adds nothing, so the
        # accumulated pool never shrinks after the round it was seeded at.
        assert effort.candidates_by_round == (2, 3, 3)
        assert all(origin in build.origins for origin in baseline.origins)

    asyncio.run(scenario())


def test_failed_expansion_search_remains_visible_in_receipt(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        async with _runtime(
            tmp_path / "failed-search.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            scope_id = await _create_scope(runtime, "failed-search")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            original = ScopedAtomicMemory.search
            calls = 0

            async def failing_search(self, *args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("expansion search failed")  # noqa: TRY003
                return replace(await original(self, *args, **kwargs), recoverable=True)

            monkeypatch.setattr(ScopedAtomicMemory, "search", failing_search)
            prepared = await runtime.context.for_scope(scope_id).prepare(
                _memory_request().model_copy(update={"include_receipt": True})
            )
            assert isinstance(prepared, PreparedContext)
            assert prepared.status == "ready"
            assert prepared.receipt is not None
            assert [(item.round, item.outcome, item.retained) for item in prepared.receipt.retrieval.rounds] == [
                (0, "completed", True),
                (1, "expansion_failed", False),
            ]
            assert any(
                item.round == 1
                and item.family == "atomic-memory"
                and item.mode == "none"
                and item.outcome == "failed"
                and item.count == 1
                for item in prepared.receipt.retrieval.searches
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ["search", "assessment"])
def test_later_round_failure_preserves_committed_expansion(tmp_path, monkeypatch, failure_phase) -> None:
    async def scenario() -> None:
        database = tmp_path / "later-failure.db"
        request = _memory_request()

        async with _runtime(database) as disabled:
            scope_id = await _create_scope(disabled, "later-failure")
            await _seed(disabled, scope_id, ["alpha beta gamma evidence", "alpha solo marker", "beta gamma marker"])
            baseline, _baseline_effort = await _prepare_build(disabled, scope_id, request)

        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100, recall_gate_max_rounds=1),
        ) as runtime:
            committed, committed_effort = await _prepare_build(runtime, scope_id, request)
        assert committed_effort is not None
        assert committed_effort.candidates_by_round == (2, 3)
        assert committed.context.content != baseline.context.content

        original = ScopedContextApplication._recall_round
        calls = 0

        async def fails_on_second_expansion(
            application: ScopedContextApplication,
            request: PrepareContextRequest,
            scope_ids: Any,
            families: set[str],
            builder: Any,
            *,
            admission: Any,
            reuse: Any,
            topic_reuse: Any,
            embedding_budget: Any,
            excluded_memory: Any,
        ) -> Any:
            nonlocal calls
            calls += 1
            if calls == 3 and failure_phase == "search":
                raise RuntimeError("later expansion failed")  # noqa: TRY003
            result = await original(
                application,
                request,
                scope_ids,
                families,
                builder,
                admission=admission,
                reuse=reuse,
                topic_reuse=topic_reuse,
                embedding_budget=embedding_budget,
                excluded_memory=excluded_memory,
            )
            if calls == 2:
                return _RecallRoundOutcome(
                    memory=result.memory,
                    experience=result.experience,
                    topic_memory=result.topic_memory,
                    admissions=(
                        AdmissionCounts(
                            family=MEMORY_FAMILY,
                            scope_id=scope_ids[0],
                            retrieved=2,
                            admitted=1,
                        ),
                    ),
                    embedding_calls=result.embedding_calls,
                    generation_calls=result.generation_calls,
                )
            return result

        monkeypatch.setattr(ScopedContextApplication, "_recall_round", fails_on_second_expansion)
        original_assess = RecallSufficiencyGate.assess

        def fails_on_second_assessment(*args: Any, **kwargs: Any) -> Any:
            if calls == 3 and failure_phase == "assessment":
                raise RuntimeError("later assessment failed")  # noqa: TRY003
            return original_assess(*args, **kwargs)

        monkeypatch.setattr(RecallSufficiencyGate, "assess", fails_on_second_assessment)
        async with _runtime(
            database,
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=100),
        ) as runtime:
            build, effort = await _prepare_build(runtime, scope_id, request)
            assert calls == 3
            calls = 0
            prepared = await runtime.context.for_scope(scope_id).prepare(
                request.model_copy(update={"include_receipt": True})
            )

        assert effort is not None
        assert effort.assessment == REASON_EXPANSION_FAILED
        assert effort.rounds == 2
        assert effort.expansion_actions == ("admission",)
        assert len(effort.candidates_by_round) == 2
        assert effort.signals is not None
        assert effort.signals.candidate_count == effort.candidates_by_round[-1]
        assert effort.signals == committed_effort.signals
        assert calls == 3
        assert build.context.content == committed.context.content
        assert build.origins == committed.origins
        assert isinstance(prepared, PreparedContext)
        assert prepared.content == committed.context.content
        assert prepared.receipt is not None
        assert [(item.round, item.outcome, item.retained) for item in prepared.receipt.retrieval.rounds] == [
            (0, "completed", True),
            (1, "completed", True),
            (2, "expansion_failed", False),
        ]
        assert (
            next(
                item.count
                for item in prepared.receipt.omitted
                if item.family == "atomic-memory" and item.reason == "duplicate"
            )
            == 2
        )

    asyncio.run(scenario())


def test_gate_failure_fails_open_to_the_round_zero_result(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        database = tmp_path / "e7.db"
        request = _memory_request()

        async with _runtime(database) as disabled:
            scope_id = await _create_scope(disabled, "e7")
            await _seed(disabled, scope_id, ["alpha beta gamma evidence", "alpha solo marker"])
            baseline, _baseline_effort = await _prepare_build(disabled, scope_id, request)

        def exploded(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("gate exploded")  # noqa: TRY003

        monkeypatch.setattr(RecallSufficiencyGate, "assess", exploded)
        async with _runtime(database, RuntimeConfig(recall_gate_enabled=True)) as runtime:
            build, effort = await _prepare_build(runtime, scope_id, request)

        assert effort is not None
        assert effort.assessment == REASON_EXPANSION_FAILED
        assert effort.rounds == 1
        assert effort.expansion_actions == ()
        assert len(effort.candidates_by_round) == 1
        assert build.context.content == baseline.context.content
        assert build.origins == baseline.origins

    asyncio.run(scenario())


def test_empty_assembly_returns_before_any_recall(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        database = tmp_path / "e8.db"
        async with _runtime(database, RuntimeConfig(recall_gate_enabled=True)) as runtime:
            scope_id = await _create_scope(runtime, "e8")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])

            def forbidden(*_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("empty assembly must not reach the recall seam")  # noqa: TRY003

            monkeypatch.setattr(ScopedContextApplication, "_prepare_build", forbidden)
            result = await runtime.context.for_scope(scope_id).prepare(
                PrepareContextRequest.model_validate({"query": _QUERY, "assembly": {"sections": []}})
            )
            assert isinstance(result, PreparedContext)

        assert result.status == "empty"
        assert result.content is None

    asyncio.run(scenario())


def test_budget_floor_short_circuits_the_gate(tmp_path, monkeypatch) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "e9.db"
        async with _runtime(database, RuntimeConfig(recall_gate_enabled=True)) as runtime:
            scope_id = await _create_scope(runtime, "e9")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo marker"])
            _build, effort = await _prepare_build(runtime, scope_id, _memory_request(max_bytes=512))

        assert effort is not None
        assert effort.assessment == REASON_BUDGET_FLOOR
        assert effort.rounds == 1
        assert len(log.calls) == 1

    asyncio.run(scenario())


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


def test_topic_memory_candidate_cap_does_not_look_recoverable_when_all_candidates_are_eligible(
    tmp_path,
    monkeypatch,
) -> None:
    log = _RecallRoundLog()
    log.install(monkeypatch)

    async def scenario() -> None:
        database = tmp_path / "topic-over-cap.db"
        config = RuntimeConfig(
            recall_gate_enabled=True,
            recall_gate_min_candidates=2,
            recall_gate_min_lexical_overlap=0.9,
        )
        async with _runtime(database, config) as runtime:
            scope_id = await _create_scope(runtime, "topic-over-cap")
            await _seed_topic_memories(runtime, scope_id, 40)
            request = PrepareContextRequest.model_validate({
                "query": "alpha beta gamma delta epsilon",
                "max_bytes": 8000,
                "assembly": _TOPIC_MEMORY_ONLY,
            })
            _build, effort = await _prepare_build(runtime, scope_id, request)

        assert effort is not None
        assert effort.rounds == 1
        assert effort.candidates_by_round == (8,)
        assert len(log.calls) == 1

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


@pytest.mark.parametrize("in_memory", [False, True])
def test_default_recorder_persists_real_expansions_and_isolates_caller_scopes(tmp_path, in_memory: bool) -> None:
    async def scenario() -> None:
        config = RuntimeConfig(
            recall_gate_enabled=True,
            recall_gate_min_candidates=2,
            recall_gate_min_top_score=0.0,
            recall_gate_min_top_gap=0.0,
            recall_gate_min_lexical_overlap=0.0,
            # Exact effort totals need write time; the contention test covers bounded accounting loss.
            model_usage_write_timeout_seconds=5.0,
        )
        async with _runtime(tmp_path / "effort.db", config, in_memory=in_memory) as runtime:
            # The caller's local date is October 10, but the statistics bucket
            # uses October 9 in UTC, just like existing usage statistics.
            runtime._clock = lambda: datetime(2026, 10, 10, 1, tzinfo=timezone(timedelta(hours=8)))
            first = await _create_scope(runtime, "effort-first")
            second = await _create_scope(runtime, "effort-second")
            for scope_id in (first, second):
                await _seed(runtime, scope_id, ["alpha beta gamma evidence", "alpha solo marker"])
            build, effort = await _prepare_build(runtime, first, _memory_request())
            assert effort is not None
            assert effort.rounds == 2
            assert effort.candidates_by_round == (1, 2)
            assert await _effort_rows(runtime) == []
            before = await _revision_state(runtime, first)
            first_prepared = await runtime.context.for_scope(first).prepare(_memory_request())
            assert isinstance(first_prepared, PreparedContext)
            repeated = await runtime.context.for_scope(first).prepare(_memory_request())
            assert isinstance(repeated, PreparedContext)
            other = await runtime.context.for_scope(second).prepare(_memory_request())
            assert isinstance(other, PreparedContext)
            assert first_prepared == repeated == build.context
            assert other.status == "ready"
            assert await _revision_state(runtime, first) == before

            rows = await _effort_rows(runtime)
            assert len(rows) == 2
            measurement = recall_effort_measurement(effort).model_dump()
            for row in rows:
                multiplier = 2 if row["scope_id"] == first else 1
                assert row == {
                    "scope_id": row["scope_id"],
                    "usage_date": date(2026, 10, 9),
                    **{
                        key: value if key in {"policy_id", "assessment"} else value * multiplier
                        for key, value in measurement.items()
                    },
                }
            assert {row["scope_id"] for row in rows} == {first, second}
            assert _QUERY not in repr(rows)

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


def test_default_recorder_failure_rolls_back_and_preserves_preparation(tmp_path, monkeypatch, caplog) -> None:
    original = StatisticsRepository.record_recall_effort
    attempts = 0

    async def fail_after_write(repository, connection, scope_id, usage_date, measurement) -> None:
        nonlocal attempts
        attempts += 1
        await original(repository, connection, scope_id, usage_date, measurement)
        raise RuntimeError("private query, citation and SQL parameters must not reach logs")  # noqa: TRY003

    monkeypatch.setattr(StatisticsRepository, "record_recall_effort", fail_after_write)

    async def scenario() -> None:
        async with _runtime(tmp_path / "effort-failure.db", RuntimeConfig(recall_gate_enabled=True)) as runtime:
            scope_id = await _create_scope(runtime, "effort-failure")
            await _seed(runtime, scope_id, ["alpha beta gamma " + "evidence " * 500, "alpha solo marker"])
            request = _memory_request(max_bytes=800)
            expected, effort = await _prepare_build(runtime, scope_id, request)
            assert effort is not None
            assert expected.context.status == "ready"
            assert expected.omissions.truncated_items > 0
            before = await _revision_state(runtime, scope_id)
            prepared = await runtime.context.for_scope(scope_id).prepare(request)
            assert isinstance(prepared, PreparedContext)
            after_build, _ = await _prepare_build(runtime, scope_id, request)
            assert prepared == expected.context
            assert after_build.origins == expected.origins
            assert after_build.omissions == expected.omissions
            assert await _revision_state(runtime, scope_id) == before
            assert await _effort_rows(runtime) == []

    asyncio.run(scenario())
    assert attempts == 1  # Failed accounting is not retried on the request path.
    failures = [
        record for record in caplog.records if getattr(record, "event", None) == "context.recall_gate.sink_failed"
    ]
    assert len(failures) == 1
    assert failures[0].error_type == "RuntimeError"
    assert failures[0].exc_info is None
    assert "private query" not in caplog.text


@pytest.mark.parametrize("expire_at_checkout", [False, True])
def test_default_recorder_write_contention_is_bounded_and_does_not_break_later_operations(
    tmp_path, monkeypatch, expire_at_checkout
) -> None:
    original = RelationalScopedStatistics.record_recall_effort
    database = tmp_path / "effort-lock.db"
    elapsed = []
    failures = []

    async def contended_write(statistics, effort, usage_date) -> None:
        with closing(sqlite3.connect(database)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            # The budget includes checkout and SQLite setup, so observe the entire
            # accounting attempt even when it expires before the repository runs.
            started = time.monotonic()
            # A loaded CI runner can spend more than a second in a generation-2 collection. Keep
            # that unrelated pause out of the measurement so the bound covers the write itself.
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                with monkeypatch.context() as checkout_patch:
                    if expire_at_checkout:
                        start = AsyncConnection.start

                        async def stalled_checkout(connection, *args, **kwargs):
                            # The native 50 ms budget must stop this before the
                            # wall-time assertion, without hanging on a regression.
                            await asyncio.sleep(1.2)
                            return await start(connection, *args, **kwargs)

                        checkout_patch.setattr(AsyncConnection, "start", stalled_checkout)
                    await original(statistics, effort, usage_date)
            except Exception as error:
                failures.append(error)
                raise
            finally:
                finished = time.monotonic()
                if was_enabled:
                    gc.enable()
                elapsed.append(finished - started)
                writer.rollback()

    monkeypatch.setattr(RelationalScopedStatistics, "record_recall_effort", contended_write)

    async def scenario() -> None:
        async with _runtime(
            database, RuntimeConfig(recall_gate_enabled=True, model_usage_write_timeout_seconds=0.05)
        ) as runtime:
            scope_id = await _create_scope(runtime, "effort-lock")
            await _seed(runtime, scope_id, ["alpha beta gamma evidence"])
            prepared = await runtime.context.for_scope(scope_id).prepare(_memory_request())
            assert isinstance(prepared, PreparedContext)
            assert isinstance(prepared, PreparedContext)
            assert prepared.status == "ready"
            assert await _effort_rows(runtime) == []
            await _seed(runtime, scope_id, ["later business write still succeeds"])
        assert len(elapsed) == 1
        assert elapsed[0] < 1.0  # Accounting cannot consume SQLite's normal 5-second busy timeout.
        assert len(failures) == 1
        failure = failures[0]
        assert isinstance(failure, (OperationalError, ModelUsageAttemptExpired))
        if isinstance(failure, OperationalError):
            assert failure.orig.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
        if expire_at_checkout:
            assert isinstance(failure, ModelUsageAttemptExpired)

    asyncio.run(scenario())


@pytest.mark.parametrize("repeated_cancel", [False, True])
def test_cancelled_preparation_preserves_memory_and_finishes_accounting_once(
    tmp_path, monkeypatch, repeated_cancel
) -> None:
    original = StatisticsRepository.record_recall_effort

    async def scenario() -> None:
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def delayed_insert(repository, connection, scope_id, usage_date, measurement) -> None:
            driver = (await connection.get_raw_connection()).driver_connection

            def pause_insert() -> int:
                loop.call_soon_threadsafe(entered.set)
                time.sleep(0.15)
                return 1

            await driver.create_function("pause_effort_insert", 0, pause_insert)
            await connection.exec_driver_sql(
                "CREATE TEMP TRIGGER pause_effort_insert BEFORE INSERT ON pc_recall_effort_daily "
                "BEGIN SELECT pause_effort_insert(); END"
            )
            try:
                await original(repository, connection, scope_id, usage_date, measurement)
            finally:
                await connection.exec_driver_sql("DROP TRIGGER IF EXISTS pause_effort_insert")

        async with _runtime(
            tmp_path / "cancel-effort.db",
            RuntimeConfig(recall_gate_enabled=True, model_usage_write_timeout_seconds=5.0),
            in_memory=True,
        ) as runtime:
            scope_id = await _create_scope(runtime, "cancel-effort")
            await _seed(runtime, scope_id, ["alpha beta gamma preserved evidence"])
            expected, _ = await _prepare_build(runtime, scope_id, _memory_request())
            before = await _revision_state(runtime, scope_id)
            monkeypatch.setattr(StatisticsRepository, "record_recall_effort", delayed_insert)
            preparing = asyncio.create_task(runtime.context.for_scope(scope_id).prepare(_memory_request()))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                preparing.cancel()
                if repeated_cancel:
                    await asyncio.sleep(0)
                    preparing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await preparing
            finally:
                monkeypatch.setattr(StatisticsRepository, "record_recall_effort", original)

            assert await _revision_state(runtime, scope_id) == before
            rows = await _effort_rows(runtime)
            assert len(rows) == 1
            assert rows[0]["preparations"] == 1
            assert await runtime.context.for_scope(scope_id).prepare(_memory_request()) == expected.context
            rows = await _effort_rows(runtime)
            assert len(rows) == 1
            assert rows[0]["preparations"] == 2
            await _seed(runtime, scope_id, ["a later business write still works"])

    asyncio.run(scenario())


def test_expansion_keeps_only_the_highest_retrieved_topic_revision(tmp_path, monkeypatch):
    def policy(summary):
        return ArtifactWrite(
            content={"title": "alpha beta gamma rollback policy", "summary": summary, "detail": summary}
        )

    async def scenario():
        async with _runtime(
            tmp_path / "topic-revision.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=10),
        ) as runtime:
            scope = await _create_scope(runtime, "topic-revision")
            await _seed(runtime, scope, ["alpha beta gamma evidence", "alpha solo marker"])
            records = runtime.records.for_scope(scope)
            topic = await records.create_artifact("topic-memory", policy("Ask the operator"))
            search = TopicMemorySearcher.search_legacy

            async def publish_between_rounds(*args, **kwargs):
                result = await search(*args, **kwargs)
                if kwargs.get("admission") is None:
                    await records.replace_artifact(
                        "topic-memory", topic.artifact_id, '"revision:1"', policy("Roll back automatically")
                    )
                return result

            monkeypatch.setattr(TopicMemorySearcher, "search_legacy", publish_between_rounds)
            prepared = await runtime.context.for_scope(scope).prepare(
                PrepareContextRequest(query=_QUERY, include_receipt=True)
            )
            assert isinstance(prepared, PreparedContext) and prepared.content and prepared.receipt
            assert "Roll back automatically" in prepared.content
            assert "Ask the operator" not in prepared.content
            assert not any(
                item.family == "topic-memory" and item.reason == "family_limit" for item in prepared.receipt.omitted
            )
            assert [
                (address.scope_id, address.artifact.artifact_id, address.artifact.revision)
                for item in prepared.receipt.selected
                if item.kind == "topic-memory" and (address := item.artifact_address)
            ] == [(scope, topic.artifact_id, 2)]
            original = await records.get_artifact_revision("topic-memory", topic.artifact_id, 1)
            assert original.content["summary"] == "Ask the operator"

    asyncio.run(scenario())


def test_expansion_keeps_only_the_highest_retrieved_experience_revision_in_a_referenced_scope(tmp_path, monkeypatch):
    def incident(lesson):
        return ArtifactWrite(
            content={"situation": _QUERY, "action": "Check the logs", "outcome": "Verified", "lesson": lesson}
        )

    async def scenario():
        async with _runtime(
            tmp_path / "experience-revision.db",
            RuntimeConfig(recall_gate_enabled=True, recall_gate_min_candidates=10),
        ) as runtime:
            shared = await _create_scope(runtime, "shared")
            primary = await _create_scope(runtime, "primary", references=(shared,))
            await _seed(runtime, primary, ["alpha beta gamma evidence", "alpha solo marker"])
            records = runtime.records.for_scope(shared)
            experience = await records.create_artifact("experience", incident("Retry the request"))
            search = runtime._experience_recall
            assert search is not None

            async def publish_between_rounds(scope_id, *args, **kwargs):
                result = await search(scope_id, *args, **kwargs)
                if scope_id == shared and kwargs.get("admission") is None:
                    await records.replace_artifact(
                        "experience", experience.artifact_id, '"revision:1"', incident("Check the receipt first")
                    )
                return result

            monkeypatch.setattr(runtime, "_experience_recall", publish_between_rounds)
            request = _memory_request(
                assembly={"sections": [{"family": "memory", "limit": 4}, {"family": "experience", "limit": 2}]}
            )
            prepared = await runtime.context.for_scope(primary).prepare(
                request.model_copy(update={"include_receipt": True})
            )
            assert isinstance(prepared, PreparedContext) and prepared.content and prepared.receipt
            assert "Check the receipt first" in prepared.content
            assert "Retry the request" not in prepared.content
            assert not any(
                item.family == "experience" and item.reason == "family_limit" for item in prepared.receipt.omitted
            )
            assert [
                (address.scope_id, address.artifact.artifact_id, address.artifact.revision)
                for item in prepared.receipt.selected
                if item.kind == "experience" and (address := item.artifact_address)
            ] == [(shared, experience.artifact_id, 2)]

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
