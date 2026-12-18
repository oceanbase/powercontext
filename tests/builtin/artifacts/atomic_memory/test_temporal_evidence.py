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
from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryEvidence
from powercontext.builtin.artifacts.atomic_memory.models import (
    AtomicMemoryContent,
    AtomicMemoryRead,
    AtomicMemoryStateValue,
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
    UngroundedTimeLiteralError,
    evidence_supplies_calendar_date,
    preserves_time_literals,
    source_time_literals,
    text_time_literals,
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


def _source(evidence_id: str, content, metadata=None, journal_position: int = 1) -> AtomicMemoryEvidence:
    return AtomicMemoryEvidence(
        evidence_id=evidence_id,
        source_ref=SourceRef(source_type="content", source_id=evidence_id),
        journal_position=journal_position,
        content=content,
        source_metadata={} if metadata is None else metadata,
    )


def _extraction_output(text: str, evidence_ids=("source",)):
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryCandidate,
        AtomicMemoryExtractionOutput,
    )

    return AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="fact", text=text, description="Temporal grounding fixture", evidence_ids=evidence_ids
            ),
        )
    )


@pytest.mark.parametrize(
    "text",
    [
        "Check the latest plugin version and compare recent sessions.",
        "自昨天起流水线不稳定。",
        "Met the vendor in March to discuss pricing.",
        "Versions 1.2.3 and 4.5 are supported.",
    ],
)
def test_no_calendar_date_is_recognized_in_dateless_prose(text):
    assert not evidence_supplies_calendar_date(({"content": text},))


@pytest.mark.parametrize(
    "content",
    [
        {"content": "released on 2026-03-04 after the final review"},
        {"content": "Met the vendor on March 4, 2026 to discuss pricing."},
        {"content": "会议定在2026年5月1日。"},
        {"content": "shipped 4 March 2026"},
        {"content": "build 20260304 finished"},
        {"content": "due 03/04/2026"},
        {"content": json.dumps({"statement": "端口调整于2026年5月1日生效。"}, ensure_ascii=True)},
        {"content": "plain", "metadata": {"compact": "20260501_090000+0800"}},
        {"content": "plain", "metadata": {"basic_iso": "20260501T090000Z"}},
        {"content": "plain", "metadata": {"basic_iso_offset": "20260501T090000+0800"}},
    ],
)
def test_recognized_calendar_date_formats_ground_output(content):
    assert evidence_supplies_calendar_date((content,))


@pytest.mark.parametrize(
    "content",
    [
        {"content": "version 1.2.3"},
        {"content": "meeting at 09:30"},
        {"content": "in March 2026"},
        {"content": "13/45/2026 is not a date"},
        {"content": "2026-02-30 never happened"},
        {"content": "plain", "metadata": {"name": "host-user-prompt:af1b00591012cd92"}},
        {"content": "plain", "metadata": {"name": "host-user-prompt:de6b70301209bae0"}},
        {"content": "path 12-04/2026 and 2026-05/01"},
        {"content": "identifier id20260501 and 20260501deadbeef"},
    ],
)
def test_non_dates_and_invalid_dates_do_not_ground_output(content):
    assert not evidence_supplies_calendar_date((content,))


def test_extraction_rejects_a_fabricated_iso_date_on_dateless_evidence():
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryExtractionInput,
        validate_extraction_output,
    )

    source = _source("source", {"content": "Check the latest plugin version and compare recent sessions."})
    value = AtomicMemoryExtractionInput(evidence=(source,))
    output = _extraction_output("Pending since 2025-07-29 04:23:41 UTC: check the latest plugin version.")

    with pytest.raises(UngroundedTimeLiteralError, match="no cited evidence contains a calendar date"):
        validate_extraction_output(value, output)


def test_extraction_rejection_carries_the_rejected_output_for_recovery():
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryExtractionInput,
        validate_extraction_output,
    )

    source = _source("source", {"content": "Check the latest plugin version."})
    value = AtomicMemoryExtractionInput(evidence=(source,))
    output = _extraction_output("Pending since 2025-07-29 04:23:41 UTC: check the plugin version.")

    with pytest.raises(UngroundedTimeLiteralError) as caught:
        validate_extraction_output(value, output)
    assert caught.value.rejected is output
    assert "2025-07-29" not in str(caught.value) and "Pending" not in str(caught.value)


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ({"content": "Met the vendor on March 4, 2026."}, "The team met the vendor on March 4, 2026."),
        ({"content": "Written 2026-12-15. Yesterday the pipeline failed."}, "On 2026-12-14 the pipeline failed."),
        (
            {"statement": "The rollout starts.", "effective_at": "2026-05-01T09:00:00+08:00"},
            "The rollout starts at 2026-05-01T01:00:00Z.",
        ),
        (
            {"content": "  " + json.dumps({"statement": "端口调整于2026年5月1日生效。"}, ensure_ascii=True)},
            "端口调整于2026-05-01生效。",
        ),
    ],
    ids=["quoted-plain-text-date", "yesterday-with-anchor", "equivalent-utc-offset", "chinese-date-in-json-carrier"],
)
def test_extraction_keeps_dates_the_cited_evidence_supplies(content, text):
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryExtractionInput,
        validate_extraction_output,
    )

    source = _source("source", content)
    validate_extraction_output(AtomicMemoryExtractionInput(evidence=(source,)), _extraction_output(text))


def test_metadata_dates_ground_output_but_uncited_sources_do_not():
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryExtractionInput,
        validate_extraction_output,
    )

    cited = _source("cited", {"content": "Check the plugin version."}, metadata={"labels": ["20260304"]})
    uncited = _source("uncited", {"content": "shipped 2026-03-04"}, journal_position=2)
    output = _extraction_output("The plugin check is due 2026-03-04.", evidence_ids=("cited",))
    value = AtomicMemoryExtractionInput(evidence=(cited, uncited))
    validate_extraction_output(value, output)

    output_without_metadata = _extraction_output("Pending since 2025-07-29 04:23:41 UTC: check.", ("uncited-cited",))
    only_dateless = _source("uncited-cited", {"content": "check plugins"}, journal_position=3)
    with pytest.raises(UngroundedTimeLiteralError):
        validate_extraction_output(
            AtomicMemoryExtractionInput(evidence=(only_dateless, uncited)), output_without_metadata
        )


def _reconciliation(content_text: str, *, action="create", cited=("source",), target_text=None):
    ref = ArtifactRef(family="atomic-memory", artifact_id="target", revision=1)
    evidence = [
        AtomicMemoryEvidence(
            evidence_id="source",
            source_ref=SourceRef(source_type="content", source_id="new"),
            journal_position=2,
            content="The cache TTL is now 600 seconds.",
            source_metadata={},
        )
    ]
    related = ()
    if target_text is not None:
        evidence.append(
            AtomicMemoryArtifactEvidence(
                evidence_id="artifact",
                artifact_ref=ref,
                content=AtomicMemoryContent(kind="fact", text=target_text, description="Cache TTL"),
            )
        )
        related = (
            AtomicMemoryComparisonItem(
                item_id="old",
                kind="fact",
                text=target_text,
                original_refs=(AtomicMemoryRead(ref=ref, state=AtomicMemoryStateValue.ACTIVE, state_version=0),),
                evidence_ids=("artifact",),
            ),
        )
    request = AtomicMemoryReconciliationInput(
        evidence=tuple(evidence),
        proposal=AtomicMemoryComparisonItem(
            item_id="proposal",
            kind="fact",
            text="The cache TTL is now 600 seconds.",
            original_refs=(),
            evidence_ids=("source",),
        ),
        related=related,
    )
    output = AtomicMemoryReconciliationOutput(
        action=action,
        compared_ids=tuple(item.item_id for item in related),
        target_ids=("old",) if action in {"revise", "merge"} and related else (),
        content=AtomicMemoryReconciliationContent(kind="fact", text=content_text, description="Cache TTL fixture"),
        evidence_ids=cited,
        reason="Apply the fixture decision.",
    )
    return request, output


def test_reconciliation_create_rejects_a_fabricated_iso_date():
    request, output = _reconciliation("The cache TTL is 600 seconds since 2025-07-29 04:23:41 UTC.")

    with pytest.raises(UngroundedTimeLiteralError, match="no cited evidence contains a calendar date"):
        validate_reconciliation_decision(request, output)


def test_reconciliation_accepts_dates_from_cited_artifact_evidence():
    request, output = _reconciliation(
        "The cache TTL is 600 seconds since 2026-09-29.",
        action="revise",
        cited=("source", "artifact"),
        target_text="The cache TTL is 300 seconds since 2026-09-29.",
    )

    validate_reconciliation_decision(request, output)


def test_reconciliation_rejects_dates_supported_only_by_an_uncited_target():
    request, output = _reconciliation(
        "The cache TTL is 600 seconds since 2026-05-01.",
        action="revise",
        cited=("source",),
        target_text="The cache TTL is 300 seconds since 2026-05-01.",
    )

    with pytest.raises(UngroundedTimeLiteralError):
        validate_reconciliation_decision(request, output)


def test_reconciliation_rejects_output_dates_beyond_every_grounding():
    request, output = _reconciliation(
        "The cache TTL is 600 seconds since 2025-07-29.",
        action="revise",
        cited=("source",),
        target_text="The cache TTL is 300 seconds.",
    )

    with pytest.raises(UngroundedTimeLiteralError):
        validate_reconciliation_decision(request, output)


def test_one_pass_create_rejects_a_fabricated_iso_date():
    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryExtractionInput
    from powercontext.builtin.artifacts.atomic_memory.one_pass import OnePassEntry, apply_one_pass_operations

    extraction_input = AtomicMemoryExtractionInput(
        evidence=(
            AtomicMemoryEvidence(
                evidence_id="source:1",
                source_ref=SourceRef(
                    source_type="content", source_id="prompt", locator=SourceSequenceLocator(sequence=1)
                ),
                journal_position=1,
                content={"content": "Check the latest plugin version."},
                source_metadata={"name": "prompt"},
            ),
        )
    )
    reply = json.dumps({
        "operations": [
            {
                "action": "create",
                "target_ids": [],
                "kind": "fact",
                "text": "Pending since 2025-07-29 04:23:41 UTC: check the latest plugin version.",
                "description": "Plugin check",
                "evidence_ids": ["source:1"],
                "reason": "Keep the candidate.",
            }
        ]
    })

    with pytest.raises(UngroundedTimeLiteralError) as caught:
        apply_one_pass_operations(
            AtomicMemoryWindowWorkset(),
            reply,
            {},
            extraction_input,
            (OnePassEntry(memory="plugin check", details=("plugin check",), query="plugins"),),
        )
    assert caught.value.fabricated_ordinals == (0,)
    assert len(caught.value.operations) == 1


def _existing_memory(workset: AtomicMemoryWindowWorkset, aid: str, text: str) -> str:
    from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryWorkingItem

    ref = ArtifactRef(family="atomic-memory", artifact_id=aid, revision=1)
    art = AtomicMemoryArtifactEvidence(
        evidence_id=f"art:{aid}",
        artifact_ref=ref,
        content=AtomicMemoryContent(kind="fact", text=text, description=aid),
    )
    return workset.add(
        AtomicMemoryWorkingItem(
            key=f"existing:{aid}",
            content=art.content,
            origins=(AtomicMemoryRead(ref=ref, state=AtomicMemoryStateValue.ACTIVE, state_version=0),),
            evidence=(art,),
        )
    )


def test_extraction_fabrication_does_not_mask_sibling_hard_validation_error():
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryCandidate,
        AtomicMemoryExtractionInput,
        AtomicMemoryExtractionOutput,
        validate_extraction_output,
    )

    dateless = _source("source:1", {"content": "Check the latest plugin version."})
    dated = _source(
        "source:2", {"statement": "The production port is 6432.", "effective_at": "2026-05-01"}, journal_position=2
    )
    output = AtomicMemoryExtractionOutput(
        candidates=(
            AtomicMemoryCandidate(
                kind="working_note",
                text="Pending since 2025-07-29: check the latest plugin version.",
                description="Fabricated candidate",
                evidence_ids=("source:1",),
            ),
            AtomicMemoryCandidate(
                kind="decision",
                text="The production port is 6432.",
                description="Missing required source date",
                evidence_ids=("source:2",),
            ),
        )
    )
    with pytest.raises(InvalidInferenceOutputError, match="retain explicit time qualifiers") as caught:
        validate_extraction_output(AtomicMemoryExtractionInput(evidence=(dateless, dated)), output)
    assert not isinstance(caught.value, UngroundedTimeLiteralError)


def test_one_pass_fabricated_write_does_not_mask_shared_target_error():
    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryExtractionInput
    from powercontext.builtin.artifacts.atomic_memory.one_pass import OnePassEntry, apply_one_pass_operations

    source = _source("source:1", {"content": "Update rollout budget to 200."})
    workset = AtomicMemoryWindowWorkset()
    target_key = _existing_memory(workset, "budget", "Rollout budget is 100.")
    reply = json.dumps({
        "operations": [
            {
                "action": "revise",
                "target_ids": ["M1"],
                "kind": "fact",
                "text": "Since 2025-07-29 rollout budget is 150.",
                "description": "Budget",
                "evidence_ids": ["source:1"],
                "reason": "Update budget.",
            },
            {
                "action": "revise",
                "target_ids": ["M1"],
                "kind": "fact",
                "text": "Rollout budget is 200.",
                "description": "Budget",
                "evidence_ids": ["source:1"],
                "reason": "Update budget again.",
            },
        ]
    })
    with pytest.raises(InvalidInferenceOutputError, match="revised or merged by only one operation") as caught:
        apply_one_pass_operations(
            workset,
            reply,
            {"M1": target_key},
            AtomicMemoryExtractionInput(evidence=(source,)),
            (OnePassEntry(query="budget"), OnePassEntry(query="budget limit")),
        )
    assert not isinstance(caught.value, UngroundedTimeLiteralError)


def test_one_pass_recheck_fabricated_write_does_not_mask_later_hard_error():
    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryExtractionInput
    from powercontext.builtin.artifacts.atomic_memory.one_pass import apply_one_pass_recheck
    from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryWorkingItem

    source = _source("source:1", {"content": "Update budget and owner."})
    workset = AtomicMemoryWindowWorkset()
    m1 = _existing_memory(workset, "m1", "Budget is 100.")
    m2 = _existing_memory(workset, "m2", "Owner is platform.")
    c1 = workset.add(
        AtomicMemoryWorkingItem(
            key="candidate:0",
            content=AtomicMemoryContent(kind="fact", text="Budget is 200.", description="Budget"),
            evidence=(source,),
            sources=(source.source_ref,),
            changed=True,
        )
    )
    c2 = workset.add(
        AtomicMemoryWorkingItem(
            key="candidate:1",
            content=AtomicMemoryContent(kind="fact", text="Owner is infra.", description="Owner"),
            evidence=(source,),
            sources=(source.source_ref,),
            changed=True,
        )
    )
    reply = json.dumps({
        "operations": [
            {
                "id": "C1",
                "action": "revise",
                "target_ids": ["M1"],
                "kind": "fact",
                "text": "Since 2025-07-29 budget is 200.",
                "description": "Budget",
                "evidence_ids": ["source:1"],
                "reason": "Revise budget.",
            },
            {
                "id": "C2",
                "action": "revise",
                "target_ids": ["NO_SUCH_TARGET"],
                "kind": "fact",
                "text": "Owner is infra.",
                "description": "Owner",
                "evidence_ids": ["source:1"],
                "reason": "Revise owner.",
            },
        ]
    })
    with pytest.raises(InvalidInferenceOutputError, match="target_ids may contain only") as caught:
        apply_one_pass_recheck(
            workset,
            reply,
            {"C1": c1, "C2": c2},
            {"C1": {"M1": m1}, "C2": {"M2": m2}},
            AtomicMemoryExtractionInput(evidence=(source,)),
        )
    assert not isinstance(caught.value, UngroundedTimeLiteralError)
