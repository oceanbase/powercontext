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
"""The comparison itself, checked with a fixture model. None of these results describe a real model."""

import json
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from evaluation.memory.atomic_extraction import selection_comparison
from evaluation.memory.atomic_extraction.cli import main
from evaluation.memory.atomic_extraction.coding_selection import SelectionCase, load_selection_cases
from evaluation.memory.atomic_extraction.models import CandidateObservation, CaseObservation
from evaluation.memory.atomic_extraction.selection_comparison import (
    BASELINE_PROMPT,
    ComparisonObservation,
    ComparisonRunManifest,
    build_comparison_report,
    comparison_prompts,
)

LOADED = load_selection_cases()
CASES = {tuple(item.content for item in case.evidence): case for case in LOADED.manifest.cases}
KEEP = sum(len(case.keep) for case in CASES.values())
EXCLUDE = sum(len(case.exclude) for case in CASES.values())
SENTINEL = "PRIVATE-GENERATED-TEXT"
CREDENTIAL = "private-provider-credential"


def _texts(case: SelectionCase, *, keep: bool, exclude: bool) -> list[tuple[str, tuple[str, ...]]]:
    facts = [
        (
            " ".join((SENTINEL, fact.subjects[0], *fact.literals, *(group[0] for group in fact.conditions))),
            fact.evidence_ids,
        )
        for fact in case.keep
    ]
    observations = [(f"{SENTINEL} {item.markers[0]}", (case.evidence[0].evidence_id,)) for item in case.exclude]
    return (facts if keep else []) + (observations if exclude else [])


class _FixtureProvider:
    """Keep every fact under both prompts, and the unwanted observations only under the baseline."""

    def __init__(self) -> None:
        self.inputs: dict[str, list[str]] = {"baseline": [], "candidate": []}

    async def respond(self, messages, info) -> ModelResponse:
        instructions = messages[-1].instructions
        candidate = comparison_prompts()["candidate"].instructions in instructions
        prompts = [part.content for item in messages for part in item.parts if isinstance(part, UserPromptPart)]
        self.inputs["candidate" if candidate else "baseline"].append(prompts[-1])
        payload = json.loads(prompts[0])
        case = CASES[tuple(item["content"] for item in payload["evidence"])]
        assert case.case_id not in prompts[0]
        proposals = [
            {"kind": "fact", "text": text, "description": "Fixture", "evidence_ids": evidence}
            for text, evidence in _texts(case, keep=True, exclude=not candidate)
        ]
        if "Step 1" not in instructions:
            reply = {"candidates": proposals}
        elif len(prompts) == 1:
            reply = {"items": [{"memory": item["text"], "query": item["text"]} for item in proposals]}
        else:
            reply = {"operations": [{**item, "action": "create", "reason": "Fixture"} for item in proposals]}
        return ModelResponse(parts=[TextPart(json.dumps(reply, ensure_ascii=False))])


def _open(monkeypatch: pytest.MonkeyPatch, respond) -> None:
    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(selection_comparison, "_open_pydantic_ai_model", open_model)


def _compare(tmp_path: Path, *extra: str) -> tuple[int, Path]:
    env_file = tmp_path / "provider.env"
    env_file.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:fixture\n"
        f"""POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{{"Authorization":"{CREDENTIAL}"}}'\n""",
        encoding="utf-8",
    )
    run = tmp_path / "run"
    code = main([
        *("compare", "--env-file", str(env_file), "--output-directory", str(run), "--run-id", "fixture"),
        *extra,
    ])
    return code, run


def _public(directory: Path) -> str:
    return "".join((directory / name).read_text(encoding="utf-8") for name in ("report.json", "report.md"))


def test_both_prompts_get_the_same_inputs_in_both_modes_and_the_report_counts_every_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _FixtureProvider()
    _open(monkeypatch, provider.respond)

    code, run = _compare(tmp_path, "--repeat", "2")

    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    assert (code, report["status"]) == (0, "improved")
    assert provider.inputs["baseline"] == provider.inputs["candidate"]
    for mode, requests in (("per_candidate", 1), ("one_pass", 2)):
        baseline, candidate = (report["modes"][mode][arm] for arm in ("baseline", "candidate"))
        assert (baseline["unwanted_retained"], baseline["unwanted_total"]) == (2 * EXCLUDE, 2 * EXCLUDE)
        assert baseline["per_repeat"] == [{"unwanted_retained": EXCLUDE, "facts_lost": 0, "facts_mixed": 0}] * 2
        assert sum(item["unwanted_retained"] for item in baseline["groups"].values()) == 2 * EXCLUDE
        assert set(baseline["groups"]) == {"development/en", "development/zh", "holdout/en", "holdout/zh"}
        assert (candidate["unwanted_retained"], candidate["facts_lost"]) == (0, 0)
        assert candidate["facts_total"] == 2 * KEEP
        assert baseline["usage"]["requests"] == 2 * len(CASES) * requests
    assert SENTINEL not in _public(run)
    assert CREDENTIAL not in "".join(path.read_text(encoding="utf-8") for path in run.iterdir())

    destination = tmp_path / "published"
    assert main(["compare-report", "--run-directory", str(run), "--destination", str(destination)]) == 0
    assert {path.name for path in destination.iterdir()} == {"report.json", "report.md"}
    assert _public(destination) == _public(run)


def test_provider_failure_is_incomplete_and_cannot_be_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    async def fail(messages, info):
        calls.append(messages)
        raise RuntimeError(CREDENTIAL)

    _open(monkeypatch, fail)

    code, run = _compare(tmp_path, "--mode", "per_candidate")

    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    assert (code, report["status"]) == (1, "incomplete")
    assert report["modes"]["per_candidate"]["candidate"]["unobserved_replies"] == 3 * len(CASES)
    assert len(calls) < len(CASES)
    assert CREDENTIAL not in "".join(path.read_text(encoding="utf-8") for path in run.iterdir())
    with pytest.raises(SystemExit) as refused:
        main(["compare-report", "--run-directory", str(run), "--destination", str(tmp_path / "published")])
    assert refused.value.code == 2
    assert not (tmp_path / "published").exists()


@pytest.mark.parametrize(
    ("baseline", "candidate", "status"),
    [
        # (required facts kept, unwanted observations kept) by each prompt
        ((True, True), (True, False), "improved"),
        ((True, True), (False, False), "not_improved"),
        ((True, True), (True, True), "not_improved"),
        ((False, False), (True, False), "improved"),
        ((False, False), (True, True), "not_improved"),
        ((True, False), (True, False), "already_optimal"),
        ((True, False), (False, False), "not_improved"),
    ],
)
def test_the_verdict_follows_the_acceptance_rule(baseline, candidate, status) -> None:
    prompts = {arm: prompt.identity.model_dump() for arm, prompt in comparison_prompts().items()}
    manifest = ComparisonRunManifest.model_validate({
        "run_id": "rule",
        "started_at": "2026-12-31T00:00:00Z",
        "dataset_version": LOADED.manifest.dataset_version,
        "dataset_sha256": LOADED.sha256,
        "modes": ("per_candidate",),
        "repeat": 1,
        "prompts": prompts,
        "provider": {
            "provider": "fixture",
            "model": "fixture",
            "base_url_configured": False,
            "header_names": (),
            "model_settings": {},
            "model_settings_sha256": "0" * 64,
            "timeout_seconds": 1,
            "max_requests": 1,
        },
    })
    observations = [
        ComparisonObservation(
            mode="per_candidate",
            arm=arm,
            repeat=1,
            result=CaseObservation(
                case_id=case.case_id,
                status="succeeded",
                candidates=tuple(
                    CandidateObservation(kind="fact", text=text, evidence_ids=evidence)
                    for text, evidence in _texts(case, keep=keep, exclude=exclude)
                ),
            ),
        )
        for arm, (keep, exclude) in (("baseline", baseline), ("candidate", candidate))
        for case in CASES.values()
    ]

    assert build_comparison_report(LOADED, manifest, observations)["status"] == status
    # One reply that never arrived is enough to withhold a verdict.
    assert build_comparison_report(LOADED, manifest, observations[1:])["status"] == "incomplete"


def test_an_observation_moved_into_a_required_fact_is_not_an_improvement() -> None:
    baseline = {"unwanted_retained": 5, "facts_lost": 0, "facts_mixed": 0, "unobserved_replies": 0}
    candidate = {**baseline, "unwanted_retained": 2, "facts_mixed": 1}

    assert selection_comparison._verdict(baseline, candidate) == "not_improved"
    assert selection_comparison._verdict(candidate, {**baseline, "unwanted_retained": 0}) == "improved"


def test_the_baseline_text_is_the_prompt_that_the_recorded_evaluation_ran() -> None:
    identity = comparison_prompts()["baseline"].identity
    reports = Path(selection_comparison.__file__).resolve().parent / "reports"
    recorded = {
        prompt["instructions_sha256"]
        for path in reports.rglob("run-manifest.json")
        for prompt in json.loads(path.read_text(encoding="utf-8"))["prompts"].values()
        if prompt["builtin_version"] == identity.builtin_version == BASELINE_PROMPT.stem
    }

    assert identity.instructions_sha256 in recorded
