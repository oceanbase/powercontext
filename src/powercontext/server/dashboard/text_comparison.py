# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Align two exact texts side by side and mark what differs, with a bounded amount of work."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

# Dotted versions stay whole; CJK text has no spaces, so each character is its own token.
_CJK = "\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U0003ffff"
_WORD = rf"[^\W{_CJK}]+"
_TOKEN = re.compile(rf"\n|[^\S\n]+|{_WORD}(?:\.{_WORD})*|.", re.DOTALL)

# Matching costs at most O(tokens x edits). Beyond either bound the differing middle is marked as one block.
MAX_EDITS = 1_000
MAX_TOKENS = 20_000
# An equal run this short between two changes is a coincidence that makes the marks harder to read. Digits never are.
_COINCIDENCE = 3

Segment = tuple[bool, str]
Cell = list[Segment] | None
Change = tuple[str, str] | str


@dataclass
class TextComparison:
    """Rows of aligned text. A cell holds (changed, text) segments, or None where that side has no line."""

    identical: bool
    detailed: bool = True
    rows: list[tuple[Cell, Cell]] = field(default_factory=list)


def compare_texts(left: str, right: str) -> TextComparison:
    """Mark the text found on only one side. Joining a side's lines restores its original text."""
    if left == right:
        return TextComparison(True, rows=[([(False, line)], [(False, line)]) for line in left.split("\n")])
    before, after = _TOKEN.findall(left), _TOKEN.findall(right)
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    middle = before[start : len(before) - end], after[start : len(after) - end]
    # Text added or removed in one place needs no matching, whatever its length.
    matched = _matches(*middle) if all(middle) else []
    changes = [
        "".join(before[:start]),
        *_changes(*middle, matched or []),
        "".join(before[len(before) - end :]),
    ]
    return TextComparison(False, matched is not None, _rows(_without_coincidences(changes)))


def _matches(before: Sequence[str], after: Sequence[str]) -> list[tuple[int, int]] | None:
    """Return equal token positions from a shortest edit script, or None past the edit bound (Myers, 1986)."""
    if len(before) + len(after) > MAX_TOKENS:
        return None
    furthest = {1: 0}
    trace = []
    for edits in range(min(len(before) + len(after), MAX_EDITS) + 1):
        trace.append(furthest.copy())
        for diagonal in range(-edits, edits + 1, 2):
            added = _added(furthest, diagonal, edits)
            x = furthest[diagonal + 1] if added else furthest[diagonal - 1] + 1
            while x < len(before) and x - diagonal < len(after) and before[x] == after[x - diagonal]:
                x += 1
            furthest[diagonal] = x
            if x >= len(before) and x - diagonal >= len(after):
                return _walk_back(trace, len(before), len(after))
    return None


def _added(furthest: dict[int, int], diagonal: int, edits: int) -> bool:
    """Whether the edit onto this diagonal adds a token rather than removes one."""
    return diagonal == -edits or (diagonal != edits and furthest[diagonal - 1] < furthest[diagonal + 1])


def _walk_back(trace: list[dict[int, int]], x: int, y: int) -> list[tuple[int, int]]:
    matched = []
    for edits in range(len(trace) - 1, -1, -1):
        diagonal = x - y
        added = _added(trace[edits], diagonal, edits)
        entered = trace[edits][diagonal + 1] if added else trace[edits][diagonal - 1] + 1
        while x > entered:
            x, y = x - 1, y - 1
            matched.append((x, y))
        x, y = (x, y - 1) if added else (x - 1, y)
    return matched[::-1]


def _changes(before: Sequence[str], after: Sequence[str], matched: list[tuple[int, int]]) -> list[Change]:
    """Alternate equal text with (only left, only right) pairs."""
    changes: list[Change] = []
    equal: list[str] = []
    x = y = 0
    for i, j in [*matched, (len(before), len(after))]:
        if i > x or j > y:
            changes.extend(("".join(equal), ("".join(before[x:i]), "".join(after[y:j]))))
            equal = []
        equal.extend(before[i : i + 1])
        x, y = i + 1, j + 1
    changes.append("".join(equal))
    return changes


def _without_coincidences(changes: list[Change]) -> list[Change]:
    result: list[Change] = []
    for change in filter(None, changes):
        if isinstance(change, tuple) and len(result) > 1:
            previous, equal = result[-2:]
            if (
                isinstance(previous, tuple)
                and isinstance(equal, str)
                and not any(char == "\n" or char.isdigit() for char in equal)
                and len(equal) <= min(_COINCIDENCE, max(map(len, previous)), max(map(len, change)))
            ):
                result[-2:] = [(previous[0] + equal + change[0], previous[1] + equal + change[1])]
                continue
        result.append(change)
    return result


def _rows(changes: list[Change]) -> list[tuple[Cell, Cell]]:
    builder = _RowBuilder()
    for position, change in enumerate(changes):
        if isinstance(change, str):
            builder.shared(change)
        elif all(change):
            builder.replaced(*change)
        else:
            line_ends = position + 1 == len(changes) or changes[position + 1][0] == "\n"
            builder.one_sided(0 if change[0] else 1, "".join(change), line_ends=line_ends)
    builder.close()
    return builder.rows


class _RowBuilder:
    """Break rows at shared line ends, and give a line found on one side its own row."""

    def __init__(self) -> None:
        self.rows: list[tuple[Cell, Cell]] = []
        self.cells: list[Cell] = [[], []]

    def close(self) -> None:
        self.rows.append((self.cells[0], self.cells[1]))
        self.cells = [[], []]

    def shared(self, text: str) -> None:
        for index, line in enumerate(text.split("\n")):
            if index:
                self.close()
            self._add(0, False, line)
            self._add(1, False, line)

    def replaced(self, left: str, right: str) -> None:
        self._add(0, True, left)
        self._add(1, True, right)

    def one_sided(self, side: int, text: str, *, line_ends: bool) -> None:
        untouched = not any(changed for cell in self.cells for changed, _ in cell or [])
        if untouched and line_ends and any(self.cells) and text.startswith("\n"):
            # Both sides end the shared line here, so the lines that follow exist on this side only.
            self.close()
            self.cells[1 - side] = None
            text = text[1:]
        if not any(self.cells):
            *lines, text = text.split("\n")
            for line in lines:
                cell: Cell = [(True, line)]
                self.rows.append((None, cell) if side else (cell, None))
        self._add(side, True, text)

    def _add(self, side: int, changed: bool, text: str) -> None:
        if text:
            self.cells[side] = [*(self.cells[side] or []), (changed, text)]
