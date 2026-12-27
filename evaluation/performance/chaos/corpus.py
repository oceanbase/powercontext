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

"""Seeded workload plans using public dialogue unless local sessions are explicitly selected."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import count, islice
from pathlib import Path
from typing import Any

DEFAULT_SEED = 42
POISON_MARKER = "CHAOS_POISON_PILL"
FAMILIES = ("topic-memory", "memory", "experience", "profile")
EVALUATION = Path(__file__).resolve().parents[2]
LOCOMO = EVALUATION / "memory/locomo/dataset/locomo10.json"
TASKS = EVALUATION / "coding/work_continuity/locks/work-continuity-v1.tasks.json"
TURNS_PER_ITEM = 6


@dataclass(frozen=True, slots=True)
class ScopePlan:
    agent: int
    scope_index: int
    ordinal: int
    scope_key: str
    poison: bool
    source_ordinals: tuple[int, ...]
    query_hint: str


@dataclass(frozen=True, slots=True)
class Corpus:
    items: tuple[tuple[str, str], ...]
    sessions: int
    turns: int
    objectives: tuple[str, ...] = ()

    def item(self, ordinal: int) -> tuple[str, str]:
        cycle, index = divmod(ordinal, len(self.items))
        text, query = self.items[index]
        return (f"Workload variation {cycle}.\n{text}" if cycle else text), query

    def task_outcome(self, scope_id: str, ordinal: int, prefix: str = "") -> dict[str, Any]:
        _, hint = self.item(ordinal)
        objective = self.objectives[ordinal % len(self.objectives)] if self.objectives else hint
        return {
            "scope_id": scope_id,
            "source_id": f"chaos-outcome-{ordinal}",
            "outcome": {
                "schema": "powercontext.task-outcome.v1",
                "trust": "untrusted_observation",
                "objective": f"{prefix}{objective}",
                "status": "succeeded",
                "summary": "Completed the synthetic workload task and verified the result.",
                "observations": [{"text": "The result was verified.", "basis": "declared", "evidence": []}],
                "checks": [],
                "produced_artifacts": [],
                "remaining_work": [],
            },
        }

    def plan(
        self,
        seed: int,
        *,
        agents: int,
        scopes_per_agent: int,
        sources_per_scope: int,
        poison_ratio: float,
        run_tag: str = "seed",
    ) -> list[ScopePlan]:
        """Plan each scope once; put healthy plans first to leave toxic inputs for fault injection."""
        if min(agents, scopes_per_agent, sources_per_scope, len(self.items)) < 1:
            raise ValueError("agents, scopes, sources and corpus size must be positive")  # noqa: TRY003
        if not 0 <= poison_ratio <= 1:
            raise ValueError("poison_ratio must be between 0 and 1")  # noqa: TRY003
        rng = random.Random(seed)  # noqa: S311 - repeatable evaluation, not cryptography
        total = agents * scopes_per_agent
        scopes = list(range(total))
        rng.shuffle(scopes)
        poison_start = total - round(total * poison_ratio)
        sources = self._source_ordinals(rng)
        plans = []
        for position, ordinal in enumerate(scopes):
            agent, scope_index = divmod(ordinal, scopes_per_agent)
            source_ordinals = tuple(islice(sources, sources_per_scope))
            plans.append(
                ScopePlan(
                    agent=agent,
                    scope_index=scope_index,
                    ordinal=ordinal,
                    scope_key=f"chaos-{run_tag}-s{seed}-a{agent}-i{scope_index}",
                    poison=position >= poison_start,
                    source_ordinals=source_ordinals,
                    query_hint=self.item(source_ordinals[0])[1],
                )
            )
        return plans

    def _source_ordinals(self, rng: random.Random) -> Iterator[int]:
        size = len(self.items)
        for start in count(step=size):
            ordinals = list(range(start, start + size))
            rng.shuffle(ordinals)
            yield from ordinals


def _locomo_sessions() -> list[list[tuple[str, str]]]:
    return [
        [(turn["speaker"], turn["text"]) for turn in turns]
        for sample in json.loads(LOCOMO.read_text(encoding="utf-8"))
        for key, turns in sample["conversation"].items()
        if key.startswith("session_") and isinstance(turns, list)
    ]


def _local_sessions(directory: Path) -> list[list[tuple[str, str]]]:
    """Accept JSONL turns (`role`/`speaker` and `text`/`content`) and host envelopes."""
    sessions = []
    for path in sorted(directory.rglob("*.jsonl")):
        turns = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                record = json.loads(line) if line.strip() else None
                if not isinstance(record, dict):
                    continue
                message = record.get("message") or record.get("payload") or record
                if not isinstance(message, dict):
                    continue
                role = message.get("role") or message.get("speaker") or record.get("type", "speaker")
                if role not in {"user", "assistant", "speaker"} and "speaker" not in message:
                    continue
                text = message.get("content", message.get("text"))
                if isinstance(text, list):
                    text = "\n".join(
                        part["text"] for part in text if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
                if isinstance(text, str) and text.strip():
                    turns.append((str(role), text.strip()[:2_000]))
        if turns:
            sessions.append(turns)
    return sessions


def load_corpus(corpus_dir: Path | None = None, *, seed_tasks: bool = False) -> Corpus:
    sessions = _local_sessions(corpus_dir) if corpus_dir is not None else _locomo_sessions()
    items = []
    for session in sessions:
        remaining = iter(session)
        while chunk := list(islice(remaining, TURNS_PER_ITEM)):
            text = "\n".join(f"{speaker}: {utterance}" for speaker, utterance in chunk)
            # Verbatim dialogue lets lexical FTS match without semantic embeddings.
            hint = next(
                (utterance.strip()[:160].rstrip() for _, utterance in chunk if utterance.strip()), "conversation"
            )
            items.append((text, hint))
    if not items:
        raise ValueError("corpus contains no usable conversation turns")  # noqa: TRY003
    objectives = ()
    if seed_tasks:
        objectives = tuple(row["objective"] for row in json.loads(TASKS.read_text(encoding="utf-8"))["tasks"])
    return Corpus(tuple(items), len(sessions), sum(map(len, sessions)), objectives)
