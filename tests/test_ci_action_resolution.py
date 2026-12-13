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

# ruff: noqa: S607 - exercise checked-in composite steps with the runner's bash

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
LOCAL_ACTION = "./.github/actions/"
REMOTE_ACTIONS = ("$/.github/actions/", "oceanbase/powercontext/.github/actions/")


def workflow_actions(path: Path) -> list[str]:
    workflow = yaml.safe_load(path.read_text())
    return [step["uses"] for job in workflow["jobs"].values() for step in job.get("steps", []) if "uses" in step]


def self_action_path(reference: str) -> Path | None:
    for prefix in (LOCAL_ACTION, *REMOTE_ACTIONS):
        if reference.startswith(prefix):
            return ROOT / ".github/actions" / reference.removeprefix(prefix).split("@", 1)[0] / "action.yml"
    return None


def action_closure(references: list[str]) -> list[tuple[str, str]]:
    pending = [("workflow", reference) for reference in references]
    visited = set()
    result = []
    while pending:
        caller, reference = pending.pop()
        path = self_action_path(reference)
        if path is None:
            continue
        result.append((caller, reference))
        if path in visited:
            continue
        visited.add(path)
        action = yaml.safe_load(path.read_text())
        pending.extend(
            (str(path.relative_to(ROOT)), step["uses"]) for step in action["runs"]["steps"] if "uses" in step
        )
    return result


@pytest.mark.parametrize(
    "workflow",
    sorted(
        path
        for path in (ROOT / ".github/workflows").glob("*.yml")
        if path.name not in {"build-artifacts.yml", "gateway-distribution.yml"}
    ),
    ids=lambda path: path.name,
)
def test_ordinary_ci_does_not_download_self_repository_for_actions(workflow: Path) -> None:
    remote = [
        f"{caller} -> {reference}"
        for caller, reference in action_closure(workflow_actions(workflow))
        if reference.startswith(REMOTE_ACTIONS)
    ]
    assert not remote, "Remote self actions download the repository again:\n" + "\n".join(remote)


def test_old_release_build_helpers_do_not_depend_on_checkout_actions() -> None:
    references = workflow_actions(ROOT / ".github/workflows/build-artifacts.yml")
    closure = action_closure(references)
    assert closure, "Release builds must select their helpers from the workflow revision"
    local = [f"{caller} -> {reference}" for caller, reference in closure if reference.startswith(LOCAL_ACTION)]
    assert not local, "Old release checkouts may lack workflow helpers:\n" + "\n".join(local)


def test_gateway_historical_source_keeps_new_rust_tools_on_workflow_revision() -> None:
    references = workflow_actions(ROOT / ".github/workflows/gateway-distribution.yml")
    helpers = {"setup-rust-toolchain", "setup-rust-cache", "setup-cargo-mirror", "cache-save"}
    protected = [
        reference
        for reference in references
        if (path := self_action_path(reference)) is not None and path.parent.name in helpers
    ]
    selected_helpers = {
        path.parent.name for reference in protected if (path := self_action_path(reference)) is not None
    }
    assert selected_helpers == helpers
    assert all(reference.startswith("$/.github/actions/") for reference in protected)
    local = [
        f"{caller} -> {reference}"
        for caller, reference in action_closure(protected)
        if reference.startswith(LOCAL_ACTION)
    ]
    assert not local, "Historical Gateway sources must not supply the Rust workflow helpers:\n" + "\n".join(local)
    # Existing source-owned helpers retain their contract. The historical-source
    # exception must not make every new Gateway action a repository download.
    ordinary = [reference for reference in references if reference not in protected]
    remote = [
        f"{caller} -> {reference}"
        for caller, reference in action_closure(ordinary)
        if reference.startswith(REMOTE_ACTIONS)
    ]
    assert not remote, "Only the historical Rust tool closure uses workflow-owned self actions:\n" + "\n".join(remote)


@pytest.mark.parametrize(
    "helper",
    ["cache", "cache-restore", "cache-save", "setup-uv", "cache-pip", "setup-bundle-builder", "setup-rust-cache"],
)
def test_remote_cache_backend_runs_its_own_tool_with_an_old_checkout(tmp_path: Path, helper: str) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci_cache.py").write_text("raise RuntimeError('old checkout cache tool must not run')\n")
    action_path = ROOT / ".github/actions" / helper
    action = yaml.safe_load((action_path / "action.yml").read_text())
    backend = next((step for step in action["runs"]["steps"] if step.get("id") == "backend"), {})
    assert "run" in backend, "The workflow helper must select its backend without fetching another self action"
    output = tmp_path / "output"
    environment = tmp_path / "environment"
    env = dict(os.environ, GITHUB_ACTION_PATH=str(action_path), GITHUB_OUTPUT=str(output), GITHUB_ENV=str(environment))
    env.update(RUNNER_OS="Linux", RUNNER_ENVIRONMENT="github-hosted")
    result = subprocess.run(["bash", "-e", "-c", backend["run"]], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert output.read_text() == "backend=github\n"
    assert not environment.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Internal Rust snapshot and cleanup steps run on Linux")
def test_remote_rust_cache_uses_its_tools_for_historical_source_and_cleanup(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci_cache.py").write_text("raise RuntimeError('historical checkout cache tool must not run')\n")
    workspace = tmp_path / "gateway"
    workspace.mkdir()
    (workspace / "Cargo.toml").write_text('[package]\nname = "current-workspace"\nversion = "1.0.0"\n')
    (workspace / "Cargo.lock").write_text("version = 4\n")
    source = workspace / "lib.rs"
    source.write_text("pub fn value() -> u32 { 1 }\n")
    tools = tmp_path / "tools"
    tools.mkdir()
    # The native Cargo build is covered elsewhere. Fixed no-network tool output
    # isolates whether these actual composite commands use the workflow's script.
    (tools / "rustc").write_text(f"#!{sys.executable}\nprint('rustc fixture')\n")
    (tools / "cargo").write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'workspace_members': ['workspace-id'], "
        "'packages': [{'id': 'workspace-id', 'name': 'current-workspace'}]}))\n"
    )
    for tool in tools.iterdir():
        tool.chmod(0o755)
    action_path = ROOT / ".github/actions/setup-rust-cache"
    action = yaml.safe_load((action_path / "action.yml").read_text())
    snapshot = next(step for step in action["runs"]["steps"] if step.get("id") == "snapshot")
    cleanup = next(step for step in action["runs"]["steps"] if "cargo-clean" in step.get("run", ""))
    output = tmp_path / "output"
    env = dict(
        os.environ,
        GITHUB_ACTION_PATH=str(action_path),
        GITHUB_OUTPUT=str(output),
        CI_CACHE_WORKSPACES="gateway -> target",
        CI_CACHE_SHARED_KEY="historical-source",
        CI_CACHE_KEY="",
        CI_CACHE_BIN="true",
        CARGO_HOME=str(tmp_path / "cargo-home"),
        PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
    )

    def fingerprint() -> str:
        output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-c", snapshot["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert str(workspace / "target") in output.read_text()
        assert str(tmp_path / "cargo-home" / "registry") in output.read_text()
        return next(line for line in output.read_text().splitlines() if line.startswith("cache-key="))

    original = fingerprint()
    source.write_text("pub fn value() -> u32 { 2 }\n")
    assert fingerprint() != original
    workspace_fingerprint = workspace / "target/debug/.fingerprint/current-workspace-abcdef"
    dependency_fingerprint = workspace / "target/debug/.fingerprint/dependency-abcdef"
    workspace_build = workspace / "target/debug/build/current-workspace-abcdef"
    for path in (workspace_fingerprint, dependency_fingerprint, workspace_build):
        path.mkdir(parents=True)
        (path / "retained").write_text("artifact\n")
    result = subprocess.run(["bash", "-e", "-c", cleanup["run"]], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not workspace_fingerprint.exists()
    assert not workspace_build.exists()
    assert (dependency_fingerprint / "retained").read_text() == "artifact\n"


def test_remote_pip_cache_fingerprints_the_checkout_with_its_own_tool(tmp_path: Path) -> None:
    pytest.importorskip("pip")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci_cache.py").write_text("raise RuntimeError('old checkout cache tool must not run')\n")
    requirements = tmp_path / "requirements.lock"
    requirements.write_text("fixture==1.0 --hash=sha256:abc\n")
    action_path = ROOT / ".github/actions/cache-pip"
    action = yaml.safe_load((action_path / "action.yml").read_text())
    snapshot = next(step for step in action["runs"]["steps"] if step.get("id") == "snapshot")
    output = tmp_path / "output"
    env = dict(os.environ, GITHUB_ACTION_PATH=str(action_path), GITHUB_OUTPUT=str(output))
    env.update(
        CI_CACHE_PYTHON=sys.executable,
        CI_CACHE_DEPENDENCY_PATH="requirements.lock",
        PIP_CACHE_DIR=str(tmp_path / "pip-cache"),
    )

    def fingerprint() -> str:
        output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-c", snapshot["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        return next(line for line in output.read_text().splitlines() if line.startswith("cache-key="))

    original = fingerprint()
    requirements.write_text("fixture==2.0 --hash=sha256:def\n")
    assert fingerprint() != original


def test_remote_builder_uses_workflow_tool_pins_and_writes_to_old_checkout(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "prepare_bundle_dependencies.py").write_text("raise RuntimeError('old packaging tool must not run')\n")
    (scripts / "managed_resource_build_tools.json").write_text("old packaging pins must not be used")
    action_path = ROOT / ".github/actions/setup-bundle-builder"
    action = yaml.safe_load((action_path / "action.yml").read_text())
    plan = next(step for step in action["runs"]["steps"] if step.get("id") == "plan")
    output = tmp_path / "output"
    work = "build/artifact-input"
    env = dict(os.environ, GITHUB_ACTION_PATH=str(action_path), GITHUB_OUTPUT=str(output), BUNDLE_WORK=work)
    result = subprocess.run(["bash", "-e", "-c", plan["run"]], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / work / "build-tools.json").read_bytes() == (
        ROOT / "scripts/managed_resource_build_tools.json"
    ).read_bytes()
    cache_path = str((tmp_path / work / "build-tool-wheels").resolve())
    assert json.loads(result.stdout)["cache-path"] == cache_path
    assert f"cache-path={cache_path}" in output.read_text()


def test_automatic_cache_save_paths_survive_nested_post_context() -> None:
    # actions/runner#2009 and #2800 discard nested composite steps/inputs at
    # post cleanup. Cache preserves its keys in state, but rereads its path.
    failures = []

    def visit(reference: str, callers: tuple[str, ...]) -> None:
        path = self_action_path(reference)
        if path is None:
            return
        action = yaml.safe_load(path.read_text())
        scope = (*callers, str(path.parent.relative_to(ROOT)))
        for step in action["runs"].get("steps", []):
            uses = step.get("uses", "")
            if uses.split("@", 1)[0] in {"actions/cache", "runs-on/cache"}:
                cache_path = step["with"]["path"]
                if len(scope) > 1 and re.search(r"\$\{\{[^}]*\b(?:steps|inputs)\.", cache_path):
                    failures.append(f"{' -> '.join(scope)}: post-save path loses its source: {cache_path}")
            else:
                visit(uses, scope)

    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        for reference in workflow_actions(workflow):
            visit(reference, ())
    assert not failures, "Cache post-save must retain its original paths:\n" + "\n".join(sorted(set(failures)))
