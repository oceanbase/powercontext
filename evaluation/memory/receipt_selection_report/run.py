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

"""Run the offline Atomic Memory receipt selection and byte-share report.

    uv run --locked python evaluation/memory/receipt_selection_report/run.py \\
        --window1 evaluation/memory/receipt_selection_report/fixtures/server-demo-window1.jsonl \\
        --window2 evaluation/memory/receipt_selection_report/fixtures/server-demo-window2.jsonl \\
        --output .powercontext/receipt-selection-report
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if __package__ in {None, ""}:
    sys.path.insert(0, str(_REPO_ROOT))

from evaluation.memory.receipt_selection_report.analyze import (  # noqa: E402
    ReceiptReportError,
    analyze_windows,
    load_window,
)
from evaluation.memory.receipt_selection_report.report import (  # noqa: E402
    render_json,
    render_markdown,
    write_reports,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="receipt-selection-report",
        description="Analyze repeated Atomic Memory selections and byte shares from prepare receipt JSONL windows.",
    )
    parser.add_argument("--window1", type=Path, required=True, help="JSONL file for observation Window 1")
    parser.add_argument("--window2", type=Path, default=None, help="optional JSONL file for observation Window 2")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="optional directory to write report.json and report.md",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="stdout format when --output is omitted (default: markdown)",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=10,
        help="number of ranked entries to display per top-N table (default: 10)",
    )
    arguments = parser.parse_args(argv)

    try:
        loaded1 = load_window(arguments.window1, label="window1")
        loaded2 = None if arguments.window2 is None else load_window(arguments.window2, label="window2")
        report = analyze_windows(loaded1, loaded2, top_n=arguments.top_n)
    except ReceiptReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if arguments.output is not None:
        json_path, md_path = write_reports(arguments.output, report)
        print(
            f"request_scope={report.request_scope} "
            f"window1_measured={report.window1.measured_requests} "
            f"window1_bytes={report.window1.total_rendered_bytes}"
            + (
                ""
                if report.window2 is None
                else f" window2_measured={report.window2.measured_requests} "
                f"window2_bytes={report.window2.total_rendered_bytes}"
            )
        )
        print(f"wrote: {json_path}")
        print(f"wrote: {md_path}")
        return 0

    if arguments.format == "json":
        sys.stdout.write(render_json(report))
    else:
        sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
