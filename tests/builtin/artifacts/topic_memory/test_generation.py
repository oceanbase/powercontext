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
import json

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.search import lexical_query_words
from powercontext.builtin.artifacts.topic_memory import TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.generation import (
    BudgetedTopicMemoryGenerator,
    CompactTopicMemoryBatchUpdateOutput,
    CompactTopicMemoryEvolveOutput,
    CompactTopicMemoryGlobalOutput,
    TopicMemoryBatchUpdateInput,
    TopicMemoryBatchUpdateOutput,
    TopicMemoryEvidence,
    TopicMemoryEvolveInput,
    TopicMemoryEvolveOutput,
    TopicMemoryGenerationError,
    TopicMemoryGlobalInput,
    TopicMemoryGlobalOutput,
    TopicMemoryHistoricalSlot,
    TopicMemoryPlanItem,
    TopicMemoryPlannerInput,
    TopicMemoryPlannerOutput,
    TopicMemoryProbe,
    TopicMemoryProbeCandidates,
    TopicMemoryProbeInput,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
    TopicMemoryReconcileInput,
    TopicMemoryReductionInput,
    TopicMemoryReductionOutput,
    TopicMemoryTemporaryOutput,
    topic_memory_input_json,
    topic_memory_stage_budget,
    validate_topic_memory_stage_capacity,
)
from powercontext.builtin.artifacts.topic_memory.relatedness import (
    topic_memory_lexical_signature,
    topic_memory_related_components,
    topic_memory_vector_centroid,
)
from powercontext.builtin.inference import GenerationResult, TokenEstimator, character_token_estimator


class _Generator:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, value: TopicMemoryProbeInput, /) -> GenerationResult[TopicMemoryProbeOutput]:
        self.calls += 1
        return GenerationResult(output=TopicMemoryProbeOutput(probes=()))


def _content(title: str, detail: str) -> TopicMemoryContent:
    return TopicMemoryContent(title=title, summary=f"Summary for {title}", detail=detail)


def test_stage_budget_applies_run_level_reserve_and_user_wire_cap() -> None:
    budget = topic_memory_stage_budget(
        context_window_tokens=10_000,
        max_requests=4,
        model_settings={"max_tokens": 200},
    )

    assert budget.input_tokens_limit == 8_000
    assert budget.transcript_reserve == 2_000
    assert budget.output_tokens_limit == 926
    assert budget.max_output_tokens_per_request == 200
    assert budget.output_tokens_limit + (budget.max_output_tokens_per_request + 128) * 3 <= budget.transcript_reserve

    with pytest.raises(TopicMemoryGenerationError, match="invalid_max_tokens"):
        topic_memory_stage_budget(context_window_tokens=10_000, max_requests=2, model_settings={"max_tokens": True})
    with pytest.raises(TopicMemoryGenerationError, match="output_budget_exceeded"):
        topic_memory_stage_budget(context_window_tokens=100, max_requests=2, model_settings={})


def test_stage_capacity_accounts_for_real_fixed_prompts_and_minimum_inputs() -> None:
    estimator = character_token_estimator()
    default_budget = topic_memory_stage_budget(
        context_window_tokens=125_000,
        max_requests=2,
        model_settings={},
    )
    validate_topic_memory_stage_capacity(default_budget, estimator)

    undersized = topic_memory_stage_budget(
        context_window_tokens=1_000,
        max_requests=2,
        model_settings={},
    )
    with pytest.raises(TopicMemoryGenerationError, match="input_budget_exceeded"):
        validate_topic_memory_stage_capacity(undersized, estimator)


def test_budgeted_generator_rejects_before_provider_call() -> None:
    async def scenario() -> None:
        delegate = _Generator()
        budget = topic_memory_stage_budget(context_window_tokens=1_000, max_requests=1, model_settings={})
        generator = BudgetedTopicMemoryGenerator(
            delegate,
            estimator=TokenEstimator(character_token_estimator().profile, lambda value: len(value)),
            budget=budget,
            fixed_prompt="fixed",
        )
        evidence = TopicMemoryEvidence(evidence_id="e1", source_type="content", content="x" * 1_000)

        with pytest.raises(TopicMemoryGenerationError, match="input_budget_exceeded"):
            await generator.generate(TopicMemoryProbeInput(evidence=(evidence,)))
        assert delegate.calls == 0

    asyncio.run(scenario())


def test_reduction_derives_full_coverage_and_evolution_uses_only_visible_sources() -> None:
    topic = _content("shared", "detail")
    first = TopicMemoryProposal(content=topic, evidence_ids=("e2", "e3"))
    second = TopicMemoryProposal(content=topic, evidence_ids=("e3", "e4"))
    request = TopicMemoryReductionInput(temporary=(first, second), max_result_tokens=512)
    output = TopicMemoryReductionOutput(temporary=TopicMemoryProposal(content=topic))
    restored = TopicMemoryReductionOutput.model_validate_json(output.model_dump_json())
    reduced = restored.normalized_result(request)
    assert isinstance(reduced, TopicMemoryProposal)
    assert reduced.evidence_ids == ("e2", "e3", "e4")
    work = TopicMemoryEvolveInput(work_id="w", temporary=(reduced,))
    for ids in ((), ("e1",), ("e2", "e1")):
        draft = TopicMemoryEvolveOutput(proposal=TopicMemoryProposal(content=topic, evidence_ids=ids))
        with pytest.raises(TopicMemoryGenerationError, match="invalid_work_item"):
            draft.normalized_proposal(work)
    selected = TopicMemoryEvolveOutput(proposal=first)
    assert selected.normalized_proposal(work) == first


def test_evolve_cannot_override_the_target_of_a_work_item() -> None:
    target = TopicMemoryHistoricalSlot(candidate_id="old", title="Subject", summary="First", detail="Detail")
    request = TopicMemoryEvolveInput(
        work_id="w",
        historical=target,
        evidence=(TopicMemoryEvidence(evidence_id="e7", source_type="note", content="New information"),),
    )
    content = _content("subject", "updated")
    update = TopicMemoryEvolveOutput(proposal=TopicMemoryProposal(content=content))
    assert update.normalized_proposal(request) == TopicMemoryProposal(
        candidate_id="old", content=content, evidence_ids=("e7",)
    )
    assert TopicMemoryEvolveOutput().normalized_proposal(request) is None
    conflict = TopicMemoryEvolveOutput(proposal=TopicMemoryProposal(candidate_id="other", content=content))
    with pytest.raises(TopicMemoryGenerationError, match="invalid_work_item"):
        conflict.normalized_proposal(request)


def test_compact_history_round_trip_keeps_distinct_detail_and_binds_by_work_id() -> None:
    plain = TopicMemoryHistoricalSlot(candidate_id="a", title="Track A", summary="Mono.\nRaw.", detail="Mono.\nRaw.")
    rich = TopicMemoryHistoricalSlot(candidate_id="b", title="Track B", summary="Mono.", detail="Mono. Live mix.")
    works = tuple(
        TopicMemoryEvolveInput(
            work_id=key,
            historical=h,
            evidence=(TopicMemoryEvidence(evidence_id=key, source_type="note", content="Stereo."),),
        )
        for key, h in (("left", plain), ("right", rich))
    )
    batch = TopicMemoryBatchUpdateInput(items=works)
    request = TopicMemoryGlobalInput(evidence=tuple(w.evidence[0] for w in works), probes=(), historical=(plain, rich))
    expected = [plain.model_dump(exclude={"detail"}), rich.model_dump()]
    assert json.loads(topic_memory_input_json(request))["historical"] == expected
    assert [w["historical"] for w in json.loads(topic_memory_input_json(batch))["items"]] == expected
    assert [json.loads(topic_memory_input_json(w))["historical"] for w in works] == expected
    assert topic_memory_input_json(request, compact=False) == request.model_dump_json()
    assert plain.detail == plain.summary

    output = CompactTopicMemoryBatchUpdateOutput.model_validate({
        "results": [
            {
                "work_id": "right",
                "proposal": {
                    "content": {"summary": "Stereo.", "detail": "Stereo. Live mix.", "edit": ["Mono", "Stereo"]}
                },
            },
            {"work_id": "left", "proposal": {"content": {"summary": "Stereo.", "edit": ["Mono", "Stereo"]}}},
        ]
    })
    assert output.normalized_proposals(batch) == (
        TopicMemoryProposal(
            candidate_id="a",
            evidence_ids=("left",),
            content=TopicMemoryContent(title="Track A", summary="Stereo.\nRaw.", detail="Stereo.\nRaw."),
        ),
        TopicMemoryProposal(
            candidate_id="b",
            evidence_ids=("right",),
            content=TopicMemoryContent(title="Track B", summary="Stereo.", detail="Stereo. Live mix."),
        ),
    )


@pytest.mark.parametrize(
    ("body", "edit", "replacement"),
    [
        ("ABC. DEF.", ["Z", "X"], "XBC."),
        ("AAA. DEF.", ["AA", "X"], "XA."),
        ("ABC. DEF.", ["A", "X"], "XBC. GHI."),
        ("ABC. DEF.", ["A", "X"], "DEF."),
        ("ABC. DEF.", {"A": "X"}, "XBC."),
        ("ABC. DEF.", ["A", ""], "BC."),
        ("150 days. Export compressed.", ["50", "20"], "20 days."),
        ("Do not use Atlas. Archive weekly.", ["use Atlas", "Use Raven"], "Use Raven."),
        ("A\n" + "B" * 7998, ["A", "XX"], "XX"),
    ],
)
def test_unusable_edit_keeps_the_complete_same_response(body: str, edit: object, replacement: str) -> None:
    work = TopicMemoryEvolveInput(
        work_id="w",
        historical=TopicMemoryHistoricalSlot(candidate_id="c", title="T", summary=body, detail=body),
        evidence=(TopicMemoryEvidence(evidence_id="e", source_type="note", content=replacement),),
    )
    output = CompactTopicMemoryEvolveOutput.model_validate({
        "proposal": {"content": {"summary": replacement, "edit": edit}}
    })
    assert output.normalized_proposal(work) == TopicMemoryProposal(
        candidate_id="c",
        evidence_ids=("e",),
        content=TopicMemoryContent(title="T", summary=replacement, detail=replacement),
    )


def test_compact_drafts_cannot_infer_new_titles_or_collapse_distinct_detail() -> None:
    draft = {"proposals": [{"evidence_ids": ["e"], "content": {"summary": "Current."}}]}
    compact = CompactTopicMemoryGlobalOutput.model_validate(draft).proposals[0]
    with pytest.raises(TopicMemoryGenerationError, match="invalid_work_item"):
        compact.expand(None)
    with pytest.raises(TopicMemoryGenerationError, match="invalid_work_item"):
        compact.expand(TopicMemoryHistoricalSlot(candidate_id="c", title="T", summary="A", detail="AB"))
    with pytest.raises(ValidationError):
        TopicMemoryGlobalOutput.model_validate(draft)
    assert compact.expand(TopicMemoryHistoricalSlot(candidate_id="c", title="T", summary="A", detail="A")).content == (
        TopicMemoryContent(title="T", summary="Current.", detail="Current.")
    )


def test_batch_update_requires_two_explicit_results_even_for_noops() -> None:
    noop = {"work_id": "w1", "proposal": None}
    for results in ([noop], [noop, {"work_id": "w2"}]):
        with pytest.raises(ValidationError):
            TopicMemoryBatchUpdateOutput.model_validate({"results": results})


def test_planner_bounds_expanded_history_updates_after_merging_the_same_target() -> None:
    probes = tuple(
        TopicMemoryProbeCandidates(
            probe_id=f"p{i}", query="venue", evidence_ids=(f"e{i}",), candidate_ids=(f"room{i}", f"event{i}")
        )
        for i in range(11)
    )
    items = tuple(
        TopicMemoryPlanItem(probe_ids=(f"p{i}",), candidate_id=f"room{i}", also_update_id=f"event{i}")
        for i in range(11)
    )
    with pytest.raises(TopicMemoryGenerationError, match="invalid_plan"):
        TopicMemoryPlannerOutput(items=items).normalized_items(TopicMemoryPlannerInput(probes=probes))
    at_limit = TopicMemoryPlannerOutput(items=items[:10]).normalized_items(TopicMemoryPlannerInput(probes=probes[:10]))
    assert len({item.candidate_id for item in at_limit}) == 20
    assert all(item.also_update_id is None for item in at_limit)


def test_schema_caps_and_opaque_evidence_are_fail_closed() -> None:
    with pytest.raises(ValidationError):
        TopicMemoryProbeOutput(
            probes=tuple(TopicMemoryProbe(query=str(index), evidence_ids=("e1",)) for index in range(21))
        )
    for item in (
        TopicMemoryProbe(query="topic", evidence_ids=("e2", "e1", "e2")),
        TopicMemoryProposal(content=_content("topic", "detail"), evidence_ids=("e2", "e1", "e2")),
    ):
        assert item.evidence_ids == ("e2", "e1")
    with pytest.raises(ValidationError, match=r"artifact_id|revision"):
        TopicMemoryProposal.model_validate({
            "artifact_id": "model-owned-id",
            "content": {"title": "topic", "summary": "summary", "detail": "detail", "revision": 4},
            "evidence_ids": ["e1"],
        })
    proposals = tuple(
        TopicMemoryProposal(content=_content(f"topic-{index}", "detail"), evidence_ids=("e1",)) for index in range(21)
    )
    with pytest.raises(ValidationError):
        TopicMemoryGlobalOutput(proposals=proposals)
    with pytest.raises(ValidationError):
        TopicMemoryPlannerOutput(items=tuple(TopicMemoryPlanItem(probe_ids=(f"probe-{index}",)) for index in range(21)))
    with pytest.raises(ValidationError):
        TopicMemoryTemporaryOutput(proposals=proposals)
    with pytest.raises(ValidationError):
        TopicMemoryReconcileInput(component_id="component", proposals=proposals)
    with pytest.raises(ValidationError):
        TopicMemoryReconcileInput(
            component_id="component",
            proposals=proposals[:1],
            historical=tuple(
                TopicMemoryHistoricalSlot(
                    candidate_id=f"candidate-{index}",
                    title="title",
                    summary="summary",
                    detail="detail",
                )
                for index in range(21)
            ),
        )


def test_full_content_signature_scans_tail_and_remains_bounded() -> None:
    content = _content("front", f"{' '.join(f'term{index}' for index in range(80))} tailwinner " + "tailwinner " * 20)

    signature = topic_memory_lexical_signature(content)

    assert "tailwinner" in lexical_query_words(signature)
    assert len(signature) <= 8_192
    assert len(signature.split()) <= 64

    low_weight_tail = _content(
        "front",
        " ".join(f"frequent{index} frequent{index}" for index in range(70)) + " unique-low-weight-tail",
    )
    assert "unique-low-weight-tail" not in lexical_query_words(topic_memory_lexical_signature(low_weight_tail))


def test_related_components_share_lexical_and_vector_admission() -> None:
    proposals = (
        TopicMemoryProposal(proposal_id="p1", content=_content("alpha", "shared durable signal"), evidence_ids=("e1",)),
        TopicMemoryProposal(proposal_id="p2", content=_content("beta", "shared durable signal"), evidence_ids=("e2",)),
        TopicMemoryProposal(
            proposal_id="p3",
            content=TopicMemoryContent(title="isolated", summary="orthogonal", detail="unrelated"),
            evidence_ids=("e3",),
        ),
    )

    components = topic_memory_related_components(
        proposals,
        secondary_candidates=(frozenset(), frozenset(), frozenset()),
        vectors=((1.0, 0.0), (1.0, 0.0), (-1.0, 0.0)),
    )

    assert components == ((0, 1), (2,))
    assert topic_memory_vector_centroid(
        (1.0, 0.0),
        ((10, (1.0, 0.0)),),
        topic_length=5,
    ) == (1.0, 0.0)

    weighted = topic_memory_vector_centroid(
        (1.0, 0.0),
        ((1, (0.0, 1.0)),),
        topic_length=3,
    )
    assert weighted == pytest.approx((0.948683298, 0.316227766))


def test_related_components_connect_new_topics_to_exact_history_without_merging_slots() -> None:
    proposals = (
        TopicMemoryProposal(
            proposal_id="update-a",
            candidate_id="history-a",
            content=TopicMemoryContent(title="alpha", summary="bravo", detail="charlie"),
            evidence_ids=("e1",),
        ),
        TopicMemoryProposal(
            proposal_id="update-b",
            candidate_id="history-b",
            content=TopicMemoryContent(title="delta", summary="echo", detail="foxtrot"),
            evidence_ids=("e2",),
        ),
        TopicMemoryProposal(
            proposal_id="new",
            content=TopicMemoryContent(title="golf", summary="hotel", detail="india"),
            evidence_ids=("e3",),
        ),
        TopicMemoryProposal(
            proposal_id="isolated",
            content=TopicMemoryContent(title="juliet", summary="kilo", detail="lima"),
            evidence_ids=("e4",),
        ),
    )

    components = topic_memory_related_components(
        proposals,
        secondary_candidates=(
            frozenset({"history-a"}),
            frozenset({"history-b"}),
            frozenset({"history-a", "history-b"}),
            frozenset(),
        ),
    )

    assert components == ((0, 1, 2), (3,))
