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

"""A single visible source can supply missing citations without a correction request."""

import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    InferenceConfig,
    ListCandidatesRequest,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.sources import SourceSequenceLocator


@pytest.mark.parametrize("family", ["atomic-memory", "experience"])
@pytest.mark.parametrize("multiple", [False, True])
def test_only_ambiguous_missing_citations_spend_a_correction_request(tmp_path, monkeypatch, family, multiple):
    calls = 0

    async def respond(messages, info):
        nonlocal calls
        prompt = next(p.content for message in messages for p in message.parts if isinstance(p, UserPromptPart))
        if prompt == "Reply with one token.":
            return ModelResponse(parts=[TextPart("ok")])
        evidence = json.loads(prompt)["evidence"]
        assert len(evidence) == (2 if multiple else 1)
        calls += 1
        candidate: dict[str, object] = (
            {"kind": "decision", "text": "Cedar uses gzip.", "description": "Cedar compression"}
            if family == "atomic-memory"
            else {
                "proposal": {
                    "situation": "Cedar export",
                    "action": "Used gzip.",
                    "outcome": "Compression verified.",
                    "lesson": "Use gzip for Cedar.",
                }
            }
        )
        if calls > 1:
            candidate["evidence_ids"] = [evidence[-1]["evidence_id"]]
        return ModelResponse(parts=[TextPart(json.dumps({"candidates": [candidate]}))])

    monkeypatch.setattr("pydantic_ai.models.infer_model", lambda *_a, **_kw: FunctionModel(respond))

    async def run():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            draft = ScopeDraft(title="Cedar", summary="Source binding", idempotency_key="cedar")
            scope = (await runtime.scopes.create(draft)).scope_id
            sources = runtime.sources.for_scope(scope)
            if multiple or family == "experience":
                # Only Task Outcomes reach incubation, even in a window with other Sources.
                await sources.capture(
                    CaptureSource(
                        source_id="other",
                        content="Iris uses CSV.",
                        metadata={"kind": "task-outcome" if multiple else "prompt"},
                    )
                )
            receipt = await sources.capture(
                CaptureSource(
                    source_id="cedar",
                    content="Cedar uses gzip. Compression verified.",
                    metadata={"kind": "task-outcome"},
                )
            )
            if family == "atomic-memory":
                assert runtime.atomic_memory is not None
                memory = runtime.atomic_memory.for_scope(scope)
                result = await memory.flush()
                (item,) = (await memory.list()).items
                assert item.artifact.lineage.sources == (
                    receipt.source_ref.model_copy(update={"locator": SourceSequenceLocator(sequence=receipt.sequence)}),
                )
            else:
                result = await runtime.experience.for_scope(scope).incubate()
                (review,) = (
                    await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))
                ).candidates
                assert review.sources == (receipt.source_ref,)
            assert result.current_cursor == receipt.sequence

    asyncio.run(run())
    assert calls == (2 if multiple else 1)


@pytest.mark.parametrize(
    ("candidate_fields", "output_fields"),
    [
        ({"evidence_id": "source:content/iris"}, {}),
        ({}, {"evidence_ids": ["source:content/iris"]}),
        ({"evidence_ids": [], "evidence_id": "source:content/iris"}, {}),
    ],
)
def test_misplaced_experience_citations_reject_the_window_without_a_correction(
    tmp_path, monkeypatch, candidate_fields, output_fields
):
    calls = 0

    async def respond(messages, info):
        nonlocal calls
        prompt = next(p.content for message in messages for p in message.parts if isinstance(p, UserPromptPart))
        if prompt == "Reply with one token.":
            return ModelResponse(parts=[TextPart("ok")])
        calls += 1
        (evidence,) = json.loads(prompt)["evidence"]
        assert evidence["evidence_id"] == "source:content/cedar"
        proposal = {
            "situation": "Cedar export",
            "action": "Used gzip.",
            "outcome": "Compression verified.",
            "lesson": "Use gzip for Cedar.",
        }
        response = {"candidates": [{"proposal": proposal, "evidence_ids": [evidence["evidence_id"]]}]}
        if calls == 1:
            other = {**proposal, "situation": "Iris export", "lesson": "Use UTF-8 for Iris."}
            response["candidates"].append({"proposal": other, **candidate_fields})
            response.update(output_fields)
        return ModelResponse(parts=[TextPart(json.dumps(response))])

    monkeypatch.setattr("pydantic_ai.models.infer_model", lambda *_a, **_kw: FunctionModel(respond))

    async def run():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'citations.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            draft = ScopeDraft(title="Cedar", summary="Source binding", idempotency_key="cedar")
            scope = (await runtime.scopes.create(draft)).scope_id
            sources = runtime.sources.for_scope(scope)
            await sources.capture(CaptureSource(source_id="iris", content="Use UTF-8.", metadata={"kind": "prompt"}))
            receipt = await sources.capture(
                CaptureSource(source_id="cedar", content="Cedar uses gzip.", metadata={"kind": "task-outcome"})
            )
            experience = runtime.experience.for_scope(scope)
            inbox = runtime.review.for_scope(scope)
            request = ListCandidatesRequest(family="experience")
            with pytest.raises(InvalidInferenceOutputError):
                await experience.incubate()
            assert calls == 1
            assert not (await inbox.list(request)).candidates

            replay = await experience.incubate()
            assert replay.previous_cursor == 0
            assert replay.current_cursor == receipt.sequence
            (candidate,) = (await inbox.list(request)).candidates
            assert candidate.sources == (receipt.source_ref,)

    asyncio.run(run())
