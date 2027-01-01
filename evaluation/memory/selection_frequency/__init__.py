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

"""Offline analyzer for repeated Atomic Memory selections and context byte share."""

from evaluation.memory.selection_frequency.analyzer import (
    LIMITATION_NOTICE,
    REPORT_SCHEMA,
    AnalysisError,
    AnalysisReport,
    MemoryComparison,
    MemoryStats,
    RevisionComparison,
    RevisionStats,
    WindowComparison,
    WindowSummary,
    analyze_windows,
)
from evaluation.memory.selection_frequency.report import (
    render_json,
    render_markdown,
    report_to_dict,
)

__all__ = [
    "LIMITATION_NOTICE",
    "REPORT_SCHEMA",
    "AnalysisError",
    "AnalysisReport",
    "MemoryComparison",
    "MemoryStats",
    "RevisionComparison",
    "RevisionStats",
    "WindowComparison",
    "WindowSummary",
    "analyze_windows",
    "render_json",
    "render_markdown",
    "report_to_dict",
]
