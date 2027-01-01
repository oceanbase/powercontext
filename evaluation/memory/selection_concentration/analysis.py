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

"""Read saved receipt windows, validate them, and aggregate their Atomic Memory selections.

Every problem message names the window, the 1-based line, and the failing field. Messages never repeat an input
value, so they are safe to print even when a row carries IDs, digests, or content.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import cast

ATOMIC_MEMORY = "atomic-memory"
_RECEIPT_KEYS = ("receipt", "receipt_payload")
_MAX_PROBLEMS = 20


class InputRejected(Exception):
    """Input that cannot be measured. ``problems`` never contain input values."""

    def __init__(self, problems: Sequence[str]) -> None:
        shown = list(problems[:_MAX_PROBLEMS])
        if len(problems) > _MAX_PROBLEMS:
            shown.append(f"{len(problems) - _MAX_PROBLEMS} more problems not shown")
        super().__init__("; ".join(shown))
        self.problems = tuple(shown)


# A closed vocabulary keeps input values out of every message.
_ROW = "the row"
_NOT_UTF8 = "is not valid UTF-8"
_NOT_JSON = "is not a valid JSON value"
_NOT_OBJECT = "must be an object"
_NOT_IDENTIFIER = "must be a non-empty string"
_NOT_STRING = "must be a string"
_NOT_ARRAY = "must be an array"
_NOT_POSITIVE = "must be a positive integer"
_NOT_NON_NEGATIVE = "must be a non-negative integer"
_NOT_BOOLEAN = "must be a boolean"
_NOT_ATOMIC = f"must be {ATOMIC_MEMORY}"
_BOTH_RECEIPTS = "must not contain both receipt and receipt_payload"


class _RowError(Exception):
    def __init__(self, where: str, problem: str) -> None:
        self.reason = f"{where} {problem}"
        super().__init__(self.reason)


@dataclass(frozen=True)
class Selection:
    """One selected Atomic Memory revision as the receipt recorded it."""

    source_scope: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool

    @property
    def memory(self) -> tuple[str, str]:
        """Artifact identity: an artifact ID is only meaningful inside its source Scope."""
        return (self.source_scope, self.artifact_id)


@dataclass(frozen=True)
class Row:
    """One validated input line. ``receipt_id`` is ``None`` when the row has no receipt."""

    line: int
    request_scope: str
    receipt_key: str
    receipt_id: str | None
    selections: tuple[Selection, ...]
    ignored_selections: int


@dataclass
class Tally:
    """Selections, distinct requests, rendered bytes, and truncated selections, counted independently."""

    selections: int = 0
    rendered_bytes: int = 0
    truncated_selections: int = 0
    requests: set[int] = field(default_factory=set)

    def add(self, selection: Selection, request: int) -> None:
        self.selections += 1
        self.rendered_bytes += selection.rendered_bytes
        self.truncated_selections += int(selection.truncated)
        self.requests.add(request)

    @property
    def distinct_requests(self) -> int:
        return len(self.requests)


@dataclass
class MemoryTally(Tally):
    """A memory's totals plus one tally per exact revision."""

    revisions: dict[int, Tally] = field(default_factory=dict)


@dataclass
class Window:
    """One observation window after duplicate removal."""

    number: int
    request_scope: str
    receipts: dict[str, Row]
    missing_receipts: int
    duplicate_rows: int
    totals: Tally
    memories: dict[tuple[str, str], MemoryTally]

    @property
    def measured_requests(self) -> int:
        return len(self.receipts)

    @property
    def empty_requests(self) -> int:
        return sum(1 for row in self.receipts.values() if not row.selections)

    @property
    def ignored_selections(self) -> int:
        return sum(row.ignored_selections for row in self.receipts.values())

    @property
    def distinct_revisions(self) -> int:
        return sum(len(memory.revisions) for memory in self.memories.values())


def share(part: int, total: int) -> Fraction | None:
    """Exact share of ``total``; unavailable when nothing was measured."""
    return None if total == 0 else Fraction(part, total)


def read_window(path: Path, window: int) -> list[Row]:
    """Validate every line of one JSONL window. Blank lines are skipped."""
    try:
        data = path.read_bytes()
    except OSError:
        raise InputRejected([f"window {window}: the input file cannot be read"]) from None
    rows: list[Row] = []
    problems: list[str] = []
    for number, raw in enumerate(data.split(b"\n"), start=1):
        if not raw.strip():
            continue
        try:
            rows.append(_parse_row(raw, number))
        except _RowError as error:
            problems.append(f"window {window}, line {number}: {error.reason}")
    if not rows and not problems:
        problems.append(f"window {window}: the file contains no rows")
    if problems:
        raise InputRejected(problems)
    return rows


def summarize(rows: Sequence[Row], window: int) -> Window:
    """Remove identical replays, reject conflicts and mixed request Scopes, and tally the remaining receipts."""
    if not rows:
        raise InputRejected([f"window {window}: the file contains no rows"])
    request_scope = rows[0].request_scope
    receipts: dict[str, Row] = {}
    problems: list[str] = []
    missing = duplicates = 0
    for row in rows:
        if row.request_scope != request_scope:
            problems.append(
                f"window {window}, line {row.line}: scope_id differs from line {rows[0].line}; "
                "save each request Scope in its own window"
            )
            continue
        if row.receipt_id is None:
            missing += 1
            continue
        earlier = receipts.get(row.receipt_id)
        if earlier is None:
            receipts[row.receipt_id] = row
        elif earlier.selections == row.selections:
            duplicates += 1
        else:
            problems.append(
                f"window {window}, line {row.line}: receipt_id repeats line {earlier.line} with different selections"
            )
    if problems:
        raise InputRejected(problems)

    totals = Tally()
    memories: dict[tuple[str, str], MemoryTally] = {}
    for request, row in enumerate(receipts.values()):
        for selection in row.selections:
            totals.add(selection, request)
            memory = memories.setdefault(selection.memory, MemoryTally())
            memory.add(selection, request)
            memory.revisions.setdefault(selection.revision, Tally()).add(selection, request)
    return Window(window, request_scope, receipts, missing, duplicates, totals, memories)


def load_window(path: Path, window: int) -> Window:
    return summarize(read_window(path, window), window)


def check_comparable(first: Window, second: Window) -> int:
    """Reject windows that cannot be compared; return how many identical receipts both windows contain."""
    if first.request_scope != second.request_scope:
        raise InputRejected(["the windows use different request Scopes; compare windows saved for one request Scope"])
    problems: list[str] = []
    shared = 0
    for receipt_id, row in second.receipts.items():
        earlier = first.receipts.get(receipt_id)
        if earlier is None:
            continue
        if earlier.selections != row.selections:
            problems.append(
                f"window {second.number}, line {row.line}: receipt_id also appears in window {first.number}, "
                f"line {earlier.line}, with different selections"
            )
        else:
            shared += 1
    if problems:
        raise InputRejected(problems)
    return shared


def _parse_row(raw: bytes, line: int) -> Row:
    try:
        text = raw.decode("utf-8-sig" if line == 1 else "utf-8")
    except UnicodeDecodeError:
        raise _RowError(_ROW, _NOT_UTF8) from None
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise _RowError(_ROW, _NOT_JSON) from None
    row = _object(value, _ROW)
    request_scope = _identifier(row.get("scope_id"), "scope_id")
    present = [key for key in _RECEIPT_KEYS if key in row]
    if len(present) > 1:
        raise _RowError(_ROW, _BOTH_RECEIPTS)
    key = present[0] if present else "receipt"
    if row.get(key) is None:
        return Row(line, request_scope, key, None, (), 0)
    receipt = _object(row[key], key)
    receipt_id = _identifier(receipt.get("receipt_id"), f"{key}.receipt_id")
    selected = receipt.get("selected")
    if not isinstance(selected, list):
        raise _RowError(f"{key}.selected", _NOT_ARRAY)
    selections: list[Selection] = []
    ignored = 0
    for index, value in enumerate(selected):
        where = f"{key}.selected[{index}]"
        item = _object(value, where)
        kind = item.get("kind")
        if not isinstance(kind, str):
            raise _RowError(f"{where}.kind", _NOT_STRING)
        if kind == ATOMIC_MEMORY:
            selections.append(_parse_selection(item, where))
        else:
            ignored += 1
    return Row(line, request_scope, key, receipt_id, tuple(selections), ignored)


def _parse_selection(item: dict[str, object], where: str) -> Selection:
    address = _object(item.get("artifact_address"), f"{where}.artifact_address")
    source_scope = _identifier(address.get("scope_id"), f"{where}.artifact_address.scope_id")
    artifact = _object(address.get("artifact"), f"{where}.artifact_address.artifact")
    if artifact.get("family") != ATOMIC_MEMORY:
        raise _RowError(f"{where}.artifact_address.artifact.family", _NOT_ATOMIC)
    return Selection(
        source_scope=source_scope,
        artifact_id=_identifier(artifact.get("artifact_id"), f"{where}.artifact_address.artifact.artifact_id"),
        revision=_integer(artifact.get("revision"), f"{where}.artifact_address.artifact.revision", 1),
        rendered_bytes=_integer(item.get("rendered_bytes"), f"{where}.rendered_bytes", 0),
        truncated=_boolean(item.get("truncated"), f"{where}.truncated"),
    )


def _object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _RowError(where, _NOT_OBJECT)
    # JSON object keys are always strings.
    return cast("dict[str, object]", value)


def _identifier(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _RowError(where, _NOT_IDENTIFIER)
    return value


def _integer(value: object, where: str, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise _RowError(where, _NOT_POSITIVE if minimum == 1 else _NOT_NON_NEGATIVE)
    return value


def _boolean(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise _RowError(where, _NOT_BOOLEAN)
    return value


def _reject_constant(_: str) -> object:
    raise ValueError
