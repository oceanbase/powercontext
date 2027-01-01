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

"""Offline JSONL receipt parsing, deduplication, aliasing, aggregation, and comparison."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, TypeGuard

from evaluation.memory.receipt_selection.models import (
    ATOMIC_MEMORY_KIND,
    LIMITATION_STATEMENTS,
    REPORT_SCHEMA_VERSION,
    TOP_N_LIMIT,
    ComparisonReport,
    ComparisonSummary,
    MemoryComparison,
    MemoryStats,
    MetricSnapshot,
    Presence,
    ReceiptAnalysisError,
    Report,
    RevisionComparison,
    RevisionStats,
    WindowReport,
)

_RAW_RESPONSE_STATUSES = frozenset({"ready", "empty"})
_SHARE_ROUND_DIGITS = 4

MemoryKey = tuple[str, str]  # (source_scope_id, artifact_id)


@dataclass(frozen=True)
class _AtomicSelection:
    source_scope_id: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool


@dataclass(frozen=True)
class _CanonicalReceipt:
    request_scope_id: str
    items: tuple[_AtomicSelection, ...]


@dataclass
class _RevisionAccumulator:
    selection_count: int = 0
    receipt_ids: set[str] = field(default_factory=set)
    rendered_bytes: int = 0
    truncated_count: int = 0


@dataclass
class _MemoryAccumulator:
    selection_count: int = 0
    receipt_ids: set[str] = field(default_factory=set)
    rendered_bytes: int = 0
    truncated_count: int = 0
    revisions: dict[int, _RevisionAccumulator] = field(default_factory=dict)


@dataclass(frozen=True)
class _ParsedWindow:
    label: str
    request_scope_id: str
    total_rows: int
    measured_request_count: int
    empty_selection_request_count: int
    missing_receipt_count: int
    duplicate_receipt_count: int
    total_selection_count: int
    total_rendered_bytes: int
    total_truncated_count: int
    memories: dict[MemoryKey, _MemoryAccumulator]


def _is_nonempty_trimmed_str(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return type(value) is int


def _parse_atomic_item(item: Mapping[Any, Any], prefix: str, index: int) -> tuple[_AtomicSelection | None, str | None]:
    if item.get("code_evidence") is not None:
        return None, f"{prefix}: selected item {index} cannot include code_evidence for atomic-memory"

    address = item.get("artifact_address")
    if not isinstance(address, dict):
        return None, f"{prefix}: selected item {index} is missing a valid artifact_address object"

    source_scope_id = address.get("scope_id")
    artifact = address.get("artifact")
    if not _is_nonempty_trimmed_str(source_scope_id) or not isinstance(artifact, dict):
        return None, f"{prefix}: selected item {index} has an invalid artifact_address"

    family = artifact.get("family")
    artifact_id = artifact.get("artifact_id")
    revision = artifact.get("revision")
    if family != ATOMIC_MEMORY_KIND or not _is_nonempty_trimmed_str(artifact_id):
        return None, f"{prefix}: selected item {index} has an invalid atomic-memory artifact reference"
    if not _is_strict_int(revision) or revision < 1:
        return None, f"{prefix}: selected item {index} has an invalid revision (expected integer >= 1)"

    rendered_bytes = item.get("rendered_bytes")
    truncated = item.get("truncated")
    if not _is_strict_int(rendered_bytes) or rendered_bytes < 0:
        return None, f"{prefix}: selected item {index} has an invalid rendered_bytes (expected integer >= 0)"
    if type(truncated) is not bool:
        return None, f"{prefix}: selected item {index} has an invalid truncated flag (expected boolean)"

    return (
        _AtomicSelection(
            source_scope_id=source_scope_id,
            artifact_id=artifact_id,
            revision=revision,
            rendered_bytes=rendered_bytes,
            truncated=truncated,
        ),
        None,
    )


@dataclass(frozen=True)
class _ParseError:
    scope_id: str | None
    message: str


@dataclass(frozen=True)
class _MissingReceiptRow:
    scope_id: str


@dataclass(frozen=True)
class _ValidReceiptRow:
    scope_id: str
    receipt_id: str
    canonical: _CanonicalReceipt


_ParsedRow = _ParseError | _MissingReceiptRow | _ValidReceiptRow


def _reject_json_constant(_value: str) -> Any:
    raise ValueError


def _alias_index(alias: str) -> int:
    return int(alias.rsplit("-", 1)[1])


def _extract_receipt_container(row: dict[str, Any], prefix: str) -> dict[str, Any] | None | str:
    """Return receipt dict, None when receipt is missing, or a sanitized error string."""
    has_receipt = "receipt" in row
    has_payload = "receipt_payload" in row
    if has_receipt and has_payload:
        return f"{prefix}: row cannot include both receipt and receipt_payload"

    if has_receipt or has_payload:
        key = "receipt" if has_receipt else "receipt_payload"
        raw_receipt = row[key]
        if raw_receipt is None:
            return None
        if not isinstance(raw_receipt, dict):
            return f"{prefix}: {key} must be a JSON object or null"
        return raw_receipt

    if row.get("status") in _RAW_RESPONSE_STATUSES:
        return None
    return f"{prefix}: missing receipt or receipt_payload field"


def _parse_receipt_items(
    raw_selected: Any,
    prefix: str,
) -> tuple[_AtomicSelection, ...] | str:
    if not isinstance(raw_selected, list):
        return f"{prefix}: selected must be a JSON array"

    items: list[_AtomicSelection] = []
    for index, raw_item in enumerate(raw_selected):
        if not isinstance(raw_item, dict):
            return f"{prefix}: selected item {index} must be a JSON object"
        kind = raw_item.get("kind")
        if not _is_nonempty_trimmed_str(kind):
            return f"{prefix}: selected item {index} is missing a valid kind"
        if kind != ATOMIC_MEMORY_KIND:
            continue
        parsed, error = _parse_atomic_item(raw_item, prefix, index)
        if error is not None or parsed is None:
            return error or f"{prefix}: selected item {index} is invalid"
        items.append(parsed)
    return tuple(items)


def _read_jsonl_lines(path: Path, label: str) -> list[tuple[int, bytes]]:
    lines: list[tuple[int, bytes]] = []
    try:
        with path.open("rb") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                line_bytes = raw_line.rstrip(b"\r\n")
                if line_no == 1:
                    line_bytes = line_bytes.removeprefix(b"\xef\xbb\xbf")
                if line_bytes.strip():
                    lines.append((line_no, line_bytes))
    except OSError as exc:
        raise ReceiptAnalysisError.unreadable_file(label) from exc
    return lines


def _record_receipt_metrics(
    memories: dict[MemoryKey, _MemoryAccumulator],
    receipt_id: str,
    items: tuple[_AtomicSelection, ...],
) -> tuple[int, int]:
    """Update accumulators for one deduplicated receipt and return (rendered_bytes, truncated_count)."""
    receipt_bytes = 0
    receipt_truncated = 0
    for item in items:
        key: MemoryKey = (item.source_scope_id, item.artifact_id)
        mem = memories.get(key)
        if mem is None:
            mem = _MemoryAccumulator()
            memories[key] = mem
        mem.selection_count += 1
        mem.receipt_ids.add(receipt_id)
        mem.rendered_bytes += item.rendered_bytes
        if item.truncated:
            mem.truncated_count += 1
            receipt_truncated += 1

        rev = mem.revisions.get(item.revision)
        if rev is None:
            rev = _RevisionAccumulator()
            mem.revisions[item.revision] = rev
        rev.selection_count += 1
        rev.receipt_ids.add(receipt_id)
        rev.rendered_bytes += item.rendered_bytes
        if item.truncated:
            rev.truncated_count += 1
        receipt_bytes += item.rendered_bytes
    return receipt_bytes, receipt_truncated


def _parse_row(raw_line: bytes, prefix: str) -> _ParsedRow:
    """Parse one non-empty binary JSONL line into a typed receipt row or sanitized error."""
    try:
        decoded_line = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return _ParseError(scope_id=None, message=f"{prefix}: invalid UTF-8")

    try:
        parsed = json.loads(decoded_line, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        return _ParseError(scope_id=None, message=f"{prefix}: invalid JSON")

    if not isinstance(parsed, dict):
        return _ParseError(scope_id=None, message=f"{prefix}: row must be a JSON object")

    request_scope_id = parsed.get("scope_id")
    if not _is_nonempty_trimmed_str(request_scope_id):
        return _ParseError(scope_id=None, message=f"{prefix}: missing or invalid scope_id")

    container = _extract_receipt_container(parsed, prefix)
    if isinstance(container, str):
        return _ParseError(scope_id=request_scope_id, message=container)
    if container is None:
        return _MissingReceiptRow(scope_id=request_scope_id)

    receipt_id = container.get("receipt_id")
    if not _is_nonempty_trimmed_str(receipt_id):
        return _ParseError(scope_id=request_scope_id, message=f"{prefix}: missing or invalid receipt_id")

    items = _parse_receipt_items(container.get("selected"), prefix)
    if isinstance(items, str):
        return _ParseError(scope_id=request_scope_id, message=items)

    return _ValidReceiptRow(
        scope_id=request_scope_id,
        receipt_id=receipt_id,
        canonical=_CanonicalReceipt(request_scope_id=request_scope_id, items=items),
    )


@dataclass
class _WindowState:
    label: str
    issues: list[str] = field(default_factory=list)
    request_scope_id: str | None = None
    scope_first_line: int = 0
    seen_receipts: dict[str, tuple[_CanonicalReceipt, int]] = field(default_factory=dict)
    memories: dict[MemoryKey, _MemoryAccumulator] = field(default_factory=dict)
    measured_request_count: int = 0
    empty_selection_request_count: int = 0
    missing_receipt_count: int = 0
    duplicate_receipt_count: int = 0
    total_selection_count: int = 0
    total_rendered_bytes: int = 0
    total_truncated_count: int = 0

    def check_request_scope(self, row_scope: str | None, line_no: int, prefix: str) -> bool:
        if row_scope is None:
            return True
        if self.request_scope_id is None:
            self.request_scope_id = row_scope
            self.scope_first_line = line_no
            return True
        if row_scope != self.request_scope_id:
            self.issues.append(f"{prefix}: request scope_id does not match line {self.scope_first_line}")
            return False
        return True

    def ingest_line(self, line_no: int, raw_line: bytes) -> None:
        prefix = f"{self.label} line {line_no}"
        outcome = _parse_row(raw_line, prefix)
        if not self.check_request_scope(outcome.scope_id, line_no, prefix):
            return
        if isinstance(outcome, _ParseError):
            self.issues.append(outcome.message)
            return
        if isinstance(outcome, _MissingReceiptRow):
            self.missing_receipt_count += 1
            return
        self._ingest_receipt(line_no, prefix, outcome.receipt_id, outcome.canonical)

    def _ingest_receipt(self, line_no: int, prefix: str, receipt_id: str, canonical: _CanonicalReceipt) -> None:
        existing = self.seen_receipts.get(receipt_id)
        if existing is not None:
            existing_canonical, first_line = existing
            if existing_canonical != canonical:
                self.issues.append(f"{prefix}: conflicting duplicate receipt_id (first seen at line {first_line})")
            else:
                self.duplicate_receipt_count += 1
            return

        self.seen_receipts[receipt_id] = (canonical, line_no)
        self.measured_request_count += 1
        if not canonical.items:
            self.empty_selection_request_count += 1
            return

        self.total_selection_count += len(canonical.items)
        added_bytes, added_truncated = _record_receipt_metrics(self.memories, receipt_id, canonical.items)
        self.total_rendered_bytes += added_bytes
        self.total_truncated_count += added_truncated


def _load_window(path: Path, label: str) -> _ParsedWindow:
    lines = _read_jsonl_lines(path, label)
    if not lines:
        raise ReceiptAnalysisError.empty_window(label)

    state = _WindowState(label=label)
    for line_no, raw_line in lines:
        state.ingest_line(line_no, raw_line)

    request_scope_id = state.request_scope_id
    if state.issues or request_scope_id is None:
        raise ReceiptAnalysisError(tuple(state.issues))

    return _ParsedWindow(
        label=label,
        request_scope_id=request_scope_id,
        total_rows=len(lines),
        measured_request_count=state.measured_request_count,
        empty_selection_request_count=state.empty_selection_request_count,
        missing_receipt_count=state.missing_receipt_count,
        duplicate_receipt_count=state.duplicate_receipt_count,
        total_selection_count=state.total_selection_count,
        total_rendered_bytes=state.total_rendered_bytes,
        total_truncated_count=state.total_truncated_count,
        memories=state.memories,
    )


def _share_fraction(rendered_bytes: int, total_rendered_bytes: int) -> Fraction | None:
    if total_rendered_bytes == 0:
        return None
    return Fraction(rendered_bytes * 100, total_rendered_bytes)


def _round_share(value: Fraction | None) -> float | None:
    if value is None:
        return None
    rounded = float(round(value, _SHARE_ROUND_DIGITS))
    return 0.0 if rounded == 0.0 else rounded


def _assign_aliases(windows: tuple[_ParsedWindow, ...]) -> tuple[dict[str, str], dict[MemoryKey, str]]:
    """Assign deterministic, symmetric, order-independent aliases across one or two windows."""
    request_scope_id = windows[0].request_scope_id
    scope_aliases: dict[str, str] = {request_scope_id: "scope-1"}
    scope_ranks: dict[str, int] = {request_scope_id: 1}

    scope_totals: dict[str, tuple[int, int, int]] = {}
    memory_totals: dict[MemoryKey, tuple[int, int, int]] = {}
    for window in windows:
        for key, acc in window.memories.items():
            prev_m_bytes, prev_m_sel, prev_m_req = memory_totals.get(key, (0, 0, 0))
            memory_totals[key] = (
                prev_m_bytes + acc.rendered_bytes,
                prev_m_sel + acc.selection_count,
                prev_m_req + len(acc.receipt_ids),
            )
            source_scope_id = key[0]
            if source_scope_id == request_scope_id:
                continue
            prev_s_bytes, prev_s_sel, prev_s_req = scope_totals.get(source_scope_id, (0, 0, 0))
            scope_totals[source_scope_id] = (
                prev_s_bytes + acc.rendered_bytes,
                prev_s_sel + acc.selection_count,
                prev_s_req + len(acc.receipt_ids),
            )

    sorted_other_scopes = sorted(
        scope_totals,
        key=lambda sid: (-scope_totals[sid][0], -scope_totals[sid][1], -scope_totals[sid][2], sid),
    )
    for index, source_scope_id in enumerate(sorted_other_scopes, start=2):
        scope_aliases[source_scope_id] = f"scope-{index}"
        scope_ranks[source_scope_id] = index

    sorted_memories = sorted(
        memory_totals,
        key=lambda key: (
            -memory_totals[key][0],
            -memory_totals[key][1],
            -memory_totals[key][2],
            scope_ranks[key[0]],
            key[1],
        ),
    )
    memory_aliases = {key: f"memory-{index}" for index, key in enumerate(sorted_memories, start=1)}
    return scope_aliases, memory_aliases


def _build_window_report(
    window: _ParsedWindow,
    scope_aliases: dict[str, str],
    memory_aliases: dict[MemoryKey, str],
) -> WindowReport:
    memory_stats_list: list[MemoryStats] = []
    unique_revision_count = 0

    for key, acc in window.memories.items():
        revisions = tuple(
            RevisionStats(
                revision=rev_num,
                selection_count=rev_acc.selection_count,
                distinct_request_count=len(rev_acc.receipt_ids),
                rendered_bytes=rev_acc.rendered_bytes,
                byte_share_pct=_round_share(_share_fraction(rev_acc.rendered_bytes, window.total_rendered_bytes)),
                truncated_count=rev_acc.truncated_count,
            )
            for rev_num, rev_acc in sorted(acc.revisions.items())
        )
        unique_revision_count += len(revisions)
        memory_stats_list.append(
            MemoryStats(
                memory_alias=memory_aliases[key],
                source_scope_alias=scope_aliases[key[0]],
                selection_count=acc.selection_count,
                distinct_request_count=len(acc.receipt_ids),
                rendered_bytes=acc.rendered_bytes,
                byte_share_pct=_round_share(_share_fraction(acc.rendered_bytes, window.total_rendered_bytes)),
                truncated_count=acc.truncated_count,
                revisions=revisions,
            )
        )

    byte_share_available = window.total_rendered_bytes > 0
    by_selection = tuple(
        sorted(
            memory_stats_list,
            key=lambda m: (
                -m.selection_count,
                -m.distinct_request_count,
                -m.rendered_bytes,
                _alias_index(m.memory_alias),
            ),
        )
    )
    by_bytes = (
        tuple(
            sorted(
                memory_stats_list,
                key=lambda m: (
                    -m.rendered_bytes,
                    -m.selection_count,
                    -m.distinct_request_count,
                    _alias_index(m.memory_alias),
                ),
            )
        )
        if byte_share_available
        else ()
    )
    canonical_memories = tuple(sorted(memory_stats_list, key=lambda m: _alias_index(m.memory_alias)))

    return WindowReport(
        label=window.label,
        request_scope_alias=scope_aliases[window.request_scope_id],
        total_rows=window.total_rows,
        measured_request_count=window.measured_request_count,
        empty_selection_request_count=window.empty_selection_request_count,
        missing_receipt_count=window.missing_receipt_count,
        duplicate_receipt_count=window.duplicate_receipt_count,
        total_selection_count=window.total_selection_count,
        total_rendered_bytes=window.total_rendered_bytes,
        total_truncated_count=window.total_truncated_count,
        unique_memory_count=len(canonical_memories),
        unique_revision_count=unique_revision_count,
        byte_share_available=byte_share_available,
        top_by_selection_count=by_selection[:TOP_N_LIMIT],
        top_by_byte_share=by_bytes[:TOP_N_LIMIT],
        memories=canonical_memories,
    )


def _snapshot_from_acc(
    acc: _MemoryAccumulator | _RevisionAccumulator | None,
    total_rendered_bytes: int,
) -> tuple[MetricSnapshot, Fraction | None]:
    if acc is None:
        share = _share_fraction(0, total_rendered_bytes)
        return (
            MetricSnapshot(
                selection_count=0,
                distinct_request_count=0,
                rendered_bytes=0,
                byte_share_pct=_round_share(share),
                truncated_count=0,
            ),
            share,
        )
    share = _share_fraction(acc.rendered_bytes, total_rendered_bytes)
    return (
        MetricSnapshot(
            selection_count=acc.selection_count,
            distinct_request_count=len(acc.receipt_ids),
            rendered_bytes=acc.rendered_bytes,
            byte_share_pct=_round_share(share),
            truncated_count=acc.truncated_count,
        ),
        share,
    )


def _presence(in_w1: bool, in_w2: bool) -> Presence:
    if in_w1 and in_w2:
        return "both"
    return "window_1_only" if in_w1 else "window_2_only"


def _share_pp_delta(share_1: Fraction | None, share_2: Fraction | None) -> float | None:
    if share_1 is None or share_2 is None:
        return None
    return _round_share(share_2 - share_1)


def _build_revision_comparisons(
    acc_1: _MemoryAccumulator | None,
    acc_2: _MemoryAccumulator | None,
    total_1: int,
    total_2: int,
) -> tuple[RevisionComparison, ...]:
    revs_1 = acc_1.revisions if acc_1 is not None else {}
    revs_2 = acc_2.revisions if acc_2 is not None else {}
    all_revs = sorted(set(revs_1) | set(revs_2))
    comparisons: list[RevisionComparison] = []
    for rev in all_revs:
        r1 = revs_1.get(rev)
        r2 = revs_2.get(rev)
        snap_1, share_1 = _snapshot_from_acc(r1, total_1)
        snap_2, share_2 = _snapshot_from_acc(r2, total_2)
        comparisons.append(
            RevisionComparison(
                revision=rev,
                presence=_presence(r1 is not None, r2 is not None),
                window_1=snap_1,
                window_2=snap_2,
                selection_count_delta=snap_2.selection_count - snap_1.selection_count,
                distinct_request_count_delta=snap_2.distinct_request_count - snap_1.distinct_request_count,
                rendered_bytes_delta=snap_2.rendered_bytes - snap_1.rendered_bytes,
                byte_share_pp_delta=_share_pp_delta(share_1, share_2),
                truncated_count_delta=snap_2.truncated_count - snap_1.truncated_count,
            )
        )
    return tuple(comparisons)


def _build_comparison_report(
    w1: _ParsedWindow,
    w2: _ParsedWindow,
    scope_aliases: dict[str, str],
    memory_aliases: dict[MemoryKey, str],
) -> ComparisonReport:
    all_keys = set(w1.memories) | set(w2.memories)
    entries: list[MemoryComparison] = []
    for key in all_keys:
        acc_1 = w1.memories.get(key)
        acc_2 = w2.memories.get(key)
        snap_1, share_1 = _snapshot_from_acc(acc_1, w1.total_rendered_bytes)
        snap_2, share_2 = _snapshot_from_acc(acc_2, w2.total_rendered_bytes)
        entries.append(
            MemoryComparison(
                memory_alias=memory_aliases[key],
                source_scope_alias=scope_aliases[key[0]],
                presence=_presence(acc_1 is not None, acc_2 is not None),
                window_1=snap_1,
                window_2=snap_2,
                selection_count_delta=snap_2.selection_count - snap_1.selection_count,
                distinct_request_count_delta=snap_2.distinct_request_count - snap_1.distinct_request_count,
                rendered_bytes_delta=snap_2.rendered_bytes - snap_1.rendered_bytes,
                byte_share_pp_delta=_share_pp_delta(share_1, share_2),
                truncated_count_delta=snap_2.truncated_count - snap_1.truncated_count,
                revisions=_build_revision_comparisons(acc_1, acc_2, w1.total_rendered_bytes, w2.total_rendered_bytes),
            )
        )

    ordered = tuple(
        sorted(
            entries,
            key=lambda e: (-abs(e.rendered_bytes_delta), -abs(e.selection_count_delta), _alias_index(e.memory_alias)),
        )
    )
    window_1_only = tuple(e for e in ordered if e.presence == "window_1_only")
    window_2_only = tuple(e for e in ordered if e.presence == "window_2_only")

    summary = ComparisonSummary(
        measured_request_count_delta=w2.measured_request_count - w1.measured_request_count,
        empty_selection_request_count_delta=w2.empty_selection_request_count - w1.empty_selection_request_count,
        missing_receipt_count_delta=w2.missing_receipt_count - w1.missing_receipt_count,
        total_selection_count_delta=w2.total_selection_count - w1.total_selection_count,
        total_rendered_bytes_delta=w2.total_rendered_bytes - w1.total_rendered_bytes,
        total_truncated_count_delta=w2.total_truncated_count - w1.total_truncated_count,
    )

    return ComparisonReport(
        baseline_label=w1.label,
        comparison_label=w2.label,
        request_scope_alias=scope_aliases[w1.request_scope_id],
        byte_share_comparison_available=w1.total_rendered_bytes > 0 and w2.total_rendered_bytes > 0,
        summary=summary,
        entries=ordered,
        window_1_only=window_1_only,
        window_2_only=window_2_only,
    )


def analyze_window(window_path: Path, *, label: str = "window-1") -> Report:
    """Analyze a single JSONL receipt window offline."""
    parsed = _load_window(window_path, label)
    scope_aliases, memory_aliases = _assign_aliases((parsed,))
    window_report = _build_window_report(parsed, scope_aliases, memory_aliases)
    return Report(
        schema_version=REPORT_SCHEMA_VERSION,
        mode="single_window",
        request_scope_alias=window_report.request_scope_alias,
        limitations=LIMITATION_STATEMENTS,
        windows=(window_report,),
        comparison=None,
    )


def analyze_windows(
    window_1_path: Path,
    window_2_path: Path,
    *,
    label_1: str = "window-1",
    label_2: str = "window-2",
) -> Report:
    """Analyze and compare two JSONL receipt windows for the same request Scope."""
    if label_1 == label_2:
        raise ReceiptAnalysisError.duplicate_window_labels()
    parsed_1 = _load_window(window_1_path, label_1)
    parsed_2 = _load_window(window_2_path, label_2)
    if parsed_1.request_scope_id != parsed_2.request_scope_id:
        raise ReceiptAnalysisError.mismatched_window_scopes(label_1, label_2)

    scope_aliases, memory_aliases = _assign_aliases((parsed_1, parsed_2))
    report_1 = _build_window_report(parsed_1, scope_aliases, memory_aliases)
    report_2 = _build_window_report(parsed_2, scope_aliases, memory_aliases)
    comparison = _build_comparison_report(parsed_1, parsed_2, scope_aliases, memory_aliases)
    return Report(
        schema_version=REPORT_SCHEMA_VERSION,
        mode="two_window_comparison",
        request_scope_alias=report_1.request_scope_alias,
        limitations=LIMITATION_STATEMENTS,
        windows=(report_1, report_2),
        comparison=comparison,
    )
