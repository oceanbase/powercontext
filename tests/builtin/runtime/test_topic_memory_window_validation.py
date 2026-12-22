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
import json
from dataclasses import replace

import pytest

from powercontext.builtin.artifacts.topic_memory import (
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    TopicMemoryContent,
    TopicMemoryDraft,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvolveOutput,
    TopicMemoryGenerationError,
    TopicMemoryGlobalOutput,
    TopicMemoryPlanItem,
    TopicMemoryPlannerOutput,
    TopicMemoryProbe,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
    TopicMemoryReconcileOutput,
)
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.topic_memory_budget import (
    MAX_TOPIC_MEMORY_WORK_ATTEMPTS,
    exhausted_reason,
    load_topic_memory_work_budget,
)
from powercontext.builtin.runtime import composition
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryWorkerSpec,
    run_topic_memory_worker,
)
from powercontext.builtin.sources import ContentCapture
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _content, _repositories, _stages
from tests.processing_claims import hold_claim


def _update_stages(case: str):
    probe = TopicMemoryProbe(query="Beacon", evidence_ids=("evidence-0001",))
    probes = TopicMemoryProbeOutput(probes=(probe,))
    update = TopicMemoryProposal(
        candidate_id="candidate-0001", content=_content("Beacon", "evening"), evidence_ids=probe.evidence_ids
    )
    if case == "invalid_plan":
        second = TopicMemoryProbe(query="morning", evidence_ids=("evidence-0002",))
        return _stages(
            probe=TopicMemoryProbeOutput(probes=(probe, second)),
            global_output=TopicMemoryGlobalOutput(ambiguous=True),
            planner=TopicMemoryPlannerOutput(
                items=tuple(
                    TopicMemoryPlanItem(probe_ids=(pid,), candidate_id=update.candidate_id)
                    for pid in ("probe-0001", "probe-0002")
                )
            ),
            evolve=(
                TopicMemoryEvolveOutput(
                    proposal=update.model_copy(update={"evidence_ids": probe.evidence_ids + second.evidence_ids})
                ),
            ),
        )
    if case == "invalid_reconciliation":
        # A second lookup finds the history. The reconciler omits only the proposal ID.
        create = update.model_copy(update={"candidate_id": None})
        return _stages(
            probe=probes,
            global_output=TopicMemoryGlobalOutput(proposals=(create,)),
            reconcile=(TopicMemoryReconcileOutput(proposals=(update,)),),
        )
    if case == "invalid_evidence":
        # Supply the empty citation at the stage boundary, independently of schema validation.
        proposals = (update.model_copy(update={"evidence_ids": ()}),)
    else:
        proposals = (update, TopicMemoryProposal(content=_content("Other"), evidence_ids=("evidence-0002",)))
    return _stages(probe=probes, global_output=TopicMemoryGlobalOutput(proposals=proposals))


@pytest.mark.parametrize("case", ["invalid_plan", "invalid_evidence", "invalid_reconciliation", "foreign-citation"])
def test_window_validation_preserves_lineage_and_cursor(case: str) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        cursors = SourceCursorRepository()

        def processor(stages):
            return TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )

        try:
            async with profile.database.transaction() as conn:
                notes = [
                    await sources.add(
                        conn,
                        "scope-a",
                        NoteSource(name=f"note-{i}", materialization=SourceMaterialization.CAPTURED, body=text),
                    )
                    for i, text in enumerate(("Beacon morning", "Beacon evening", "Retire morning", "OK"))
                ]
                await hold_claim(conn, "scope-a", binding, "worker-a")
            seed = TopicMemoryProposal(content=_content("Beacon", "morning"), evidence_ids=("evidence-0001",))
            initial = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="Beacon", evidence_ids=seed.evidence_ids),)
                ),
                global_output=TopicMemoryGlobalOutput(proposals=(seed,)),
            )
            assert (await processor(initial).process(_assignment())).outcome.value == "succeeded"
            async with profile.database.transaction() as conn:
                (history,) = await topics.browse_current(conn, "scope-a", limit=10)
                before = await cursors.load(conn, "scope-a", binding)
            assert before is not None
            through = 3 if case == "invalid_plan" else 2
            window = replace(_assignment(through=through, generation=before.generation), source_after=1)
            if case == "foreign-citation":
                for _ in range(MAX_TOPIC_MEMORY_WORK_ATTEMPTS):
                    with pytest.raises(TopicMemoryGenerationError, match="invalid_evidence"):
                        await processor(_update_stages(case)).process(window)
                with pytest.raises(TopicMemoryGenerationError, match="window_attempt_limit"):
                    await processor(_update_stages(case)).process(window)
                async with profile.database.transaction() as conn:
                    budget = await load_topic_memory_work_budget(conn, "scope-a", binding, 1)
                    assert budget is not None and budget["last_error_code"] == "invalid_evidence"
                    assert exhausted_reason(budget) == "window_attempt_limit"
                    assert await cursors.load(conn, "scope-a", binding) == before
                    (unchanged,) = await topics.browse_current(conn, "scope-a", limit=10)
                    assert unchanged.artifact_ref == history.artifact_ref
                return
            assert (await processor(_update_stages(case)).process(window)).outcome.value == "succeeded"
            async with profile.database.transaction() as conn:
                (head,) = await topics.browse_current(conn, "scope-a", limit=10)
                revised = await topics.get_exact(conn, "scope-a", head.artifact_ref)
                after = await cursors.load(conn, "scope-a", binding)
            assert after is not None and after.cursor.sequence == through
            assert head.artifact_ref.revision == 2
            assert revised.topic.content == _content("Beacon", "evening")
            assert revised.topic.lineage.artifacts == (history.artifact_ref,)
            assert revised.topic.lineage.sources == tuple(note.ref for note in notes[1:through])
            tail = replace(_assignment(through=4, generation=after.generation), source_after=through)
            noop = _stages(probe=TopicMemoryProbeOutput(), global_output=None)
            assert (await processor(noop).process(tail)).outcome.value == "succeeded"
            async with profile.database.transaction() as conn:
                cursor = await cursors.load(conn, "scope-a", binding)
                assert cursor is not None and cursor.cursor.sequence == notes[-1].journal_position
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["paraphrases", "independent", "limited-budget"])
def test_shared_search_hits_compare_creates_without_replacing_history(case: str) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING

        def processor(stages):
            return TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )

        try:
            # Only the probes match the existing membership record. No draft shares search terms.
            texts = ("Full rail fare reimbursement", "Train tickets covered entirely")
            if case != "paraphrases":
                texts = (texts[0], "Bicycle storage available")
            async with profile.database.transaction() as conn:
                notes = [
                    await sources.add(
                        conn,
                        "scope-a",
                        NoteSource(name=f"note-{i}", materialization=SourceMaterialization.CAPTURED, body=text),
                    )
                    for i, text in enumerate(("Beacon membership", *texts))
                ]
                await hold_claim(conn, "scope-a", binding, "worker-a")
            seed = TopicMemoryProposal(content=_content("Beacon", "membership"), evidence_ids=("evidence-0001",))
            initial = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="Beacon", evidence_ids=seed.evidence_ids),)
                ),
                global_output=TopicMemoryGlobalOutput(proposals=(seed,)),
            )
            await processor(initial).process(_assignment())
            async with profile.database.transaction() as conn:
                (history,) = await topics.browse_current(conn, "scope-a", limit=10)
                before = await SourceCursorRepository().load(conn, "scope-a", binding)
            assert before is not None
            drafts = tuple(
                TopicMemoryProposal(
                    content=TopicMemoryContent(title=text, summary=text, detail=text),
                    evidence_ids=(f"evidence-{i:04d}",),
                )
                for i, text in enumerate(texts, 1)
            )
            result = drafts
            if case == "paraphrases":
                result = (drafts[0].model_copy(update={"evidence_ids": ("evidence-0001", "evidence-0002")}),)
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=tuple(TopicMemoryProbe(query="Beacon", evidence_ids=draft.evidence_ids) for draft in drafts)
                ),
                global_output=TopicMemoryGlobalOutput(ambiguous=True),
                planner=TopicMemoryPlannerOutput(
                    items=tuple(TopicMemoryPlanItem(probe_ids=(pid,)) for pid in ("probe-0001", "probe-0002"))
                ),
                evolve=tuple(TopicMemoryEvolveOutput(proposal=draft) for draft in drafts),
                reconcile=None if case == "limited-budget" else (TopicMemoryReconcileOutput(proposals=result),),
            )
            if case == "limited-budget":
                stages = replace(stages, stage_input_tokens_limits={"reconcile": 1})
            window = replace(_assignment(through=3, generation=before.generation), source_after=1)
            assert (await processor(stages).process(window)).outcome.value == "succeeded"
            if case != "limited-budget":
                (request,) = stages.reconciler.inputs
                assert request.historical == ()
                assert tuple(draft.content for draft in request.proposals) == tuple(draft.content for draft in drafts)
            async with profile.database.transaction() as conn:
                after = await SourceCursorRepository().load(conn, "scope-a", binding)
                heads = await topics.browse_current(conn, "scope-a", limit=10)
                assert history.artifact_ref in [head.artifact_ref for head in heads]
                created = [
                    (await topics.get_exact(conn, "scope-a", head.artifact_ref)).topic
                    for head in heads
                    if head.artifact_ref != history.artifact_ref
                ]
            assert after is not None and after.cursor.sequence == 3
            if case == "paraphrases":
                (combined,) = created
                assert combined.lineage.sources == (notes[1].ref, notes[2].ref)
            else:
                assert {topic.content.title: topic.lineage.sources for topic in created} == {
                    text: (note.ref,) for text, note in zip(texts, notes[1:], strict=True)
                }
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("sources", [1, 2])
def test_worker_retries_missing_citations_only_for_ambiguous_sources(tmp_path, monkeypatch, sources: int) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    retries = []
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'citations.db'}"),
        inference=InferenceConfig(generation_model="openai-chat:citation-fixture"),
    )

    async def respond(messages, info):
        # Both Probe and Global omit citations until the model receives validation feedback.
        parts = [part for message in messages for part in message.parts]
        value = json.loads(next(part.content for part in parts if isinstance(part, UserPromptPart)))
        citation = {}
        if any(isinstance(part, TextPart) for part in parts):
            retries.append("global" if "probes" in value else "probe")
            citation = {"evidence_ids": [value["evidence"][-1]["evidence_id"]]}
        if "probes" in value:
            output = {"proposals": [{"content": _content("Beacon").model_dump(), **citation}]}
        else:
            output = {"probes": [{"query": "Beacon", **citation}]}
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    async def prepare():
        async with composition.open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            if sources == 2:
                await scope.sources.capture(ContentCapture(source_id="other", content="Unrelated material."))
            await scope.sources.capture(ContentCapture(source_id="beacon", content="Beacon state is durable."))
            async with contexts.database.transaction() as conn:
                await hold_claim(conn, "scope-a", binding, "worker-a")
                intent = await ArtifactProcessingIntentRepository().request(conn, "scope-a", binding)
            return ArtifactProcessingWorkAssignment(
                binding_name=binding,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=intent.requested_generation,
                worker_id="worker-a",
            )

    async def verify():
        async with composition.open_builtin_contexts(config) as contexts, contexts.database.transaction() as conn:
            topics = contexts.repositories.topic_memories
            (head,) = await topics.browse_current(conn, "scope-a", limit=10)
            result = await topics.get_exact(conn, "scope-a", head.artifact_ref)
            assert [source.source_id for source in result.topic.lineage.sources] == ["beacon"]
            cursor = await SourceCursorRepository().load(conn, "scope-a", binding)
            assert cursor is not None and cursor.cursor.sequence == sources

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    completion = run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), asyncio.run(prepare()))
    assert completion.outcome.value == "succeeded"
    asyncio.run(verify())
    assert sorted(retries) == ([] if sources == 1 else ["global", "probe"])


def _planner_assignments(case, history, value, *, retry):
    (probe,) = value["probes"]
    targets = {item["title"]: item["candidate_id"] for item in value["historical"]}
    assert set(targets) == {history["hours"].title, history["fees"].title}
    probes = [probe["probe_id"]]
    update = {"probe_ids": probes, "candidate_id": targets[history["hours"].title]}
    create = {"probe_ids": probes, "create_separately": True}
    if case == "conflicting-flags":
        return [update] if retry else [{**update, "create_separately": True}]
    if case == "two-updates":
        return [update, {"probe_ids": probes, "candidate_id": targets[history["fees"].title]}]
    if retry and case == "corrected-create":
        return [create]
    if retry and case in ("corrected", "foreign-citation", "rebind"):
        return [update]
    return [update, create]


def _planner_model(case, history, content, planner_feedback):
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    async def respond(messages, info):
        prompts = [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)]
        value = json.loads(prompts[0])
        if "probes" in value and "evidence" in value:
            output = {"ambiguous": True}
        elif "probes" in value:
            planner_feedback.append(prompts[1:])
            output = {"items": _planner_assignments(case, history, value, retry=len(prompts) > 1)}
        elif "work_id" in value:
            if case == "corrected-create":
                assert value.get("historical") is None
            else:
                assert value["historical"]["title"] == history["hours"].title
            proposal = {"content": content.model_dump()}
            if case == "foreign-citation":
                proposal["evidence_ids"] = ["evidence-9999"]
            if case == "rebind":
                proposal["candidate_id"] = "candidate-9999"
            output = {"proposal": proposal}
        elif "component_id" in value:
            assert case == "corrected-create"
            output = {"proposals": value["proposals"]}
        else:
            assert "evidence" in value
            output = {"probes": [{"query": "Beacon", "evidence_ids": [e["evidence_id"] for e in value["evidence"]]}]}
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    return FunctionModel(respond)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("corrected", None),
        ("corrected-create", None),
        ("conflicting-flags", None),
        ("update-and-create", "invalid_plan"),
        ("two-updates", "invalid_plan"),
        ("multi-source", "invalid_plan"),
        ("foreign-citation", "invalid_work_item"),
        ("rebind", "invalid_work_item"),
    ],
)
def test_worker_corrects_repeated_planner_targets_or_preserves_history(tmp_path, monkeypatch, case, error) -> None:
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'planner.db'}"),
        inference=InferenceConfig(generation_model="openai-chat:planner-fixture", generation_max_requests=2),
    )
    history = {"hours": _content("Beacon hours"), "fees": _content("Beacon fees")}
    content = _content("Orchid workshop" if case == "corrected-create" else "Beacon hours", "evening")
    planner_feedback = []

    async def open_model(*args, **kwargs):
        model = _planner_model(case, history, content, planner_feedback)
        return model, model

    async def prepare():
        async with composition.open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            text = (
                "Beacon offers an Orchid workshop." if case == "corrected-create" else "Beacon now has evening hours."
            )
            await scope.sources.capture(ContentCapture(source_id="new", content=text))
            if case == "multi-source":
                await scope.sources.capture(ContentCapture(source_id="other", content="Beacon also opens on Sundays."))
            async with contexts.database.transaction() as conn:
                for key, draft in history.items():
                    await contexts.repositories.topic_memories.publish_create(
                        conn, "scope-a", key, TopicMemoryDraft(content=draft), prepare_topic_memory_projection(draft)
                    )
                await hold_claim(conn, "scope-a", binding, "worker-a")
                intent = await ArtifactProcessingIntentRepository().request(conn, "scope-a", binding)
            return ArtifactProcessingWorkAssignment(
                binding_name=binding,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=intent.requested_generation,
                worker_id="worker-a",
            )

    async def verify():
        async with composition.open_builtin_contexts(config) as contexts, contexts.database.transaction() as conn:
            topics = contexts.repositories.topic_memories
            heads = await topics.browse_current(conn, "scope-a", limit=10)
            cursor = await SourceCursorRepository().load(conn, "scope-a", binding)
            refs = {head.artifact_ref.artifact_id: head.artifact_ref for head in heads}
            updated = {"hours"} if case in ("corrected", "conflicting-flags") else set()
            for key in history.keys() - updated:
                assert refs.pop(key).revision == 1
            if error:
                assert cursor is None and not refs
                return
            assert cursor is not None and cursor.cursor.sequence == 1
            (ref,) = refs.values()
            topic = (await topics.get_exact(conn, "scope-a", ref)).topic
            assert topic.content == content
            assert [source.source_id for source in topic.lineage.sources] == ["new"]
            if case == "corrected-create":
                assert ref.revision == 1 and not topic.lineage.artifacts
            else:
                assert ref.artifact_id == "hours" and ref.revision == 2

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    assignment = asyncio.run(prepare())
    spec = TopicMemoryWorkerSpec(config=config)
    if error:
        with pytest.raises(TopicMemoryGenerationError, match=error):
            run_topic_memory_worker(spec, assignment)
    else:
        assert run_topic_memory_worker(spec, assignment).outcome.value == "succeeded"
    first, retry = planner_feedback
    feedback = {
        "conflicting-flags": "create_separately=false",
        "two-updates": "at most one matching target",
    }.get(case, "Never do both")
    assert not first and feedback in retry[0]
    asyncio.run(verify())
