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

"""Run the offline comparator or an explicitly selected hosted candidate."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

import httpx
from pydantic import SecretStr

from evaluation.memory.write_gate.jev import JEV_ENDPOINT, JEV_MODEL

from .assessment import JEV_GRID, Candidate
from .backends import LLM_ENDPOINT, Backend, JevBackend, LLMJudgeBackend
from .dataset import DATA
from .report import Report, render_markdown_report
from .runner import run_evaluation


def _key(path: Path | None, name: str, *, openrouter_fallback: bool) -> SecretStr:
    key = path.read_text(encoding="utf-8") if path else os.getenv(name, "")
    if path is None and not key and openrouter_fallback:
        key = os.getenv("OPENROUTER_API_KEY", "")
    key = key.strip()
    if not key:
        raise ValueError("missing evaluation credential")  # noqa: TRY003
    return SecretStr(key)


async def _run(args: argparse.Namespace, checkpoint: Path) -> Report:
    async def evaluate(backend: Backend | None) -> Report:
        return await run_evaluation(
            args.calibration,
            args.held_out,
            backend=backend,
            calibration_only=args.calibration_only,
            calibration_report=args.calibration_report,
            configuration=args.configuration,
            checkpoint=checkpoint,
        )

    if args.candidate == Candidate.DETERMINISTIC:
        return await evaluate(None)
    async with httpx.AsyncClient() as client:
        if args.candidate == Candidate.JEV:
            endpoint = JEV_ENDPOINT if args.jev_endpoint is None else args.jev_endpoint
            key = _key(args.jev_key_file, "POWERCONTEXT_EVAL_JEV_API_KEY", openrouter_fallback=endpoint == JEV_ENDPOINT)
            return await evaluate(
                JevBackend(
                    client, key, model_id=JEV_MODEL if args.jev_model is None else args.jev_model, endpoint=endpoint
                )
            )
        key = _key(
            args.llm_key_file, "POWERCONTEXT_EVAL_LLM_API_KEY", openrouter_fallback=args.llm_base_url == LLM_ENDPOINT
        )
        return await evaluate(LLMJudgeBackend(client, key, args.llm_model, args.llm_base_url))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.work.evidence_assessment")
    parser.add_argument("--candidate", choices=list(Candidate), default=Candidate.DETERMINISTIC)
    parser.add_argument("--calibration", type=Path, default=DATA / "calibration.json")
    parser.add_argument("--held-out", type=Path, default=DATA / "held_out.json")
    parser.add_argument("--calibration-only", action="store_true")
    parser.add_argument("--calibration-report", type=Path)
    parser.add_argument("--configuration", choices=list(JEV_GRID), help="require this Jev calibration winner")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--markdown-output", type=Path)
    parser.add_argument("--jev-key-file", type=Path)
    parser.add_argument("--jev-model", help=f"Jev model ID (default {JEV_MODEL})")
    parser.add_argument("--jev-endpoint", help=f"full System One endpoint (default {JEV_ENDPOINT})")
    parser.add_argument("--llm-key-file", type=Path)
    parser.add_argument("--llm-model")
    parser.add_argument("--llm-base-url", default=LLM_ENDPOINT, help="full chat completions URL")
    args = parser.parse_args(argv)
    if args.calibration_only and (args.calibration_report or args.configuration):
        parser.error("calibration-only runs cannot reuse a report or declare a winner")
    if args.candidate != Candidate.JEV and any(
        value is not None for value in (args.configuration, args.jev_key_file, args.jev_model, args.jev_endpoint)
    ):
        parser.error("--configuration, --jev-key-file, --jev-model and --jev-endpoint require deterministic_plus_jev")
    if args.candidate == Candidate.LLM and not args.llm_model:
        parser.error("choose --llm-model before evaluating the LLM judge")
    if args.candidate != Candidate.LLM and (args.llm_model or args.llm_key_file or args.llm_base_url != LLM_ENDPOINT):
        parser.error("LLM options require deterministic_plus_llm_judge")
    checkpoint = args.output.with_suffix(".cases.jsonl")
    paths = [args.output, checkpoint]
    if args.markdown_output:
        paths.append(args.markdown_output)
    if len({path.resolve() for path in paths}) != len(paths) or any(
        path.exists() or path.is_symlink() for path in paths
    ):
        parser.error("report and checkpoint paths must be new and distinct")
    try:
        report = asyncio.run(_run(args, checkpoint))
    except (ValueError, OSError, KeyError, TypeError, httpx.InvalidURL):
        parser.error("check datasets, credentials, endpoint, calibration report and frozen configuration")
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        with args.markdown_output.open("x", encoding="utf-8") as output:
            output.write(render_markdown_report(report))
    return 0
