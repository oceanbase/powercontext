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

"""Read saved receipt rows and measure repeated Atomic Memory selections and their rendered bytes.

Every Scope, artifact, and receipt ID stays inside this module. Reports name Scopes `S<n>` and memories
`M<n>`, numbered by first appearance with window 1 read first, and error messages name only a window and a
line number.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPORT_SCHEMA_VERSION = "powercontext.selection-share-report.v1"
ATOMIC_MEMORY = "atomic-memory"
TOP = 10
CAVEAT = (
    "These counts describe observed Atomic Memory selections and their rendered bytes. They cannot establish "
    "relevance, delivery to an agent, or actual token savings."
)


class InputError(Exception):
    """Rows that cannot be measured. Each problem names a window and line, never the row's content."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


class _MalformedError(ValueError):
    def __init__(self, name: str, expected: str) -> None:
        super().__init__(f"{name} must be {expected}")


@dataclass(frozen=True)
class Selection:
    source_scope: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool


@dataclass(frozen=True)
class Window:
    request_scope: str
    receipts: dict[str, tuple[Selection, ...]]
    rows: dict[str, tuple[int, dict[str, Any]]]
    missing_receipts: int
    duplicate_rows: int


def measure(paths: Sequence[Path]) -> dict[str, Any]:
    """Read one or two JSONL windows and build the report, or raise every problem found in them."""

    windows: list[Window] = []
    problems: list[str] = []
    for number, path in enumerate(paths, start=1):
        try:
            windows.append(_load_window(path, number))
        except OSError:
            problems.append(f"window {number}: the file cannot be read")
        except InputError as error:
            problems += error.problems
    if not problems and len({window.request_scope for window in windows}) > 1:
        problems.append("window 2: request Scope differs from window 1")
    if not problems and len(windows) == 2:
        # A receipt exported into both windows counts in each, but one receipt ID cannot carry two selections.
        first, second = windows
        problems += [
            f"window 2 line {line}: receipt conflicts with window 1 line {first.rows[receipt_id][0]}"
            for receipt_id, (line, row) in second.rows.items()
            if receipt_id in first.rows and row != first.rows[receipt_id][1]
        ]
    if problems:
        raise InputError(problems)
    return _report(windows)


def _load_window(path: Path, number: int) -> Window:
    # Identical repeats of a receipt count once; every other problem rejects the window.
    problems: list[str] = []
    request_scope: tuple[str, int] | None = None
    seen: dict[str, tuple[int, dict[str, Any]]] = {}
    receipts: dict[str, tuple[Selection, ...]] = {}
    missing = duplicates = 0
    with path.open("rb") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            where = f"window {number} line {line_number}"
            try:
                row, scope, receipt_id, selections = _parse(line)
            except _MalformedError as error:
                problems.append(f"{where}: malformed row ({error})")
                continue
            request_scope = request_scope or (scope, line_number)
            if scope != request_scope[0]:
                problems.append(f"{where}: request Scope differs from line {request_scope[1]}")
            elif receipt_id is None:
                missing += 1
            elif receipt_id not in seen:
                seen[receipt_id] = (line_number, row)
                receipts[receipt_id] = selections
            elif row == seen[receipt_id][1]:
                duplicates += 1
            else:
                problems.append(f"{where}: receipt conflicts with line {seen[receipt_id][0]}")
    if request_scope is None and not problems:
        problems.append(f"window {number}: no rows")
    if problems or request_scope is None:
        raise InputError(problems)
    return Window(request_scope[0], receipts, seen, missing, duplicates)


def _parse(line: bytes) -> tuple[dict[str, Any], str, str | None, tuple[Selection, ...]]:
    try:
        row = json.loads(line)
    except ValueError:
        raise _MalformedError("the row", "UTF-8 JSON") from None  # noqa: TRY003
    _require(isinstance(row, dict), "the row", "an object")
    scope = _text(row.get("scope_id"), "scope_id")
    receipt = row.get("receipt")
    if receipt is None:
        return row, scope, None, ()
    _require(isinstance(receipt, dict), "receipt", "an object or null")
    receipt_id = _text(receipt.get("receipt_id"), "receipt.receipt_id")
    selected = receipt.get("selected")
    _require(isinstance(selected, list), "receipt.selected", "an array")
    selections = []
    for index, item in enumerate(selected):
        name = f"receipt.selected[{index}]"
        _require(isinstance(item, dict), name, "an object")
        if _text(item.get("kind"), f"{name}.kind") != ATOMIC_MEMORY:
            continue
        address = item.get("artifact_address")
        valid = isinstance(address, dict) and isinstance(address.get("artifact"), dict)
        _require(valid, f"{name}.artifact_address", "an Artifact address")
        artifact = address["artifact"]
        _require(artifact.get("family") == ATOMIC_MEMORY, f"{name}.artifact_address.artifact.family", '"atomic-memory"')
        selections.append(
            Selection(
                source_scope=_text(address.get("scope_id"), f"{name}.artifact_address.scope_id"),
                artifact_id=_text(artifact.get("artifact_id"), f"{name}.artifact_address.artifact.artifact_id"),
                revision=_integer(artifact.get("revision"), f"{name}.artifact_address.artifact.revision", 1),
                rendered_bytes=_integer(item.get("rendered_bytes"), f"{name}.rendered_bytes", 0),
                truncated=_flag(item.get("truncated"), f"{name}.truncated"),
            )
        )
    return row, scope, receipt_id, tuple(selections)


def _require(valid: bool, name: str, expected: str) -> None:
    if not valid:
        raise _MalformedError(name, expected)


def _text(value: Any, name: str) -> str:
    _require(isinstance(value, str) and bool(value.strip()), name, "a non-empty string")
    return value


def _integer(value: Any, name: str, minimum: int) -> int:
    _require(type(value) is int and value >= minimum, name, f"an integer of at least {minimum}")
    return value


def _flag(value: Any, name: str) -> bool:
    _require(isinstance(value, bool), name, "a boolean")
    return value


class _Aliases:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.numbers: dict[Any, int] = {}

    def number(self, key: Any) -> int:
        return self.numbers.setdefault(key, len(self.numbers) + 1)

    def name(self, key: Any) -> str:
        return f"{self.prefix}{self.number(key)}"


@dataclass
class _Tally:
    selections: int = 0
    rendered_bytes: int = 0
    truncated_selections: int = 0
    requests: set[str] = field(default_factory=set)

    def add(self, receipt_id: str, selection: Selection) -> None:
        self.selections += 1
        self.rendered_bytes += selection.rendered_bytes
        self.truncated_selections += selection.truncated
        self.requests.add(receipt_id)

    def counts(self) -> dict[str, int]:
        return {
            "selections": self.selections,
            "requests": len(self.requests),
            "rendered_bytes": self.rendered_bytes,
            "truncated_selections": self.truncated_selections,
        }


def _share(part: int, total: int) -> float | None:
    return None if total == 0 else 100 * part / total


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def _report(windows: list[Window]) -> dict[str, Any]:
    scopes = _Aliases("S")
    memories = _Aliases("M")
    scopes.number(windows[0].request_scope)
    summaries = [_summarize(window, scopes, memories) for window in windows]
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "caveat": CAVEAT,
        "request_scope": scopes.name(windows[0].request_scope),
        "windows": summaries,
        "comparison": _compare(*summaries) if len(summaries) == 2 else None,
    }


def _summarize(window: Window, scopes: _Aliases, memories: _Aliases) -> dict[str, Any]:
    tallies: dict[tuple[int, str], tuple[_Tally, dict[int, _Tally]]] = {}
    for receipt_id, selections in window.receipts.items():
        for selection in selections:
            key = (scopes.number(selection.source_scope), selection.artifact_id)
            memories.number(key)
            memory, revisions = tallies.setdefault(key, (_Tally(), {}))
            memory.add(receipt_id, selection)
            revisions.setdefault(selection.revision, _Tally()).add(receipt_id, selection)
    total = sum(selection.rendered_bytes for selections in window.receipts.values() for selection in selections)
    entries = [
        {
            "memory": memories.name(key),
            "source_scope": f"S{key[0]}",
            **memory.counts(),
            "byte_share_pct": _rounded(_share(memory.rendered_bytes, total)),
            "revisions": [{"revision": number, **revisions[number].counts()} for number in sorted(revisions)],
        }
        for key, (memory, revisions) in sorted(tallies.items(), key=lambda item: memories.number(item[0]))
    ]
    # Entries are in alias order, and a stable sort keeps that order for ties.
    by_selections = sorted(entries, key=lambda entry: (-entry["selections"], -entry["rendered_bytes"]))
    by_bytes = sorted(entries, key=lambda entry: (-entry["rendered_bytes"], -entry["selections"]))
    return {
        "measured_requests": len(window.receipts),
        "empty_requests": sum(not selections for selections in window.receipts.values()),
        "missing_receipts": window.missing_receipts,
        "duplicate_rows": window.duplicate_rows,
        "selections": sum(len(selections) for selections in window.receipts.values()),
        "rendered_bytes": total,
        "truncated_selections": sum(s.truncated for selections in window.receipts.values() for s in selections),
        "top_by_selections": [entry["memory"] for entry in by_selections[:TOP]],
        "top_by_byte_share": [entry["memory"] for entry in by_bytes[:TOP]],
        "memories": entries,
    }


def _compare(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    before = {entry["memory"]: entry for entry in first["memories"]}
    after = {entry["memory"]: entry for entry in second["memories"]}
    absent = {"selections": 0, "rendered_bytes": 0}
    rows = []
    for name in sorted(before.keys() | after.keys(), key=lambda alias: int(alias[1:])):
        old, new = before.get(name, absent), after.get(name, absent)
        old_share = _share(old["rendered_bytes"], first["rendered_bytes"])
        new_share = _share(new["rendered_bytes"], second["rendered_bytes"])
        rows.append({
            "memory": name,
            "source_scope": (before.get(name) or after[name])["source_scope"],
            "presence": "both" if name in before and name in after else "window_1" if name in before else "window_2",
            "window_1_selections": old["selections"],
            "window_2_selections": new["selections"],
            "window_1_rendered_bytes": old["rendered_bytes"],
            "window_2_rendered_bytes": new["rendered_bytes"],
            "rendered_bytes_change": new["rendered_bytes"] - old["rendered_bytes"],
            "window_1_byte_share_pct": _rounded(old_share),
            "window_2_byte_share_pct": _rounded(new_share),
            "byte_share_change_pp": None if old_share is None or new_share is None else _rounded(new_share - old_share),
        })
    rows.sort(key=lambda row: -abs(row["rendered_bytes_change"]))
    return {
        "totals": {
            measure: {
                "window_1": first[measure],
                "window_2": second[measure],
                "change": second[measure] - first[measure],
            }
            for measure in ("measured_requests", "selections", "rendered_bytes", "truncated_selections")
        },
        "memories": rows,
    }
