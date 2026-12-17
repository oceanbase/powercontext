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

"""Resolve explicit references to unchanged fields in a single Topic revision."""

from __future__ import annotations

import json
import re

from powercontext.builtin.artifacts.topic_memory.models import TopicMemoryContent

# Treat a reference as a complete clause, not a substring of a question or a negation.
_BREAK = r"[，。；,;\n]"  # noqa: RUF001
_REFERENCE = re.compile(
    rf"(?:^|(?<={_BREAK}))[ \t]*"
    r"(?P<replace>原?(?P<field>[\u4e00-\u9fff]{0,6}?(?:负责人|主持人)|超时时间|超时)"
    r"(?:(?:保持)?不变|维持原状(?:不变)?|(?:信息)?未变))"
    rf"(?=$|{_BREAK})"
)
_UNCERTAIN = re.compile(
    r"[?\uff1f]|如果|假如|是否|可能|暂定|待定|未知|未定|未确认|待确认|待核实|不确定|尚未|不再|不是|并非|"
    r"并不|否认|取消|离职|请假|辞任|辞职|缺席|缺勤|撤回|作废|另有|改由|接替|接手|换人|匿名|保密|敏感|"
    r"脱敏|隐私|密钥|密码|仅限|不得|禁止|不可"
)
# A short Chinese clause after a role may describe availability ("主持人请假").
# Only expand a narrow subset of personal names. Unrecognized names stay as written.
_NAME = (
    r"([王李张刘陈杨黄赵吴周徐孙马朱胡郭何林高罗郑梁谢宋唐许韩冯邓曹彭曾肖田董潘袁蔡蒋余杜叶"
    r"程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷龙黎史陶贺"
    r"毛郝顾龚邵万钱戴严孔萧易常武乔文葛安齐穆梅温楚柏冉傅于尤鲁章阎蓝][\u4e00-\u9fff]{1,2})"
)
_DURATION = r"([0-9]{1,4}(?:毫秒|秒|分钟|ms|s))"
_REASSIGNED = re.compile("改为|改由|换为|更换|变更为|改任|纠正|更正|取代|代替|调整为")


def source_text(raw: str) -> str:
    # Only the visible body of a captured source can assert that a field is unchanged.
    if not raw.lstrip().startswith("{"):
        return raw
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    text = payload.get("content") if isinstance(payload, dict) else None
    return text if isinstance(text, str) else ""


def _anchor(field: str) -> str:
    if field.startswith("超时"):
        return "超时"
    return "主持" if field.endswith("主持人") else "负责"


def _historical_value(history: TopicMemoryContent, field: str) -> str | None:
    duration = field.startswith("超时")
    anchor = _anchor(field)
    patterns = [re.compile(rf"{field}(?:为|是|[:：])?{_DURATION if duration else _NAME}")]  # noqa: RUF001
    if field == "主持人":
        patterns.append(re.compile(rf"由{_NAME}主持"))
    elif field.endswith("负责人"):
        task = field.removesuffix("负责人")
        patterns.append(re.compile(rf"{task}(?:工作)?由{_NAME}负责"))
        if task:
            patterns.append(re.compile(rf"由{_NAME}(?:负责)?{task}"))

    values: set[str] = set()
    for clause in re.split(_BREAK, history.summary + "\n" + history.detail):
        clause = clause.strip().removeprefix(history.title).removeprefix("的")
        for pattern in patterns:
            match = pattern.fullmatch(clause)
            if match:
                values.add(match[1])
                break
        else:
            if anchor in clause or "由" in clause:
                return None
    if len(values) != 1:
        return None
    value = values.pop()
    if not duration and re.search(
        r"[是为由原不未待无暂另某或等和变组]|团队|部门|其他|人员|负责|主持|空缺|调整|指定|确定|现任|保留|维持",
        value,
    ):
        return None
    return value


def _reference(text: str, history: TopicMemoryContent) -> str | None:
    match = _REFERENCE.search(text)
    if not match:
        return None
    # A bare slot is scoped by the single historical target. Otherwise require a shared
    # subject at the beginning of the source, before the field assertion.
    prefix = text[: match.start()].strip().removeprefix("更正：").lstrip("《")  # noqa: RUF001
    if prefix and not prefix.startswith(history.title):
        subject, separator, _ = prefix.partition("的")
        if not separator or len(subject) < 2 or not history.title.startswith(subject):
            return None
    if _REASSIGNED.search(text, match.end()):
        return None
    field = match["field"]
    if field.startswith(("不", "非", "副", "前", "原", "若", "假", "如", "当", "无")):
        return None
    return field


def _matches_label(label: str, field: str, title: str) -> bool:
    if label.replace("工作的负责人", "负责人") == field:
        return True
    return label.endswith(field) and label.removesuffix(field) in title


def _confirms_value(text: str, field: str, value: str) -> bool:
    """Seeing the old name somewhere is not proof that the role still belongs to it."""
    anchor = _anchor(field)
    label = rf"(?:{field}|{anchor}人)"
    assignment = re.compile(
        rf"{label}(?:仍为|是|为|[（(])?{re.escape(value)}[）)]?(?:保持不变)?(?=$|{_BREAK})"  # noqa: RUF001
        rf"|由{re.escape(value)}{anchor}(?=$|{_BREAK})"
    )
    # A historical citation may name the value immediately after the reference.
    citation = re.compile(
        rf"{field}[:：]?(?:保持)?不变[（(](?:根据)?历史(?:记录|记载)?(?:[，,]原{label})?为{re.escape(value)}[）)]"  # noqa: RUF001
    )
    remainder, citations = citation.subn("", text)
    remainder, assignments = assignment.subn("", remainder)
    return citations + assignments == 1 and anchor not in remainder


def _expand_sections(content: TopicMemoryContent, field: str, value: str) -> TopicMemoryContent:
    anchor = _anchor(field)
    replacements: dict[str, str] = {}
    for key, text in (("summary", content.summary), ("detail", content.detail)):
        if any(anchor in clause and _REASSIGNED.search(clause) for clause in re.split(_BREAK, text)):
            return content
        if value in text:
            if not _confirms_value(text, field, value):
                return content
            continue
        match = _REFERENCE.search(text)
        if not match:
            if anchor in text:
                return content
            continue
        label = match["field"]
        if not _matches_label(label, field, content.title):
            return content
        # A second concrete assignment could contradict this slot. Only allow an
        # explicit reference back to the original person in the same section.
        if re.sub(rf"仍由原(?:定|有)?人员{anchor}", "", text).count(anchor) != 1:
            return content
        start, end = match.span("replace")
        replacement = label + value
        if len(replacement) <= end - start:
            replacements[key] = text[:start] + replacement + text[end:]
    return content.model_copy(update=replacements) if replacements else content


def expand_unchanged_references(
    content: TopicMemoryContent, historical: TopicMemoryContent, evidence: tuple[str, ...]
) -> TopicMemoryContent:
    """Expand an explicit, unambiguous reference without copying arbitrary historical text."""
    if not 1 <= len(evidence) <= 8:
        return content
    if content.title != historical.title and not re.fullmatch(
        re.escape(historical.title) + r"(?:安排)?(?:变更|更新)", content.title
    ):
        return content
    sections = (historical.summary, historical.detail, content.summary, content.detail, *evidence)
    if any(len(section) > 8192 for section in sections):
        return content
    if not (_REFERENCE.search(content.summary) or _REFERENCE.search(content.detail)):
        return content
    sources = tuple(source_text(item) for item in evidence)
    if not all(sources) or any(_UNCERTAIN.search(s) for s in (*sections[:4], *sources, content.title)):
        return content
    fields = {_reference(s, historical) for s in sources if "不变" in s}
    if len(fields) != 1 or not (field := fields.pop()):
        return content
    anchor = _anchor(field)
    if any(s.count(anchor) != s.count("不变") or s.count(anchor) > 1 for s in sources):
        return content
    if _REASSIGNED.search(historical.summary) or _REASSIGNED.search(historical.detail):
        return content
    value = _historical_value(historical, field)
    return _expand_sections(content, field, value) if value else content


# Restore only short, declarative records. A revision replaces its whole body,
# so a substring match somewhere in a narrative is not a safe edit position.
_DAY = r"周[一二三四五六日天]"
_GATE = r"[东南西北]门"
_EVENT = re.compile(
    rf"(?P<subject>[\u4e00-\u9fff]{{2,24}}?)(?:定于|在)(?P<old>{_DAY}|{_GATE})"
    r"(?P<action>举行|举办|召开|发车|出发|集合)"
)


def _single_change(title: str, event: re.Match[str], source: str) -> tuple[str, re.Pattern[str]] | None:
    subject, old, action = event.groups()
    if old.startswith("周"):
        if not title.startswith(subject):
            return None
        # An abbreviated subject is safe only inside an exact title reference.
        quoted = f"《{re.escape(title)}》"
        scope = rf"(?:{subject}|{quoted}中的(?:{subject}|{subject[-2:]}))"
        change = rf"(?:的)?(?:举办|召开)?(?:日期|时间)(?:已)?(?:由|从){old}(?:改到|改为|调整至)({_DAY})"
        match = re.fullmatch(scope + change, source)
        draft = rf"{scope}(?:的)?(?:举办|召开)?(?:日期|时间)"
        change_prefix = rf"{draft}(?:已)?(?:(?:从|由){old})?(?:改到|改为|调整至|调整为|变更为|改至)"
        edit = rf"(?:{change_prefix}({_DAY})|{subject}(?:定于|在)({_DAY}){action})"
    else:
        # Match the same subject and action on both sides, even when the
        # correction omits the previous departure point.
        owner, sep, item = source.partition("的")
        if sep and (len(owner) < 2 or not title.startswith(owner)):
            return None
        if not sep and not title.startswith(subject):
            return None
        match = re.fullmatch(rf"{subject}改在({_GATE}){action}", owner + item)
        vehicle = item.partition("改在")[0] if sep else subject
        full = rf"{owner}的?{vehicle}" if sep else subject
        location = rf"(?:{full}|{vehicle}){action}地点(?:已)?(?:(?:从|由){old})?(?:变更为|改为|调整至|改至)"
        edit = rf"(?:{subject}(?:改)?在({_GATE}){action}|{location}({_GATE}))"
    if match is None or match[1] == old:
        return None
    return match[1], re.compile(edit)


def _confirms_change(text: str, title: str, new: str, edit: re.Pattern[str], history: str) -> bool:
    text = text.removeprefix(f"根据《{title}》，")  # noqa: RUF001
    text = re.sub(r"^根据最新(?:通知|信息)[，,]", "", text)  # noqa: RUF001
    clauses = re.split(_BREAK, text.removesuffix("。"))
    match = edit.fullmatch(clauses[0])
    if not match or new not in match.groups():
        return False
    prior = re.split(_BREAK, history)
    host = re.fullmatch(rf"由{_NAME}主持", prior[1])
    for index, clause in enumerate(clauses[1:], start=1):
        if clause in prior[1:] and clause:
            continue
        if not host:
            return False
        if re.fullmatch(rf"仍为{host[1]}|仍由{host[1]}主持", clause) and clauses[index - 1].endswith("主持人不变"):
            continue
        assignment = re.fullmatch(
            rf"([\u4e00-\u9fff]{{2}})?主持人(?:(?:保持)?不变(?:（{host[1]}）|\({host[1]}\))?|{host[1]})",  # noqa: RUF001
            clause,
        )
        if not assignment or (assignment[1] and assignment[1] not in title):
            return False
    return True


def restore_single_field_update(
    content: TopicMemoryContent, historical: TopicMemoryContent, evidence: tuple[str, ...]
) -> TopicMemoryContent:
    """Reapply one verified edit to a prior record, preserving its other facts verbatim."""
    history = historical.summary
    if (
        len(evidence) != 1
        or history != historical.detail
        or max(map(len, (history, content.summary, content.detail, evidence[0]))) > 1024
    ):
        return content
    source = source_text(evidence[0])
    if any(_UNCERTAIN.search(s) for s in (source, history, content.title, content.summary, content.detail)):
        return content
    clauses = re.split(_BREAK, history.removesuffix("。"))
    event = _EVENT.fullmatch(clauses[0])
    if not event or len(clauses) not in (2, 3) or not re.fullmatch(rf"由{_NAME}(?:主持|负责|安排)", clauses[1]):
        return content
    if not re.fullmatch(r"[\u4e00-\u9fff]{2,32}", content.title) or len(re.findall(rf"{_DAY}|{_GATE}", history)) != 1:
        return content
    if len(clauses) == 3 and not re.fullmatch(r"需(?:要)?协调[\u4e00-\u9fff]{2,16}", clauses[2]):
        return content
    source = source.strip().removesuffix("。")
    if clauses[1].endswith("主持"):
        source = re.sub(r"[，,]主持人(?:保持)?不变$", "", source)  # noqa: RUF001
    # An event may acquire an explicit location title in the draft. Confirm its
    # exact subject and action before retaining the prior identity and wording.
    location = event["subject"] + event["action"] + "地点"
    if content.title not in (historical.title, historical.title + "安排", location, location + "变更"):
        return content
    change = _single_change(historical.title, event, source)
    if change is None:
        return content
    new, edit = change
    if not all(_confirms_change(s, content.title, new, edit, history) for s in (content.summary, content.detail)):
        return content
    restored = history.replace(event["old"], new, 1)
    return historical.model_copy(update={"summary": restored, "detail": restored})
