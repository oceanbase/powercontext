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

"""CLI for offline Atomic Memory selection frequency and byte-share analysis.

uv run python evaluation/memory/selection_frequency/run.py window-1.jsonl [window-2.jsonl] [--json]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if __package__ in {None, ""}:
    sys.path.insert(0, str(_REPO_ROOT))

from evaluation.memory.selection_frequency.analyzer import AnalysisError, analyze_windows  # noqa: E402
from evaluation.memory.selection_frequency.report import render_json, render_markdown  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze repeated Atomic Memory selections and their share of context bytes from JSONL receipts."
    )
    parser.add_argument(
        "windows",
        nargs="+",
        type=Path,
        help="One or two JSONL receipt files (one per observation window).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print JSON report to stdout instead of Markdown.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional directory to write both report.md and report.json.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="Maximum memories shown in each top-N ranking table (default: 10).",
    )
    parser.add_argument(
        "--labels",
        nargs="+",
        default=None,
        help="Optional display labels for the input windows (defaults to window-1, window-2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_windows(args.windows, labels=args.labels, top_n=args.top)
    except AnalysisError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    md_text = render_markdown(report)
    json_text = render_json(report)

    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "report.md").write_text(md_text, encoding="utf-8")
        (args.output_dir / "report.json").write_text(json_text, encoding="utf-8")

    sys.stdout.write(json_text if args.as_json else md_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
