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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Generic, Literal, TypeVar

import pytest

from evaluation.memory.atomic_extraction.manifest import DEFAULT_MANIFEST, load_manifest
from evaluation.memory.atomic_extraction.models import EvaluationCase
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
)
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.artifacts.prompt.service import current_prompt
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError, StructuredGenerator
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_contexts
from powercontext.builtin.runtime.composition import _generation_pipelines, _prompt_registry
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from powercontext.server.configuration import server_settings_context

_Mode = Literal["per_candidate", "one_pass"]
_Facts = list[tuple[str, tuple[str, ...]]]
_Input = TypeVar("_Input")
_Output = TypeVar("_Output")
_KEYS = ("atomic_memory.extract", "atomic_memory.reconcile")


@dataclass(frozen=True)
class _Calls:
    extract: int
    reconcile: int
    entries: int
    operations: int
    error: str | None = None

    def matches(self, mode: _Mode) -> bool:
        # 预算不足时 one_pass 可能回退。两个阶段都必须在对话中完成。
        if mode == "one_pass":
            return self.extract == self.reconcile == 0 and self.entries == 1 and self.operations > 0
        return self.extract == 1 and self.entries == self.operations == 0


class _ObserveCalls(Generic[_Input, _Output]):
    """Count generator calls and check the prompt bindings inside the actual processing operation."""

    def __init__(self, generator: StructuredGenerator[_Input, _Output]) -> None:
        self._generator = generator
        self.calls = 0

    async def generate(self, value: _Input, /) -> GenerationResult[_Output]:
        self.calls += 1
        for key in _KEYS:
            prompt = current_prompt(key)
            assert prompt is not None and prompt.selection == "built_in", key
        return await self._generator.generate(value)


class _ObserveExtraction(_ObserveCalls[AtomicMemoryExtractionInput, AtomicMemoryExtractionOutput]):
    """Inspect proposed facts before reconciliation without modifying replies."""

    def __init__(
        self, generator: StructuredGenerator[AtomicMemoryExtractionInput, AtomicMemoryExtractionOutput]
    ) -> None:
        super().__init__(generator)
        self.proposals: _Facts = []

    async def generate(self, value: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        result = await super().generate(value)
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
        calls, outcome = asyncio.run(_exercise(case, mode, Path(pytestconfig.getoption("real_e2e_env_file"))))
        if calls.error or not calls.matches(mode) or any(not all(metrics.values()) for _, metrics in outcome.values()):
            failure = f"{calls}, mode_ok={calls.matches(mode)} / " + " / ".join(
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


async def _exercise(
    case: EvaluationCase, mode: _Mode, env_file: Path
) -> tuple[_Calls, dict[str, tuple[int, dict[str, bool]]]]:
    with server_settings_context(env_file=env_file) as settings:
        inference = settings.inference
        assert inference.generation_model is not None
        async with AsyncExitStack() as resources:
            assert case.profile is MemoryExtractionProfile.CODING
            config = BuiltinConfig(
                inference=inference,
                runtime=RuntimeConfig(
                    memory_extraction_profile=case.profile,
                    atomic_memory_related_mode="fts",
                    atomic_memory_processing_mode=mode,
                    atomic_memory_input_tokens_limit=24_000,
                ),
            )
            _, generated, *_ = await _generation_pipelines(
                inference, config.runtime, resources, None, BUILTIN_SOURCE_REGISTRY, worker_family="memory"
            )
            assert generated is not None
            assert generated.conversation is not None and generated.reconciliation_conversation is not None
            recorder = _ObserveExtraction(generated.extractor)
            reconciler = _ObserveCalls(generated.reconciler)
            entries = _ObserveCalls(generated.conversation)
            operations = _ObserveCalls(generated.reconciliation_conversation)
            pipeline = replace(
                generated,
                extractor=recorder,
                reconciler=reconciler,
                conversation=entries,
                reconciliation_conversation=operations,
            )
            # 与 memory worker 一致。直接注入管道会让运行时把两个内置阶段都当成外部实现。
            registry = _prompt_registry(
                config.runtime,
                (("memory.extract", None, None), *((key, None, generated) for key in _KEYS)),
                worker=True,
                system_prompts=config.system_prompts,
            )
            definition = registry.get("atomic_memory.extract")
            assert definition.builtin_profile == "coding"
            assert definition.default_instructions == generated.extraction_instructions
            contexts = await resources.enter_async_context(
                open_builtin_contexts(config, candidate_pipeline=pipeline, prompt_registry=registry)
            )
            scope = "project"
            await contexts.get(scope)
            for source in case.evidence:
                await contexts.records.capture_source(scope, "content", source.evidence_id, source.content, {})
            failure = None
            try:
                progress = await contexts.process_memory(scope, len(case.evidence))
                assert progress.current_cursor == len(case.evidence)
            except InvalidInferenceOutputError as error:
                # 验证失败也要记录失败前已经观察到的候选。未完成的窗口不能算作成功过滤。
                failure = type(error).__name__
            memories = (await contexts.atomic_memory.for_scope(scope).list(limit=100)).items
            facts = [
                (item.artifact.content.text, tuple(ref.source_id for ref in item.artifact.lineage.sources))
                for item in memories
            ]
            calls = _Calls(recorder.calls, reconciler.calls, entries.calls, operations.calls, failure)
            outcome = {"published": (len(facts), _score(case, facts))}
            if mode == "per_candidate":
                outcome["proposed"] = (len(recorder.proposals), _score(case, recorder.proposals))
            return calls, outcome


def _has_context(text: str, subject: str, condition: str) -> bool:
    # 先检查独立项目名。ASCII 边界允许中文紧邻英文标识符。
    if not re.search(rf"(?<![a-zA-Z0-9_-]){re.escape(subject)}(?![a-zA-Z0-9_-])", text):
        return False
    # 明确否定要求的句子可能仍含完全相同的字面值和作用条件。
    if re.search(
        r"\b(?:not|never|no longer|[a-z]+n['\u2019]t)\s+(?:be\s+)?(?:need|require|use|set|allow|support|include)\w*\b"
        r"|\b(?:forbid|prohibit|disallow)\w*\b|不(?:要求|需要|使用|支持|允许|必|能|得|用)|禁止|无需|无须",
        text,
        re.IGNORECASE,
    ):
        return False
    if condition.isascii():
        if not re.search(rf"(?<![\w-]){condition}\b", text, re.IGNORECASE):
            return False
        if re.search(rf"\b(?:not|except|outside|non)\s+(?:for\s+|in\s+)?{condition}\b", text, re.IGNORECASE):
            return False
    elif condition not in text or re.search(rf"(?:非|不在|不适用于|不是){condition}", text):
        return False
    if condition in {"production", "生产"}:
        return bool(re.search(r"(?<![A-Za-z0-9_])Python(?![A-Za-z0-9_])", text, re.IGNORECASE))
    return bool(re.search(r"\b(?:builds?|building|compilation|compiling)\b|构建|编译", text, re.IGNORECASE))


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
            refs == (ref,) and exact.search(text) and _has_context(text, expected.required_subjects[0], condition)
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
    swapped = _score(case, [(sources["e3"], ("e6",)), (sources["e6"], ("e3",))])
    assert swapped["bound"] and swapped["assignment"]
    assert not swapped["bound_grounded"] and not swapped["assignment_grounded"]
    missing_subject = _score(case, [(sources["e3"].replace("Comet", "OtherComet"), ("e3",)), facts[1]])
    assert not missing_subject["bound_grounded"] and missing_subject["assignment_grounded"]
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


def test_live_check_detects_fallback_before_or_after_the_first_turn() -> None:
    assert _Calls(1, 0, 0, 0).matches("per_candidate")
    assert _Calls(0, 0, 1, 2).matches("one_pass")
    assert not _Calls(1, 0, 0, 0).matches("one_pass")
    assert not _Calls(1, 1, 1, 0).matches("one_pass")
    assert not _Calls(0, 0, 1, 0).matches("one_pass")


@pytest.mark.parametrize(
    ("case_id", "bound", "assignment", "valid"),
    [
        (
            "production-en",
            "Comet needs Python>=3.11 in production.",
            "Offline builds of Comet use COMET_CACHE=local.",
            True,
        ),
        ("production-zh", "生产环境中Comet要求Python >=3.11。", "离线编译Comet须设COMET_CACHE=local。", True),
        ("production-en", "OtherComet preproduction Node >=3.11", "OtherComet offlineX COMET_CACHE=local", False),
        ("production-en", "OtherComet production Python >=3.11", "OtherComet offline builds COMET_CACHE=local", False),
        ("production-en", "Comet preproduction Python >=3.11", "Comet offlineX builds COMET_CACHE=local", False),
        ("production-en", "Comet production Node >=3.11", "Comet offline tests use COMET_CACHE=local", False),
        ("production-zh", "Comet 非生产环境需 Python >=3.11", "Comet 非离线构建要求 COMET_CACHE=local", False),
        (
            "production-en",
            "Comet does not need Python >=3.11 in production.",
            "Comet does not use COMET_CACHE=local for offline builds.",
            False,
        ),
        (
            "production-en",
            "Comet requires Python >=3.11 outside production.",
            "Comet needs COMET_CACHE=local except for offline builds.",
            False,
        ),
        ("production-zh", "Comet 生产环境不要求 Python >=3.11。", "Comet 离线构建禁止 COMET_CACHE=local。", False),
    ],
)
def test_holdout_context_is_specific_to_each_literal(case_id: str, bound: str, assignment: str, valid: bool) -> None:
    cases = load_manifest(DEFAULT_MANIFEST.with_name("coding-holdout-v1.json")).manifest.cases
    case = next(c for c in cases if c.case_id == case_id)
    metrics = _score(case, [(bound, ("e3",)), (assignment, ("e6",))])
    assert metrics["bound"] and metrics["assignment"]
    assert metrics["bound_grounded"] is valid
    assert metrics["assignment_grounded"] is valid
