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

"""Measure Atomic Memory selections in one or two saved preparation windows."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

LIMITS = (
    "Observed Atomic Memory selections and rendered bytes only. These do not establish relevance, "
    "delivery to an agent or token savings."
)
Memory = tuple[str, str]


class InvalidWindow(ValueError):
    """Only fixed diagnostics and input positions may be shared."""


class Selection(NamedTuple):
    memory: Memory
    revision: int
    size: int
    truncated: bool


@dataclass
class Window:
    scope: str | None = None
    requests: dict[str, tuple[Selection, ...]] = field(default_factory=dict)
    missing: int = 0
    duplicates: int = 0


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _selection(item: dict[str, Any]) -> Selection:
    address = item["artifact_address"]
    ref = address["artifact"]
    memory = _identifier(address["scope_id"]), _identifier(ref["artifact_id"])
    revision, size, truncated = ref["revision"], item["rendered_bytes"], item["truncated"]
    if ref["family"] != "atomic-memory" or type(revision) is not int or revision <= 0:
        raise ValueError
    if type(size) is not int or size < 0 or not isinstance(truncated, bool):
        raise ValueError
    return Selection(memory, revision, size, truncated)


def _consume(window: Window, row: dict[str, Any]) -> None:
    scope = _identifier(row["scope_id"])
    if window.scope is not None and scope != window.scope:
        msg = "mixed request Scopes"
        raise InvalidWindow(msg)
    window.scope = scope
    if "receipt" in row and "receipt_payload" in row:
        raise ValueError
    receipt = row.get("receipt", row.get("receipt_payload"))
    if receipt is None:
        window.missing += 1
        return
    receipt_id = _identifier(receipt["receipt_id"])
    items = receipt["selected"]
    if not isinstance(items, list):
        raise TypeError
    selections = tuple(_selection(item) for item in items if _identifier(item["kind"]) == "atomic-memory")
    if receipt_id in window.requests:
        if selections != window.requests[receipt_id]:
            msg = "conflicting duplicate receipt"
            raise InvalidWindow(msg)
        window.duplicates += 1
    else:
        window.requests[receipt_id] = selections


def read_window(path: Path, number: int) -> Window:
    window = Window()
    try:
        with path.open("rb") as rows:
            for line, raw in enumerate(rows, 1):
                try:
                    _consume(window, json.loads(raw.decode("utf-8")))
                except InvalidWindow as exc:
                    msg = f"Window {number}, line {line}: {exc}."
                    raise InvalidWindow(msg) from None
                except (KeyError, ValueError, TypeError, RecursionError):
                    msg = f"Window {number}, line {line}: malformed preparation row."
                    raise InvalidWindow(msg) from None
    except OSError:
        msg = f"Window {number}: unable to read file."
        raise InvalidWindow(msg) from None
    if window.scope is None:
        msg = f"Window {number}: expected at least one preparation row."
        raise InvalidWindow(msg)
    return window


@dataclass
class Counts:
    selections: int = 0
    requests: int = 0
    rendered_bytes: int = 0
    truncated: int = 0

    def add(self, item: Selection, *, first: bool) -> None:
        self.selections += 1
        self.requests += int(first)
        self.rendered_bytes += item.size
        self.truncated += int(item.truncated)

    def metrics(self, total: int) -> dict[str, Any]:
        return {
            "selections": self.selections,
            "requests": self.requests,
            "rendered_bytes": self.rendered_bytes,
            "truncated": self.truncated,
            "share_percent": _share(self.rendered_bytes, total),
        }


def _share(size: int, total: int) -> float | None:
    return round(100 * size / total, 4) if total else None


def _summarize(window: Window, aliases: dict[Memory, str]) -> dict[str, Any]:
    counts: dict[str, Counts] = {}
    revisions: dict[str, dict[int, Counts]] = {}
    for selections in window.requests.values():
        seen: set[str] = set()
        versions: set[tuple[str, int]] = set()
        for item in selections:
            name = aliases[item.memory]
            version = name, item.revision
            counts.setdefault(name, Counts()).add(item, first=name not in seen)
            revision = revisions.setdefault(name, {}).setdefault(item.revision, Counts())
            revision.add(item, first=version not in versions)
            seen.add(name)
            versions.add(version)
    total = sum(count.rendered_bytes for count in counts.values())
    memories = {
        name: {
            **counts[name].metrics(total),
            "revisions": {str(r): c.metrics(total) for r, c in sorted(revisions[name].items())},
        }
        for name in sorted(counts)
    }
    return {
        "requests": len(window.requests),
        "missing_receipts": window.missing,
        "duplicates": window.duplicates,
        "rendered_bytes": total,
        "memories": memories,
        "top_by_selections": sorted(counts, key=lambda name: (-counts[name].selections, name))[:10],
        "top_by_byte_share": sorted(counts, key=lambda name: (-counts[name].rendered_bytes, name))[:10]
        if total
        else None,
    }


def _compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    changes = {}
    for name in sorted(before["memories"].keys() | after["memories"].keys()):
        left, right = (window["memories"].get(name) for window in (before, after))
        a, b = (row["rendered_bytes"] if row else 0 for row in (left, right))
        first, second = before["rendered_bytes"], after["rendered_bytes"]
        changes[name] = {
            "presence": "both" if left and right else "first_only" if left else "second_only",
            "bytes_change": b - a,
            "percentage_points_change": round(100 * (b / second - a / first), 4) if first and second else None,
        }
    return changes


def report(first: Window, second: Window | None = None) -> dict[str, Any]:
    if second is not None and first.scope != second.scope:
        msg = "Cannot compare different request Scopes."
        raise InvalidWindow(msg)
    windows = [first] if second is None else [first, second]
    keys = sorted({s.memory for window in windows for items in window.requests.values() for s in items})
    scopes = {scope: f"S{i}" for i, scope in enumerate(sorted({key[0] for key in keys}), 1)}
    aliases = {key: f"{scopes[key[0]]}/M{i}" for i, key in enumerate(keys, 1)}
    summaries = [_summarize(window, aliases) for window in windows]
    result = {"windows": summaries, "limitations": LIMITS}
    if second is not None:
        result["changes"] = _compare(summaries[0], summaries[1])
    return result


def _metric_row(name: str, metrics: dict[str, Any]) -> str:
    percent = metrics["share_percent"]
    share = "unavailable" if percent is None else f"{percent:g}%"
    return (
        f"| {name} | {metrics['selections']} | {metrics['requests']} | {metrics['rendered_bytes']} | "
        f"{share} | {metrics['truncated']} |"
    )


def markdown(data: dict[str, Any]) -> str:
    lines = ["# Atomic Memory selections", "", LIMITS]
    for index, window in enumerate(data["windows"], 1):
        lines.extend([
            "",
            f"## Window {index}",
            "",
            f"{window['requests']} measured requests, {window['missing_receipts']} missing receipts, "
            f"{window['duplicates']} duplicate receipts, {window['rendered_bytes']} B in total.",
            "",
            "Top ten by selections: " + (", ".join(window["top_by_selections"]) or "none"),
            "",
            "Top ten by byte share: " + (", ".join(window["top_by_byte_share"] or []) or "unavailable"),
            "",
            "| Memory | Selections | Requests | Bytes | Share | Truncated |",
            "|---|---:|---:|---:|---:|---:|",
        ])
        for name, metrics in window["memories"].items():
            lines.append(_metric_row(name, metrics))
            for revision, detail in metrics["revisions"].items():
                lines.append(_metric_row(f"{name} rev {revision}", detail))
    if "changes" in data:
        lines.extend([
            "",
            "## Second window minus first",
            "",
            "| Memory | Presence | Bytes | Share change |",
            "|---|---|---:|---:|",
        ])
        for name, change in data["changes"].items():
            points = change["percentage_points_change"]
            delta = "unavailable" if points is None else f"{points:+g} pp"
            lines.append(f"| {name} | {change['presence']} | {change['bytes_change']:+d} B | {delta} |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path, nargs="?")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        data = report(read_window(args.first, 1), read_window(args.second, 2) if args.second else None)
    except InvalidWindow as exc:
        parser.error(str(exc))
    print(json.dumps(data, indent=2) if args.json else markdown(data))


if __name__ == "__main__":
    main()
