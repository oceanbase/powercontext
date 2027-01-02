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

"""Offline analysis of repeated Atomic Memory selections and byte shares from prepare receipts."""

from __future__ import annotations

from .analyze import (
    AtomicSelection,
    LoadedWindow,
    MemoryComparison,
    MemoryStats,
    NormalizedReceipt,
    ReceiptReportError,
    RevisionComparison,
    RevisionStats,
    SelectionReport,
    WindowComparison,
    WindowReport,
    analyze_windows,
    load_window,
)
from .report import NON_CLAIMS, REPORT_SCHEMA_VERSION, render_json, render_markdown, report_payload, write_reports

__all__ = [
    "NON_CLAIMS",
    "REPORT_SCHEMA_VERSION",
    "AtomicSelection",
    "LoadedWindow",
    "MemoryComparison",
    "MemoryStats",
    "NormalizedReceipt",
    "ReceiptReportError",
    "RevisionComparison",
    "RevisionStats",
    "SelectionReport",
    "WindowComparison",
    "WindowReport",
    "analyze_windows",
    "load_window",
    "render_json",
    "render_markdown",
    "report_payload",
    "write_reports",
]
