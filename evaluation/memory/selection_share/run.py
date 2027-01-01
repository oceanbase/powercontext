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

"""Report repeated Atomic Memory selections and their byte share from saved receipt rows.

    uv run --frozen python evaluation/memory/selection_share/run.py \\
        --window window-1.jsonl --window window-2.jsonl --output .powercontext/selection-share

The run reads only local files. It exits 1 without writing reports when any row is malformed, a receipt ID
repeats with different data, or the request Scopes differ, and exits 1 when the reports cannot be written.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.memory.selection_share.analysis import InputError, measure
from evaluation.memory.selection_share.report import write_reports


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report repeated Atomic Memory selections and their byte share.")
    parser.add_argument(
        "--window", type=Path, action="append", required=True, help="JSONL rows for one window; give one or two"
    )
    parser.add_argument("--output", type=Path, required=True, help="directory for report.json and report.md")
    arguments = parser.parse_args(argv)
    if len(arguments.window) > 2:
        parser.error("give one or two --window files")

    try:
        payload = measure(arguments.window)
    except InputError as error:
        for problem in error.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    try:
        write_reports(arguments.output, payload)
    except OSError:
        print("error: the reports cannot be written to the output directory", file=sys.stderr)
        return 1
    for number, window in enumerate(payload["windows"], start=1):
        print(
            f"window {number}: requests={window['measured_requests']} empty={window['empty_requests']} "
            f"missing_receipts={window['missing_receipts']} duplicate_rows={window['duplicate_rows']} "
            f"selections={window['selections']} rendered_bytes={window['rendered_bytes']} "
            f"truncated={window['truncated_selections']}"
        )
    print(f"reports: {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
