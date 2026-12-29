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

from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryReconciliationOutput
from powercontext.builtin.inference import GenerationResult, character_token_estimator
from powercontext.builtin.inference.input_guard import check_retry_inputs
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor, _RevisionReconciler
from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts, _write
from tests.e2e.test_source_sharing_processing import _scopes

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
