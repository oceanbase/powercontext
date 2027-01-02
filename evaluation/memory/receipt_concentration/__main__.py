# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""离线生成单窗口报告或双窗口对比。"""

import argparse
import json
import sys
from pathlib import Path
from typing import NoReturn

from .report import InputError, report


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # ty: ignore[missing-override-decorator]
        # 绝不回显命令行里的私有文件名。
        self.exit(2, "Invalid arguments. See --help.\n")


def _share(value):
    return "n/a" if value is None else f"{value:.2f}%"


def _shift(value):
    if value is None:
        return "n/a"
    return f"{value:+.3g} pp" if 0 < abs(value) < 0.01 else f"{value:+.2f} pp"


def _counts(name, row):
    return (
        f"| {name} | {row['selections']} | {row['requests']} | {row['rendered_bytes']} "
        f"| {_share(row['byte_share_pct'])} | {row['truncated']} |"
    )


def _window(number, window):
    yield f"## Window {number}\n"
    yield (
        f"Measured requests: {window['requests']} · Missing receipts: {window['missing_receipts']} · "
        f"Duplicate receipts: {window['duplicate_receipts']}\n"
    )
    yield (
        f"Selections: {window['selections']} · Rendered bytes: {window['rendered_bytes']} B · "
        f"Truncated selections: {window['truncated']}\n"
    )
    for key, title in [("top_by_selections", "selections"), ("top_by_byte_share", "byte share")]:
        top = window[key]
        listing = ", ".join(top["memories"]) or "none"
        yield (
            f"- Top 10 by {title}: {listing} (selections: {top['selections']}, "
            f"distinct requests: {top['requests']} / {window['requests']} [{_share(top['request_coverage_pct'])}], "
            f"{top['rendered_bytes']} B [{_share(top['byte_share_pct'])}])"
        )
    yield "\n| Source / memory / revision | Selections | Distinct requests | Rendered B | Byte share | Truncated |"
    yield "| --- | ---: | ---: | ---: | ---: | ---: |"
    for row in window["memories"]:
        name = f"{row['source']} / {row['memory']}"
        yield _counts(f"**{name}**", row)
        for revision in row["revisions"]:
            yield _counts(f"{name} / r{revision['revision']}", revision)
    yield ""


def markdown(data):
    lines = [
        "# Atomic Memory selection report\n",
        f"Request Scope: {data['request_scope']}. {data['limits']}\n",
        "Byte shares use selected Atomic Memory bytes per window. Revision rows break down the memory totals.\n",
    ]
    for number, window in enumerate(data["windows"], 1):
        lines.extend(_window(number, window))
    if "comparison" in data:
        lines.extend([
            "## Change from window 1 to window 2\n",
            "| Source / memory | Presence | Before | After | Byte change | Share change |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ])
        for row in data["comparison"]:
            delta = _shift(row["delta_pp"])
            lines.append(
                f"| {row['source']} / {row['memory']} | {row['presence']} "
                f"| {row['before_bytes']} B ({_share(row['before_share_pct'])}) "
                f"| {row['after_bytes']} B ({_share(row['after_share_pct'])}) | {row['delta_bytes']:+d} B | {delta} |"
            )
    return "\n".join(lines) + "\n"


def main():
    parser = Parser(description="Report offline Atomic Memory selection counts and rendered byte shares.")
    parser.add_argument("first", type=Path, help="first request window (JSONL)")
    parser.add_argument("second", nargs="?", type=Path, help="optional second window in the same request Scope")
    parser.add_argument("--output", type=Path, required=True, help="directory for report.json and report.md")
    args = parser.parse_args()
    try:
        data = report(args.first, args.second)
        files = {"report.json": json.dumps(data, indent=2, allow_nan=False) + "\n", "report.md": markdown(data)}
        args.output.mkdir(parents=True, exist_ok=True)
        if any((args.output / name).exists() for name in files):
            raise FileExistsError
        for name, body in files.items():
            with (args.output / name).open("x", encoding="utf-8") as stream:
                stream.write(body)
    except InputError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print(
            "Cannot read input or create reports. Check the input files and choose an unused output directory.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
