#!/usr/bin/env python3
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

"""Select native candidate targets for the workflow and its routing check."""

from __future__ import annotations

# ruff: noqa: TRY003 - invalid target selections need actionable workflow diagnostics.
import argparse
import json
import os
from typing import Any


def select_targets(
    requested: str, *, include_macos: bool = True, repository: str = "oceanbase/powercontext"
) -> dict[str, Any]:
    macos_arm64_runner = "powercontext-ci-macos-arm64" if repository == "oceanbase/powercontext" else "macos-15"
    rows = [
        {"target": "windows-x86_64", "runner": "windows-2025", "optional": False},
        {"target": "macos-arm64", "runner": macos_arm64_runner, "optional": False},
        {"target": "macos-x86_64", "runner": "macos-15-intel", "optional": False},
    ]
    known = {row["target"] for row in rows} | {"linux-x86_64"}
    values = json.loads(requested) if requested.strip() else sorted(known)
    if not isinstance(values, list) or not values or any(not isinstance(value, str) for value in values):
        raise ValueError("select at least one managed-resource target in a JSON array")
    selected = set(values)
    unknown = selected - known
    if unknown:
        raise ValueError(f"unsupported managed-resource target(s): {sorted(unknown)}")
    if not include_macos:
        selected -= {"macos-arm64", "macos-x86_64"}
    hosted = [row for row in rows if row["target"] in selected]
    return {
        "hosted-matrix": {"include": hosted},
        "hosted-selected": bool(hosted),
        "linux-selected": "linux-x86_64" in selected,
    }


def _include_macos(macos_scopes: str) -> bool:
    if not macos_scopes.strip():
        return True
    parsed = json.loads(macos_scopes)
    if not isinstance(parsed, dict):
        raise TypeError("MACOS_SCOPES must be a JSON object when set")
    return bool(parsed.get("managed_resources", True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one JSON object for the runner policy check")
    args = parser.parse_args()
    try:
        include_macos = True if args.json else _include_macos(os.environ.get("MACOS_SCOPES", ""))
        repository = (
            "oceanbase/powercontext" if args.json else (os.environ.get("GITHUB_REPOSITORY") or "oceanbase/powercontext")
        )
        result = select_targets(os.environ.get("TARGETS", ""), include_macos=include_macos, repository=repository)
    except (TypeError, ValueError) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(result, separators=(",", ":")))
    else:
        for key, value in result.items():
            print(f"{key}={json.dumps(value, separators=(',', ':'))}")


if __name__ == "__main__":
    main()
