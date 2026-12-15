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

# ruff: noqa: TRY003 - errors carry their own guidance.

"""The ``pc-gateway`` binary that ``pc up`` runs.

It is not part of the Python package. Each PowerContext Release publishes
``powercontext-gateway-<version>-<target>.tar.gz`` and a ``.sha256`` for Linux (glibc 2.28+) and macOS 15+, on x86_64
and arm64. ``pc up`` downloads the archive matching this ``powercontext`` version (or from
``POWERCONTEXT_GATEWAY_DOWNLOAD_URL``), checks the archive digest, accepts only regular files without links, checks the
binary against ``manifest.json`` and its own ``--version``, and moves it into ``<data_dir>/gateway/<version>/``
atomically. ``--gateway-binary PATH`` installs a local build the same way. Earlier versions stay on disk so a failed
upgrade can go back to them.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from powercontext.cli.pc import paths
from powercontext.transport import is_loopback_host

DOWNLOAD_URL_ENV = "POWERCONTEXT_GATEWAY_DOWNLOAD_URL"
RELEASE_URL = "https://github.com/oceanbase/powercontext/releases/download/powercontext-v{version}"
BINARY_NAME = "pc-gateway"
MINIMUM_MACOS = (15, 0)
MINIMUM_GLIBC = (2, 28)
ARCHIVE_LIMIT = 256 * 1024 * 1024
DOWNLOAD_TIMEOUT = 60.0
VERSION_TIMEOUT = 15.0
KEEP_VERSIONS = 3
_RELEASE_VERSION = re.compile(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?")
_SAFE_DIRECTORY = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
_VERSION_LINE = re.compile(r"pc-gateway (?P<version>\S+) \((?P<commit>[^;]*); (?P<target>[^)]*)\)")
_ARCHITECTURES = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}


class GatewayPlatformError(Exception):
    """This machine cannot run the Gateway binary; ``pc up --without gateway`` still manages Core."""


class GatewayReleaseError(Exception):
    """The Gateway binary could not be obtained or did not verify; nothing was installed."""


@dataclass(frozen=True)
class GatewayBinary:
    path: Path
    sha256: str
    version: str
    source: str


def platform_target(*, system: str | None = None, machine: str | None = None) -> str:
    """Return the Rust target of the Gateway build for this machine, or explain why there is none."""

    system = system or sys.platform
    architecture = _ARCHITECTURES.get((machine or platform.machine()).lower())
    if system == "win32":
        raise GatewayPlatformError(
            "the Gateway runs on Linux and macOS only; use WSL2 with systemd enabled, "
            "or `pc up --without gateway` (or `powercontext service install`) for Core alone"
        )
    if architecture is None:
        raise GatewayPlatformError(f"no Gateway build exists for the {machine or platform.machine()} architecture")
    if system == "darwin":
        release = platform.mac_ver()[0]
        if _version_tuple(release) < MINIMUM_MACOS:
            raise GatewayPlatformError(
                f"the Gateway needs macOS 15 or later (this is {release or 'unknown'}); "
                "run `pc up --without gateway` for Core alone"
            )
        return f"{architecture}-apple-darwin"
    if system == "linux":
        libc = _glibc_version()
        if libc is None:
            raise GatewayPlatformError(
                "the Gateway needs glibc 2.28 or later and this system uses another C library (such as musl); "
                "run `pc up --without gateway` for Core alone"
            )
        if libc < MINIMUM_GLIBC:
            raise GatewayPlatformError(
                f"the Gateway needs glibc 2.28 or later (this is {'.'.join(map(str, libc))}); "
                "run `pc up --without gateway` for Core alone"
            )
        return f"{architecture}-unknown-linux-gnu"
    raise GatewayPlatformError(f"no Gateway build exists for {system}")


def _glibc_version() -> tuple[int, ...] | None:
    try:
        value = os.confstr("CS_GNU_LIBC_VERSION")
    except (AttributeError, OSError, ValueError):
        return None
    match = re.fullmatch(r"glibc (\d+(?:\.\d+)*)", value or "")
    return _version_tuple(match.group(1)) if match is not None else None


def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for part in value.split("."):
        if not part.isdigit():
            break
        parts.append(int(part))
    return tuple(parts) or (0,)


def release_version() -> str:
    """Return the Release whose Gateway matches this ``powercontext``; development builds have none."""

    try:
        current = version("powercontext")
    except PackageNotFoundError as error:
        raise GatewayReleaseError("the powercontext package metadata is missing") from error
    if _RELEASE_VERSION.fullmatch(current) is None:
        raise GatewayReleaseError(
            f"powercontext {current} is a development build without a published Gateway; "
            "build or download pc-gateway and pass `--gateway-binary PATH`"
        )
    return current


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def binary_version(path: Path) -> tuple[str, str]:
    """Run ``pc-gateway --version`` and return its version and target."""

    try:
        result = subprocess.run(  # noqa: S603 - a verified local executable without a shell.
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT,
            check=False,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GatewayReleaseError(f"{path} cannot be run ({type(error).__name__})") from error
    match = _VERSION_LINE.fullmatch(result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise GatewayReleaseError(f"{path} did not answer `--version` like pc-gateway")
    return match.group("version"), match.group("target")


def use_local_binary(source: Path, target: str | None = None) -> GatewayBinary:
    """Copy a local ``pc-gateway`` into the managed directory, so later edits of the original cannot change it."""

    try:
        resolved = source.expanduser().resolve(strict=True)
    except OSError as error:
        raise GatewayReleaseError(f"--gateway-binary {source} does not exist") from error
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise GatewayReleaseError(f"--gateway-binary {source} is not an executable file")
    binary_release, binary_target = binary_version(resolved)
    # A local `cargo build` reports only the architecture (for example `aarch64`); a release reports the full target.
    if target is not None and binary_target not in {target, target.split("-", 1)[0]}:
        raise GatewayReleaseError(
            f"this pc-gateway ({source}) was built for {binary_target}, but this machine needs {target}; "
            "rebuild it on this machine with `cargo build --release --manifest-path gateway/Cargo.toml`"
        )
    digest = sha256_file(resolved)
    with _staging() as staging:
        staged = staging / BINARY_NAME
        shutil.copyfile(resolved, staged)
        staged.chmod(0o755)
        if sha256_file(staged) != digest:
            raise GatewayReleaseError(f"--gateway-binary {source} changed while it was copied")
        installed = _publish(staging, binary_release, digest)
    return GatewayBinary(installed, digest, binary_release, "local")


def reuse_installed(path: Path, expected_sha256: str, expected_version: str) -> GatewayBinary | None:
    """Return the already installed binary when it is intact, so a repeated ``pc up`` downloads nothing."""

    try:
        status = path.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISREG(status.st_mode)
        or path.parent.parent != paths.gateway_binaries_dir()
        or sha256_file(path) != expected_sha256
    ):
        return None
    return GatewayBinary(path, expected_sha256, expected_version, "installed")


def download(release: str, target: str) -> GatewayBinary:
    """Download, verify and install the Gateway of ``release`` for ``target``."""

    base = (os.environ.get(DOWNLOAD_URL_ENV) or RELEASE_URL.format(version=release)).rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and is_loopback_host(parsed.hostname or "")):
        raise GatewayReleaseError(f"{DOWNLOAD_URL_ENV} must be an https URL (or http on this machine)")
    archive_name = f"powercontext-gateway-{release}-{target}.tar.gz"
    checksum_text = _fetch(f"{base}/{archive_name}.sha256", limit=4096).decode("ascii", "replace")
    checksum = checksum_text.split()
    if len(checksum) != 2 or checksum[1] != archive_name or re.fullmatch(r"[0-9a-f]{64}", checksum[0]) is None:
        raise GatewayReleaseError(f"{archive_name}.sha256 is not a checksum for {archive_name}")
    archive = _fetch(f"{base}/{archive_name}", limit=ARCHIVE_LIMIT)
    if hashlib.sha256(archive).hexdigest() != checksum[0]:
        raise GatewayReleaseError(f"{archive_name} does not match its published SHA-256")
    binary, manifest = _unpack(archive)
    digest = hashlib.sha256(binary).hexdigest()
    if manifest is None:
        # Every published Gateway archive carries manifest.json; one without it was not produced by the release.
        raise GatewayReleaseError(f"{archive_name} has no manifest.json")
    for name, expected in (("version", release), ("target", target), ("binary_sha256", digest)):
        if manifest.get(name) != expected:
            raise GatewayReleaseError(f"manifest.json in {archive_name} does not match its {name}")
    with _staging() as staging:
        staged = staging / BINARY_NAME
        staged.write_bytes(binary)
        staged.chmod(0o755)
        reported, reported_target = binary_version(staged)
        if reported != release or reported_target != target:
            raise GatewayReleaseError(f"{archive_name} contains pc-gateway {reported} for {reported_target}")
        installed = _publish(staging, release, digest)
    return GatewayBinary(installed, digest, release, "download")


def _fetch(url: str, *, limit: int) -> bytes:
    request = Request(url, headers={"User-Agent": "powercontext-pc"})  # noqa: S310 - scheme checked by the caller.
    try:
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:  # noqa: S310
            data = response.read(limit + 1)
    except HTTPError as error:
        error.close()
        hint = (
            "; this Release may not include a Gateway build, use `--gateway-binary PATH`" if error.code == 404 else ""
        )
        raise GatewayReleaseError(f"downloading {url} failed with HTTP {error.code}{hint}") from error
    except (OSError, URLError) as error:
        raise GatewayReleaseError(f"cannot download {url} ({type(error).__name__})") from error
    if len(data) > limit:
        raise GatewayReleaseError(f"{url} is larger than expected")
    return data


def _unpack(archive: bytes) -> tuple[bytes, dict[str, object] | None]:
    """Return the binary and manifest from an archive that holds nothing but top-level regular files."""

    binary: bytes | None = None
    manifest: dict[str, object] | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source:
            for member in source.getmembers():
                if not member.isfile() or "/" in member.name or member.name in {"", ".", ".."}:
                    raise GatewayReleaseError("the Gateway archive may contain only plain files (no links or folders)")
                if member.name not in {BINARY_NAME, "manifest.json"}:
                    continue
                stream = source.extractfile(member)
                if stream is None:
                    raise GatewayReleaseError("the Gateway archive is incomplete")
                content = stream.read()
                if member.name == BINARY_NAME:
                    binary = content
                else:
                    loaded = json.loads(content)
                    manifest = loaded if isinstance(loaded, dict) else {}
    except (tarfile.TarError, OSError, ValueError) as error:
        raise GatewayReleaseError("the Gateway archive cannot be read") from error
    if binary is None:
        raise GatewayReleaseError("the Gateway archive has no pc-gateway")
    return binary, manifest


class _staging:
    """A private temporary directory beside the managed binaries, removed unless published."""

    def __enter__(self) -> Path:
        root = paths.gateway_binaries_dir()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
        return self._path

    def __exit__(self, *_: object) -> None:
        shutil.rmtree(self._path, ignore_errors=True)


def _publish(staging: Path, release: str, digest: str) -> Path:
    """Move a verified ``staging`` directory to ``<version>/`` atomically; reuse an identical existing one."""

    root = paths.gateway_binaries_dir()
    name = release if _SAFE_DIRECTORY.fullmatch(release) else f"build-{digest[:12]}"
    for candidate in (name, f"{name}-{digest[:12]}"):
        directory = root / candidate
        existing = directory / BINARY_NAME
        if directory.is_symlink():
            continue
        if existing.is_file() and not existing.is_symlink() and sha256_file(existing) == digest:
            return existing
        if not directory.exists():
            staging.chmod(0o755)
            os.replace(staging, directory)
            # The staging context removes nothing now; recreate the empty path it expects.
            staging.mkdir(mode=0o700)
            return existing
    raise GatewayReleaseError(f"{root} already holds a different pc-gateway {release}; remove it and retry")


def prune(keep: set[Path]) -> None:
    """Remove installed Gateway versions beyond the newest few, never one in ``keep``."""

    root = paths.gateway_binaries_dir()
    protected = {path.parent for path in keep}
    candidates: list[tuple[int, Path]] = []
    with suppress(OSError):
        for directory in root.iterdir():
            if directory.name.startswith(".") or directory.is_symlink() or not directory.is_dir():
                continue
            if directory not in protected:
                candidates.append((directory.stat().st_mtime_ns, directory))
    for _modified, directory in sorted(candidates, reverse=True)[max(0, KEEP_VERSIONS - len(protected)) :]:
        shutil.rmtree(directory, ignore_errors=True)


def quarantine_notice(path: Path) -> str | None:
    """On macOS, warn when a file the user supplied still carries the download quarantine flag."""

    if sys.platform != "darwin" or shutil.which("xattr") is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            ["xattr", "-p", "com.apple.quarantine", str(path)],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return f"{path} is quarantined by macOS; if it does not start, run `xattr -d com.apple.quarantine {path}`"
    return None


__all__ = [
    "DOWNLOAD_URL_ENV",
    "GatewayBinary",
    "GatewayPlatformError",
    "GatewayReleaseError",
    "binary_version",
    "download",
    "platform_target",
    "prune",
    "quarantine_notice",
    "release_version",
    "reuse_installed",
    "sha256_file",
    "use_local_binary",
]
