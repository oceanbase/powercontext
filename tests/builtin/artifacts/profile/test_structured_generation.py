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

"""Observable boundaries of structured Profile inference."""

import asyncio
import json
import logging
from contextlib import AsyncExitStack

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.artifacts.profile.models import ProfileAttributeDetail, ProfileSnapshot, ProfileWriteContent
from powercontext.builtin.artifacts.profile.structured import (
    STRUCTURED_PROFILE_OPERATION,
    StructuredProfileOutputError,
    generate_structured,
    profile_evidence,
    structured_input,
)
from powercontext.builtin.dream.generation import dream_profile_context
from powercontext.builtin.evidence.resolver import evidence_id
from powercontext.builtin.inference import InferenceBudgetExceededError, InvalidInferenceOutputError
from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.persistence.sources import StoredSource
from powercontext.builtin.profile_config import AttributeDefinition, field_fingerprints
from powercontext.builtin.runtime import composition
from powercontext.builtin.runtime.config import GenerationRequestBudgetConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY, ContentSource
from powercontext.server.logging import JsonFormatter
from powercontext.sources import SourceMaterialization, SourceRef, SourceSequenceLocator

_FIELDS = {
    "budget": AttributeDefinition(description="Budget", type="integer"),
    "phone": AttributeDefinition(description="Can call?", type="boolean"),
    "city": AttributeDefinition(description="Current city"),
}
_NOOP = {"content": None, "attribute_updates": {}, "remove": [], "evidence": {}}


def _source(position, text):
    return StoredSource(
        ref=SourceRef(source_type="content", source_id=f"source-{position}"),
        value=ContentSource(name=f"source-{position}", materialization=SourceMaterialization.CAPTURED, content=text),
        journal_position=position,
    )


class Generator:
    def __init__(self, output):
        self.output = output

    async def generate(self, value):
        pytest.fail("A structured request must not use the text-only operation")

    async def generate_structured(self, value):
        return self.output


def _generate(current, sources, output, fields=_FIELDS):
    eligible, through, result = asyncio.run(
        generate_structured(Generator(output), sources, current, fields, allow_skip=False)
    )
    assert eligible == sources and through == sources[-1].journal_position
    return result


def _external_profile():
    return ProfileSnapshot(
        content="Old budget was 300.\n",
        attributes={"budget": 411, "phone": False, "city": "hidden-city"},
        field_fingerprints=field_fingerprints(_FIELDS),
        attribute_details={
            "budget": ProfileAttributeDetail(
                origin="external",
                evidence_after=3,
                last_receipt=SourceRef(source_type="content", source_id="private-receipt"),
            ),
            "phone": ProfileAttributeDetail(origin="model"),
            "city": ProfileAttributeDetail(origin="manual", locked=True),
        },
    )


def test_both_model_paths_hide_external_values_and_gate_each_unlocked_key():
    previous = _external_profile()
    sources = (_source(3, "Before unlock"), _source(4, "Call me."))
    regular = structured_input(previous, _FIELDS, sources)
    dream = dream_profile_context(previous, _FIELDS, {evidence_id(item.ref): item for item in sources})
    for context in (regular, dream):
        assert context.fields.keys() == {"budget", "phone"}
        assert context.previous_attributes == {"phone": False}
        payload = context.model_dump_json()
        assert all(fragment not in payload for fragment in ("411", "private-receipt", "hidden-city"))
    assert regular.eligible_evidence == {"budget": ["E2"], "phone": ["E1", "E2"]}
    assert dream.eligible_evidence["budget"] == [evidence_id(sources[1].ref)]
    assert "budget" not in structured_input(previous, _FIELDS, sources[:1]).fields
    updated = _generate(
        previous, sources, {**_NOOP, "attribute_updates": {"budget": 411}, "evidence": {"budget": ["E2"]}}
    )
    assert updated.attribute_details["budget"].origin == "model"
    assert updated.attribute_details["budget"].sources == (profile_evidence(sources[1]),)
    assert updated.attribute_details["budget"].last_receipt == previous.attribute_details["budget"].last_receipt
    assert updated.attribute_details["city"] == previous.attribute_details["city"]


def test_reusing_candidate_evidence_keeps_the_locator_and_recomputes_the_digest():
    source = _source(1, "Budget is 500000")
    original = profile_evidence(source)
    citation = original.model_copy(update={"locator": SourceSequenceLocator(sequence=1), "content_digest": "stale"})
    edit = ProfileWriteContent(attribute_updates={"budget": 500000}, evidence={"budget": (citation,)})
    cited = source.model_copy(update={"ref": edit.evidence["budget"][0]})
    assert profile_evidence(cited) == original.model_copy(update={"locator": citation.locator})


def test_incremental_evidence_refresh_conflict_and_withdrawal():
    a = _source(1, "No calls, no budget")
    b = _source(2, "Budget confirmed at zero")
    c = _source(3, "Unresolved budget discrepancy")
    d = _source(4, "Withdraw my budget")
    first = _generate(
        None,
        (a,),
        {
            **_NOOP,
            "content": "Call policy",
            "attribute_updates": {"budget": 0, "phone": False},
            "evidence": {"budget": ["E1"], "phone": ["E1"]},
        },
    )
    same = {**_NOOP, "content": "Call policy", "attribute_updates": {"budget": 0}, "evidence": {"budget": ["E1"]}}
    second = _generate(first, (b,), same)
    assert second.attributes == first.attributes == {"budget": 0, "phone": False, "city": None}
    assert second.attribute_details["budget"].sources == (profile_evidence(b),)
    assert second.attribute_details["phone"] == first.attribute_details["phone"]
    assert _generate(second, (b,), same) == second
    conflict = _generate(second, (c,), {**same, "attribute_updates": {"budget": None}})
    assert conflict.attributes["budget"] is None
    assert conflict.attribute_details["budget"].reason == "conflict"
    assert conflict.attribute_details["budget"].sources == (profile_evidence(b), profile_evidence(c))
    withdrawn = _generate(
        conflict, (d,), {**_NOOP, "content": "", "remove": ["budget"], "evidence": {"budget": ["E1"]}}
    )
    assert withdrawn.content == ""
    assert withdrawn.attribute_details["budget"].reason == "withdrawn"
    assert withdrawn.attribute_details["budget"].sources == (profile_evidence(d),)
    assert not withdrawn.attribute_details["budget"].locked


def test_unlock_does_not_reinterpret_a_value_retained_under_an_earlier_definition():
    current = _external_profile()
    fields = {**_FIELDS, "city": AttributeDefinition(description="Birthplace")}
    locked = _generate(current, (_source(5, "Other update"),), _NOOP, fields)
    assert locked.attributes["city"] == "hidden-city"
    assert locked.attribute_details["city"].locked
    detail = locked.attribute_details["city"].model_copy(update={"locked": False, "evidence_after": 5})
    unlocked = locked.model_copy(update={"attribute_details": {**locked.attribute_details, "city": detail}})
    assert "city" not in structured_input(unlocked, fields, (_source(6, "No change"),)).previous_attributes
    refreshed = _generate(unlocked, (_source(6, "No change"),), _NOOP, fields)
    assert refreshed.attributes["city"] is None
    assert refreshed.attribute_details["city"].evidence_after == 5
    assert refreshed.attribute_details["city"].origin is None


def test_new_definition_drops_incompatible_analysis_but_preserves_locked_and_external_values():
    current = _external_profile()
    fields = {"phone": AttributeDefinition(description="Number", type="string")}
    value = structured_input(current, fields, (_source(5, "No changes"),))
    assert value.previous_attributes == {} and value.previous_content is None
    result = _generate(current, (_source(5, "No changes"),), _NOOP, fields)
    assert result.content == ""
    assert result.attributes == {"budget": 411, "city": "hidden-city", "phone": None}
    assert result.attribute_details.keys() == {"budget", "city"}


@pytest.mark.parametrize(
    "output",
    [
        {"attribute_updates": {"budget": "bad"}, "evidence": {"budget": ["E1"]}},
        {"attribute_updates": {"city": "bad"}},
        {"content": False, "evidence": {"phone": ["invented"]}},
        {"content": False, "evidence": ["E999"]},
        {"attribute_updates": {"budget": "bad"}, "evidence": ["E1"]},
        '{"evidence":{"phone":["E999"]},"evidence":{}}',
    ],
)
def test_invalid_shape_cannot_hide_forbidden_write_or_out_of_range_evidence(output):
    with pytest.raises(StructuredProfileOutputError):
        asyncio.run(
            generate_structured(
                Generator(output), (_source(3, "old"), _source(4, "new")), _external_profile(), _FIELDS, allow_skip=True
            )
        )


def test_skip_consumes_only_sent_prefix_and_never_applies_to_initial_sources():
    class Limited(Generator):
        async def generate_structured(self, value):
            assert value.fields == _FIELDS
            if len(value.sources) > 1:
                raise InferenceBudgetExceededError(
                    hard_limit_decision(
                        operation=STRUCTURED_PROFILE_OPERATION,
                        dimension="input_tokens",
                        estimated_value=100,
                        limit_value=50,
                        unit="tokens",
                    )
                )
            return self.output

    generator = Limited({
        **_NOOP,
        "content": "discard me",
        "attribute_updates": {"budget": True},
        "evidence": {"budget": ["E1"]},
    })
    window = tuple(_source(i, "input") for i in (3, 4, 5))
    assert asyncio.run(generate_structured(generator, window, None, _FIELDS, allow_skip=True)) == (window[:1], 3, None)
    with pytest.raises(InferenceBudgetExceededError):
        asyncio.run(generate_structured(generator, window, None, _FIELDS, allow_skip=True, shrink=False))
    with pytest.raises(StructuredProfileOutputError):
        asyncio.run(generate_structured(generator, window[:1], None, _FIELDS, allow_skip=True, shrink=False))


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_one_request_and_one_body_free_warning_only_on_complete_invalid_output(finish, monkeypatch, caplog):
    calls = []

    async def respond(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart("private-invalid-output")], finish_reason=finish)

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def run():
        async with AsyncExitStack() as resources:
            profile, *_ = await composition._generation_pipelines(
                InferenceConfig(generation_model="test", generation_max_requests=3),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
                worker_family="profile",
            )
            assert profile is not None
            with pytest.raises(InvalidInferenceOutputError) as caught:
                await generate_structured(
                    profile, (_source(1, "private-input"),), None, _FIELDS, allow_skip=finish == "length"
                )
            assert isinstance(caught.value, StructuredProfileOutputError) == (finish == "stop")

    with caplog.at_level(logging.WARNING, logger="powercontext"):
        asyncio.run(run())
    assert len(calls) == 1
    warnings = [r for r in caplog.records if getattr(r, "event", "") == "profile.invalid_output"]
    if finish == "stop":
        assert len(warnings) == 1
        record = json.loads(JsonFormatter().format(warnings[0]))
        assert record["operation"] == STRUCTURED_PROFILE_OPERATION and record["outcome"] == "blocked"
        assert "private-" not in json.dumps(record)
    else:
        assert not warnings


def test_oversized_definitions_and_one_source_fail_before_dispatch_even_after_internal_records(monkeypatch):
    async def respond(messages, info):
        pytest.fail("A partial field table must not be sent")

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    async def run():
        async with AsyncExitStack() as resources:
            profile, *_ = await composition._generation_pipelines(
                InferenceConfig(
                    generation_model="test",
                    generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=2000),
                ),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
                worker_family="profile",
            )
            assert profile is not None
            note = _source(1, "Skip this note")
            note = note.model_copy(update={"value": note.value.model_copy(update={"working_note": True})})
            fields = {"city": AttributeDefinition(description="City of residence. " * 2000)}
            with pytest.raises(InferenceBudgetExceededError) as caught:
                await generate_structured(profile, (note, _source(2, "New city")), None, fields, allow_skip=True)
            assert caught.value.decision.operation == STRUCTURED_PROFILE_OPERATION
            assert caught.value.requests_sent == 0

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    asyncio.run(run())
