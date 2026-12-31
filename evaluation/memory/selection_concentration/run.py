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

"""Report repeated Atomic Memory selections and their share of rendered bytes from saved prepare receipts.

    python3 evaluation/memory/selection_concentration/run.py WINDOW_1.jsonl [WINDOW_2.jsonl] [--output DIR]

The command reads only the given files: no Server, database, network, or model credentials. Without ``--output``
it prints the Markdown report, or the JSON report with ``--json``. With ``--output`` it writes ``report.md`` and
``report.json`` there. It exits 0 after writing a report and 1 when the input is rejected; nothing is written then.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.memory.selection_concentration.analysis import (
    InputRejected,
    check_comparable,
    load_window,
)
from evaluation.memory.selection_concentration.report import (
    build_report,
    render_json,
    render_markdown,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report repeated Atomic Memory selections and their byte share from saved prepare receipts."
    )
    parser.add_argument("windows", type=Path, nargs="+", metavar="WINDOW", help="one or two JSONL windows")
    parser.add_argument("--output", type=Path, help="write report.md and report.json to this directory")
    parser.add_argument("--json", action="store_true", help="print the JSON report instead of Markdown")
    arguments = parser.parse_args(argv)
    if len(arguments.windows) > 2:
        parser.error("give one or two windows")

    try:
        windows = [load_window(path, number) for number, path in enumerate(arguments.windows, start=1)]
        shared = check_comparable(*windows) if len(windows) == 2 else 0
    except InputRejected as rejected:
        for problem in rejected.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1

    payload = build_report(windows, shared)
    if arguments.output is None:
        sys.stdout.write(render_json(payload) if arguments.json else render_markdown(payload))
        return 0
    try:
        arguments.output.mkdir(parents=True, exist_ok=True)
        (arguments.output / "report.json").write_text(render_json(payload), encoding="utf-8", newline="\n")
        (arguments.output / "report.md").write_text(render_markdown(payload), encoding="utf-8", newline="\n")
    except OSError:
        print("error: the reports cannot be written to the output directory", file=sys.stderr)
        return 1
    print(f"wrote report.md and report.json for {len(windows)} window(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
