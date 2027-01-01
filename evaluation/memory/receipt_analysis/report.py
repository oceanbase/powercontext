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

"""Report observed Atomic Memory selections in one or two offline receipt windows."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Never

LIMITS = (
    "Only observed Atomic Memory selections and their rendered bytes are measured. "
    "They cannot establish relevance, delivery to an agent or actual token savings."
)
Key = tuple[str, int | None]  # Source-qualified memory alias, then exact revision or all revisions.
Row = dict[str, Any]


class InputError(Exception):
    """Safe to display. Never include values from the input."""


class Selection(NamedTuple):
    memory: str
    revision: int
    rendered_bytes: int
    truncated: bool


def _identifier(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        message = f"invalid {field_name}"
        raise InputError(message)
    return value


def _reject_constant(_: str) -> Never:
    # The standard decoder otherwise accepts NaN and Infinity as JSON numbers.
    raise ValueError


def _object(pairs: list[tuple[str, Any]]) -> Row:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


class Receipts:
    """Assign opaque aliases once and check receipt identity across both windows."""

    def __init__(self) -> None:
        self.request_scope: str | None = None
        self.scopes: dict[str, str] = {}
        self.memories: dict[tuple[str, str], str] = {}
        self.seen: dict[str, tuple[int, tuple[Selection, ...]]] = {}

    def _selection(self, item: Row) -> Selection:
        address = item["artifact_address"]
        ref = address["artifact"]
        source = _identifier(address["scope_id"], "source Scope")
        artifact = _identifier(ref["artifact_id"], "artifact_id")
        revision, size, truncated = ref["revision"], item["rendered_bytes"], item["truncated"]
        if ref["family"] != "atomic-memory" or type(revision) is not int or revision < 1:
            raise InputError("invalid Atomic Memory family or revision")  # noqa: TRY003
        if type(size) is not int or size < 0 or type(truncated) is not bool:
            raise InputError("invalid rendered_bytes or truncated")  # noqa: TRY003
        scope = self.scopes.setdefault(source, f"S{len(self.scopes) + 1}")
        alias = self.memories.setdefault((source, artifact), f"{scope}/M{len(self.memories) + 1}")
        return Selection(alias, revision, size, truncated)

    def _read_row(self, line: bytes, number: int, window: Window) -> None:
        row = json.loads(line.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject_constant)
        scope = _identifier(row["scope_id"], "request Scope")
        if self.request_scope is None:
            self.request_scope = scope
            self.scopes[scope] = "S1"
        if scope != self.request_scope:
            raise InputError("mismatched request Scope")  # noqa: TRY003
        if "receipt" in row and "receipt_payload" in row:
            raise InputError("ambiguous receipt fields")  # noqa: TRY003
        receipt = row.get("receipt", row.get("receipt_payload"))
        if receipt is None:
            window.missing += 1
            return
        receipt_id = _identifier(receipt["receipt_id"], "receipt_id")
        if not isinstance(receipt["selected"], list):
            raise InputError("selected must be an array")  # noqa: TRY003
        items = tuple(
            self._selection(item)
            for item in receipt["selected"]
            if _identifier(item["kind"], "kind") == "atomic-memory"
        )
        if receipt_id in self.seen:
            previous, selections = self.seen[receipt_id]
            if selections != items:
                raise InputError("conflicting duplicate receipt")  # noqa: TRY003
            if previous == number:
                window.duplicates += 1
                return
        self.seen[receipt_id] = number, items
        window.measure(items)

    def read(self, path: Path, number: int) -> Window:
        window = Window()
        with path.open("rb") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    self._read_row(line, number, window)
                except (ValueError, KeyError, TypeError, RecursionError, InputError) as exc:
                    reason = str(exc) if isinstance(exc, InputError) else "invalid JSON or receipt fields"
                    message = f"window {number}, line {line_number}: {reason}"
                    raise InputError(message) from None
        if not window.requests and not window.missing:
            message = f"window {number}: expected at least one request row"
            raise InputError(message)
        return window


@dataclass
class Counts:
    selections: int = 0
    distinct_requests: int = 0
    rendered_bytes: int = 0
    truncated_selections: int = 0

    def observe(self, item: Selection, first_in_request: bool) -> None:
        self.selections += 1
        self.distinct_requests += first_in_request
        self.rendered_bytes += item.rendered_bytes
        self.truncated_selections += item.truncated


@dataclass
class Window:
    requests: int = 0
    missing: int = 0
    duplicates: int = 0
    totals: Counts = field(default_factory=Counts)
    groups: dict[Key, Counts] = field(default_factory=lambda: defaultdict(Counts))

    def measure(self, items: tuple[Selection, ...]) -> None:
        self.requests += 1
        seen: set[Key] = set()
        for index, item in enumerate(items):
            self.totals.observe(item, index == 0)
            for key in ((item.memory, None), (item.memory, item.revision)):
                self.groups[key].observe(item, key not in seen)
                seen.add(key)

    def share(self, size: int) -> float | None:
        return 100 * size / self.totals.rendered_bytes if self.totals.rendered_bytes else None

    def summary(self) -> Row:
        memories: dict[str, Row] = {}
        for (memory, revision), counts in self.groups.items():
            share = self.share(counts.rendered_bytes)
            row = {**vars(counts), "byte_share_pct": None if share is None else round(share, 2)}
            if revision is None:
                memories[memory] = {**row, "revisions": []}
            else:
                memories[memory]["revisions"].append({"revision": revision, **row})

        def top(metric: str) -> list[str]:
            # All shares have the same denominator. Rank by exact bytes before rounding.
            return sorted(memories, key=lambda name: memories[name][metric], reverse=True)[:10]

        return {
            "byte_share_available": self.totals.rendered_bytes > 0,
            "measured_requests": self.requests,
            "missing_receipts": self.missing,
            "duplicate_receipts": self.duplicates,
            **vars(self.totals),
            "top_by_selections": top("selections"),
            "top_by_byte_share": top("rendered_bytes"),
            "memories": memories,
        }


def compare(first: Window, second: Window) -> list[Row]:
    changes = []
    # Keep a memory and all its revisions together, even for interleaved requests.
    keys = first.groups.keys() | second.groups.keys()
    for key in sorted(keys, key=lambda k: (k[0], k[1] or 0)):
        presence = "both"
        if key not in first.groups:
            presence = "second_only"
        elif key not in second.groups:
            presence = "first_only"
        before = first.groups.get(key, Counts()).rendered_bytes
        after = second.groups.get(key, Counts()).rendered_bytes
        old, new = first.share(before), second.share(after)
        changes.append({
            "memory": key[0],
            "revision": key[1],
            "presence": presence,
            "rendered_bytes_delta": after - before,
            "byte_share_delta_pp": None if old is None or new is None else round(new - old, 2),
        })
    return changes


def _table(lines: list[str], title: str, rows: list[tuple[str, Row]]) -> None:
    lines.extend(["", f"### {title}", ""])
    lines.extend([
        "| Memory | Revision | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for memory, row in rows:
        share = row["byte_share_pct"]
        percent = "unavailable" if share is None else f"{share:.2f}%"
        lines.append(
            f"| {memory} | {row.get('revision', 'all')} | {row['selections']} | {row['distinct_requests']} "
            f"| {row['rendered_bytes']} B | {percent} | {row['truncated_selections']} |"
        )


def markdown(report: Row) -> str:
    lines = ["# Atomic Memory selection report", "", f"Request Scope {report['request_scope']}. {LIMITS}"]
    for number, window in enumerate(report["windows"], 1):
        lines.extend([
            "",
            f"## Window {number}",
            "",
            f"Measured requests {window['measured_requests']} · Missing receipts {window['missing_receipts']} · "
            f"Duplicate receipts {window['duplicate_receipts']}",
            "",
            f"Selections {window['selections']} · Distinct requests with selections {window['distinct_requests']} · "
            f"Rendered bytes {window['rendered_bytes']} B · Truncated selections {window['truncated_selections']}",
        ])
        if not window["byte_share_available"]:
            lines.extend(["", "Byte share unavailable because the window has zero selected bytes."])
        memories = window["memories"]
        if not memories:
            lines.extend(["", "No Atomic Memory selections."])
            continue
        for title, ranking in (
            ("Top 10 by selections", "top_by_selections"),
            ("Top 10 by byte share", "top_by_byte_share"),
        ):
            _table(lines, title, [(name, memories[name]) for name in window[ranking]])
        detail = [(name, row) for name, memory in memories.items() for row in (memory, *memory["revisions"])]
        _table(lines, "All memories and exact revisions", detail)
    if report.get("changes"):
        lines.extend([
            "",
            "## Change from window 1 to window 2",
            "",
            "| Memory | Revision | Presence | Byte change | Byte share change (percentage points) |",
            "| --- | ---: | --- | ---: | ---: |",
        ])
        for row in report["changes"]:
            delta = row["byte_share_delta_pp"]
            points = "unavailable" if delta is None else f"{delta:+.2f} pp"
            lines.append(
                f"| {row['memory']} | {row['revision'] or 'all'} | {row['presence'].replace('_', ' ')} "
                f"| {row['rendered_bytes_delta']:+d} B | {points} |"
            )
    return "\n".join(lines) + "\n"


def write_reports(inputs: list[Path], output: Path) -> None:
    receipts = Receipts()
    windows = [receipts.read(path, index) for index, path in enumerate(inputs, 1)]
    report: Row = {
        "schema_version": "powercontext.atomic-memory-selections.v1",
        "request_scope": "S1",
        "limitations": LIMITS,
        "windows": [window.summary() for window in windows],
    }
    if len(windows) == 2:
        report["changes"] = compare(windows[0], windows[1])
    output.mkdir(exist_ok=True, parents=True)
    machine, human = output / "report.json", output / "report.md"
    if any(out.exists() and out.samefile(path) for out in (machine, human) for path in inputs):
        raise InputError("output would overwrite an input window")  # noqa: TRY003
    machine.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    human.write_text(markdown(report), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path, help="first JSONL window")
    parser.add_argument("second", type=Path, nargs="?", help="optional second JSONL window")
    parser.add_argument("--output", type=Path, required=True, help="directory for report.json and report.md")
    args, extra = parser.parse_known_args()
    if extra:
        parser.error("expected one or two input windows and an output directory")
    inputs = [args.first, args.second] if args.second else [args.first]
    try:
        write_reports(inputs, args.output)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("error: could not read a window or write reports", file=sys.stderr)
        return 1
    print("Wrote report.json and report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
