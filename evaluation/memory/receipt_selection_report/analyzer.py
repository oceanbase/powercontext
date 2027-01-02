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

"""Pure-stdlib parser, validator, aggregator, and comparator for prepare receipts."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPORT_SCHEMA_VERSION = "powercontext.memory-receipt-selection-report.v1"
TOP_LIMIT = 10
LIMITATIONS: tuple[str, ...] = (
    "These measurements report observed Atomic Memory selections and rendered UTF-8 bytes only.",
    "They cannot establish recall relevance, delivery to an agent, or actual token savings.",
)


class AnalysisError(ValueError):
    """Safe, content-free error raised for malformed JSONL rows, conflicts, or Scope mismatches."""


@dataclass(frozen=True)
class SelectionRecord:
    """Validated Atomic Memory selection item."""

    source_scope_id: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool


@dataclass(frozen=True)
class ParsedReceipt:
    """One deduplicated request row in a window."""

    request_scope_id: str
    receipt_id: str
    selections: tuple[SelectionRecord, ...]


@dataclass(frozen=True)
class ParsedWindow:
    """Validated contents of one JSONL observation window."""

    label: str
    request_scope_id: str | None
    total_rows: int
    duplicate_rows_skipped: int
    missing_receipts: int
    receipts: tuple[ParsedReceipt, ...]


@dataclass(frozen=True)
class RevisionEntry:
    """Aggregated counts and bytes for one exact Atomic Memory revision."""

    revision: int
    selections: int
    distinct_requests: int
    rendered_bytes: int
    truncated_selections: int
    byte_share_pct: float | None


@dataclass(frozen=True)
class MemoryEntry:
    """Aggregated counts, bytes, and per-revision breakdown for one aliased memory."""

    memory_alias: str
    source_scope_alias: str
    selections: int
    distinct_requests: int
    rendered_bytes: int
    truncated_selections: int
    byte_share_pct: float | None
    revisions: tuple[RevisionEntry, ...]


@dataclass(frozen=True)
class WindowAnalysis:
    """Complete aggregated statistics and top-10 rankings for one window."""

    label: str
    request_scope_alias: str | None
    total_rows: int
    duplicate_rows_skipped: int
    missing_receipts: int
    measured_requests: int
    empty_atomic_requests: int
    total_selections: int
    total_rendered_bytes: int
    total_truncated_selections: int
    byte_share_available: bool
    entries: tuple[MemoryEntry, ...]
    top_by_selections: tuple[MemoryEntry, ...]
    top_by_byte_share: tuple[MemoryEntry, ...]


@dataclass(frozen=True)
class ComparisonEntry:
    """Two-window delta for one aliased Atomic Memory."""

    memory_alias: str
    source_scope_alias: str
    presence: str
    window_1_selections: int
    window_2_selections: int
    delta_selections: int
    window_1_distinct_requests: int
    window_2_distinct_requests: int
    delta_distinct_requests: int
    window_1_rendered_bytes: int
    window_2_rendered_bytes: int
    delta_rendered_bytes: int
    window_1_truncated_selections: int
    window_2_truncated_selections: int
    delta_truncated_selections: int
    window_1_byte_share_pct: float | None
    window_2_byte_share_pct: float | None
    delta_byte_share_pp: float | None


@dataclass(frozen=True)
class ReportAnalysis:
    """Single source of truth for both JSON and Markdown reports."""

    schema_version: str
    request_scope_alias: str | None
    window_1: WindowAnalysis
    window_2: WindowAnalysis | None
    comparison: tuple[ComparisonEntry, ...]
    window_1_only_aliases: tuple[str, ...]
    window_2_only_aliases: tuple[str, ...]
    limitations: tuple[str, ...] = LIMITATIONS


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _parse_selection(item: object, *, label: str, line_number: int) -> SelectionRecord | None:
    if not isinstance(item, dict):
        raise AnalysisError(f"{label} line {line_number}: selected item must be a JSON object")  # noqa: TRY003
    kind = item.get("kind")
    if not isinstance(kind, str) or not kind:
        raise AnalysisError(f"{label} line {line_number}: selected item is missing a valid kind")  # noqa: TRY003
    if kind != "atomic-memory":
        return None
    address = item.get("artifact_address")
    if not isinstance(address, dict):
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: atomic-memory item is missing artifact_address"
        )
    source_scope = _non_empty_str(address.get("scope_id"))
    artifact = address.get("artifact")
    if source_scope is None or not isinstance(artifact, dict):
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: atomic-memory item has invalid artifact_address fields"
        )
    family = artifact.get("family")
    artifact_id = _non_empty_str(artifact.get("artifact_id"))
    revision = artifact.get("revision")
    if family != "atomic-memory" or artifact_id is None or type(revision) is not int or revision < 1:
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: atomic-memory item has invalid artifact identity"
        )
    rendered_bytes = item.get("rendered_bytes")
    truncated = item.get("truncated")
    if type(rendered_bytes) is not int or rendered_bytes < 0 or type(truncated) is not bool:
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: atomic-memory item has invalid rendered_bytes or truncated field"
        )
    return SelectionRecord(
        source_scope_id=source_scope,
        artifact_id=artifact_id,
        revision=revision,
        rendered_bytes=rendered_bytes,
        truncated=truncated,
    )


def _extract_receipt_object(row: dict[str, Any], *, label: str, line_number: int) -> tuple[bool, object]:
    has_receipt = "receipt" in row
    has_payload = "receipt_payload" in row
    if has_receipt == has_payload:
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: row must contain exactly one of receipt or receipt_payload"
        )
    return True, row["receipt"] if has_receipt else row["receipt_payload"]


def _parse_window_line(raw_line: str, *, label: str, line_number: int) -> tuple[str, ParsedReceipt | None]:
    try:
        parsed = json.loads(raw_line)
    except json.JSONDecodeError as error:
        raise AnalysisError(f"{label} line {line_number}: malformed JSON row") from error  # noqa: TRY003
    if not isinstance(parsed, dict):
        raise AnalysisError(f"{label} line {line_number}: row must be a JSON object")  # noqa: TRY003
    request_scope = _non_empty_str(parsed.get("scope_id"))
    if request_scope is None:
        raise AnalysisError(f"{label} line {line_number}: row is missing a valid scope_id")  # noqa: TRY003
    _, receipt_obj = _extract_receipt_object(parsed, label=label, line_number=line_number)
    if receipt_obj is None:
        return request_scope, None
    if not isinstance(receipt_obj, dict):
        raise AnalysisError(f"{label} line {line_number}: receipt field must be an object or null")  # noqa: TRY003
    receipt_id = _non_empty_str(receipt_obj.get("receipt_id"))
    selected_raw = receipt_obj.get("selected")
    if receipt_id is None or not isinstance(selected_raw, list):
        raise AnalysisError(  # noqa: TRY003
            f"{label} line {line_number}: receipt is missing valid receipt_id or selected list"
        )
    selections: list[SelectionRecord] = []
    for item in selected_raw:
        record = _parse_selection(item, label=label, line_number=line_number)
        if record is not None:
            selections.append(record)
    return request_scope, ParsedReceipt(
        request_scope_id=request_scope,
        receipt_id=receipt_id,
        selections=tuple(selections),
    )


def load_window(path: Path, *, label: str) -> ParsedWindow:
    """Read and validate one JSONL observation window without echoing raw contents on errors."""
    try:
        with path.open("rb") as source:
            return _parse_window_lines(source, label=label)
    except OSError as error:
        raise AnalysisError(f"{label}: unable to read UTF-8 JSONL input file") from error  # noqa: TRY003


def parse_window_text(content: str, *, label: str) -> ParsedWindow:
    """Parse JSONL window text, deduplicating identical receipts and rejecting conflicts."""
    return _parse_window_lines(content.split("\n"), label=label)


def _parse_window_lines(lines: Iterable[str | bytes], *, label: str) -> ParsedWindow:
    total_rows = 0
    duplicate_rows_skipped = 0
    missing_receipts = 0
    request_scope_id: str | None = None
    seen_receipts: dict[str, ParsedReceipt] = {}
    ordered_receipts: list[ParsedReceipt] = []

    for line_number, line in enumerate(lines, start=1):
        try:
            raw_line = line.decode("utf-8") if isinstance(line, bytes) else line
        except UnicodeDecodeError as error:
            raise AnalysisError(f"{label} line {line_number}: invalid UTF-8") from error  # noqa: TRY003
        if not raw_line.strip():
            continue
        total_rows += 1
        row_scope, receipt = _parse_window_line(raw_line, label=label, line_number=line_number)
        if request_scope_id is None:
            request_scope_id = row_scope
        elif row_scope != request_scope_id:
            raise AnalysisError(f"{label} line {line_number}: mismatched request Scope within window")  # noqa: TRY003
        if receipt is None:
            missing_receipts += 1
            continue
        existing = seen_receipts.get(receipt.receipt_id)
        if existing is not None:
            if existing != receipt:
                raise AnalysisError(  # noqa: TRY003
                    f"{label} line {line_number}: conflicting duplicate receipt_id"
                )
            duplicate_rows_skipped += 1
            continue
        seen_receipts[receipt.receipt_id] = receipt
        ordered_receipts.append(receipt)

    return ParsedWindow(
        label=label,
        request_scope_id=request_scope_id,
        total_rows=total_rows,
        duplicate_rows_skipped=duplicate_rows_skipped,
        missing_receipts=missing_receipts,
        receipts=tuple(ordered_receipts),
    )


def _compute_share(part: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round((part / total) * 100.0, 6)


def _build_aliases(
    window_1: ParsedWindow,
    window_2: ParsedWindow | None,
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    request_scope = window_1.request_scope_id or (None if window_2 is None else window_2.request_scope_id)
    source_scopes: set[str] = set()
    memory_keys: set[tuple[str, str]] = set()
    windows = [window_1] if window_2 is None else [window_1, window_2]
    for window in windows:
        for receipt in window.receipts:
            for item in receipt.selections:
                source_scopes.add(item.source_scope_id)
                memory_keys.add((item.source_scope_id, item.artifact_id))
    scope_aliases: dict[str, str] = {}
    if request_scope is not None:
        scope_aliases[request_scope] = "S1"
    for raw_scope in sorted(source_scopes):
        if raw_scope not in scope_aliases:
            scope_aliases[raw_scope] = f"S{len(scope_aliases) + 1}"
    memory_aliases: dict[tuple[str, str], str] = {}
    for index, key in enumerate(sorted(memory_keys), start=1):
        memory_aliases[key] = f"M{index}"
    return scope_aliases, memory_aliases


def _aggregate_window(
    window: ParsedWindow,
    *,
    scope_aliases: dict[str, str],
    memory_aliases: dict[tuple[str, str], str],
) -> WindowAnalysis:
    total_selections = 0
    total_rendered_bytes = 0
    total_truncated_selections = 0
    empty_atomic_requests = 0

    mem_selections: dict[tuple[str, str], int] = defaultdict(int)
    mem_bytes: dict[tuple[str, str], int] = defaultdict(int)
    mem_truncated: dict[tuple[str, str], int] = defaultdict(int)
    mem_requests: dict[tuple[str, str], set[str]] = defaultdict(set)

    rev_selections: dict[tuple[str, str, int], int] = defaultdict(int)
    rev_bytes: dict[tuple[str, str, int], int] = defaultdict(int)
    rev_truncated: dict[tuple[str, str, int], int] = defaultdict(int)
    rev_requests: dict[tuple[str, str, int], set[str]] = defaultdict(set)

    for receipt in window.receipts:
        if not receipt.selections:
            empty_atomic_requests += 1
            continue
        for item in receipt.selections:
            mem_key = (item.source_scope_id, item.artifact_id)
            rev_key = (item.source_scope_id, item.artifact_id, item.revision)
            total_selections += 1
            total_rendered_bytes += item.rendered_bytes
            if item.truncated:
                total_truncated_selections += 1
                mem_truncated[mem_key] += 1
                rev_truncated[rev_key] += 1
            mem_selections[mem_key] += 1
            mem_bytes[mem_key] += item.rendered_bytes
            mem_requests[mem_key].add(receipt.receipt_id)
            rev_selections[rev_key] += 1
            rev_bytes[rev_key] += item.rendered_bytes
            rev_requests[rev_key].add(receipt.receipt_id)

    revisions_by_memory: dict[tuple[str, str], list[int]] = defaultdict(list)
    for src, art, rev in sorted(rev_selections):
        revisions_by_memory[(src, art)].append(rev)

    entries: list[MemoryEntry] = []
    for mem_key in sorted(mem_selections, key=lambda key: memory_aliases[key]):
        rev_entries = tuple(
            RevisionEntry(
                revision=rev,
                selections=rev_selections[(mem_key[0], mem_key[1], rev)],
                distinct_requests=len(rev_requests[(mem_key[0], mem_key[1], rev)]),
                rendered_bytes=rev_bytes[(mem_key[0], mem_key[1], rev)],
                truncated_selections=rev_truncated[(mem_key[0], mem_key[1], rev)],
                byte_share_pct=_compute_share(rev_bytes[(mem_key[0], mem_key[1], rev)], total_rendered_bytes),
            )
            for rev in revisions_by_memory[mem_key]
        )
        entries.append(
            MemoryEntry(
                memory_alias=memory_aliases[mem_key],
                source_scope_alias=scope_aliases[mem_key[0]],
                selections=mem_selections[mem_key],
                distinct_requests=len(mem_requests[mem_key]),
                rendered_bytes=mem_bytes[mem_key],
                truncated_selections=mem_truncated[mem_key],
                byte_share_pct=_compute_share(mem_bytes[mem_key], total_rendered_bytes),
                revisions=rev_entries,
            )
        )

    top_by_selections = tuple(
        sorted(
            entries,
            key=lambda entry: (-entry.selections, -entry.rendered_bytes, -entry.distinct_requests, entry.memory_alias),
        )[:TOP_LIMIT]
    )
    top_by_byte_share = tuple(
        sorted(
            entries,
            key=lambda entry: (-entry.rendered_bytes, -entry.selections, -entry.distinct_requests, entry.memory_alias),
        )[:TOP_LIMIT]
    )
    request_alias = None if window.request_scope_id is None else scope_aliases[window.request_scope_id]
    return WindowAnalysis(
        label=window.label,
        request_scope_alias=request_alias,
        total_rows=window.total_rows,
        duplicate_rows_skipped=window.duplicate_rows_skipped,
        missing_receipts=window.missing_receipts,
        measured_requests=len(window.receipts),
        empty_atomic_requests=empty_atomic_requests,
        total_selections=total_selections,
        total_rendered_bytes=total_rendered_bytes,
        total_truncated_selections=total_truncated_selections,
        byte_share_available=total_rendered_bytes > 0,
        entries=tuple(entries),
        top_by_selections=top_by_selections,
        top_by_byte_share=top_by_byte_share,
    )


def _compare_windows(
    analysis_1: WindowAnalysis,
    analysis_2: WindowAnalysis,
) -> tuple[tuple[ComparisonEntry, ...], tuple[str, ...], tuple[str, ...]]:
    by_alias_1 = {entry.memory_alias: entry for entry in analysis_1.entries}
    by_alias_2 = {entry.memory_alias: entry for entry in analysis_2.entries}
    all_aliases = sorted(set(by_alias_1) | set(by_alias_2))
    rows: list[ComparisonEntry] = []
    only_1: list[str] = []
    only_2: list[str] = []
    for alias in all_aliases:
        e1 = by_alias_1.get(alias)
        e2 = by_alias_2.get(alias)
        if e1 is not None and e2 is None:
            presence = "window_1_only"
            only_1.append(alias)
        elif e1 is None and e2 is not None:
            presence = "window_2_only"
            only_2.append(alias)
        else:
            presence = "both"
        if e1 is not None:
            source_alias = e1.source_scope_alias
        elif e2 is not None:
            source_alias = e2.source_scope_alias
        else:
            continue
        w1_sel = 0 if e1 is None else e1.selections
        w2_sel = 0 if e2 is None else e2.selections
        w1_req = 0 if e1 is None else e1.distinct_requests
        w2_req = 0 if e2 is None else e2.distinct_requests
        w1_bytes = 0 if e1 is None else e1.rendered_bytes
        w2_bytes = 0 if e2 is None else e2.rendered_bytes
        w1_trunc = 0 if e1 is None else e1.truncated_selections
        w2_trunc = 0 if e2 is None else e2.truncated_selections
        w1_share: float | None = (0.0 if analysis_1.byte_share_available else None) if e1 is None else e1.byte_share_pct
        w2_share: float | None = (0.0 if analysis_2.byte_share_available else None) if e2 is None else e2.byte_share_pct
        delta_pp = None if w1_share is None or w2_share is None else round(w2_share - w1_share, 6)
        rows.append(
            ComparisonEntry(
                memory_alias=alias,
                source_scope_alias=source_alias,
                presence=presence,
                window_1_selections=w1_sel,
                window_2_selections=w2_sel,
                delta_selections=w2_sel - w1_sel,
                window_1_distinct_requests=w1_req,
                window_2_distinct_requests=w2_req,
                delta_distinct_requests=w2_req - w1_req,
                window_1_rendered_bytes=w1_bytes,
                window_2_rendered_bytes=w2_bytes,
                delta_rendered_bytes=w2_bytes - w1_bytes,
                window_1_truncated_selections=w1_trunc,
                window_2_truncated_selections=w2_trunc,
                delta_truncated_selections=w2_trunc - w1_trunc,
                window_1_byte_share_pct=w1_share,
                window_2_byte_share_pct=w2_share,
                delta_byte_share_pp=delta_pp,
            )
        )
    return tuple(rows), tuple(only_1), tuple(only_2)


def analyze_parsed_windows(window_1: ParsedWindow, window_2: ParsedWindow | None = None) -> ReportAnalysis:
    """Validate cross-window Scope alignment and compute aliased summaries and deltas."""
    if (
        window_2 is not None
        and window_1.request_scope_id is not None
        and window_2.request_scope_id is not None
        and window_1.request_scope_id != window_2.request_scope_id
    ):
        raise AnalysisError("cannot compare windows with mismatched request Scopes")  # noqa: TRY003
    scope_aliases, memory_aliases = _build_aliases(window_1, window_2)
    analysis_1 = _aggregate_window(window_1, scope_aliases=scope_aliases, memory_aliases=memory_aliases)
    analysis_2 = (
        None
        if window_2 is None
        else _aggregate_window(window_2, scope_aliases=scope_aliases, memory_aliases=memory_aliases)
    )
    comparison: tuple[ComparisonEntry, ...] = ()
    only_1: tuple[str, ...] = ()
    only_2: tuple[str, ...] = ()
    if analysis_2 is not None:
        comparison, only_1, only_2 = _compare_windows(analysis_1, analysis_2)
    request_alias = analysis_1.request_scope_alias or (None if analysis_2 is None else analysis_2.request_scope_alias)
    return ReportAnalysis(
        schema_version=REPORT_SCHEMA_VERSION,
        request_scope_alias=request_alias,
        window_1=analysis_1,
        window_2=analysis_2,
        comparison=comparison,
        window_1_only_aliases=only_1,
        window_2_only_aliases=only_2,
    )


def analyze_windows(window_paths: Sequence[Path]) -> ReportAnalysis:
    """Load one or two JSONL receipt files and return the complete aliased analysis."""
    if len(window_paths) not in {1, 2}:
        raise AnalysisError("expected one or two JSONL window files")  # noqa: TRY003
    window_1 = load_window(window_paths[0], label="window-1")
    window_2 = None if len(window_paths) == 1 else load_window(window_paths[1], label="window-2")
    return analyze_parsed_windows(window_1, window_2)
