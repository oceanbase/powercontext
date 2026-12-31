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
    TopicMemorySearchHit,
    TopicMemorySearchResult,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryGlobalOutput,
    TopicMemoryProbe,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
    TopicMemoryReconcileInput,
    TopicMemoryReconcileOutput,
)
from powercontext.builtin.inference import GenerationResult
from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryAtomicPublisher, TopicMemoryProcessor
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _repositories, _stages
from tests.processing_claims import hold_claim


def _rollout(region: str, detail: str) -> TopicMemoryContent:
    return TopicMemoryContent(
        title=f"Atlas deployment checks for {region}",
        summary=f"Validate the {region} region before switching traffic.",
        detail=f"For the {region} rollout, {detail}",
    )


class _Reconciler:
    """Match by region or archive name using only the serialized provider input."""

    def __init__(self) -> None:
        self.history: list[dict[str, str]] = []

    async def generate(self, value: TopicMemoryReconcileInput, /) -> GenerationResult[TopicMemoryReconcileOutput]:
        (history,) = json.loads(value.model_dump_json())["historical"]
        self.history.append(history)
        (draft,) = value.proposals
        body = history["detail"]
        incoming = draft.content.detail
        named_archive = "Maple" in incoming and "Maple" in body
        same_retention = "three months" in incoming and "90 days" in body
        same_release = "R482" in history["title"] and "R482" in draft.content.title
        if "east" in incoming or named_archive or same_retention or same_release:
            if same_release:
                body = body.replace("pending", "approved")
            elif "five replicas" in incoming:
                body = body.replace("three replicas", "five replicas")
            else:
                body += " " + incoming
            draft = TopicMemoryProposal(
                content=TopicMemoryContent(
                    title=draft.content.title if same_release else history["title"],
                    summary=draft.content.summary if same_release else history["summary"],
                    detail=body,
                ),
                candidate_id=history["candidate_id"],
                evidence_ids=draft.evidence_ids,
            )
        return GenerationResult(output=TopicMemoryReconcileOutput(proposals=(draft,)))


def _change(case: str) -> TopicMemoryContent:
    if case == "correction":
        return _rollout("east", "use five replicas instead.")
    if case == "update":
        return _rollout("east", "verify the backup before switching traffic.")
    if case == "renamed":
        return _rollout("west", "continue the east rollout under its new name.")
    if case == "distinct":
        return _rollout("west", "check replication lag for Atlas before deploying.")
    if case == "detail-match":
        return _rollout("west", "verify the Maple backup before switching traffic.")
    change = _rollout("west", "verify backups retained for three months.")
    if case == "ambiguous":
        return change.model_copy(update={"title": "Atlas rollout procedures", "summary": "Check the archive."})
    return change


async def _run_window(
    history: dict[str, TopicMemoryContent],
    draft: TopicMemoryContent,
    *,
    query: str,
    reconciler,
    new_id: str,
    target: str,
    source_note: str = "",
    revision: tuple[str, TopicMemoryContent] | None = None,
    arrange_search=None,
):
    """Publish a Global CREATE and check the exact revisions, evidence and resulting heads."""
    manager, profile, sources, topics = await _repositories()
    try:
        published = {}
        async with profile.database.transaction() as conn:
            for key, content in history.items():
                published[key] = await topics.publish_create(
                    conn, "scope-a", key, TopicMemoryDraft(content=content), prepare_topic_memory_projection(content)
                )
            source = await sources.add(
                conn,
                "scope-a",
                NoteSource(
                    name="change", materialization=SourceMaterialization.CAPTURED, body=draft.detail + source_note
                ),
            )
            await hold_claim(conn, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")

        if arrange_search is not None:
            arrange_search(topics, published)
        ids = ("evidence-0001",)
        stages = _stages(
            probe=TopicMemoryProbeOutput(probes=(TopicMemoryProbe(query=query, evidence_ids=ids),)),
            global_output=TopicMemoryGlobalOutput(proposals=(TopicMemoryProposal(content=draft, evidence_ids=ids),)),
        )

        class Global:
            async def generate(self, value, /):
                if revision is not None:
                    key, content = revision
                    async with profile.database.transaction() as conn:
                        published[key] = await topics.publish_revision(
                            conn,
                            "scope-a",
                            published[key].topic,
                            TopicMemoryDraft(content=content),
                            prepare_topic_memory_projection(content),
                        )
                return await stages.global_evolver.generate(value)

        processor = TopicMemoryProcessor(
            database=profile.database,
            sources=sources,
            topics=topics,
            stages=replace(stages, global_evolver=Global(), reconciler=reconciler),
            publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            id_factory=lambda: new_id,
        )
        assert (await processor.process(_assignment())).outcome.value == "succeeded"
        (drafting,) = stages.global_evolver.inputs
        async with profile.database.transaction() as conn:
            heads = {
                head.artifact_ref.artifact_id: head.artifact_ref
                for head in await topics.browse_current(conn, "scope-a", limit=30)
            }
            assert set(heads) == set(history) | {target}
            for key, item in published.items():
                if key != target:
                    assert heads[key] == item.topic.as_ref()
            result = (await topics.get_exact(conn, "scope-a", heads[target])).topic
            assert result.lineage.sources == (source.ref,)
            if target == new_id:
                assert result.content == draft
            else:
                previous = published[target].topic
                assert result.revision == previous.revision + 1
                assert result.lineage.artifacts == (previous.as_ref(),)
                assert (await topics.get_exact(conn, "scope-a", previous.as_ref())).topic.content == previous.content
        return drafting.historical, result.content, stages.estimator.estimate
    finally:
        await manager.__aexit__(None, None, None)


async def _reconcile(case: str, retention_days: int = 90) -> None:
    checks = " ".join(
        f"Check replication lag for Atlas shard {i} before deploying. Stop if the lag exceeds {i + 10} seconds."
        for i in range(24)
    )
    exception = f"Keep the Maple archive for {retention_days} days even after rollback."
    latest = _rollout("east", f"use three replicas. {checks} {exception}")
    new = _change(case)
    if case == "status":
        latest = TopicMemoryContent(
            title="Atlas rollout R482 pending",
            summary="Deployment pending for review.",
            detail=f"Atlas rollout R482 is pending. {checks} {exception}",
        )
        new = TopicMemoryContent(
            title="Atlas rollout R482 approved",
            summary="Deployment approved for Friday.",
            detail="Atlas rollout R482 is approved.",
        )
    initial = _rollout("east", checks) if case == "new-revision" else latest
    reconciler = _Reconciler()
    drafting, result, _ = await _run_window(
        {"east": initial},
        new,
        query="unrelatedxyz" if case == "second-search" else "Atlas deployment checks",
        reconciler=reconciler,
        new_id="west",
        target="west" if case == "distinct" else "east",
        source_note=" This replaces the east rollout." if case == "source-reference" else "",
        revision=("east", latest) if case == "new-revision" else None,
    )
    (history,) = reconciler.history
    assert history["title"] == latest.title
    assert history["summary"] == latest.summary
    assert history["detail"] == latest.detail
    if case == "second-search":
        assert not drafting
    else:
        (candidate,) = drafting
        assert candidate.detail == initial.detail
        assert (candidate.candidate_id == history["candidate_id"]) == (case != "new-revision")
    if case != "distinct":
        assert exception in result.detail
        if case == "correction":
            assert "five replicas" in result.detail
            assert "three replicas" not in result.detail
        else:
            assert new.detail in result.detail


@pytest.mark.parametrize(
    "case",
    [
        "distinct",
        "update",
        "correction",
        "second-search",
        "new-revision",
        "ambiguous",
        "renamed",
        "source-reference",
        "detail-match",
    ],
)
def test_reconcile_preserves_history_and_evidence(case: str) -> None:
    """Matching the archive can require a fact found only at the end of the latest revision."""
    asyncio.run(_reconcile(case))


@pytest.mark.parametrize("days", [30, 90])
def test_status_change_preserves_the_retention_rule_outside_the_matching_passage(days: int) -> None:
    asyncio.run(_reconcile("status", days))


def _release(key: str, archive: str, days: int, *, checks: int = 23) -> TopicMemoryContent:
    steps = " ".join(
        f"Check {key} shard {shard} before opening traffic. Stop at {10 + shard} seconds of replica lag."
        for shard in range(checks)
    )
    return TopicMemoryContent(
        title=f"Atlas rollout {key}",
        summary=f"Traffic switch for {key} is pending.",
        detail=f"Atlas rollout {key} is pending. {steps} Keep the {archive} archive for {days} days.",
    )


def _approval(subject: str, status: str = "approved") -> TopicMemoryContent:
    return TopicMemoryContent(
        title=f"Atlas rollout {subject}",
        summary=f"Traffic switch for {subject} is {status}.",
        detail=f"Atlas rollout {subject} is {status}.",
    )


class _ApprovalReconciler:
    """The provider can only update a matching release visible in the actual request."""

    def __init__(self) -> None:
        self.history: list[dict[str, str]] = []

    async def generate(self, value: TopicMemoryReconcileInput, /) -> GenerationResult[TopicMemoryReconcileOutput]:
        self.history = json.loads(value.model_dump_json())["historical"]
        (draft,) = value.proposals
        for candidate in self.history:
            detail = candidate["detail"]
            if (
                candidate["title"] == draft.content.title
                or ("Maple" in draft.content.detail and "Maple" in detail)
                or ("three months" in draft.content.detail and "90 days" in detail)
            ):
                draft = TopicMemoryProposal(
                    content=TopicMemoryContent(
                        title=candidate["title"],
                        summary=candidate["summary"].replace("pending", "approved"),
                        detail=detail.replace("pending", "approved"),
                    ),
                    candidate_id=candidate["candidate_id"],
                    evidence_ids=draft.evidence_ids,
                )
                break
        return GenerationResult(output=TopicMemoryReconcileOutput(proposals=(draft,)))


def _approval_for(case: str) -> TopicMemoryContent:
    if case in {"parallel", "source-only", "tied", "fresh-hit", "fresh-revision"}:
        return _approval("R900", "pending")
    draft = _approval("R482" if case == "status" else "R900")
    if case in {"tail", "second-search", "new-revision"}:
        draft = draft.model_copy(update={"detail": f"{draft.detail} It uses the Maple archive."})
    if case == "ambiguous":
        return _approval("with backups retained for three months")
    if case == "renumbered":
        return draft.model_copy(
            update={"detail": f"{draft.detail} This was the rollout retaining backups for three months."}
        )
    return draft


async def _dense_history(
    monkeypatch: pytest.MonkeyPatch | None, case: str, rank: int = 20
) -> tuple[int, int, set[str]]:
    history = {f"R{i}": _release(f"R{i}", f"Site{i}", 30) for i in range(101, 120)}
    latest = _release("R482", "Maple", 90)
    revised = case in {"new-revision", "fresh-revision"}
    history["R482"] = _release("R482", "Old", 60) if revised else latest
    draft = _approval_for(case)
    if case == "summary-repeat":
        draft = _approval_for("renumbered")
        draft = draft.model_copy(update={"summary": draft.summary + " " + draft.detail.split(". ", 1)[1]})
    second_only = case in {"second-search", "fresh-hit"}
    query = "rollout approvals" if monkeypatch is not None else "Atlas rollout"

    def arrange_search(topics, published):
        # Control only the retrieval order. The paraphrase regression uses real SQLite FTS.
        async def ranked_search(_conn, _scope, text, **_kwargs):
            keys = [key for key in history if key != "R482"]
            if text != query or not second_only:
                keys.insert(0 if text == query else rank - 1, "R482")
            return TopicMemorySearchResult(
                mode="fts",
                hits=tuple(
                    TopicMemorySearchHit(
                        artifact_ref=published[key].topic.as_ref(),
                        title=published[key].topic.content.title,
                        summary=published[key].topic.content.summary,
                        score=100 if case == "tied" else 100 - index,
                        matched_by=("topic_fts",),
                    )
                    for index, key in enumerate(keys)
                ),
            )

        assert monkeypatch is not None
        monkeypatch.setattr(topics, "search", ranked_search)

    reconciler = _ApprovalReconciler()
    created = case in {"parallel", "distinct", "source-only", "tied", "fresh-hit", "fresh-revision"}
    drafting, result, estimate = await _run_window(
        history,
        draft,
        query=query,
        reconciler=reconciler,
        new_id="R900",
        target="R900" if created else "R482",
        source_note=" Keep this separate from R482." if case == "source-only" else "",
        revision=("R482", latest) if revised else None,
        arrange_search=arrange_search if monkeypatch is not None else None,
    )
    assert len(drafting) == (19 if second_only else 20)
    assert reconciler.history
    history["R482"] = latest
    for candidate in reconciler.history:
        assert candidate["detail"] == history[candidate["title"].split()[-1]].detail
    if not created:
        assert result.title == latest.title
        assert result.summary == latest.summary.replace("pending", "approved")
        assert result.detail == latest.detail.replace("pending", "approved")
    return (
        sum(estimate(slot.detail) for slot in drafting),
        sum(estimate(slot["detail"]) for slot in reconciler.history),
        {slot["title"] for slot in reconciler.history},
    )


@pytest.mark.parametrize("rank", [1, 5, 10, 20])
def test_matching_release_remains_updatable_at_any_rank(monkeypatch: pytest.MonkeyPatch, rank: int) -> None:
    asyncio.run(_dense_history(monkeypatch, "status", rank))


@pytest.mark.parametrize("case", ["tail", "ambiguous", "renumbered", "second-search", "new-revision"])
def test_dense_history_publishes_the_right_revision(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    asyncio.run(_dense_history(monkeypatch, case))


@pytest.mark.parametrize("case", ["renumbered", "summary-repeat"])
def test_paraphrased_retention_rule_still_updates_the_original_release(case: str) -> None:
    """Repeating the three-month clue in the summary must not hide the 90-day match from Reconcile."""
    original, repeated, titles = asyncio.run(_dense_history(None, case))
    assert "Atlas rollout R482" in titles
    assert repeated == original


def test_distinct_release_reduces_repeated_history(monkeypatch: pytest.MonkeyPatch) -> None:
    original, repeated, titles = asyncio.run(_dense_history(monkeypatch, "parallel"))
    assert 0 < repeated <= original // 2
    assert "Atlas rollout R101" in titles


@pytest.mark.parametrize("case", ["distinct", "source-only", "tied", "fresh-hit", "fresh-revision"])
def test_new_facts_source_references_ties_or_changed_hits_keep_all_candidates(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _, _, titles = asyncio.run(_dense_history(monkeypatch, case))
    assert len(titles) == 20
    assert "Atlas rollout R482" in titles
