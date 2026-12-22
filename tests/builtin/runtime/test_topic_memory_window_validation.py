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
from powercontext.builtin.runtime.processing_recovery import Invocation
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryWorkerSpec,
    run_topic_memory_worker,
)
from powercontext.builtin.sources import ContentCapture
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_topic_memory_content_admission import _placeholder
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


@pytest.mark.parametrize("case", ["paraphrases", "independent", "limited-budget", "keep-history", "keep-secondary"])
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
            # Only the secondary-hit case also matches the membership record through the draft content.
            texts = ("Full rail fare reimbursement", "Train tickets covered entirely")
            combine = case in {"paraphrases", "keep-history", "keep-secondary"}
            if case == "keep-secondary":
                texts = ("Beacon membership reimbursement", "Membership dues refunded")
            elif not combine:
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
            if combine:
                result = (drafts[0].model_copy(update={"evidence_ids": ("evidence-0001", "evidence-0002")}),)
            # The planner can mistake a membership for a reimbursement policy. Keep its original revision.
            target = "candidate-0001" if case == "keep-history" else None
            keep = ("candidate-0001",) if case in {"keep-history", "keep-secondary"} else ()
            reconciled = TopicMemoryReconcileOutput(proposals=result, keep_candidate_ids=keep)
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=tuple(TopicMemoryProbe(query="Beacon", evidence_ids=draft.evidence_ids) for draft in drafts)
                ),
                global_output=TopicMemoryGlobalOutput(ambiguous=True),
                planner=TopicMemoryPlannerOutput(
                    items=(
                        TopicMemoryPlanItem(probe_ids=("probe-0001",), candidate_id=target),
                        TopicMemoryPlanItem(probe_ids=("probe-0002",), create_separately=target is not None),
                    )
                ),
                evolve=tuple(TopicMemoryEvolveOutput(proposal=draft) for draft in drafts),
                reconcile=None if case == "limited-budget" else (reconciled,),
            )
            if case == "limited-budget":
                stages = replace(stages, stage_input_tokens_limits={"reconcile": 1})
            window = replace(_assignment(through=3, generation=before.generation), source_after=1)
            assert (await processor(stages).process(window)).outcome.value == "succeeded"
            if case != "limited-budget":
                (request,) = stages.reconciler.inputs
                assert tuple(slot.candidate_id for slot in request.historical) == keep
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
            if combine:
                (combined,) = created
                assert combined.content == drafts[0].content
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
    probe = value["probes"][0]
    targets = {item["title"]: item["candidate_id"] for item in value["historical"]}
    assert set(targets) == {history["hours"].title, history["fees"].title}
    probes = [probe["probe_id"]]
    update = {"probe_ids": probes, "candidate_id": targets[history["hours"].title]}
    create = {"probe_ids": probes, "create_separately": True}
    if case == "shared-hit":
        return [update, {"probe_ids": [value["probes"][1]["probe_id"]]}]
    if case == "unknown-probe":
        return [update, create, {"probe_ids": ["probe-9999"]}]
    if case == "missing-probe":
        # Conflicting actions on the first probe must not hide the missing second probe.
        return [{**update, "create_separately": True}]
    if case == "ineligible-target":
        return [update, create, {**update, "candidate_id": "candidate-9999"}]
    if case == "conflicting-flags":
        return [update] if retry else [{**update, "create_separately": True}]
    if case == "two-updates":
        return [update, {"probe_ids": probes, "candidate_id": targets[history["fees"].title]}]
    if retry and case == "corrected-create":
        return [create]
    if retry and case in ("corrected", "foreign-citation", "rebind"):
        return [update]
    return [update, create]


def _reconcile_unbound_draft(case, history, value):
    (draft,) = value["proposals"]
    assert draft.get("candidate_id") is None
    if case == "empty-reconciliation":
        return []
    if case == "foreign-reconcile":
        return [{**draft, "candidate_id": "candidate-9999"}]
    if case in ("corrected-create", "two-updates"):
        return [draft]
    if case == "lost-citation":
        assert len(draft["evidence_ids"]) == 2
        draft = {**draft, "evidence_ids": draft["evidence_ids"][:1]}
    targets = {item["title"]: item["candidate_id"] for item in value["historical"]}
    return [{**draft, "candidate_id": targets[history["hours"].title]}]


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
            if case in ("corrected", "conflicting-flags", "foreign-citation", "rebind"):
                assert value["historical"]["title"] == history["hours"].title
            else:
                assert value.get("historical") is None
            proposal = {"content": content.model_dump()}
            if case in ("multi-source", "lost-citation"):
                proposal["evidence_ids"] = [e["evidence_id"] for e in value["evidence"]]
            if case == "foreign-citation":
                proposal["evidence_ids"] = ["evidence-9999"]
            if case == "rebind":
                proposal["candidate_id"] = "candidate-9999"
            output = {"proposal": None if case == "empty-evolution" else proposal}
        elif "component_id" in value:
            output = {"proposals": _reconcile_unbound_draft(case, history, value)}
        else:
            assert "evidence" in value
            queries = ["Beacon", "Beacon hours"] if case in ("shared-hit", "missing-probe") else ["Beacon"]
            ids = [e["evidence_id"] for e in value["evidence"]]
            output = {"probes": [{"query": query, "evidence_ids": ids} for query in queries]}
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    return FunctionModel(respond)


def _planner_window(tmp_path, monkeypatch, model, history, text, *, other_text=None):
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'planner.db'}"),
        inference=InferenceConfig(generation_model="openai-chat:planner-fixture", generation_max_requests=2),
    )

    async def open_model(*args, **kwargs):
        return model, model

    async def prepare():
        async with composition.open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            await scope.sources.capture(ContentCapture(source_id="new", content=text))
            if other_text:
                await scope.sources.capture(ContentCapture(source_id="other", content=other_text))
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

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    return TopicMemoryWorkerSpec(config=config), asyncio.run(prepare())


@pytest.mark.parametrize(
    ("outputs", "error", "expected"),
    [
        (("placeholder", "valid"), "invalid_topic_placeholder", ("invalid_output", "success")),
        (("valid", "placeholder"), "invalid_topic_placeholder", ("success", "invalid_output")),
        (("placeholder", "placeholder"), "invalid_topic_placeholder", ("invalid_output", "invalid_output")),
        (("placeholder", "empty"), "invalid_topic_placeholder", ("invalid_output", "success")),
        (("placeholder", "wrong_target"), "invalid_work_item", ("invalid_output", "invalid_output")),
    ],
)
def test_batch_rejections_preserve_individual_evolve_outcomes(tmp_path, monkeypatch, outputs, error, expected) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    responses = iter(outputs)

    async def respond(messages, info):
        prompt = next(part.content for msg in messages for part in msg.parts if isinstance(part, UserPromptPart))
        value = json.loads(prompt)
        if "probes" in value and "evidence" in value:
            output = {"ambiguous": True}
        elif "probes" in value:
            output = {"items": [{"probe_ids": [probe["probe_id"]]} for probe in value["probes"]]}
        elif "work_id" in value:
            response = next(responses)
            content = _placeholder() if response == "placeholder" else _content("Zircon")
            proposal = {"content": content.model_dump()}
            if response == "wrong_target":
                proposal["candidate_id"] = "candidate-missing"
            output = {"proposal": None if response == "empty" else proposal}
        else:
            output = {"probes": [{"query": "Beacon"}, {"query": "Zircon"}]}
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    spec, assignment = _planner_window(
        tmp_path, monkeypatch, FunctionModel(respond), {}, "Beacon and Zircon use SQLite."
    )
    invocation = Invocation(frozenset())
    with invocation.bind(), pytest.raises(TopicMemoryGenerationError, match=error):
        run_topic_memory_worker(spec, assignment)
    evolve = invocation.calls[-1].contract
    assert tuple(call.result for call in invocation.calls if call.contract == evolve) == expected


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("corrected", None),
        ("corrected-create", None),
        ("conflicting-flags", None),
        ("update-and-create", None),
        ("two-updates", None),
        ("multi-source", None),
        ("shared-hit", None),
        ("unknown-probe", "invalid_plan"),
        ("missing-probe", "invalid_plan"),
        ("ineligible-target", "invalid_plan"),
        ("empty-evolution", "invalid_plan"),
        ("empty-reconciliation", "invalid_plan"),
        ("lost-citation", "invalid_plan"),
        ("foreign-reconcile", "identity_merge"),
        ("foreign-citation", "invalid_work_item"),
        ("rebind", "invalid_work_item"),
    ],
)
def test_worker_corrects_repeated_planner_targets_or_preserves_history(tmp_path, monkeypatch, case, error) -> None:
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    history = {"hours": _content("Beacon hours"), "fees": _content("Beacon fees")}
    creates = case in ("corrected-create", "two-updates")
    content = _content("Orchid workshop" if creates else "Beacon hours", "evening")
    planner_feedback = []

    text = "Beacon offers an Orchid workshop." if creates else "Beacon now has evening hours."
    model = _planner_model(case, history, content, planner_feedback)
    other_text = "Beacon also opens on Sundays." if case in ("multi-source", "lost-citation") else None
    spec, assignment = _planner_window(tmp_path, monkeypatch, model, history, text, other_text=other_text)

    async def verify():
        async with composition.open_builtin_contexts(spec.config) as contexts, contexts.database.transaction() as conn:
            topics = contexts.repositories.topic_memories
            heads = await topics.browse_current(conn, "scope-a", limit=10)
            cursor = await SourceCursorRepository().load(conn, "scope-a", binding)
            refs = {head.artifact_ref.artifact_id: head.artifact_ref for head in heads}
            updated = set() if error or creates else {"hours"}
            for key in history.keys() - updated:
                assert refs.pop(key).revision == 1
            if error:
                assert cursor is None and not refs
                return
            expected_sources = ["new", "other"] if case == "multi-source" else ["new"]
            assert cursor is not None and cursor.cursor.sequence == len(expected_sources)
            (ref,) = refs.values()
            topic = (await topics.get_exact(conn, "scope-a", ref)).topic
            assert topic.content == content
            assert [source.source_id for source in topic.lineage.sources] == expected_sources
            if creates:
                assert ref.revision == 1 and not topic.lineage.artifacts
            else:
                assert ref.artifact_id == "hours" and ref.revision == 2

    if error:
        invocation = Invocation(frozenset())
        with invocation.bind(), pytest.raises(TopicMemoryGenerationError, match=error):
            run_topic_memory_worker(spec, assignment)
        if case in ("empty-evolution", "empty-reconciliation", "lost-citation"):
            # Only Planner exhausted correction. An incomplete fallback cannot
            # turn a valid later response into a second model failure.
            assert sum(call.result == "invalid_output" for call in invocation.calls) == 1
            assert invocation.calls[-1].result == "success"
    else:
        assert run_topic_memory_worker(spec, assignment).outcome.value == "succeeded"
    first, retry = planner_feedback
    feedback = {
        "conflicting-flags": "create_separately=false",
        "two-updates": "at most one matching target",
        "shared-hit": "shares a hit",
        "unknown-probe": "supplied probe IDs",
        "missing-probe": "probe #2 is missing",
        "ineligible-target": "candidate listed",
    }.get(case, "Never do both")
    assert not first and feedback in retry[0]
    asyncio.run(verify())


def _conflicting_reconciliation(result, changes, value, targets, feedback):
    corrected = result == "corrected" and any("separate corrections" in prompt for prompt in feedback)
    retained = "fees" if result == "fees-only" else "hours"
    proposals = [
        {"candidate_id": targets[item.title], "content": item.model_dump()}
        for key, item in changes.items()
        if key == retained or result in ("both", "swapped-citations") or corrected
    ]
    if result == "keep-all":
        return {
            "proposals": [{"content": item.model_dump()} for item in changes.values()],
            "keep_candidate_ids": list(targets.values()),
        }
    if result == "duplicate-update":
        proposals.append({"content": changes["hours"].model_dump()})
        return {"proposals": proposals, "keep_candidate_ids": [targets["Beacon fees"]]}
    if result == "hours-and-create":
        proposals.append({"content": _content("Orchid workshop").model_dump()})
    if result == "keep-and-create":
        proposals.append({"content": changes["workshop"].model_dump()})
    if result == "keep-two-one-create":
        proposals.append({"content": changes["fees"].model_dump()})
        return {"proposals": proposals, "keep_candidate_ids": [targets["Beacon fees"], targets["Beacon parking"]]}
    if result == "swapped-citations":
        citations = {draft["content"]["title"]: draft["evidence_ids"] for draft in value["proposals"]}
        proposals[0]["evidence_ids"] = citations[changes["fees"].title]
        proposals[1]["evidence_ids"] = citations[changes["hours"].title]
        assert proposals[0]["evidence_ids"] != proposals[1]["evidence_ids"]
    if result in ("hours-and-keep", "keep-and-create"):
        return {"proposals": proposals, "keep_candidate_ids": [targets["Beacon fees"]]}
    return {"proposals": proposals}


def _conflicting_plan(conflict, probes, targets):
    items = [{"probe_ids": [p["probe_id"]], "candidate_id": targets[p["query"]]} for p in probes]
    # Repeat the conflict even after Planner feedback.
    if conflict == "create":
        items.append({"probe_ids": items[0]["probe_ids"]})
    else:
        items.append({**items[0], "candidate_id": items[1]["candidate_id"]})
        if conflict == "both-compete":
            items.append({**items[1], "candidate_id": items[0]["candidate_id"]})
        if conflict == "extra-target":
            items.append({**items[0], "candidate_id": targets["Beacon parking"]})
    return {"items": items}


def _conflicting_updates_model(result, changes, combined, focused, conflict):
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    by_focus = {(item.title,): item for item in changes.values()}
    by_evidence = {}

    async def respond(messages, info):
        prompts = [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)]
        assert all("independent_targets" not in prompt for prompt in prompts)
        value = json.loads(prompts[0])
        targets = {item["title"]: item["candidate_id"] for item in value.get("historical") or ()}
        if "probes" in value and "evidence" in value:
            output = {"ambiguous": True}
        elif "probes" in value:
            if result == "keep-and-create":
                targets[changes["workshop"].title] = targets["Beacon fees"]
            else:
                assert all(set(probe["candidate_ids"]) == set(targets.values()) for probe in value["probes"])
            output = _conflicting_plan(conflict, value["probes"], targets)
        elif "work_id" in value:
            assert value.get("historical") is None
            focus = tuple(value.get("focus", ()))
            focused.add(focus)
            draft = by_focus.get(focus) or by_evidence.get(value["evidence"][0]["evidence_id"], combined)
            output = {"proposal": {"content": draft.model_dump()}}
        elif "component_id" in value:
            output = _conflicting_reconciliation(result, changes, value, targets, prompts[1:])
        elif result == "swapped-citations":
            ids = (source["evidence_id"] for source in value["evidence"])
            by_evidence.update(zip(ids, changes.values(), strict=True))
            output = {"probes": [{"query": item.title, "evidence_ids": [eid]} for eid, item in by_evidence.items()]}
        else:
            output = {"probes": [{"query": item.title} for item in changes.values()]}
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    return FunctionModel(respond)


def _beacon_topic(name, fact):
    return TopicMemoryContent(title=f"Beacon {name}", summary=fact, detail=fact)


def _beacon_corrections(conflict, result):
    history = {
        "hours": _beacon_topic("hours", "Beacon closes at 4pm."),
        "fees": _beacon_topic("fees", "Beacon costs two dollars."),
    }
    changes = {
        "hours": _beacon_topic("hours", "Beacon closes at 7pm."),
        "fees": _beacon_topic("fees", "Beacon costs five dollars."),
    }
    text = "Beacon now closes at 7pm and costs five dollars."
    if result == "keep-and-create":
        workshop = _beacon_topic("Orchid workshop fees", "Beacon offers an Orchid workshop with separate fees.")
        changes = {"hours": changes["hours"], "workshop": workshop}
        text = f"{changes['hours'].summary} {workshop.summary}"
    if result == "keep-two-one-create" or conflict == "extra-target":
        history["parking"] = _beacon_topic("parking", "Beacon has outdoor parking.")
    if result == "keep-two-one-create":
        changes["parking"] = _beacon_topic("parking", "Beacon has underground parking.")
        text += " " + changes["parking"].summary
    return history, changes, text


@pytest.mark.parametrize(
    ("conflict", "result"),
    [
        ("create", "both"),
        ("create", "corrected"),
        ("create", "hours-only"),
        ("create", "hours-and-create"),
        ("create", "swapped-citations"),
        ("create", "hours-and-keep"),
        ("create", "keep-and-create"),
        ("create", "keep-two-one-create"),
        ("create", "keep-all"),
        ("competing", "both"),
        ("competing", "corrected"),
        ("competing", "hours-only"),
        ("competing", "fees-only"),
        ("competing", "duplicate-update"),
        ("competing", "swapped-citations"),
        ("both-compete", "both"),
        ("both-compete", "fees-only"),
        ("both-compete", "swapped-citations"),
        ("extra-target", "hours-only"),
    ],
)
def test_planner_conflict_preserves_independent_updates(tmp_path, monkeypatch, conflict, result) -> None:
    history, changes, text = _beacon_corrections(conflict, result)
    focused = set()
    succeeds = result in ("both", "corrected", "keep-and-create")

    model = _conflicting_updates_model(result, changes, _beacon_topic("hours and fees", text), focused, conflict)
    other_text = None
    if result == "swapped-citations":
        text, other_text = changes["hours"].summary, changes["fees"].summary
    spec, assignment = _planner_window(tmp_path, monkeypatch, model, history, text, other_text=other_text)
    if succeeds:
        assert run_topic_memory_worker(spec, assignment).outcome.value == "succeeded"
    else:
        with pytest.raises(TopicMemoryGenerationError, match="invalid_plan"):
            run_topic_memory_worker(spec, assignment)

    async def verify():
        async with composition.open_builtin_contexts(spec.config) as contexts, contexts.database.transaction() as conn:
            topics = contexts.repositories.topic_memories
            heads = await topics.browse_current(conn, "scope-a", limit=10)
            cursor = await SourceCursorRepository().load(conn, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            refs = {head.artifact_ref.artifact_id: head.artifact_ref for head in heads}
            if result == "keep-and-create":
                assert refs.pop("fees").revision == 1
                (created,) = refs.keys() - {"hours"}
                refs["workshop"] = refs.pop(created)
                assert set(refs) == set(changes)
            else:
                assert set(refs) == set(history)
            if not succeeds:
                assert cursor is None and all(ref.revision == 1 for ref in refs.values())
                return
            assert cursor is not None and cursor.cursor.sequence == 1
            for key, ref in refs.items():
                revised = (await topics.get_exact(conn, "scope-a", ref)).topic
                assert ref.revision == (1 if key == "workshop" else 2) and revised.content == changes[key]
                assert [source.source_id for source in revised.lineage.sources] == ["new"]

    asyncio.run(verify())
    if other_text is None and conflict != "extra-target":
        assert focused == {(item.title,) for item in changes.values()}
