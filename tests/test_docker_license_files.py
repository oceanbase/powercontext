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

"""Contract tests for the license files in the container build inputs.

The image installs the project wheel from the subset of the checkout copied into the builder stage.
That subset must carry every file declared by ``project.license-files``; otherwise the installed
distribution silently loses the third-party notices during a Docker build even though a checkout
build keeps them.
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_DOCKERFILES = (
    _ROOT / "docker" / "Dockerfile",
    _ROOT / "deploy" / "observability" / "Dockerfile",
)
_SYNC_MARKER = "ci_python_mirror.py"


def _declared_license_files() -> list[Path]:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared: list[Path] = []
    for pattern in project["license-files"]:
        matches = sorted(Path(match).relative_to(_ROOT) for match in glob.glob(str(_ROOT / pattern)))
        assert matches, f"license-files pattern did not match any file: {pattern}"
        declared.extend(matches)
    return declared


def _builder_copies(dockerfile: Path) -> list[tuple[str, str]]:
    """Return the non-stage ``COPY`` instructions that seed the project build."""

    copies: list[tuple[str, str]] = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if _SYNC_MARKER in stripped:
            break
        if not stripped.startswith("COPY "):
            continue
        tokens = shlex.split(stripped)
        if not tokens or tokens[0] != "COPY":
            continue
        if any(token.startswith("--from") for token in tokens[1:]):
            continue
        arguments = [argument for argument in tokens[1:] if not argument.startswith("--")]
        if len(arguments) < 2:
            continue
        copies.extend((source, arguments[-1]) for source in arguments[:-1])
    return copies


def _copied_files(dockerfile: Path) -> set[Path]:
    copied: set[Path] = set()
    for source, _destination in _builder_copies(dockerfile):
        source_path = _ROOT / source
        assert source_path.exists(), f"{dockerfile.name} copies a missing build input: {source}"
        if source_path.is_dir():
            copied.update(path.relative_to(_ROOT) for path in source_path.rglob("*") if path.is_file())
        else:
            copied.add(source_path.relative_to(_ROOT))
    return copied


def _materialize_build_input(dockerfile: Path, destination: Path) -> None:
    for source, destination_path in _builder_copies(dockerfile):
        source_path = _ROOT / source
        target = destination / destination_path
        if source_path.is_dir():
            shutil.copytree(source_path, target, dirs_exist_ok=True)
            continue
        if target == destination or target.is_dir() or destination_path.endswith(("/", "/.")):
            target = target / source_path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)


def _build_wheel(project: Path, out_dir: Path) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required to build the container input wheel")
    environment = {**os.environ, "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0"}
    try:
        result = subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(out_dir), str(project)],
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("wheel build timed out")
    assert result.returncode == 0, f"uv build failed:\n{result.stdout}\n{result.stderr}"
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected one wheel, found: {wheels}"
    return wheels[0]


@pytest.mark.parametrize("dockerfile", _DOCKERFILES, ids=lambda path: path.parent.name)
def test_container_builder_copies_declared_license_files(dockerfile: Path) -> None:
    copied = _copied_files(dockerfile)
    missing = [str(path) for path in _declared_license_files() if path not in copied]
    assert not missing, f"{dockerfile.relative_to(_ROOT)} omits declared license files: {missing}"


@pytest.mark.parametrize("dockerfile", _DOCKERFILES, ids=lambda path: path.parent.name)
def test_container_input_wheel_retains_declared_license_files(dockerfile: Path, tmp_path: Path) -> None:
    project = tmp_path / "build-input"
    project.mkdir()
    _materialize_build_input(dockerfile, project)
    wheel = _build_wheel(project, tmp_path / "dist")

    declared = sorted(str(path) for path in _declared_license_files())
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        license_members = sorted(
            name.split(".dist-info/licenses/", 1)[1] for name in names if ".dist-info/licenses/" in name
        )
        metadata_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
        metadata = archive.read(metadata_name).decode("utf-8")

    license_files = sorted(
        match.group(1) for line in metadata.splitlines() if (match := re.match(r"License-File: (.+)", line))
    )
    assert license_members == declared, f"wheel license files differ: {license_members} != {declared}"
    assert license_files == declared, f"METADATA License-File entries differ: {license_files} != {declared}"
