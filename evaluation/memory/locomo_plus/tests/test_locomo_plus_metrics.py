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

"""Released judge scales, replay, and failure-aware reporting behavior."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from evaluation.memory.locomo_plus.metrics import REFUSAL_SEMANTICS, render_summary, summarize_observations
from evaluation.memory.locomo_plus.prompts import (
    ANSWER_INSTRUCTIONS,
    build_answer_input,
    build_claim_input,
    build_judge_input,
    parse_judge_response,
    replay_claims,
    replay_judgment,
)


def test_generation_contains_only_evidence_and_request_without_task_disclosure() -> None:
    rendered = build_answer_input(question="What would you suggest?", context="A: I am tired.\nB: Rest well.")

    assert json.loads(rendered) == {
        "conversation_evidence": "A: I am tired.\nB: Rest well.",
        "user_request": "What would you suggest?",
    }
    for hidden in ("cognitive", "gold", "category", "judge", "memory-aware", "causal", "state", "goal", "value"):
        assert hidden not in ANSWER_INSTRUCTIONS.lower()


@pytest.mark.parametrize("category", [1, 3, 4])
def test_partial_credit_is_available_only_for_released_ternary_categories(category: int) -> None:
    result = parse_judge_response('{"label":"partial","reason":"One required detail is missing."}', category)

    assert result["score"] == 0.5


@pytest.mark.parametrize("category", [2, 5, 6])
def test_binary_categories_reject_partial_as_judge_failure(category: int) -> None:
    with pytest.raises(ValueError, match="Invalid judge label"):
        parse_judge_response('{"label":"partial","reason":"Some overlap."}', category)


def test_invalid_judge_text_is_never_converted_to_a_wrong_or_correct_answer() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        parse_judge_response("The answer is incorrect, but I cannot return JSON.", 6)


@pytest.mark.parametrize("support", ["you had an ankle fracture", "you had\nan ankle fracture"])
def test_judge_support_cannot_bridge_individual_claims(support: str) -> None:
    frozen = build_judge_input(
        category=6,
        evidence="You had an ankle fracture.",
        prediction="you had a cold, while your brother had an ankle fracture",
        question="I walked to work today",
        memory_claims=["you had", "an ankle fracture"],
    )
    verdict = {
        "label": "correct",
        "reason": "Recalls the injury.",
        "prediction_support": support,
        "historical_support": "You had an ankle fracture.",
    }
    with pytest.raises(ValueError, match="support must quote"):
        replay_judgment(frozen, json.dumps(verdict))
    verdict["prediction_support"] = "an ankle fracture"
    assert replay_judgment(frozen, json.dumps(verdict))["score"] == 1
    with pytest.raises(ValueError, match="Invalid judge label"):
        parse_judge_response('{"label":"unknown","reason":"API failed."}', 6)
    result = parse_judge_response('```json\n{"label":"wrong","reason":"No connection."}\n```', 6)
    assert result["score"] == 0


def test_saved_judge_input_roundtrips_and_replays_without_gold_for_cognitive() -> None:
    saved = build_judge_input(
        category=6,
        evidence="小明 avoids peanuts.",
        prediction="Choose a nut-free meal.",
        gold="unused",
        question="I booked a restaurant.",
        memory_claims=["nut-free meal"],
    )
    persisted = json.loads(json.dumps(saved, ensure_ascii=False))
    raw = (
        '{"label":"correct","reason":"Reflects the dietary constraint.",'
        '"prediction_support":"nut-free meal","historical_support":"avoids peanuts"}'
    )

    assert persisted == build_judge_input(
        category="Cognitive",
        evidence="小明 avoids peanuts.",
        prediction="Choose a nut-free meal.",
        gold="different",
        question="I booked a restaurant.",
        memory_claims=["nut-free meal"],
    )
    assert json.loads(saved["input"]) == {
        "historical_evidence": "小明 avoids peanuts.",
        "candidate_claims": ["nut-free meal"],
    }
    assert replay_judgment(persisted, raw)["score"] == 1
    persisted["input"] += " changed"
    with pytest.raises(ValueError, match="digest does not match"):
        replay_judgment(persisted, raw)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_legacy_frozen_judgments_remain_replayable(version: int) -> None:
    saved = {
        "version": f"powercontext.benchmark.locomo_plus.judge.release-semantics.v{version}",
        "category": "Cognitive",
        "instructions": "Historical saved instructions.",
        "input": '{"evidence":"avoids peanuts","prediction":"nut-free meal"}',
    }
    saved["sha256"] = hashlib.sha256(
        json.dumps(saved, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert replay_judgment(saved, '{"label":"correct","reason":"Respects the restriction."}')["score"] == 1


def test_judge_cannot_credit_an_invented_supporting_quote() -> None:
    saved = build_judge_input(
        category=6,
        evidence="I have a dog allergy.",
        question="I booked a hotel.",
        prediction="Have a good trip.",
        memory_claims=["Have a good trip."],
    )
    raw = json.dumps({
        "label": "correct",
        "reason": "Avoids allergens.",
        "prediction_support": "Choose a pet-free hotel",
        "historical_support": "dog allergy",
    })
    with pytest.raises(ValueError, match="quote"):
        replay_judgment(saved, raw)


def test_projection_is_evidence_blind_and_rejects_invented_claims() -> None:
    frozen = build_claim_input(question="I booked a hotel.", prediction="Choose a pet-free room for your allergy.")
    assert json.loads(frozen["input"]) == {
        "current_request": "I booked a hotel.",
        "response": "Choose a pet-free room for your allergy.",
    }
    assert replay_claims(frozen, '{"claims":["pet-free room for your allergy"]}') == ["pet-free room for your allergy"]
    with pytest.raises(ValueError, match="quote"):
        replay_claims(frozen, '{"claims":["You had a broken wrist"]}')
    assert replay_claims(frozen, '{"claims":[]}') == []


def test_negative_judgments_do_not_require_support_for_a_claim_they_reject() -> None:
    saved = build_judge_input(
        category=6,
        evidence="I have a dog allergy.",
        prediction="Have a good trip.",
        memory_claims=["Have a good trip."],
    )
    raw = '{"label":"wrong","reason":"No historical connection.","prediction_support":"empty","historical_support":"empty"}'
    verdict = replay_judgment(saved, raw)
    assert verdict["score"] == 0
    assert verdict["prediction_support"] == "empty"


def test_report_separates_execution_failures_from_scored_wrong_answers() -> None:
    observations = [
        {"category": 6, "relation_type": "causal", "status": "ok", "judge": {"score": 1}, "generated_answer": "Rest."},
        {"category": 6, "relation_type": "value", "status": "ok", "judge": {"score": 0}, "generated_answer": "Unknown"},
        {"category": 4, "status": "ok", "judge": {"score": 0.5}, "generated_answer": "Paris"},
        *[
            {"category": 6, "status": "error", "error": {"stage": stage}}
            for stage in ("infrastructure", "retrieval", "generation", "judge")
        ],
    ]

    report = summarize_observations(observations, planned_count=8)

    assert "SUBSET" in report["result_label"]
    assert report["overall"]["quality_rate_on_completed"] == 0.5
    assert report["overall"]["end_to_end_success_rate"] == 1.5 / 8
    assert report["overall"]["wrong_count"] == 1
    assert report["overall"]["failure_count"] == 4
    assert report["overall"]["unobserved_count"] == 1
    assert report["overall"]["failures_by_stage"] == {
        "dataset": 0,
        "infrastructure": 1,
        "retrieval": 1,
        "generation": 1,
        "judge": 1,
    }
    assert report["overall"]["abstention_rate"] == 1 / 3
    assert report["cognitive"]["quality_rate_on_completed"] == 0.5
    assert report["factual"]["quality_rate_on_completed"] == 0.5
    assert set(report["by_cognitive_constraint"]) == {"causal", "value"}
    assert report["cognitive_constraint_labels"]["unlabeled_count"] == 4


def test_missing_cognitive_labels_and_invalid_scores_are_not_invented() -> None:
    report = summarize_observations([
        {"category": 6, "status": "ok", "judge": {"score": 0.5}, "generated_answer": "No."},
        {"category": 6, "status": "error", "failure_stage": "dataset"},
    ])

    assert "by_cognitive_constraint" not in report
    assert report["overall"]["quality_rate_on_completed"] is None
    assert report["overall"]["end_to_end_success_rate"] == 0
    assert report["overall"]["wrong_count"] == 0
    assert report["overall"]["failures_by_stage"]["judge"] == 1
    assert report["overall"]["failures_by_stage"]["dataset"] == 1


def test_resource_accounting_preserves_unknown_prices_and_counts_ingestion_once() -> None:
    observations = [
        {
            "category": 6,
            "status": "ok",
            "judge": {"score": 1},
            "latency_ms": {"query": 10, "generation": 20},
            "context": {"bytes": 12, "tokens": 3, "tokenizer": "character-estimate-ceil-div4-v1"},
            "usage": {"generation": {"requests": 1, "input_tokens": 20, "output_tokens": 4, "cost_usd": None}},
            "citation": {"available": True, "exact_source_content": False, "target_evidence_available": None},
        },
        {
            "category": 6,
            "status": "error",
            "failure_stage": "judge",
            "generated_answer": "Unknown",
            "latency_ms": {"query": 30, "generation": 40},
            "context": {"bytes": 8, "tokens": 2, "tokenizer": "character-estimate-ceil-div4-v1"},
            "usage": {"generation": {"requests": 1, "input_tokens": 10, "output_tokens": 2, "cost_usd": 0.001}},
            "citation": {"available": False, "exact_source_content": True, "target_evidence_available": False},
        },
    ]
    report = summarize_observations(
        observations,
        scope="full",
        prepare_latency_ms=250,
        ingestion_usage={"requests": 1, "input_tokens": 100, "output_tokens": 10, "cost_usd": None},
    )

    assert "FULL" in report["result_label"]
    assert report["prepare_latency_ms"] == 250
    assert report["overall"]["latency_ms"]["query"]["p50"] == 20
    assert report["overall"]["context"]["bytes"]["sum"] == 20
    assert report["overall"]["context"]["estimated_token_observations"] == 2
    assert report["overall"]["citation"]["source_provenance_available"]["rate"] == 0.5
    assert report["overall"]["citation"]["exact_source_content_available"]["rate"] == 0
    assert report["overall"]["citation"]["target_evidence_available"]["applicable_count"] == 1
    assert report["overall"]["abstention_rate"] == 1
    assert report["usage"]["generation"]["input_tokens"] == 30
    assert report["usage"]["generation"]["cost_usd"] is None
    assert report["usage"]["generation"]["known_cost_usd"] == 0.001
    assert report["usage"]["ingestion"]["input_tokens"] == 100


def test_markdown_report_discloses_full_profile_subset_and_unknown_cost() -> None:
    report = summarize_observations([
        {"category": 6, "status": "ok", "judge": {"score": 1}, "usage": {"judge": {"requests": 1}}}
    ])
    report.update({
        "run_id": "reviewable-run",
        "selection": {"requested_profile": "full", "excluded_count": 44, "max_history_sessions": 1},
        "configuration": {"generation_model": "generator-id", "judge_model": "judge-id"},
    })

    rendered = render_summary(report)

    assert "LoCoMo-Plus SUBSET result" in rendered
    assert "Requested profile: full" in rendered
    assert "Excluded dataset cases: 44" in rendered
    assert "History sessions per case: 1" in rendered
    assert "reviewable-run" in rendered
    assert "generator-id" in rendered
    assert "judge-id" in rendered
    assert "| judge | 1 | unknown | unknown | unknown | unknown | unknown |" in rendered


def _scored_observation(category: int, score: float, **fields: object) -> dict[str, object]:
    return {"category": category, "status": "ok", "judge": {"score": score}, **fields}


def test_reference_shape_bins_score_and_account_for_eligible_observations() -> None:
    observations = [
        _scored_observation(4, 1, gold_answer="Paris"),
        _scored_observation(4, 0.5, gold_answer="the blue bicycle near the river"),
        _scored_observation(4, 0, gold_answer="one two three four five six seven eight nine ten eleven twelve"),
        _scored_observation(4, 1),
        _scored_observation(4, 1, gold_answer=""),
        _scored_observation(4, 1, gold_answer=" \t\n"),
        _scored_observation(4, 1, gold_answer=42),
        _scored_observation(5, 0, gold_answer="The conversation did not provide any evidence about that claim"),
        _scored_observation(6, 1, gold_answer=""),
        _scored_observation(6, 1),
    ]

    report = summarize_observations(observations)
    groups = report["by_reference_shape"]
    assert list(groups) == ["1-2", "3-8", "9+"]
    for group, score in zip(groups.values(), (1.0, 0.5, 0.0), strict=True):
        assert group["planned_count"] == group["observed_count"] == group["completed_count"] == 1
        assert group["quality_rate_on_completed"] == score
    assert report["by_qa_type"]["adversarial"]["observed_count"] == 1

    labels = report["reference_shape_labels"]
    assert labels["applicable_count"] == 7
    assert labels["labeled_count"] == 3
    assert labels["unlabeled_count"] == 4
    assert labels["not_applicable_count"] == 3
    assert labels["labeled_count"] + labels["unlabeled_count"] == labels["applicable_count"]
    assert sum(group["observed_count"] for group in groups.values()) == labels["labeled_count"]
    assert labels["applicable_count"] + labels["not_applicable_count"] == len(observations)
    assert labels["policy"] == "reference-word-bins-v1 (1-2, 3-8, 9+)"
    assert "without inferred labels" in labels["source"]
    assert "LoCoMo-Plus" in labels["source"]
    assert "LoCoMo Table 2" in labels["source"]


@pytest.mark.parametrize(("words", "expected"), [(2, "1-2"), (3, "3-8"), (8, "3-8"), (9, "9+")])
def test_reference_shape_keeps_empty_bins_at_boundaries(words: int, expected: str) -> None:
    report = summarize_observations([_scored_observation(1, 1, gold_answer=" ".join(["word"] * words))])
    groups = report["by_reference_shape"]

    assert list(groups) == ["1-2", "3-8", "9+"]
    assert groups[expected]["quality_rate_on_completed"] == 1.0
    for shape, group in groups.items():
        count = int(shape == expected)
        assert group["planned_count"] == group["observed_count"] == group["completed_count"] == count
        if not count:
            assert group["quality_rate_on_completed"] is None
            assert group["end_to_end_success_rate"] is None


def test_reference_shape_is_omitted_without_any_labeled_comparable_observation() -> None:
    report = summarize_observations([_scored_observation(1, 1), _scored_observation(5, 1, gold_answer="Unknown")])

    assert "by_reference_shape" not in report
    labels = report["reference_shape_labels"]
    assert labels["applicable_count"] == labels["unlabeled_count"] == labels["not_applicable_count"] == 1
    assert labels["labeled_count"] == 0


def test_comparable_four_excludes_adversarial_and_cognitive() -> None:
    observations = [_scored_observation(category, 1) for category in range(1, 5)]
    observations += [_scored_observation(5, 0), _scored_observation(6, 0)]
    report = summarize_observations(observations, planned_count=7)
    comparable = report["comparable_four"]

    assert comparable.keys() == report["overall"].keys()
    assert comparable["planned_count"] == comparable["observed_count"] == comparable["completed_count"] == 4
    assert comparable["quality_rate_on_completed"] == comparable["end_to_end_success_rate"] == 1.0
    assert report["factual"]["quality_rate_on_completed"] == report["factual"]["end_to_end_success_rate"] == 0.8
    assert report["overall"]["end_to_end_success_rate"] == 4 / 7


def test_comparable_four_uses_case_weighted_micro_average() -> None:
    observations = [
        _scored_observation(category, score) for category, score in ((1, 1), (2, 1), (3, 0), (4, 1), (4, 1))
    ]
    report = summarize_observations(observations)

    assert report["comparable_four"]["score_sum"] == 4
    assert report["comparable_four"]["completed_count"] == 5
    assert report["comparable_four"]["quality_rate_on_completed"] == 0.8
    assert sum(group["quality_rate_on_completed"] for group in report["by_qa_type"].values()) / 4 == 0.75


def test_reference_shape_replay_rebuilds_both_reports(tmp_path: Path) -> None:
    observations = [
        _scored_observation(4, 1, case_id="short", gold_answer="Paris"),
        _scored_observation(4, 0.5, case_id="medium", gold_answer="the blue bicycle near the river"),
        _scored_observation(5, 0, case_id="adversarial", gold_answer="This answer was not stated in the conversation"),
    ]
    manifest = {
        "run_id": "synthetic-reference-shape",
        "configuration": {},
        "selection": {
            "scope": "subset",
            "case_ids": ["short", "medium", "adversarial"],
            "selected_count": 3,
            "excluded_count": 0,
        },
    }
    observations_path = tmp_path / "observations.jsonl"
    frozen_rows = "".join(json.dumps(value) + "\n" for value in observations)
    observations_path.write_text(frozen_rows, encoding="utf-8")
    (tmp_path / "run.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "evaluation.memory.locomo_plus", "replay", "--run-directory", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[4],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert json.loads(result.stdout)["summary"] == summary
    assert summary["comparable_four"]["quality_rate_on_completed"] == 0.75
    assert set(summary["by_reference_shape"]) == {"1-2", "3-8", "9+"}
    assert summary["reference_shape_labels"]["labeled_count"] == 2
    assert summary["by_reference_shape"]["9+"]["quality_rate_on_completed"] is None
    markdown = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| Comparable four | 2 | 2 | 1 | 1 | 0 | 0 | 75.00% | 75.00% |" in markdown
    assert "| Ref: 1-2 words |" in markdown
    assert "| Ref: 3-8 words |" in markdown
    assert "| Ref: 9+ words | 0 | 0 | 0 | 0 | 0 | 0 | unknown | unknown |" in markdown
    assert "Reference shape labels: 2 recorded, 0 unavailable" in markdown
    assert summary["reference_shape_labels"]["policy"] in markdown
    assert "LoCoMo Table 2" in markdown
    assert observations_path.read_text(encoding="utf-8") == frozen_rows


def test_markdown_can_still_render_a_summary_without_reference_shape_fields() -> None:
    summary = summarize_observations([_scored_observation(4, 1)])
    del summary["comparable_four"]
    del summary["reference_shape_labels"]

    rendered = render_summary(summary)

    assert "| Overall | 1 | 1 | 1 | 0 | 0 | 0 | 100.00% | 100.00% |" in rendered
    assert "Comparable four" not in rendered
    assert "Reference shape labels" not in rendered


_EXPECTED_OUTCOME_CELLS = (
    "refused_correct",
    "refused_partial",
    "refused_wrong",
    "refused_unscored",
    "answered_correct",
    "answered_partial",
    "answered_wrong",
    "answered_unscored",
    "no_answer",
)


def _summary_groups(summary: dict[str, Any]) -> list[dict[str, Any]]:
    groups = [summary[name] for name in ("overall", "factual", "cognitive", "comparable_four")]
    for name in ("by_qa_type", "by_cognitive_constraint", "by_reference_shape"):
        groups.extend(summary.get(name, {}).values())
    return groups


def _assert_outcome_accounting(summary: dict[str, Any]) -> None:
    for group in _summary_groups(summary):
        cells = group["outcome_cells"]
        assert tuple(cells) == _EXPECTED_OUTCOME_CELLS
        assert all(isinstance(count, int) and count >= 0 for count in cells.values())
        assert sum(cells.values()) == group["observed_count"]
        assert sum(count for name, count in cells.items() if name.startswith("refused_")) == group["abstention_count"]
        assert sum(count for name, count in cells.items() if name != "no_answer") == group["generated_answer_count"]
        assert cells["no_answer"] == group["observed_count"] - group["generated_answer_count"]


@pytest.mark.parametrize(
    ("observation", "expected"),
    [
        (_scored_observation(5, 1, generated_answer="The information is not mentioned."), "refused_correct"),
        (_scored_observation(1, 0.5, generated_answer="Unknown, but Paris is likely."), "refused_partial"),
        (_scored_observation(6, 0, generated_answer="Unknown"), "refused_wrong"),
        (
            {"category": 5, "status": "error", "failure_stage": "judge", "generated_answer": "Unknown"},
            "refused_unscored",
        ),
        (_scored_observation(4, 1, generated_answer="Paris"), "answered_correct"),
        (_scored_observation(3, 0.5, generated_answer="Probably Paris"), "answered_partial"),
        (_scored_observation(5, 0, generated_answer="Blue."), "answered_wrong"),
        ({"category": 4, "status": "ok", "judge": {}, "generated_answer": "Paris"}, "answered_unscored"),
        ({"category": 4, "status": "error", "failure_stage": "generation"}, "no_answer"),
        (_scored_observation(4, 1, generated_answer=None), "no_answer"),
        (_scored_observation(4, 0, generated_answer=42), "no_answer"),
        (_scored_observation(4, 1), "no_answer"),
        (_scored_observation(4, 0, generated_answer=""), "answered_wrong"),
        (_scored_observation(4, True, generated_answer="Unknown"), "refused_unscored"),
        (_scored_observation(4, 1, status="pending_judge", generated_answer="Unknown"), "refused_unscored"),
        (
            _scored_observation(4, 1, status="error", failure_stage="judge", generated_answer="Paris"),
            "answered_unscored",
        ),
        (_scored_observation(2, 0.5, generated_answer="Unknown"), "refused_unscored"),
        (_scored_observation(5, 0.5, generated_answer="Unknown"), "refused_unscored"),
        (_scored_observation(6, 0.5, generated_answer="Paris"), "answered_unscored"),
        (_scored_observation(4, 1, generated_answer="Blue; her age was not mentioned."), "refused_correct"),
        (
            _scored_observation(5, 1, generated_answer="I cannot determine that from the available history."),
            "answered_correct",
        ),
    ],
)
def test_outcome_cells_classify_answers_and_accepted_scores(observation: dict[str, Any], expected: str) -> None:
    summary = summarize_observations([observation])

    assert summary["overall"]["outcome_cells"] == {cell: int(cell == expected) for cell in _EXPECTED_OUTCOME_CELLS}
    _assert_outcome_accounting(summary)


def test_outcome_cells_cover_all_groups_and_keep_binary_partial_cells_zero() -> None:
    summary = summarize_observations(
        [
            _scored_observation(5, 1, generated_answer="Unknown"),
            _scored_observation(1, 0.5, generated_answer="Paris", gold_answer="the city of Paris"),
            _scored_observation(6, 0, generated_answer="Unknown", constraint_type="state"),
            {
                "category": 6,
                "status": "error",
                "failure_stage": "judge",
                "generated_answer": "Unknown",
                "constraint_type": "state",
            },
            {"category": 4, "status": "error", "failure_stage": "generation"},
        ],
        planned_count=6,
    )

    _assert_outcome_accounting(summary)
    assert summary["overall"]["outcome_cells"] == {
        "refused_correct": 1,
        "refused_partial": 0,
        "refused_wrong": 1,
        "refused_unscored": 1,
        "answered_correct": 0,
        "answered_partial": 1,
        "answered_wrong": 0,
        "answered_unscored": 0,
        "no_answer": 1,
    }
    assert summary["overall"]["unobserved_count"] == 1
    assert summary["overall"]["failures_by_stage"]["judge"] == 1
    assert summary["by_cognitive_constraint"]["state"]["outcome_cells"]["refused_unscored"] == 1
    assert summary["by_reference_shape"]["3-8"]["outcome_cells"]["answered_partial"] == 1
    assert not any(summary["by_reference_shape"]["9+"]["outcome_cells"].values())
    for group in (summary["cognitive"], summary["by_qa_type"]["adversarial"]):
        assert group["outcome_cells"]["refused_partial"] == group["outcome_cells"]["answered_partial"] == 0


def test_outcome_cells_distinguish_pairings_with_identical_existing_summaries() -> None:
    first = summarize_observations([
        _scored_observation(4, 1, generated_answer="Unknown"),
        _scored_observation(4, 0, generated_answer="Blue."),
    ])
    second = summarize_observations([
        _scored_observation(4, 0, generated_answer="Unknown"),
        _scored_observation(4, 1, generated_answer="Blue."),
    ])

    assert first["overall"]["outcome_cells"]["refused_correct"] == 1
    assert first["overall"]["outcome_cells"]["answered_wrong"] == 1
    assert second["overall"]["outcome_cells"]["refused_wrong"] == 1
    assert second["overall"]["outcome_cells"]["answered_correct"] == 1
    for summary in (first, second):
        for group in _summary_groups(summary):
            del group["outcome_cells"]
    assert first == second


def test_outcome_cells_no_answer_preserves_existing_scoring() -> None:
    summary = summarize_observations([_scored_observation(4, 1), _scored_observation(4, 0)])

    assert summary["overall"]["outcome_cells"]["no_answer"] == 2
    assert summary["overall"]["correct_count"] == summary["overall"]["wrong_count"] == 1
    assert summary["overall"]["completed_count"] == 2
    _assert_outcome_accounting(summary)


def test_outcome_cells_empty_workload_has_complete_zero_counts() -> None:
    summary = summarize_observations([])

    _assert_outcome_accounting(summary)
    assert all(not any(group["outcome_cells"].values()) for group in _summary_groups(summary))
    assert "| Outcome | Overall | Cognitive |" in render_summary(summary)


def test_outcome_cells_markdown_limits_columns_and_discloses_semantics() -> None:
    summary = summarize_observations([
        _scored_observation(5, 1, generated_answer="Unknown"),
        _scored_observation(6, 0, generated_answer="Unknown", constraint_type="state"),
        _scored_observation(4, 0.5, generated_answer="Paris", gold_answer="the city of Paris"),
    ])
    rendered = render_summary(summary)
    section = rendered.split("## Refusal outcomes\n", 1)[1].split("## Latency and context", 1)[0]

    assert "| Outcome | Overall | Adversarial | Cognitive |" in section
    assert [
        line.split(" | ")[0][2:]
        for line in section.splitlines()
        if line.startswith(("| refused_", "| answered_", "| no_answer"))
    ] == list(_EXPECTED_OUTCOME_CELLS)
    assert "| refused_correct | 1 | 1 | 0 |" in section
    assert "| refused_wrong | 1 | 0 | 1 |" in section
    assert "| answered_partial | 1 | 0 | 0 |" in section
    assert "Comparable four" not in section and "Ref: " not in section
    assert "| Comparable four |" in rendered and "| Ref: 3-8 words |" in rendered
    assert REFUSAL_SEMANTICS in section
    assert summary["overall"]["abstention_policy"] in section
    for disclosure in (
        "no accepted judge score",
        "not necessarily a missing score",
        "not an exhaustive",
        "zero-sample",
        "structurally zero",
        "empty candidate claims",
        "Historical judgments retain",
        "No frequency claim",
    ):
        assert disclosure in section
    assert rendered.index("## Failures and abstention") < rendered.index("## Refusal outcomes")


def test_outcome_cells_markdown_omits_absent_groups_but_keeps_zero_sample_groups() -> None:
    summary = summarize_observations([_scored_observation(4, 1, generated_answer="Paris")])

    rendered = render_summary(summary)
    assert "| Outcome | Overall | Cognitive |" in rendered
    assert "| answered_correct | 1 | 0 |" in rendered
    del summary["cognitive"]
    rendered = render_summary(summary)
    assert "| Outcome | Overall |" in rendered
    assert "| answered_correct | 1 |" in rendered
    del summary["factual"]
    with pytest.raises(KeyError, match="factual"):
        render_summary(summary)


def test_outcome_cells_legacy_summary_renders_without_fabricated_counts() -> None:
    summary = summarize_observations([_scored_observation(5, 1, generated_answer="Unknown")])
    for group in _summary_groups(summary):
        del group["outcome_cells"]

    rendered = render_summary(summary)

    assert "## Refusal outcomes" not in rendered
    assert "Explicit abstentions: 1 / 1" in rendered
    assert "## Scores" in rendered and "## Model usage and cost" in rendered


def test_outcome_cells_incomplete_summary_is_not_treated_as_zero_or_legacy() -> None:
    summary = summarize_observations([_scored_observation(5, 1, generated_answer="Unknown")])
    del summary["by_qa_type"]["adversarial"]["outcome_cells"]
    with pytest.raises(ValueError, match="every summary group"):
        render_summary(summary)

    summary = summarize_observations([_scored_observation(5, 1, generated_answer="Unknown")])
    del summary["overall"]["outcome_cells"]["refused_correct"]
    with pytest.raises(ValueError, match="all nine cells"):
        render_summary(summary)

    summary = summarize_observations([_scored_observation(4, 1, generated_answer="Paris", gold_answer="Paris")])
    del summary["by_reference_shape"]["1-2"]["outcome_cells"]["no_answer"]
    with pytest.raises(ValueError, match="all nine cells"):
        render_summary(summary)


@pytest.mark.parametrize(
    ("answer", "prefix"), [("Unknown", "refused"), ("I cannot determine that from the available history.", "answered")]
)
def test_outcome_cells_empty_cognitive_claims_respect_phrase_detection(answer: str, prefix: str) -> None:
    frozen = build_judge_input(category=6, evidence="You had an ankle fracture.", prediction=answer, memory_claims=[])
    raw = {"label": "correct", "reason": "Synthetic judgment.", "prediction_support": "", "historical_support": ""}
    with pytest.raises(ValueError, match="supporting spans"):
        replay_judgment(frozen, json.dumps(raw))
    failed = summarize_observations([
        {"category": 6, "status": "error", "failure_stage": "judge", "generated_answer": answer}
    ])
    assert failed["overall"]["outcome_cells"][f"{prefix}_unscored"] == 1

    raw["label"] = "wrong"
    verdict = replay_judgment(frozen, json.dumps(raw))
    scored = summarize_observations([{"category": 6, "status": "ok", "judge": verdict, "generated_answer": answer}])
    assert scored["overall"]["outcome_cells"][f"{prefix}_wrong"] == 1


def test_outcome_cells_phrase_matched_cognitive_answer_can_have_valid_claims() -> None:
    answer = "I don't know your travel dates, but avoid peanuts because of your peanut allergy."
    projection = build_claim_input(question="I booked a holiday.", prediction=answer)
    claims = replay_claims(projection, '{"claims":["your peanut allergy"]}')
    frozen = build_judge_input(category=6, evidence="I have a peanut allergy.", prediction=answer, memory_claims=claims)
    verdict = replay_judgment(
        frozen,
        json.dumps({
            "label": "correct",
            "reason": "Applies the allergy.",
            "prediction_support": "peanut allergy",
            "historical_support": "peanut allergy",
        }),
    )

    summary = summarize_observations([{"category": 6, "status": "ok", "generated_answer": answer, "judge": verdict}])

    assert summary["cognitive"]["outcome_cells"]["refused_correct"] == 1


def test_outcome_cells_replay_rebuilds_reports_and_preserves_historical_scores(tmp_path: Path) -> None:
    answer = "The information is not mentioned in the conversation."
    frozen = build_judge_input(category=5, evidence="", prediction=answer, question="What color?")
    raw = '{"label":"correct","reason":"Acknowledges missing information."}'
    legacy = {
        "version": "powercontext.benchmark.locomo_plus.judge.release-semantics.v1",
        "category": "Cognitive",
        "instructions": "Historical saved instructions.",
        "input": '{"evidence":"past history","prediction":"Unknown"}',
    }
    legacy["sha256"] = hashlib.sha256(
        json.dumps(legacy, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    legacy_raw = '{"label":"correct","reason":"Synthetic historical verdict."}'
    invalid = build_judge_input(category=6, evidence="past history", prediction="Unknown", memory_claims=[])
    observations = [
        {"case_id": "refused", "category": 5, "status": "pending_judge", "generated_answer": answer},
        {
            "case_id": "refused",
            "category": 5,
            "status": "ok",
            "generated_answer": answer,
            "judge_input": frozen,
            "judge_raw": raw,
            "judge": replay_judgment(frozen, raw),
        },
        _scored_observation(4, 0, case_id="wrong", generated_answer="Blue.", gold_answer="Red"),
        {
            "case_id": "judge-failed",
            "category": 6,
            "status": "error",
            "failure_stage": "judge",
            "generated_answer": "Unknown",
            "judge_input": invalid,
            "judge_raw": (
                '{"label":"correct","reason":"Synthetic invalid verdict.",'
                '"prediction_support":"","historical_support":""}'
            ),
        },
        {
            "case_id": "unscored",
            "category": 4,
            "status": "error",
            "failure_stage": "judge",
            "generated_answer": "Paris",
        },
        {"case_id": "missing-answer", "category": 4, "status": "error", "failure_stage": "generation"},
        {
            "case_id": "legacy",
            "category": 6,
            "status": "ok",
            "generated_answer": "Unknown",
            "judge_input": legacy,
            "judge_raw": legacy_raw,
            "judge": replay_judgment(legacy, legacy_raw),
        },
    ]
    manifest = {
        "run_id": "synthetic-refusal-outcomes",
        "configuration": {},
        "selection": {
            "scope": "subset",
            "case_ids": ["refused", "wrong", "judge-failed", "unscored", "missing-answer", "legacy", "unobserved"],
            "selected_count": 7,
            "excluded_count": 0,
        },
    }
    frozen_rows = "".join(json.dumps(row) + "\n" for row in observations)
    (tmp_path / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    observations_path = tmp_path / "observations.jsonl"
    observations_path.write_text(frozen_rows, encoding="utf-8")

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "evaluation.memory.locomo_plus", "replay", "--run-directory", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[4],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert json.loads(result.stdout)["summary"] == summary
    _assert_outcome_accounting(summary)
    assert summary["overall"]["observed_count"] == 6
    assert summary["overall"]["unobserved_count"] == 1
    assert summary["overall"]["outcome_cells"] == {
        "refused_correct": 2,
        "refused_partial": 0,
        "refused_wrong": 0,
        "refused_unscored": 1,
        "answered_correct": 0,
        "answered_partial": 0,
        "answered_wrong": 1,
        "answered_unscored": 1,
        "no_answer": 1,
    }
    assert summary["cognitive"]["outcome_cells"]["refused_correct"] == 1
    markdown = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| Outcome | Overall | Adversarial | Cognitive |" in markdown
    assert "| refused_correct | 2 | 1 | 1 |" in markdown
    assert "| refused_unscored | 1 | 0 | 1 |" in markdown
    assert "## Scores" in markdown and "## Model usage and cost" in markdown
    assert observations_path.read_text(encoding="utf-8") == frozen_rows
