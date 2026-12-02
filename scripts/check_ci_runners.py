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

"""Check effective Linux runner routes in workflows and copyable examples."""

from __future__ import annotations

# ruff: noqa: TRY003 - policy errors explain the offending route and how to repair it.
import argparse
import itertools
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

GUIDE = "docs/en/development/ci-scope.md#runner-selection-and-shared-setup"
TOKEN = re.compile(r"\s*(?:('(?:[^']|'')*')|([A-Za-z_][A-Za-z_0-9.-]*)|(==|!=|&&|\|\||[!(),]))")
MANAGED_MATRIX = "${{ fromJSON(needs.select-targets.outputs.hosted-matrix) }}"
MANAGED_COMMAND = 'python3 scripts/ci_managed_resource_matrix.py >> "$GITHUB_OUTPUT"'


class RoutingError(ValueError):
    """The effective runner cannot be established from a supported route."""


class Expression:
    """Parse only the small expression language used to choose runner labels."""

    def __init__(self, source: str):
        self.tokens: list[str] = []
        position = 0
        while position < len(source.strip()):
            match = TOKEN.match(source, position)
            if match is None:
                raise RoutingError(f"unsupported runner expression: {source!r}")
            self.tokens.append(next(value for value in match.groups() if value is not None))
            position = match.end()
        self.position = 0
        self.tree = self.parse_or()
        if self.position != len(self.tokens):
            raise RoutingError(f"unsupported runner expression: {source!r}")

    def take(self, value: str) -> bool:
        if self.position < len(self.tokens) and self.tokens[self.position] == value:
            self.position += 1
            return True
        return False

    def parse_or(self):
        value = self.parse_and()
        while self.take("||"):
            value = ("or", value, self.parse_and())
        return value

    def parse_and(self):
        value = self.parse_equal()
        while self.take("&&"):
            value = ("and", value, self.parse_equal())
        return value

    def parse_equal(self):
        value = self.parse_atom()
        for operator in ("==", "!="):
            if self.take(operator):
                return (operator, value, self.parse_atom())
        return value

    def parse_atom(self):
        if self.take("!"):
            return ("not", self.parse_atom())
        if self.take("("):
            value = self.parse_or()
            if not self.take(")"):
                raise RoutingError("unclosed runner expression")
            return value
        if self.position >= len(self.tokens):
            raise RoutingError("incomplete runner expression")
        lexeme = self.tokens[self.position]
        self.position += 1
        if lexeme.startswith("'"):
            return ("literal", lexeme[1:-1].replace("''", "'"))
        if lexeme in {"true", "false", "null"}:
            return ("literal", {"true": True, "false": False, "null": None}[lexeme])
        if lexeme == "fromJSON" and self.take("("):
            value = self.parse_or()
            if not self.take(")"):
                raise RoutingError("unclosed fromJSON runner expression")
            return ("json", value)
        return ("reference", lexeme)

    def evaluate(self, context: dict[str, Any]):  # noqa: C901 - preserve short-circuit semantics in one small evaluator
        def visit(node):  # noqa: C901 - explicit supported operators retain Actions short-circuit semantics
            kind = node[0]
            if kind == "literal":
                return node[1]
            if kind == "reference":
                if node[1] not in context:
                    raise RoutingError(f"unknown runner value {node[1]!r}; use a documented pool or validated matrix")
                return context[node[1]]
            left = visit(node[1])
            if kind == "or":
                return left if truthy(left) else visit(node[2])
            if kind == "and":
                return visit(node[2]) if truthy(left) else left
            if kind == "not":
                return not truthy(left)
            if kind == "json":
                try:
                    return json.loads(left)
                except (TypeError, ValueError) as error:
                    raise RoutingError("runner fromJSON value must be valid JSON") from error
            right = visit(node[2])
            if type(left) is not type(right):
                raise RoutingError("runner equality operands must have matching types; avoid implicit coercion")
            if isinstance(left, str) and isinstance(right, str):
                left, right = left.casefold(), right.casefold()
            return (left == right) if kind == "==" else (left != right)

        return visit(self.tree)


def truthy(value) -> bool:
    # Actions treats empty arrays and objects as truthy, unlike Python.
    return not (value is None or value is False or value == "" or (isinstance(value, (int, float)) and value == 0))


def resolve(value, context: dict[str, Any]):
    if isinstance(value, str) and "${{" in value:
        match = re.fullmatch(r"\s*\$\{\{\s*(.*?)\s*}}\s*", value, re.DOTALL)
        if match is None:
            raise RoutingError("runner expressions must produce a complete label or label list")
        return Expression(match[1]).evaluate(context)
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in value.items()}
    return value


def matrix_rows(matrix: dict[str, Any], context: dict[str, Any], needed: set[str]) -> list[dict[str, Any]]:
    axes = {key: value for key, value in matrix.items() if key not in {"include", "exclude"}}
    values = []
    for key, axis in axes.items():
        try:
            resolved = resolve(axis, context)
        except RoutingError:
            if key in needed:
                raise
            resolved = [None]  # An unrelated test-data dimension does not choose a runner.
        if not isinstance(resolved, list):
            raise RoutingError(f"matrix dimension {key!r} must be a known list")
        values.append(resolved)
    originals = [dict(zip(axes, row, strict=True)) for row in itertools.product(*values)] if axes else []
    exclusions = matrix.get("exclude", [])
    includes = matrix.get("include", [])
    if not isinstance(includes, list) or not isinstance(exclusions, list):
        raise RoutingError("matrix include/exclude must be known rows")
    if any(not isinstance(row, dict) for row in [*includes, *exclusions]):
        raise RoutingError("matrix include/exclude entries must be objects")
    originals = [
        row
        for row in originals
        if not any(all(row.get(k) == v for k, v in excluded.items()) for excluded in exclusions)
    ]
    result = [dict(row) for row in originals]
    for included in includes:
        matching = [
            index
            for index, row in enumerate(originals)
            if all(k not in axes or row[k] == v for k, v in included.items())
        ]
        if matching:
            for index in matching:
                result[index].update(included)
        else:
            result.append(included)
    return result


def managed_selection(root: Path, targets: str) -> list[dict[str, Any]]:
    helper = root / "scripts/ci_managed_resource_matrix.py"
    try:
        result = subprocess.run(  # noqa: S603 - fixed registered generator, never workflow shell text
            [sys.executable, str(helper), "--json"],
            cwd=root,
            env={**os.environ, "TARGETS": targets},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            raise RoutingError("managed-resource dynamic runner matrix generator failed")
        rows = json.loads(result.stdout)["hosted-matrix"]["include"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        raise RoutingError("could not read the managed-resource dynamic runner matrix") from error
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RoutingError("managed-resource dynamic runner matrix must contain rows")
    return rows


def registered_matrix(root: Path, path: str, job: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    matrix = job.get("strategy", {}).get("matrix")
    if path != ".github/workflows/managed-resource-candidates.yml" or matrix != MANAGED_MATRIX:
        raise RoutingError("unregistered dynamic runner matrix; add a checked generator or use a static runner matrix")
    producer = document.get("jobs", {}).get("select-targets", {})
    steps = [step for step in producer.get("steps", []) if step.get("id") == "select"]
    if (
        producer.get("outputs", {}).get("hosted-matrix") != "${{ steps.select.outputs.hosted-matrix }}"
        or len(steps) != 1
        or steps[0].get("run", "").strip() != MANAGED_COMMAND
        or steps[0].get("env", {}).get("TARGETS") != "${{ inputs.targets }}"
    ):
        raise RoutingError("dynamic runner matrix producer differs from the validated managed-resource generator")
    rows = managed_selection(root, "")
    targets = sorted({row["target"] for row in rows} | {"linux-x86_64"})
    for size in range(1, len(targets) + 1):
        for selected in itertools.combinations(targets, size):
            rows.extend(managed_selection(root, json.dumps(selected)))
    return {"include": list({json.dumps(row, sort_keys=True): row for row in rows}.values())}


def event_inputs(document: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    events = document.get("on", document.get(True, {}))
    if not isinstance(events, dict):
        return []
    result = []
    for event in ("workflow_call", "workflow_dispatch"):
        details = events.get(event)
        if isinstance(details, dict):
            result.append((event, details.get("inputs", {})))
    return result


def workflow_events(path: str, documents: dict[str, Any], ancestors: tuple[str, ...] = ()) -> set[str]:
    if path in ancestors:
        raise RoutingError("cyclic reusable workflow calls cannot establish runner event context")
    declared = documents[path].get("on", documents[path].get(True, {}))
    events = {declared} if isinstance(declared, str) else set(declared)
    if "workflow_call" in events:
        events.remove("workflow_call")
        for caller_path, document in documents.items():
            if any(job.get("uses") == "./" + path for job in document.get("jobs", {}).values()):
                events.update(workflow_events(caller_path, documents, (*ancestors, path)))
    return events


def caller_input_values(path: str, name: str, documents: dict[str, Any], repository: str) -> list[Any]:
    result = []
    declared = dict(event_inputs(documents[path])).get("workflow_call", {}).get(name, {})
    for document in documents.values():
        for job in document.get("jobs", {}).values():
            if job.get("uses") != "./" + path:
                continue
            if name not in job.get("with", {}):
                if declared.get("required") and "default" not in declared:
                    raise RoutingError(f"reusable workflow caller must supply runner input {name!r}")
                result.append(declared.get("default", {"boolean": False, "number": 0}.get(declared.get("type"), "")))
                continue
            value = job["with"][name]
            context = {"github.repository": repository, "github.repository_owner": repository.split("/", 1)[0]}
            matrix = job.get("strategy", {}).get("matrix", {})
            rows = matrix_rows(matrix, context, set()) if isinstance(matrix, dict) and matrix else [{}]
            for row in rows:
                result.append(resolve(value, {**context, **{"matrix." + key: item for key, item in row.items()}}))
    return result


def declared_input_values(document: dict[str, Any], name: str) -> list[Any]:
    values = []
    declared = document.get("on", document.get(True, {}))
    events = {declared} if isinstance(declared, str) else set(declared)
    if events - {"workflow_call", "workflow_dispatch"}:
        values.append("")  # Push, schedule, and other direct events do not populate inputs.
    for event, declarations in event_inputs(document):
        if name not in declarations:
            continue
        declaration = declarations[name]
        input_type = declaration.get("type", "string")
        if event == "workflow_dispatch" and input_type not in {"boolean", "choice"}:
            raise RoutingError(f"manual runner input inputs.{name} must declare finite choice options")
        if input_type == "boolean":
            values.extend([False, True])
        elif input_type == "choice":
            values.extend(declaration.get("options", []))
        if "default" in declaration:
            values.append(declaration["default"])
        elif not declaration.get("required"):
            values.append({"boolean": False, "number": 0}.get(input_type, ""))
    return values


def contexts(
    path: str, document: dict[str, Any], value, documents: dict[str, Any], repository: str
) -> list[dict[str, Any]]:
    text = json.dumps(value)
    base = {
        "github.repository": repository,
        "github.repository_owner": repository.split("/", 1)[0],
        "github.event.repository.fork": False,
    }
    domains = {}
    if "github.event_name" in text:
        events = workflow_events(path, documents)
        if not events:
            raise RoutingError("runner event context has no declared trigger or local workflow caller")
        domains["github.event_name"] = sorted(events)
    if "github.event.pull_request.head.repo.fork" in text:
        domains["github.event.pull_request.head.repo.fork"] = [False, True]
    if "github.event.pull_request.head.repo.full_name" in text:
        domains["github.event.pull_request.head.repo.full_name"] = [repository, "contributor/fork"]
    for name in sorted(set(re.findall(r"\binputs\.([A-Za-z_][A-Za-z_0-9-]*)", text))):
        values = caller_input_values(path, name, documents, repository)
        values.extend(declared_input_values(document, name))
        if not values:
            raise RoutingError(f"unknown runner input inputs.{name}; declare choices or use a checked caller")
        domains["inputs." + name] = values
    return [{**base, **dict(zip(domains, row, strict=True))} for row in itertools.product(*domains.values())]


def labels_for(runner) -> list[str]:
    if isinstance(runner, dict):
        runner = runner.get("labels")
    labels = [runner] if isinstance(runner, str) else runner
    if not isinstance(labels, list) or not labels or any(not isinstance(label, str) or not label for label in labels):
        raise RoutingError("unknown or empty runner labels; choose a documented internal pool")
    return labels


def allowed_exception(exceptions: list[dict[str, Any]], path: str, job: str, runner, row: dict[str, Any]) -> bool:
    return any(
        entry["workflow"] == path
        and entry["job"] == job
        and entry["runner"] == runner
        and all(row.get(key) == value for key, value in entry.get("matrix", {}).items())
        for entry in exceptions
    )


def load_policy(root: Path) -> dict[str, Any]:
    policy = tomllib.loads((root / ".github/ci-runners.toml").read_text())
    repository = policy["repository"]
    internal = policy["internal_runners"]
    if not isinstance(repository, str) or "/" not in repository:
        raise RoutingError("repository must identify the upstream owner/repository")
    if not isinstance(internal, list) or not internal or any(not isinstance(label, str) for label in internal):
        raise RoutingError("internal_runners must list the existing runner pools")
    for entry in policy.get("hosted_exceptions", []):
        for field in ("workflow", "job", "runner", "reason", "evidence"):
            if not entry.get(field):
                raise RoutingError(f"hosted exception requires {field}")
        if not isinstance(entry.get("matrix", {}), dict):
            raise RoutingError("hosted exception matrix must match an exact target")
    return policy


def load_workflows(root: Path) -> dict[str, Any]:
    documents = {}
    for directory in (".github/workflows", ".github/ci-examples"):
        for path in sorted((root / directory).rglob("*")):
            if path.is_file() and path.suffix in {".yml", ".yaml"}:
                document = yaml.safe_load(path.read_text())
                if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
                    raise RoutingError(f"{path.relative_to(root)} must define workflow jobs")
                documents[path.relative_to(root).as_posix()] = document
    return documents


def runner_matrix(
    root: Path, path: str, job: dict[str, Any], document: dict[str, Any], context: dict[str, Any]
) -> list[dict[str, Any]]:
    needed = set(re.findall(r"\bmatrix\.([A-Za-z_][A-Za-z_0-9-]*)", json.dumps(job.get("runs-on"))))
    if not needed:
        return [{}]
    matrix = job.get("strategy", {}).get("matrix", {})
    if not isinstance(matrix, dict):
        try:
            matrix = resolve(matrix, context)
        except RoutingError:
            matrix = registered_matrix(root, path, job, document)
    if not isinstance(matrix, dict):
        raise RoutingError("runner matrix must expand to an object")
    rows = matrix_rows(matrix, context, needed)
    if not rows:
        raise RoutingError("runner matrix has no validated rows")
    return rows


def runs_in_repository(job: dict[str, Any], repository: str) -> bool:
    condition = job.get("if")
    if not isinstance(condition, str) or "github.repository" not in condition:
        return True
    expression = condition if "${{" in condition else "${{ " + condition + " }}"
    try:
        return truthy(
            resolve(
                expression, {"github.repository": repository, "github.repository_owner": repository.split("/", 1)[0]}
            )
        )
    except RoutingError:
        return True  # Other admission conditions are not runner routing evidence.


def check_job(root: Path, path: str, name: str, documents: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    document = documents[path]
    job = document["jobs"][name]
    if not isinstance(job, dict):
        raise RoutingError("job must define a runner or reusable workflow")
    if not runs_in_repository(job, policy["repository"]):
        return []
    if "uses" in job:
        target = job["uses"]
        if not isinstance(target, str) or target.removeprefix("./") not in documents:
            raise RoutingError("unknown reusable workflow runner; use a checked local workflow")
        return []  # Called jobs are scanned with their input declarations and actual callers.
    violations = []
    runs_on = job.get("runs-on")
    for context in contexts(path, document, runs_on, documents, policy["repository"]):
        for row in runner_matrix(root, path, job, document, context):
            runner = resolve(runs_on, {**context, **{"matrix." + key: value for key, value in row.items()}})
            labels = labels_for(runner)
            if any(label in policy["internal_runners"] for label in labels):
                continue
            if len(labels) == 1 and re.fullmatch(r"(?:windows|macos)-[A-Za-z0-9_.-]+", labels[0]):
                continue
            if allowed_exception(policy.get("hosted_exceptions", []), path, name, runner, row):
                continue
            detail = f" matrix {json.dumps(row, sort_keys=True)}" if row else ""
            problem = (
                "hosted Linux runner" if any(label.startswith("ubuntu-") for label in labels) else "unknown runner"
            )
            violations.append(
                f"{path}: job {name}{detail}: {problem} {runner!r}; choose an internal pool "
                f"or document this job's capability exception. See {GUIDE}"
            )
    return violations


def check_repository(root: Path) -> list[str]:
    """Return actionable routing violations; do not mutate or dispatch workflows."""
    try:
        policy = load_policy(root)
        documents = load_workflows(root)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        return [f"runner policy configuration: {error}; see {GUIDE}"]
    violations = []
    for path, document in documents.items():
        for name in document["jobs"]:
            try:
                violations.extend(check_job(root, path, name, documents, policy))
            except (RoutingError, TypeError, KeyError) as error:
                violations.append(f"{path}: job {name}: {error}; see {GUIDE}")
    return list(dict.fromkeys(violations))


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: current directory)")
    args = parser.parse_args(arguments)
    violations = check_repository(args.root.resolve())
    if violations:
        print("\n".join(violations), file=sys.stderr)
        return 1
    print("Workflow and example runner routes match the internal Linux policy.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
