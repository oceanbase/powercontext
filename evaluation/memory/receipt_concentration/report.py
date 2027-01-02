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


"""只保留回执中与原子记忆选中情况有关的字段。"""

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

Memory = tuple[str, str]


class Selection(NamedTuple):
    memory: Memory
    revision: int
    size: int
    truncated: bool


@dataclass
class Window:
    scope: str = ""
    receipts: dict[str, tuple[Selection, ...]] = field(default_factory=dict)
    missing: int = 0
    duplicates: int = 0


class InputError(ValueError):
    """只显示窗口序号和行号。"""

    def __init__(self, number: int, line: int, reason: str = "invalid receipt row"):
        super().__init__(f"Window {number}, line {line}: {reason}.")


def _unique_fields(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def _invalid_number(_value):
    raise ValueError


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _selection(item):
    address = item["artifact_address"]
    artifact = address["artifact"]
    revision, size, truncated = artifact["revision"], item["rendered_bytes"], item["truncated"]
    if artifact["family"] != "atomic-memory" or type(revision) is not int or revision < 1:
        raise ValueError
    if type(size) is not int or size < 0 or not isinstance(truncated, bool):
        raise ValueError
    return Selection((_name(address["scope_id"]), _name(artifact["artifact_id"])), revision, size, truncated)


def _record(window, row, number, line):
    scope = _name(row["scope_id"])
    if window.scope and scope != window.scope:
        raise InputError(number, line, "request Scope mismatch")
    window.scope = scope
    if "receipt" in row and "receipt_payload" in row:
        raise ValueError
    receipt = row.get("receipt", row.get("receipt_payload"))
    if receipt is None:
        window.missing += 1
        return
    key = _name(receipt["receipt_id"])
    if not isinstance(receipt["selected"], list):
        raise TypeError
    items = tuple(_selection(item) for item in receipt["selected"] if _name(item["kind"]) == "atomic-memory")
    if key in window.receipts:
        if items != window.receipts[key]:
            raise InputError(number, line, "conflicting duplicate receipt")
        window.duplicates += 1
    else:
        window.receipts[key] = items


def _read(path: Path, number: int, scope: str) -> Window:
    window = Window(scope)
    with path.open("rb") as stream:
        for line, data in enumerate(stream, 1):
            try:
                row = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
                _record(window, row, number, line)
            except InputError:
                raise
            except (KeyError, TypeError, ValueError, RecursionError):
                raise InputError(number, line) from None
    if not window.receipts and not window.missing:
        raise InputError(number, 1, "expected a request row")
    return window


def _percent(part, total):
    return 100 * part / total if total else None


@dataclass
class Counts:
    selections: int = 0
    requests: int = 0
    rendered_bytes: int = 0
    truncated: int = 0

    def add(self, item, first):
        self.selections += 1
        self.requests += int(first)
        self.rendered_bytes += item.size
        self.truncated += int(item.truncated)

    def fields(self, total):
        return {
            "selections": self.selections,
            "requests": self.requests,
            "rendered_bytes": self.rendered_bytes,
            "truncated": self.truncated,
            "byte_share_pct": _percent(self.rendered_bytes, total),
        }


def _ranking(rows, metric, window, aliases, total):
    # 相同数值沿用排序后的来源和记忆顺序。请求覆盖数按并集计算。
    top = sorted(rows, key=lambda row: -row[metric])[:10]
    names = [row["memory"] for row in top]
    size = sum(row["rendered_bytes"] for row in top)
    requests = sum(any(aliases[item.memory] in names for item in items) for items in window.receipts.values())
    return {
        "memories": names,
        "selections": sum(row["selections"] for row in top),
        "rendered_bytes": size,
        "byte_share_pct": _percent(size, total),
        "requests": requests,
        "request_coverage_pct": _percent(requests, len(window.receipts)),
    }


def _measure(window, scopes, aliases):
    memories = defaultdict(Counts)
    revisions = defaultdict(lambda: defaultdict(Counts))
    total = 0
    for items in window.receipts.values():
        seen = set()
        for item in items:
            # 同一请求的多条选中记录分别计数。逻辑记忆和具体版本独立去重请求数。
            exact = (item.memory, item.revision)
            memories[item.memory].add(item, item.memory not in seen)
            revisions[item.memory][item.revision].add(item, exact not in seen)
            seen.update((item.memory, exact))
            total += item.size
    rows = [
        {
            "source": scopes[key[0]],
            "memory": aliases[key],
            **memories[key].fields(total),
            "revisions": [
                {"revision": revision, **counts.fields(total)} for revision, counts in sorted(revisions[key].items())
            ],
        }
        for key in sorted(memories)
    ]
    return {
        "requests": len(window.receipts),
        "missing_receipts": window.missing,
        "duplicate_receipts": window.duplicates,
        "selections": sum(row.selections for row in memories.values()),
        "truncated": sum(row.truncated for row in memories.values()),
        "rendered_bytes": total,
        "memories": rows,
        "top_by_selections": _ranking(rows, "selections", window, aliases, total),
        "top_by_byte_share": _ranking(rows, "rendered_bytes", window, aliases, total),
    }


def _compare(before, after, aliases, scopes):
    left, right = ({row["memory"]: row["rendered_bytes"] for row in w["memories"]} for w in (before, after))
    changes = []
    first_total, second_total = before["rendered_bytes"], after["rendered_bytes"]
    for key, name in aliases.items():
        first, second = left.get(name, 0), right.get(name, 0)
        # 先用整数通分再计算差值。两个相近的百分比直接相减会丢失精度。
        change = _percent(second * first_total - first * second_total, first_total * second_total)
        changes.append({
            "source": scopes[key[0]],
            "memory": name,
            "presence": "both" if name in left and name in right else "first_only" if name in left else "second_only",
            "before_bytes": first,
            "after_bytes": second,
            "delta_bytes": second - first,
            "before_share_pct": _percent(first, first_total),
            "after_share_pct": _percent(second, second_total),
            "delta_pp": change,
        })
    return changes


def report(first: Path, second: Path | None = None) -> dict[str, Any]:
    windows = [_read(first, 1, "")]
    scope = windows[0].scope
    if second is not None:
        windows.append(_read(second, 2, scope))
    keys = sorted({item.memory for w in windows for items in w.receipts.values() for item in items})
    sources = [scope, *sorted({key[0] for key in keys} - {scope})]
    scopes = {source: f"S{i}" for i, source in enumerate(sources, 1)}
    aliases = {key: f"M{i}" for i, key in enumerate(keys, 1)}
    measured = [_measure(window, scopes, aliases) for window in windows]
    result = {
        "request_scope": scopes[scope],
        "windows": measured,
        "limits": "Observed Atomic Memory selections and rendered bytes cannot establish relevance, delivery or token savings.",
    }
    if second is not None:
        result["comparison"] = _compare(measured[0], measured[1], aliases, scopes)
    return result
