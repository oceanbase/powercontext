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

"""Run with python -m evaluation.performance.chaos."""

from __future__ import annotations

import argparse
import os
import tempfile
from collections.abc import Sequence
from dataclasses import fields, replace
from pathlib import Path

from .oracle import render_suite_report
from .runner import run_experiment
from .spec import (
    DEFAULT_ABLATION_SUITE,
    FAULT_PROFILES,
    PRESETS,
    PROVIDER_MODES,
    SYNTHETIC_DEPTHS,
    WORKLOAD_MODES,
    ExperimentSpec,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    select = parser.add_mutually_exclusive_group()
    select.add_argument("--preset", choices=PRESETS, default="control")
    select.add_argument("--ablation-suite", action="store_true")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--workload-mode", choices=WORKLOAD_MODES)
    for option in ("agents", "scopes-per-agent", "sources-per-scope", "workers", "window-size"):
        parser.add_argument(f"--{option}", type=int)
    parser.add_argument(
        "--families",
        type=lambda value: tuple(family.strip() for family in value.split(",")),
        help="comma-separated artifact families",
    )
    parser.add_argument("--poison-ratio", type=float)
    parser.add_argument("--provider-mode", choices=PROVIDER_MODES)
    parser.add_argument("--provider-depth", choices=SYNTHETIC_DEPTHS)
    parser.add_argument("--cassette-path", type=Path)
    parser.add_argument("--upstream-url")
    parser.add_argument("--fault-profile", choices=FAULT_PROFILES)
    parser.add_argument("--kill-worker", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--db-latency-ms", type=int)
    parser.add_argument("--toxiproxy-url")
    parser.add_argument("--role-mode", choices=("all", "split"))
    parser.add_argument("--database-url", help="disposable OceanBase DB; defaults to CHAOS_DATABASE_URL when set")
    for option in ("warmup-seconds", "fault-seconds", "drain-timeout-seconds"):
        parser.add_argument(f"--{option}", type=float)
    parser.add_argument("--output-dir", type=Path, help="new directory for reports; defaults to a temporary location")
    parser.add_argument("--corpus-dir", type=Path)
    return parser


def _experiment(base: ExperimentSpec, args: argparse.Namespace) -> ExperimentSpec:
    options = vars(args)
    axes = {}
    for name in ("workload", "provider", "fault", "phases"):
        axis = getattr(base, name)
        overrides = {}
        for item in fields(axis):
            key = f"{name}_{item.name}" if item.name in {"mode", "depth", "profile"} else item.name
            if (value := options.get(key)) is not None:
                overrides[item.name] = value
        axes[name] = replace(axis, **overrides)
    return replace(
        base,
        **axes,
        role_mode=args.role_mode or base.role_mode,
        database_url=args.database_url or os.getenv("CHAOS_DATABASE_URL") or base.database_url,
    )


def parse_args(argv: Sequence[str] | None = None) -> tuple[list[ExperimentSpec], Path, bool]:
    parser = _parser()
    args = parser.parse_args(argv)
    bases = DEFAULT_ABLATION_SUITE if args.ablation_suite else (PRESETS[args.preset],)
    try:
        experiments = [_experiment(base, args) for base in bases]
    except ValueError as error:
        parser.error(str(error))
    output = args.output_dir or Path(tempfile.mkdtemp(prefix="pc-chaos-")) / "results"
    return experiments, output, args.ablation_suite


def main(argv: Sequence[str] | None = None) -> int:
    experiments, output, suite = parse_args(argv)
    if suite:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
    summaries = [run_experiment(spec, output / spec.name if suite else output) for spec in experiments]
    report = output / "report.md"
    if suite:
        report.write_text(render_suite_report(summaries), encoding="utf-8")
    print(report)
    return int(any(check["status"] == "fail" for summary in summaries for check in summary["invariants"]))


if __name__ == "__main__":
    raise SystemExit(main())
