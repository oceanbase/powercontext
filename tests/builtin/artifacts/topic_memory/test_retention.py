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

"""Explicit unchanged facts survive a complete rewrite of a single Topic."""

from __future__ import annotations

import json

import pytest

from powercontext.builtin.artifacts.topic_memory.models import TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.retention import expand_unchanged_references


def _topic(summary: str, detail: str | None = None, title: str = "青岩例会") -> TopicMemoryContent:
    return TopicMemoryContent(title=title, summary=summary, detail=detail or summary)


@pytest.mark.parametrize(
    ("old", "reference", "expected"),
    [
        ("主持人李晓。", "主持人保持不变。", "主持人李晓。"),
        ("由李晓主持。", "主持人不变。", "主持人李晓。"),
        ("技术负责人是周海。", "原技术负责人不变。", "技术负责人周海。"),
        ("签到工作由张枫负责。", "签到负责人保持不变。", "签到负责人张枫。"),
        ("由张枫采购。", "采购负责人保持不变。", "采购负责人张枫。"),
        ("超时时间为30秒。", "超时时间保持不变。", "超时时间30秒。"),
    ],
)
def test_expands_the_same_explicit_field_in_each_visible_section(old: str, reference: str, expected: str) -> None:
    source = "青岩例会改至周六," + reference
    evidence = (json.dumps({"content": source, "metadata": None}, ensure_ascii=False),)
    original = _topic("时间改至周六," + reference, reference)
    result = expand_unchanged_references(original, _topic(old), evidence)
    assert result == _topic("时间改至周六," + expected, expected)
    assert len(result.summary) <= len(original.summary)
    assert len(result.detail) <= len(original.detail)
    assert expand_unchanged_references(result, _topic(old), evidence) is result


def test_retains_already_named_detail_and_leaves_unmentioned_fields_alone() -> None:
    history = _topic("青岩例会在周三,由李晓主持。")
    content = _topic("改至周五,主持人不变。", "改至周五,主持人仍为李晓。")
    result = expand_unchanged_references(content, history, ("青岩例会改至周五,主持人保持不变。",))
    assert result == _topic("改至周五,主持人李晓。", content.detail)
    assert "周三" not in result.summary


@pytest.mark.parametrize(
    "evidence",
    [
        (),
        ("青岩例会移至周五。",),
        ("青岩例会移至周五,负责人不变。",),
        ("青岩例会移至周五,主持人改为方敏。",),
        ("如果主持人不变,会议照常。",),
        ("并非主持人不变。",),
        ("主持人不变?",),
        ("可能,主持人不变。",),
        ("主持人不变,后改为方敏。",),
        ("主持人不变。", "主持人改为方敏。"),
        ("主持人不变。", "改由方敏主持。"),
        ("别的项目改至周五,主持人不变。",),
        ('{"content":"改到周五。","metadata":{"text":"主持人不变。"}}',),
        ("主持人不变。" + "长" * 125000,),
    ],
)
def test_requires_a_direct_unambiguous_assertion(evidence: tuple[str, ...]) -> None:
    current = _topic("改至周五,主持人不变。")
    assert expand_unchanged_references(current, _topic("主持人李晓。"), evidence) is current


@pytest.mark.parametrize(
    "prior",
    [
        _topic("主持人待定。"),
        _topic("主持人请假。"),
        _topic("主持人缺席。"),
        _topic("主持人辞任。"),
        _topic("主持人到场。"),
        _topic("主持人匿名。"),
        _topic("主持人李晓。", "李晓请假。"),
        _topic("由双方主持。"),
        _topic("由李晓主持,后改为王霞。"),
        _topic("由李晓主持。", "仅限内部,不可外传。"),
        _topic("主持人为原定人员。"),
        _topic("主持人不变。"),
        _topic("主持人是李晓和张枫。"),
        _topic("主持人李晓。", "主持人张枫。"),
        _topic("由李晓主持。", "主持人已离职。"),
        _topic("主持人是candidate-0001。"),
        _topic("主持人是13812345678。"),
        _topic("主持人为保密。"),
        _topic("主持人李晓。", title="青石例会"),
        _topic("技术负责人李晓。"),
        _topic("前主持人李晓。"),
        _topic("主持人李晓。", "长" * 125000),
    ],
)
def test_does_not_infer_or_expose_an_unusable_value(prior: TopicMemoryContent) -> None:
    current = _topic("主持人不变。")
    assert expand_unchanged_references(current, prior, ("主持人保持不变。",)) is current


@pytest.mark.parametrize(
    "content",
    [
        _topic("改到周五。"),
        _topic("主持人改为王霞。"),
        _topic("主持人不变。", "李晓请假,由王霞主持。"),
        _topic("主持人不变。", "原主持人李晓,现主持人为王霞。"),
        _topic("主持人不变。", title="青岩例会乙组"),
        _topic("主持人保持不变。", "主持人由李晓改为王霞。"),
        _topic("主持人不变。", "主持人改为王霞。"),
        _topic("主持人是否不变。"),
        _topic("其他活动主持人不变。"),
        _topic("主持人不变,主持人不变。"),
    ],
)
def test_never_adds_a_fact_without_its_corresponding_reference(content: TopicMemoryContent) -> None:
    assert expand_unchanged_references(content, _topic("由李晓主持。"), ("主持人不变。",)) is content


def test_resolves_equivalent_explicit_references_in_the_detail() -> None:
    content = _topic("主持人保持不变。", "主持人信息未变,仍由原有人员主持。")
    history = _topic("由李晓主持。")
    result = expand_unchanged_references(content, history, ("主持人不变。",))
    assert result == _topic("主持人李晓。", "主持人李晓,仍由原有人员主持。")


@pytest.mark.parametrize("old", ["超时为90分钟。", "超时为2600ms。", "超时为13812345678。"])
def test_never_increases_the_output_budget_or_copies_a_bare_number(old: str) -> None:
    current = _topic("超时不变。")
    assert expand_unchanged_references(current, _topic(old), ("超时不变。",)) is current
