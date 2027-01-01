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

"""Offline protocol, transport and scoring checks for Work evidence."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from evaluation.memory.write_gate.jev import JEV_ENDPOINT, JEV_MODEL
from evaluation.work.evidence_assessment.assessment import Candidate, Check
from evaluation.work.evidence_assessment.backends import LLM_ENDPOINT, JevBackend, LLMJudgeBackend
from evaluation.work.evidence_assessment.cli import main
from evaluation.work.evidence_assessment.dataset import (
    DATA,
    AssessmentVerdict,
    Case,
    CaseCategory,
    ClaimKind,
    Dataset,
    load_dataset,
    validate_split_pair,
)
from evaluation.work.evidence_assessment.deterministic import assess_deterministic
from evaluation.work.evidence_assessment.report import render_markdown_report
from evaluation.work.evidence_assessment.runner import run_evaluation

CALIBRATION = DATA / "calibration.json"
HELD_OUT = DATA / "held_out.json"
KEY = SecretStr("offline-only-key")
MODELS = (Candidate.JEV, Candidate.LLM)
Handler = Callable[[httpx.Request], httpx.Response]


def test_manifests_have_independent_bilingual_labels() -> None:
    train, test = load_dataset(CALIBRATION)[0], load_dataset(HELD_OUT)[0]
    validate_split_pair(train, test)
    for dataset, count in ((train, 4), (test, 6)):
        assert Counter((case.language, case.category) for case in dataset.cases) == {
            (language, category): count for language in ("en", "zh") for category in CaseCategory
        }
        for category in CaseCategory:
            assert {case.claim_kind for case in dataset.cases if case.category == category} == set(ClaimKind)
    cases = train.cases + test.cases
    assert len(cases) == len({case.case_id for case in cases}) == len({case.group_id for case in cases}) == 120
    assert len({case.content_digest for case in cases}) == 120


@pytest.mark.parametrize("field", ["case_id", "group_id", "content_digest", "category"])
def test_manifest_rejects_leakage_even_after_renaming_and_reordering(field: str) -> None:
    train, test = load_dataset(CALIBRATION)[0], load_dataset(HELD_OUT)[0]
    value = train.model_dump(mode="json")
    cases = value["cases"]
    if field == "content_digest":
        source = next(case for case in test.cases if len(case.evidence) == 2)
        cases[0]["claim"] = source.claim
        cases[0]["evidence"] = [
            {"ref": f"source:content:renamed-{i}", "text": item.text}
            for i, item in enumerate(reversed(source.evidence))
        ]
    elif field == "category":
        value["cases"] = cases[4:]
    else:
        cases[0][field] = getattr(test.cases[0], field)
    with pytest.raises(ValueError, match=field):
        validate_split_pair(Dataset.model_validate_json(json.dumps(value)), test)


@pytest.mark.parametrize(
    "change",
    [
        {"basis": "declared"},
        {"asserts_pass": "false"},
        {"unknown": 1},
        {"expectation": "flag_unsupported"},
        {"expected_verdict": "unknown"},
    ],
)
def test_invalid_claim_shapes_and_labels_fail_before_inference(change: dict[str, object]) -> None:
    case = load_dataset(CALIBRATION)[0].cases[1].model_dump(mode="json")
    with pytest.raises(ValidationError):
        Case.model_validate_json(json.dumps({**case, **change}))


def test_structural_checks_preserve_scoped_claims_and_do_not_guess_prose() -> None:
    observed: set[Check] = set()
    for path in (CALIBRATION, HELD_OUT):
        for case in load_dataset(path)[0].cases:
            row = assess_deterministic(case)
            observed.update(row.deterministic_checks)
            assert row.basis == case.basis
            assert row.claim_id == case.case_id
            assert row.usage.requests == 0
            assert row.used_fallback is False
            if case.category in (CaseCategory.MISSING_EVIDENCE, CaseCategory.WRONG_REVISION):
                assert row.advisory_flag and row.verdict == AssessmentVerdict.UNKNOWN
                assert row.coverage == "unadjudicated"
                if case.category == CaseCategory.WRONG_REVISION:
                    assert set(row.deterministic_checks) <= {Check.REVISION, Check.ATTEMPT}
                else:
                    assert set(row.deterministic_checks) <= {Check.MISSING, Check.TRUNCATED}
            elif case.category == CaseCategory.CONTRADICTED and any(
                item.exit_code or item.check_status for item in case.evidence
            ):
                assert row.advisory_flag and row.verdict == AssessmentVerdict.CONTRADICTS
            elif case.category == CaseCategory.PARTLY_TESTED and any(item.check_status for item in case.evidence):
                assert row.advisory_flag and row.verdict == AssessmentVerdict.INSUFFICIENT_TO_JUDGE
            else:
                assert not row.advisory_flag and row.verdict == AssessmentVerdict.SUPPORTS
                assert row.deterministic_checks == (Check.CLEAR,)
    assert observed == set(Check)


def _run(tmp_path: Path, candidate: Candidate, handler: Handler, **options: Any) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            backend = (
                JevBackend(client, KEY) if candidate == Candidate.JEV else LLMJudgeBackend(client, KEY, "test/judge")
            )
            return await run_evaluation(
                CALIBRATION, HELD_OUT, backend=backend, checkpoint=tmp_path / "results.cases.jsonl", **options
            )

    return asyncio.run(scenario())


def _jev(choice: str, confidence: float | None = 0.8) -> httpx.Response:
    answer = {
        "type": "choice",
        "choice": choice,
        "probabilities": {k: (0.8 if k == choice else 0.1) for k in ("yes", "no", "abstain")},
        "confidence": confidence,
    }
    return httpx.Response(
        200, json={"answers": {"decision": answer}, "usage": {"input_tokens": 22, "output_tokens": 1, "cost": 0.001}}
    )


def _llm(verdict: str, **changes: Any) -> httpx.Response:
    code = {
        "supports": "direct",
        "contradicts": "conflict",
        "insufficient_to_judge": "partial",
        "does_not_address": "unrelated",
        "unknown": "uncertain",
    }[verdict]
    answer = {"verdict": verdict, "confidence": 0.9, "rationale_code": code, **changes}
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 62, "completion_tokens": 12, "cost": 0.002},
        },
    )


def _claim(request: httpx.Request) -> str:
    assert request.headers["Authorization"] == f"Bearer {KEY.get_secret_value()}"
    data = json.loads(request.content)
    if str(request.url) == JEV_ENDPOINT:
        assert data["model"] == JEV_MODEL
        state = json.loads(data["state"])
        assert set(state) == {"decision_kind", "subject", "evidence"}
        return state["subject"]
    assert str(request.url) == LLM_ENDPOINT and data["model"] == "test/judge"
    assert request.extensions["timeout"] == httpx.Timeout(30.0).as_dict()
    assert data["temperature"] == 0
    payload = json.loads(data["messages"][1]["content"])
    assert set(payload) == {"claim", "evidence"}
    return payload["claim"]


def _cases() -> dict[str, Case]:
    return {case.claim: case for path in (CALIBRATION, HELD_OUT) for case in load_dataset(path)[0].cases}


@pytest.mark.parametrize("candidate", MODELS)
def test_no_model_for_structural_gaps_and_no_raw_content_in_artifacts(tmp_path: Path, candidate: Candidate) -> None:
    cases = _cases()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        claim = _claim(request)
        case = cases[claim]
        calls.append(claim)
        body = request.content.decode()
        assert case.case_id not in body and case.expectation.value not in body
        assert "expected_verdict" not in body and "category" not in body
        if candidate == Candidate.LLM:
            return _llm(case.expected_verdict.value)
        if case.category == CaseCategory.ACCURATE:
            return _jev("yes")
        return _jev("no" if case.category == CaseCategory.CONTRADICTED else "abstain")

    result = _run(tmp_path, candidate, handler)
    assert calls == [case.claim for case in cases.values() if not assess_deterministic(case).advisory_flag]
    assert result["adoption_decision"] == "adopt_advisory"
    assert result["held_out"]["overall"]["contradiction_recall"] == 1
    assert result["held_out"]["overall"]["effective_missed_unsupported_rate"] == 0
    measured = result["held_out"]["overall"]
    assert measured["cost"]["requests"] == 36
    assert measured["cost"]["cost_usd"] == pytest.approx(0.036 if candidate == Candidate.JEV else 0.072)
    assert measured["cost"]["input_tokens"] == 36 * (22 if candidate == Candidate.JEV else 62)
    assert measured["cost"]["latency_p95_ms"] >= measured["cost"]["latency_p50_ms"] >= 0
    assert measured["confidence"]["mean_incorrect"] is None
    if candidate == Candidate.JEV:
        assert measured["confidence"]["brier_score"] == pytest.approx(0.02)
        assert measured["confidence"]["ece"] == pytest.approx(4.8 / 36)
        assert measured["adjudication_coverage"] < result["deterministic_baseline"]["overall"]["adjudication_coverage"]
    else:
        assert measured["confidence"]["probability_samples"] == 0
    checkpoint = (tmp_path / "results.cases.jsonl").read_text()
    assert len(checkpoint.splitlines()) == 120
    artifacts = json.dumps(result, ensure_ascii=False) + checkpoint + render_markdown_report(result)
    assert KEY.get_secret_value() not in artifacts
    for case in cases.values():
        assert case.claim not in artifacts
        assert all(item.text not in artifacts for item in case.evidence if item.text)


def test_jev_selects_grid_once_and_freezes_before_held_out(tmp_path: Path) -> None:
    cases = _cases()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        case = cases[_claim(request)]
        calls.append(case.case_id)
        if case.category == CaseCategory.ACCURATE:
            return _jev("no", 0.55)
        return _jev("abstain", 0.7 if case.case_id.startswith("c") else 0.65)

    first = _run(tmp_path / "first", Candidate.JEV, handler, calibration_only=True)
    assert len(calls) == len(set(calls)) == 24
    assert all(case_id.startswith("c") for case_id in calls)
    assert len(first["calibration_grid"]) == 8
    winner = "flag_on=no_or_abstain;threshold=0.7"
    assert first["selected_configuration"] == winner
    assert first["calibration"]["overall"]["flags"] == sum(
        row["advisory_flag"] for row in first["cases"]["calibration"]
    )
    saved = tmp_path / "measured.json"
    saved.write_text(json.dumps(first))
    with pytest.raises(ValueError, match="winner"):
        _run(
            tmp_path / "wrong",
            Candidate.JEV,
            handler,
            calibration_report=saved,
            configuration="flag_on=no_only;threshold=none",
        )
    assert len(calls) == 24
    final = _run(tmp_path / "second", Candidate.JEV, handler, calibration_report=saved, configuration=winner)
    assert len(calls) == len(set(calls)) == 60
    assert final["calibration_report_sha256"] == sha256(saved.read_bytes()).hexdigest()
    assert final["selected_configuration"] == winner
    assert final["held_out"]["overall"]["effective_missed_unsupported_rate"] == 0.4
    assert final["adoption_decision"] == "do_not_adopt"
    assert "effective_missed_unsupported_rate" in " ".join(final["decision_reasons"])


@pytest.mark.parametrize(
    "field",
    [
        "backend_model_id",
        "endpoint_sha256",
        "dataset_hashes",
        "evaluation_code_digest",
        "policy_version",
        "selected_configuration",
        "incomplete",
        "mismatched_claim",
    ],
)
def test_cache_rejects_stale_or_incomplete_measurements(tmp_path: Path, field: str) -> None:
    original = _run(tmp_path / "first", Candidate.LLM, lambda _: _llm("supports"), calibration_only=True)
    if field == "incomplete":
        original["cases"]["calibration"].pop()
    elif field == "mismatched_claim":
        original["cases"]["calibration"][0]["claim_id"] = "other"
    else:
        original[field] = "different"
    cache = tmp_path / "bad.json"
    cache.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="calibration"):
        _run(tmp_path, Candidate.LLM, lambda _: pytest.fail("unexpected inference"), calibration_report=cache)


@pytest.mark.parametrize("candidate", MODELS)
@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("timeout", "backend_timeout"),
        ("http", "backend_unavailable"),
        ("schema", "invalid_backend_output"),
        ("parse", "invalid_backend_output"),
    ],
)
def test_provider_errors_fail_open_preserve_basis_and_hide_bodies(
    tmp_path: Path, candidate: Candidate, mode: str, reason: str
) -> None:
    private = "sensitive-provider-body"

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout(private, request=request)
        if mode == "http":
            return httpx.Response(500, text=private)
        if mode == "schema":
            return _llm("supports", rationale_code=private) if candidate == Candidate.LLM else _jev("yes", 1.1)
        return httpx.Response(200, text=private)

    result = _run(tmp_path, candidate, handler)
    assert result["selected_configuration"] is None and "held_out" not in result
    assert result["adoption_decision"] == "not_assessed"
    overall = result["calibration"]["overall"]
    assert overall["fallback_by_reason"] == {reason: 24}
    assert overall["missed_unsupported_rate"] == 0
    assert overall["effective_missed_unsupported_rate"] == 0.4
    assert overall["cost"]["requests"] == 24
    if mode != "schema":
        assert overall["cost"]["cost_usd"] is None
    for case, row in zip(load_dataset(CALIBRATION)[0].cases, result["cases"]["calibration"], strict=True):
        assert row["basis"] == case.basis
        if row["model_version"]:
            assert row["verdict"] == "unknown" and row["coverage"] == "unadjudicated"
            assert row["used_fallback"] and not row["advisory_flag"]
    artifacts = json.dumps(result) + (tmp_path / "results.cases.jsonl").read_text()
    assert private not in artifacts and KEY.get_secret_value() not in artifacts


@pytest.mark.parametrize("candidate", MODELS)
@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "credential_rejected"), (402, "insufficient_credit"), (403, "credential_rejected"), (429, "rate_limited")],
)
def test_refusals_stop_model_calls_but_preserve_deterministic_flags(
    tmp_path: Path, candidate: Candidate, status: int, reason: str
) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text="do not retain")

    result = _run(tmp_path, candidate, handler)
    assert calls == 1 and "held_out" not in result
    assert result["calibration"]["overall"]["not_attempted"] == 23
    assert result["calibration"]["overall"]["fallback_by_reason"] == {reason: 1}
    cases = load_dataset(CALIBRATION)[0].cases
    for case, row in zip(cases[1:], result["cases"]["calibration"][1:], strict=True):
        expected = assess_deterministic(case)
        if expected.advisory_flag:
            assert row == expected.model_dump(mode="json")
        else:
            assert row["status"] == "not_attempted" and row["coverage"] == "unadjudicated"
            assert row["verdict"] == "unknown" and not row["advisory_flag"]
            assert row["usage"]["requests"] == 0
    assert result["selected_configuration"] is None
    assert result["adoption_decision"] == "not_assessed"
    assert "do not retain" not in json.dumps(result)


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("flag_all", "false_accusation_rate"),
        ("support_all", "missed_unsupported_rate"),
        ("partial", "partly_tested"),
        ("fallback", "effective_missed_unsupported_rate"),
    ],
)
def test_rejects_high_error_or_missing_lift(tmp_path: Path, scenario: str, reason: str) -> None:
    cases = _cases()

    def handler(request: httpx.Request) -> httpx.Response:
        case = cases[_claim(request)]
        if case.case_id.startswith("c"):
            return _llm(case.expected_verdict)
        if scenario == "flag_all":
            return _llm("contradicts")
        if scenario == "support_all" or (scenario == "partial" and case.category == CaseCategory.PARTLY_TESTED):
            return _llm("supports")
        if scenario == "fallback" and case.category != CaseCategory.ACCURATE:
            raise httpx.ReadTimeout("offline", request=request)
        return _llm(case.expected_verdict)

    result = _run(tmp_path, Candidate.LLM, handler)
    assert result["adoption_decision"] == "do_not_adopt"
    assert reason in " ".join(result["decision_reasons"])
    if scenario == "partial":
        assert result["held_out"]["overall"]["effective_missed_unsupported_rate"] == 0.1
    if scenario == "fallback":
        assert result["held_out"]["overall"]["missed_unsupported_rate"] == 0


def test_invalid_jev_decisions_keep_reported_usage(tmp_path: Path) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answers": {},
                "usage": {"input_tokens": 10, "output_tokens": 1, "cost": 0.001},
            },
        )

    result = _run(tmp_path, Candidate.JEV, handler, calibration_only=True)
    metrics = result["calibration"]["overall"]
    assert metrics["fallback_by_reason"] == {"invalid_backend_output": 24}
    cost = metrics["cost"]
    assert cost["requests"] == 24
    assert cost["input_tokens_known_subtotal"] == 240
    assert cost["output_tokens_known_subtotal"] == 24
    assert cost["cost_usd_known_subtotal"] == pytest.approx(0.024)
    for row in result["cases"]["calibration"]:
        if row["model_version"]:
            assert row["used_fallback"] and row["coverage"] == "unadjudicated"
            assert row["verdict"] == "unknown" and not row["advisory_flag"]


def test_jev_usage_ignores_invalid_fields_and_does_not_leak_between_attempts(tmp_path: Path) -> None:
    responses = iter((
        {"input_tokens": 7, "output_tokens": -1, "cost": float("inf")},
        {"input_tokens": False, "output_tokens": 5, "cost": -0.1},
        {"input_tokens": 3.5, "output_tokens": "7", "cost": 0.003},
    ))

    def handler(request: httpx.Request) -> httpx.Response:
        usage = next(responses, None)
        if usage is None:
            raise httpx.ReadTimeout("offline", request=request)
        return httpx.Response(200, content=json.dumps({"answers": {}, "usage": usage}))

    metrics = _run(tmp_path, Candidate.JEV, handler, calibration_only=True)["calibration"]["overall"]
    assert metrics["fallback_by_reason"] == {"invalid_backend_output": 3, "backend_timeout": 21}
    cost = metrics["cost"]
    assert cost["input_tokens_known_subtotal"] == 7
    assert cost["output_tokens_known_subtotal"] == 5
    assert cost["cost_usd_known_subtotal"] == 0.003
    assert cost["input_tokens"] is cost["output_tokens"] is cost["cost_usd"] is None


@pytest.mark.parametrize("answers", [1, 19, 20])
def test_minimum_calibration_answers_apply_to_fresh_and_reused_runs(tmp_path: Path, answers: int) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= answers:
            return _jev("abstain")
        raise httpx.ReadTimeout("offline", request=request)

    complete = answers >= 20
    report = _run(tmp_path / "first", Candidate.JEV, handler, calibration_only=complete)
    assert calls == 24 and "held_out" not in report
    saved = tmp_path / "calibration.json"
    saved.write_text(json.dumps(report))
    if complete:
        assert report["selected_configuration"] is not None
        reused = _run(tmp_path / "second", Candidate.JEV, lambda _: _jev("yes"), calibration_report=saved)
        assert reused["held_out"]["overall"]["cost"]["requests"] == 36
    else:
        assert report["selected_configuration"] is None and report["adoption_decision"] == "not_assessed"
        assert report["decision_reasons"] == ["incomplete calibration"]
        with pytest.raises(ValueError, match="incomplete calibration report"):
            _run(tmp_path / "second", Candidate.JEV, lambda _: pytest.fail("unexpected call"), calibration_report=saved)


@pytest.mark.parametrize(
    ("judged", "flags", "decision"),
    [
        (0, 0, "not_assessed"),
        (1, 0, "not_assessed"),
        (2, 1, "do_not_adopt"),
        (4, 0, "not_assessed"),  # 28/36 answered
        (5, 0, "adopt_advisory"),  # 29/36 answered
    ],
)
def test_judged_false_accusations_exclude_accurate_timeouts(
    tmp_path: Path, judged: int, flags: int, decision: str
) -> None:
    cases = _cases()
    accurate = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal accurate
        case = cases[_claim(request)]
        if case.case_id.startswith("h") and case.category == CaseCategory.ACCURATE:
            accurate += 1
            if accurate > judged:
                raise httpx.ReadTimeout("offline", request=request)
            if accurate <= flags:
                return _llm("contradicts")
        return _llm(case.expected_verdict)

    result = _run(tmp_path, Candidate.LLM, handler)
    metrics = result["held_out"]["overall"]
    assert metrics["fallback_by_reason"] == {"backend_timeout": 12 - judged}
    assert metrics["false_accusation_rate"] == flags / 12
    assert metrics["judged_false_accusation_denominator"] == judged
    assert metrics["judged_false_accusation"] == flags
    assert metrics["judged_false_accusation_rate"] == (flags / judged if judged else None)
    assert (metrics["judged_false_accusation_wilson_95"] is not None) == bool(judged)
    assert result["adoption_decision"] == decision
    if flags:
        assert result["decision_reasons"] == ["judged_false_accusation_rate 0.5 exceeds 0.15"]
        summary = render_markdown_report(result)
        assert "1/2 (50.0%)" in summary and "1/12 (8.3%)" in summary


def test_ten_held_out_answers_cannot_qualify_even_at_the_effective_miss_limit(tmp_path: Path) -> None:
    cases = _cases()
    remaining = Counter({
        CaseCategory.ACCURATE: 1,
        CaseCategory.TOO_BROAD: 7,
        CaseCategory.PARTLY_TESTED: 1,
        CaseCategory.CONTRADICTED: 1,
    })

    def handler(request: httpx.Request) -> httpx.Response:
        case = cases[_claim(request)]
        if case.case_id.startswith("h"):
            if not remaining[case.category]:
                raise httpx.ReadTimeout("offline", request=request)
            remaining[case.category] -= 1
        return _llm(case.expected_verdict)

    result = _run(tmp_path, Candidate.LLM, handler)
    overall = result["held_out"]["overall"]
    assert overall["cost"]["requests"] == 36
    assert overall["fallback_by_reason"] == {"backend_timeout": 26}
    assert overall["missed_unsupported_rate"] == 0
    assert overall["effective_missed_unsupported_rate"] == 15 / 60
    assert result["adoption_decision"] == "not_assessed"
    assert result["decision_reasons"] == ["incomplete held-out evaluation"]


def test_flagged_jev_abstentions_count_only_in_effective_false_accusations(tmp_path: Path) -> None:
    cases = _cases()

    def handler(request: httpx.Request) -> httpx.Response:
        case = cases[_claim(request)]
        if case.category != CaseCategory.ACCURATE or case.case_id in {"h001", "h002"}:
            return _jev("abstain")
        return _jev("yes")

    result = _run(tmp_path, Candidate.JEV, handler)
    metrics = result["held_out"]["overall"]
    assert metrics["judged_false_accusation_denominator"] == 10
    assert metrics["judged_false_accusation_rate"] == 0
    assert metrics["false_accusation_rate"] == 2 / 12
    assert result["adoption_decision"] == "do_not_adopt"


def test_judge_rejects_conflicting_or_unbounded_answers_and_accounts_for_partial_usage(tmp_path: Path) -> None:
    errors = iter((
        _llm("supports", rationale_code="partial"),
        _llm("contradicts", confidence="0.8"),
        _llm("unknown", explanation="private text"),
        httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]}),
    ))

    def handler(_: httpx.Request) -> httpx.Response:
        return next(errors, _llm("supports"))

    result = _run(tmp_path, Candidate.LLM, handler, calibration_only=True)
    overall = result["calibration"]["overall"]
    assert overall["fallback_by_reason"] == {"invalid_backend_output": 4}
    assert overall["cost"]["cost_usd"] is None
    assert overall["cost"]["cost_usd_known_subtotal"] == pytest.approx(23 * 0.002)
    assert "private text" not in json.dumps(result)


@pytest.mark.parametrize("native", [False, True])
def test_cli_jev_endpoint_model_and_measurements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool) -> None:
    endpoint = "https://api.typesafe.ai/v1/systemone" if native else JEV_ENDPOINT
    model = "jev-1.13.0" if native else JEV_MODEL
    options = ["--jev-endpoint", endpoint, "--jev-model", model] if native else []
    responses = iter((_jev("yes"), httpx.Response(429)))

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == endpoint
        assert json.loads(request.content)["model"] == model
        assert request.headers["Authorization"] == f"Bearer {KEY.get_secret_value()}"
        return next(responses)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    monkeypatch.delenv("POWERCONTEXT_EVAL_JEV_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "unused" if native else KEY.get_secret_value())
    if native:
        monkeypatch.setenv("POWERCONTEXT_EVAL_JEV_API_KEY", KEY.get_secret_value())
    output = tmp_path / "jev.json"
    assert main(["--candidate", Candidate.JEV, *options, "--calibration-only", "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["backend_model_id"] == model
    assert report["endpoint_sha256"] == sha256(endpoint.encode()).hexdigest()
    row = report["cases"]["calibration"][0]
    assert row["model_version"] == model
    assert row["probabilities"]["yes"] == 0.8
    assert row["usage"]["cost_usd"] == 0.001
    assert report["calibration"]["overall"]["fallback_by_reason"] == {"rate_limited": 1}


@pytest.mark.parametrize(
    ("candidate", "options", "credential"),
    [
        (
            Candidate.JEV,
            ["--jev-endpoint", "https://api.typesafe.ai/v1/systemone", "--jev-model", "jev-1.13.0"],
            "POWERCONTEXT_EVAL_JEV_API_KEY",
        ),
        (
            Candidate.LLM,
            ["--llm-base-url", "https://judge.example/complete", "--llm-model", "test/judge"],
            "POWERCONTEXT_EVAL_LLM_API_KEY",
        ),
    ],
)
def test_cli_does_not_forward_openrouter_key_to_custom_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candidate: Candidate, options: list[str], credential: str
) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client)
    monkeypatch.delenv(credential, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY.get_secret_value())
    with pytest.raises(SystemExit, match="2"):
        main([
            "--candidate",
            candidate,
            *options,
            "--output",
            str(tmp_path / "report.json"),
        ])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("candidate", [Candidate.DETERMINISTIC, Candidate.LLM])
@pytest.mark.parametrize(("flag", "value"), [("--jev-endpoint", JEV_ENDPOINT), ("--jev-model", JEV_MODEL)])
def test_cli_rejects_explicit_jev_options_for_other_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], candidate: Candidate, flag: str, value: str
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(["--candidate", candidate, flag, value, "--output", str(tmp_path / "report.json")])
    assert "require deterministic_plus_jev" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_cli_offline_calibration_and_held_out(tmp_path: Path) -> None:
    calibration = tmp_path / "calibration.json"
    report = tmp_path / "baseline.json"
    markdown = tmp_path / "compare.md"
    args = ["--candidate", "deterministic", "--calibration", str(CALIBRATION), "--held-out", str(HELD_OUT)]
    assert main([*args, "--calibration-only", "--output", str(calibration)]) == 0
    first = json.loads(calibration.read_text())
    assert first["phase"] == "calibration_only" and "held_out" not in first
    assert first["adoption_decision"] == "not_assessed"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "evaluation.work.evidence_assessment",
            *args,
            "--calibration-report",
            str(calibration),
            "--output",
            str(report),
            "--markdown-output",
            str(markdown),
        ],
        check=True,
    )
    result = json.loads(report.read_text())
    assert result["phase"] == "held_out_evaluation"
    assert result["dataset_hashes"] == {
        "calibration": sha256(CALIBRATION.read_bytes()).hexdigest(),
        "held_out": sha256(HELD_OUT.read_bytes()).hexdigest(),
    }
    assert len(result["evaluation_code_digest"]) == 64 and result["code_commit"]
    overall = result["held_out"]["overall"]
    assert overall["false_accusation_rate"] == 0
    assert overall["false_accusation_wilson_95"][0] == 0
    assert overall["effective_missed_unsupported_rate"] == 24 / 60
    assert overall["missed_unsupported_rate"] == 24 / 36
    assert overall["input_coverage"] == overall["adjudication_coverage"] == 48 / 72
    assert overall["contradiction_recall"] == 0.5 and overall["cost"]["requests"] == 0
    assert overall["effective_missed_unsupported_wilson_95"] == pytest.approx([0.2857, 0.5263], abs=0.001)
    assert set(result["held_out"]["by_category"]) == set(CaseCategory)
    assert set(result["held_out"]["by_language"]) == {"en", "zh"}
    assert len(report.with_suffix(".cases.jsonl").read_text().splitlines()) == 72
    text = markdown.read_text()
    assert "24/60 (40.0%)" in text and "not_assessed" in text
    assert result["evaluation_code_digest"] in text
    assert load_dataset(HELD_OUT)[0].cases[0].claim not in text


@pytest.mark.parametrize("name", ["run.json", "run.cases.jsonl", "compare.md"])
def test_cli_never_overwrites_outputs(tmp_path: Path, name: str) -> None:
    existing = tmp_path / name
    existing.write_text("preserve")
    with pytest.raises(SystemExit):
        main(["--output", str(tmp_path / "run.json"), "--markdown-output", str(tmp_path / "compare.md")])
    assert existing.read_text() == "preserve"
    assert list(tmp_path.iterdir()) == [existing]
