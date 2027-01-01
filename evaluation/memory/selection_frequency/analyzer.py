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

"""Offline aggregation and comparison of Atomic Memory prepare receipts."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPORT_SCHEMA = "powercontext.memory-selection-frequency.v1"
LIMITATION_NOTICE = (
    "These measurements report observed server-side Atomic Memory selections and rendered bytes only. "
    "They cannot establish relevance, delivery to an agent, or actual token savings."
)


class AnalysisError(ValueError):
    """Sanitized validation or parsing error that never echoes raw row contents or IDs."""


@dataclass(frozen=True)
class _SelectedAtomicItem:
    source_scope_id: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool


@dataclass
class _Counts:
    selections: int = 0
    distinct_requests: int = 0
    rendered_bytes: int = 0
    truncated_selections: int = 0


@dataclass
class _RawWindow:
    label: str
    request_scope_id: str
    total_rows: int = 0
    measured_requests: int = 0
    empty_selection_requests: int = 0
    missing_receipt_rows: int = 0
    duplicate_receipt_rows: int = 0
    total_selections: int = 0
    total_rendered_bytes: int = 0
    total_truncated_selections: int = 0
    memories: dict[tuple[str, str], _Counts] = field(default_factory=dict)
    revisions: dict[tuple[str, str, int], _Counts] = field(default_factory=dict)


@dataclass(frozen=True)
class RevisionStats:
    revision: int
    selections: int
    distinct_requests: int
    rendered_bytes: int
    byte_share_pct: float | None
    truncated_selections: int


@dataclass(frozen=True)
class MemoryStats:
    memory_alias: str
    source_scope_alias: str
    selections: int
    distinct_requests: int
    rendered_bytes: int
    byte_share_pct: float | None
    truncated_selections: int
    revisions: tuple[RevisionStats, ...]


@dataclass(frozen=True)
class WindowSummary:
    label: str
    request_scope_alias: str
    total_rows: int
    measured_requests: int
    empty_selection_requests: int
    missing_receipt_rows: int
    duplicate_receipt_rows: int
    total_selections: int
    total_rendered_bytes: int
    total_truncated_selections: int
    byte_share_available: bool
    distinct_memories: int
    distinct_revisions: int
    top_by_selection_count: tuple[MemoryStats, ...]
    top_by_byte_share: tuple[MemoryStats, ...]
    memories: tuple[MemoryStats, ...]


@dataclass(frozen=True)
class RevisionComparison:
    revision: int
    presence: str
    selections_before: int
    selections_after: int
    selections_delta: int
    distinct_requests_before: int
    distinct_requests_after: int
    distinct_requests_delta: int
    rendered_bytes_before: int
    rendered_bytes_after: int
    rendered_bytes_delta: int
    byte_share_pct_before: float | None
    byte_share_pct_after: float | None
    byte_share_delta_pp: float | None
    truncated_selections_before: int
    truncated_selections_after: int
    truncated_selections_delta: int


@dataclass(frozen=True)
class MemoryComparison:
    memory_alias: str
    source_scope_alias: str
    presence: str
    selections_before: int
    selections_after: int
    selections_delta: int
    distinct_requests_before: int
    distinct_requests_after: int
    distinct_requests_delta: int
    rendered_bytes_before: int
    rendered_bytes_after: int
    rendered_bytes_delta: int
    byte_share_pct_before: float | None
    byte_share_pct_after: float | None
    byte_share_delta_pp: float | None
    truncated_selections_before: int
    truncated_selections_after: int
    truncated_selections_delta: int
    revisions: tuple[RevisionComparison, ...]


@dataclass(frozen=True)
class WindowComparison:
    before_label: str
    after_label: str
    request_scope_alias: str
    measured_requests_before: int
    measured_requests_after: int
    measured_requests_delta: int
    total_selections_before: int
    total_selections_after: int
    total_selections_delta: int
    total_rendered_bytes_before: int
    total_rendered_bytes_after: int
    total_rendered_bytes_delta: int
    entries: tuple[MemoryComparison, ...]
    only_in_before: tuple[str, ...]
    only_in_after: tuple[str, ...]


@dataclass(frozen=True)
class AnalysisReport:
    schema: str
    top_n: int
    request_scope_alias: str
    windows: tuple[WindowSummary, ...]
    comparison: WindowComparison | None
    limitations: str


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_artifact_address(address: object, window_label: str, line_no: int) -> tuple[str, str, int]:
    if not isinstance(address, dict):
        msg = f"{window_label} line {line_no}: atomic-memory item requires artifact_address object"
        raise AnalysisError(msg)
    source_scope = address.get("scope_id")
    if not _is_non_empty_str(source_scope):
        msg = f"{window_label} line {line_no}: artifact_address has missing or invalid scope_id"
        raise AnalysisError(msg)
    artifact = address.get("artifact")
    if not isinstance(artifact, dict):
        msg = f"{window_label} line {line_no}: artifact_address requires artifact object"
        raise AnalysisError(msg)
    if artifact.get("family") != "atomic-memory":
        msg = f"{window_label} line {line_no}: atomic-memory item has mismatched artifact family"
        raise AnalysisError(msg)
    artifact_id = artifact.get("artifact_id")
    if not _is_non_empty_str(artifact_id):
        msg = f"{window_label} line {line_no}: artifact has missing or invalid artifact_id"
        raise AnalysisError(msg)
    revision = artifact.get("revision")
    if not _is_strict_int(revision) or not isinstance(revision, int) or revision < 1:
        msg = f"{window_label} line {line_no}: artifact revision must be an integer >= 1"
        raise AnalysisError(msg)
    return str(source_scope), str(artifact_id), revision


def _parse_atomic_item(item: object, window_label: str, line_no: int) -> _SelectedAtomicItem | None:
    if not isinstance(item, dict):
        msg = f"{window_label} line {line_no}: selected item must be a JSON object"
        raise AnalysisError(msg)
    kind = item.get("kind")
    if not _is_non_empty_str(kind):
        msg = f"{window_label} line {line_no}: selected item has missing or invalid kind"
        raise AnalysisError(msg)
    if kind != "atomic-memory":
        return None

    source_scope, artifact_id, revision = _parse_artifact_address(item.get("artifact_address"), window_label, line_no)
    rendered_bytes = item.get("rendered_bytes")
    if not _is_strict_int(rendered_bytes) or not isinstance(rendered_bytes, int) or rendered_bytes < 0:
        msg = f"{window_label} line {line_no}: rendered_bytes must be an integer >= 0"
        raise AnalysisError(msg)
    truncated = item.get("truncated")
    if not isinstance(truncated, bool):
        msg = f"{window_label} line {line_no}: truncated must be a boolean"
        raise AnalysisError(msg)

    return _SelectedAtomicItem(
        source_scope_id=source_scope,
        artifact_id=artifact_id,
        revision=revision,
        rendered_bytes=rendered_bytes,
        truncated=truncated,
    )


def _extract_receipt_field(row: Mapping[Any, Any], window_label: str, line_no: int) -> object:
    has_receipt = "receipt" in row
    has_payload = "receipt_payload" in row
    if has_receipt and has_payload:
        msg = f"{window_label} line {line_no}: row must not contain both receipt and receipt_payload"
        raise AnalysisError(msg)
    if not has_receipt and not has_payload:
        msg = f"{window_label} line {line_no}: row is missing receipt or receipt_payload"
        raise AnalysisError(msg)
    return row["receipt"] if has_receipt else row["receipt_payload"]


def _parse_receipt(
    receipt_obj: Mapping[Any, Any],
    window_label: str,
    line_no: int,
) -> tuple[str, tuple[_SelectedAtomicItem, ...]]:
    receipt_id = receipt_obj.get("receipt_id")
    if not _is_non_empty_str(receipt_id):
        msg = f"{window_label} line {line_no}: receipt has missing or invalid receipt_id"
        raise AnalysisError(msg)
    selected = receipt_obj.get("selected")
    if not isinstance(selected, list):
        msg = f"{window_label} line {line_no}: receipt selected field must be a list"
        raise AnalysisError(msg)
    atomic_items: list[_SelectedAtomicItem] = []
    for item in selected:
        parsed = _parse_atomic_item(item, window_label, line_no)
        if parsed is not None:
            atomic_items.append(parsed)
    return str(receipt_id), tuple(atomic_items)


def _record_measured_receipt(window: _RawWindow, atomic_items: tuple[_SelectedAtomicItem, ...]) -> None:
    window.measured_requests += 1
    if not atomic_items:
        window.empty_selection_requests += 1
        return

    seen_memories: set[tuple[str, str]] = set()
    seen_revisions: set[tuple[str, str, int]] = set()

    for item in atomic_items:
        window.total_selections += 1
        window.total_rendered_bytes += item.rendered_bytes
        if item.truncated:
            window.total_truncated_selections += 1

        mem_key = (item.source_scope_id, item.artifact_id)
        mem_counts = window.memories.setdefault(mem_key, _Counts())
        mem_counts.selections += 1
        mem_counts.rendered_bytes += item.rendered_bytes
        if item.truncated:
            mem_counts.truncated_selections += 1
        if mem_key not in seen_memories:
            mem_counts.distinct_requests += 1
            seen_memories.add(mem_key)

        rev_key = (item.source_scope_id, item.artifact_id, item.revision)
        rev_counts = window.revisions.setdefault(rev_key, _Counts())
        rev_counts.selections += 1
        rev_counts.rendered_bytes += item.rendered_bytes
        if item.truncated:
            rev_counts.truncated_selections += 1
        if rev_key not in seen_revisions:
            rev_counts.distinct_requests += 1
            seen_revisions.add(rev_key)


def _parse_json_row(raw_line: str, window_label: str, line_no: int) -> tuple[str, object]:
    try:
        row = json.loads(raw_line)
    except json.JSONDecodeError as exc:
        msg = f"{window_label} line {line_no}: invalid JSON"
        raise AnalysisError(msg) from exc

    if not isinstance(row, dict):
        msg = f"{window_label} line {line_no}: expected a JSON object"
        raise AnalysisError(msg)

    scope_id = row.get("scope_id")
    if not _is_non_empty_str(scope_id):
        msg = f"{window_label} line {line_no}: missing or invalid scope_id"
        raise AnalysisError(msg)
    return str(scope_id), _extract_receipt_field(row, window_label, line_no)


def _ingest_receipt_row(
    window: _RawWindow,
    receipt_field: object,
    seen_receipts: dict[str, tuple[int, tuple[_SelectedAtomicItem, ...]]],
    window_label: str,
    line_no: int,
) -> None:
    if receipt_field is None:
        window.missing_receipt_rows += 1
        return
    if not isinstance(receipt_field, dict):
        msg = f"{window_label} line {line_no}: receipt must be a JSON object or null"
        raise AnalysisError(msg)

    receipt_id, atomic_items = _parse_receipt(receipt_field, window_label, line_no)
    existing = seen_receipts.get(receipt_id)
    if existing is not None:
        first_line, prev_items = existing
        if prev_items == atomic_items:
            window.duplicate_receipt_rows += 1
            return
        msg = f"{window_label} line {line_no}: conflicting duplicate receipt_id (first seen at line {first_line})"
        raise AnalysisError(msg)

    seen_receipts[receipt_id] = (line_no, atomic_items)
    _record_measured_receipt(window, atomic_items)


def _parse_window_file(path: Path, window_label: str) -> _RawWindow:
    window: _RawWindow | None = None
    seen_receipts: dict[str, tuple[int, tuple[_SelectedAtomicItem, ...]]] = {}

    try:
        with path.open("rb") as handle:
            for line_no, raw_bytes in enumerate(handle, start=1):
                try:
                    raw_line = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    msg = f"{window_label} line {line_no}: invalid UTF-8"
                    raise AnalysisError(msg) from exc
                if not raw_line.strip():
                    continue
                scope_str, receipt_field = _parse_json_row(raw_line, window_label, line_no)
                if window is None:
                    window = _RawWindow(label=window_label, request_scope_id=scope_str)
                elif window.request_scope_id != scope_str:
                    msg = f"{window_label} line {line_no}: scope_id does not match earlier rows in this window"
                    raise AnalysisError(msg)

                window.total_rows += 1
                _ingest_receipt_row(window, receipt_field, seen_receipts, window_label, line_no)
    except OSError as exc:
        msg = f"{window_label}: could not read input file"
        raise AnalysisError(msg) from exc

    if window is None:
        msg = f"{window_label}: input file contains no JSONL rows"
        raise AnalysisError(msg)
    return window


def _share_pct(rendered_bytes: int, total_rendered_bytes: int) -> float | None:
    if total_rendered_bytes <= 0:
        return None
    return round((rendered_bytes * 100.0) / total_rendered_bytes, 4)


def _share_delta_pp(
    before_bytes: int,
    before_total: int,
    after_bytes: int,
    after_total: int,
) -> float | None:
    if before_total <= 0 or after_total <= 0:
        return None
    before_exact = (before_bytes * 100.0) / before_total
    after_exact = (after_bytes * 100.0) / after_total
    return round(after_exact - before_exact, 4)


def _build_alias_tables(
    raw_windows: Sequence[_RawWindow],
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    request_scope_id = raw_windows[0].request_scope_id
    all_source_scopes: set[str] = {request_scope_id}
    all_memories: set[tuple[str, str]] = set()
    for win in raw_windows:
        for mem_key in win.memories:
            all_source_scopes.add(mem_key[0])
            all_memories.add(mem_key)

    scope_aliases: dict[str, str] = {request_scope_id: "scope-1"}
    extra_scopes = sorted(s for s in all_source_scopes if s != request_scope_id)
    for idx, scope in enumerate(extra_scopes, start=2):
        scope_aliases[scope] = f"scope-{idx}"

    ordered_memories = sorted(all_memories, key=lambda key: (scope_aliases[key[0]], key[1]))
    memory_aliases = {mem_key: f"memory-{idx}" for idx, mem_key in enumerate(ordered_memories, start=1)}
    return scope_aliases, memory_aliases


def _summarize_window(
    raw: _RawWindow,
    scope_aliases: dict[str, str],
    memory_aliases: dict[tuple[str, str], str],
    top_n: int,
) -> WindowSummary:
    revisions_by_memory: dict[tuple[str, str], list[RevisionStats]] = {}
    for (src_scope, art_id, rev), counts in raw.revisions.items():
        rev_stat = RevisionStats(
            revision=rev,
            selections=counts.selections,
            distinct_requests=counts.distinct_requests,
            rendered_bytes=counts.rendered_bytes,
            byte_share_pct=_share_pct(counts.rendered_bytes, raw.total_rendered_bytes),
            truncated_selections=counts.truncated_selections,
        )
        revisions_by_memory.setdefault((src_scope, art_id), []).append(rev_stat)

    memory_stats_list: list[MemoryStats] = []
    for mem_key, counts in raw.memories.items():
        revs = tuple(sorted(revisions_by_memory.get(mem_key, []), key=lambda r: r.revision))
        memory_stats_list.append(
            MemoryStats(
                memory_alias=memory_aliases[mem_key],
                source_scope_alias=scope_aliases[mem_key[0]],
                selections=counts.selections,
                distinct_requests=counts.distinct_requests,
                rendered_bytes=counts.rendered_bytes,
                byte_share_pct=_share_pct(counts.rendered_bytes, raw.total_rendered_bytes),
                truncated_selections=counts.truncated_selections,
                revisions=revs,
            )
        )

    by_selection = sorted(
        memory_stats_list,
        key=lambda m: (-m.selections, -m.distinct_requests, -m.rendered_bytes, m.memory_alias),
    )
    by_byte_share = sorted(
        memory_stats_list,
        key=lambda m: (-m.rendered_bytes, -m.selections, -m.distinct_requests, m.memory_alias),
    )

    return WindowSummary(
        label=raw.label,
        request_scope_alias=scope_aliases[raw.request_scope_id],
        total_rows=raw.total_rows,
        measured_requests=raw.measured_requests,
        empty_selection_requests=raw.empty_selection_requests,
        missing_receipt_rows=raw.missing_receipt_rows,
        duplicate_receipt_rows=raw.duplicate_receipt_rows,
        total_selections=raw.total_selections,
        total_rendered_bytes=raw.total_rendered_bytes,
        total_truncated_selections=raw.total_truncated_selections,
        byte_share_available=raw.total_rendered_bytes > 0,
        distinct_memories=len(raw.memories),
        distinct_revisions=len(raw.revisions),
        top_by_selection_count=tuple(by_selection[:top_n]),
        top_by_byte_share=tuple(by_byte_share[:top_n]),
        memories=tuple(by_byte_share),
    )


def _compare_windows(
    before: _RawWindow,
    after: _RawWindow,
    scope_aliases: dict[str, str],
    memory_aliases: dict[tuple[str, str], str],
) -> WindowComparison:
    all_keys = sorted(
        set(before.memories) | set(after.memories),
        key=lambda key: memory_aliases[key],
    )
    entries: list[MemoryComparison] = []
    only_in_before: list[str] = []
    only_in_after: list[str] = []

    for mem_key in all_keys:
        alias = memory_aliases[mem_key]
        src_alias = scope_aliases[mem_key[0]]
        b_counts = before.memories.get(mem_key)
        a_counts = after.memories.get(mem_key)

        if b_counts is not None and a_counts is not None:
            presence = "both"
        elif b_counts is not None:
            presence = "only_in_before"
            only_in_before.append(alias)
        else:
            presence = "only_in_after"
            only_in_after.append(alias)

        b_sel = 0 if b_counts is None else b_counts.selections
        a_sel = 0 if a_counts is None else a_counts.selections
        b_req = 0 if b_counts is None else b_counts.distinct_requests
        a_req = 0 if a_counts is None else a_counts.distinct_requests
        b_bytes = 0 if b_counts is None else b_counts.rendered_bytes
        a_bytes = 0 if a_counts is None else a_counts.rendered_bytes
        b_trunc = 0 if b_counts is None else b_counts.truncated_selections
        a_trunc = 0 if a_counts is None else a_counts.truncated_selections

        rev_numbers = sorted({
            rev for (s, a, rev) in (set(before.revisions) | set(after.revisions)) if (s, a) == mem_key
        })
        rev_comparisons: list[RevisionComparison] = []
        for rev in rev_numbers:
            rb = before.revisions.get((mem_key[0], mem_key[1], rev))
            ra = after.revisions.get((mem_key[0], mem_key[1], rev))
            if rb is not None and ra is not None:
                rev_presence = "both"
            elif rb is not None:
                rev_presence = "only_in_before"
            else:
                rev_presence = "only_in_after"

            rb_sel = 0 if rb is None else rb.selections
            ra_sel = 0 if ra is None else ra.selections
            rb_req = 0 if rb is None else rb.distinct_requests
            ra_req = 0 if ra is None else ra.distinct_requests
            rb_bytes = 0 if rb is None else rb.rendered_bytes
            ra_bytes = 0 if ra is None else ra.rendered_bytes
            rb_trunc = 0 if rb is None else rb.truncated_selections
            ra_trunc = 0 if ra is None else ra.truncated_selections

            rev_comparisons.append(
                RevisionComparison(
                    revision=rev,
                    presence=rev_presence,
                    selections_before=rb_sel,
                    selections_after=ra_sel,
                    selections_delta=ra_sel - rb_sel,
                    distinct_requests_before=rb_req,
                    distinct_requests_after=ra_req,
                    distinct_requests_delta=ra_req - rb_req,
                    rendered_bytes_before=rb_bytes,
                    rendered_bytes_after=ra_bytes,
                    rendered_bytes_delta=ra_bytes - rb_bytes,
                    byte_share_pct_before=_share_pct(rb_bytes, before.total_rendered_bytes),
                    byte_share_pct_after=_share_pct(ra_bytes, after.total_rendered_bytes),
                    byte_share_delta_pp=_share_delta_pp(
                        rb_bytes,
                        before.total_rendered_bytes,
                        ra_bytes,
                        after.total_rendered_bytes,
                    ),
                    truncated_selections_before=rb_trunc,
                    truncated_selections_after=ra_trunc,
                    truncated_selections_delta=ra_trunc - rb_trunc,
                )
            )

        entries.append(
            MemoryComparison(
                memory_alias=alias,
                source_scope_alias=src_alias,
                presence=presence,
                selections_before=b_sel,
                selections_after=a_sel,
                selections_delta=a_sel - b_sel,
                distinct_requests_before=b_req,
                distinct_requests_after=a_req,
                distinct_requests_delta=a_req - b_req,
                rendered_bytes_before=b_bytes,
                rendered_bytes_after=a_bytes,
                rendered_bytes_delta=a_bytes - b_bytes,
                byte_share_pct_before=_share_pct(b_bytes, before.total_rendered_bytes),
                byte_share_pct_after=_share_pct(a_bytes, after.total_rendered_bytes),
                byte_share_delta_pp=_share_delta_pp(
                    b_bytes,
                    before.total_rendered_bytes,
                    a_bytes,
                    after.total_rendered_bytes,
                ),
                truncated_selections_before=b_trunc,
                truncated_selections_after=a_trunc,
                truncated_selections_delta=a_trunc - b_trunc,
                revisions=tuple(rev_comparisons),
            )
        )

    entries.sort(
        key=lambda e: (
            -abs(e.rendered_bytes_delta),
            -max(e.rendered_bytes_before, e.rendered_bytes_after),
            e.memory_alias,
        )
    )

    return WindowComparison(
        before_label=before.label,
        after_label=after.label,
        request_scope_alias=scope_aliases[before.request_scope_id],
        measured_requests_before=before.measured_requests,
        measured_requests_after=after.measured_requests,
        measured_requests_delta=after.measured_requests - before.measured_requests,
        total_selections_before=before.total_selections,
        total_selections_after=after.total_selections,
        total_selections_delta=after.total_selections - before.total_selections,
        total_rendered_bytes_before=before.total_rendered_bytes,
        total_rendered_bytes_after=after.total_rendered_bytes,
        total_rendered_bytes_delta=after.total_rendered_bytes - before.total_rendered_bytes,
        entries=tuple(entries),
        only_in_before=tuple(only_in_before),
        only_in_after=tuple(only_in_after),
    )


def analyze_windows(
    window_paths: Sequence[Path],
    *,
    labels: Sequence[str] | None = None,
    top_n: int = 10,
) -> AnalysisReport:
    """Analyze one or two JSONL receipt windows and return an aliased, content-free report."""
    if len(window_paths) not in {1, 2}:
        msg = "Expected 1 or 2 JSONL window files"
        raise AnalysisError(msg)
    if top_n < 1:
        msg = "top_n must be >= 1"
        raise AnalysisError(msg)

    resolved_labels = (
        tuple(labels) if labels is not None else tuple(f"window-{idx}" for idx in range(1, len(window_paths) + 1))
    )
    if len(resolved_labels) != len(window_paths):
        msg = "Number of window labels must match number of window files"
        raise AnalysisError(msg)

    raw_windows = [_parse_window_file(path, label) for path, label in zip(window_paths, resolved_labels, strict=True)]

    if len(raw_windows) == 2 and raw_windows[0].request_scope_id != raw_windows[1].request_scope_id:
        msg = "Request scopes do not match between window 1 and window 2"
        raise AnalysisError(msg)

    scope_aliases, memory_aliases = _build_alias_tables(raw_windows)
    summaries = tuple(_summarize_window(raw, scope_aliases, memory_aliases, top_n) for raw in raw_windows)
    comparison = (
        _compare_windows(raw_windows[0], raw_windows[1], scope_aliases, memory_aliases)
        if len(raw_windows) == 2
        else None
    )

    return AnalysisReport(
        schema=REPORT_SCHEMA,
        top_n=top_n,
        request_scope_alias=scope_aliases[raw_windows[0].request_scope_id],
        windows=summaries,
        comparison=comparison,
        limitations=LIMITATION_NOTICE,
    )
