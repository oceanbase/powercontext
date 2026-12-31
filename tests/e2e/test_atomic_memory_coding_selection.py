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

"""Verify the model-facing selection policy and the saved fact in both processing modes."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Literal

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from powercontext.builtin.artifacts.atomic_memory.extraction import atomic_memory_extraction_instructions
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.composition import open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.configuration import server_settings_context

Mode = Literal["per_candidate", "one_pass"]
LOCAL = "My current machine runs Python 3.9 in /tmp/checkout-1."
CONSTRAINT = "The Atlas release policy requires Python >=3.11 for Linux runners."


async def _check_mixed_sources(
    tmp_path: Path, mode: Mode, inference: InferenceConfig, observation: str, caplog: pytest.LogCaptureFixture
) -> str:
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'selection.db'}"),
        inference=inference,
        runtime=RuntimeConfig(atomic_memory_related_mode="fts", atomic_memory_processing_mode=mode),
    )
    async with open_builtin_runtime(config) as runtime:
        assert runtime.scopes is not None and runtime.atomic_memory is not None
        scope = await runtime.scopes.create(
            ScopeDraft(title="Atlas", summary="Release policy", idempotency_key="atlas")
        )
        sources = runtime.sources.for_scope(scope.scope_id)
        for key, text in (("machine", observation), ("policy", CONSTRAINT)):
            await sources.capture(CaptureSource(source_id=key, content=text, metadata={}))
        with caplog.at_level(logging.INFO, logger="powercontext.builtin.runtime.atomic_memory_processing"):
            assert (await runtime.atomic_memory.for_scope(scope.scope_id).flush(limit=2)).processed
        # A window over budget can succeed after falling back to per-candidate extraction.
        outcomes = [
            getattr(record, "outcome", None)
            for record in caplog.records
            if getattr(record, "event", None) == "atomic_memory.one_pass"
        ]
        if mode == "one_pass" and "success" not in outcomes:
            pytest.fail("one_pass did not complete the window, check the generation input budget", pytrace=False)

    async with open_builtin_runtime(config) as reopened:
        assert reopened.atomic_memory is not None
        records = (await reopened.atomic_memory.for_scope(scope.scope_id).list()).items
        assert len(records) == 1, "expected only the release policy"
        record = records[0].artifact
        assert {source.source_id for source in record.lineage.sources} == {"policy"}, "unexpected Source citation"
        text = record.content.text
        assert all(term in text for term in ("Atlas", "Python >=3.11", "Linux")), "release constraint lost qualifiers"
        saved = (text, record.content.description or "")
        assert not any(term in field for field in saved for term in ("3.9", "3.12", "checkout-")), (
            "machine observation retained"
        )
        return text


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_coding_selection_preserves_only_the_constraint_and_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode, caplog: pytest.LogCaptureFixture
) -> None:
    policy = atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING)
    seen: list[str] = []
    citation: list[str] = []

    def respond(messages, info) -> ModelResponse:
        # A controlled model exercises prompt delivery and publication. The live evaluation tests actual selection.
        payload = next(
            json.loads(part.content.split("\n", 1)[0])
            for message in reversed(messages)
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, str)
        )
        if "evidence" in payload and "proposal" not in payload:
            seen.append(info.instructions)
            evidence = payload["evidence"]
            assert LOCAL in json.dumps(evidence)
            citation[:] = [item["evidence_id"] for item in evidence if CONSTRAINT in json.dumps(item)]
            assert len(citation) == 1
        fact = {"kind": "constraint", "text": CONSTRAINT, "description": "Atlas release runtime"}
        if "existing_memories" in payload:
            result = {
                "operations": [
                    {
                        "action": "create",
                        "target_ids": [],
                        **fact,
                        "evidence_ids": citation,
                        "reason": "Retain the release requirement.",
                    }
                ]
            }
        elif "proposal" in payload:
            result = {
                "action": "create",
                "content": fact,
                "compared_ids": [],
                "evidence_ids": citation,
                "reason": "Retain the release requirement.",
            }
        elif mode == "one_pass":
            result = {"items": [{"memory": "Atlas policy", "details": [CONSTRAINT], "query": "Atlas Linux runtime"}]}
        else:
            result = {"candidates": [{**fact, "evidence_ids": citation}]}
        return ModelResponse(parts=[TextPart(json.dumps(result))])

    model = FunctionModel(respond)

    async def open_model(*args, **kwargs):
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)
    stored = asyncio.run(
        _check_mixed_sources(tmp_path, mode, InferenceConfig(generation_model="test:coding"), LOCAL, caplog)
    )
    assert stored == CONSTRAINT
    assert seen and all(policy in instructions for instructions in seen)


@pytest.mark.real_e2e
@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
@pytest.mark.parametrize(
    "observation", [LOCAL, "My current machine runs Python 3.12 in /tmp/checkout-2."], ids=["older", "newer"]
)
def test_live_coding_selection_across_checkouts(
    tmp_path: Path, pytestconfig: pytest.Config, mode: Mode, observation: str, caplog: pytest.LogCaptureFixture
) -> None:
    if not pytestconfig.getoption("run_real_e2e"):
        pytest.skip("requires --run-real-e2e and an explicitly configured provider")
    try:
        with (
            caplog.filtering(logging.Filter("powercontext.builtin.runtime.atomic_memory_processing")),
            server_settings_context(env_file=Path(pytestconfig.getoption("real_e2e_env_file"))) as settings,
        ):
            asyncio.run(_check_mixed_sources(tmp_path, mode, settings.inference, observation, caplog))
    except Exception as error:
        # Provider errors can contain request bodies or credentials.
        pytest.fail(f"live coding selection failed for {mode} ({type(error).__name__})", pytrace=False)
