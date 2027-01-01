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

"""A late delivery must be compared with the original order of previously published facts."""

from __future__ import annotations

import asyncio
import json

import pytest

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryReconciliationOutput
from powercontext.builtin.inference import (
    GenerationResult,
    InferenceBudgetExceededError,
    TokenEstimator,
    TokenEstimatorProfile,
    character_token_estimator,
)
from powercontext.builtin.inference.budget import AdmissionDecision
from powercontext.builtin.inference.input_guard import check_retry_inputs
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor, _RevisionReconciler
from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts, _input_estimate, _write
from tests.e2e.test_source_sharing_processing import _scopes, _shared

_FRIDAY = "Lin prefers Friday delivery."
_MONDAY = "Lin prefers Monday delivery."


def _keep_existing(request):
    (target,) = request.related
    return GenerationResult(
        output=AtomicMemoryReconciliationOutput(
            action="noop",
            compared_ids=(target.item_id,),
            target_ids=(target.item_id,),
            reason="Keep current preference.",
        )
    )


def test_one_pass_completion_preserves_pending_task_from_another_group():
    pending = "Lin's delivery report is pending."
    completed = "Lin's delivery report is complete."

    def complete(shown):
        # Try to consume the first target offered by either recall or recheck.
        entry = shown["recheck"][0] if "recheck" in shown else shown
        if targets := entry["existing_memories"]:
            action = "merge" if "recheck" in shown else "revise"
            return {"operations": [_write(action, completed, targets[0]["id"], id=entry.get("id"))]}
        return {"operations": [_write("create", completed)]}

    async def run():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_RevisionReconciler(),
            estimator=character_token_estimator(),
            conversation=_Conversation(
                _facts("delivery report"),
                {"operations": [_write("create", pending)]},
                _facts("delivery report"),
                complete,
                complete,
            ),
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(atomic_memory_related_mode="fts", atomic_memory_processing_mode="one_pass"),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            origin, user = await _scopes(runtime)
            other = await runtime.scopes.create(
                ScopeDraft(title="Other group", summary="Deliveries", idempotency_key="other", processing_enabled=False)
            )
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, other.scope_id, user, "task", pending)
            assert (await memory.flush()).current_cursor == 1
            (original,) = (await memory.list()).items
            done = await _shared(runtime, origin, user, "done", completed)
            assert (await memory.flush()).current_cursor == 2
            records = {item.artifact.content.text: item for item in (await memory.list()).items}
            assert set(records) == {pending, completed}
            assert records[pending] == original
            (source,) = records[completed].artifact.lineage.sources
            assert source.source_id == done.source_id

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["one_pass", "recheck", "per_candidate"])
@pytest.mark.parametrize("delivery", ["older", "newer", "later_effective"])
def test_backfilled_memory_preserves_newer_facts_without_replaying_the_body(mode, delivery):
    backfill = delivery != "newer"
    metadata = {"effective_at": "2099-04-06"} if delivery == "later_effective" else {}
    comparisons = []

    def existing(shown):
        entry = shown["recheck"][0] if mode == "recheck" else shown
        (memory,) = entry["existing_memories"]
        comparisons.append(memory)
        # Deliberately ignore the supplied chronology and try to overwrite the published preference.
        operation = _write("merge" if mode == "recheck" else "revise", _MONDAY, memory["id"])
        return {"operations": [{**operation, "id": entry.get("id")}]}

    class Reconciler(_RevisionReconciler):
        async def generate(self, request, /):
            if not request.related:
                return await super().generate(request)
            (published,) = [item for item in request.model_dump(mode="json")["evidence"] if "artifact_ref" in item]
            comparisons.append({**published, **request.related[0].model_dump(mode="json")})
            assert bool(request.backfill_rule) is backfill
            return await super().generate(request)

    async def run():
        turns = (
            (_facts("unrelated topic"), {"operations": [_write("create", _MONDAY)]}, existing)
            if mode == "recheck"
            else (_facts("Lin delivery"), existing)
        )
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=Reconciler(),
            estimator=character_token_estimator(),
            conversation=_Conversation(_facts("Lin delivery"), {"operations": [_write("create", _FRIDAY)]}, *turns),
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(
                atomic_memory_related_mode="fts",
                atomic_memory_processing_mode="one_pass" if mode == "recheck" else mode,
            ),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            group = runtime.sources.for_scope(origin)
            if backfill:
                await group.capture(CaptureSource(source_id="51", content=_MONDAY, metadata=metadata))
            await group.capture(
                CaptureSource(
                    source_id="52",
                    content=_FRIDAY + "\nOther group discussion.",
                    metadata={"private_note": "unrelated metadata"},
                )
            )
            if not backfill:
                await group.capture(CaptureSource(source_id="53", content=_MONDAY, metadata={}))
            assert runtime.atomic_memory is not None and runtime.source_sharing is not None
            memory = runtime.atomic_memory.for_scope(user)
            for cursor, name in enumerate(("52", "51" if backfill else "53"), 1):
                await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=name)
                assert (await memory.flush()).current_cursor == cursor
            (record,) = (await memory.list()).items
            assert record.artifact.content.text == (_FRIDAY if delivery == "older" else _MONDAY)
            assert record.artifact.revision == (1 if delivery == "older" else 2)
            (previous,) = comparisons
            (order,) = previous["source_chronology"]
            assert order["origin_scope_id"] == origin
            assert order["origin_source_id"] == "52"
            assert order["origin_journal_position"] == (2 if backfill else 1)
            assert order["origin_saved_at"]
            assert previous.get("older_recording_ids", []) == (["source:2"] if backfill else [])
            assert "Other group discussion." not in json.dumps(previous)
            assert "unrelated metadata" not in json.dumps(previous)

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True], ids=["before-commit", "before-resend"])
def test_purged_chronology_invalidates_decision_but_keeps_published_memory(retry):
    async def run():
        prior_times = []

        class Reconciler(_RevisionReconciler):
            async def generate(self, request, /):
                if not request.related:
                    return await super().generate(request)
                (published,) = [item for item in request.model_dump(mode="json")["evidence"] if "artifact_ref" in item]
                prior_times.append("source_chronology" in published)
                if not prior_times[-1]:
                    return _keep_existing(request)
                assert runtime.source_sharing is not None
                await runtime.source_sharing.purge(origin, "content", "52")
                if retry:
                    await check_retry_inputs()
                    pytest.fail("A model retry must not reuse a purged reference")
                # The stale revision must be discarded before it can replace the published preference.
                return await super().generate(request)

        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(), reconciler=Reconciler(), estimator=character_token_estimator()
        )
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(atomic_memory_related_mode="fts"))
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None and runtime.source_sharing is not None
            memory = runtime.atomic_memory.for_scope(user)
            for cursor, (name, text) in enumerate((("52", _FRIDAY), ("53", _MONDAY)), 1):
                await runtime.sources.for_scope(origin).capture(
                    CaptureSource(source_id=name, content=text, metadata={})
                )
                await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=name)
                assert (await memory.flush()).current_cursor == cursor
            assert prior_times == [True, False]
            (record,) = (await memory.list()).items
            assert record.artifact.content.text == _FRIDAY

    asyncio.run(run())


def test_two_replies_share_one_earlier_reference_without_optional_roles():
    requests = []

    class Extractor:
        async def generate(self, request, /):
            requests.append(request.model_dump(mode="json"))
            return GenerationResult(output=AtomicMemoryExtractionOutput())

    async def run():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(), reconciler=_RevisionReconciler(), estimator=character_token_estimator()
        )
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), candidate_pipeline=pipeline) as rt:
            origin, user = await _scopes(rt)
            assert rt.atomic_memory is not None
            memory = rt.atomic_memory.for_scope(user)
            await _shared(rt, origin, user, "question", "Is the rollout complete?", subject_id=None)
            assert (await memory.flush()).current_cursor == 1
            await _shared(rt, origin, user, "deploy", "Lin: I deployed it.", previous="question", subject_id=None)
            await _shared(rt, origin, user, "verify", "Chen: I verified it.", previous="question", subject_id=None)
            result = await memory.flush()
            assert (result.current_cursor, result.source_count) == (3, 2)
            deploy, verify, question = [item["evidence_id"] for item in requests[-1]["evidence"]]
            rule = requests[-1]["origin_rule"]
            assert deploy in rule and verify in rule
            assert question in rule and question not in requests[0]["origin_rule"]

    asyncio.run(run())


@pytest.mark.parametrize("budget", [2, 3])
def test_explicit_reply_takes_priority_over_optional_context(budget):
    requests = []

    class Extractor:
        async def generate(self, request, /):
            requests.append(request.model_dump(mode="json")["evidence"])
            return GenerationResult(output=AtomicMemoryExtractionOutput())

    def render(value):
        # Charge one token per Source, including every message supplied as read-only context.
        count = sum(len(e.content["metadata"]["scope_reference"].get("recent_context", [])) for e in value.evidence)
        return str(len(value.evidence) + count)

    async def run():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(),
            reconciler=_RevisionReconciler(),
            estimator=TokenEstimator(
                TokenEstimatorProfile(estimator_id="per-message", version="1"),
                lambda text: int(text.rsplit("\n", 1)[-1]),
            ),
            input_renderer=render,
        )
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(atomic_memory_input_tokens_limit=budget))
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "project", "Release A.")
            await _shared(runtime, origin, user, "question", "Have the tests passed?")
            assert (await memory.flush()).current_cursor == 2
            await _shared(runtime, origin, user, "answer", "Yes.", previous="question")
            result = await memory.flush()
            assert (result.current_cursor, result.source_count) == (3, 1)
            answer, question = requests[-1]
            assert question["content"]["content"] == "Have the tests passed?"
            context = answer["content"]["metadata"]["scope_reference"].get("recent_context", [])
            assert context == ([{"body": "Release A."}] if budget == 3 else [])

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True], ids=["after-extraction", "before-resend"])
def test_purged_read_only_context_is_removed_before_retry(retry):
    async def run():
        views = []

        class Extractor:
            async def generate(self, request, /):
                (item,) = request.evidence
                if item.journal_position == 2:
                    views.append(item.content["metadata"]["scope_reference"].get("recent_context", []))
                    if len(views) == 1:
                        assert runtime.source_sharing is not None
                        await runtime.source_sharing.purge(origin, "content", "task")
                        if retry:
                            await check_retry_inputs()
                            pytest.fail("A retry must not reuse a purged background message")
                return GenerationResult(output=AtomicMemoryExtractionOutput())

        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(), reconciler=_RevisionReconciler(), estimator=character_token_estimator()
        )
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "task", "Check release A.")
            assert (await memory.flush()).current_cursor == 1
            await _shared(runtime, origin, user, "done", "Checked.")
            result = await memory.flush()
            assert (result.previous_cursor, result.current_cursor, result.source_count) == (1, 2, 1)
            assert views == [[{"body": "Check release A."}], []]

    asyncio.run(run())


def test_one_pass_keeps_recent_context_out_of_the_write_gate():
    from powercontext.builtin.artifacts.memory.protocols import MemoryWriteAssessment, MemoryWriteVerdict

    seen = []

    class Gate:
        policy_id = "test.context"

        async def assess(self, request, /):
            seen.extend(request.evidence)
            return MemoryWriteAssessment(verdict=MemoryWriteVerdict.ACCEPT, policy_id=self.policy_id)

    async def run():
        conversation = _Conversation(
            _facts(),
            {"operations": []},
            _facts("release"),
            {"operations": [_write("create", "Lin checked the release.")]},
        )
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_RevisionReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(atomic_memory_related_mode="fts", atomic_memory_processing_mode="one_pass"),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline, memory_write_gate=Gate()) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "task", "Check release A.")
            assert (await memory.flush()).current_cursor == 1
            await _shared(runtime, origin, user, "done", "Checked.")
            assert (await memory.flush()).current_cursor == 2
            assert "Check release A." in conversation.turns[2].message
            (evidence,) = seen
            assert "Checked." in evidence and "Check release A." not in evidence

    asyncio.run(run())


def _dispatch_overflow(operation, sent):
    error = InferenceBudgetExceededError(
        AdmissionDecision(
            allowed=False,
            operation=operation,
            dimension="input_tokens",
            estimated_value=2500,
            limit_value=2400,
            estimator_id="wire",
            estimator_version="1",
            phase="initial_dispatch",
        )
    )
    error.requests_sent = sent
    return error


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("sent", [0, 1])
def test_shared_context_is_dropped_on_dispatch_overflow_only_before_send(sent, explicit):
    inputs = []

    class Extractor:
        async def generate(self, request, /):
            item, *linked = request.evidence
            if item.journal_position == 2:
                context = item.content["metadata"]["scope_reference"].get("recent_context", [])
                inputs.append(
                    [source.content["content"] for source in linked] if explicit else [c["body"] for c in context]
                )
                if inputs[-1]:
                    raise _dispatch_overflow("atomic_memory.extract", sent)
            return GenerationResult(output=AtomicMemoryExtractionOutput())

    async def run():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(), reconciler=_RevisionReconciler(), estimator=character_token_estimator()
        )
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "task", "Check release A.")
            assert (await memory.flush()).current_cursor == 1
            await _shared(runtime, origin, user, "done", "Checked.", previous="task" if explicit else None)
            if sent:
                with pytest.raises(InferenceBudgetExceededError):
                    await memory.flush()
                assert (await memory.cursor()).sequence == 1
                assert inputs == [["Check release A."]]
            else:
                assert (await memory.flush()).current_cursor == 2
                assert inputs[0] == ["Check release A."] and inputs[-1] == []

    asyncio.run(run())


@pytest.mark.parametrize("sent", [0, 1])
def test_one_pass_second_turn_overflow_falls_back_only_before_send(sent):
    def reject(_):
        raise _dispatch_overflow("atomic_memory.reconcile", sent)

    async def run():
        conversation = _Conversation(_facts(), {"operations": []}, _facts("release"), reject)
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_RevisionReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(atomic_memory_related_mode="fts", atomic_memory_processing_mode="one_pass"),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "task", "Check release A.")
            assert (await memory.flush()).current_cursor == 1
            await _shared(runtime, origin, user, "done", "Checked.")
            if sent:
                with pytest.raises(InferenceBudgetExceededError):
                    await memory.flush()
                assert (await memory.cursor()).sequence == 1
                assert not (await memory.list()).items
            else:
                assert (await memory.flush()).current_cursor == 2
                assert [item.artifact.content.text for item in (await memory.list()).items] == ["Checked."]
            assert "Check release A." in conversation.turns[-2].message

    asyncio.run(run())


def test_one_pass_rechecks_do_not_stall_on_the_history_in_the_transcript():
    owner = "Lin owns the Alpha delivery report."
    pending = "Lin's Alpha delivery report is pending."

    async def run(limit):
        conversation = _Conversation(
            _facts("Alpha delivery report"),
            {"operations": [_write("create", owner)]},
            _facts("unrelated words"),
            {"operations": [_write("create", pending)]},
            lambda shown: {
                "operations": [
                    _write(
                        "revise",
                        pending,
                        shown["recheck"][0]["existing_memories"][0]["id"],
                        id=shown["recheck"][0]["id"],
                    )
                ]
            },
        )
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_RevisionReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(
                atomic_memory_related_mode="fts",
                atomic_memory_processing_mode="one_pass",
                atomic_memory_input_tokens_limit=limit,
            ),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, origin, user, "owner", owner + " 研发计划" * 200)
            await memory.flush()
            await _shared(runtime, origin, user, "reply", pending)
            assert (await memory.flush()).current_cursor == 2
            assert [item.artifact.content.text for item in (await memory.list()).items] == [pending]
        return [_input_estimate(turn) for turn in conversation.turns]

    # Keep the extraction and comparison affordable while only the final recheck exceeds the budget.
    sizes = asyncio.run(run(24_000))
    assert max(sizes[:-1]) < sizes[-1]
    limit = (max(sizes[:-1]) + sizes[-1]) // 2
    assert max(asyncio.run(run(limit))) <= limit
