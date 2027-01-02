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

"""Short-lived native probes. Own the entire tree even after the launcher exits."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

PROBE_SECONDS = 10.0


def probe_environment(home: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TEMP", "TMP", "TMPDIR"}
    }
    env.update(HOME=str(home), USERPROFILE=str(home))
    return env


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Limits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong),
            ("job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", _Limits),
            ("io", ctypes.c_ulonglong * 6),
            ("memory", ctypes.c_size_t * 4),
        ]

    @contextmanager
    def _windows_job(process: subprocess.Popen[str]) -> Iterator[None]:
        # Popen closes the primary thread handle. Resume the suspended process only
        # after assignment, so even a fast launcher cannot spawn outside the job.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            handle = wintypes.HANDLE(int(vars(process)["_handle"]))
            if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            if ctypes.WinDLL("ntdll").NtResumeProcess(handle) != 0:
                raise OSError("Cannot resume native probe")  # noqa: TRY003
            yield
        finally:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)


def _signal_group(process: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(process.pid, sig)
    except PermissionError as denied:
        # Darwin returns EPERM for an unreaped zombie, even for signal 0.
        # Reap the leader and retry the group so live descendants still get
        # the signal and persistent permission errors remain visible.
        if sys.platform != "darwin":
            raise
        try:
            process.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            raise denied from None
        os.killpg(process.pid, sig)


def _terminate_group(process: subprocess.Popen[str]) -> None:
    process.poll()
    with suppress(ProcessLookupError):
        _signal_group(process, signal.SIGTERM)
        until = time.monotonic() + 0.5
        while time.monotonic() < until:
            process.poll()
            _signal_group(process, 0)
            time.sleep(0.01)


@contextmanager
def probe_process(command: list[str], *, env: dict[str, str], cwd: Path) -> Iterator[subprocess.Popen[str]]:
    # On POSIX the bridge interrupts this worker with SIGINT. Do not
    # deliver it between fork and installation of the process group guard.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}) if os.name == "posix" else None
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed native probe, no shell
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=cwd,
            start_new_session=sys.platform != "win32",
            creationflags=0x08000004 if sys.platform == "win32" else 0,  # CREATE_NO_WINDOW | CREATE_SUSPENDED
        )
    except BaseException:
        if mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        raise
    try:
        if sys.platform == "win32":
            with _windows_job(process):
                yield process
        else:
            try:
                if mask is not None:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                yield process
            finally:
                # Do not return on leader exit. A grandchild can still own a pipe.
                try:
                    _terminate_group(process)
                finally:
                    with suppress(ProcessLookupError):
                        _signal_group(process, signal.SIGKILL)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=1)
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            process.stdout.close()


def probe_output(
    command: list[str], *, env: dict[str, str], cwd: Path, deadline: float
) -> subprocess.CompletedProcess[str]:
    """Bound output and runtime even if a grandchild inherits stdout."""
    from threading import Thread

    limit = 1024 * 1024
    with probe_process(command, env=env, cwd=cwd) as process:
        output: list[str] = []

        def read() -> None:
            if process.stdout is not None:
                output.append(process.stdout.read(limit + 1))

        if process.stdin:
            process.stdin.close()
        reader = Thread(target=read, daemon=True)
        reader.start()
        code = process.wait(timeout=max(0, deadline - time.monotonic()))
        reader.join(timeout=max(0, deadline - time.monotonic()))
        if reader.is_alive():
            raise subprocess.TimeoutExpired(command, PROBE_SECONDS)
        if not output or len(output[0]) > limit:
            raise ValueError("Invalid native probe output")  # noqa: TRY003
        return subprocess.CompletedProcess(command, code, output[0])
