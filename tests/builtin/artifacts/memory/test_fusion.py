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

import pytest

from powercontext import ArtifactRef
from powercontext.builtin.artifacts.memory import MemoryChannelHit
from powercontext.builtin.artifacts.memory.fusion import (
    admit_fts_candidates,
    admit_vector_candidates,
    fuse_rankings,
)
from powercontext.builtin.artifacts.search import AdmissionFloor, RecallChannelWeights


def channel_hit(
    entry_id: str,
    *,
    memory_id: str = "memory-a",
    text: str | None = None,
    distance: float | None = None,
) -> MemoryChannelHit:
    return MemoryChannelHit(
        memory_ref=ArtifactRef(family="atomic-memory", artifact_id=memory_id, revision=2),
        entry_id=entry_id,
        entry_version_id=f"version-{entry_id}",
        text=entry_id if text is None else text,
        distance=distance,
    )


def test_rrf_merges_channels_and_uses_stable_identity_ties() -> None:
    alpha = channel_hit("alpha")
    beta = channel_hit("beta")
    hits = fuse_rankings(fts=(alpha, beta), vector=(beta, alpha), limit=2)

    assert tuple(hit.entry_id for hit in hits) == ("alpha", "beta")
    assert hits[0].score == pytest.approx(1 / 61 + 1 / 62)
    assert hits[1].score == pytest.approx(1 / 61 + 1 / 62)
    assert hits[0].matched_by == hits[1].matched_by == ("fts", "vector")


def test_single_channel_uses_public_rrf_score_and_identity_order() -> None:
    zulu = channel_hit("zulu", memory_id="memory-z")
    alpha = channel_hit("alpha", memory_id="memory-a")

    hits = fuse_rankings(fts=(zulu, alpha), vector=(), limit=4)

    assert tuple(hit.entry_id for hit in hits) == ("zulu", "alpha")
    assert tuple(hit.score for hit in hits) == pytest.approx((1 / 61, 1 / 62))
    assert all(hit.matched_by == ("fts",) for hit in hits)
    assert all(hit.relevance is None for hit in hits)


def test_vector_relevance_survives_fusion_with_fts_first() -> None:
    fts = channel_hit("alpha", text="alpha beta")
    vector = channel_hit("alpha", text="alpha beta", distance=1.0)
    hit = fuse_rankings(fts=(fts,), vector=(vector,), limit=1)[0]
    assert hit.relevance == pytest.approx(0.5)
    assert hit.score == pytest.approx(2 / 61)


def test_duplicate_channel_rows_contribute_only_the_first_rank() -> None:
    alpha = channel_hit("alpha")

    hits = fuse_rankings(fts=(alpha, alpha), vector=(), limit=2)

    assert len(hits) == 1
    assert hits[0].score == pytest.approx(1 / 61)


@pytest.mark.parametrize(
    ("fts_weight", "vector_weight", "expected_order"),
    [
        (3.0, 1.0, ("lexical", "semantic")),
        (1.0, 3.0, ("semantic", "lexical")),
    ],
)
def test_hybrid_weights_prefer_the_higher_weight_channel(
    fts_weight: float,
    vector_weight: float,
    expected_order: tuple[str, str],
) -> None:
    lexical = channel_hit("lexical")
    semantic = channel_hit("semantic")

    hits = fuse_rankings(
        fts=(lexical, semantic),
        vector=(semantic, lexical),
        limit=2,
        channel_weights=RecallChannelWeights(fts=fts_weight, vector=vector_weight),
    )

    assert tuple(hit.entry_id for hit in hits) == expected_order
    assert hits[0].score_upper_bound == pytest.approx(2 / 61)


def test_zero_weight_excludes_only_that_channel_and_its_matches() -> None:
    lexical_only = channel_hit("lexical-only")
    semantic_only = channel_hit("semantic-only")

    hits = fuse_rankings(
        fts=(lexical_only,),
        vector=(semantic_only,),
        limit=2,
        channel_weights=RecallChannelWeights(fts=0.0, vector=1.0),
    )

    assert tuple(hit.entry_id for hit in hits) == ("semantic-only",)
    assert hits[0].matched_by == ("vector",)
    assert hits[0].score == pytest.approx(2 / 61)
    assert hits[0].score_upper_bound == pytest.approx(2 / 61)


def test_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        fuse_rankings(fts=(), vector=(), limit=0)


def test_fts_admission_rejects_single_common_term_but_keeps_specific_overlap() -> None:
    candidate = channel_hit(
        "leader-election",
        text="Use PostgreSQL advisory locks for leader election.",
    )
    unrelated = admit_fts_candidates(
        "Should we use blue icons in the mobile navigation bar?",
        (candidate,),
    )
    related = admit_fts_candidates(
        "Which locks should leader election use?",
        (candidate,),
    )

    assert unrelated == ()
    assert related == (candidate,)


def test_fts_admission_keeps_one_term_queries_usable() -> None:
    candidate = channel_hit("atomic", text="Use one atomic composition boundary.")

    assert admit_fts_candidates("atomic", (candidate,)) == (candidate,)


@pytest.mark.parametrize(
    "instructions",
    [
        "Use only the context already supplied to you. Do not call tools, read files, inspect old sessions, or delegate. "
        "If the facts are absent, say unknown.",
        "Answer concisely using available evidence. Avoid browsing websites, running commands, accessing documents, "
        "querying external services, editing repositories, creating tasks, or starting background work.",
    ],
)
@pytest.mark.parametrize("admission", [None, AdmissionFloor(lexical_coverage=0, lexical_min_matched_terms=1)])
def test_long_prompt_admission_keeps_concise_facts_and_rejects_weak_overlap(instructions, admission) -> None:
    query = "For the synthetic Quartz application, what are the deployment codename and validation command?"
    facts = (
        channel_hit("codename", text="The synthetic Quartz application has deployment codename QUARTZ-8413."),
        channel_hit(
            "validation", text="The validation command for the synthetic Quartz application is `python -m pytest -q`."
        ),
    )
    unrelated = channel_hit("locks", text="Use PostgreSQL advisory locks for leader election.")
    instruction_only = channel_hit("instructions", text=instructions)
    candidates = (*facts, unrelated, instruction_only)

    assert admit_fts_candidates(query, candidates, admission=admission) == facts
    assert admit_fts_candidates(f"{query} {instructions}", candidates, admission=admission) == facts
    assert admit_fts_candidates(f"{instructions} {query}", candidates, admission=admission) == facts


def test_long_domain_query_still_requires_proportional_evidence() -> None:
    query = " ".join(f"requirement{index}" for index in range(40))
    weak = channel_hit("weak", text=" ".join(f"requirement{index}" for index in range(6)))
    relevant = channel_hit("relevant", text=" ".join(f"requirement{index}" for index in range(12)))

    assert admit_fts_candidates(query, (weak, relevant)) == (relevant,)


def test_fts_coverage_includes_distinct_log_terms_before_the_question() -> None:
    question = "When is the budget review?"
    fact = channel_hit("schedule", text="The budget review is on Thursday.")
    log = "".join(f"component{i} could not reach endpoint{i}.\n" for i in range(32))

    assert admit_fts_candidates(question, (fact,)) == (fact,)
    assert admit_fts_candidates(log + question, (fact,)) == ()


@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("Which backups are safe? Do not read customer files without consent.", "Customer files require consent."),
        ("What are the rules about calling tools and reading files?", "Do not call tools or read files."),
        (
            'Explain this policy: "Do not call tools. Do not read files. Never delegate."',
            "Do not read files.",
        ),
        ("Do not call tools.", "Do not call tools."),
    ],
)
def test_fts_keeps_domain_constraints_and_explicit_policy_queries(query, text) -> None:
    candidate = channel_hit("policy", text=text)

    assert admit_fts_candidates(query, (candidate,)) == (candidate,)


@pytest.mark.parametrize(
    "query",
    [
        '"AND" "OR" precedence',
        "'AND' 'OR' precedence",
        "`AND` `OR` precedence",
        "“AND” “OR” precedence",
        pytest.param('"AND" "OR" precedence'.rjust(200_000, "“"), id="unclosed-opening-quotes"),
        "‘AND’ ‘OR’ precedence",  # noqa: RUF001 - quoted identifiers use typographic single quotes.
        "‘AND’and‘OR’ precedence",  # noqa: RUF001 - adjacent quoted identifiers remain distinct.
    ],
)
def test_quoted_function_words_remain_lexical_evidence(query) -> None:
    operators = channel_hit("operators", text="AND binds more tightly than OR.")
    arithmetic = channel_hit("arithmetic", text="Multiplication has precedence over addition.")

    assert admit_fts_candidates(query, (operators, arithmetic)) == (operators,)


def test_repeated_opening_quotes_only_protect_the_inner_pair() -> None:
    outer = channel_hit("outer", text="AND")
    inner = channel_hit("inner", text="OR")

    assert admit_fts_candidates("“AND “OR”", (outer, inner)) == (inner,)


@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("'I'm'", "I'm"),
        ("'we're'", "we're"),
        ("‘don’t’", "don't"),  # noqa: RUF001 - real query quotes and apostrophe.
    ],
)
def test_quoted_contractions_remain_lexical_evidence(query, text) -> None:
    contraction = channel_hit("contraction", text=text)
    unrelated = channel_hit("unrelated", text="Deployment evidence.")

    assert admit_fts_candidates(query, (contraction, unrelated)) == (contraction,)


def test_vector_admission_converts_unit_l2_distance_to_cosine_threshold() -> None:
    boundary = (2.0 * (1.0 - 0.3)) ** 0.5
    accepted = channel_hit("accepted", distance=boundary)
    rejected = channel_hit("rejected", distance=boundary + 0.001)
    missing_evidence = channel_hit("missing")

    admitted = admit_vector_candidates(
        (accepted, rejected, missing_evidence),
    )

    assert admitted == (accepted,)
