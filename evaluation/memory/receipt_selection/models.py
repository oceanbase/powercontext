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

"""Immutable data models and sanitized error types for receipt selection analysis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

REPORT_SCHEMA_VERSION = "powercontext.receipt-selection-report.v1"
ATOMIC_MEMORY_KIND = "atomic-memory"
TOP_N_LIMIT = 10

LIMITATION_STATEMENTS: tuple[str, ...] = (
    "Reports observed atomic-memory selections and rendered_bytes from saved preparation receipts only.",
    "These measurements cannot establish relevance, delivery to an agent, or actual token savings.",
)

Presence = Literal["both", "window_1_only", "window_2_only"]


class ReceiptAnalysisError(ValueError):
    """Sanitized validation error that never exposes raw input values, IDs, digests, or content."""

    def __init__(self, issues: tuple[str, ...]) -> None:
        self.issues = issues
        super().__init__("\n".join(issues))

    @classmethod
    def invalid_utf8(cls, label: str) -> ReceiptAnalysisError:
        return cls((f"{label}: input file is not valid UTF-8",))

    @classmethod
    def unreadable_file(cls, label: str) -> ReceiptAnalysisError:
        return cls((f"{label}: input file could not be read",))

    @classmethod
    def empty_window(cls, label: str) -> ReceiptAnalysisError:
        return cls((f"{label}: input contains no receipt rows",))

    @classmethod
    def missing_request_scope(cls, label: str) -> ReceiptAnalysisError:
        return cls((f"{label}: could not determine request scope_id",))

    @classmethod
    def duplicate_window_labels(cls) -> ReceiptAnalysisError:
        return cls(("window labels must be distinct for two-window comparison",))

    @classmethod
    def mismatched_window_scopes(cls, label_1: str, label_2: str) -> ReceiptAnalysisError:
        return cls((
            f"mismatched request scope_id between {label_1} and {label_2}: comparison requires the same request Scope",
        ))


@dataclass(frozen=True)
class RevisionStats:
    """Observed metrics for one exact Atomic Memory revision within a window."""

    revision: int
    selection_count: int
    distinct_request_count: int
    rendered_bytes: int
    byte_share_pct: float | None
    truncated_count: int


@dataclass(frozen=True)
class MemoryStats:
    """Observed metrics for one aliased (source Scope, artifact ID) pair within a window."""

    memory_alias: str
    source_scope_alias: str
    selection_count: int
    distinct_request_count: int
    rendered_bytes: int
    byte_share_pct: float | None
    truncated_count: int
    revisions: tuple[RevisionStats, ...]


@dataclass(frozen=True)
class WindowReport:
    """Aggregated Atomic Memory selection statistics for one observation window."""

    label: str
    request_scope_alias: str
    total_rows: int
    measured_request_count: int
    empty_selection_request_count: int
    missing_receipt_count: int
    duplicate_receipt_count: int
    total_selection_count: int
    total_rendered_bytes: int
    total_truncated_count: int
    unique_memory_count: int
    unique_revision_count: int
    byte_share_available: bool
    top_by_selection_count: tuple[MemoryStats, ...]
    top_by_byte_share: tuple[MemoryStats, ...]
    memories: tuple[MemoryStats, ...]


@dataclass(frozen=True)
class MetricSnapshot:
    """Window-side counts for a compared memory or revision."""

    selection_count: int
    distinct_request_count: int
    rendered_bytes: int
    byte_share_pct: float | None
    truncated_count: int


@dataclass(frozen=True)
class RevisionComparison:
    """Window-2 minus Window-1 delta for one exact revision of an aliased memory."""

    revision: int
    presence: Presence
    window_1: MetricSnapshot
    window_2: MetricSnapshot
    selection_count_delta: int
    distinct_request_count_delta: int
    rendered_bytes_delta: int
    byte_share_pp_delta: float | None
    truncated_count_delta: int


@dataclass(frozen=True)
class MemoryComparison:
    """Window-2 minus Window-1 delta for one aliased (source Scope, artifact ID) entry."""

    memory_alias: str
    source_scope_alias: str
    presence: Presence
    window_1: MetricSnapshot
    window_2: MetricSnapshot
    selection_count_delta: int
    distinct_request_count_delta: int
    rendered_bytes_delta: int
    byte_share_pp_delta: float | None
    truncated_count_delta: int
    revisions: tuple[RevisionComparison, ...]


@dataclass(frozen=True)
class ComparisonSummary:
    """Window-level metric deltas (window 2 minus window 1)."""

    measured_request_count_delta: int
    empty_selection_request_count_delta: int
    missing_receipt_count_delta: int
    total_selection_count_delta: int
    total_rendered_bytes_delta: int
    total_truncated_count_delta: int


@dataclass(frozen=True)
class ComparisonReport:
    """Two-window comparison for one request Scope using consistent aliases."""

    baseline_label: str
    comparison_label: str
    request_scope_alias: str
    byte_share_comparison_available: bool
    summary: ComparisonSummary
    entries: tuple[MemoryComparison, ...]
    window_1_only: tuple[MemoryComparison, ...]
    window_2_only: tuple[MemoryComparison, ...]


@dataclass(frozen=True)
class Report:
    """Complete single-window or two-window offline receipt selection report."""

    schema_version: str
    mode: Literal["single_window", "two_window_comparison"]
    request_scope_alias: str
    limitations: tuple[str, ...]
    windows: tuple[WindowReport, ...]
    comparison: ComparisonReport | None
