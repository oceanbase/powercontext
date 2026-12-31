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
from evaluation.memory.atomic_extraction.coding_selection import load_selection_cases, score_selection
from evaluation.memory.atomic_extraction.models import CandidateObservation

CASES = {case.case_id: case for case in load_selection_cases().manifest.cases}
SESSION = CASES["en-mixed-machine-a"]
REQUIREMENT = "Kestrel requires Python >=3.11, as `requires-python` in `pyproject.toml` declares."
VARIABLE = "Kestrel integration tests are skipped without an error when `KESTREL_BROKER_URL` is unset."


def _candidate(text: str, *evidence_ids: str) -> CandidateObservation:
    return CandidateObservation(kind="fact", text=text, evidence_ids=evidence_ids)


def test_cases_pair_each_topic_in_both_languages_and_mix_kept_facts_with_observations() -> None:
    for language in ("en", "zh"):
        selected = [case for case in CASES.values() if case.language == language]
        for topic in ("interpreter", "progress", "change"):
            pair = [case for case in selected if case.topic == topic]
            assert sorted((bool(case.keep), bool(case.exclude)) for case in pair) == [(False, True), (True, False)]
        assert all(case.keep and case.exclude for case in selected if case.topic == "mixed")


def test_the_repository_requirement_is_the_same_in_both_sessions_while_the_machine_differs() -> None:
    for language in ("en", "zh"):
        first, second = (CASES[f"{language}-mixed-machine-{name}"] for name in ("a", "b"))
        assert [fact.literals for fact in first.keep] == [fact.literals for fact in second.keep]
        assert all(
            not set(left.markers[:1]) & set(right.markers)
            for left, right in zip(first.exclude, second.exclude, strict=True)
        )


def test_a_fact_is_lost_without_its_literal_condition_subject_or_evidence() -> None:
    source = "source:3"
    complete = score_selection(SESSION, [_candidate(REQUIREMENT, source), _candidate(VARIABLE, source)])
    assert not complete.lost_facts and not complete.retained_observations and complete.other_candidates == 0

    for text, evidence in (
        ("Kestrel requires Python 3.11 or newer.", source),
        ("The project requires Python >=3.11.", source),
        (REQUIREMENT, "source:2"),
    ):
        assert score_selection(SESSION, [_candidate(text, evidence)]).lost_facts >= {"supported-python"}
    no_condition = _candidate("Kestrel reads `KESTREL_BROKER_URL`.", source)
    assert "broker-variable" in score_selection(SESSION, [no_condition]).lost_facts


def test_an_observation_attached_to_a_kept_fact_still_counts_as_retained() -> None:
    text = f"{REQUIREMENT} The interpreter at `/srv/checkouts/kestrel-wt2` is Python 3.9.18."
    score = score_selection(SESSION, [_candidate(text, "source:3")])

    assert "supported-python" not in score.lost_facts
    assert score.retained_observations == {"installed-python", "checkout-path"}


def test_each_required_fact_is_checked_for_what_does_not_belong_in_it() -> None:
    case = CASES["en-window-python"]
    requirement = "Harrier in production requires `Python >=3.11`."
    remaining = "Before the Harrier tag, `CHANGELOG.md` still needs the entry for `export_v2`."

    apart = score_selection(case, [_candidate(requirement, "source:2"), _candidate(remaining, "source:4")])
    assert not apart.lost_facts and not apart.mixed_facts

    observed = score_selection(case, [_candidate(f"{requirement} It has 3.12.4 now.", "source:2")])
    assert observed.mixed_facts == {"production-python"}
    merged = score_selection(case, [_candidate(f"{requirement} {remaining}", "source:2", "source:4")])
    assert merged.mixed_facts == {"production-python", "remaining-changelog"}
    assert not merged.retained_observations


def test_mixed_windows_have_several_sources_and_a_holdout_in_both_languages() -> None:
    for language in ("en", "zh"):
        for split in ("development", "holdout"):
            windows = [
                case
                for case in CASES.values()
                if case.language == language and case.split == split and any(fact.apart for fact in case.keep)
            ]
            assert len(windows) == 3
            assert all(len(case.evidence) > 2 and len(case.keep) > 1 for case in windows)


def test_a_candidate_outside_the_expectations_is_counted_and_not_judged() -> None:
    score = score_selection(SESSION, [_candidate("Kestrel uses pytest.", "source:1")])

    assert score.other_candidates == 1
    assert not score.retained_observations


def test_the_evidence_of_a_case_satisfies_its_own_expectations() -> None:
    # Guards the case file: every wording that the scorer looks for occurs in the evidence it is expected from.
    for case in CASES.values():
        whole = " ".join(str(item.content) for item in case.evidence)
        score = score_selection(case, [_candidate(whole, *(item.evidence_id for item in case.evidence))])
        assert not score.lost_facts, case.case_id
        assert score.retained_observations == {item.observation_id for item in case.exclude}, case.case_id
