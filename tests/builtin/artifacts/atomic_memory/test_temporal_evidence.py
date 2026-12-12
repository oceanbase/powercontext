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

"""Temporal evidence preserves precision without treating arbitrary metadata as fact time."""

import json

import pytest

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    TIME_RULES,
    AtomicMemoryCandidate,
    AtomicMemoryEvidence,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    validate_extraction_output,
)
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemoryContent,
    AtomicMemoryRead,
    AtomicMemoryStateValue,
)
from powercontext.builtin.artifacts.atomic_memory.one_pass import (
    OnePassEntry,
    apply_one_pass_operations,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    AtomicMemoryArtifactEvidence,
    AtomicMemoryComparisonItem,
    AtomicMemoryReconciliationContent,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
    AtomicMemoryWindowWorkset,
    validate_reconciliation_decision,
)
from powercontext.builtin.artifacts.atomic_memory.temporal import (
    preserves_time_literals,
    source_time_literals,
    text_time_literals,
    ungrounded_time_literals,
)
from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.sources import SourceRef, SourceSequenceLocator


@pytest.mark.parametrize(
    ("provided", "retained", "accepted"),
    [
        ("2026-05-01T00:00:00Z", "2026-05-01", True),
        ("2026-05-01T09:00:00Z", "2026-05-01", False),
        ("2026-05-01T09:00:00+08:00", "2026-05-01T01:00:00Z", True),
        ("2026-05-01T09:00:00+08:00", "2026-05-01T09:00:00Z", False),
        ("2026-05-01T09:00:00", "2026-05-01T09:00:00Z", False),
        ("2026-05-01T09:00:00.123Z", "2026-05-01T09:00:00Z", False),
        ("2026-05-01", "2026-05-010", False),
        ("2026-05-01T09:00:00+0800", "2026-05-01T01:00:00Z", True),
        ("2026-05-01T09:00:00,123Z", "2026-05-01T09:00:00.123Z", True),
        ("2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00.1234567Z", True),
        ("2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00.123456Z", False),
        ("2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00.1234568Z", False),
        ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59-05:00", True),
        ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59", False),
        ("0001-01-01T00:00:00+08:00", "0001-01-01T00:00:00+08:00", True),
    ],
)
def test_retained_time_keeps_the_supplied_instant_and_precision(provided, retained, accepted):
    assert preserves_time_literals(f"The policy applies from {retained}.", (provided,)) is accepted


@pytest.mark.parametrize("carrier", ["object", "json", "native"])
def test_effective_time_is_not_replaced_by_later_recording_time(carrier):
    content = {
        "statement": "The production port is 6432.",
        "effective_at": "2026-05-01T00:00:00Z",
        "recorded_at": "2026-09-01T09:00:00Z",
    }
    if carrier == "json":
        content = json.dumps(content)
    elif carrier == "native":
        content = {"source_id": "policy", "content": json.dumps(content), "metadata": {}}
    assert source_time_literals(content) == ("2026-05-01T00:00:00Z",)


def test_recording_time_is_used_only_without_an_explicit_fact_time():
    content = {"statement": "The production port is 6432.", "recorded_at": "2026-05-01T09:00:00Z"}
    assert source_time_literals(content) == ("2026-05-01T09:00:00Z",)
    assert source_time_literals({**content, "effective_at": "last spring"}) == ()


@pytest.mark.parametrize(
    "content",
    [
        {"effective_at": "2026-05-01", "facts": ["Port 6432", "Earlier port 5432"]},
        {"statement": "Port 6432", "metadata": {"effective_at": "2026-05-01"}},
        {"statement": "Port 6432", "effective_at": "2026-02-30"},
        {"statement": "Port 6432", "effective_at": "2026-05-01", "other_fact": "Port 5432 in March"},
    ],
)
def test_unassociated_or_invalid_dates_do_not_date_a_fact(content):
    assert source_time_literals(content) == ()


@pytest.mark.parametrize(
    "literal",
    ["2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00+0800", "9999-12-31T23:59:59-05:00"],
)
def test_source_and_artifact_time_literals_preserve_the_complete_timestamp(literal):
    assert source_time_literals({"statement": "Port 6432", "effective_at": literal}) == (literal,)
    assert text_time_literals(f"The port changed at {literal}.") == (literal,)


@pytest.mark.parametrize("separator", ["T", " "])
@pytest.mark.parametrize(
    "template",
    ["The port changed at {}.", "自{}起，端口为6432。"],  # noqa: RUF001 - Chinese punctuation
)
def test_unsupported_time_suffix_does_not_turn_into_a_shorter_literal(separator, template):
    assert text_time_literals(template.format(f"2026-05-01{separator}09:00:00+08:00:30")) == ()


@pytest.mark.parametrize("literal", ["2026-05-01", "2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00+0800"])
def test_time_literals_can_touch_chinese_words(literal):
    text = f"自{literal}起，星河项目生产数据库端口为6432。"  # noqa: RUF001 - Chinese punctuation
    assert text_time_literals(text) == (literal,)
    assert preserves_time_literals(text, (literal,))


@pytest.mark.parametrize("text", ["id2026-05-01", "2026-05-01T", "2026-05-010", "2026-05-01_01"])
def test_time_literals_do_not_extract_date_fragments_from_ascii_identifiers(text):
    assert text_time_literals(text) == ()


@pytest.mark.parametrize("literal", ["2026-05-01", "2026-05-01T09:00:00.1234567Z", "2026-05-01T09:00:00+0800"])
@pytest.mark.parametrize(
    "template",
    ["The policy uses port 6432 effective {}.", "自{}起，星河项目端口为6432。"],  # noqa: RUF001 - Chinese punctuation
)
def test_reconciliation_rejects_loss_of_selected_artifact_time(literal, template):
    ref = ArtifactRef(family="atomic-memory", artifact_id="port-policy", revision=1)
    old = template.format(literal)
    request = AtomicMemoryReconciliationInput(
        proposal=AtomicMemoryComparisonItem(
            item_id="proposal",
            kind="decision",
            text="The policy requires TLS.",
            original_refs=(),
            evidence_ids=("source",),
        ),
        related=(
            AtomicMemoryComparisonItem(
                item_id="old",
                kind="decision",
                text=old,
                original_refs=(AtomicMemoryRead(ref=ref, state=AtomicMemoryStateValue.ACTIVE, state_version=0),),
                evidence_ids=("artifact",),
            ),
        ),
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source",
                source_ref=SourceRef(source_type="content", source_id="tls"),
                journal_position=2,
                content="The policy requires TLS.",
                source_metadata={},
            ),
            AtomicMemoryArtifactEvidence(
                evidence_id="artifact", artifact_ref=ref, content=AtomicMemoryContent(kind="decision", text=old)
            ),
        ),
    )
    output = AtomicMemoryReconciliationOutput(
        action="revise",
        compared_ids=("old",),
        target_ids=("old",),
        content=AtomicMemoryReconciliationContent(
            kind="decision",
            text=(
                "The policy uses port 6432 and requires TLS."
                if len(literal) == 10
                else "The policy uses port 6432 effective 2026-05-01T09:00:00 and requires TLS."
            ),
            description="Port policy",
        ),
        evidence_ids=("source", "artifact"),
        reason="Keep the port policy and the new TLS requirement.",
    )

    with pytest.raises(InvalidInferenceOutputError, match="retain explicit time qualifiers"):
        validate_reconciliation_decision(request, output)


@pytest.mark.parametrize(
    "fabricated_text",
    [
        "Pending since 2025-07-29 04:23:41 UTC: check the latest plugin version and compare recent sessions.",
        "Recorded at 2026-09-23T06:52:49, recording time is not effective time: check plugin regressions.",
        "As of 2026-09-23, check the latest plugin version and compare recent sessions.",
    ],
)
def test_extraction_rejects_fabricated_iso_timestamps_from_dateless_source(fabricated_text: str) -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(
                    source_type="content",
                    source_id="host-user-prompt:demo",
                    locator=SourceSequenceLocator(sequence=1),
                ),
                journal_position=1,
                content={"content": "Check the latest plugin version and compare recent sessions for regressions."},
                source_metadata={
                    "name": "host-user-prompt:demo",
                    "materialization": "captured",
                    "metadata": {"event": "user_prompt_submit"},
                },
            ),
        )
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="working_note",
                text=fabricated_text,
                description="Plugin regression check follow-up",
                evidence_ids=("source:1",),
            ),
        )
    )

    with pytest.raises(InvalidInferenceOutputError, match="absent from its cited Source"):
        validate_extraction_output(extraction_input, output)


def test_extraction_rejects_extra_fabricated_date_alongside_retained_source_date() -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="policy"),
                journal_position=1,
                content={"statement": "The production port is 6432.", "effective_at": "2026-05-01"},
                source_metadata={},
            ),
        )
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="decision",
                text="Effective 2026-05-01 (recorded at 2025-07-29 04:23:41 UTC), the production port is 6432.",
                description="Production port policy",
                evidence_ids=("source:1",),
            ),
        )
    )

    with pytest.raises(InvalidInferenceOutputError, match="absent from its cited Source"):
        validate_extraction_output(extraction_input, output)


def test_extraction_rejects_invented_time_of_day_for_date_only_source() -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="deploy-note"),
                journal_position=1,
                content={"content": "Deployment is planned for 2026-05-01."},
                source_metadata={},
            ),
        )
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="fact",
                text="Deployment is planned for 2026-05-01 04:23:41 UTC.",
                description="Deployment schedule",
                evidence_ids=("source:1",),
            ),
        )
    )

    with pytest.raises(InvalidInferenceOutputError, match="absent from its cited Source"):
        validate_extraction_output(extraction_input, output)


@pytest.mark.parametrize(
    ("source_text", "candidate_text"),
    [
        ("Release cut on 20261130.", "Release was cut on 2026-11-30."),
        ("Snapshot 20261130_143025 completed.", "Snapshot completed at 2026-11-30T14:30:25."),
        ("Policy updated 2026/11/30.", "Policy was updated on 2026-11-30."),
        ("Policy updated 2026.5.1.", "Policy was updated on 2026-05-01."),
        ("Policy updated 11/30/2026.", "Policy was updated on 2026-11-30."),
        ("Policy updated 30/11/2026.", "Policy was updated on 2026-11-30."),
        ("2026年11月30日上线新版本。", "新版本于2026-11-30上线。"),
        ("Deployed on May 1, 2026 at 2:30 PM.", "Deployed at 2026-05-01T14:30:00."),
        ("Deployed on 30 Nov 2026.", "Deployed on 2026-11-30."),
        ("Cutover at 2026-05-01T01:00:00+08:00.", "Cutover at 2026-04-30T17:00:00Z."),
        ("Cutover at 2026-05-01T01:00:00+08:00.", "Cutover on 2026-04-30."),
    ],
)
def test_extraction_accepts_grounded_date_format_normalizations(source_text: str, candidate_text: str) -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="note"),
                journal_position=1,
                content={"content": source_text},
                source_metadata={},
            ),
        )
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="fact",
                text=candidate_text,
                description="Grounded date normalization",
                evidence_ids=("source:1",),
            ),
        )
    )

    validate_extraction_output(extraction_input, output)


def test_extraction_accepts_date_grounded_in_source_metadata() -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="meeting-notes"),
                journal_position=1,
                content={"content": "Team approved the migration plan."},
                source_metadata={"name": "meeting-20261130.md"},
            ),
        )
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="decision",
                text="Team approved the migration plan on 2026-11-30.",
                description="Migration plan approval",
                evidence_ids=("source:1",),
            ),
        )
    )

    validate_extraction_output(extraction_input, output)


def test_reconciliation_rejects_fabricated_iso_timestamp_on_dateless_source() -> None:
    request = AtomicMemoryReconciliationInput(
        proposal=AtomicMemoryComparisonItem(
            item_id="proposal",
            kind="working_note",
            text="Check the latest plugin version and compare recent sessions.",
            original_refs=(),
            evidence_ids=("source:1",),
        ),
        related=(),
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="host-user-prompt:demo"),
                journal_position=1,
                content={"content": "Check the latest plugin version and compare recent sessions."},
                source_metadata={"name": "host-user-prompt:demo"},
            ),
        ),
    )
    output = AtomicMemoryReconciliationOutput(
        action="create",
        compared_ids=(),
        target_ids=(),
        content=AtomicMemoryReconciliationContent(
            kind="working_note",
            text="Recorded at 2026-09-24 08:27:39 UTC: check the latest plugin version.",
            description="Plugin regression check",
        ),
        evidence_ids=("source:1",),
        reason="Create a working note for the follow-up.",
    )

    with pytest.raises(InvalidInferenceOutputError, match="absent from the selected evidence"):
        validate_reconciliation_decision(request, output)


def test_reconciliation_rejects_propagating_uncited_artifact_date_onto_dateless_source() -> None:
    ref = ArtifactRef(family="atomic-memory", artifact_id="old-memory", revision=1)
    request = AtomicMemoryReconciliationInput(
        proposal=AtomicMemoryComparisonItem(
            item_id="proposal",
            kind="working_note",
            text="Check the latest plugin version.",
            original_refs=(),
            evidence_ids=("source:2",),
        ),
        related=(
            AtomicMemoryComparisonItem(
                item_id="old",
                kind="working_note",
                text="Recorded at 2026-09-29: check the previous plugin version.",
                original_refs=(AtomicMemoryRead(ref=ref, state=AtomicMemoryStateValue.ACTIVE, state_version=0),),
                evidence_ids=("artifact:old",),
            ),
        ),
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:2",
                source_ref=SourceRef(source_type="content", source_id="host-user-prompt:2"),
                journal_position=2,
                content={"content": "Check the latest plugin version."},
                source_metadata={},
            ),
            AtomicMemoryArtifactEvidence(
                evidence_id="artifact:old",
                artifact_ref=ref,
                content=AtomicMemoryContent(
                    kind="working_note",
                    text="Recorded at 2026-09-29: check the previous plugin version.",
                ),
            ),
        ),
    )
    output = AtomicMemoryReconciliationOutput(
        action="revise",
        compared_ids=("old",),
        target_ids=("old",),
        content=AtomicMemoryReconciliationContent(
            kind="working_note",
            text="As of 2026-09-29, check the latest plugin version.",
            description="Plugin version check",
        ),
        evidence_ids=("source:2",),
        reason="Update the existing working note with the new prompt.",
    )

    with pytest.raises(InvalidInferenceOutputError, match="absent from the selected evidence"):
        validate_reconciliation_decision(request, output)


def test_one_pass_create_rejects_fabricated_iso_timestamp() -> None:
    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(source_type="content", source_id="host-user-prompt:demo"),
                journal_position=1,
                content={"content": "Check the latest plugin version."},
                source_metadata={},
            ),
        )
    )
    reply = json.dumps({
        "operations": [
            {
                "action": "create",
                "target_ids": [],
                "kind": "working_note",
                "text": "Pending since 2025-07-29 04:23:41 UTC: check the latest plugin version.",
                "description": "Plugin check",
                "evidence_ids": ["source:1"],
                "reason": "Capture the follow-up.",
            }
        ]
    })

    with pytest.raises(InvalidInferenceOutputError, match="absent from its cited Source"):
        apply_one_pass_operations(
            AtomicMemoryWindowWorkset(),
            reply,
            {},
            extraction_input,
            (OnePassEntry(memory="plugin check", details=("check version",), query="plugin version"),),
        )


def test_ungrounded_time_literals_returns_only_fabricated_literals() -> None:
    assert ungrounded_time_literals(
        "Effective 2026-05-01; recorded 2025-07-29 04:23:41 UTC.",
        ("Effective 20260501.",),
    ) == ("2025-07-29 04:23:41",)


def test_time_rules_bound_recorded_at_and_relative_time_words() -> None:
    assert "explicitly provides recorded_at" in TIME_RULES
    assert "relative time words" in TIME_RULES
    assert "emit no ISO" in TIME_RULES
