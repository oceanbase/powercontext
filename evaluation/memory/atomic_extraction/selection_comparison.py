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
"""Compare the coding prompt of the PR base with the current one on the predeclared selection cases."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    atomic_memory_extraction_instructions,
    atomic_memory_extraction_instructions_version,
    validate_extraction_output,
    validated_candidates,
)
from powercontext.builtin.artifacts.atomic_memory.one_pass import (
    apply_one_pass_operations,
    one_pass_instructions,
    parse_one_pass_entries,
    render_existing_memories,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryWindowWorkset
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.inference import InferenceUsage
from powercontext.builtin.inference.models import ConversationTurn, combine_inference_usage
from powercontext.builtin.inference.pydantic_ai import (
    InferenceLimits,
    PydanticAIConversationGenerator,
    PydanticAIStructuredGenerator,
)
from powercontext.builtin.runtime.composition import _open_pydantic_ai_model
from powercontext.server.configuration import server_settings_context

from .coding_selection import LoadedSelectionCases, SelectionCase, SelectionScore, score_selection
from .models import CandidateObservation, CaseObservation, ProviderRunIdentity
from .runner import extraction_input, prepare_output_directory, provider_run_identity

COMPARISON_RUN_SCHEMA = "powercontext.coding-selection-run.v2"
COMPARISON_REPORT_SCHEMA = "powercontext.coding-selection-report.v2"
BASELINE_PROMPT = Path(__file__).resolve().parent / "prompts" / "powercontext.atomic-memory.extract.coding.v4.txt"
Mode = Literal["per_candidate", "one_pass"]
Arm = Literal["baseline", "candidate"]
MODES: tuple[Mode, ...] = ("per_candidate", "one_pass")
ARMS: tuple[Arm, ...] = ("baseline", "candidate")
# A wrong key or an unreachable provider fails every request; stop instead of waiting for each timeout.
_MAX_CONSECUTIVE_FAILURES = 5


class SelectionPrompt(BaseModel):
    """Identity of one compared prompt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    builtin_version: str = Field(min_length=1)
    instructions_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The complete one-pass instructions around the prompt, which can differ for another prompt text.
    one_pass_instructions_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ComparisonRunManifest(BaseModel):
    """Everything both prompts share, and the identity of each prompt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["powercontext.coding-selection-run.v2"] = COMPARISON_RUN_SCHEMA
    run_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    started_at: AwareDatetime
    dataset_version: str
    dataset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    modes: tuple[Mode, ...] = Field(min_length=1)
    repeat: int = Field(ge=1)
    prompts: dict[Arm, SelectionPrompt]
    provider: ProviderRunIdentity


class ComparisonObservation(BaseModel):
    """One private reply. Candidate text must not enter the report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Mode
    arm: Arm
    repeat: int = Field(ge=1)
    result: CaseObservation

    @property
    def key(self) -> tuple[str, str, int, str]:
        return self.mode, self.arm, self.repeat, self.result.case_id


@dataclass(frozen=True)
class _Prompt:
    instructions: str
    identity: SelectionPrompt


def comparison_prompts(baseline: Path = BASELINE_PROMPT) -> dict[Arm, _Prompt]:
    """Read the PR-base prompt, named after its version, and the current built-in coding prompt."""

    try:
        # The file ends with one newline that is not part of the prompt.
        previous = baseline.read_text(encoding="utf-8").removesuffix("\n")
    except (OSError, UnicodeError) as error:
        raise ValueError(f"cannot read the baseline prompt: {baseline}") from error  # noqa: TRY003
    profile = MemoryExtractionProfile.CODING
    prompts: dict[Arm, _Prompt] = {
        "baseline": _prompt(baseline.stem, previous),
        "candidate": _prompt(
            atomic_memory_extraction_instructions_version(profile), atomic_memory_extraction_instructions(profile)
        ),
    }
    if prompts["baseline"].instructions == prompts["candidate"].instructions:
        raise ValueError("the baseline and the current coding prompt are identical; there is nothing to compare")  # noqa: TRY003
    return prompts


def _prompt(version: str, instructions: str) -> _Prompt:
    digest, one_pass_digest = (
        sha256(text.encode()).hexdigest() for text in (instructions, one_pass_instructions(instructions))
    )
    return _Prompt(
        instructions,
        SelectionPrompt(
            builtin_version=version, instructions_sha256=digest, one_pass_instructions_sha256=one_pass_digest
        ),
    )


async def run_selection_comparison(
    *,
    loaded: LoadedSelectionCases,
    env_file: Path,
    output_directory: Path,
    run_id: str,
    repeat: int,
    modes: Sequence[Mode] = MODES,
    baseline: Path = BASELINE_PROMPT,
) -> dict[str, Any]:
    """Send every case to both prompts with one model and write private replies and a content-free report."""

    prompts = comparison_prompts(baseline)
    with server_settings_context(env_file=env_file) as settings:
        inference = settings.inference
        if inference.generation_model is None:
            raise ValueError("the comparison requires a configured generation model")  # noqa: TRY003
        manifest = ComparisonRunManifest(
            run_id=run_id,
            started_at=datetime.now(UTC),
            dataset_version=loaded.manifest.dataset_version,
            dataset_sha256=loaded.sha256,
            modes=tuple(modes),
            repeat=repeat,
            prompts={arm: prompt.identity for arm, prompt in prompts.items()},
            provider=provider_run_identity(inference),
        )
        output = prepare_output_directory(output_directory)
        _write_json(output / "run-manifest.json", manifest.model_dump(mode="json"))
        observations: list[ComparisonObservation] = []
        with (output / "observations.private.jsonl").open("x", encoding="utf-8", newline="") as stream:
            async for observation in _observe(manifest, loaded, prompts, inference):
                observations.append(observation)
                stream.write(observation.model_dump_json() + "\n")
                stream.flush()
    report = build_comparison_report(loaded, manifest, observations)
    write_comparison_report(output, report)
    return report


async def _observe(
    manifest: ComparisonRunManifest, loaded: LoadedSelectionCases, prompts: Mapping[Arm, _Prompt], inference: Any
) -> AsyncIterator[ComparisonObservation]:
    """Yield one observation per reply; a reply that never arrives is missing and leaves the run incomplete."""

    async with AsyncExitStack() as resources:
        try:
            _, model = await _open_pydantic_ai_model(
                inference.generation_model,
                base_url=inference.generation_base_url,
                headers=inference.generation_headers,
                resources=resources,
                instrumentation=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # Details can contain credentials; every reply is reported as missing.
            return
        ask = {(mode, arm): _generator(mode, prompts[arm], model, inference) for mode in manifest.modes for arm in ARMS}
        failures = 0
        for repeat in range(1, manifest.repeat + 1):
            for case in loaded.manifest.cases:
                # The two prompts run next to each other, so a change on the provider's side reaches both.
                for (mode, arm), generate in ask.items():
                    result = await _observe_case(case, generate)
                    yield ComparisonObservation(mode=mode, arm=arm, repeat=repeat, result=result)
                    failures = 0 if result.status == "succeeded" else failures + 1
                    if failures == _MAX_CONSECUTIVE_FAILURES:
                        return


_Generate = Callable[[AtomicMemoryExtractionInput], Awaitable[tuple[tuple[CandidateObservation, ...], InferenceUsage]]]


def _generator(mode: Mode, prompt: _Prompt, model: Model, inference: Any) -> _Generate:
    limits = InferenceLimits(
        timeout_seconds=inference.generation_timeout_seconds, max_requests=inference.generation_max_requests
    )
    settings = cast(ModelSettings, dict(inference.generation_model_settings)) or None
    if mode == "per_candidate":
        extractor = PydanticAIStructuredGenerator(
            model=model,
            instructions=prompt.instructions,
            input_type=AtomicMemoryExtractionInput,
            output_type=AtomicMemoryExtractionOutput,
            limits=limits,
            model_settings=settings,
            name="coding_selection_per_candidate",
            output_check=validate_extraction_output,
        )

        async def extract(value: AtomicMemoryExtractionInput):
            result = await extractor.generate(value)
            candidates = validated_candidates(value, result.output)
            return tuple(CandidateObservation.from_candidate(item) for item in candidates), result.usage

        return extract

    conversation = PydanticAIConversationGenerator(
        model=model, limits=limits, model_settings=settings, name="coding_selection_one_pass"
    )
    instructions = one_pass_instructions(prompt.instructions)

    async def converse(value: AtomicMemoryExtractionInput):
        """Run steps 1 and 2 for a Scope without memories, where step 3 never applies."""

        first = await conversation.generate(
            ConversationTurn(instructions=instructions, message=value.model_dump_json(), check=parse_one_pass_entries)
        )
        entries = first.output.output
        second = await conversation.generate(
            ConversationTurn(
                instructions=instructions,
                message=render_existing_memories({}),
                check=lambda reply: apply_one_pass_operations(AtomicMemoryWindowWorkset(), reply, {}, value, entries),
                history=first.output.history,
            )
        )
        workset, _ = second.output.output
        candidates = tuple(
            CandidateObservation.model_validate({
                "kind": item.content.kind,
                "text": item.content.text,
                "evidence_ids": tuple(evidence.evidence_id for evidence in item.evidence),
            })
            for item in workset.items.values()
        )
        return candidates, combine_inference_usage(first.usage, second.usage)

    return converse


async def _observe_case(case: SelectionCase, generate: _Generate) -> CaseObservation:
    try:
        # Case IDs name the expected outcome, so the model must not see them.
        candidates, usage = await generate(extraction_input("coding-selection", case.evidence))
        return CaseObservation(case_id=case.case_id, status="succeeded", candidates=candidates, usage=usage)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # Provider details can contain credentials; retain only the exception type.
        return CaseObservation(case_id=case.case_id, status="failed", error_class=type(error).__name__)


def build_comparison_report(
    loaded: LoadedSelectionCases, manifest: ComparisonRunManifest, observations: Iterable[ComparisonObservation]
) -> dict[str, Any]:
    """Count what each prompt kept and lost. The report names cases and never quotes a reply."""

    if manifest.dataset_sha256 != loaded.sha256 or set(manifest.prompts) != set(ARMS):
        raise ValueError("the run does not belong to these selection cases")  # noqa: TRY003
    replies: dict[tuple[str, str, int, str], CaseObservation] = {}
    for item in observations:
        if item.key in replies:
            raise ValueError("private observations contain a duplicate reply")  # noqa: TRY003
        replies[item.key] = item.result
    expected = {
        (mode, arm, repeat, case.case_id)
        for mode in manifest.modes
        for arm in ARMS
        for repeat in range(1, manifest.repeat + 1)
        for case in loaded.manifest.cases
    }
    if not replies.keys() <= expected:
        raise ValueError("private observations do not belong to this run")  # noqa: TRY003

    modes: dict[str, Any] = {}
    for mode in manifest.modes:
        arms = {arm: _arm_counts(loaded, manifest, mode, arm, replies) for arm in ARMS}
        modes[mode] = {"verdict": _verdict(arms["baseline"], arms["candidate"]), **arms}
    return {
        "schema_version": COMPARISON_REPORT_SCHEMA,
        "status": _status([value["verdict"] for value in modes.values()]),
        "run": manifest.model_dump(mode="json"),
        "modes": modes,
        "content_policy": "counts_and_synthetic_case_ids_no_generated_text",
    }


def _arm_counts(
    loaded: LoadedSelectionCases,
    manifest: ComparisonRunManifest,
    mode: Mode,
    arm: Arm,
    replies: Mapping[tuple[str, str, int, str], CaseObservation],
) -> dict[str, Any]:
    cases: dict[str, dict[str, int]] = {}
    runs = [dict.fromkeys(("unwanted_retained", "facts_lost", "facts_mixed"), 0) for _ in range(manifest.repeat)]
    unobserved, other, usage = 0, 0, InferenceUsage(requests=0, input_tokens=0, output_tokens=0)
    for case in loaded.manifest.cases:
        counts = {
            "unwanted_retained": 0,
            "unwanted_total": len(case.exclude) * manifest.repeat,
            "facts_lost": 0,
            "facts_mixed": 0,
            "facts_total": len(case.keep) * manifest.repeat,
        }
        for index, run in enumerate(runs, 1):
            reply = replies.get((mode, arm, index, case.case_id))
            if reply is None or reply.status == "failed":
                unobserved += 1
                continue
            usage = combine_inference_usage(usage, reply.usage)
            score: SelectionScore = score_selection(case, reply.candidates)
            other += score.other_candidates
            for name, amount in (
                ("unwanted_retained", len(score.retained_observations)),
                ("facts_lost", len(score.lost_facts)),
                ("facts_mixed", len(score.mixed_facts)),
            ):
                counts[name] += amount
                run[name] += amount
        cases[case.case_id] = counts
    groups: dict[str, list[dict[str, int]]] = {}
    for case in loaded.manifest.cases:
        groups.setdefault(f"{case.split}/{case.language}", []).append(cases[case.case_id])
    return {
        **_total(cases.values()),
        "groups": {name: _total(items) for name, items in groups.items()},
        "unobserved_replies": unobserved,
        "other_candidates": other,
        "per_repeat": runs,
        "usage": {name: getattr(usage, name) for name in ("requests", "input_tokens", "output_tokens")},
        "cases": cases,
    }


def _total(counts: Iterable[Mapping[str, int]]) -> dict[str, int]:
    items = list(counts)
    return {name: sum(item[name] for item in items) for name in items[0]}


def _verdict(baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> str:
    """Apply the acceptance rule, which was fixed together with the cases."""

    if baseline["unobserved_replies"] or candidate["unobserved_replies"]:
        return "incomplete"
    unwanted, lost, mixed = (
        (baseline[name], candidate[name]) for name in ("unwanted_retained", "facts_lost", "facts_mixed")
    )
    if unwanted == lost == mixed == (0, 0):
        return "already_optimal"
    if mixed[1] > mixed[0]:
        return "not_improved"
    if unwanted[0] == 0:
        return "improved" if unwanted[1] == 0 and lost[1] < lost[0] else "not_improved"
    return "improved" if unwanted[1] < unwanted[0] and lost[1] <= lost[0] else "not_improved"


def _status(verdicts: Sequence[str]) -> str:
    """Pass only when at least one mode improved and no mode did worse; a missing reply never passes."""

    for verdict in ("incomplete", "not_improved"):
        if verdict in verdicts:
            return verdict
    return "improved" if "improved" in verdicts else "already_optimal"


def render_comparison_markdown(report: Mapping[str, Any]) -> str:
    """Render the counts for a PR description."""

    run = report["run"]
    provider, prompts = run["provider"], run["prompts"]
    lines = [
        "# Coding selection: prompt comparison",
        "",
        f"- Status: `{report['status']}`",
        f"- Run: `{run['run_id']}`, {run['repeat']} repeat(s)",
        f"- Provider/model: `{provider['provider']}` / `{provider['model']}`",
        f"- Model settings: `{json.dumps(provider['model_settings'], ensure_ascii=False, sort_keys=True)}`",
        f"- Cases: `{run['dataset_version']}` (`{run['dataset_sha256']}`)",
        *(
            f"- {arm.title()}: `{prompts[arm]['builtin_version']}` / `{prompts[arm]['instructions_sha256']}`"
            for arm in ARMS
        ),
        "",
        "| Mode | Prompt | Unwanted observations kept | Required facts lost | Required facts mixed "
        "| Per repeat (unwanted, lost, mixed) | Other candidates | Missing replies |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for mode, result in report["modes"].items():
        for arm in ARMS:
            item = result[arm]
            repeats = "; ".join(
                f"{value['unwanted_retained']}, {value['facts_lost']}, {value['facts_mixed']}"
                for value in item["per_repeat"]
            )
            lines.append(
                f"| `{mode}` | {arm} | {item['unwanted_retained']}/{item['unwanted_total']} "
                f"| {item['facts_lost']}/{item['facts_total']} | {item['facts_mixed']}/{item['facts_total']} "
                f"| {repeats} | {item['other_candidates']} "
                f"| {item['unobserved_replies']} |"
            )
    lines.extend(["", *(f"- `{mode}`: `{result['verdict']}`" for mode, result in report["modes"].items())])
    for mode, result in report["modes"].items():
        for title, kind in (("Groups", "groups"), ("Cases", "cases")):
            lines.extend([
                "",
                f"## {title} in `{mode}`",
                "",
                "Each cell is baseline / candidate, out of the total.",
                "",
                f"| {title.removesuffix('s')} | Unwanted kept | Facts lost | Facts mixed |",
                "| --- | --- | --- | --- |",
            ])
            for name in result["baseline"][kind]:
                before, after = (result[arm][kind][name] for arm in ARMS)
                cells = [
                    f"{before[count]} / {after[count]} of {before[total]}" if before[total] else "-"
                    for count, total in (
                        ("unwanted_retained", "unwanted_total"),
                        ("facts_lost", "facts_total"),
                        ("facts_mixed", "facts_total"),
                    )
                ]
                lines.append(f"| `{name}` | {' | '.join(cells)} |")
    lines.extend([
        "",
        "Counts cover the replies that arrived. A mixed fact is kept, but only in memories that also carry an unwanted "
        "observation or another statement of the window. The cases are synthetic, and generated text stays in the ignored run "
        "directory.",
        "",
    ])
    return "\n".join(lines)


def write_comparison_report(directory: Path, report: Mapping[str, Any]) -> None:
    _write_json(directory / "report.json", report)
    (directory / "report.md").write_text(render_comparison_markdown(report), encoding="utf-8")


def load_comparison_run(directory: Path) -> tuple[ComparisonRunManifest, list[ComparisonObservation]]:
    """Read one private run directory."""

    try:
        manifest = ComparisonRunManifest.model_validate_json((directory / "run-manifest.json").read_bytes())
        lines = (directory / "observations.private.jsonl").read_text(encoding="utf-8").splitlines()
        return manifest, [ComparisonObservation.model_validate_json(line) for line in lines if line.strip()]
    except (OSError, ValidationError) as error:
        raise ValueError(f"cannot read the comparison run: {directory}") from error  # noqa: TRY003


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


__all__ = [
    "BASELINE_PROMPT",
    "MODES",
    "ComparisonObservation",
    "ComparisonRunManifest",
    "build_comparison_report",
    "comparison_prompts",
    "load_comparison_run",
    "render_comparison_markdown",
    "run_selection_comparison",
    "write_comparison_report",
]
