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

"""Replace Scope, artifact, and receipt IDs in one or two windows with one shared set of aliases.

    python3 evaluation/memory/selection_concentration/alias.py WINDOW_1.jsonl [WINDOW_2.jsonl] --output DIR

Use it before sharing a fixture. It writes ``window-1.jsonl`` (and ``window-2.jsonl``) with only the fields the
report reads, keeps every row, including duplicates and missing receipts, in its original order, and replaces each
non-Atomic selection with a bare marker: it stays counted, but its kind, identity, and size are dropped. Equal IDs
get equal aliases across both files, so the report on the aliased files is identical to the report on the originals.
A malformed row stops the command before anything is written.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.memory.selection_concentration.analysis import (
    ATOMIC_MEMORY,
    InputRejected,
    Row,
    read_window,
)

# The report counts non-Atomic selections without reading anything but ``kind``.
_NON_ATOMIC_MARKER: dict[str, object] = {"kind": "non-atomic"}


class _Names:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.names: dict[str, str] = {}

    def __call__(self, value: str) -> str:
        return self.names.setdefault(value, f"{self.prefix}{len(self.names) + 1}")


def alias_rows(windows: Sequence[Sequence[Row]]) -> list[list[str]]:
    """Projected JSON lines for each window, with aliases shared by all windows."""
    scopes, artifacts, receipts = _Names("S"), _Names("A"), _Names("R")
    output: list[list[str]] = []
    for rows in windows:
        lines = []
        for row in rows:
            # Alias the request Scope before its selections so that it is S1 whenever the first row names it.
            request_scope = scopes(row.request_scope)
            receipt = None
            if row.receipt_id is not None:
                selected: list[dict[str, object]] = [
                    {
                        "kind": ATOMIC_MEMORY,
                        "artifact_address": {
                            "scope_id": scopes(selection.source_scope),
                            "artifact": {
                                "family": ATOMIC_MEMORY,
                                "artifact_id": artifacts(selection.artifact_id),
                                "revision": selection.revision,
                            },
                        },
                        "rendered_bytes": selection.rendered_bytes,
                        "truncated": selection.truncated,
                    }
                    for selection in row.selections
                ]
                selected.extend([_NON_ATOMIC_MARKER] * row.ignored_selections)
                receipt = {"receipt_id": receipts(row.receipt_id), "selected": selected}
            projected = {"scope_id": request_scope, row.receipt_key: receipt}
            lines.append(json.dumps(projected, ensure_ascii=False, separators=(",", ":")))
        output.append(lines)
    return output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Alias the IDs in one or two receipt windows before sharing them.")
    parser.add_argument("windows", type=Path, nargs="+", metavar="WINDOW", help="one or two JSONL windows")
    parser.add_argument("--output", type=Path, required=True, help="directory for window-1.jsonl and window-2.jsonl")
    arguments = parser.parse_args(argv)
    if len(arguments.windows) > 2:
        parser.error("give one or two windows")
    try:
        windows = [read_window(path, number) for number, path in enumerate(arguments.windows, start=1)]
    except InputRejected as rejected:
        for problem in rejected.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    try:
        arguments.output.mkdir(parents=True, exist_ok=True)
        for number, lines in enumerate(alias_rows(windows), start=1):
            text = "".join(line + "\n" for line in lines)
            (arguments.output / f"window-{number}.jsonl").write_text(text, encoding="utf-8", newline="\n")
    except OSError:
        print("error: the aliased windows cannot be written to the output directory", file=sys.stderr)
        return 1
    print(f"wrote {len(windows)} aliased window(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
