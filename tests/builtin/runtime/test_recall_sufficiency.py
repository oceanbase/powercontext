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
import gc
import math
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from dataclasses import fields, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.errors import AtomicMemoryConflictError
from powercontext.builtin.artifacts.experience import ExperienceContent, ExperienceSearchHit, ExperienceSearchOutcome
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.memory.fusion import admit_vector_candidates
from powercontext.builtin.artifacts.memory.models import MemoryChannelHit, MemoryMatchedBy
from powercontext.builtin.artifacts.search import (
    AdmissionCounts,
    AdmissionFloor,
    admits_fts_text,
    fts_query_requirements,
)
from powercontext.builtin.artifacts.topic_memory import (
    TopicMemoryContent,
    TopicMemoryDraft,
    TopicMemorySearchHit,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.inference import EmbeddingResult, InferenceUnavailableError
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexHit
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
    _families_with_recoverable_candidates,
    _families_with_retrieved_candidates,
    _RecallRoundOutcome,
)
from powercontext.builtin.runtime.atomic_memory import AtomicMemorySearchHit, ScopedAtomicMemory
from powercontext.builtin.runtime.prepared_context import (
    PreparedContextBuild,
    PreparedContextBuilder,
    PreparedContextOmissions,
    PreparedMemoryCandidates,
)
from powercontext.builtin.runtime.recall_sufficiency import (
    BUDGET_FLOOR_BYTES,
    EXPERIENCE_FAMILY,
    MEMORY_FAMILY,
    POLICY_ID,
    REASON_AT_MAX_ROUNDS,
    REASON_BUDGET_FLOOR,
    REASON_EXPANSION_FAILED,
    REASON_NO_CONTENT,
    REASON_RERANK_ENABLED,
    REASON_SUFFICIENT,
    REASON_THIN_CANDIDATES,
    REASON_THIN_FAMILIES,
    REASON_WEAK_LEXICAL,
    REASON_WEAK_TOP_ONE,
    RecallBudgetView,
    RecallCandidate,
    RecallEffort,
    RecallExpander,
    RecallSufficiencyGate,
    RecallSufficiencyPolicy,
    SearchPlan,
    build_recall_candidates,
    candidate_identity,
    recall_effort,
    recall_effort_measurement,
)
from powercontext.builtin.runtime.statistics import RelationalScopedStatistics
from powercontext.builtin.runtime.topic_memory_search import TopicMemorySearcher
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.settings import ServerSettings

MEMORY_REF = ArtifactRef(family="atomic-memory", artifact_id="memory", revision=3)


def _budget_bound_view() -> RecallBudgetView:
    """A probe view at the declared byte floor, where the budget is the constraint."""

    return RecallBudgetView(max_bytes=512, delivered_items=1, unused_bytes=0)


def _budget_open_view() -> RecallBudgetView:
    """A probe view with unused headroom and no drops, so recall is the only candidate cause."""

    return RecallBudgetView(max_bytes=8000, delivered_items=2, unused_bytes=6000)


def _memory_candidate(text: str, *, artifact_id: str = "memory", revision: int = 1) -> RecallCandidate:
    return RecallCandidate(
        family="memory",
        artifact_id=artifact_id,
        revision=revision,
        entry_id=None,
        entry_version_id=None,
        score=1.0,
        text=text,
    )


def _topic_candidate(
    score: float,
    *,
    artifact_id: str = "topic",
    revision: int = 1,
    text: str = "zzz",
    relevance: float | None = None,
) -> RecallCandidate:
    return RecallCandidate(
        family="topic-memory",
        artifact_id=artifact_id,
        revision=revision,
        entry_id=None,
        entry_version_id=None,
        score=score,
        text=text,
        relevance=relevance,
    )


def _experience_candidate(text: str, *, artifact_id: str = "experience") -> RecallCandidate:
    return RecallCandidate(
        family="experience",
        artifact_id=artifact_id,
        revision=1,
        entry_id=None,
        entry_version_id=None,
        score=0.0,
        text=text,
    )


def _memory_hit(
    *,
    score: float,
    matched_by: tuple[MemoryMatchedBy, ...],
    text: str = "alpha beta",
    score_upper_bound: float | None = None,
    artifact_ref: ArtifactRef = MEMORY_REF,
    relevance: float | None = None,
) -> AtomicMemorySearchHit:
    return AtomicMemorySearchHit(
        hit=AtomicMemoryIndexHit(
            artifact_ref=artifact_ref,
            state_version=0,
            kind="fact",
            text=text,
            score=score,
            # Unit-vector L2 distance whose cosine similarity is ``relevance``.
            distance=None if relevance is None else math.sqrt(2 * (1 - relevance)),
        ),
        matched_by=matched_by,
        score_upper_bound=score_upper_bound,
    )


def _topic_hit(
    *,
    score: float,
    artifact_id: str = "topic",
    revision: int = 1,
    title: str = "Title",
    summary: str = "Summary",
    snippet: str | None = None,
    relevance: float | None = None,
) -> TopicMemorySearchHit:
    return TopicMemorySearchHit(
        artifact_ref=ArtifactRef(family="topic-memory", artifact_id=artifact_id, revision=revision),
        title=title,
        summary=summary,
        snippet=snippet,
        score=score,
        matched_by=("topic_fts",),
        relevance=relevance,
    )


def _experience_hit(artifact_id: str = "experience") -> ExperienceSearchHit:
    return ExperienceSearchHit(
        artifact_ref=ArtifactRef(family="experience", artifact_id=artifact_id, revision=1),
        content=ExperienceContent(
            situation="Situation text",
            action="Action text",
            outcome="Outcome text",
            lesson="Lesson text",
        ),
    )


# ── floor=None equivalence and lowering ─────────────────────────────────────────────────────


def test_floor_none_matches_omitted_on_the_term_side() -> None:
    query = "alpha beta gamma delta"
    assert fts_query_requirements(query, floor=None) == fts_query_requirements(query)
    assert admits_fts_text(query, "alpha only", floor=None) is admits_fts_text(query, "alpha only")


def test_lower_floor_admits_a_term_candidate_the_default_rejects() -> None:
    query = "alpha beta gamma delta"
    text = "alpha only"
    assert admits_fts_text(query, text) is False
    round_one = AdmissionFloor(lexical_coverage=0.0, lexical_min_matched_terms=1, min_semantic_similarity=0.15)
    assert admits_fts_text(query, text, floor=round_one) is True


def test_lower_floor_admits_a_vector_candidate_the_default_rejects() -> None:
    distance = 1.2649  # cosine similarity ~= 0.2, between the round-1 floor (0.15) and the default (0.3)
    candidates = (
        MemoryChannelHit(
            memory_ref=MEMORY_REF,
            entry_id="entry",
            entry_version_id="entry-v1",
            text="alpha beta",
            distance=distance,
        ),
    )
    assert admit_vector_candidates(candidates) == ()
    round_one = AdmissionFloor(lexical_coverage=0.0, lexical_min_matched_terms=1, min_semantic_similarity=0.15)
    assert admit_vector_candidates(candidates, admission=round_one) == candidates


# ── Gate verdict order ──────────────────────────────────────────────────────────────────────


def test_gate_reports_no_content_before_every_other_signal() -> None:
    policy = RecallSufficiencyPolicy()
    assessment = RecallSufficiencyGate().assess(
        (),
        "alpha beta",
        policy,
        scope_has_content=False,
        budget=_budget_bound_view(),
        families_expected=3,
    )
    assert assessment.sufficient is True
    assert assessment.reason == REASON_NO_CONTENT


def test_gate_reports_budget_floor_before_candidate_signals() -> None:
    policy = RecallSufficiencyPolicy()
    assessment = RecallSufficiencyGate().assess(
        (_memory_candidate("alpha beta"),),
        "alpha beta",
        policy,
        scope_has_content=True,
        budget=_budget_bound_view(),
    )
    assert assessment.sufficient is True
    assert assessment.reason == REASON_BUDGET_FLOOR


def test_gate_reports_rerank_enabled_when_expansion_is_not_allowed() -> None:
    policy = RecallSufficiencyPolicy(rerank_enabled=True, allow_expansion_with_rerank=False)
    assessment = RecallSufficiencyGate().assess(
        (_memory_candidate("alpha beta"),),
        "alpha beta",
        policy,
        scope_has_content=True,
        budget=_budget_open_view(),
    )
    assert assessment.sufficient is True
    assert assessment.reason == REASON_RERANK_ENABLED


def test_gate_reports_thin_candidates_before_thin_families() -> None:
    policy = RecallSufficiencyPolicy(min_candidates=2)
    assessment = RecallSufficiencyGate().assess(
        (),
        "alpha beta",
        policy,
        scope_has_content=True,
        families_expected=3,
    )
    assert assessment.sufficient is False
    assert assessment.reason == REASON_THIN_CANDIDATES


def test_gate_reports_thin_families_when_a_selected_family_returned_nothing() -> None:
    policy = RecallSufficiencyPolicy()
    candidates = (_memory_candidate("alpha beta"), _memory_candidate("alpha beta", artifact_id="memory-2"))
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "alpha beta",
        policy,
        scope_has_content=True,
        families_expected=3,
    )
    assert assessment.sufficient is False
    assert assessment.reason == REASON_THIN_FAMILIES
    assert assessment.signals.family_count == 1
    assert assessment.signals.families_expected == 3


def test_gate_reports_weak_top_one_for_a_weak_scoring_family() -> None:
    policy = RecallSufficiencyPolicy(min_top_score=0.35)
    candidates = (
        _topic_candidate(1.0, relevance=0.2),
        _topic_candidate(0.9, artifact_id="topic-2", relevance=0.1),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "alpha beta gamma delta",
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.sufficient is False
    assert assessment.reason == REASON_WEAK_TOP_ONE
    assert assessment.signals.scored_families == 1


def test_gate_reports_thin_candidates_even_when_the_top_is_weak() -> None:
    """A thin and weak set still expands: lowering admission can recover
    round-zero-rejected evidence, so ``weak-top-1`` must not stop expansion
    before the thin check runs."""
    policy = RecallSufficiencyPolicy(min_candidates=3)
    candidates = (
        _topic_candidate(1.0, relevance=0.2),
        _topic_candidate(0.9, artifact_id="topic-2", relevance=0.1),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "alpha beta gamma delta",
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.sufficient is False
    assert assessment.reason == REASON_THIN_CANDIDATES


def _scoped_memory_candidate(
    text: str,
    *,
    scope_id: str,
    relevance: float | None,
) -> RecallCandidate:
    return RecallCandidate(
        family="memory",
        artifact_id=f"memory-{scope_id}",
        revision=1,
        entry_id="entry",
        entry_version_id="entry-v1",
        score=1.0,
        text=text,
        relevance=relevance,
        scope_id=scope_id,
    )


def test_gate_scores_each_scope_by_its_own_first_fused_hit() -> None:
    """Each Scope's fusion run applies the first-hit rule independently of Scope order."""
    policy = RecallSufficiencyPolicy()
    scope_a = (
        _scoped_memory_candidate("alpha beta", scope_id="scope-a", relevance=None),
        _scoped_memory_candidate("alpha beta", scope_id="scope-a", relevance=0.9),
    )
    scope_b = (_scoped_memory_candidate("alpha beta", scope_id="scope-b", relevance=0.31),)

    gate = RecallSufficiencyGate()
    a_first = gate.assess(scope_a + scope_b, "alpha beta", policy, scope_has_content=True, families_expected=1)
    b_first = gate.assess(scope_b + scope_a, "alpha beta", policy, scope_has_content=True, families_expected=1)

    assert a_first.reason == b_first.reason == REASON_WEAK_TOP_ONE
    assert a_first.signals.top_score == b_first.signals.top_score == pytest.approx(0.31)
    assert a_first.signals.scored_families == b_first.signals.scored_families == 1


def test_build_recall_candidates_wires_scope_ids_into_the_per_scope_rule() -> None:
    """Deleting ``memory_scope_ids`` must change observable behavior: without it every
    Memory hit shares one group and the flat first hit decides scoring for all Scopes."""
    fts_first = _memory_hit(
        score=1 / 61,
        matched_by=("fts",),
        artifact_ref=ArtifactRef(family="atomic-memory", artifact_id="a-fts", revision=1),
    )
    deep_vector = _memory_hit(
        score=1 / 62,
        matched_by=("vector",),
        artifact_ref=ArtifactRef(family="atomic-memory", artifact_id="a-vector", revision=1),
        relevance=0.9,
    )
    ref_vector = _memory_hit(
        score=1 / 61,
        matched_by=("vector",),
        artifact_ref=ArtifactRef(family="atomic-memory", artifact_id="b-vector", revision=1),
        relevance=0.31,
    )
    gate = RecallSufficiencyGate()
    policy = RecallSufficiencyPolicy()

    scoped = build_recall_candidates(
        memory_hits=(fts_first, deep_vector, ref_vector),
        memory_scope_ids=("scope-a", "scope-a", "scope-b"),
        topic_memory_hits=(),
        experience_hits=(),
    )
    unscoped = build_recall_candidates(
        memory_hits=(fts_first, deep_vector, ref_vector),
        topic_memory_hits=(),
        experience_hits=(),
    )

    scoped_assessment = gate.assess(scoped, "alpha beta", policy, scope_has_content=True, families_expected=1)
    unscoped_assessment = gate.assess(unscoped, "alpha beta", policy, scope_has_content=True, families_expected=1)

    assert scoped_assessment.reason == REASON_WEAK_TOP_ONE
    assert scoped_assessment.signals.top_score == pytest.approx(0.31)
    assert unscoped_assessment.reason != REASON_WEAK_TOP_ONE
    assert unscoped_assessment.signals.scored_families == 0


def test_gate_lexical_and_family_skip_for_a_scope_without_vector_evidence() -> None:
    """A Scope whose fused top is FTS-only contributes no scores; the verdict still uses the
    candidates it admitted for counts and lexical overlap."""
    policy = RecallSufficiencyPolicy(min_top_score=0.35, min_top_gap=0.02, min_lexical_overlap=0.5)
    candidates = (
        _scoped_memory_candidate("alpha beta", scope_id="scope-a", relevance=None),
        _scoped_memory_candidate("alpha beta", scope_id="scope-b", relevance=0.8),
        _scoped_memory_candidate("alpha beta", scope_id="scope-b", relevance=0.5),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "alpha beta",
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.sufficient is True
    assert assessment.signals.candidate_count == 3
    assert assessment.signals.top_score == pytest.approx(0.8)


def test_gate_reports_weak_lexical_when_the_best_candidate_misses_query_terms() -> None:
    policy = RecallSufficiencyPolicy(min_top_score=0.35, min_top_gap=0.02, min_lexical_overlap=0.5)
    candidates = (
        _topic_candidate(1.0, relevance=0.8),
        _topic_candidate(0.5, artifact_id="topic-2", relevance=0.5),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "alpha beta gamma delta",
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.sufficient is False
    assert assessment.reason == REASON_WEAK_LEXICAL
    assert assessment.signals.lexical_overlap == 0.0


def test_gate_reports_sufficient_when_every_signal_passes() -> None:
    policy = RecallSufficiencyPolicy()
    text = "alpha beta gamma delta"
    candidates = (
        _topic_candidate(1.0, text=text, relevance=0.8),
        _topic_candidate(0.5, artifact_id="topic-2", text=text, relevance=0.5),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        text,
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.sufficient is True
    assert assessment.reason == REASON_SUFFICIENT


# ── Expander ────────────────────────────────────────────────────────────────────────────────


def test_expander_plan_maps_each_round_to_its_admission_floor() -> None:
    policy = RecallSufficiencyPolicy()
    expander = RecallExpander()
    round_one = expander.plan(1, policy)
    round_two = expander.plan(2, policy)
    assert round_one.action == "admission"
    assert round_one.admission == policy.round1_admission
    assert round_two.action == "policy-floor"
    assert round_two.admission == policy.round2_admission


@pytest.mark.parametrize("round_number", [0, 3, -1])
def test_expander_rejects_rounds_outside_one_and_two(round_number: int) -> None:
    with pytest.raises(ValueError, match="round must be 1 or 2"):
        RecallExpander().plan(round_number, RecallSufficiencyPolicy())


def test_search_plan_structurally_carries_no_limit_mode_or_family() -> None:
    names = {field.name for field in fields(SearchPlan)}
    assert names == {"action", "admission"}
    assert "limit" not in names
    assert "mode" not in names
    assert not any(name.endswith("family") for name in names)


# ── Policy construction from config ─────────────────────────────────────────────────────────


def test_policy_is_none_when_the_gate_is_disabled() -> None:
    assert RecallSufficiencyPolicy.from_runtime_config(RuntimeConfig()) is None


def test_policy_maps_every_threshold_when_enabled() -> None:
    config = RuntimeConfig(
        recall_gate_enabled=True,
        recall_gate_max_rounds=1,
        recall_gate_min_candidates=3,
        recall_gate_min_top_score=0.4,
        recall_gate_min_top_gap=0.05,
        recall_gate_min_lexical_overlap=0.6,
        recall_gate_round1_min_semantic_similarity=0.12,
        recall_gate_round2_min_semantic_similarity=0.08,
        memory_rerank_enabled=True,
        recall_gate_allow_with_rerank=True,
    )
    policy = RecallSufficiencyPolicy.from_runtime_config(config)
    assert policy is not None
    assert policy.max_rounds == 1
    assert policy.min_candidates == 3
    assert policy.min_top_score == 0.4
    assert policy.min_top_gap == 0.05
    assert policy.min_lexical_overlap == 0.6
    assert policy.round1_admission == AdmissionFloor(0.0, 1, 0.12)
    assert policy.round2_admission == AdmissionFloor(0.0, 1, 0.08)
    assert policy.rerank_enabled is True
    assert policy.allow_expansion_with_rerank is True


@pytest.mark.parametrize("value", [-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True, False, "bad"])
def test_runtime_config_rejects_invalid_recall_similarity(value: Any) -> None:
    with pytest.raises(ValueError, match="recall_min_semantic_similarity"):
        RuntimeConfig(recall_min_semantic_similarity=value)


def test_server_validates_expansion_against_the_configured_recall_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    assert RuntimeConfig().recall_min_semantic_similarity == 0.3
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_RECALL_MIN_SEMANTIC_SIMILARITY", "0")
    assert ServerSettings().runtime.recall_min_semantic_similarity == 0.0

    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ENABLED", "true")
    with pytest.raises(ValueError, match=r"recall_gate_round1_min_semantic_similarity.*recall_min_semantic_similarity"):
        ServerSettings()
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_RECALL_MIN_SEMANTIC_SIMILARITY", "1")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_RECALL_GATE_ROUND1_MIN_SEMANTIC_SIMILARITY", "1")
    assert ServerSettings().runtime.recall_min_semantic_similarity == 1.0


def test_runtime_config_rejects_expansion_thresholds_stricter_than_round_zero() -> None:
    with pytest.raises(ValueError, match="round1_min_semantic_similarity"):
        RuntimeConfig(recall_gate_enabled=True, recall_gate_round1_min_semantic_similarity=0.31)


def test_runtime_config_requires_round_two_to_widen_or_equal_round_one() -> None:
    with pytest.raises(ValueError, match="round2_min_semantic_similarity"):
        RuntimeConfig(
            recall_gate_enabled=True,
            recall_gate_round1_min_semantic_similarity=0.12,
            recall_gate_round2_min_semantic_similarity=0.13,
        )


def test_policy_carries_no_pool_size_knob_and_no_base_admission() -> None:
    config = RuntimeConfig(recall_gate_enabled=True, memory_rerank_enabled=True)
    policy = RecallSufficiencyPolicy.from_runtime_config(config)
    assert policy is not None
    assert policy.rerank_enabled is True
    assert policy.allow_expansion_with_rerank is False
    # RFC 1560 forbids expansion from touching the backend candidate pool, so the policy has
    # no knob that could resize it, and no `base_admission` that could duplicate `None`.
    policy_names = {item.name for item in fields(policy)}
    assert "round2_rerank_candidate_limit" not in policy_names
    assert "base_admission" not in policy_names


# ── Score honesty and normalization ─────────────────────────────────────────────────────────


def test_experience_only_candidates_never_expose_a_fabricated_score() -> None:
    policy = RecallSufficiencyPolicy()
    candidates = build_recall_candidates(
        memory_hits=(),
        topic_memory_hits=(),
        experience_hits=(_experience_hit(), _experience_hit("experience-2")),
    )
    assessment = RecallSufficiencyGate().assess(
        candidates,
        "Situation Action Outcome Lesson",
        policy,
        scope_has_content=True,
        families_expected=1,
    )
    assert assessment.signals.scored_families == 0
    assert assessment.signals.top_score == 0.0
    assert assessment.reason != REASON_WEAK_TOP_ONE


def test_topic_candidates_use_vector_relevance_as_top_score() -> None:
    candidates = build_recall_candidates(
        memory_hits=(),
        topic_memory_hits=(_topic_hit(score=42.0, relevance=0.78),),
        experience_hits=(),
    )
    signals = (
        RecallSufficiencyGate()
        .assess(
            candidates,
            "alpha beta",
            RecallSufficiencyPolicy(),
            scope_has_content=True,
            families_expected=1,
        )
        .signals
    )
    assert signals.scored_families == 1
    assert candidates[0].score == pytest.approx(0.42)
    assert signals.top_score == pytest.approx(0.78)


def test_gate_thresholds_use_cosine_relevance_independently_of_fused_rank() -> None:
    policy = RecallSufficiencyPolicy(min_candidates=2, min_top_score=0.35, min_top_gap=0.02)
    strong_rank_weak_cosine = (
        _topic_candidate(1.0, text="alpha beta", relevance=0.3),
        _topic_candidate(0.5, artifact_id="topic-2", text="alpha beta", relevance=0.1),
    )
    weak_rank_strong_cosine = (
        _topic_candidate(0.01, text="alpha beta", relevance=0.8),
        _topic_candidate(0.005, artifact_id="topic-2", text="alpha beta", relevance=0.5),
    )
    flat_cosine = (
        _topic_candidate(1.0, text="alpha beta", relevance=0.8),
        _topic_candidate(0.5, artifact_id="topic-2", text="alpha beta", relevance=0.8),
    )
    gate = RecallSufficiencyGate()
    assert gate.assess(strong_rank_weak_cosine, "alpha beta", policy).reason == REASON_WEAK_TOP_ONE
    assert gate.assess(weak_rank_strong_cosine, "alpha beta", policy).reason == REASON_SUFFICIENT
    assert gate.assess(flat_cosine, "alpha beta", policy).reason == REASON_SUFFICIENT


@pytest.mark.parametrize(("floor", "weaker"), [(0.3, 0.15), (0.39, 0.31)])
def test_lower_floor_candidates_cannot_manufacture_a_top_gap(floor: float, weaker: float) -> None:
    policy = RecallSufficiencyPolicy.from_runtime_config(
        RuntimeConfig(recall_gate_enabled=True, recall_min_semantic_similarity=floor)
    )
    assert policy is not None
    baseline = (
        _topic_candidate(1.0, text="alpha beta", relevance=0.4),
        _topic_candidate(0.9, artifact_id="topic-2", text="alpha beta", relevance=0.39),
    )
    expanded = (*baseline, _topic_candidate(0.5, artifact_id="topic-3", text="alpha beta", relevance=weaker))
    gate = RecallSufficiencyGate()
    before = gate.assess(baseline, "alpha beta", policy)
    after = gate.assess(expanded, "alpha beta", policy)
    assert before.reason == after.reason == REASON_WEAK_TOP_ONE
    assert after.signals.top_gap == pytest.approx(before.signals.top_gap)


@pytest.mark.parametrize("fts_competitor", [False, True], ids=["single-candidate", "fts-competitor"])
def test_one_scored_candidate_skips_gap_even_with_fts_competitors(fts_competitor: bool) -> None:
    candidates = [_topic_candidate(1.0, text="alpha beta", relevance=0.5)]
    if fts_competitor:
        candidates.append(_topic_candidate(0.9, artifact_id="topic-2", text="alpha beta"))
    assessment = RecallSufficiencyGate().assess(
        candidates, "alpha beta", RecallSufficiencyPolicy(min_candidates=len(candidates))
    )
    assert assessment.reason == REASON_SUFFICIENT
    assert assessment.signals.scored_families == 1
    assert assessment.signals.gap_families == 0


def test_fts_first_family_skips_score_threshold_despite_lower_vector_hit() -> None:
    candidates = (
        _topic_candidate(1.0, text="alpha beta"),
        _topic_candidate(0.9, artifact_id="topic-2", text="alpha beta", relevance=0.31),
    )
    assessment = RecallSufficiencyGate().assess(candidates, "alpha beta", RecallSufficiencyPolicy())
    assert assessment.reason == REASON_SUFFICIENT
    assert assessment.signals.scored_families == 0


def test_fts_only_candidates_skip_relevance_thresholds() -> None:
    candidates = build_recall_candidates(
        memory_hits=(_memory_hit(score=1 / 61, matched_by=("fts",)),),
        topic_memory_hits=(_topic_hit(score=100.0, artifact_id="topic-2", title="alpha", summary="beta"),),
        experience_hits=(),
    )
    assessment = RecallSufficiencyGate().assess(candidates, "alpha beta", RecallSufficiencyPolicy())
    assert assessment.reason == REASON_SUFFICIENT
    assert assessment.signals.scored_families == 0
    assert assessment.signals.gap_families == 0


def test_memory_single_channel_top_rank_normalizes_to_one() -> None:
    candidates = build_recall_candidates(
        memory_hits=(_memory_hit(score=1 / 61, matched_by=("fts",)),),
        topic_memory_hits=(),
        experience_hits=(),
    )
    assert candidates[0].score == pytest.approx(1.0)


def test_memory_two_channel_hit_normalizes_against_its_wider_upper_bound() -> None:
    candidates = build_recall_candidates(
        memory_hits=(_memory_hit(score=1 / 61, matched_by=("fts", "vector")),),
        topic_memory_hits=(),
        experience_hits=(),
    )
    assert candidates[0].score == pytest.approx(0.5)


def test_memory_weighted_hit_normalizes_against_the_fusion_upper_bound() -> None:
    candidates = build_recall_candidates(
        memory_hits=(
            _memory_hit(
                score=1.5 / 61,
                matched_by=("fts",),
                score_upper_bound=1.5 / 61,
            ),
        ),
        topic_memory_hits=(),
        experience_hits=(),
    )

    assert candidates[0].score == pytest.approx(1.0)


def test_memory_vector_relevance_reaches_gate_without_changing_rank_score() -> None:
    hits = (
        _memory_hit(score=2 / 61, matched_by=("fts", "vector"), relevance=0.3),
        _memory_hit(
            score=1 / 62,
            matched_by=("vector",),
            artifact_ref=ArtifactRef(family="atomic-memory", artifact_id="other", revision=1),
            relevance=0.1,
        ),
    )
    candidates = build_recall_candidates(memory_hits=hits, topic_memory_hits=(), experience_hits=())
    assessment = RecallSufficiencyGate().assess(candidates, "alpha beta", RecallSufficiencyPolicy())
    assert candidates[0].score == pytest.approx(1.0)
    assert assessment.signals.top_score == pytest.approx(0.3)
    assert assessment.reason == REASON_WEAK_TOP_ONE


# ── lexical_overlap semantics ───────────────────────────────────────────────────────────────


def test_lexical_overlap_is_the_best_candidate_query_term_recall() -> None:
    query = "alpha beta gamma delta"
    candidates = (_memory_candidate("alpha"), _memory_candidate("beta"))
    signals = (
        RecallSufficiencyGate()
        .assess(
            candidates,
            query,
            RecallSufficiencyPolicy(min_lexical_overlap=0.0),
            scope_has_content=True,
            families_expected=1,
        )
        .signals
    )
    # Both candidates share at least one query term, so "share >= 1 term" would be 1.0; the signal
    # the gate actually uses is the best candidate's recall, which here is only 1 of 4 terms.
    assert signals.lexical_overlap == pytest.approx(0.25)


def test_lexical_overlap_selects_the_maximum_over_candidates() -> None:
    query = "alpha beta gamma delta"
    candidates = (_memory_candidate("alpha"), _memory_candidate("alpha beta"))
    signals = (
        RecallSufficiencyGate()
        .assess(
            candidates,
            query,
            RecallSufficiencyPolicy(min_lexical_overlap=0.0),
            scope_has_content=True,
            families_expected=1,
        )
        .signals
    )
    assert signals.lexical_overlap == pytest.approx(0.5)


# ── Candidate projection and identity ───────────────────────────────────────────────────────


def test_candidate_identity_preserves_the_exact_artifact_revision() -> None:
    memory = build_recall_candidates(
        memory_hits=(_memory_hit(score=1 / 61, matched_by=("fts",)),),
        topic_memory_hits=(),
        experience_hits=(),
    )[0]
    assert candidate_identity(memory) == ("memory", "memory", 3, None, None)

    experience = build_recall_candidates(
        memory_hits=(),
        topic_memory_hits=(),
        experience_hits=(_experience_hit(),),
    )[0]
    assert candidate_identity(experience) == ("experience", "experience", 1, None, None)


def test_distinct_source_count_uses_each_atomic_memory_identity() -> None:
    memory_hits = tuple(
        _memory_hit(
            artifact_ref=ArtifactRef(family="atomic-memory", artifact_id=f"memory-{index}", revision=3),
            text="alpha beta",
            score=1 / (61 + index),
            matched_by=("fts",),
        )
        for index in range(3)
    )
    candidates = build_recall_candidates(
        memory_hits=memory_hits,
        topic_memory_hits=(),
        experience_hits=(_experience_hit(),),
    )
    signals = (
        RecallSufficiencyGate()
        .assess(
            candidates,
            "alpha beta",
            RecallSufficiencyPolicy(min_lexical_overlap=0.0),
            scope_has_content=True,
            families_expected=2,
        )
        .signals
    )
    # Independent Atomic artifacts remain distinct even when they share a revision number.
    assert signals.distinct_source_count == 4


def test_build_recall_candidates_orders_memory_then_topic_then_experience() -> None:
    candidates = build_recall_candidates(
        memory_hits=(_memory_hit(score=1 / 61, matched_by=("fts",)),),
        topic_memory_hits=(_topic_hit(score=42.0),),
        experience_hits=(_experience_hit(),),
    )
    assert [candidate.family for candidate in candidates] == ["memory", "topic-memory", "experience"]


# ── Status vocabulary sanity ────────────────────────────────────────────────────────────────


def test_expansion_status_vocabulary_is_stable() -> None:
    assert REASON_AT_MAX_ROUNDS == "at-max-rounds"
    assert REASON_EXPANSION_FAILED == "expansion-failed"


# ── RecallEffort shape and invariants ───────────────────────────────────────────────────────


def test_effort_rounds_is_one_plus_the_committed_expansions() -> None:
    policy = RecallSufficiencyPolicy()
    none = recall_effort(policy=policy, assessment=REASON_SUFFICIENT, candidates_by_round=(7,))
    one = recall_effort(
        policy=policy,
        assessment=REASON_THIN_CANDIDATES,
        expansion_actions=("admission",),
        candidates_by_round=(3, 9),
    )
    two = recall_effort(
        policy=policy,
        assessment=REASON_AT_MAX_ROUNDS,
        expansion_actions=("admission", "policy-floor"),
        candidates_by_round=(3, 6, 9),
    )

    assert none.rounds == 1
    assert none.expansion_actions == ()
    assert one.rounds == 2
    assert one.expansion_actions == ("admission",)
    assert two.rounds == 3
    assert two.expansion_actions == ("admission", "policy-floor")
    for effort in (none, one, two):
        assert effort.rounds == 1 + len(effort.expansion_actions)
        assert len(effort.candidates_by_round) == effort.rounds
        assert effort.policy == "powercontext.recall-gate.v2"


def test_effort_folds_the_builder_omission_counts_and_keeps_their_sum() -> None:
    omissions = PreparedContextOmissions(
        truncated_items=2,
        dropped_items=3,
        dropped_below_min_bytes=1,
        dropped_no_fitting_truncation=2,
    )
    effort = recall_effort(
        policy=RecallSufficiencyPolicy(),
        assessment=REASON_SUFFICIENT,
        candidates_by_round=(4,),
        omissions=omissions,
    )

    assert effort.truncated_items == 2
    assert effort.dropped_items == 3
    assert effort.dropped_below_min_bytes == 1
    assert effort.dropped_no_fitting_truncation == 2
    assert effort.dropped_items == effort.dropped_below_min_bytes + effort.dropped_no_fitting_truncation


def test_effort_carries_per_family_admission_counts_and_search_reported_costs() -> None:
    counts = (
        AdmissionCounts(family=MEMORY_FAMILY, scope_id="project:demo", retrieved=64, admitted=3),
        AdmissionCounts(family=EXPERIENCE_FAMILY, scope_id="project:demo", retrieved=3, admitted=1),
    )
    effort = recall_effort(
        policy=RecallSufficiencyPolicy(),
        assessment=REASON_THIN_CANDIDATES,
        expansion_actions=("admission",),
        candidates_by_round=(3, 7),
        admission_by_family=counts,
        added_embeddings=0,
        added_generation_calls=1,
    )

    assert effort.admission_by_family == counts
    assert effort.added_embeddings == 0
    assert effort.added_generation_calls == 1


def test_effort_cost_counts_default_to_zero_rather_than_an_inference() -> None:
    effort = RecallEffort(
        policy=POLICY_ID,
        assessment=REASON_SUFFICIENT,
        rounds=1,
        expansion_actions=(),
        candidates_by_round=(1,),
    )

    assert effort.added_embeddings == 0
    assert effort.added_generation_calls == 0
    assert effort.admission_by_family == ()


def test_effort_projects_exact_additive_measurement_without_family_evidence() -> None:
    effort = recall_effort(
        policy=RecallSufficiencyPolicy(),
        assessment=REASON_AT_MAX_ROUNDS,
        expansion_actions=("admission", "policy-floor"),
        candidates_by_round=(3, 6, 9),
        admission_by_family=(AdmissionCounts(family="memory", scope_id="private-scope", retrieved=12, admitted=9),),
        added_embeddings=2,
        added_generation_calls=4,
        omissions=PreparedContextOmissions(
            truncated_items=2, dropped_items=5, dropped_below_min_bytes=2, dropped_no_fitting_truncation=3
        ),
    )
    assert recall_effort_measurement(effort).model_dump() == {
        "policy_id": POLICY_ID,
        "assessment": REASON_AT_MAX_ROUNDS,
        "preparations": 1,
        "rounds": 3,
        "expanded_preparations": 1,
        "admission_expansions": 1,
        "policy_floor_expansions": 1,
        "candidate_round_samples": 3,
        "candidates_assessed": 18,
        "final_candidate_pool": 9,
        "added_embeddings": 2,
        "added_generation_calls": 4,
        "truncated_items": 2,
        "dropped_items": 5,
        "dropped_below_min_bytes": 2,
        "dropped_no_fitting_truncation": 3,
    }


def test_effort_without_expansion_keeps_zero_costs_and_a_zero_candidate_sample() -> None:
    effort = recall_effort(policy=RecallSufficiencyPolicy(), assessment=REASON_NO_CONTENT, candidates_by_round=(0,))
    measurement = recall_effort_measurement(effort)
    assert measurement.preparations == measurement.rounds == measurement.candidate_round_samples == 1
    assert (
        measurement.expanded_preparations
        == measurement.admission_expansions
        == measurement.policy_floor_expansions
        == 0
    )
    assert measurement.candidates_assessed == measurement.final_candidate_pool == 0
    assert measurement.added_embeddings == measurement.added_generation_calls == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"rounds": 2},
        {"candidates_by_round": ()},
        {"candidates_by_round": (-1,)},
        {"candidates_by_round": (True,)},
        {"expansion_actions": ("unknown",)},
        {"rounds": 2, "expansion_actions": ("policy-floor",), "candidates_by_round": (1, 2)},
        {"added_embeddings": -1},
        {"added_generation_calls": -1},
        {"truncated_items": -1},
        {"dropped_items": 1},
        {"dropped_items": 0, "dropped_below_min_bytes": -1, "dropped_no_fitting_truncation": 1},
        {"policy": "x" * 129},
        {"assessment": "query text must not be telemetry"},
    ],
)
def test_effort_measurement_rejects_invalid_accounting_before_persistence(changes) -> None:
    effort = recall_effort(policy=RecallSufficiencyPolicy(), assessment=REASON_SUFFICIENT, candidates_by_round=(1,))
    with pytest.raises(ValueError):
        recall_effort_measurement(replace(effort, **changes))


def test_budget_view_is_bound_only_when_the_probe_observed_fitting_pressure() -> None:
    assert RecallBudgetView(max_bytes=BUDGET_FLOOR_BYTES).budget_bounded is False
    assert RecallBudgetView(max_bytes=BUDGET_FLOOR_BYTES, delivered_items=1, unused_bytes=0).budget_bounded is True
    assert RecallBudgetView(max_bytes=BUDGET_FLOOR_BYTES + 1, unused_bytes=0).budget_bounded is False
    assert RecallBudgetView(max_bytes=8000, dropped_items=1, unused_bytes=0).budget_bounded is True
    assert RecallBudgetView(max_bytes=8000, dropped_items=1, unused_bytes=1).budget_bounded is False
    assert RecallBudgetView(max_bytes=8000, truncated_items=1, dropped_items=0, unused_bytes=0).budget_bounded is True


def test_expected_families_include_retrieved_candidates_already_admitted_at_round_zero() -> None:
    admissions = (
        AdmissionCounts(family="memory", scope_id="scope-a", retrieved=4, admitted=4),
        AdmissionCounts(family="experience", scope_id="scope-a", retrieved=1, admitted=0),
    )

    assert _families_with_retrieved_candidates({"memory", "experience"}, admissions) == 2


def test_recoverable_families_exclude_fully_admitted_round_zero_candidates() -> None:
    admissions = (
        AdmissionCounts(family="memory", scope_id="scope-a", retrieved=4, admitted=4),
        AdmissionCounts(family="experience", scope_id="scope-a", retrieved=1, admitted=0),
    )

    assert _families_with_recoverable_candidates({"memory", "experience"}, admissions) == 1


def test_recoverable_families_use_explicit_admission_rejections_when_counts_are_not_comparable() -> None:
    admissions = (
        AdmissionCounts(family="topic-memory", scope_id="scope-a", retrieved=40, admitted=32, rejected=0),
        AdmissionCounts(family="experience", scope_id="scope-a", retrieved=1, admitted=0, rejected=1),
    )

    assert _families_with_recoverable_candidates({"topic-memory", "experience"}, admissions) == 1


def test_gate_reads_the_budget_view_and_ignores_a_missing_probe() -> None:
    policy = RecallSufficiencyPolicy()
    gate = RecallSufficiencyGate()
    candidates = (_memory_candidate("alpha beta"),)

    assert gate.assess(candidates, "alpha beta", policy, budget=_budget_bound_view()).reason == REASON_BUDGET_FLOOR
    open_policy = RecallSufficiencyPolicy(min_candidates=1, min_top_score=0.0, min_top_gap=0.0)
    assert gate.assess(candidates, "alpha beta", open_policy, budget=None).reason == REASON_SUFFICIENT


# ---------------------------------------------------------------------------


# In-process SQLite runtime recall-sufficiency gate behavior (whitebox)


# ---------------------------------------------------------------------------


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
