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

"""Distribution integrity and release identity at the downloadable archive boundary."""

import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

import gateway_distribution as distribution
import pytest

VERSION = "1.6.0"
COMMIT = "a" * 40
TARGET = "x86_64-unknown-linux-gnu"
WINDOWS_TARGET = distribution.WINDOWS_TARGET


@pytest.fixture(autouse=True)
def cross_host_binary_identity(monkeypatch):
    """Avoid executing non-native shell fixtures while keeping archive checks real."""
    real_check_output = distribution.subprocess.check_output

    def report(command, **kwargs):
        binary = Path(command[0])
        if os.name != "nt" and not binary.name.endswith(".exe"):
            return real_check_output(command, **kwargs)
        text = binary.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# identity: "):
                return line.removeprefix("# identity: ")
        return "wrong build"

    monkeypatch.setattr(distribution.subprocess, "check_output", report)


def fixture_binary(path: Path, target: str = TARGET) -> Path:
    # Unix executes this fixture directly. Windows uses the identity marker above;
    # native PE execution is independently exercised by the release workflow.
    identity = distribution.version_line(VERSION, COMMIT, target)
    path.write_text(f"#!/bin/sh\n# identity: {identity}\nprintf '%s\\n' '{identity}'\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def archive(tmp_path):
    return distribution.package(fixture_binary(tmp_path / "fixture"), tmp_path / "dist", VERSION, COMMIT, TARGET)


def rewrite_archive(archive, replacement):
    files = {}
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as source:
            for name in source.namelist():
                files[name] = source.read(name)
        replacement(files)
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for name, content in files.items():
                output.writestr(name, content)
    else:
        with tarfile.open(archive, "r:gz") as source:
            for member in source.getmembers():
                stream = source.extractfile(member)
                assert stream is not None
                files[member.name] = stream.read()
        replacement(files)
        with tarfile.open(archive, "w:gz") as output:
            for name, content in files.items():
                member = tarfile.TarInfo(name)
                member.mode = 0o755 if name in {"pc-gateway", "pc-gateway.exe"} else 0o644
                member.size = len(content)
                output.addfile(member, io.BytesIO(content))
    archive.with_name(archive.name + ".sha256").write_text(f"{distribution.sha256(archive)}  {archive.name}\n")


@pytest.mark.parametrize("target", [TARGET, "aarch64-unknown-linux-gnu", WINDOWS_TARGET])
def test_downloaded_archive_preserves_executable_and_identity(tmp_path, target):
    archive = distribution.package(
        fixture_binary(tmp_path / "fixture", target), tmp_path / "dist", VERSION, COMMIT, target
    )
    binary = distribution.unpack(archive, tmp_path / "installed", VERSION, COMMIT, target)
    assert binary.is_file()
    assert binary.name == distribution.binary_name(target)
    if os.name != "nt" and not distribution.is_windows(target):
        assert os.access(binary, os.X_OK)
    metadata = json.loads((binary.parent / "manifest.json").read_text())
    assert metadata["source_commit"] == COMMIT
    assert metadata["minimum_platform"] == distribution.TARGETS[target]
    assert archive.name.endswith(".zip") == distribution.is_windows(target)
    checksum = archive.with_name(archive.name + ".sha256").read_text()
    assert checksum == f"{distribution.sha256(archive)}  {archive.name}\n"


def test_corrupt_download_is_rejected_before_extraction(archive, tmp_path):
    with archive.open("ab") as output:
        output.write(b"corrupt")
    with pytest.raises(ValueError, match="Archive checksum mismatch"):
        distribution.unpack(archive, tmp_path / "installed", VERSION, COMMIT, TARGET)
    assert not (tmp_path / "installed").exists()


def test_wrong_commit_is_rejected(archive):
    with pytest.raises(ValueError, match="Binary or release identity mismatch"):
        distribution.inspect_archive(archive, VERSION, "b" * 40, TARGET)


def test_binary_tampering_is_rejected_even_with_new_archive_checksum(archive):
    rewrite_archive(archive, lambda files: files.update({"pc-gateway": b"different binary"}))
    with pytest.raises(ValueError, match="Binary or release identity mismatch"):
        distribution.inspect_archive(archive, VERSION, COMMIT, TARGET)


def test_path_traversal_is_rejected_before_extraction(archive, tmp_path):
    rewrite_archive(archive, lambda files: files.update({"../escape": b"bad"}))
    with pytest.raises(ValueError, match="Invalid archive members"):
        distribution.unpack(archive, tmp_path / "installed", VERSION, COMMIT, TARGET)
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize(
    "escaped_name",
    [
        "../escape",
        "..\\escape",
        "/tmp/gateway-escape",  # noqa: S108 - intentional unsafe archive member
    ],
)
def test_windows_path_traversal_is_rejected_before_extraction(tmp_path, escaped_name):
    target = WINDOWS_TARGET
    archive = distribution.package(
        fixture_binary(tmp_path / "fixture", target), tmp_path / "dist", VERSION, COMMIT, target
    )
    rewrite_archive(archive, lambda files: files.update({escaped_name: b"bad"}))

    with pytest.raises(ValueError, match="Invalid archive members"):
        distribution.unpack(archive, tmp_path / "installed", VERSION, COMMIT, target)

    assert not (tmp_path / "installed").exists()
    assert not (tmp_path / "escape").exists()


def test_binary_report_must_match_manifest_after_unpack(archive, tmp_path):
    def replace_binary(files):
        files["pc-gateway"] = b"#!/bin/sh\necho 'wrong build'\n"
        metadata = json.loads(files["manifest.json"])
        metadata["binary_sha256"] = distribution.hashlib.sha256(files["pc-gateway"]).hexdigest()
        files["manifest.json"] = json.dumps(metadata).encode()

    rewrite_archive(archive, replace_binary)
    with pytest.raises(ValueError, match="Executable version mismatch"):
        distribution.unpack(archive, tmp_path / "installed", VERSION, COMMIT, TARGET)


def test_catalog_requires_every_platform_with_same_release_identity(tmp_path):
    output = tmp_path / "dist"
    for target in distribution.TARGETS:
        binary = fixture_binary(tmp_path / "fixture", target)
        distribution.package(binary, output, VERSION, COMMIT, target)
    distribution.catalog(output, VERSION, COMMIT)
    metadata = json.loads((output / "powercontext-gateway-manifest.json").read_text())
    assert {item["target"] for item in metadata} == set(distribution.TARGETS)
    assert len(metadata) == 5
    assert len((output / "powercontext-gateway-SHA256SUMS").read_text().splitlines()) == 5
    assert (output / distribution.archive_name(VERSION, WINDOWS_TARGET)).is_file()
    next(output.glob("*.zip")).unlink()
    with pytest.raises(ValueError, match="All five Gateway platforms are required"):
        distribution.catalog(output, VERSION, COMMIT)
