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

"""Command-line interface for offline Atomic Memory receipt selection analysis.

Run from the repository root:

    uv run python -m evaluation.memory.receipt_selection \\
        --window evaluation/memory/receipt_selection/fixtures/window-1.jsonl \\
        --compare evaluation/memory/receipt_selection/fixtures/window-2.jsonl \\
        --output /tmp/receipt-selection-report
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if __package__ in {None, ""}:
    sys.path.insert(0, str(_REPO_ROOT))

from evaluation.memory.receipt_selection.analyzer import analyze_window, analyze_windows  # noqa: E402
from evaluation.memory.receipt_selection.models import ReceiptAnalysisError  # noqa: E402
from evaluation.memory.receipt_selection.report import (  # noqa: E402
    render_json,
    render_markdown,
    write_reports,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="receipt-selection",
        description="Analyze repeated Atomic Memory selections and rendered byte share from saved prepare receipts.",
    )
    parser.add_argument(
        "--window",
        type=Path,
        required=True,
        help="Path to the Window 1 (baseline) JSONL file.",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        default=None,
        help="Optional path to the Window 2 JSONL file for two-window comparison.",
    )
    parser.add_argument(
        "--window-label",
        default="window-1",
        help="Display label for Window 1 (default: window-1).",
    )
    parser.add_argument(
        "--compare-label",
        default="window-2",
        help="Display label for Window 2 (default: window-2).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Directory to write report.json and report.md.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional explicit path for the JSON report.",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional explicit path for the Markdown report.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Stdout format when no output file flags are supplied (default: markdown).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.compare is None:
            report = analyze_window(args.window, label=args.window_label)
        else:
            report = analyze_windows(
                args.window,
                args.compare,
                label_1=args.window_label,
                label_2=args.compare_label,
            )
    except ReceiptAnalysisError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.output is not None or args.json_out is not None or args.markdown_out is not None:
        json_path, md_path = write_reports(
            report,
            output_dir=args.output,
            json_out=args.json_out,
            markdown_out=args.markdown_out,
        )
        summary_parts = [f"mode={report.mode}", f"request_scope={report.request_scope_alias}"]
        for window in report.windows:
            summary_parts.append(
                f"{window.label}:measured={window.measured_request_count},"
                f"missing={window.missing_receipt_count},"
                f"selections={window.total_selection_count},"
                f"bytes={window.total_rendered_bytes}"
            )
        print(" ".join(summary_parts))
        if json_path is not None:
            print(f"json_report={json_path}")
        if md_path is not None:
            print(f"markdown_report={md_path}")
        return 0

    if args.format == "json":
        sys.stdout.write(render_json(report))
    else:
        sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
