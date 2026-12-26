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

from pydantic import BaseModel, JsonValue

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)

# The date alternative must not turn an unsupported timestamp suffix into a shorter valid literal.
# ASCII identifier boundaries allow ISO literals to directly adjoin Chinese and other non-ASCII prose.
_ISO_LITERAL = re.compile(
    r"(?<![\w])\d{4}-\d{2}-\d{2}"
    r"(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:[Zz]|[+-]\d{2}(?::?\d{2})?)?"
    r"(?![\w]|[.,:+-]\d)|(?![\w]|[Tt ]\d{2}:))",
    re.ASCII,
)
_STATEMENT_FIELDS = frozenset({"statement", "subject", "effective_at", "event_at", "recorded_at"})
_CARRIER_FIELDS = frozenset({"content", "source_type", "source_id", "metadata"})

# Calendar dates in formats other than ISO, recognized as evidence of a supplied date. Ambiguous numeric
# dates count when either day/month reading is valid; compact eight-digit dates require ASCII alphanumeric
# boundaries so hex hashes in metadata do not ground fabricated dates, while ISO basic timestamps still match.
_MONTH_NUMBERS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_YMD_SEPARATED = re.compile(r"(?<![A-Za-z0-9])(\d{4})([-/.])(\d{1,2})\2(\d{1,2})(?![A-Za-z0-9])", re.ASCII)
_YMD_COMPACT = re.compile(
    r"(?<![A-Za-z0-9])(\d{4})(\d{2})(\d{2})"
    r"(?:(?![A-Za-z0-9])|(?=[Tt]\d{4,6}(?:[Zz]|[+-]\d{2}(?::?\d{2})?|(?![A-Za-z0-9]))))",
    re.ASCII,
)
_DMY_OR_MDY = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})([-/.])(\d{1,2})\2(\d{4})(?![A-Za-z0-9])", re.ASCII)
_CJK_DATE = re.compile(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_ENG_MDY = re.compile(
    rf"(?<![A-Za-z])({_MONTH_PATTERN})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)",
    re.ASCII | re.IGNORECASE,
)
_ENG_DMY = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s-]+({_MONTH_PATTERN})\.?,?[\s-]+(\d{{4}})(?!\d)",
    re.ASCII | re.IGNORECASE,
)
_JSON_DECODE_DEPTH = 4


class UngroundedTimeLiteralError(InvalidInferenceOutputError):
    """Model output dates a fact although the evidence it cites carries no calendar date at all.

    ``rejected`` holds the output that broke the rule so a caller can recover it after correction is
    exhausted. It is memory text by nature: it never enters the error message, diagnostics or logs.
    """

    rejected: object = None
    # One-pass operation lists join ``rejected`` when a reply mixes grounded and fabricated writes.
    operations: tuple[BaseModel, ...] = ()
    fabricated_ordinals: tuple[int, ...] = ()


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


def _walk_strings(value: object) -> Iterator[str]:
    stack: list[object] = [value]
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


def _evidence_strings(values: Iterable[JsonValue], depth: int = 0) -> Iterator[str]:
    """Yield every string in evidence JSON, decoding nested JSON text carriers within a bounded depth."""

    for value in values:
        for text in _walk_strings(value):
            yield text
            if depth >= _JSON_DECODE_DEPTH or not text.lstrip().startswith(("{", "[", '"')):
                continue
            # boundary: evidence strings are usually plain prose; only a parseable JSON carrier decodes.
            try:
                decoded = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if isinstance(decoded, (dict, list, str)):
                yield from _evidence_strings((decoded,), depth + 1)


def _valid_date(year: int, month: int, day: int) -> bool:
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def _text_has_calendar_date(text: str) -> bool:
    if text_time_literals(text):
        return True
    if any(_valid_date(int(match[1]), int(match[3]), int(match[4])) for match in _YMD_SEPARATED.finditer(text)):
        return True
    if any(_valid_date(int(match[1]), int(match[2]), int(match[3])) for match in _YMD_COMPACT.finditer(text)):
        return True
    for match in _DMY_OR_MDY.finditer(text):
        first, second, year = int(match[1]), int(match[3]), int(match[4])
        if _valid_date(year, first, second) or _valid_date(year, second, first):
            return True
    if any(_valid_date(int(match[1]), int(match[2]), int(match[3])) for match in _CJK_DATE.finditer(text)):
        return True
    if any(
        _valid_date(int(match[3]), _MONTH_NUMBERS[match[1].lower()], int(match[2])) for match in _ENG_MDY.finditer(text)
    ):
        return True
    return any(
        _valid_date(int(match[3]), _MONTH_NUMBERS[match[2].lower()], int(match[1])) for match in _ENG_DMY.finditer(text)
    )


def evidence_supplies_calendar_date(values: Iterable[JsonValue]) -> bool:
    """Whether any recognized calendar date appears in the evidence a generation cited.

    Body text, structured content and metadata all count after decoding JSON text carriers, in whatever
    format the date was written. Server-owned capture time is not part of these values and never grounds
    model-visible facts. Recognition errs toward acceptance: a date-shaped token is evidence even when it
    never intended one, because rejecting a fact that restates a real supplied date costs more.
    """

    return any(_text_has_calendar_date(text) for text in _evidence_strings(values))


def check_grounded_time_literals(text: str, evidence: Iterable[JsonValue], operation: str, rejected: object) -> None:
    """Reject ISO date/time literals no cited evidence can ground, carrying the rejected output for recovery.

    A date in any recognized format anywhere in the cited evidence grounds every literal in the output;
    per-literal matching would reject legitimate conversions such as a yesterday relative to an anchor date.
    """

    if not text_time_literals(text) or evidence_supplies_calendar_date(evidence):
        return
    error = UngroundedTimeLiteralError(
        operation,
        "ISO date or time literals are unsupported: no cited evidence contains a calendar date; "
        "remove the date or keep it only as written in the evidence",
    )
    error.rejected = rejected
    raise attach_diagnostics(
        error,
        ProcessingDiagnostics(
            stage=ProcessingStage.BUSINESS_VALIDATION,
            reason=ProcessingFailureReason.INVALID_OUTPUT,
            failure_location=operation,
        ),
    )
