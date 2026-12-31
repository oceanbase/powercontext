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

"""Source identity survives creation, a second decision, and a merge without new facts."""

from __future__ import annotations

import asyncio

import pytest

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.inference import GenerationResult, InvalidInferenceOutputError, character_token_estimator
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor, _RevisionReconciler
from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts, _write
from tests.e2e.test_source_sharing_processing import _scopes, _shared


def _runtime(*replies, extractor=None, independent=True):
    pipeline = AtomicMemoryGenerationPipeline(
        extractor=extractor or _RevisionExtractor(),
        reconciler=_RevisionReconciler(),
        estimator=character_token_estimator(),
        conversation=_Conversation(*replies) if replies else None,
    )
    config = BuiltinConfig(
        database=SQLiteConfig(),
        runtime=RuntimeConfig(
            atomic_memory_related_mode="fts",
            atomic_memory_independent_cursors=independent,
            atomic_memory_processing_mode="one_pass" if replies else "per_candidate",
        ),
    )
    return open_builtin_runtime(config, candidate_pipeline=pipeline)


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass", "recheck", "same_origin"])
def test_a_new_memory_can_cite_multiple_sources_only_from_one_origin(mode):
    text = "Lin's Alpha and Beta delivery reports are pending."

    class Extract:
        async def generate(self, request, /):
            candidate = AtomicMemoryCandidate(
                kind="fact",
                text=text,
                description="Delivery plans",
                evidence_ids=tuple(item.evidence_id for item in request.evidence),
            )
            return GenerationResult(output=AtomicMemoryExtractionOutput(candidates=(candidate,)))

    async def run():
        initial = "Lin owns the Alpha delivery report."
        pending = "Lin's Alpha delivery report is pending."
        replies = []
        if mode == "recheck":
            replies.extend([
                _facts("delivery report"),
                {"operations": [_write("create", initial)]},
                _facts("unrelated words"),
                {"operations": [_write("create", pending, evidence_ids=["source:2"])]},
                lambda payload: {
                    "operations": [
                        _write("create", text, id=payload["recheck"][0]["id"], evidence_ids=["source:2", "source:3"])
                    ]
                },
            ])
        elif mode == "one_pass":
            replies.extend([
                _facts("delivery report"),
                {"operations": [_write("create", text, evidence_ids=["source:1", "source:2"])]},
            ])
        # Exercise the evidence check even when both groups are deliberately put in one window.
        async with _runtime(*replies, extractor=Extract(), independent=mode == "same_origin") as rt:
            assert rt.atomic_memory is not None
            alpha, user = await _scopes(rt)
            memory = rt.atomic_memory.for_scope(user)
            if mode == "recheck":
                await _shared(rt, alpha, user, "owner", initial)
                assert (await memory.flush()).current_cursor == 1
            await _shared(rt, alpha, user, "task", pending)
            other = "Lin's Beta delivery report is pending."
            if mode == "same_origin":
                await _shared(rt, alpha, user, "other", other)
                assert (await memory.flush()).current_cursor == 2
                (item,) = (await memory.list()).items
                assert item.artifact.content.text == text
                assert len(item.artifact.lineage.sources) == 2
                return
            beta = await rt.scopes.create(
                ScopeDraft(title="Beta", summary="Reports", processing_enabled=False, idempotency_key="beta")
            )
            await _shared(rt, beta.scope_id, user, "task", other)
            with pytest.raises(InvalidInferenceOutputError, match="origin"):
                await memory.flush()
            assert (await memory.cursor()).sequence == (1 if mode == "recheck" else 0)
            assert [m.artifact.content.text for m in (await memory.list()).items] == (
                [initial] if mode == "recheck" else []
            )

    asyncio.run(run())


@pytest.mark.parametrize("delivery", ["current", "private", "backfill"])
def test_merge_without_new_evidence_preserves_the_origin_and_order_of_its_inputs(delivery):
    owner = "Lin owns the Alpha delivery report."
    status = "The Alpha delivery report is pending."
    combined = "Lin's Alpha delivery report is pending."
    done = "Lin's Alpha delivery report is complete."

    def complete(shown):
        if targets := shown["existing_memories"]:
            return {"operations": [_write("revise", done, targets[0]["id"])]}
        return {"operations": [_write("create", done)]}

    async def run():
        async with _runtime(
            _facts("Alpha delivery report", "delivery report"),
            {
                "operations": [
                    _write("create", owner, evidence_ids=["source:1"]),
                    _write("create", status, evidence_ids=["source:2"]),
                ]
            },
            _facts("Alpha delivery report"),
            lambda shown: {"operations": [_write("merge", combined, *(i["id"] for i in shown["existing_memories"]))]},
            _facts("Alpha delivery report"),
            complete,
        ) as rt:
            assert rt.atomic_memory is not None
            group, user = await _scopes(rt)
            memory = rt.atomic_memory.for_scope(user)
            if delivery == "backfill":
                await rt.sources.for_scope(group).capture(CaptureSource(source_id="old", content=done, metadata={}))
            await _shared(rt, group, user, "owner", owner)
            await _shared(rt, group, user, "status", status)
            assert (await memory.flush()).current_cursor == 2
            await _shared(rt, group, user, "topic", "Let us review the Alpha delivery report.")
            await _shared(rt, group, user, "ping", "Is that delivery report still pending?")
            assert (await memory.flush()).current_cursor == 4
            (merged,) = (await memory.list()).items
            assert merged.artifact.content.text == combined
            assert not merged.artifact.lineage.sources
            if delivery == "backfill":
                assert rt.source_sharing is not None
                await rt.source_sharing.subscribe(group, [{"scope_id": user, "subject_id": "lin"}], source_id="old")
            elif delivery == "private":
                await rt.sources.for_scope(user).capture(CaptureSource(source_id="note", content=done, metadata={}))
            else:
                await _shared(rt, group, user, "done", done)
            assert (await memory.flush()).current_cursor == 5
            current = {m.artifact.content.text: m.ref for m in (await memory.list()).items}
            if delivery == "backfill":
                assert current == {combined: merged.ref}
            elif delivery == "private":
                assert current[combined] == merged.ref
                assert current[done].artifact_id != merged.ref.artifact_id
            else:
                assert set(current) == {done}
                assert current[done].artifact_id == merged.ref.artifact_id
                assert current[done].revision == merged.ref.revision + 1

    asyncio.run(run())
