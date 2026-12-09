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

"""Preserve explicit temporal evidence without deciding which facts are current."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime

from pydantic import JsonValue

# The date alternative must not turn an unsupported timestamp suffix into a shorter valid literal.
# ASCII identifier boundaries allow ISO literals to directly adjoin Chinese and other non-ASCII prose.
_ISO_LITERAL = re.compile(
    r"(?<![\w])\d{4}-\d{2}-\d{2}"
    r"(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:[Zz]|[+-]\d{2}(?::?\d{2})?)?"
    r"(?![\w]|[.,:+-]\d)|(?![\w]|[Tt ]\d{2}:))",
    re.ASCII,
)
_MONTH_NUMBERS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_YMD_SEPARATED = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)", re.ASCII)
_YMD_COMPACT = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)", re.ASCII)
_DMY_OR_MDY = re.compile(r"(?<!\d)(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?!\d)", re.ASCII)
_CJK_DATE = re.compile(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_ENG_MDY = re.compile(
    rf"(?<![A-Za-z])({_MONTH_PATTERN})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)",
    re.ASCII | re.IGNORECASE,
)
_ENG_DMY = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s-]+({_MONTH_PATTERN})\.?,?[\s-]+(\d{{4}})(?!\d)",
    re.ASCII | re.IGNORECASE,
)
_TIME_COLON = re.compile(
    r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*([AaPp])\.?[Mm]\.?)?(?!\d)",
    re.ASCII,
)
_TIME_COMPACT = re.compile(r"(?<!\d)\d{8}[Tt _-](\d{2})(\d{2})(\d{2})?(?!\d)", re.ASCII)
_TIME_CJK = re.compile(r"(?<!\d)(\d{1,2})\s*[时点]\s*(\d{1,2})\s*分?(?:\s*(\d{1,2})\s*秒?)?")
_STATEMENT_FIELDS = frozenset({"statement", "subject", "effective_at", "event_at", "recorded_at"})
_CARRIER_FIELDS = frozenset({"content", "source_type", "source_id", "metadata"})


def _time_key(value: str) -> str | None:
    if _ISO_LITERAL.fullmatch(value) is None:
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value.replace("z", "Z"))
        fraction = re.search(r"[.,](\d+)", value)
        if fraction is not None and len(fraction[1]) > 6:
            # datetime silently truncates finer precision; keep the complete value instead.
            return f"literal:{value}"
        if parsed.tzinfo is not None:
            try:
                parsed = parsed.astimezone(UTC)
            except OverflowError:
                # Valid local dates at the supported year bounds can exceed UTC's range.
                return f"literal:{value}"
            if parsed.time().isoformat() == "00:00:00":
                return parsed.date().isoformat()
        return parsed.isoformat()
    except ValueError:
        return None


def text_time_literals(text: str) -> tuple[str, ...]:
    """Return valid ISO literals, without interpreting their role or ordering them."""

    return tuple(dict.fromkeys(value for value in _ISO_LITERAL.findall(text) if _time_key(value) is not None))


def source_time_literals(content: JsonValue) -> tuple[str, ...]:
    """Read explicit times from a single-statement payload, including its native text carrier.

    Arbitrary nested metadata and multi-statement objects do not establish which fact a timestamp qualifies.
    """

    value = content
    for _ in range(2):
        if isinstance(value, dict) and "content" in value and set(value) <= _CARRIER_FIELDS:
            value = value["content"]
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return ()
        else:
            break
    if not isinstance(value, dict) or not set(value) <= _STATEMENT_FIELDS:
        return ()
    if not isinstance(value.get("statement"), str) or not value["statement"].strip():
        return ()
    keys = ("effective_at", "event_at") if "effective_at" in value or "event_at" in value else ("recorded_at",)
    return tuple(
        dict.fromkeys(
            literal.strip()
            for key in keys
            if isinstance(literal := value.get(key), str) and _time_key(literal.strip()) is not None
        )
    )


def preserves_time_literals(text: str, literals: tuple[str, ...]) -> bool:
    """Accept equivalent ISO instants and the date form of midnight UTC, without losing other time precision."""

    retained = {_time_key(value) for value in text_time_literals(text)}
    return all(_time_key(value) in retained for value in literals)


def _iter_evidence_strings(values: Iterable[JsonValue]) -> Iterator[str]:
    stack: list[object] = list(values)
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            yield current
        elif isinstance(current, dict):
            for key, item in current.items():
                if isinstance(key, str):
                    yield key
                stack.append(item)
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
        elif isinstance(current, int) and not isinstance(current, bool):
            yield str(current)


def _add_valid_date(dates: set[tuple[int, int, int]], year: int, month: int, day: int) -> None:
    try:
        date(year, month, day)
    except ValueError:
        return
    dates.add((year, month, day))


def _add_valid_time(
    hm: set[tuple[int, int]],
    hms: set[tuple[int, int, int]],
    hour: int,
    minute: int,
    second: int | None,
) -> None:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return
    hm.add((hour, minute))
    if second is not None and 0 <= second <= 59:
        hms.add((hour, minute, second))


def _collect_iso_grounding(
    text: str,
    grounded_keys: set[str],
    grounded_dates: set[tuple[int, int, int]],
) -> None:
    for literal in text_time_literals(text):
        key = _time_key(literal)
        if key is not None:
            grounded_keys.add(key)
        if len(literal) == 10:
            parsed_date = date.fromisoformat(literal)
            grounded_dates.add((parsed_date.year, parsed_date.month, parsed_date.day))
            continue
        try:
            parsed = datetime.fromisoformat(literal.replace("z", "Z"))
        except ValueError:
            continue
        grounded_dates.add((parsed.year, parsed.month, parsed.day))
        if parsed.tzinfo is not None:
            try:
                utc = parsed.astimezone(UTC)
            except OverflowError:
                pass
            else:
                grounded_dates.add((utc.year, utc.month, utc.day))


def _collect_date_grounding(text: str, grounded_dates: set[tuple[int, int, int]]) -> None:
    for match in _YMD_SEPARATED.finditer(text):
        _add_valid_date(grounded_dates, int(match[1]), int(match[2]), int(match[3]))
    for match in _YMD_COMPACT.finditer(text):
        _add_valid_date(grounded_dates, int(match[1]), int(match[2]), int(match[3]))
    for match in _DMY_OR_MDY.finditer(text):
        first, second, year = int(match[1]), int(match[2]), int(match[3])
        _add_valid_date(grounded_dates, year, first, second)
        _add_valid_date(grounded_dates, year, second, first)
    for match in _CJK_DATE.finditer(text):
        _add_valid_date(grounded_dates, int(match[1]), int(match[2]), int(match[3]))
    for match in _ENG_MDY.finditer(text):
        _add_valid_date(grounded_dates, int(match[3]), _MONTH_NUMBERS[match[1].lower()], int(match[2]))
    for match in _ENG_DMY.finditer(text):
        _add_valid_date(grounded_dates, int(match[3]), _MONTH_NUMBERS[match[2].lower()], int(match[1]))


def _collect_time_grounding(
    text: str,
    grounded_hm: set[tuple[int, int]],
    grounded_hms: set[tuple[int, int, int]],
) -> None:
    for match in _TIME_COLON.finditer(text):
        hour, minute = int(match[1]), int(match[2])
        second = int(match[3]) if match[3] is not None else None
        ampm = match[4]
        if ampm is not None:
            if not (1 <= hour <= 12):
                continue
            hour = (0 if hour == 12 else hour) if ampm.lower() == "a" else (12 if hour == 12 else hour + 12)
        _add_valid_time(grounded_hm, grounded_hms, hour, minute, second)
    for match in _TIME_COMPACT.finditer(text):
        second = int(match[3]) if match[3] is not None else None
        _add_valid_time(grounded_hm, grounded_hms, int(match[1]), int(match[2]), second)
    for match in _TIME_CJK.finditer(text):
        second = int(match[3]) if match[3] is not None else None
        _add_valid_time(grounded_hm, grounded_hms, int(match[1]), int(match[2]), second)


def _collect_evidence_time_grounding(
    values: Iterable[JsonValue],
) -> tuple[set[str], set[tuple[int, int, int]], set[tuple[int, int]], set[tuple[int, int, int]]]:
    grounded_keys: set[str] = set()
    grounded_dates: set[tuple[int, int, int]] = set()
    grounded_hm: set[tuple[int, int]] = set()
    grounded_hms: set[tuple[int, int, int]] = set()
    for text in _iter_evidence_strings(values):
        _collect_iso_grounding(text, grounded_keys, grounded_dates)
        _collect_date_grounding(text, grounded_dates)
        _collect_time_grounding(text, grounded_hm, grounded_hms)
    return grounded_keys, grounded_dates, grounded_hm, grounded_hms


def _parse_iso_literal(value: str) -> tuple[tuple[int, int, int], tuple[int, int, int] | None, bool] | None:
    if len(value) == 10:
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError:
            return None
        return (parsed_date.year, parsed_date.month, parsed_date.day), None, False
    try:
        parsed = datetime.fromisoformat(value.replace("z", "Z"))
    except ValueError:
        return None
    offset = parsed.utcoffset() if parsed.tzinfo is not None else None
    is_midnight_utc = (
        offset is not None
        and offset.total_seconds() == 0
        and parsed.hour == 0
        and parsed.minute == 0
        and parsed.second == 0
        and parsed.microsecond == 0
    )
    return (parsed.year, parsed.month, parsed.day), (parsed.hour, parsed.minute, parsed.second), is_midnight_utc


def ungrounded_time_literals(text: str, evidence_values: Iterable[JsonValue]) -> tuple[str, ...]:
    """Return ISO date/time literals in ``text`` that have no grounding in ``evidence_values``."""

    literals = text_time_literals(text)
    if not literals:
        return ()
    grounded_keys, grounded_dates, grounded_hm, grounded_hms = _collect_evidence_time_grounding(evidence_values)
    ungrounded: list[str] = []
    for literal in literals:
        key = _time_key(literal)
        if key is not None and key in grounded_keys:
            continue
        parsed = _parse_iso_literal(literal)
        if parsed is None:
            ungrounded.append(literal)
            continue
        ymd, hms, is_midnight_utc = parsed
        if ymd not in grounded_dates:
            ungrounded.append(literal)
            continue
        if hms is None or is_midnight_utc:
            continue
        hour, minute, second = hms
        if second == 0:
            if (hour, minute) in grounded_hm or (hour, minute, 0) in grounded_hms:
                continue
        elif (hour, minute, second) in grounded_hms:
            continue
        ungrounded.append(literal)
    return tuple(ungrounded)
