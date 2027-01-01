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

"""Topic updates must remain grounded while shared evidence from different origins is processed together."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING, TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvolveOutput,
    TopicMemoryGenerationError,
    TopicMemoryGlobalOutput,
    TopicMemoryPlanItem,
    TopicMemoryPlannerOutput,
    TopicMemoryProbe,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
)
from powercontext.builtin.inference import GenerationResult, InferenceTimeoutError
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, InvalidRuntimeRequestError
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkAssignment,
)
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryWindowSelector,
)
from powercontext.builtin.runtime.topic_memory_recovery import TopicMemoryRecoveryService
from powercontext.builtin.runtime.topic_memory_scope import TopicMemoryScopeProcessor
from powercontext.builtin.scope import ScopeDraft
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _stages
from tests.e2e.test_source_sharing_processing import _scopes
from tests.processing_claims import hold_claim

_PLAN = "Lin will add the Orders database index on Monday."
_DONE = "Lin has added the Orders database index."


async def _deliver(ctx, origin, user, text):
    row = await ctx.records.create_source(origin, "content", text)
    response = await ctx.source_sharing.subscribe(
        origin, [{"scope_id": user, "subject_id": "lin"}], source_id=row.source_id
    )
    assert response["results"][0]["status"] == "delivered"
    return row.source_id


async def _process(ctx, user, stages, *, after=1, through=2):
    assignment = replace(
        _assignment(through=through, generation=1 if after else None), scope_id=user, source_after=after
    )
    db, sources, topics = ctx.database, ctx.repositories.sources, ctx.repositories.topic_memories
    if not after:
        async with db.transaction() as connection:
            await hold_claim(connection, user, assignment.binding_name, assignment.worker_id)
    processor = TopicMemoryProcessor(
        database=db,
        sources=sources,
        topics=topics,
        stages=stages,
        publisher=TopicMemoryAtomicPublisher(db, sources, topics),
    )
    assert (await processor.process(assignment)).outcome.value == "succeeded"


async def _state(ctx, user):
    async with ctx.database.transaction() as connection:
        cursor = await SourceCursorRepository().load(connection, user, TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
        heads = await ctx.repositories.topic_memories.browse_current(connection, user, limit=10)
        assert cursor is not None
        return cursor.cursor.sequence, {h.summary: (h.artifact_ref.revision, h.source_count) for h in heads}


def _proposal(summary, *ids, target=None):
    return TopicMemoryProposal(
        content=TopicMemoryContent(title="Database index", summary=summary, detail=summary),
        candidate_id=target,
        evidence_ids=ids,
    )


def _probe(*ids):
    return TopicMemoryProbeOutput(probes=(TopicMemoryProbe(query="database index", evidence_ids=ids),))


async def _planned(ctx, text=_PLAN):
    orders, user = await _scopes(ctx)
    inventory = (
        await ctx.scopes.create(
            ScopeDraft(title="Inventory", summary="Inventory", idempotency_key="inventory", processing_enabled=False)
        )
    ).scope_id
    original = await _deliver(ctx, orders, user, text)
    stages = _stages(
        probe=_probe("evidence-0001"),
        global_output=TopicMemoryGlobalOutput(proposals=(_proposal(_PLAN, "evidence-0001"),)),
    )
    await _process(ctx, user, stages, after=0, through=1)
    return orders, inventory, user, original


@pytest.mark.parametrize(("planner", "private"), [(False, False), (True, False), (False, True)])
def test_topic_reply_from_another_origin_cannot_rewrite_a_similar_plan(planner, private):
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, inventory, user, _ = await _planned(ctx)
            reply = "Lin reports that the database index is done."
            if private:
                await ctx.records.capture_source(
                    user, "content", "note", reply, {"scope_reference": {"origin_scope_id": orders}}
                )
            else:
                await _deliver(ctx, inventory, user, reply)
            create = _proposal(reply, "evidence-0001")
            stages = _stages(
                probe=_probe("evidence-0001"),
                global_output=TopicMemoryGlobalOutput(ambiguous=planner, proposals=() if planner else (create,)),
                planner=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),)),
                evolve=(TopicMemoryEvolveOutput(proposal=create),),
            )
            await _process(ctx, user, stages)
            assert await _state(ctx, user) == (2, {_PLAN: (1, 1), reply: (1, 1)})
            request = stages.global_evolver.inputs[0]
            assert not request.historical and not request.probes[0].candidate_ids
            assert "recent_context" not in json.loads(request.evidence[0].content)["metadata"]["scope_reference"]
            if planner:
                assert not stages.planner.inputs[0].historical
                assert stages.evolver.inputs[0].historical is None

    asyncio.run(run())


@pytest.mark.parametrize("has_matching_source", [False, True])
def test_mixed_topic_update_must_cite_at_least_one_matching_origin(has_matching_source):
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, inventory, user, _ = await _planned(ctx)
            await _deliver(ctx, inventory, user, "Lin: The index is done.")
            await _deliver(ctx, orders, user, "Lin: The Orders index is done.")
            both = ("evidence-0001", "evidence-0002")
            cited = both if has_matching_source else both[:1]
            stages = _stages(
                probe=_probe(*both),
                global_output=TopicMemoryGlobalOutput(proposals=(_proposal(_DONE, *cited, target="candidate-0001"),)),
            )
            if has_matching_source:
                await _process(ctx, user, stages, through=3)
                assert await _state(ctx, user) == (3, {_DONE: (2, 2)})
            else:
                with pytest.raises(TopicMemoryGenerationError, match="invalid_target"):
                    await _process(ctx, user, stages, through=3)
                assert await _state(ctx, user) == (1, {_PLAN: (1, 1)})
            request = stages.global_evolver.inputs[0]
            assert request.historical[0].update_requires_any_of == ("evidence-0002",)
            other, same = [json.loads(i.content)["metadata"]["scope_reference"] for i in request.evidence]
            assert "recent_context" not in other
            assert same["recent_context"] == [{"body": _PLAN}]
            assert same["represented_subject"] == "lin"

    asyncio.run(run())


def test_purging_read_only_topic_context_during_generation_prevents_publication():
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, _, user, original = await _planned(ctx)
            await _deliver(ctx, orders, user, "Lin: The index is done.")

            class PurgeDuringGeneration:
                async def generate(self, value, /):
                    assert _PLAN in value.evidence[0].content
                    await ctx.source_sharing.purge(orders, "content", original)
                    return GenerationResult(
                        output=TopicMemoryGlobalOutput(
                            proposals=(_proposal(_DONE, "evidence-0001", target="candidate-0001"),)
                        )
                    )

            stages = replace(
                _stages(probe=_probe("evidence-0001"), global_output=None), global_evolver=PurgeDuringGeneration()
            )
            with pytest.raises(InvalidRuntimeRequestError, match="no longer available"):
                await _process(ctx, user, stages)
            assert await _state(ctx, user) == (1, {_PLAN: (1, 1)})

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["probe", "temporary"])
def test_topic_recent_history_over_budget_does_not_displace_primary_evidence(stage):
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, _, user, _ = await _planned(ctx, text=_PLAN + " 研发计划" * 390)
            await _deliver(ctx, orders, user, _DONE)
            update = _proposal(_DONE, "evidence-0001", target="candidate-0001")
            stages = _stages(probe=_probe("evidence-0001"), global_output=TopicMemoryGlobalOutput(proposals=(update,)))
            # An optional message can fit the probe but block every fragment in the fallback stage.
            stages = replace(stages, stage_input_tokens_limits={stage: 1_500})
            await _process(ctx, user, stages)
            (item,) = stages.probe.inputs[0].evidence
            message = json.loads(item.content)
            assert message["content"] == _DONE
            assert "recent_context" not in message["metadata"]["scope_reference"]
            assert await _state(ctx, user) == (2, {_DONE: (2, 1)})

    asyncio.run(run())


def test_undated_backfill_cannot_reopen_a_topic_completed_later_in_the_same_origin():
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            origin, user = await _scopes(ctx)
            prior = await ctx.records.create_source(origin, "content", "The Orders database index is pending.")
            await _deliver(ctx, origin, user, _DONE)
            stages = _stages(
                probe=_probe("evidence-0001"),
                global_output=TopicMemoryGlobalOutput(proposals=(_proposal(_DONE, "evidence-0001"),)),
            )
            await _process(ctx, user, stages, after=0, through=1)
            await ctx.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=prior.source_id)
            stages = _stages(
                probe=_probe("evidence-0001"),
                global_output=TopicMemoryGlobalOutput(
                    proposals=(_proposal(_PLAN, "evidence-0001", target="candidate-0001"),)
                ),
            )
            await _process(ctx, user, stages)
            assert await _state(ctx, user) == (2, {_DONE: (1, 1)})

    asyncio.run(run())


@pytest.mark.parametrize("purge_supplement", [False, True])
def test_undated_backfills_extend_topic_history_without_resetting_the_newer_fact(purge_supplement):
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            origin, user = await _scopes(ctx)
            details = ("The index uses the order key.", "The index is awaiting verification.")
            supplements = (*details, details[0])
            earlier = [await ctx.records.create_source(origin, "content", text) for text in supplements]
            pending = await ctx.records.create_source(origin, "content", "The Orders database index is pending.")

            async def publish(summary, detail, *, initial=False):
                update = TopicMemoryProposal(
                    content=TopicMemoryContent(title="Database index", summary=summary, detail=detail),
                    candidate_id=None if initial else "candidate-0001",
                    evidence_ids=("evidence-0001",),
                )
                probe = _stages(probe=_probe("evidence-0001"), global_output=None).probe
                await _invoke(ctx, user, probe, output=TopicMemoryGlobalOutput(proposals=(update,)))
                async with ctx.database.transaction() as connection:
                    topics = ctx.repositories.topic_memories
                    (head,) = await topics.browse_current(connection, user, limit=10)
                    return (await topics.get_exact(connection, user, head.artifact_ref)).topic

            await _deliver(ctx, origin, user, _DONE)
            topic = await publish(_DONE, _DONE, initial=True)
            for row, text in zip(earlier, supplements, strict=True):
                await ctx.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=row.source_id)
                topic = await publish(f"{_DONE} {text}", f"{topic.content.detail}\n{text}")
                assert topic.content.summary == _DONE
                assert topic.content.detail.startswith(_DONE)
                assert topic.content.detail.count(text) == 1
                assert text in topic.content.detail.partition("[Earlier context]")[2]
            assert topic.revision == 3
            assert all(text in topic.content.detail for text in details)

            if purge_supplement:
                await ctx.source_sharing.purge(origin, "content", earlier[1].source_id)
            # The pending message is newer than both supplements, but predates completion.
            await ctx.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=pending.source_id)
            assert await publish(_PLAN, _PLAN) == topic
            assert await _state(ctx, user) == (5, {_DONE: (3, 1)})

    asyncio.run(run())


async def _invoke(ctx, user, probe, *, enabled=True, request=True, output=None, probe_limit=None):
    db, sources, topics = ctx.database, ctx.repositories.sources, ctx.repositories.topic_memories
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    async with db.transaction() as connection:
        intents = ArtifactProcessingIntentRepository()
        if request:
            await intents.request(connection, user, binding)
            await hold_claim(connection, user, binding, "worker")
        intent = await intents.load(connection, user, binding)
        assert intent is not None
    assignment = ArtifactProcessingWorkAssignment(
        binding_name=binding,
        artifact_family="topic-memory",
        scope_id=user,
        worker_id="worker",
        claimed_request_generation=intent.requested_generation,
    )
    stages = replace(_stages(probe=None, global_output=output), probe=probe)
    processor = TopicMemoryScopeProcessor(
        db,
        TopicMemoryProcessor(
            database=db,
            sources=sources,
            topics=topics,
            stages=stages,
            publisher=TopicMemoryAtomicPublisher(db, sources, topics),
        ),
        TopicMemoryWindowSelector(
            db, sources, stages.estimator, context_window_tokens=100_000, input_tokens_limit=probe_limit
        ),
        independent_cursors=enabled,
    )
    assert (await processor.process(assignment)).outcome.value == "succeeded"


class _Origins:
    def __init__(self, failure=None):
        self.messages = []
        self.failure = failure

    async def generate(self, value, /):
        messages = [json.loads(item.content)["content"] for item in value.evidence]
        self.messages.append(messages)
        if self.failure and messages[0] == _PLAN:
            if self.failure == "timeout":
                raise InferenceTimeoutError("generate", 2)
            raise TopicMemoryGenerationError(self.failure)
        return GenerationResult(output=TopicMemoryProbeOutput(probes=()))


@pytest.mark.parametrize("enabled", [True, False])
def test_topic_snapshot_retires_only_after_every_origin_has_consumed_its_positions(enabled):
    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, user = await _scopes(ctx)
            await _deliver(ctx, orders, user, _PLAN)
            await ctx.records.create_source(user, "content", "Private note")
            await _deliver(ctx, orders, user, _DONE)
            probe = _Origins()
            await _invoke(ctx, user, probe, enabled=enabled)
            assert probe.messages == (
                [[_PLAN, _DONE], ["Private note"]] if enabled else [[_PLAN, "Private note", _DONE]]
            )
            status = await TopicMemoryRecoveryService(ctx.database).status(user)
            assert (status.state, status.source_cursor, status.target_source_through) == ("idle", 3, None)

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "invalid_topic_placeholder", "source_complexity_limit"])
def test_topic_origin_failure_retains_its_budget_and_allows_other_origins_after_reopen(tmp_path, failure):
    async def run():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'topic.db'}"))
        probe = _Origins(failure)
        async with open_builtin_contexts(config) as ctx:
            orders, user = await _scopes(ctx)
            await _deliver(ctx, orders, user, _PLAN)
            await ctx.records.create_source(user, "content", "Private note")
            await _deliver(ctx, orders, user, _DONE)
            with pytest.raises(InferenceTimeoutError if failure == "timeout" else TopicMemoryGenerationError):
                await _invoke(ctx, user, probe)
            assert probe.messages == [[_PLAN, _DONE]]
            status = await TopicMemoryRecoveryService(ctx.database).status(user)
            assert (status.state, status.source_cursor, status.target_source_through) == ("pending", 0, 3)

        async with open_builtin_contexts(config) as ctx:
            recovery = TopicMemoryRecoveryService(ctx.database)
            probe.failure = None
            if failure == "source_complexity_limit":
                with pytest.raises(ArtifactProcessingBlockedError):
                    await _invoke(ctx, user, probe, request=False)
                assert probe.messages == [[_PLAN, _DONE], ["Private note"]]
                status = await recovery.status(user)
                assert status.state == "blocked" and status.source_cursor == 0
                assert status.block and (
                    status.block.source_after,
                    status.block.source_through,
                    status.block.attempts,
                ) == (0, 3, 1)
                await recovery.retry(user, status.block.block_id)
            await _invoke(ctx, user, probe, request=False)
            resumed = [[_PLAN], [_DONE]] if failure == "timeout" else [[_PLAN, _DONE]]
            assert probe.messages == [[_PLAN, _DONE], ["Private note"], *resumed]
            status = await recovery.status(user)
            assert (status.state, status.source_cursor, status.target_source_through) == ("idle", 3, None)

    asyncio.run(run())


@pytest.mark.parametrize("tight_probe", [False, True])
def test_topic_publication_preserves_sparse_evidence_ids_across_purge_and_budget_splits(tight_probe):
    class Probe(_Origins):
        async def generate(self, value, /):
            empty = await super().generate(value)
            if _DONE not in self.messages[-1]:
                return empty
            return GenerationResult(output=_probe(*(item.evidence_id for item in value.evidence)))

    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, user = await _scopes(ctx)
            inventory = (
                await ctx.scopes.create(
                    ScopeDraft(
                        title="Inventory", summary="Inventory", idempotency_key="inventory", processing_enabled=False
                    )
                )
            ).scope_id
            await _deliver(ctx, orders, user, _PLAN)
            await _deliver(ctx, inventory, user, "Other project")
            purged = await _deliver(ctx, orders, user, "Withdrawn")
            await _deliver(ctx, orders, user, _DONE)
            await ctx.source_sharing.purge(orders, "content", purged)
            probe = Probe()
            ids = ("evidence-0001",) if tight_probe else ("evidence-0001", "evidence-0003")
            output = TopicMemoryGlobalOutput(proposals=(_proposal(_DONE, *ids),))
            await _invoke(ctx, user, probe, output=output, probe_limit=1 if tight_probe else None)
            assert probe.messages == (
                [[_PLAN], ["Other project"], [_DONE]] if tight_probe else [[_PLAN, _DONE], ["Other project"]]
            )
            assert await _state(ctx, user) == (4, {_DONE: (1, len(ids))})

    asyncio.run(run())


def test_topic_worker_timeout_is_charged_to_the_active_origin_not_an_earlier_gap():
    from powercontext.builtin.persistence.topic_memory_budget import (
        load_topic_memory_work_budget,
        record_topic_memory_work_failure,
    )
    from powercontext.builtin.persistence.topic_memory_recovery import read_topic_memory_processing_status
    from powercontext.builtin.processing_status import ProcessingStatusInspector

    async def run():
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as ctx:
            orders, user = await _scopes(ctx)
            await _deliver(ctx, orders, user, _PLAN)
            await ctx.records.create_source(user, "content", "Private note")
            with pytest.raises(TopicMemoryGenerationError):
                await _invoke(ctx, user, _Origins("source_complexity_limit"))
            binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING

            class Interrupted:
                async def generate(self, value, /):
                    async with ctx.database.transaction() as connection:
                        status = await ProcessingStatusInspector().status(
                            connection, user, "topic-memory", include_dream=False
                        )
                        assert status.state == "pending" and status.block is None
                        live = await read_topic_memory_processing_status(connection, user, binding)
                        assert live["source_cursor"] == 0 and live["budget"]["source_after"] == 1
                    raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                await _invoke(ctx, user, Interrupted(), request=False)
            async with ctx.database.transaction() as connection:
                await record_topic_memory_work_failure(connection, user, binding, "worker_timeout")
                failed = await load_topic_memory_work_budget(connection, user, binding, 0)
                interrupted = await load_topic_memory_work_budget(connection, user, binding, 1)
                assert failed and failed["last_error_code"] == "source_complexity_limit"
                assert interrupted and interrupted["last_error_code"] == "worker_timeout"

    asyncio.run(run())
