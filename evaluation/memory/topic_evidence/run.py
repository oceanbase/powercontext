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

"""Bounded live comparison through the production Topic processor and SQLite readback."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import runpy
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.inference import character_token_estimator
from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator

HERE = Path(__file__).parent
BASE = "f5913309b69f0ca17f84c6cee75d658650a4b465"
CONTROLS: dict[str, Any] = {
    "model": "deepseek-flash",
    "temperature": 0.7,
    "max_tokens": 2048,
    "extra_body": {"thinking": {"type": "disabled"}},
}
STAGE_CONSTANTS = {
    "probe": "PROBE",
    "global": "GLOBAL",
    "planner": "PLANNER",
    "evolve": "EVOLVE",
    "temporary": "TEMPORARY",
    "reduce": "REDUCTION",
    "reconcile": "RECONCILE",
}


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def baseline_prompts() -> dict[str, Any]:
    source = subprocess.check_output(  # noqa: S603 - fixed Git object, no shell
        ["git", "show", f"{BASE}:src/powercontext/builtin/artifacts/topic_memory/generation.py"],  # noqa: S607 - fixed Git command
        text=True,
    )
    nodes: list[ast.stmt] = [
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.Assign)
        and all(isinstance(t, ast.Name) and t.id.startswith("TOPIC_MEMORY_") for t in n.targets)
        and isinstance(n.value, (ast.Constant, ast.BinOp, ast.JoinedStr))
    ]
    namespace: dict[str, Any] = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "baseline-prompt-constants", "exec"), namespace)  # noqa: S102
    return {
        stage: {
            "version": f"powercontext.topic_memory.{stage}.v3",
            "instructions": namespace[f"TOPIC_MEMORY_{name}_INSTRUCTIONS"],
        }
        for stage, name in STAGE_CONSTANTS.items()
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cases", type=Path, default=HERE / "cases.json")
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if args.trials < 3:
        parser.error("acceptance requires at least three trials")
    definitions: dict[str, Any] = {
        d.key.split(".")[1]: d for d in builtin_prompt_definitions() if d.key.startswith("topic_memory.")
    }
    baseline = await asyncio.to_thread(baseline_prompts)
    updated = {
        k: {"version": d.builtin_version, "instructions": d.default_instructions} for k, d in definitions.items()
    }
    fixture = runpy.run_path("tests/builtin/runtime/test_topic_memory_processing.py")
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "cases.json").write_bytes(args.cases.read_bytes())
    for arm, prompts in (("baseline", baseline), ("updated", updated)):
        directory = args.output / arm
        directory.mkdir()
        write_json(directory / "prompts.json", prompts)
        write_json(
            directory / "manifest.json",
            {
                "base_commit": BASE,
                "controls": CONTROLS,
                "trials": args.trials,
                "timeout_seconds": 90,
                "max_requests": 2,
                "concurrency": 2,
                "cases_sha256": sha256(args.cases.read_bytes()).hexdigest(),
                "prompts_sha256": sha256((directory / "prompts.json").read_bytes()).hexdigest(),
                "scope": "production TopicMemoryProcessor; fresh SQLite; synthetic Note Source; exact publication readback",
            },
        )
    model = OpenAIChatModel(
        CONTROLS["model"],
        provider=OpenAIProvider(base_url="https://api.deepseek.com", api_key=os.environ["DEEPSEEK_API_KEY"]),
    )
    semaphore = asyncio.Semaphore(2)

    async def observe(arm: str, case: dict[str, Any], trial: int) -> None:
        async with semaphore:
            row: dict[str, Any] = {"case_id": case["id"], "trial": trial, "calls": [], "status": "failed"}
            prompts = baseline if arm == "baseline" else updated
            manager = None

            class Recorded:
                def __init__(self, stage: str) -> None:
                    self.stage = stage
                    d = definitions[stage]
                    self.generator: PydanticAIStructuredGenerator[BaseModel, BaseModel] = PydanticAIStructuredGenerator(
                        model=model,
                        instructions=prompts[stage]["instructions"],
                        input_type=d.input_type,
                        output_type=d.output_type,
                        limits=InferenceLimits(timeout_seconds=90, max_requests=2),
                        model_settings=cast(ModelSettings, {k: v for k, v in CONTROLS.items() if k != "model"}),
                    )

                async def generate(self, value):
                    result = await self.generator.generate(value)
                    row["calls"].append({
                        "stage": self.stage,
                        "output": result.output.model_dump(mode="json"),
                        "usage": result.usage.model_dump(mode="json"),
                    })
                    return result

            try:
                manager, profile, sources, topics = await fixture["_repositories"]()
                async with profile.database.transaction() as connection:
                    stored = await sources.add(
                        connection,
                        "scope-a",
                        fixture["NoteSource"](
                            name="synthetic",
                            materialization=fixture["SourceMaterialization"].CAPTURED,
                            body=case["text"],
                        ),
                    )
                    await fixture["hold_claim"](
                        connection, "scope-a", fixture["TOPIC_MEMORY_SOURCE_WINDOW_BINDING"], "worker-a"
                    )
                stages = fixture["TopicMemoryStageSet"](
                    probe=Recorded("probe"),
                    global_evolver=Recorded("global"),
                    planner=Recorded("planner"),
                    evolver=Recorded("evolve"),
                    temporary=Recorded("temporary"),
                    reconciler=Recorded("reconcile"),
                    reducer=Recorded("reduce"),
                    estimator=character_token_estimator(),
                    input_tokens_limit=100000,
                )
                processor = fixture["TopicMemoryProcessor"](
                    database=profile.database,
                    sources=sources,
                    topics=topics,
                    stages=stages,
                    publisher=fixture["TopicMemoryAtomicPublisher"](profile.database, sources, topics),
                )
                completion = await processor.process(fixture["_assignment"](through=stored.journal_position))
                async with profile.database.transaction() as connection:
                    page = await topics.browse_current(connection, "scope-a", limit=20)
                    published = [await topics.get_exact(connection, "scope-a", item.artifact_ref) for item in page]
                    cursor = await fixture["SourceCursorRepository"]().load(
                        connection, "scope-a", fixture["TOPIC_MEMORY_SOURCE_WINDOW_BINDING"]
                    )
                row.update(
                    status="ok" if completion.outcome.value == "succeeded" else "failed",
                    processing_outcome=completion.outcome.value,
                    cursor=None if cursor is None else cursor.cursor.sequence,
                    topics=[p.topic.content.model_dump(mode="json") for p in published],
                )
            except Exception as error:
                row["error_class"] = type(error).__name__
            finally:
                if manager is not None:
                    await manager.__aexit__(None, None, None)
            with (args.output / arm / "observations.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(arm, case["id"], trial, row["status"], flush=True)

    cases = json.loads(args.cases.read_text(encoding="utf-8"))["cases"]
    await asyncio.gather(
        *(
            observe(arm, case, trial)
            for trial in range(args.trials)
            for i, case in enumerate(cases)
            for arm in (("baseline", "updated") if (i + trial) % 2 else ("updated", "baseline"))
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
