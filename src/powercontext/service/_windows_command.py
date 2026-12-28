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

"""Capture output from the Windows service's native command-line tools."""

from __future__ import annotations

import csv
import io
import subprocess
from collections.abc import Sequence
from functools import cache
from pathlib import Path

from powercontext.service.native_command import run_native_command


@cache
def current_windows_user() -> tuple[str, str]:
    """Read the account and SID of the process that launches native commands."""
    result = run_windows_command(["whoami.exe", "/user", "/fo", "csv", "/nh"], timeout=10)
    if result.returncode != 0:
        detail = " ".join(result.stderr.strip().splitlines())[:300]
        raise subprocess.SubprocessError(f"cannot determine the current Windows user: {detail}")  # noqa: TRY003
    for row in csv.reader(io.StringIO(result.stdout)):
        sid = next((value.strip() for value in reversed(row) if value.strip().upper().startswith("S-1-")), None)
        if sid and row[0].strip():
            return row[0].strip(), sid
    raise subprocess.SubprocessError("cannot determine the current Windows user SID")  # noqa: TRY003


def run_windows_command(command: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run icacls, whoami, or schtasks with isolated console settings and strict decoding."""
    # A hidden console uses the system OEM code page rather than inheriting a
    # caller's chcp setting. Python's UTF-8 mode must not select the decoder.
    mutation = (
        bool(command)
        and Path(command[0]).name.casefold() in {"schtasks", "schtasks.exe"}
        and len(command) > 1
        and command[1].casefold() in {"/create", "/change", "/run", "/end", "/delete"}
    )
    if mutation:
        result = run_native_command(command, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=timeout)
    else:
        result = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout,
            check=False,
        )
    try:
        # Decode in this thread: Windows subprocess reader-thread exceptions
        # otherwise leave stdout/stderr as None instead of reaching the caller.
        stdout = result.stdout.decode("oem")
        stderr = result.stderr.decode("oem")
    except (LookupError, UnicodeError) as error:
        # LookupError covers the OEM codec being unavailable off Windows, so a
        # misplaced call still reaches the caller as a command failure.
        raise subprocess.SubprocessError(  # noqa: TRY003
            f"cannot decode {command[0]} output using the Windows OEM code page"
        ) from error
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        stdout.replace("\r\n", "\n").replace("\r", "\n"),
        stderr.replace("\r\n", "\n").replace("\r", "\n"),
    )
