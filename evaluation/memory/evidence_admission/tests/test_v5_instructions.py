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

from __future__ import annotations

import asyncio
import hashlib
import json

import httpx
import openai
import pytest
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionInput,
    atomic_memory_extraction_instructions,
)
from powercontext.builtin.artifacts.memory.prompts import MemoryExtractionProfile
from typer.testing import CliRunner

from powercontext_eval_evidence_admission import cli, runner
from powercontext_eval_evidence_admission.manifests import EvaluationError, load_suite
from powercontext_eval_evidence_admission.report import code_identity

HISTORICAL_SENTENCE = "Each candidate must cite one or more supplied evidence_ids and contain self-contained kind/text."
CURRENT_SENTENCE = "Each candidate must cite one or more supplied evidence_ids and contain kind, text and description."
HISTORICAL_RULE = "Cite only full top-level evidence_id values in evidence_ids; use self-contained kind/text."
CURRENT_RULE = "Cite only full top-level evidence_id values in evidence_ids; include kind, text and description."


def test_v5_current_runtime_instructions_apply_citation_rule_and_preserve_other_guidance():
    suite = load_suite(experiment_version="v5")
    native = atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING)
    assert native.count(CURRENT_SENTENCE) == 1
    instructions = runner.instructions_for(suite)
    assert instructions == native.replace(CURRENT_SENTENCE, CURRENT_RULE)
    assert CURRENT_RULE in instructions and CURRENT_SENTENCE not in instructions
    assert len(instructions) <= len(native)
    assert code_identity(suite)["instruction_hash"] == hashlib.sha256(instructions.encode()).hexdigest()


def test_v5_historical_instructions_remain_byte_exact(historical_budget_context):
    suite = load_suite(experiment_version="v5")
    expected = historical_budget_context.replace(HISTORICAL_SENTENCE, HISTORICAL_RULE)
    assert runner.instructions_for(suite).encode() == expected.encode()


@pytest.mark.parametrize(
    "instructions",
    [
        "Unsupported synthetic prompt containing PRIVATE_SENTINEL.",
        HISTORICAL_SENTENCE + "\n" + HISTORICAL_SENTENCE,
        CURRENT_SENTENCE + "\n" + CURRENT_SENTENCE,
        HISTORICAL_SENTENCE + "\n" + CURRENT_SENTENCE,
    ],
    ids=["missing", "duplicate-historical", "duplicate-current", "ambiguous"],
)
def test_v5_rejects_unsupported_or_ambiguous_instructions(monkeypatch, instructions):
    monkeypatch.setattr(runner, "INSTRUCTIONS", instructions)
    with pytest.raises(EvaluationError, match="^v5_citation_instruction_mismatch$"):
        runner.instructions_for(load_suite(experiment_version="v5"))


@pytest.mark.parametrize("version", ["v1", "v2", "v3", "v4"])
def test_other_versions_keep_their_instructions(version):
    suite = load_suite(experiment_version=version)
    expected = (
        f"{runner.INSTRUCTIONS}\n{runner.CITATION_RULES}" if suite.experiment.citation_protocol else runner.INSTRUCTIONS
    )
    assert runner.instructions_for(suite) == expected


@pytest.mark.parametrize("boundary", ["live-generator", "run-smoke"])
def test_v5_invalid_prompt_is_rejected_before_provider_setup(monkeypatch, tmp_path, boundary):
    monkeypatch.setattr(runner, "INSTRUCTIONS", "Unsupported synthetic prompt containing PRIVATE_SENTINEL.")
    monkeypatch.setenv("EVIDENCE_TEST_KEY", "synthetic-unused-key")

    def unexpected_client(**kwargs):
        pytest.fail("Invalid instructions must be rejected before provider setup")

    monkeypatch.setattr(openai, "DefaultAsyncHttpxClient", unexpected_client)
    if boundary == "live-generator":

        async def scenario():
            async with cli.live_generator(
                load_suite(experiment_version="v5"),
                cli.Provider.OPENAI,
                "synthetic-model",
                "EVIDENCE_TEST_KEY",
                "https://example.invalid/v1",
                1,
            ):
                pytest.fail("Invalid instructions cannot yield a live generator")

        with pytest.raises(EvaluationError, match="^v5_citation_instruction_mismatch$"):
            asyncio.run(scenario())
    else:
        result = CliRunner().invoke(
            cli.app,
            [
                "run-smoke",
                "--experiment-version",
                "v5",
                "--provider",
                "openai-compatible",
                "--model",
                "synthetic-model",
                "--token-env",
                "EVIDENCE_TEST_KEY",
                "--base-url",
                "https://example.invalid/v1",
                "--max-requests",
                "8",
                "--output-dir",
                str(tmp_path / "public"),
                "--audit-dir",
                str(tmp_path / "private"),
            ],
        )
        assert isinstance(result.exception, EvaluationError)
        assert str(result.exception) == "v5_citation_instruction_mismatch"
        assert "PRIVATE_SENTINEL" not in result.output
        assert not (tmp_path / "public").exists() and not (tmp_path / "private").exists()


def test_v5_sdk_request_uses_the_budgeted_and_hashed_instructions(monkeypatch):
    suite = load_suite(experiment_version="v5")
    requests = []

    def response(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "id": "synthetic-response",
                "object": "chat.completion",
                "created": 0,
                "model": "synthetic-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"candidates":[]}'},
                    }
                ],
                "usage": {"prompt_tokens": 17, "completion_tokens": 11, "total_tokens": 28},
            },
        )

    monkeypatch.setenv("EVIDENCE_TEST_KEY", "synthetic-unused-key")
    monkeypatch.setattr(
        openai,
        "DefaultAsyncHttpxClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(response), **kwargs),
    )

    async def scenario():
        async with cli.live_generator(
            suite, cli.Provider.OPENAI, "synthetic-model", "EVIDENCE_TEST_KEY", "https://example.invalid/v1", 1
        ) as generator:
            result = await generator.generate(AtomicMemoryExtractionInput(evidence=()))
            assert result.output.candidates == ()

    asyncio.run(scenario())
    assert len(requests) == 1
    instructions = runner.instructions_for(suite)
    sent = [m["content"] for m in requests[0]["messages"] if m["role"] in {"system", "developer"}]
    assert sent.count(instructions) == 1
    assert all(CURRENT_SENTENCE not in text for text in sent)
    assert CURRENT_RULE in instructions
    assert code_identity(suite)["instruction_hash"] == hashlib.sha256(instructions.encode()).hexdigest()


@pytest.mark.parametrize("arm", load_suite(experiment_version="v5").experiment.arms)
def test_v5_preserves_current_runtime_selection_and_cost_bounds(arm):
    original = load_suite(experiment_version="v3")
    revised = load_suite(experiment_version="v5")
    cases = [
        case
        for case in original.cases
        if case.case_id in {"small-complete", "single-source-overflow", "many-source-overflow"}
    ]

    async def scenario():
        for case in cases:
            for budget in revised.experiment.budgets:
                before = await runner.run_sample(original, case, arm, budget, 0)
                after = await runner.run_sample(revised, case, arm, budget, 0)
                assert after.preparation == before.preparation
                assert after.window_attempts == before.window_attempts
                assert after.status == before.status and after.completeness == before.completeness
                assert [s.model_dump(exclude={"evidence_id"}) for s in after.supports] == [
                    s.model_dump(exclude={"evidence_id"}) for s in before.supports
                ]
                assert after.metrics.selection_prepared_tokens_total == before.metrics.prepared_tokens_total
                assert after.metrics.prepared_tokens_total <= after.metrics.selection_prepared_tokens_total
                assert after.metrics.prepared_tokens <= budget

    asyncio.run(scenario())
