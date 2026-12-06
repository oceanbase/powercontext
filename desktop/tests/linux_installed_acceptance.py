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

"""Qualify a real Debian package in the owner's current GNOME session."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import httpx

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_NAME = "power-context-desktop"
EXECUTABLE = Path("/usr/bin/powercontext-desktop")
SUPPORTED_SESSIONS = frozenset({"wayland", "x11"})
ABSENT_PACKAGE_STATUSES = frozenset({"", "deinstall ok config-files", "purge ok not-installed"})
PERSISTED_PROFILE_NAME = "Desktop persisted profile"
PERSISTED_PROFILE_ID = "desktop-00000000-0000-4000-8000-000000002111"

sys.path.insert(0, str(ROOT / "desktop/tests"))
sys.path.insert(0, str(ROOT / "scripts"))
from desktop_linux_package import verify as verify_package  # noqa: E402
from installed_fixture import exact_memory_text, isolated_server, saved_reference  # noqa: E402
from real_server import HarnessFailure  # noqa: E402


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def command(
    arguments: list[str], *, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603 - command boundaries are fixed by this harness
        arguments, capture_output=True, text=True, env=env, check=False
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout)[-2000:]
        require(False, f"command failed ({result.returncode}): {' '.join(arguments)}\n{detail}")
    return result


def session_evidence(expected: str) -> dict[str, str]:
    require(expected in SUPPORTED_SESSIONS, f"unsupported GNOME session type: {expected}")
    actual = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    require(actual == expected, f"expected XDG_SESSION_TYPE={expected}, got {actual or '<unset>'}")
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    require("GNOME" in desktop.upper(), f"expected a GNOME session, got {desktop or '<unset>'}")
    if expected == "wayland":
        require(bool(os.environ.get("WAYLAND_DISPLAY")), "Wayland session has no WAYLAND_DISPLAY")
    else:
        require(bool(os.environ.get("DISPLAY")), "X11 session has no DISPLAY")
    return {
        "session_type": actual,
        "desktop": desktop,
        "display": os.environ.get("DISPLAY", ""),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
    }


def package_status() -> str:
    return command(["dpkg-query", "-W", "-f", "${Status}", PACKAGE_NAME], check=False).stdout.strip()


def package_is_absent(status: str) -> bool:
    """Only these dpkg states contain no installed or partially installed package."""
    return status in ABSENT_PACKAGE_STATUSES


def seed_profile(data_home: Path) -> Path:
    """Write the real ProfileRepository document used by the installed app."""
    app_data = data_home / "com.powercontext.desktop"
    app_data.mkdir(parents=True, exist_ok=True)
    path = app_data / "profiles.json"
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "profiles": [
                    {
                        "id": PERSISTED_PROFILE_ID,
                        "revision": 1,
                        "name": PERSISTED_PROFILE_NAME,
                        "endpoint": "http://127.0.0.1:9/",
                        "authentication": "unauthenticated_loopback",
                        "caPem": None,
                        "compatibility": None,
                        "credentialRef": None,
                    }
                ],
                "pendingDeletions": [],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def read_seeded_profile(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    require(document.get("schema") == 1, "persisted profile schema changed")
    profiles = document.get("profiles")
    require(isinstance(profiles, list), "persisted profile document is malformed")
    profile = next(
        (item for item in profiles if isinstance(item, dict) and item.get("id") == PERSISTED_PROFILE_ID), None
    )
    require(isinstance(profile, dict), "persisted profile was not retained")
    profile = cast(dict[str, Any], profile)
    require(profile.get("id") == PERSISTED_PROFILE_ID, "persisted profile identity changed")
    require(profile.get("name") == PERSISTED_PROFILE_NAME, "persisted profile name changed")
    require(profile.get("endpoint") == "http://127.0.0.1:9/", "persisted profile endpoint changed")
    return profile


def install(package: Path) -> None:
    command([
        "sudo",
        "-n",
        "apt-get",
        "install",
        "--yes",
        "--no-install-recommends",
        str(package.resolve()),
    ])


def remove() -> None:
    command(["sudo", "-n", "dpkg", "--remove", PACKAGE_NAME])


def remove_after_install_attempt(initial_status: str) -> None:
    """Clean up only a package introduced after an initially absent state."""
    if package_is_absent(initial_status) and not package_is_absent(package_status()):
        remove()


def terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def launch_installed(env: dict[str, str], log_path: Path) -> dict[str, Any]:
    require(EXECUTABLE.is_file() and not EXECUTABLE.is_symlink(), f"missing installed executable: {EXECUTABLE}")
    started = time.monotonic()
    with log_path.open("wb") as log:
        process = subprocess.Popen(  # noqa: S603 - fixed installed executable
            [str(EXECUTABLE)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        deadline = started + 8
        while time.monotonic() < deadline:
            if process.poll() is not None:
                detail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                require(False, f"installed Desktop exited with {process.returncode}: {detail}")
            time.sleep(0.2)
        alive_for = time.monotonic() - started
    finally:
        terminate_process_group(process)
    return {"started": True, "alive_seconds": round(alive_for, 2), "exit_code": process.returncode}


def qualify(
    package: Path,
    session_type: str,
    expected_version: str | None = None,
    previous_package: Path | None = None,
) -> dict[str, Any]:
    session = session_evidence(session_type)
    current = package_status()
    require(package_is_absent(current), "refusing to remove or replace a pre-existing Desktop package")
    package_evidence = verify_package(package, expected_version=expected_version)
    previous_evidence = None
    if previous_package is not None:
        previous_evidence = verify_package(previous_package)
        require(
            previous_evidence["package"]["package"] == PACKAGE_NAME,
            "previous package has a different product identity",
        )

    with tempfile.TemporaryDirectory(prefix="powercontext-linux-installed-") as directory:
        root = Path(directory)
        data_home = root / "data"
        config_home = root / "config"
        state_home = root / "state"
        cache_home = root / "cache"
        profile_path = seed_profile(data_home)
        environment = {
            **os.environ,
            "XDG_CONFIG_HOME": str(config_home),
            "XDG_DATA_HOME": str(data_home),
            "XDG_STATE_HOME": str(state_home),
            "XDG_CACHE_HOME": str(cache_home),
        }
        installed = False
        launch = None
        with isolated_server() as (server, scope, _wheel_digest):
            seeded = server.post(
                "/v1/memory/remember",
                json={"scope_id": scope, "kind": "note", "text": "desktop package upgrade record"},
            )
            seeded.raise_for_status()
            reference = saved_reference(seeded.json())
            previous_launch = None
            try:
                if previous_package is not None:
                    installed = True
                    install(previous_package)
                    require(package_status() == "install ok installed", "previous package was not installed")
                    previous_launch = launch_installed(environment, root / "previous-desktop.log")
                    read_seeded_profile(profile_path)
                installed = True
                install(package)
                require(package_status() == "install ok installed", "target package was not installed")
                files = command(["dpkg", "-L", PACKAGE_NAME]).stdout.splitlines()
                require(not any(path.startswith("/etc/systemd/") for path in files), "package installed a system unit")
                launch = launch_installed(environment, root / "desktop.log")
                read_seeded_profile(profile_path)
                require(
                    exact_memory_text(server, scope, reference) == "desktop package upgrade record",
                    "independent Server record was not readable after upgrade",
                )
            finally:
                if installed:
                    remove_after_install_attempt(current)
            require(package_is_absent(package_status()), "Desktop package remained installed after removal")
            read_seeded_profile(profile_path)
            require(
                exact_memory_text(server, scope, reference) == "desktop package upgrade record",
                "independent Server record was not readable after removal",
            )
        return {
            "format_version": 1,
            "status": (
                "installed_package_qualification_passed"
                if previous_package is not None
                else "installed_package_partial_passed"
            ),
            "package": package_evidence,
            "previous_package": previous_evidence,
            "session": session,
            "installation": {
                "installed": True,
                "launched": launch,
                "previous_launched": previous_launch,
                "removed": True,
                "upgrade_tested": previous_package is not None,
                "profile_preserved": True,
                "independent_server_data_preserved": True,
                "system_unit_created": False,
                "persisted_profile_read": True,
                "independent_server_record_read": True,
            },
            "owner": os.environ.get("USER", "unknown"),
            "package_sha256": package_sha256(package),
        }


def package_sha256(package: Path) -> str:
    with package.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--previous-package", type=Path)
    parser.add_argument("--session-type", choices=sorted(SUPPORTED_SESSIONS), required=True)
    parser.add_argument("--version")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        evidence = qualify(
            args.package,
            args.session_type,
            previous_package=args.previous_package,
            expected_version=args.version,
        )
    except (OSError, ValueError, subprocess.SubprocessError, HarnessFailure, httpx.HTTPError) as error:
        evidence = {"format_version": 1, "status": "installed_package_failed", "error": str(error)}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        parser.exit(1, f"Linux installed-package acceptance failed: {error}\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
