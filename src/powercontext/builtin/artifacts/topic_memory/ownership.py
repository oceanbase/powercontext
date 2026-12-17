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

"""Resolve unambiguous topic ownership inside a single admitted window."""

from __future__ import annotations

import re
from collections.abc import Mapping

from powercontext.builtin.artifacts.search import lexical_query_words
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvidence,
    TopicMemoryPlanItem,
    TopicMemoryProbeCandidates,
    TopicMemoryProposal,
)
from powercontext.builtin.artifacts.topic_memory.models import PublishedTopicMemory
from powercontext.builtin.artifacts.topic_memory.retention import source_text


def group_event_fields(
    items: tuple[TopicMemoryPlanItem, ...],
    probes: tuple[TopicMemoryProbeCandidates, ...],
    evidence: Mapping[str, TopicMemoryEvidence],
    candidates: Mapping[str, PublishedTopicMemory],
) -> tuple[TopicMemoryPlanItem, ...]:
    """Keep a channel change on the exact event, even if planning proposed a new notice."""
    if len(items) != 2 or len(candidates) != 1 or len(probes) != 2:
        return items
    target, publication = next(iter(candidates.items()))
    if not all(p.candidate_ids == (target,) and len(p.evidence_ids) == 1 for p in probes):
        return items
    update, notice = sorted(items, key=lambda item: item.candidate_id is None)
    if update.candidate_id != target or not notice.create_separately:
        return items
    title = publication.topic.content.title
    if not title.endswith(("上线", "发布", "会议", "评审", "例会", "活动", "培训", "演练")):
        return items
    sources = {p.probe_id: evidence[p.evidence_ids[0]].content for p in probes}
    if any(len(raw) > 1024 for raw in sources.values()):
        return items
    event = source_text(sources[update.probe_ids[0]]).replace("的", "")
    attribute = source_text(sources[notice.probe_ids[0]]).replace("的", "")
    if not event.removeprefix("更正：").startswith(title) or re.search(  # noqa: RUF001
        "另行|单独|独立|新建|分开|不要|取消|不同|可能|拟议|是否", event + attribute
    ):
        return items
    if not re.fullmatch(
        rf"{re.escape(title)}通知(?:渠道|群)?(?:改发到|改发至|改到|改为|发到|发送至)[\w-]{{1,32}}[。.]?", attribute
    ):
        return items
    return (TopicMemoryPlanItem(probe_ids=update.probe_ids + notice.probe_ids, candidate_id=target),)


def independent_create(
    proposals: tuple[TopicMemoryProposal, ...],
    evidence: Mapping[str, str],
    candidates: Mapping[str, PublishedTopicMemory],
) -> str | None:
    """A Global create needs explicit source support to disregard a shared retrieval hit."""
    if len(candidates) != 1 or len(proposals) != 2:
        return None
    update, create = sorted(proposals, key=lambda p: p.candidate_id is None)
    if update.candidate_id is None or create.candidate_id is not None or len(create.evidence_ids) != 1:
        return None
    key = create.evidence_ids[0]
    raw = evidence[key]
    if key in update.evidence_ids or len(raw) > 1024:
        return None
    text = source_text(raw)
    if re.search("不|并非|尚未|撤销|取消|是否|如果|暂定|拟议", text):
        return None
    match = re.search(
        r"(?:新增(?:加)?|增设|新办|新设)(?:了)?(?:一个|一项)?([\u4e00-\u9fff]{2,20})(?=[，。；,;]|$)",  # noqa: RUF001
        text,
    )
    if not match or match[1] not in create.content.title:
        return None
    subject = match[1]
    history = candidates[update.candidate_id].topic.content
    if any(subject in section for t in (history, update.content) for section in (t.title, t.summary, t.detail)):
        return None
    return update.candidate_id


def shares_only_event_name(
    proposals: tuple[TopicMemoryProposal, ...],
    evidence: Mapping[str, str],
    candidates: Mapping[str, PublishedTopicMemory],
) -> bool:
    """A repeated event name alone is not a conflict between independently evidenced subjects."""
    if len(evidence) != 2 or not (key := independent_create(proposals, evidence, candidates)):
        return False
    raw = tuple(evidence.values())
    if any(len(text) > 1024 for text in raw):
        return False
    history = candidates[key].topic.content
    event = re.match(r"[\u4e00-\u9fff]{2,16}?(?:展会|论坛|会议|年会|活动|庆典|赛事|培训)", history.title)
    if not event or not all(source_text(text).startswith(event[0]) for text in raw):
        return False
    subjects = tuple(p.content for p in proposals)
    if not all(t.title.startswith(event[0]) and t.title != event[0] and len(t.detail) <= 1024 for t in subjects):
        return False
    # Consider every field, including terms omitted from a bounded search signature.
    terms = [set(lexical_query_words(f"{t.title} {t.summary} {t.detail}")) for t in subjects]
    shared = terms[0] & terms[1]
    return bool(shared) and shared <= set(lexical_query_words(event[0]))


def omit_redundant_overview(
    proposals: tuple[TopicMemoryProposal, ...],
    evidence: Mapping[str, str],
    candidates: Mapping[str, PublishedTopicMemory],
) -> tuple[TopicMemoryProposal, ...]:
    """Protect a pure coordination list already fully covered by two specific updates."""
    if (
        len(proposals) != 3
        or any(p.candidate_id is None for p in proposals)
        or any(len(raw) > 1024 for raw in evidence.values())
    ):
        return proposals
    for item in proposals:
        if item.candidate_id is None:
            continue
        old = candidates[item.candidate_id].topic.content
        if not old.title.endswith(("总览", "概览")) or old.summary != old.detail:
            continue
        root = old.title[:-2]
        if len(root) < 2 or not old.summary.startswith(root):
            continue
        # A concrete value, even in a summary, can require a synchronized correction.
        subjects = re.fullmatch(
            r"(?:需|需要|须)协调([\u4e00-\u9fff]{2,8})[与和及]([\u4e00-\u9fff]{2,8})。?", old.summary[len(root) :]
        )
        if not subjects or re.search("为|是|在|周|日期|地点|时间|负责人", subjects[0]):
            continue
        peers = tuple(p for p in proposals if p is not item)
        # Match both labels in full. A qualifier such as a gate can itself be the value being corrected.
        aliases = {"去返交通": "交通", "往返交通": "交通", "酒店住宿": "住宿"}
        labels = {root + aliases.get(label, label) for label in subjects.groups()}
        titles = {candidates[p.candidate_id].topic.content.title for p in peers if p.candidate_id}
        if len(labels) != 2 or titles != labels:
            continue
        first, second = (set(p.evidence_ids) for p in peers)
        if (
            not first.isdisjoint(second)
            or set(item.evidence_ids) != first | second
            or first | second != evidence.keys()
        ):
            continue
        bodies = [source_text(raw) for raw in evidence.values()]
        if all(
            s.startswith(root)
            and re.search("改为|改乘|改到|改成|调整为|更换为", s)
            and not re.search("总览|概览|协调|同步|全部|所有|一并|联动|新增|取消|另外|以及|同时", s)
            for s in bodies
        ):
            return peers
    return proposals
