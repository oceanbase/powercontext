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

"""Examples of independent subjects, event properties and coordination lists."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvidence,
    TopicMemoryPlanItem,
    TopicMemoryProbeCandidates,
    TopicMemoryProposal,
)
from powercontext.builtin.artifacts.topic_memory.models import PublishedTopicMemory, TopicMemory, TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.ownership import (
    group_event_fields,
    independent_create,
    omit_redundant_overview,
    shares_only_event_name,
)


def _history(title: str, body: str) -> PublishedTopicMemory:
    topic = TopicMemory(
        artifact_id=title, revision=1, content=TopicMemoryContent(title=title, summary=body, detail=body)
    )
    return PublishedTopicMemory(
        topic=topic, published_at=datetime(2026, 1, 1, tzinfo=UTC), is_current=True, current_artifact=topic.as_ref()
    )


@pytest.mark.parametrize(
    ("change", "combine"),
    [
        ("晨会的上线通知改发到项目群。", True),
        ("晨会的上线通知改发到项目群。请单独记录。", False),
        ("晨会的上线通知改发到项目群吗?", False),
        ("晨会的上线另设一个通知活动。", False),
        ("另一个项目的上线通知改发到新群。", False),
    ],
)
def test_only_a_direct_notice_channel_belongs_to_the_same_event(change: str, combine: bool) -> None:
    plan = (
        TopicMemoryPlanItem(probe_ids=("p2",), create_separately=True),
        TopicMemoryPlanItem(probe_ids=("p1",), candidate_id="target"),
    )
    probes = tuple(
        TopicMemoryProbeCandidates(probe_id=f"p{i}", query="project", evidence_ids=(str(i),), candidate_ids=("target",))
        for i in (1, 2)
    )
    evidence = {
        str(i): TopicMemoryEvidence(
            evidence_id=str(i), source_type="content", content=json.dumps({"content": body}, ensure_ascii=False)
        )
        for i, body in enumerate(("晨会的上线日期改到周五。", change), 1)
    }
    target = _history("晨会上线", "晨会定于周三上线。")
    result = group_event_fields(plan, probes, evidence, {"target": target})
    assert result == ((TopicMemoryPlanItem(probe_ids=("p1", "p2"), candidate_id="target"),) if combine else plan)
    assert (
        group_event_fields(
            plan, probes, evidence, {"target": target, "notice": _history("晨会上线通知", "通知发送到工作群。")}
        )
        == plan
    )


@pytest.mark.parametrize(
    ("old", "note", "retain"),
    [
        ("北区出行需协调交通和住宿。", "", False),
        ("北区出行需要协调去返交通与酒店住宿。", "", False),
        ("北区出行需协调交通和住宿。", "同步更正出行总览。", True),
        ("北区出行需协调交通和住宿。酒店是月光酒店。", "", True),
        ("北区出行需协调交通和住宿。", "另外新增预算要求。", True),
    ],
)
def test_protect_only_redundant_coordination_lists(old: str, note: str, retain: bool) -> None:
    histories = {
        "travel": _history("北区出行交通", "周二发车。"),
        "hotel": _history("北区出行住宿", "住月光酒店。"),
        "overview": _history("北区出行总览", old),
    }
    evidence = {"a": "北区出行改为周三发车。" + note, "b": "北区出行酒店改为星光酒店。"}
    proposals = tuple(
        TopicMemoryProposal(
            candidate_id=k,
            content=TopicMemoryContent(title=histories[k].topic.content.title, summary=body, detail=body),
            evidence_ids=ids,
        )
        for k, ids, body in (
            ("hotel", ("b",), evidence["b"]),
            ("travel", ("a",), evidence["a"]),
            ("overview", ("b", "a"), "周三发车。住星光酒店。"),
        )
    )
    assert omit_redundant_overview(proposals, evidence, histories) == (proposals if retain else proposals[:2])
    shared = proposals[0].model_copy(update={"evidence_ids": ("a", "b")}), *proposals[1:]
    assert omit_redundant_overview(shared, evidence, histories) == shared


def test_overview_with_a_concrete_meeting_point_keeps_its_correction() -> None:
    histories = {
        "meeting": _history("北区出行集合", "北区出行在东门集合。"),
        "hotel": _history("北区出行住宿", "住月光酒店。"),
        "overview": _history("北区出行总览", "北区出行需协调东门集合和住宿。"),
    }
    evidence = {"a": "北区出行集合改为西门。", "b": "北区出行住宿改为星光酒店。"}
    proposals = tuple(
        TopicMemoryProposal(
            candidate_id=key,
            evidence_ids=ids,
            content=TopicMemoryContent(title=histories[key].topic.content.title, summary=body, detail=body),
        )
        for key, ids, body in (
            ("meeting", ("a",), evidence["a"]),
            ("hotel", ("b",), evidence["b"]),
            ("overview", ("a", "b"), "北区出行需协调西门集合和星光酒店住宿。"),
        )
    )
    assert omit_redundant_overview(proposals, evidence, histories) == proposals


@pytest.mark.parametrize(
    ("source", "history", "separate"),
    [
        ("山林节新增一项剪纸比赛。", "接驳车在西门发车。", True),
        ("山林节新增一项剪纸比赛。", "剪纸比赛选手在西门上车。", False),
        ("山林节是否新增剪纸比赛。", "接驳车在西门发车。", False),
        ("山林节新增摄影比赛。", "接驳车在西门发车。", False),
    ],
)
def test_independent_create_requires_direct_evidence_and_no_prior_mentions(
    source: str, history: str, separate: bool
) -> None:
    item = _history("山林节交通", history)
    update = TopicMemoryProposal(candidate_id="h", content=item.topic.content, evidence_ids=("a",))
    create = TopicMemoryProposal(
        content=TopicMemoryContent(title="山林节剪纸比赛", summary="周日举行。", detail="周日举行。"),
        evidence_ids=("b",),
    )
    evidence = {"a": "接驳车改在东门发车。", "b": source}
    assert independent_create((create, update), evidence, {"h": item}) == ("h" if separate else None)
    assert (
        independent_create((create, update.model_copy(update={"evidence_ids": ("a", "b")})), evidence, {"h": item})
        is None
    )


@pytest.mark.parametrize(
    ("extra", "separate"),
    [("", True), ("班车提供往返交通。", False), ("陈雨负责布置。", False)],
)
def test_event_name_is_the_only_shared_term_allowed_for_independent_subjects(extra: str, separate: bool) -> None:
    history = _history("青岩展会交通", "青岩展会班车在南门发车,由陈雨安排。")
    bus = "青岩展会班车在北门发车,由陈雨安排。"
    contest = "青岩展会新增一项剪纸比赛,奖品为风铃。"
    evidence = {"a": "青岩展会的班车改在北门发车。", "b": contest + extra}
    proposals = (
        TopicMemoryProposal(
            content=TopicMemoryContent(title="青岩展会交通", summary=bus, detail=bus),
            candidate_id="h",
            evidence_ids=("a",),
        ),
        TopicMemoryProposal(
            content=TopicMemoryContent(title="青岩展会剪纸比赛", summary=contest, detail=contest + extra),
            evidence_ids=("b",),
        ),
    )
    assert shares_only_event_name(proposals, evidence, {"h": history}) == separate
    assert not shares_only_event_name(proposals, {**evidence, "b": contest.replace("新增", "调整")}, {"h": history})
