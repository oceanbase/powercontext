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
"""Predeclared coding cases that compare what two extraction prompts keep and leave out."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .models import CandidateObservation, EvaluationEvidence

SELECTION_CASES_SCHEMA = "powercontext.coding-selection-cases.v2"
DEFAULT_SELECTION_CASES = Path(__file__).resolve().parent / "cases" / "coding-selection-v2.json"

Topic = Literal["interpreter", "progress", "change", "mixed"]
Split = Literal["development", "holdout"]


class RequiredFact(BaseModel):
    """A fact that one candidate has to state completely."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fact_id: str = Field(min_length=1)
    # Any one of these names the subject.
    subjects: tuple[str, ...] = Field(min_length=1)
    # All of these appear exactly as written.
    literals: tuple[str, ...]
    # Every group needs one of its wordings, for a condition or a reason that has no single exact form.
    conditions: tuple[tuple[str, ...], ...]
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    # Wordings of other statements in the window. The memory that states this fact must not repeat them.
    apart: tuple[str, ...] = ()


class UnwantedObservation(BaseModel):
    """A passing observation. Any marker in any candidate means that it was kept."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    observation_id: str = Field(min_length=1)
    markers: tuple[str, ...] = Field(min_length=1)


class SelectionCase(BaseModel):
    """One synthetic coding window with its expectations fixed before any prompt is compared."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    language: Literal["en", "zh"]
    topic: Topic
    # Holdout cases are never run while a prompt is being written.
    split: Split = "development"
    evidence: tuple[EvaluationEvidence, ...] = Field(min_length=1)
    keep: tuple[RequiredFact, ...]
    exclude: tuple[UnwantedObservation, ...]

    @model_validator(mode="after")
    def validate_expectations(self) -> Self:
        supplied = [item.evidence_id for item in self.evidence]
        expected = [item.fact_id for item in self.keep] + [item.observation_id for item in self.exclude]
        if len(set(supplied)) != len(supplied) or len(set(expected)) != len(expected) or not expected:
            raise ValueError("a case needs expectations and unique IDs")  # noqa: TRY003
        if any(not set(fact.evidence_ids) <= set(supplied) for fact in self.keep):
            raise ValueError("required evidence must be supplied by the case")  # noqa: TRY003
        wordings = [
            text
            for fact in self.keep
            for text in (
                *fact.subjects,
                *fact.literals,
                *fact.apart,
                *(item for group in fact.conditions for item in group),
            )
        ] + [marker for item in self.exclude for marker in item.markers]
        if any(not text.strip() for text in wordings) or any(
            not group for fact in self.keep for group in fact.conditions
        ):
            raise ValueError("expected wordings must not be empty")  # noqa: TRY003
        return self


class SelectionManifest(BaseModel):
    """Committed synthetic cases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["powercontext.coding-selection-cases.v1", "powercontext.coding-selection-cases.v2"]
    dataset_version: str = Field(min_length=1)
    cases: tuple[SelectionCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_case_ids(self) -> Self:
        if len({item.case_id for item in self.cases}) != len(self.cases):
            raise ValueError("case IDs must be unique")  # noqa: TRY003
        return self


@dataclass(frozen=True)
class LoadedSelectionCases:
    manifest: SelectionManifest
    sha256: str


@dataclass(frozen=True)
class SelectionScore:
    """What one reply kept, by ID and without its text."""

    lost_facts: frozenset[str]
    retained_observations: frozenset[str]
    # Required facts that are kept, but only by candidates that also carry an observation or another statement.
    mixed_facts: frozenset[str]
    # Candidates that state no required fact and carry no marker. They are reported and never decide the verdict.
    other_candidates: int


def load_selection_cases(path: Path = DEFAULT_SELECTION_CASES) -> LoadedSelectionCases:
    """Validate the cases and hash the exact bytes used."""

    try:
        raw = path.read_bytes()
        manifest = SelectionManifest.model_validate_json(raw)
    except (OSError, ValidationError) as error:
        raise ValueError(f"invalid coding selection cases: {path}") from error  # noqa: TRY003
    return LoadedSelectionCases(manifest=manifest, sha256=sha256(raw).hexdigest())


def score_selection(case: SelectionCase, candidates: Sequence[CandidateObservation]) -> SelectionScore:
    """Score one reply against the expectations of its case.

    A fact is kept only when a single candidate states its subject, literals and conditions and cites its evidence,
    because a reader sees each memory on its own.
    """

    stating = {fact.fact_id: [item for item in candidates if _states(fact, item)] for fact in case.keep}
    kept = {fact_id for fact_id, items in stating.items() if items}
    retained = {
        item.observation_id
        for item in case.exclude
        if any(_mentions(candidate.text, marker) for candidate in candidates for marker in item.markers)
    }
    markers = [marker for item in case.exclude for marker in item.markers]
    mixed = {
        fact.fact_id
        for fact in case.keep
        if stating[fact.fact_id]
        and all(any(_mentions(item.text, text) for text in (*markers, *fact.apart)) for item in stating[fact.fact_id])
    }
    other = sum(
        not any(_states(fact, item) for fact in case.keep) and not any(_mentions(item.text, text) for text in markers)
        for item in candidates
    )
    return SelectionScore(
        lost_facts=frozenset(fact.fact_id for fact in case.keep) - kept,
        retained_observations=frozenset(retained),
        mixed_facts=frozenset(mixed),
        other_candidates=other,
    )


def _states(fact: RequiredFact, candidate: CandidateObservation) -> bool:
    folded = candidate.text.casefold()
    return (
        any(_mentions(candidate.text, subject) for subject in fact.subjects)
        and all(_mentions(candidate.text, literal, exact_case=True) for literal in fact.literals)
        and all(any(wording.casefold() in folded for wording in group) for group in fact.conditions)
        and set(fact.evidence_ids) <= set(candidate.evidence_ids)
    )


def _mentions(text: str, wording: str, *, exact_case: bool = False) -> bool:
    """Find a wording that is not part of a longer ASCII word, so that `off` does not match `offset`."""

    pattern = rf"(?<![A-Za-z0-9_]){re.escape(wording)}" if re.match(r"\w", wording, re.ASCII) else re.escape(wording)
    if re.search(r"\w$", wording, re.ASCII):
        pattern += r"(?![A-Za-z0-9_])"
    return re.search(pattern, text, 0 if exact_case else re.IGNORECASE) is not None


__all__ = [
    "DEFAULT_SELECTION_CASES",
    "SELECTION_CASES_SCHEMA",
    "LoadedSelectionCases",
    "RequiredFact",
    "SelectionCase",
    "SelectionManifest",
    "SelectionScore",
    "UnwantedObservation",
    "load_selection_cases",
    "score_selection",
]
