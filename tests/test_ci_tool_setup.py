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

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.fixture
def tool_environment(tmp_path):
    workspace = tmp_path / "workspace"
    manifest = workspace / "desktop/src-tauri/Cargo.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[package]\nname="fixture"\nversion="0.1.0"\n')
    cargo_home = tmp_path / "cargo"
    cargo_home.mkdir()
    commands = tmp_path / "bin"
    commands.mkdir()
    events = tmp_path / "events.jsonl"
    rustup = commands / "rustup"
    rustup.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "config = Path(os.environ['CARGO_HOME']) / 'config.toml'\n"
        "body = config.read_text() if config.exists() else ''\n"
        "event = {'args': args, 'distribution': os.environ.get('RUSTUP_DIST_SERVER'), "
        "'no_proxy': os.environ.get('NO_PROXY'), 'config': body}\n"
        "with open(os.environ['TEST_TOOL_EVENTS'], 'a') as output:\n"
        "    output.write(json.dumps(event) + '\\n')\n"
        "if args[0] == 'component':\n"
        "    print(os.environ.get('TEST_COMPONENTS', ''))\n"
        "if len(args) > 2 and args[2] == 'rustc':\n"
        "    print('rustc 1.95.0\\nhost: x86_64-unknown-linux-gnu')\n"
        "if args[:2] == ['toolchain', 'install'] and os.environ.get('TEST_SELF_UPDATE_UNAVAILABLE') == 'true':\n"
        "    if '--no-self-update' not in args:\n"
        "        raise SystemExit('toolchain installed but unrelated manager update is unavailable')\n"
        "if args[:2] == ['toolchain', 'install'] and os.environ.get('TEST_FAIL_MIRROR') == 'true':\n"
        "    if os.environ.get('RUSTUP_DIST_SERVER') != 'https://static.rust-lang.org':\n"
        "        raise SystemExit(1)\n"
        "if 'fetch' in args:\n"
        "    manifest = Path(args[args.index('--manifest-path') + 1])\n"
        "    if not manifest.is_file():\n"
        "        raise SystemExit('Cargo manifest is missing in the invoked working directory')\n"
        "    if '--locked' not in args:\n"
        "        raise SystemExit('dependency fetch must preserve the lockfile')\n"
        "    if os.environ.get('TEST_FAIL_MIRROR') == 'true' and 'rsproxy.cn' in body:\n"
        "        raise SystemExit(1)\n"
    )
    rustup.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": str(commands) + os.pathsep + os.environ["PATH"],
        "CARGO_HOME": str(cargo_home),
        "GITHUB_WORKSPACE": str(workspace),
        "TEST_TOOL_EVENTS": str(events),
        "PC_CI_PACKAGE_CACHE_ENDPOINT": "http://cache.example.org:8080",
        "NO_PROXY": "existing.example.org",
    }

    def run(action_name, inputs=None, extra_environment=None, caller_directory=None):
        action = yaml.safe_load((ROOT / ".github/actions" / action_name / "action.yml").read_text())
        resolved = {name: definition.get("default", "") for name, definition in action["inputs"].items()}
        resolved.update(inputs or {})
        step = action["runs"]["steps"][0]
        env = {**environment, **(extra_environment or {})}
        for name, value in step.get("env", {}).items():
            env[name] = resolved[value.removeprefix("${{ inputs.").removesuffix(" }}")]
        directory = caller_directory or workspace
        if step.get("working-directory") == "${{ github.workspace }}":
            directory = workspace
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step["run"]],  # noqa: S607 - execute the composite action shell
            cwd=directory,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    return SimpleNamespace(
        run=run,
        workspace=workspace,
        cargo_home=cargo_home,
        env=environment,
        events=lambda: [json.loads(line) for line in events.read_text().splitlines()],
    )


def test_complete_installed_rust_toolchain_does_not_download_again(tool_environment):
    result = tool_environment.run(
        "setup-rust-toolchain",
        {"components": "rustfmt clippy"},
        {"TEST_COMPONENTS": "rustfmt-x86_64-unknown-linux-gnu\nclippy-x86_64-unknown-linux-gnu"},
    )

    assert result.returncode == 0, result.stderr
    assert not any(event["args"][:2] == ["toolchain", "install"] for event in tool_environment.events())


def test_missing_rust_component_is_installed_with_official_download_fallback(tool_environment):
    result = tool_environment.run(
        "setup-rust-toolchain",
        {"components": "rustfmt clippy"},
        {"TEST_COMPONENTS": "rustfmt-x86_64-unknown-linux-gnu", "TEST_FAIL_MIRROR": "true"},
    )

    assert result.returncode == 0, result.stderr
    downloads = [event for event in tool_environment.events() if event["args"][:2] == ["toolchain", "install"]]
    assert [event["distribution"] for event in downloads] == [
        "http://cache.example.org:8080/rustup",
        "https://static.rust-lang.org",
    ]
    assert all("clippy" in event["args"] for event in downloads)
    assert all(event["no_proxy"] == "existing.example.org,cache.example.org" for event in downloads)


def test_toolchain_setup_does_not_depend_on_updating_the_rustup_manager(tool_environment):
    result = tool_environment.run(
        "setup-rust-toolchain",
        {"components": "rustfmt clippy"},
        {"TEST_SELF_UPDATE_UNAVAILABLE": "true"},
    )

    assert result.returncode == 0, result.stderr


def test_cargo_mirror_configuration_is_available_to_later_subprocesses(tool_environment):
    result = tool_environment.run("setup-cargo-mirror", {"manifest-path": "desktop/src-tauri/Cargo.toml"})
    assert result.returncode == 0, result.stderr
    config = tool_environment.cargo_home / "config.toml"
    before = config.read_bytes()

    child = subprocess.run(
        [  # noqa: S607 - exercise a later shell child like a build tool would
            "bash",
            "-e",
            "-c",
            "rustup run 1.95.0 cargo fetch --locked --manifest-path desktop/src-tauri/Cargo.toml",
        ],
        cwd=tool_environment.workspace,
        env=tool_environment.env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert child.returncode == 0, child.stderr
    assert "sparse+https://rsproxy.cn/index/" in tool_environment.events()[-1]["config"]
    assert config.read_bytes() == before


def test_cargo_download_failure_removes_owned_mirror_before_official_fetch(tool_environment):
    result = tool_environment.run(
        "setup-cargo-mirror",
        {"manifest-path": "desktop/src-tauri/Cargo.toml", "target": "aarch64-unknown-linux-gnu"},
        {"TEST_FAIL_MIRROR": "true"},
    )

    assert result.returncode == 0, result.stderr
    attempts = [event for event in tool_environment.events() if "fetch" in event["args"]]
    assert len(attempts) == 2
    assert "rsproxy.cn" in attempts[0]["config"]
    assert attempts[1]["config"] == ""
    assert all("--locked" in event["args"] and "aarch64-unknown-linux-gnu" in event["args"] for event in attempts)
    assert not (tool_environment.cargo_home / "config.toml").exists()


@pytest.mark.parametrize("location", ["cargo-home", "workspace"])
def test_existing_cargo_source_configuration_is_preserved(tool_environment, location):
    config = (
        tool_environment.cargo_home / "config.toml"
        if location == "cargo-home"
        else tool_environment.workspace / ".cargo/config.toml"
    )
    config.parent.mkdir(exist_ok=True)
    body = '[source.crates-io]\nreplace-with="existing"\n[source.existing]\nregistry="https://registry.example.org"\n'
    config.write_text(body)

    result = tool_environment.run("setup-cargo-mirror", {"manifest-path": "desktop/src-tauri/Cargo.toml"})

    assert result.returncode == 0, result.stderr
    assert config.read_text() == body
    if location == "workspace":
        assert not (tool_environment.cargo_home / "config.toml").exists()


def test_manifest_path_is_resolved_from_workspace_when_caller_uses_another_directory(tool_environment):
    result = tool_environment.run(
        "setup-cargo-mirror",
        {"manifest-path": "desktop/src-tauri/Cargo.toml"},
        caller_directory=tool_environment.workspace / "desktop",
    )

    assert result.returncode == 0, result.stderr
    assert any("fetch" in event["args"] for event in tool_environment.events())
