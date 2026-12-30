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

"""Select checks from complete PR changes or unverified branch changes."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]


def select_suites(paths: list[str], rules: dict[str, Any]) -> dict[str, bool]:
    selected = dict.fromkeys(rules["suites"], False)
    for path in paths:
        if any(fnmatchcase(path, pattern) for pattern in rules["full"]):
            return dict.fromkeys(selected, True)
        matches = {
            suite
            for suite, patterns in rules["suites"].items()
            if any(fnmatchcase(path, pattern) for pattern in patterns)
            and path not in rules.get("exclusions", {}).get(suite, [])
        }
        for group in rules["shared"].values():
            if any(fnmatchcase(path, pattern) for pattern in group["patterns"]):
                matches.update(group["suites"])
        if not matches and not any(fnmatchcase(path, pattern) for pattern in rules["ignore"]):
            # New directories must not silently bypass checks before they have an owner.
            return dict.fromkeys(selected, True)
        for suite in matches:
            selected[suite] = True
    return selected


def unclassified_paths(paths: list[str], rules: dict[str, Any]) -> list[str]:
    """Return tracked paths lacking any explicit full, ignore, suite, or shared rule."""
    unowned: list[str] = []
    for path in paths:
        if any(fnmatchcase(path, pattern) for pattern in rules["full"]):
            continue
        if any(fnmatchcase(path, pattern) for pattern in rules["ignore"]):
            continue
        matched_suite = any(
            any(fnmatchcase(path, pattern) for pattern in patterns)
            and path not in rules.get("exclusions", {}).get(suite, [])
            for suite, patterns in rules["suites"].items()
        )
        if matched_suite:
            continue
        matched_shared = any(
            any(fnmatchcase(path, pattern) for pattern in group["patterns"]) for group in rules["shared"].values()
        )
        if not matched_shared:
            unowned.append(path)
    return unowned


def check_ownership(rules: dict[str, Any], root: Path = ROOT) -> list[str]:
    """Verify every git-tracked file has an explicit CI scope declaration."""
    result = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        check=True,
        capture_output=True,
        cwd=root,
    )
    tracked = [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]
    return unclassified_paths(tracked, rules)


def select_macos_suites(
    paths: list[str], rules: dict[str, Any], suites: dict[str, bool] | None = None
) -> dict[str, bool]:
    macos_rules = rules.get("macos", {})
    enabled_suites = suites if suites is not None else select_suites(paths, rules)
    selected = dict.fromkeys(macos_rules, False)
    if unclassified_paths(paths, rules):
        return {suite: bool(enabled_suites.get(suite, True)) for suite in selected}
    for path in paths:
        for suite, patterns in macos_rules.items():
            if (
                enabled_suites.get(suite, False)
                and any(fnmatchcase(path, pattern) for pattern in patterns)
                and path not in rules.get("exclusions", {}).get(suite, [])
            ):
                selected[suite] = True
    return selected


def _enforce_ownership(rules: dict[str, Any]) -> None:
    missing = check_ownership(rules)
    if missing:
        listed = "\n".join(f"  - {path}" for path in missing)
        message = (
            "Unclassified tracked file(s) missing explicit CI ownership in .github/ci-paths.toml:\n"
            f"{listed}\n"
            "Classify each path under an owning [suites] entry, ignore, or full in .github/ci-paths.toml "
            "(see docs/en/development/ci-scope.md#ownership-and-comparison-baseline).\n"
            "Note: editing .github/ci-paths.toml selects the full CI scope, so a full validation run is expected."
        )
        raise SystemExit(message)
    print("All tracked files have explicit CI scope ownership.")


def test_matrix(event: str, paths: list[str], rules: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    """Retain full compatibility for dependencies, CI policy and unclassified inputs."""
    shared = any(fnmatchcase(path, pattern) for path in paths for pattern in rules["full"])
    dependencies = any(path in {"pyproject.toml", "uv.lock"} for path in paths)
    unknown = any(all(select_suites([path], rules).values()) for path in paths)
    if event != "pull_request" or full or shared or dependencies or unknown:
        unit_versions = e2e_versions = ["3.11", "3.12", "3.13", "3.14"]
    else:
        unit_versions, e2e_versions = ["3.11", "3.14"], ["3.12"]
    return {
        "include": [{"python-version": version, "suite": "unit"} for version in unit_versions]
        + [
            {"python-version": version, "suite": "e2e", "shard-index": index, "shard-count": 2}
            for version in e2e_versions
            for index in range(2)
        ]
    }


def changed_paths(base: str, head: str, *, pull_request: bool = True) -> list[str]:
    if not all(re.fullmatch(r"[0-9a-fA-F]{40}", commit) for commit in (base, head)):
        message = "Expected full base and head commit SHAs"
        raise ValueError(message)
    if not pull_request:
        # A rewritten branch must not silently drop changes from the old baseline.
        subprocess.run(["git", "merge-base", "--is-ancestor", base, head], check=True, cwd=ROOT)  # noqa: S603, S607
    comparison = f"{base}...{head}" if pull_request else f"{base}..{head}"
    # Three-dot comparison covers the whole PR, excluding unrelated base changes.
    # Disabling rename detection includes both sides of moves across suite boundaries.
    result = subprocess.run(  # noqa: S603 -- validated SHAs, no shell
        ["git", "diff", "--name-only", "--no-renames", "-z", comparison, "--"],  # noqa: S607 -- runner tool
        check=True,
        capture_output=True,
        cwd=ROOT,
    )
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def dependency_snapshot(commit: str, config: dict[str, Any]) -> dict[str, Any]:
    """Compare selected dependency declarations and their locked transitive closure."""

    def read(path: str) -> dict[str, Any]:
        result = subprocess.run(  # noqa: S603 -- validated commit SHA, fixed paths
            ["git", "show", f"{commit}:{path}"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            # A promisor remote can fail to supply an existing historical blob.
            # Only a path absent from the tree is an empty dependency snapshot.
            entry = subprocess.run(  # noqa: S603 -- validated commit SHA, fixed paths
                ["git", "ls-tree", "--name-only", commit, "--", path],  # noqa: S607
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            if not entry.stdout:
                return {}
            result.check_returncode()
        return tomllib.loads(result.stdout)

    project, lock = read("pyproject.toml"), read("uv.lock")
    extras, groups = config["extras"], config["groups"]
    declarations: dict[str, Any] = {
        "extras": {name: project.get("project", {}).get("optional-dependencies", {}).get(name, []) for name in extras},
        "groups": {name: project.get("dependency-groups", {}).get(name, []) for name in groups},
    }
    packages = lock.get("package", [])
    roots = [package for package in packages if package.get("name") == project.get("project", {}).get("name")]
    pending = {
        dependency["name"]
        for root in roots
        for key, names in (("optional-dependencies", extras), ("dev-dependencies", groups))
        for name in names
        for dependency in root.get(key, {}).get(name, [])
    }
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        for package in packages:
            if package["name"] == name:
                pending.update(dependency["name"] for dependency in package.get("dependencies", []))
    declarations["locked"] = sorted(
        (package for package in packages if package["name"] in visited),
        key=lambda package: json.dumps(package, sort_keys=True),
    )
    return declarations


def select_dependency_suites(base: str, head: str, rules: dict[str, Any], *, pull_request: bool) -> set[str]:
    if pull_request:
        base = subprocess.check_output(  # noqa: S603 -- validated SHAs, no shell
            ["git", "merge-base", base, head],  # noqa: S607
            cwd=ROOT,
            text=True,
        ).strip()
    return {
        suite
        for suite, config in rules.get("dependency_suites", {}).items()
        if dependency_snapshot(base, config) != dependency_snapshot(head, config)
    }


def successful_baseline(workflow: str, repository: str, branch: str, head: str) -> str:
    """Find a successful ancestor for this workflow, retaining cancelled changes."""
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", workflow)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not re.fullmatch(r"[0-9a-fA-F]{40}", head)
    ):
        raise ValueError("Expected a workflow filename and repository owner/name")  # noqa: TRY003
    query = urlencode({"branch": branch, "event": "push", "status": "success", "per_page": 100})
    result = subprocess.run(  # noqa: S603 -- validated API path, encoded query, no shell
        ["gh", "api", f"repos/{repository}/actions/workflows/{workflow}/runs?{query}"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=ROOT,
    )
    for run in json.loads(result.stdout)["workflow_runs"]:
        candidate = run["head_sha"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}", candidate):
            continue
        ancestor = subprocess.run(  # noqa: S603 -- validated commit SHAs, no shell
            ["git", "merge-base", "--is-ancestor", candidate, head],  # noqa: S607
            capture_output=True,
            cwd=ROOT,
            check=False,
        )
        if ancestor.returncode == 0:
            return candidate
    raise ValueError("No successful workflow ancestor found")  # noqa: TRY003


def execution_plan(event: str, suites: dict[str, bool], rules: dict[str, Any]) -> tuple[dict[str, bool], list[str]]:
    """Apply the database schedule to both selected work and its mandatory results."""
    selected = suites.copy()
    native_databases = event in {"schedule", "workflow_dispatch"}
    if not native_databases:
        for suite in rules["nightly_suites"]:
            selected[suite] = False
    if rules["checks"].keys() != selected.keys():
        raise ValueError("Every CI scope must declare its required result jobs")  # noqa: TRY003
    required = {"quality", "upgrade-release-gate"} | {
        job for suite, jobs in rules["checks"].items() if selected[suite] for job in jobs
    }
    if native_databases:
        required.update(job for suite, jobs in rules["nightly_checks"].items() if selected[suite] for job in jobs)
    return selected, sorted(required)


def _write_outputs(
    selected: dict[str, bool],
    macos: dict[str, bool],
    matrix: dict[str, Any],
    required: list[str],
    reason: str,
) -> None:
    print(json.dumps(selected, indent=2))
    if output_path := os.environ.get("GITHUB_OUTPUT"):
        with Path(output_path).open("a", encoding="utf-8") as output:
            output.write(f"suites={json.dumps(selected)}\n")
            output.write(f"macos={json.dumps(macos)}\n")
            output.write(f"test-matrix={json.dumps(matrix)}\n")
            output.write(f"required-jobs={json.dumps(required)}\n")
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"## CI scope\n\n{reason}\n\n| Suite | Run | Hosted macOS |\n| --- | --- | --- |\n")
            for suite, enabled in selected.items():
                macos_state = ("yes" if macos[suite] else "deferred") if suite in macos else "—"
                summary.write(f"| {suite} | {'yes' if enabled else 'no'} | {macos_state} |\n")
            summary.write(f"\nPython matrix: `{json.dumps(matrix)}`\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--base", default=os.environ.get("PR_BASE_SHA", ""))
    parser.add_argument("--head", default=os.environ.get("PR_HEAD_SHA") or os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--baseline-workflow", default=os.environ.get("CI_BASELINE_WORKFLOW", ""))
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--branch", default=os.environ.get("GITHUB_REF_NAME", ""))
    parser.add_argument(
        "--full-validation", action="store_true", default=os.environ.get("CI_FULL_VALIDATION") == "true"
    )
    parser.add_argument(
        "--check-ownership",
        action="store_true",
        help="Fail if any git-tracked file lacks an explicit rule in .github/ci-paths.toml.",
    )
    arguments = parser.parse_args()
    rules = tomllib.loads((ROOT / ".github/ci-paths.toml").read_text(encoding="utf-8"))
    if arguments.check_ownership:
        _enforce_ownership(rules)
        return
    reason = "Full validation requested by this event."
    paths: list[str] = []
    full = arguments.full_validation
    if arguments.event_name in {"pull_request", "push"}:
        try:
            base = arguments.base
            if arguments.event_name == "push" and not base:
                base = successful_baseline(
                    arguments.baseline_workflow, arguments.repository, arguments.branch, arguments.head
                )
            paths = changed_paths(base, arguments.head, pull_request=arguments.event_name == "pull_request")
            selected = select_suites(paths, rules)
            if {"pyproject.toml", "uv.lock"}.intersection(paths):
                for suite in select_dependency_suites(
                    base, arguments.head, rules, pull_request=arguments.event_name == "pull_request"
                ):
                    selected[suite] = True
            reason = f"Compared {base} to {arguments.head} ({len(paths)} changed paths)."
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            reason = "A trustworthy change baseline is unavailable; running every CI suite allowed by this event."
            print(f"::warning::{reason}")
            selected = dict.fromkeys(rules["suites"], True)
            full = True
    else:
        selected = dict.fromkeys(rules["suites"], True)

    if full:
        selected = dict.fromkeys(rules["suites"], True)
    matrix = test_matrix(arguments.event_name, paths, rules, full=full)
    selected, required = execution_plan(arguments.event_name, selected, rules)
    macos = (
        {suite: bool(selected.get(suite, True)) for suite in rules.get("macos", {})}
        if full or arguments.event_name not in {"pull_request", "push"}
        else select_macos_suites(paths, rules, selected)
    )
    reason += " On PRs and pushes, seekDB and OceanBase acceptance is deferred to the nightly or manual run."
    if arguments.event_name in {"pull_request", "push"} and not full:
        reason += " Hosted macOS jobs run only for direct native macOS inputs or unclassified paths."
    _write_outputs(selected, macos, matrix, required, reason)


if __name__ == "__main__":
    main()
