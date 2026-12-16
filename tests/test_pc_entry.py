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

"""The standalone ``pc`` entry point: version, help, and module execution."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import version

import pytest
from click.utils import strip_ansi
from typer.testing import CliRunner

from powercontext.cli.pc.app import app


def test_version_reports_the_python_launcher_and_package_version() -> None:
    package_version = version("powercontext")

    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"pc {package_version} (python; powercontext {package_version})"


def test_help_lists_only_pc_commands_and_points_to_the_full_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI terminals get colored Rich help, which splits phrases with escape codes; assert on the visible text.
    monkeypatch.setenv("FORCE_COLOR", "1")

    result = CliRunner().invoke(app, ["--help"])
    output = strip_ansi(result.output)

    assert result.exit_code == 0
    assert "status" in output
    assert "Advanced: powercontext --help" in output
    # Commands from the `powercontext.cli` entry-point group belong to `powercontext`, not `pc`.
    for legacy in ("setup", "doctor", "service", "server"):
        assert f" {legacy} " not in output


def test_module_execution_matches_the_console_script() -> None:
    package_version = version("powercontext")

    completed = subprocess.run(
        [sys.executable, "-m", "powercontext.cli.pc", "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == f"pc {package_version} (python; powercontext {package_version})"
