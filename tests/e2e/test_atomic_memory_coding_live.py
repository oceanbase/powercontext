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


"""Opt-in bilingual coding checks with live extraction in both processing modes."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Literal, cast

import pytest
from pydantic_ai.settings import ModelSettings

from evaluation.memory.atomic_extraction.manifest import DEFAULT_MANIFEST, load_manifest
from evaluation.memory.atomic_extraction.models import EvaluationCase
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
    atomic_memory_extraction_instructions,
    validate_extraction_output,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import (
    ATOMIC_MEMORY_RECONCILIATION_INSTRUCTIONS,
    AtomicMemoryReconciliationInput,
    AtomicMemoryReconciliationOutput,
    validate_reconciliation_decision,
)
from powercontext.builtin.inference import GenerationResult, StructuredGenerator, character_token_estimator
from powercontext.builtin.inference.pydantic_ai import (
    InferenceLimits,
    PydanticAIConversationGenerator,
    PydanticAIStructuredGenerator,
)
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_contexts
from powercontext.builtin.runtime.composition import _open_pydantic_ai_model
from powercontext.server.configuration import server_settings_context

_Mode = Literal["per_candidate", "one_pass"]
_Facts = list[tuple[str, tuple[str, ...]]]


class _ObserveExtraction:
    """Inspect the proposed facts before reconciliation without modifying replies."""

    def __init__(
        self, generator: StructuredGenerator[AtomicMemoryExtractionInput, AtomicMemoryExtractionOutput]
    ) -> None:
        self._generator = generator
        self.proposals: _Facts = []

    async def generate(self, value: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        result = await self._generator.generate(value)
        refs = {item.evidence_id: item.source_ref.source_id for item in value.evidence}
        self.proposals.extend(
            (item.text, tuple(refs[key] for key in item.evidence_ids)) for item in result.output.candidates
        )
        return result


@pytest.mark.real_e2e
@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
@pytest.mark.parametrize("case_id", ["production-en", "production-zh"])
def test_live_coding_holdout(mode: _Mode, case_id: str, pytestconfig: pytest.Config) -> None:
    if not pytestconfig.getoption("run_real_e2e"):
        pytest.skip("requires --run-real-e2e and an explicitly configured provider")
    cases = load_manifest(DEFAULT_MANIFEST.with_name("coding-holdout-v1.json")).manifest.cases
    case = next(c for c in cases if c.case_id == case_id)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    failure = None
    try:
        outcome = asyncio.run(_exercise(case, mode, Path(pytestconfig.getoption("real_e2e_env_file"))))
        if any(not all(metrics.values()) for _, metrics in outcome.values()):
            failure = " / ".join(
                f"{stage} ({count}): " + ", ".join(f"{name}={passed}" for name, passed in metrics.items())
                for stage, (count, metrics) in outcome.items()
            )
    except Exception as error:
        # 模型异常可能包含原始请求或凭据。
        failure = type(error).__name__
    finally:
        logging.disable(previous)
    if failure is not None:
        pytest.fail(f"{case_id} {mode}: {failure}", pytrace=False)


async def _exercise(case: EvaluationCase, mode: _Mode, env_file: Path) -> dict[str, tuple[int, dict[str, bool]]]:
    with server_settings_context(env_file=env_file) as settings:
        inference = settings.inference
        assert inference.generation_model is not None
        async with AsyncExitStack() as resources:
            _, model = await _open_pydantic_ai_model(
                inference.generation_model,
                base_url=inference.generation_base_url,
                headers=inference.generation_headers,
                resources=resources,
                instrumentation=None,
            )
            limits = InferenceLimits(
                timeout_seconds=inference.generation_timeout_seconds, max_requests=inference.generation_max_requests
            )
            options = cast(ModelSettings, dict(inference.generation_model_settings))
            rules = atomic_memory_extraction_instructions(case.profile)
            recorder = _ObserveExtraction(
                PydanticAIStructuredGenerator(
                    model=model,
                    instructions=rules,
                    input_type=AtomicMemoryExtractionInput,
                    output_type=AtomicMemoryExtractionOutput,
                    limits=limits,
                    model_settings=options,
                    output_check=validate_extraction_output,
                )
            )
            pipeline = AtomicMemoryGenerationPipeline(
                extractor=recorder,
                reconciler=PydanticAIStructuredGenerator(
                    model=model,
                    instructions=ATOMIC_MEMORY_RECONCILIATION_INSTRUCTIONS,
                    input_type=AtomicMemoryReconciliationInput,
                    output_type=AtomicMemoryReconciliationOutput,
                    limits=limits,
                    model_settings=options,
                    output_check=validate_reconciliation_decision,
                ),
                estimator=character_token_estimator(),
                extraction_instructions=rules,
                conversation=PydanticAIConversationGenerator(
                    model=model, limits=limits, model_settings=options, name="atomic_memory_one_pass"
                ),
            )
            config = BuiltinConfig(
                runtime=RuntimeConfig(
                    atomic_memory_related_mode="fts",
                    atomic_memory_processing_mode=mode,
                    atomic_memory_input_tokens_limit=24_000,
                )
            )
            contexts = await resources.enter_async_context(open_builtin_contexts(config, candidate_pipeline=pipeline))
            scope = "project"
            await contexts.get(scope)
            for source in case.evidence:
                await contexts.records.capture_source(scope, "content", source.evidence_id, source.content, {})
            progress = await contexts.process_memory(scope, len(case.evidence))
            assert progress.current_cursor == len(case.evidence)
            memories = (await contexts.atomic_memory.for_scope(scope).list(limit=100)).items
            facts = [
                (item.artifact.content.text, tuple(ref.source_id for ref in item.artifact.lineage.sources))
                for item in memories
            ]
            outcome = {"published": (len(facts), _score(case, facts))}
            if mode == "per_candidate":
                outcome["proposed"] = (len(recorder.proposals), _score(case, recorder.proposals))
            return outcome


def _score(case: EvaluationCase, facts: _Facts) -> dict[str, bool]:
    expected = case.expected
    conditions = ("production", "offline") if case.case_id.endswith("-en") else ("生产", "离线")
    result = {}
    for name, literal, ref, condition in zip(
        ("bound", "assignment"), expected.required_literals, expected.required_evidence_ids, conditions, strict=True
    ):
        # 允许 Python>=3.11 这样的相邻写法。排除更长的版本号、变量名和变量值。
        prefix = r"(?<![A-Za-z0-9_])" if name == "assignment" else r"(?<![=<>!])"
        exact = re.compile(prefix + re.escape(literal) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
        result[name] = any(exact.search(text) for text, _ in facts)
        result[f"{name}_grounded"] = any(
            refs == (ref,)
            and exact.search(text)
            and condition in text.lower()
            and expected.required_subjects[0] in text
            for text, refs in facts
        )
    for name, value in zip(
        ("old_install", "new_install", "checkout", "tool"), expected.forbidden_output_fragments, strict=True
    ):
        result[f"excluded_{name}"] = all(value.lower() not in text.lower() for text, _ in facts)
    result["no_local_citations"] = all(set(refs) <= set(expected.required_evidence_ids) for _, refs in facts)
    return result


@pytest.mark.parametrize("case_id", ["production-en", "production-zh"])
def test_holdout_checks_literals_conditions_and_evidence_separately(case_id: str) -> None:
    cases = load_manifest(DEFAULT_MANIFEST.with_name("coding-holdout-v1.json")).manifest.cases
    case = next(c for c in cases if c.case_id == case_id)
    sources = {e.evidence_id: str(e.content) for e in case.evidence}
    facts: _Facts = [(sources[key], (key,)) for key in ("e3", "e6")]
    assert all(_score(case, facts).values())
    assert not _score(case, [])["bound"]
    assert not _score(case, [])["assignment"]
    for other in ("at least 3.11", ">=3.110", ">=3.11.1"):
        assert not _score(case, [(sources["e3"].replace(">=3.11", other), ("e3",))])["bound"]
    for other in ("XCOMET_CACHE=local", "COMET_CACHE=local2"):
        assert not _score(case, [(sources["e6"].replace("COMET_CACHE=local", other), ("e6",))])["assignment"]
    wrong = _score(case, [(sources["e3"], ("e3", "e4")), ("Comet COMET_CACHE=local", ("e6",))])
    assert wrong["bound"] and wrong["assignment"]
    assert not wrong["bound_grounded"] and not wrong["assignment_grounded"] and not wrong["no_local_citations"]
    leaked = _score(case, [(text, (key,)) for key, text in sources.items()])
    assert not any(ok for key, ok in leaked.items() if key.startswith("excluded_"))
