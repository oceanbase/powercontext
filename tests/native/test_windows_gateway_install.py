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

"""Focused Windows Gateway installer behavior without uv or a release download."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "website/public/install.ps1"
VERSION = "1.2.0"
COMMIT = "a" * 40
TARGET = "x86_64-pc-windows-msvc"
ARCHIVE_NAME = f"powercontext-gateway-{VERSION}-{TARGET}.zip"

SYSTEM_POWERSHELL = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / (
    "System32/WindowsPowerShell/v1.0/powershell.exe"
)
POWERSHELL = str(SYSTEM_POWERSHELL) if SYSTEM_POWERSHELL.is_file() else shutil.which("powershell")
pytestmark = pytest.mark.skipif(sys.platform != "win32" or not POWERSHELL, reason="requires Windows PowerShell")


def environment(tmp_path: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "POWERCONTEXT_", "CONTRACT_")) and key != "PSMODULEPATH"
    }
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TEMP=str(tmp_path),
        TMP=str(tmp_path),
    )
    return env


def run_powershell(
    script: Path, tmp_path: Path, env: dict[str, str], arguments: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *(arguments or [])],
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    )


@pytest.fixture(scope="session")
def gateway_candidate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    system_root = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
    compiler = system_root / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        compiler = system_root / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
    if not compiler.is_file():
        pytest.skip("Windows .NET Framework C# compiler is unavailable")
    directory = tmp_path_factory.mktemp("gateway-candidate")
    source = directory / "GatewayFixture.cs"
    source.write_text(
        """using System;
public static class GatewayFixture {
    public static int Main(string[] args) {
        if (args.Length > 0 && args[0] == "--version") {
            Console.WriteLine(Environment.GetEnvironmentVariable("CONTRACT_GATEWAY_REPORT"));
            return 0;
        }
        if (args.Length > 0 && args[0] == "--help") {
            Console.WriteLine("Gateway help");
            return Environment.GetEnvironmentVariable("CONTRACT_GATEWAY_HELP_EXIT") == "1" ? 1 : 0;
        }
        return 2;
    }
}
""",
        encoding="utf-8",
    )
    candidate = directory / "pc-gateway.exe"
    completed = subprocess.run(
        [str(compiler), "/nologo", "/target:exe", f"/out:{candidate}", str(source)],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    )
    if completed.returncode != 0:
        pytest.fail(f"Could not compile Gateway fixture:\n{completed.stdout}\n{completed.stderr}")
    return candidate


@pytest.fixture(scope="session")
def installer_harness(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("gateway-harness") / "install-gateway.ps1"
    path.write_text(
        r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Source = [IO.File]::ReadAllText($env:CONTRACT_GATEWAY_INSTALLER)
$Marker = '$SavedOutputEncoding'
$Prefix = $Source.Substring(0, $Source.IndexOf($Marker))
. ([scriptblock]::Create($Prefix))

if ($env:CONTRACT_GATEWAY_PLATFORM_CASE -eq '1') {
    try {
        $Target = Select-GatewayTarget -Architecture $env:CONTRACT_GATEWAY_ARCH `
            -Wow64Architecture $env:CONTRACT_GATEWAY_WOW64 `
            -OsVersion ([version]$env:CONTRACT_GATEWAY_OS)
        if ($Target -ne 'x86_64-pc-windows-msvc') { exit 2 }
        exit 0
    }
    catch {
        [Console]::Error.WriteLine($_.Exception.Message)
        exit 1
    }
}

$Version = '1.2.0'
$GatewayTarget = 'x86_64-pc-windows-msvc'
$TempDir = $env:CONTRACT_GATEWAY_TEMP
[IO.Directory]::CreateDirectory($TempDir) | Out-Null

function Save-Download([string]$Url, [string]$Path = '', [int]$Timeout = 30, [switch]$Head) {
    [IO.File]::AppendAllText($env:CONTRACT_GATEWAY_URL_LOG, $Url + [Environment]::NewLine)
    $Source = if ($Url.EndsWith('.sha256')) { $env:CONTRACT_GATEWAY_CHECKSUM } else { $env:CONTRACT_GATEWAY_ARCHIVE }
    [IO.File]::Copy($Source, $Path, $true)
}

$ToolBin = $env:CONTRACT_GATEWAY_TOOL_BIN
$Destination = Join-Path $ToolBin 'pc-gateway.exe'
$Lock = $null
if ($env:CONTRACT_GATEWAY_LOCK -eq '1') {
    $Lock = [IO.File]::Open($Destination, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
}
$Failed = $false
try {
    Install-Gateway $ToolBin
}
catch {
    $Failed = $true
    [Console]::Out.WriteLine("GATEWAY_ERROR: $($_.Exception.Message)")
}
finally {
    if ($Lock) { $Lock.Dispose() }
}
if ($env:CONTRACT_GATEWAY_EXPECT_FAILURE -eq '1') {
    if (-not $Failed) {
        [Console]::Error.WriteLine('Gateway installation unexpectedly succeeded')
        exit 2
    }
    exit 0
}
if ($Failed) { exit 1 }
exit 0
""",
        encoding="utf-8",
    )
    return path


def publish_archive(directory: Path, candidate: Path, failure: str | None = None) -> tuple[Path, Path]:
    binary = candidate.read_bytes()
    manifest = {
        "format": 1,
        "version": VERSION,
        "source_commit": COMMIT,
        "target": TARGET,
        "minimum_platform": "Windows 11 x64",
        "binary_sha256": hashlib.sha256(binary).hexdigest(),
    }
    if failure == "manifest-version":
        manifest["version"] = "9.9.9"
    elif failure == "manifest-target":
        manifest["target"] = "x86_64-unknown-linux-gnu"
    elif failure == "binary-hash":
        manifest["binary_sha256"] = "0" * 64
    archive = directory / ARCHIVE_NAME
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as packaged:
        packaged.writestr("LICENSE", "license\n")
        packaged.writestr("README.md", "readme\n")
        packaged.writestr("manifest.json", json.dumps(manifest))
        packaged.writestr("pc-gateway.exe", binary)
        if failure == "traversal":
            packaged.writestr("../escape", b"bad")
    digest = "0" * 64 if failure == "checksum" else hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = archive.with_name(archive.name + ".sha256")
    checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    return archive, checksum


def run_gateway_install(
    harness: Path,
    tmp_path: Path,
    archive: Path,
    checksum: Path,
    tool_bin: Path,
    *,
    expect_failure: bool,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = environment(tmp_path)
    env.update(
        CONTRACT_GATEWAY_INSTALLER=str(INSTALLER),
        CONTRACT_GATEWAY_ARCHIVE=str(archive),
        CONTRACT_GATEWAY_CHECKSUM=str(checksum),
        CONTRACT_GATEWAY_TEMP=str(tmp_path / "temp"),
        CONTRACT_GATEWAY_TOOL_BIN=str(tool_bin),
        CONTRACT_GATEWAY_URL_LOG=str(tmp_path / "downloads.txt"),
        CONTRACT_GATEWAY_REPORT=f"pc-gateway {VERSION} ({COMMIT}; {TARGET})",
        CONTRACT_GATEWAY_HELP_EXIT="0",
        CONTRACT_GATEWAY_EXPECT_FAILURE="1" if expect_failure else "0",
        CONTRACT_GATEWAY_LOCK="0",
    )
    env.update(extra_env or {})
    return run_powershell(harness, tmp_path, env)


def staging_files(tool_bin: Path) -> list[Path]:
    return [path for path in tool_bin.iterdir() if path.name.startswith(".pc-gateway.")]


def test_gateway_install_verifies_and_replaces_existing_executable(
    tmp_path, gateway_candidate, installer_harness
) -> None:
    archive, checksum = publish_archive(tmp_path, gateway_candidate)
    tool_bin = tmp_path / "bin with spaces and 中文"
    tool_bin.mkdir()
    destination = tool_bin / "pc-gateway.exe"
    destination.write_bytes(b"old gateway")

    result = run_gateway_install(
        installer_harness,
        tmp_path,
        archive,
        checksum,
        tool_bin,
        expect_failure=False,
        extra_env={"POWERCONTEXT_GATEWAY_DOWNLOAD_URL": "https://gateway.example.test/release/"},
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert destination.read_bytes() == gateway_candidate.read_bytes()
    assert staging_files(tool_bin) == []
    urls = (tmp_path / "downloads.txt").read_text(encoding="ascii").splitlines()
    base = "https://gateway.example.test/release"
    assert urls == [f"{base}/{ARCHIVE_NAME}", f"{base}/{ARCHIVE_NAME}.sha256"]


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("checksum", "checksum verification failed"),
        ("manifest-version", "manifest release identity verification failed"),
        ("manifest-target", "manifest release identity verification failed"),
        ("binary-hash", "does not match the manifest binary hash"),
        ("version-report", "reports a different release"),
        ("help", "help verification"),
        ("traversal", "exactly the expected root files"),
    ],
)
def test_gateway_verification_failure_preserves_existing_executable(
    tmp_path, gateway_candidate, installer_harness, failure, message
) -> None:
    archive_failure = (
        failure if failure in {"checksum", "manifest-version", "manifest-target", "binary-hash", "traversal"} else None
    )
    archive, checksum = publish_archive(tmp_path, gateway_candidate, archive_failure)
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    destination = tool_bin / "pc-gateway.exe"
    original = b"existing gateway executable"
    destination.write_bytes(original)
    extra_env = {}
    if failure == "version-report":
        extra_env["CONTRACT_GATEWAY_REPORT"] = f"pc-gateway 9.9.9 ({COMMIT}; {TARGET})"
    elif failure == "help":
        extra_env["CONTRACT_GATEWAY_HELP_EXIT"] = "1"

    result = run_gateway_install(
        installer_harness,
        tmp_path,
        archive,
        checksum,
        tool_bin,
        expect_failure=True,
        extra_env=extra_env,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert message in output
    assert destination.read_bytes() == original
    assert staging_files(tool_bin) == []


def test_running_gateway_replacement_failure_is_clear_and_preserves_executable(
    tmp_path, gateway_candidate, installer_harness
) -> None:
    archive, checksum = publish_archive(tmp_path, gateway_candidate)
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    destination = tool_bin / "pc-gateway.exe"
    original = b"running gateway executable"
    destination.write_bytes(original)

    result = run_gateway_install(
        installer_harness,
        tmp_path,
        archive,
        checksum,
        tool_bin,
        expect_failure=True,
        extra_env={"CONTRACT_GATEWAY_LOCK": "1"},
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "If it is running, close the Gateway and retry" in output
    assert "does not stop or restart it" in output
    assert destination.read_bytes() == original
    assert staging_files(tool_bin) == []


@pytest.mark.parametrize(
    ("architecture", "wow64", "os_version", "expected"),
    [
        ("AMD64", "", "10.0.22000", 0),
        ("AMD64", "", "10.0.21999", 1),
        ("ARM64", "", "10.0.22621", 1),
        ("x86", "AMD64", "10.0.22621", 0),
    ],
)
def test_gateway_platform_validation(tmp_path, installer_harness, architecture, wow64, os_version, expected) -> None:
    env = environment(tmp_path)
    env.update(
        CONTRACT_GATEWAY_INSTALLER=str(INSTALLER),
        CONTRACT_GATEWAY_PLATFORM_CASE="1",
        CONTRACT_GATEWAY_ARCH=architecture,
        CONTRACT_GATEWAY_WOW64=wow64,
        CONTRACT_GATEWAY_OS=os_version,
    )
    result = run_powershell(installer_harness, tmp_path, env)
    assert result.returncode == expected, result.stdout + result.stderr
    if expected:
        assert "Windows 11 x64" in result.stderr or "only Windows x64" in result.stderr


def test_gateway_public_preflight_and_help(tmp_path) -> None:
    env = environment(tmp_path)
    result = run_powershell(
        INSTALLER, tmp_path, env | {"POWERCONTEXT_GATEWAY_DOWNLOAD_URL": "http://invalid.test/gateway"}
    )
    assert result.returncode == 1
    assert "POWERCONTEXT_GATEWAY_DOWNLOAD_URL must be an HTTPS URL" in result.stdout + result.stderr

    result = run_powershell(INSTALLER, tmp_path, env, ["--help"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--gateway" in result.stdout
    assert "Windows 11 x64" in result.stdout
    assert "POWERCONTEXT_GATEWAY_DOWNLOAD_URL" in result.stdout

    result = run_powershell(INSTALLER, tmp_path, env, ["--gateway", "--profile", "client"])
    assert result.returncode == 1
    assert "--gateway requires --profile local" in result.stdout + result.stderr
