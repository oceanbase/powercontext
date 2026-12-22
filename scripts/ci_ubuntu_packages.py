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

"""Install Ubuntu dependencies through the shared cache, with original-source fallback."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

UBUNTU_URI = re.compile(r"https?://((?:[A-Za-z0-9-]+\.)*archive|security)\.ubuntu\.com/ubuntu/?(?=\s|$)")


def _install(packages: list[str]) -> int:
    updated = subprocess.run(
        ["apt-get", "update"],  # noqa: S607 - use the runner's apt-get
        check=False,
    )
    if updated.returncode:
        return updated.returncode
    return subprocess.run(  # noqa: S603 - argument list preserves package/version specifications
        ["apt-get", "install", "--no-install-recommends", "-y", *packages],  # noqa: S607
        check=False,
    ).returncode


def _source_changes(apt_directory: Path, repositories: dict[str, str]) -> dict[Path, tuple[bytes, bytes]]:
    sources = [apt_directory / "sources.list"]
    source_directory = apt_directory / "sources.list.d"
    sources.extend(sorted(source_directory.glob("*.list")))
    sources.extend(sorted(source_directory.glob("*.sources")))
    changes: dict[Path, tuple[bytes, bytes]] = {}
    for source in sources:
        if not source.is_file():
            continue
        before = source.read_bytes()
        after = "".join(
            UBUNTU_URI.sub(lambda match: repositories["security" if match[1] == "security" else "archive"], line)
            if re.match(r"(?:URIs:|deb(?:-src)?\s)", line.lstrip())
            else line
            for line in before.decode().splitlines(keepends=True)
        ).encode()
        if after != before:
            changes[source] = (before, after)
    return changes


def install_packages(packages: list[str], apt_directory: Path, cache_endpoint: str) -> int:
    """Install packages without changing the caller's source or proxy configuration."""
    if not packages:
        message = "At least one Ubuntu package must be specified"
        raise ValueError(message)
    return _install_with_ubuntu_sources(lambda: _install(packages), apt_directory, cache_endpoint)


def install_playwright_dependencies(python: Path, apt_directory: Path, cache_endpoint: str) -> int:
    """Use the installed Playwright version's Chromium dependency list."""

    def install() -> int:
        return subprocess.run(  # noqa: S603 - the workflow supplies its virtualenv's Python
            [str(python), "-m", "playwright", "install-deps", "chromium"],
            check=False,
        ).returncode

    return _install_with_ubuntu_sources(install, apt_directory, cache_endpoint)


def _install_with_ubuntu_sources(install: Callable[[], int], apt_directory: Path, cache_endpoint: str) -> int:
    endpoint = cache_endpoint.strip().rstrip("/")
    repositories = {
        "archive": f"{endpoint}/ubuntu/" if endpoint else "https://mirrors.aliyun.com/ubuntu/",
        "security": f"{endpoint}/ubuntu-security/" if endpoint else "https://mirrors.aliyun.com/ubuntu/",
    }
    cache_host = urlsplit(repositories["archive"]).hostname
    if cache_host is None:
        message = "The Ubuntu cache endpoint must have a hostname"
        raise ValueError(message)
    changes = _source_changes(apt_directory, repositories)
    if not changes:
        return install()

    proxy = apt_directory / "apt.conf.d" / "99powercontext-ci-cache"
    original_proxy = proxy.read_bytes() if proxy.exists() else None
    try:
        for source, (_, mirrored) in changes.items():
            source.write_bytes(mirrored)
        proxy.write_text(
            f'Acquire::http::Proxy::{cache_host} "DIRECT";\nAcquire::https::Proxy::{cache_host} "DIRECT";\n'
        )
        status = install()
    finally:
        for source, (original, _) in changes.items():
            source.write_bytes(original)
        if original_proxy is None:
            proxy.unlink(missing_ok=True)
        else:
            proxy.write_bytes(original_proxy)
    if status:
        print("Ubuntu cache or mirror installation failed; retrying with the original sources.", flush=True)
        return install()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playwright-python", type=Path, help="Python interpreter with the locked Playwright version")
    args = parser.parse_args()
    apt_directory = Path("/etc/apt")
    cache_endpoint = os.environ.get("PC_CI_PACKAGE_CACHE_ENDPOINT", "")
    if args.playwright_python is not None:
        return install_playwright_dependencies(args.playwright_python, apt_directory, cache_endpoint)
    packages = shlex.split(os.environ.get("CI_APT_PACKAGES", ""))
    return install_packages(packages, apt_directory, cache_endpoint)


if __name__ == "__main__":
    raise SystemExit(main())
