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

"""Package and verify standalone Gateway distributions without a Rust toolchain."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_TARGET = "x86_64-pc-windows-msvc"
TARGETS = {
    "x86_64-unknown-linux-gnu": "Linux glibc 2.28+",
    "aarch64-unknown-linux-gnu": "Linux glibc 2.28+",
    "x86_64-apple-darwin": "macOS 15+ (unsigned, not notarized)",
    "aarch64-apple-darwin": "macOS 15+ (unsigned, not notarized)",
    WINDOWS_TARGET: "Windows 11 x64",
}
MEMBERS = {"pc-gateway", "manifest.json", "LICENSE", "README.md"}
WINDOWS_MEMBERS = {"pc-gateway.exe", "manifest.json", "LICENSE", "README.md"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def identity(version: str, commit: str, target: str) -> None:
    require(bool(re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|[-+]dev[.][0-9a-f]+)?", version)), "Invalid version")
    require(bool(re.fullmatch(r"[0-9a-f]{40}", commit)), "Expected a full source commit")
    require(target in TARGETS, "Unsupported Gateway target")


def is_windows(target: str) -> bool:
    return target == WINDOWS_TARGET


def binary_name(target: str) -> str:
    return "pc-gateway.exe" if is_windows(target) else "pc-gateway"


def archive_members(target: str) -> set[str]:
    return WINDOWS_MEMBERS if is_windows(target) else MEMBERS


def archive_name(version: str, target: str) -> str:
    extension = ".zip" if is_windows(target) else ".tar.gz"
    return f"powercontext-gateway-{version}-{target}{extension}"


def open_archive(archive: Path, target: str) -> Any:
    if is_windows(target):
        return zipfile.ZipFile(archive)
    return tarfile.open(archive, "r:gz")


def validate_members(source: Any, target: str) -> None:
    names = source.namelist() if isinstance(source, zipfile.ZipFile) else source.getnames()
    expected = archive_members(target)
    require(
        len(names) == len(expected) and len(set(names)) == len(names) and set(names) == expected,
        "Invalid archive members",
    )
    for name in names:
        if isinstance(source, zipfile.ZipFile):
            require(not source.getinfo(name).is_dir(), "Archive must contain only regular files")
        else:
            require(source.getmember(name).isfile(), "Archive must contain only regular files")


def read_member(source: Any, name: str) -> bytes:
    stream = source.open(name) if isinstance(source, zipfile.ZipFile) else source.extractfile(name)
    if stream is None:
        message = "Incomplete archive"
        raise ValueError(message)
    with stream:
        return stream.read()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def version_line(version: str, commit: str, target: str) -> str:
    return f"pc-gateway {version} ({commit}; {target})"


def inspect_archive(archive: Path, version: str, commit: str, target: str) -> dict[str, Any]:
    identity(version, commit, target)
    require(archive.name == archive_name(version, target), "Unexpected archive filename")
    checksum = archive.with_name(archive.name + ".sha256").read_text().strip()
    require(checksum == f"{sha256(archive)}  {archive.name}", "Archive checksum mismatch")
    binary_member = binary_name(target)
    with open_archive(archive, target) as source:
        validate_members(source, target)
        metadata = json.loads(read_member(source, "manifest.json"))
        binary_digest = hashlib.sha256(read_member(source, binary_member)).hexdigest()
        require(
            metadata
            == {
                "format": 1,
                "version": version,
                "source_commit": commit,
                "target": target,
                "minimum_platform": TARGETS[target],
                "binary_sha256": binary_digest,
            },
            "Binary or release identity mismatch",
        )
        if not is_windows(target):
            require(source.getmember(binary_member).mode & 0o111 != 0, "Binary is not executable")
    return metadata


def unpack(archive: Path, destination: Path, version: str, commit: str, target: str) -> Path:
    inspect_archive(archive, version, commit, target)
    destination.mkdir(parents=True, exist_ok=False)
    binary_member = binary_name(target)
    with open_archive(archive, target) as source:
        validate_members(source, target)
        for name in archive_members(target):
            # Exact root-member allowlisting prevents absolute or parent-relative paths.
            require(Path(name).name == name and name not in {".", ".."}, "Unsafe archive member path")
            stream = source.open(name) if isinstance(source, zipfile.ZipFile) else source.extractfile(name)
            if stream is None:
                message = "Missing archive file"
                raise ValueError(message)
            path = destination / name
            with stream, path.open("xb") as output:
                shutil.copyfileobj(stream, output)
            if not is_windows(target):
                path.chmod(0o755 if name == binary_member else 0o644)
    binary = (destination / binary_member).resolve()
    result = subprocess.check_output([str(binary), "--version"], text=True, timeout=15)  # noqa: S603
    require(result.strip() == version_line(version, commit, target), "Executable version mismatch")
    return binary


def package(binary: Path, output: Path, version: str, commit: str, target: str) -> Path:
    identity(version, commit, target)
    result = subprocess.check_output([str(binary.resolve()), "--version"], text=True, timeout=15)  # noqa: S603
    require(result.strip() == version_line(version, commit, target), "Build metadata mismatch")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / archive_name(version, target)
    binary_member = binary_name(target)

    def set_archive_mode(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.mode = 0o755 if member.name == binary_member else 0o644
        return member

    with tempfile.TemporaryDirectory(prefix="gateway-package-") as temporary:
        root = Path(temporary)
        shutil.copyfile(binary, root / binary_member)
        if not is_windows(target):
            (root / binary_member).chmod(0o755)
        shutil.copyfile(ROOT / "LICENSE", root / "LICENSE")
        command = r".\pc-gateway.exe --version" if is_windows(target) else "./pc-gateway --version"
        (root / "README.md").write_text(
            f"# PowerContext Gateway {version}\n\n"
            f"Source: {commit}\nTarget: {target}\nRequires: {TARGETS[target]}\n\n"
            f"Run `{command}` to inspect this build. Core is installed separately.\n"
            "Configure PC_GATEWAY_CORE_BASE or PC_GATEWAY_CORE_UDS and the Core token before running.\n\n"
            "Installation, verification and configuration:\n"
            "https://powercontext.oceanbase.io/en/docs/operate/install-gateway/\n"
            "https://powercontext.oceanbase.io/zh/docs/operate/install-gateway/\n"
        )
        (root / "manifest.json").write_text(
            json.dumps(
                {
                    "format": 1,
                    "version": version,
                    "source_commit": commit,
                    "target": target,
                    "minimum_platform": TARGETS[target],
                    "binary_sha256": sha256(binary),
                },
                indent=2,
            )
            + "\n"
        )
        if is_windows(target):
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as packaged:
                for name in sorted(archive_members(target)):
                    packaged.write(root / name, arcname=name)
        else:
            with tarfile.open(archive, "w:gz") as packaged:
                for name in sorted(archive_members(target)):
                    packaged.add(
                        root / name,
                        arcname=name,
                        filter=set_archive_mode,
                    )
    archive.with_name(archive.name + ".sha256").write_text(f"{sha256(archive)}  {archive.name}\n")
    inspect_archive(archive, version, commit, target)
    return archive


def catalog(directory: Path, version: str, commit: str) -> None:
    expected = {archive_name(version, target) for target in TARGETS}
    archives = {p.name for pattern in ("*.tar.gz", "*.zip") for p in directory.glob(pattern)}
    require(archives == expected, "All five Gateway platforms are required")
    artifacts = []
    for target in TARGETS:
        archive = directory / archive_name(version, target)
        metadata = inspect_archive(archive, version, commit, target)
        artifacts.append({**metadata, "archive": archive.name, "archive_sha256": sha256(archive)})
    (directory / "powercontext-gateway-manifest.json").write_text(json.dumps(artifacts, indent=2) + "\n")
    (directory / "powercontext-gateway-SHA256SUMS").write_text(
        "".join(f"{item['archive_sha256']}  {item['archive']}\n" for item in artifacts)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["package", "verify", "catalog"])
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--target", choices=TARGETS)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--extract-to", type=Path)
    args = parser.parse_args()
    if args.command == "catalog":
        catalog(args.directory, args.version, args.commit)
    elif args.command == "package":
        require(args.binary is not None and args.target is not None, "Binary and target are required")
        package(args.binary, args.directory, args.version, args.commit, args.target)
    else:
        require(args.target is not None and args.extract_to is not None, "Target and extraction directory are required")
        binary = unpack(
            args.directory / archive_name(args.version, args.target),
            args.extract_to,
            args.version,
            args.commit,
            args.target,
        )
        print(binary)


if __name__ == "__main__":
    main()
