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

"""Controlled-fixture behavior regressions for coding Atomic Memory extraction hygiene.

All tests in this module use controlled deterministic extractor/conversation fixtures (no live
model calls) to verify instruction wiring, candidate schema stability, and end-to-end persistence
for both ``per_candidate`` and ``one_pass`` processing modes.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
    atomic_memory_extraction_instructions,
    atomic_memory_extraction_instructions_version,
)
from powercontext.builtin.artifacts.atomic_memory.one_pass import one_pass_instructions
from powercontext.builtin.artifacts.memory import MemoryExtractionProfile
from powercontext.builtin.artifacts.prompt import Prompt, PromptContent, PromptRegistry, SystemPromptEntry
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.inference import GenerationResult, character_token_estimator
from powercontext.builtin.inference.models import ConversationReply, ConversationTurn
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_contexts
from powercontext.builtin.tags import ArtifactTagTarget
from tests.e2e.dream_support import _IndependentMemoryReconciler

_SCOPE = "coding-hygiene"
_MIXED_TRANSCRIPT = (
    "On this laptop at `/Users/alex/src/atlas`, `python3` points to Python 3.9.18 and `shellcheck` "
    "is not installed on PATH. However, the Atlas repository `pyproject.toml` pins "
    '`requires-python = ">=3.11"`, and Atlas integration tests require `ATLAS_TEST_PORT=15432` '
    "to avoid conflicting with the system daemon."
)
_UNFINISHED_TRANSCRIPT = (
    "Just ran `pytest tests/test_billing.py`: 42 passed, 1 failed (`test_rounding`), and `git status` "
    "shows 3 unstaged files. Pausing the Atlas billing migration before finishing: the remaining "
    "unfinished step to resume work is updating `billing/ledger.py` to backfill `currency_scale` "
    "for legacy JPY rows."
)
_EXPECTED_PYTHON_FACT = (
    'Atlas repository `pyproject.toml` pins `requires-python = ">=3.11"` as its minimum Python requirement.'
)
_EXPECTED_PORT_FACT = (
    "Atlas integration tests require `ATLAS_TEST_PORT=15432` to avoid conflicting with the system daemon."
)
_EXPECTED_UNFINISHED_NOTE = (
    "Atlas billing migration still needs `billing/ledger.py` updated to backfill `currency_scale` for legacy JPY rows."
)


class _MixedFixtureExtractor:
    """Controlled fixture extractor that simulates coding-v5 hygiene rules on supplied evidence."""

    def __init__(self) -> None:
        self.inputs: list[AtomicMemoryExtractionInput] = []

    async def generate(
        self,
        value: AtomicMemoryExtractionInput,
        /,
    ) -> GenerationResult[AtomicMemoryExtractionOutput]:
        self.inputs.append(value)
        candidates: list[AtomicMemoryCandidate] = []
        for item in value.evidence:
            text = str(item.content)
            if 'requires-python = ">=3.11"' in text:
                candidates.extend((
                    AtomicMemoryCandidate(
                        kind="constraint",
                        text=_EXPECTED_PYTHON_FACT,
                        description="Atlas Python version requirement",
                        evidence_ids=(item.evidence_id,),
                    ),
                    AtomicMemoryCandidate(
                        kind="constraint",
                        text=_EXPECTED_PORT_FACT,
                        description="Atlas integration test port",
                        evidence_ids=(item.evidence_id,),
                    ),
                ))
            if "billing/ledger.py" in text and "currency_scale" in text:
                candidates.append(
                    AtomicMemoryCandidate(
                        kind="working_note",
                        text=_EXPECTED_UNFINISHED_NOTE,
                        description="Atlas billing migration unfinished step",
                        evidence_ids=(item.evidence_id,),
                    )
                )
        return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=tuple(candidates)))


class _MixedFixtureConversation:
    """Controlled one-pass fixture recording exact instructions sent to the model."""

    def __init__(self, *, step2_items: tuple[dict[str, Any], ...]) -> None:
        self._step2_items = step2_items
        self._evidence_ids: list[str] = []
        self.turns: list[ConversationTurn[Any]] = []

    async def generate(self, turn: ConversationTurn[Any], /) -> GenerationResult[ConversationReply[Any]]:
        self.turns.append(turn)
        if len(self.turns) == 1:
            parsed = json.loads(turn.message.split("\n", 1)[0])
            self._evidence_ids = [item["evidence_id"] for item in parsed.get("evidence", [])]
            payload = {
                "items": [
                    {
                        "memory": item["text"],
                        "details": [item["text"]],
                        "query": item["text"],
                    }
                    for item in self._step2_items
                ]
            }
        else:
            payload = {
                "operations": [
                    {
                        "action": "create",
                        "target_ids": [],
                        "kind": item["kind"],
                        "text": item["text"],
                        "description": item["description"],
                        "evidence_ids": list(self._evidence_ids),
                        "reason": "Persist durable repository memory without transient local observations.",
                    }
                    for item in self._step2_items
                ]
            }
        raw = json.dumps(payload)
        history = (*(str(message) for message in turn.history), turn.message, raw)
        return GenerationResult(output=ConversationReply(output=turn.check(raw), history=history, transcript=history))


def test_coding_extraction_instructions_cover_hygiene_rules_without_changing_schema_or_personal_profile() -> None:
    coding = atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING)
    conversation = atomic_memory_extraction_instructions(MemoryExtractionProfile.CONVERSATION)
    invariants_only = atomic_memory_extraction_instructions(
        MemoryExtractionProfile.CODING, include_default_guidance=False
    )

    assert atomic_memory_extraction_instructions_version(MemoryExtractionProfile.CODING) == (
        "powercontext.atomic-memory.extract.coding.v5"
    )
    assert atomic_memory_extraction_instructions_version(MemoryExtractionProfile.CONVERSATION) == (
        "powercontext.atomic-memory.extract.conversation.v4"
    )

    # Coding guidance excludes transient machine observations, test outcomes, dirty trees, and routine patch summaries.
    for phrase in (
        "transient machine-specific observations",
        "locally installed tool or interpreter versions",
        "missing local tools",
        "checkout-specific absolute paths",
        "one-off test run outcomes",
        "dirty working-tree status",
        "routine descriptions of what a patch changed",
        "lasting design decisions with their rationale",
        "required environment variables",
        "specific unfinished steps needed to resume work",
    ):
        assert phrase in coding
        assert phrase not in conversation
        assert phrase not in invariants_only

    # Procedural exclusion and sensitive-content handling remain intact.
    assert "Exclude credentials, secrets, unsupported speculation" in coding
    assert "reusable procedure is not Atomic Memory" in coding
    assert "Experience or Skill routing is outside this output contract." in coding

    # Candidate schema has no new categories, machine identity, routing, or automatic startup tag fields.
    assert set(AtomicMemoryCandidate.model_fields) == {"kind", "text", "description", "evidence_ids"}

    # One-pass instructions carry the exact same coding extraction rules.
    composed_one_pass = one_pass_instructions(coding)
    assert coding in composed_one_pass

    # Unassigned custom prompts append Scope guidance within the full extraction contract without dropping invariants,
    # while deployment-assigned system prompts replace default coding guidance over deployment_invariants.
    definition = PromptRegistry(builtin_prompt_definitions(MemoryExtractionProfile.CODING)).get("atomic_memory.extract")
    custom = definition.resolve(
        _SCOPE,
        Prompt(
            artifact_id="atomic_memory.extract",
            revision=1,
            content=PromptContent(
                schema_version="powercontext.prompt.v1",
                mode="custom",
                instructions="Keep only database migration constraints.",
                demonstrations=(),
            ),
        ),
    )
    assert "Keep only database migration constraints." in custom.compiled_instructions
    assert "Exclude credentials, secrets" in custom.compiled_instructions
    assert "reusable procedure is not Atomic Memory" in custom.compiled_instructions

    deployment_bound = definition.resolve(
        _SCOPE,
        None,
        assignment="deployment-baseline",
        system_prompts={
            "deployment-baseline": SystemPromptEntry(
                version=1, keys={"atomic_memory.extract": "Deployment-specific coding guidance."}
            )
        },
    )
    assert "Deployment-specific coding guidance." in deployment_bound.compiled_instructions
    assert "transient machine-specific observations" not in deployment_bound.compiled_instructions
    assert "Exclude credentials, secrets" in deployment_bound.compiled_instructions
    assert "reusable procedure is not Atomic Memory" in deployment_bound.compiled_instructions


def test_mixed_transcript_and_unfinished_step_regression_in_per_candidate_and_one_pass(tmp_path: Path) -> None:
    async def run_mode(mode: Literal["per_candidate", "one_pass"]) -> None:
        extractor = _MixedFixtureExtractor()
        conversation = _MixedFixtureConversation(
            step2_items=(
                {
                    "kind": "constraint",
                    "text": _EXPECTED_PYTHON_FACT,
                    "description": "Atlas Python version requirement",
                },
                {
                    "kind": "constraint",
                    "text": _EXPECTED_PORT_FACT,
                    "description": "Atlas integration test port",
                },
            )
        )
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=extractor,
            reconciler=_IndependentMemoryReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation if mode == "one_pass" else None,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'{mode}.db'}"),
            runtime=RuntimeConfig(
                generation_concurrency=2,
                atomic_memory_related_mode="fts",
                atomic_memory_processing_mode=mode,
            ),
        )
        async with open_builtin_contexts(config, candidate_pipeline=pipeline) as contexts:
            await contexts.get(_SCOPE)
            memory = contexts.atomic_memory.for_scope(_SCOPE)
            created_source = await contexts.records.capture_source(
                _SCOPE, "content", "src-mixed", _MIXED_TRANSCRIPT, {}
            )
            outcome = await contexts.process_memory(_SCOPE, 1)
            assert outcome.processed

            listed = await memory.list(limit=20)
            texts = [item.artifact.content.text for item in listed.items]
            assert _EXPECTED_PYTHON_FACT in texts
            assert _EXPECTED_PORT_FACT in texts

            # Local machine observations from the mixed transcript must not be persisted.
            combined = "\n".join(texts)
            for forbidden in ("Python 3.9.18", "/Users/alex/src/atlas", "shellcheck"):
                assert forbidden not in combined

            # Every retained memory preserves exact source lineage and adds no automatic startup tags.
            for record in listed.items:
                assert any(src.source_id == created_source.source_id for src in record.artifact.lineage.sources)
                tags = await contexts.records.get_tags(
                    _SCOPE,
                    ArtifactTagTarget(family="atomic-memory", artifact_id=record.artifact.artifact_id),
                )
                assert "bootstrap-context" not in tags.tags

            if mode == "one_pass":
                assert conversation.turns
                coding_rules = atomic_memory_extraction_instructions(MemoryExtractionProfile.CODING)
                assert coding_rules in conversation.turns[0].instructions

            # Second session with a dirty tree / test outcome plus an explicit unfinished resume step.
            if mode == "one_pass":
                conversation._step2_items = (
                    {
                        "kind": "working_note",
                        "text": _EXPECTED_UNFINISHED_NOTE,
                        "description": "Atlas billing migration unfinished step",
                    },
                )
                conversation.turns.clear()
            resume_source = await contexts.records.capture_source(
                _SCOPE, "content", "src-resume", _UNFINISHED_TRANSCRIPT, {}
            )
            resume_outcome = await contexts.process_memory(_SCOPE, 1)
            assert resume_outcome.processed

            after_resume = await memory.list(limit=20)
            resume_texts = [item.artifact.content.text for item in after_resume.items]
            assert _EXPECTED_UNFINISHED_NOTE in resume_texts
            joined_resume = "\n".join(resume_texts)
            for transient in ("42 passed", "test_rounding", "3 unstaged files"):
                assert transient not in joined_resume
            working_notes = [item for item in after_resume.items if item.artifact.content.kind == "working_note"]
            assert len(working_notes) == 1
            assert any(src.source_id == resume_source.source_id for src in working_notes[0].artifact.lineage.sources)

    asyncio.run(run_mode("per_candidate"))
    asyncio.run(run_mode("one_pass"))
