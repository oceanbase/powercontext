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

# ruff: noqa: TRY003, TRY301 - each refusal explains itself in the service log.

"""Thin launcher that launchd or systemd runs in place of ``pc-gateway``.

``python -I -B -m powercontext.cli.pc.gateway_launcher --env-file F --env-file-inode .. --env-file-size ..
--env-file-modified-ns .. --env-file-owner-uid .. --env-file-mode .. --binary B --binary-sha256 D``

1. reads the ``0600`` Gateway profile only if it is still the exact file that was registered;
2. checks the binary's SHA-256;
3. builds a minimal environment: ``PATH``, ``HOME``, ``LANG``, ``RUST_LOG`` and the profile's ``PC_GATEWAY_*``
   settings. ``PC_GATEWAY_TARGET_BINDING`` set in the service manager's own environment (for example with
   ``launchctl setenv``) is passed through, so ``pc`` never has to write it;
4. on macOS rotates the stderr log to ``.1`` once it exceeds 50 MB;
5. replaces itself with ``pc-gateway`` through ``execve``, so the service manager's SIGTERM reaches the Gateway and
   starts its 25-second drain.

Every refusal exits with status 2, which systemd's ``RestartPreventExitStatus=2`` treats as final.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from powercontext.service.environment import ProtectedEnvironmentFileError, load_protected_environment_file
from powercontext.service.model import EnvironmentFileIdentity

REFUSED = 2
LOG_ROTATE_BYTES = 50 * 1024 * 1024
GATEWAY_PREFIX = "PC_GATEWAY_"
PASSTHROUGH = "PC_GATEWAY_TARGET_BINDING"
_BASE_NAMES = ("HOME", "LANG", "RUST_LOG")
_DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class LaunchRefused(Exception):
    """The launcher must not start the Gateway."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gateway_launcher", description="Start pc-gateway for a personal service.")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--env-file-inode", type=int, required=True)
    parser.add_argument("--env-file-size", type=int, required=True)
    parser.add_argument("--env-file-modified-ns", type=int, required=True)
    parser.add_argument("--env-file-owner-uid", type=int, required=True)
    parser.add_argument("--env-file-mode", type=int, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--start-limit-file", type=Path)
    parser.add_argument("--start-limit-burst", type=int, default=3)
    parser.add_argument("--start-limit-interval", type=float, default=60.0)
    return parser


def gateway_environment(settings: Mapping[str, str], outer: Mapping[str, str]) -> dict[str, str]:
    """Return the only variables ``pc-gateway`` receives.

    >>> gateway_environment({"PC_GATEWAY_LISTEN": "127.0.0.1:8787", "OTHER": "x"}, {"HOME": "/h", "SECRET": "s"})
    {'PATH': '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': '/h', 'PC_GATEWAY_LISTEN': '127.0.0.1:8787'}
    """

    environment = {"PATH": outer.get("PATH") or _DEFAULT_PATH}
    for name in _BASE_NAMES:
        value = settings.get(name) if name == "RUST_LOG" and settings.get(name) else outer.get(name)
        if value:
            environment[name] = value
    environment.update({name: value for name, value in settings.items() if name.startswith(GATEWAY_PREFIX)})
    if PASSTHROUGH in outer:
        environment[PASSTHROUGH] = outer[PASSTHROUGH]
    return environment


def verify_binary(path: Path, expected_sha256: str) -> int:
    """Open the binary without following links and return a descriptor whose bytes match ``expected_sha256``."""

    if not path.is_absolute():
        raise LaunchRefused("the Gateway binary path must be absolute")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as error:
        raise LaunchRefused(f"cannot open the Gateway binary {path}: {error.strerror or 'unavailable'}") from error
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise LaunchRefused(f"the Gateway binary {path} is not a regular file")
        if status.st_uid not in {os.getuid(), 0} or status.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise LaunchRefused(f"the Gateway binary {path} can be changed by another user")
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
        if digest.hexdigest() != expected_sha256.lower():
            raise LaunchRefused(f"the Gateway binary {path} changed since it was registered; run `pc up` again")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def rotate_log(path: Path, *, limit: int = LOG_ROTATE_BYTES) -> None:
    """Keep one ``.1`` archive once the log exceeds ``limit`` and send this process's stderr to a fresh file."""

    try:
        size = path.lstat().st_size
    except OSError:
        return
    if size <= limit or path.is_symlink():
        return
    os.replace(path, path.with_name(f"{path.name}.1"))
    # launchd opened the old file before starting us; point stderr at the new one so the Gateway writes there.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.dup2(descriptor, 2)
    finally:
        os.close(descriptor)


def start_limit_reached(path: Path, *, burst: int, interval: float, now: float | None = None) -> bool:
    """Record this start and report whether there were more than ``burst`` within ``interval`` seconds.

    launchd has no start limit of its own; ``pc up`` removes the file whenever it starts the Gateway on purpose.
    """

    current = time.time() if now is None else now
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        starts = [value for value in recorded if isinstance(value, (int, float)) and current - value < interval]
    except (OSError, ValueError, TypeError):
        starts = []
    starts.append(current)
    try:
        path.write_text(json.dumps(starts), encoding="utf-8")
    except OSError:
        return False
    return len(starts) > burst


def _execute(descriptor: int, binary: Path, environment: dict[str, str]) -> NoReturn:
    # Executing the verified descriptor closes the gap between hashing and running where the platform allows it.
    # A `#!` script cannot run from a close-on-exec descriptor, so it is started by path.
    if os.execve in os.supports_fd and os.pread(descriptor, 2, 0) != b"#!":
        os.execve(descriptor, [str(binary)], environment)  # noqa: S606 - the verified binary, without a shell.
    os.close(descriptor)
    os.execve(binary, [str(binary)], environment)  # noqa: S606


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.start_limit_file is not None and start_limit_reached(
            arguments.start_limit_file, burst=arguments.start_limit_burst, interval=arguments.start_limit_interval
        ):
            # Exit 0 so launchd's KeepAlive(SuccessfulExit=false) stops restarting; `pc up` starts it again.
            sys.stderr.write("pc-gateway failed to start repeatedly; not restarting it. Run `pc up` after fixing it.\n")
            return 0
        if arguments.log_file is not None:
            rotate_log(arguments.log_file)
        expected = EnvironmentFileIdentity(
            path=os.path.abspath(arguments.env_file),
            inode=arguments.env_file_inode,
            size=arguments.env_file_size,
            modified_ns=arguments.env_file_modified_ns,
            owner_uid=arguments.env_file_owner_uid,
            mode=arguments.env_file_mode,
        )
        try:
            settings = load_protected_environment_file(arguments.env_file, expected=expected).values
        except ProtectedEnvironmentFileError as error:
            # Keep only the location: a parse error may quote part of a line that holds a key.
            reason = str(error).split(": ", 1)[0]
            raise LaunchRefused(f"the Gateway settings file is not usable ({reason}); run `pc up` again") from error
        descriptor = verify_binary(arguments.binary, arguments.binary_sha256)
    except (LaunchRefused, OSError) as error:
        sys.stderr.write(f"pc gateway launcher: {error}\n")
        return REFUSED
    _execute(descriptor, arguments.binary, gateway_environment(settings, os.environ))


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["gateway_environment", "main", "rotate_log", "start_limit_reached", "verify_binary"]
