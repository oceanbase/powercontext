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

"""Offline analyzer for Atomic Memory selection frequency and rendered byte share."""

from evaluation.memory.receipt_selection.analyzer import analyze_window, analyze_windows
from evaluation.memory.receipt_selection.models import (
    LIMITATION_STATEMENTS,
    REPORT_SCHEMA_VERSION,
    ComparisonReport,
    ComparisonSummary,
    MemoryComparison,
    MemoryStats,
    MetricSnapshot,
    ReceiptAnalysisError,
    Report,
    RevisionComparison,
    RevisionStats,
    WindowReport,
)
from evaluation.memory.receipt_selection.report import render_markdown, report_to_dict, write_reports

__all__ = [
    "LIMITATION_STATEMENTS",
    "REPORT_SCHEMA_VERSION",
    "ComparisonReport",
    "ComparisonSummary",
    "MemoryComparison",
    "MemoryStats",
    "MetricSnapshot",
    "ReceiptAnalysisError",
    "Report",
    "RevisionComparison",
    "RevisionStats",
    "WindowReport",
    "analyze_window",
    "analyze_windows",
    "render_markdown",
    "report_to_dict",
    "write_reports",
]
