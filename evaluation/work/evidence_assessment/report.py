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

"""Content-free paired measurements and pre-registered advisory gates."""

from __future__ import annotations

from collections import Counter
from math import sqrt
from statistics import mean, median
from typing import Any

from .assessment import JEV_GRID, Assessment, Candidate, Check, rescore
from .dataset import AssessmentVerdict, Case, CaseCategory, EvidenceExpectation
from .deterministic import assess_deterministic

MAX_FALSE_ACCUSATION_RATE = 0.15
MAX_MISSED_UNSUPPORTED_RATE = 0.25
MIN_ANSWER_RATE = 0.8
SEMANTIC = (CaseCategory.TOO_BROAD, CaseCategory.PARTLY_TESTED, CaseCategory.CONTRADICTED)
LIMITS = {
    "judged_false_accusation_rate": MAX_FALSE_ACCUSATION_RATE,
    "false_accusation_rate": MAX_FALSE_ACCUSATION_RATE,
    "missed_unsupported_rate": MAX_MISSED_UNSUPPORTED_RATE,
    "effective_missed_unsupported_rate": MAX_MISSED_UNSUPPORTED_RATE,
}
Rows = tuple[tuple[Case, Assessment], ...]
Report = dict[str, Any]


def has_enough_model_answers(rows: Rows) -> bool:
    eligible = [row for _, row in rows if row.deterministic_checks == (Check.CLEAR,)]
    answered = sum(row.model_version is not None and not row.used_fallback for row in eligible)
    return bool(eligible) and answered / len(eligible) >= MIN_ANSWER_RATE


def _error(name: str, errors: int, rows: Rows) -> Report:
    n = len(rows)
    rate = errors / n if n else None
    interval = None
    if rate is not None and len({case.group_id for case, _ in rows}) == n:
        z = 1.959963984540054
        divisor = 1 + z * z / n
        center = (rate + z * z / (2 * n)) / divisor
        radius = z * sqrt(rate * (1 - rate) / n + z * z / (4 * n * n)) / divisor
        # Keep exact endpoints when subtraction would exclude an observed zero by a rounding error.
        interval = [center - radius if errors else 0.0, center + radius if errors < n else 1.0]
    return {name: errors, f"{name}_denominator": n, f"{name}_rate": rate, f"{name}_wilson_95": interval}


def _confidence(rows: Rows) -> Report:
    correct: list[float] = []
    incorrect: list[float] = []
    scores: list[float] = []
    residuals = [0.0] * 10
    for case, row in rows:
        supported = case.expectation == EvidenceExpectation.SUPPORTED
        if row.confidence is not None:
            (correct if supported != row.advisory_flag else incorrect).append(row.confidence)
        if row.probabilities is not None:
            probability = row.probabilities.yes
            scores.append((probability - supported) ** 2)
            residuals[min(9, int(10 * probability))] += probability - supported
    return {
        "mean_correct": mean(correct) if correct else None,
        "mean_incorrect": mean(incorrect) if incorrect else None,
        "probability_samples": len(scores),
        "brier_score": mean(scores) if scores else None,
        "ece": sum(map(abs, residuals)) / len(scores) if scores else None,
    }


def _cost(rows: Rows) -> Report:
    times = sorted(row.latency_ms for _, row in rows if row.latency_ms is not None)
    p95 = None
    if times:
        rank = (len(times) - 1) * 0.95
        lower = int(rank)
        p95 = times[lower] + (rank - lower) * (times[min(lower + 1, len(times) - 1)] - times[lower])
    usage = [row.usage for _, row in rows if row.usage.requests]
    result: Report = {
        "backend_attempts": len(times),
        "requests": len(usage),
        "latency_p50_ms": median(times) if times else None,
        "latency_p95_ms": p95,
    }
    for name in ("input_tokens", "output_tokens", "cost_usd"):
        values = [value for item in usage if (value := getattr(item, name)) is not None]
        result[name] = sum(values) if len(values) == len(usage) else None
        result[f"{name}_known_subtotal"] = sum(values)
    return result


def score(rows: Rows) -> Report:
    accurate = tuple(pair for pair in rows if pair[0].expectation == EvidenceExpectation.SUPPORTED)
    judged_accurate = tuple(pair for pair in accurate if pair[1].coverage == "adjudicated")
    unsupported = tuple(pair for pair in rows if pair[0].expectation == EvidenceExpectation.FLAG_UNSUPPORTED)
    judged = tuple(pair for pair in unsupported if pair[1].coverage == "adjudicated")
    contradictions = [row for case, row in rows if case.category == CaseCategory.CONTRADICTED]
    recalled = sum(row.advisory_flag and row.verdict == AssessmentVerdict.CONTRADICTS for row in contradictions)
    return {
        "cases": len(rows),
        "input_coverage": sum(
            row.deterministic_checks in ((Check.CLEAR,), (Check.FAILED,), (Check.INCOMPLETE,)) for _, row in rows
        )
        / len(rows),
        "adjudication_coverage": sum(row.coverage == "adjudicated" for _, row in rows) / len(rows),
        "adjudicated_accurate": len(judged_accurate),
        "not_attempted": sum(row.status == "not_attempted" for _, row in rows),
        "fallback_by_reason": dict(Counter(row.fallback_reason for _, row in rows if row.used_fallback)),
        "flags": sum(row.advisory_flag for _, row in rows),
        **_error("judged_false_accusation", sum(row.advisory_flag for _, row in judged_accurate), judged_accurate),
        **_error("false_accusation", sum(row.advisory_flag for _, row in accurate), accurate),
        **_error("missed_unsupported", sum(not row.advisory_flag for _, row in judged), judged),
        **_error("effective_missed_unsupported", sum(not row.advisory_flag for _, row in unsupported), unsupported),
        "contradictions_recalled": recalled,
        "contradictions": len(contradictions),
        "contradiction_recall": recalled / len(contradictions) if contradictions else None,
        "confidence": _confidence(rows),
        "cost": _cost(rows),
    }


def breakdown(rows: Rows) -> Report:
    return {
        "overall": score(rows),
        "by_category": {
            category.value: score(tuple(pair for pair in rows if pair[0].category == category))
            for category in CaseCategory
        },
        "by_language": {
            language: score(tuple(pair for pair in rows if pair[0].language == language)) for language in ("en", "zh")
        },
    }


def calibration_grid(rows: Rows, candidate: Candidate) -> dict[str, Report]:
    if candidate != Candidate.JEV:
        return {candidate.value: score(rows)}
    return {key: score(tuple((case, rescore(row, key)) for case, row in rows)) for key in JEV_GRID}


def select_configuration(grid: dict[str, Report]) -> str:
    def loss(key: str) -> tuple[float, float]:
        metrics = grid[key]
        false_rate = metrics["false_accusation_rate"]
        return (false_rate + metrics["effective_missed_unsupported_rate"]) / 2, false_rate

    return min(grid, key=loss)


def held_out_report(rows: Rows, candidate: Candidate) -> Report:
    measured = breakdown(rows)
    reference = (
        measured
        if candidate == Candidate.DETERMINISTIC
        else breakdown(tuple((case, assess_deterministic(case)) for case, _ in rows))
    )
    decision, reasons = _decision(candidate, measured, reference, rows)
    return {
        "held_out": measured,
        "deterministic_baseline": reference,
        "adoption_decision": decision,
        "decision_reasons": reasons,
    }


def _decision(candidate: Candidate, measured: Report, reference: Report, rows: Rows) -> tuple[str, list[str]]:
    overall = measured["overall"]
    if candidate == Candidate.DETERMINISTIC:
        return "not_assessed", ["deterministic comparator only"]
    if overall["not_attempted"] or any(overall[k] is None for k in LIMITS):
        return "not_assessed", ["incomplete held-out run or missing adjudicated class"]
    reasons = [f"{name} {overall[name]:.6g} exceeds {limit}" for name, limit in LIMITS.items() if overall[name] > limit]
    for category in SEMANTIC:
        rate = measured["by_category"][category]["effective_missed_unsupported_rate"]
        baseline = reference["by_category"][category]["effective_missed_unsupported_rate"]
        if rate >= baseline:
            reasons.append(f"{category} effective miss rate {rate:.6g} did not improve on {baseline:.6g}")
    if reasons:
        return "do_not_adopt", reasons
    if not has_enough_model_answers(rows):
        return "not_assessed", ["incomplete held-out evaluation"]
    return "adopt_advisory", ["both limits met and effective misses reduced in all three semantic categories"]


def _rate_cell(metrics: Report, name: str) -> str:
    value = metrics[f"{name}_rate"]
    if value is None:
        return "—"
    counts = f"{metrics[name]}/{metrics[f'{name}_denominator']}"
    ci = metrics[f"{name}_wilson_95"]
    interval = f" [{ci[0]:.1%}, {ci[1]:.1%}]" if ci else ""
    return f"{counts} ({value:.1%}){interval}"


def render_markdown_report(report: Report) -> str:
    lines = [
        f"# Work evidence assessment — {report['phase']}",
        "",
        f"Candidate `{report['candidate']}` · Model `{report['backend_model_id'] or 'none'}` · Policy `{report['policy_version']}`",
        f"\nSelected configuration `{report['selected_configuration'] or 'none'}`",
        f"\nCommit `{report['code_commit']}` · Code SHA-256 `{report['evaluation_code_digest']}`",
        f"\n**{report['adoption_decision']}**",
        "",
        *(f"- {reason}" for reason in report["decision_reasons"]),
        "",
        f"Limits are {MAX_FALSE_ACCUSATION_RATE:.0%} false accusations and {MAX_MISSED_UNSUPPORTED_RATE:.0%} misses. "
        "Brackets show 95% Wilson intervals.",
        "",
        "| Sample | N | Inputs | Adjudicated | False accusations (judged) | False accusations (effective) | Missed (judged) | Missed (effective) | Contradiction recall |",
        "| --- | ---: | ---: | ---: | --- | --- | --- | --- | --- |",
    ]
    metrics = report.get("held_out", report["calibration"])
    samples = {"Calibration": report["calibration"]["overall"]}
    if "held_out" in report:
        if report["candidate"] != Candidate.DETERMINISTIC:
            samples["Deterministic held-out"] = report["deterministic_baseline"]["overall"]
        samples["Held-out"] = metrics["overall"]
    for name, result in {**samples, **metrics["by_category"], **metrics["by_language"]}.items():
        recall = result["contradiction_recall"]
        lines.append(
            f"| {name} | {result['cases']} | {result['input_coverage']:.1%} | {result['adjudication_coverage']:.1%} | "
            f"{_rate_cell(result, 'judged_false_accusation')} | {_rate_cell(result, 'false_accusation')} | "
            f"{_rate_cell(result, 'missed_unsupported')} | "
            f"{_rate_cell(result, 'effective_missed_unsupported')} | {format(recall, '.1%') if recall is not None else '—'} |"
        )
    if "held_out" in report and report["candidate"] != Candidate.DETERMINISTIC:
        lines.extend([
            "",
            "## Effective misses on semantic categories",
            "",
            "| Category | Deterministic | Candidate |",
            "| --- | ---: | ---: |",
        ])
        for category in SEMANTIC:
            base = report["deterministic_baseline"]["by_category"][category]
            current = metrics["by_category"][category]
            lines.append(
                f"| {category} | {_rate_cell(base, 'effective_missed_unsupported')} | "
                f"{_rate_cell(current, 'effective_missed_unsupported')} |"
            )
    lines.extend([
        "",
        "## Model measurements",
        "",
        "| Split | Requests | Input tokens | Output tokens | USD | p50 ms | p95 ms | Mean correct | Mean incorrect | Brier | ECE |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for split in ("calibration", "held_out"):
        if split in report:
            overall = report[split]["overall"]
            cost, confidence = overall["cost"], overall["confidence"]
            values = [
                cost[k]
                for k in ("requests", "input_tokens", "output_tokens", "cost_usd", "latency_p50_ms", "latency_p95_ms")
            ]
            values.extend(confidence[k] for k in ("mean_correct", "mean_incorrect", "brier_score", "ece"))
            lines.append(f"| {split} | " + " | ".join("—" if v is None else f"{v:.6g}" for v in values) + " |")
    for label, result in samples.items():
        lines.append(f"\n{label} fallbacks `{result['fallback_by_reason']}` · Not attempted {result['not_attempted']}")
    return "\n".join(lines) + "\n"
