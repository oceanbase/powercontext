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

"""Command-line entry point for offline receipt selection analysis."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .analyzer import AnalysisError, analyze_windows
from .report import build_json_report, render_markdown_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.memory.receipt_selection_report",
        description="Analyze repeated Atomic Memory selections and byte shares from one or two JSONL receipt files.",
    )
    parser.add_argument(
        "windows",
        nargs="+",
        type=Path,
        help="One or two JSONL window files (window-1 [window-2]).",
    )
    parser.add_argument("--json-out", type=Path, help="Optional path to write the JSON report.")
    parser.add_argument("--markdown-out", type=Path, help="Optional path to write the Markdown report.")
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Stdout format when neither --json-out nor --markdown-out is passed (default: markdown).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if len(args.windows) not in {1, 2}:
        print("Error: expected one or two JSONL window files.", file=sys.stderr)
        return 2
    try:
        analysis = analyze_windows(args.windows)
    except AnalysisError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    json_payload = build_json_report(analysis)
    markdown_text = render_markdown_report(analysis)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(json_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(markdown_text, encoding="utf-8")
    if args.json_out is None and args.markdown_out is None:
        if args.format == "json":
            print(json.dumps(json_payload, indent=2, sort_keys=True))
        else:
            print(markdown_text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
