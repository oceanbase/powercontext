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

"""Run native Locust ``.conf`` drills with ``python -m evaluation.performance.chaos``."""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .locust_config import (
    PC_OPTIONS,
    available_locust_configs,
    register_locust_options,
    register_locust_override_flags,
    resolve_locust_config,
)
from .runner import run_locust_config

_PC_BY_ATTR = {opt.attr: opt for opt in PC_OPTIONS}
_LOCUST_ATTRS = ("users", "spawn_rate", "run_time", "tags", "exclude_tags")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default="chaos-control",
        help=f"native Locust .conf preset ({', '.join(available_locust_configs())}) or file path",
    )
    register_locust_override_flags(parser)
    register_locust_options(parser, suppress_defaults=True)
    parser.add_argument("--role-mode", choices=("all", "split"), help="override Server deployment role mode")
    parser.add_argument("--database-url", help="disposable OceanBase DB; defaults to CHAOS_DATABASE_URL when set")
    parser.add_argument(
        "--allow-remote-migrate",
        action="store_true",
        help="confirm applying pending db-migrate plans with --backup skip on a disposable remote database",
    )
    parser.add_argument("--baseline", type=Path, help="optional baseline summary.json for delta reporting")
    parser.add_argument("--output-dir", type=Path, help="new directory for reports; defaults to a temporary location")
    return parser


def _forwarded_locust_args(args: argparse.Namespace) -> list[str]:
    forwarded: list[str] = []
    values = vars(args)
    for attr in _LOCUST_ATTRS:
        if attr not in values:
            continue
        flag = "--" + attr.replace("_", "-")
        val = values[attr]
        if isinstance(val, list):
            forwarded.extend([flag, *map(str, val)])
        else:
            forwarded.extend([flag, str(val)])
    for attr, opt in _PC_BY_ATTR.items():
        if attr in values:
            val = values[attr]
            forwarded.extend([opt.flag, str(val).lower() if opt.kind == "bool" else str(val)])
    return forwarded


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        config_path = resolve_locust_config(args.config)
    except FileNotFoundError as error:
        parser.error(str(error))
    output = args.output_dir or Path(tempfile.mkdtemp(prefix="pc-chaos-")) / "results"
    try:
        summary = run_locust_config(
            config_path,
            output,
            database_url=args.database_url or os.getenv("CHAOS_DATABASE_URL"),
            role_mode=args.role_mode,
            extra_locust_args=_forwarded_locust_args(args),
            baseline_path=args.baseline,
            allow_remote_migrate=args.allow_remote_migrate,
        )
    except ValueError as error:
        parser.error(str(error))
    report = output / "report.md"
    print(report)
    return int(any(check["status"] == "fail" for check in summary["invariants"]))


if __name__ == "__main__":
    raise SystemExit(main())
