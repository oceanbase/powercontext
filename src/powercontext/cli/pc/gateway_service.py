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

"""The Gateway as a personal service, next to (never inside) Core's ``powercontext service`` registration.

Core's registration belongs to :mod:`powercontext.service` and is shared with PowerContext Desktop; this module owns a
second, separate one:

* launchd ``com.oceanbase.powercontext.gateway`` with ``ExitTimeOut=35``;
* systemd ``powercontext-gateway.service`` with ``TimeoutStopSec=35s``, ``Restart=on-failure``,
  ``StartLimitBurst=3`` and ``RestartPreventExitStatus=2``.

Both outlast the Gateway's 25-second drain. Each has its own lock file beside the service file, so a Core
operation from Desktop never waits for the Gateway. Callers that need both always take ``pc-up.lock`` first, then the
Core service lock, then this one.

The plist or unit is world-readable, so it holds no settings at all: it runs
:mod:`powercontext.cli.pc.gateway_launcher` with the identity of the private ``0600`` Gateway profile and the SHA-256
of the binary, and the launcher replaces itself with ``pc-gateway``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast

from powercontext.cli.pc import paths, profiles
from powercontext.service.adapters.base import atomic_write
from powercontext.service.model import EnvironmentFileIdentity

LAUNCHD_LABEL = "com.oceanbase.powercontext.gateway"
SYSTEMD_UNIT = "powercontext-gateway.service"
LAUNCHER_MODULE = "powercontext.cli.pc.gateway_launcher"
OWNERSHIP_MARKER = "powercontext.pc-gateway"
DEFINITION_VERSION = 1
# The Gateway drains for 25 seconds and exits hard at 30; the manager must wait longer before it kills it.
STOP_TIMEOUT_SECONDS = 35
START_LIMIT_BURST = 3
START_LIMIT_INTERVAL_SECONDS = 60
# pc-gateway exits with 2 on a configuration error; restarting cannot fix that.
CONFIGURATION_EXIT_STATUS = 2
LOCK_TIMEOUT_SECONDS = 10.0
STDERR_LOG = "gateway.stderr.log"
STDOUT_LOG = "gateway.stdout.log"
START_LIMIT_FILE = "gateway-launchd-starts.json"
_METADATA_ENV = "POWERCONTEXT_GATEWAY_SERVICE_METADATA"
_OWNED_ENV = "POWERCONTEXT_GATEWAY_SERVICE_OWNED"
_UNIT_METADATA = re.compile(rb"^# X-PowerContext-Gateway-Metadata: ([A-Za-z0-9_=-]+)$", re.MULTILINE)
_COMMAND_TIMEOUT = 30.0


class GatewayServiceError(Exception):
    """A Gateway service operation that failed; the message is safe to show."""


class ManagerState(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    FAILED = "failed"
    UNKNOWN = "unknown"


class RegistrationState(StrEnum):
    NOT_INSTALLED = "not_installed"
    INSTALLED = "installed"
    # A file with the Gateway's service name that ``pc`` did not write; it is never changed.
    FOREIGN = "foreign"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class GatewayDefinition:
    """Everything the service file says, none of it secret."""

    python_executable: str
    binary: str
    binary_sha256: str
    version: str
    env_file: EnvironmentFileIdentity
    log_dir: str
    ownership: str = OWNERSHIP_MARKER
    definition_version: int = DEFINITION_VERSION

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        environment = payload["env_file"]
        for name in ("owner_sid", "device"):
            if environment.get(name) is None:
                environment.pop(name, None)
        return payload

    @classmethod
    def from_dict(cls, payload: object) -> GatewayDefinition:
        if not isinstance(payload, dict):
            raise TypeError("Gateway service metadata must be an object")
        value = cast(dict[str, Any], payload)
        environment = value.get("env_file")
        if not isinstance(environment, dict):
            raise TypeError("Gateway service metadata has no environment file identity")
        environment = cast(dict[str, Any], environment)
        return cls(
            python_executable=str(value["python_executable"]),
            binary=str(value["binary"]),
            binary_sha256=str(value["binary_sha256"]),
            version=str(value["version"]),
            env_file=EnvironmentFileIdentity(
                path=str(environment["path"]),
                inode=int(environment["inode"]),
                size=int(environment["size"]),
                modified_ns=int(environment["modified_ns"]),
                owner_uid=int(environment["owner_uid"]),
                mode=int(environment["mode"]),
                owner_sid=environment.get("owner_sid"),
                device=environment.get("device"),
            ),
            log_dir=str(value["log_dir"]),
            ownership=str(value["ownership"]),
            definition_version=int(value["definition_version"]),
        )

    def launcher_arguments(self, *, log_file: Path | None = None, start_limit_file: Path | None = None) -> list[str]:
        identity = self.env_file
        arguments = [
            self.python_executable,
            # Isolated: no user site packages, working directory or PYTHONPATH can change the launcher.
            "-I",
            "-B",
            "-m",
            LAUNCHER_MODULE,
            "--env-file",
            identity.path,
            "--env-file-inode",
            str(identity.inode),
            "--env-file-size",
            str(identity.size),
            "--env-file-modified-ns",
            str(identity.modified_ns),
            "--env-file-owner-uid",
            str(identity.owner_uid),
            "--env-file-mode",
            str(identity.mode),
            "--binary",
            self.binary,
            "--binary-sha256",
            self.binary_sha256,
        ]
        if log_file is not None:
            arguments.extend(("--log-file", str(log_file)))
        if start_limit_file is not None:
            arguments.extend((
                "--start-limit-file",
                str(start_limit_file),
                "--start-limit-burst",
                str(START_LIMIT_BURST),
                "--start-limit-interval",
                str(START_LIMIT_INTERVAL_SECONDS),
            ))
        return arguments


def encode_metadata(definition: GatewayDefinition) -> str:
    content = json.dumps(definition.as_dict(), sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(content).decode("ascii")


def decode_metadata(value: str) -> GatewayDefinition:
    try:
        return GatewayDefinition.from_dict(json.loads(base64.urlsafe_b64decode(value.encode("ascii"))))
    except (KeyError, TypeError, ValueError, UnicodeError, binascii.Error) as error:
        raise GatewayServiceError("the Gateway service metadata is not valid") from error


class GatewayServiceAdapter(Protocol):
    """One native service manager; tests substitute a fake with the same shape."""

    identifier: str
    artifact_path: Path
    lock_path: Path

    def support(self) -> tuple[bool, str]: ...

    def render(self, definition: GatewayDefinition) -> bytes: ...

    def parse(self, content: bytes) -> GatewayDefinition: ...

    def read(self) -> bytes | None: ...

    def write(self, content: bytes) -> None: ...

    def remove(self) -> None: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def state(self) -> ManagerState: ...

    def log_location(self, definition: GatewayDefinition | None) -> str | None: ...


def _read_artifact(path: Path) -> bytes | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise GatewayServiceError(f"cannot inspect {path}: {error.strerror or 'unreadable'}") from error
    if path.is_symlink() or not path.is_file() or status.st_size > 1024 * 1024:
        raise GatewayServiceError(f"{path} is not a regular service file")
    try:
        return path.read_bytes()
    except OSError as error:
        raise GatewayServiceError(f"cannot read {path}: {error.strerror or 'unreadable'}") from error


def _run(
    command: list[str], *, timeout: float = _COMMAND_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as error:
        raise GatewayServiceError(f"cannot run {command[0]}: {type(error).__name__}") from error
    if check and result.returncode != 0:
        detail = " ".join(result.stderr.strip().splitlines())[:300]
        raise GatewayServiceError(f"`{' '.join(command[:3])}` failed" + (f": {detail}" if detail else ""))
    return result


class LaunchdGatewayAdapter:
    """A per-user LaunchAgent in the ``gui/<uid>`` domain."""

    def __init__(self, *, home: Path | None = None, uid: int | None = None) -> None:
        self.identifier = LAUNCHD_LABEL
        self.artifact_path = (home or Path.home()) / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        self.lock_path = self.artifact_path.with_name(f".{LAUNCHD_LABEL}.lock")
        self._uid = os.getuid() if uid is None else uid

    @property
    def _target(self) -> str:
        return f"gui/{self._uid}/{self.identifier}"

    def support(self) -> tuple[bool, str]:
        if sys.platform != "darwin" or shutil.which("launchctl") is None:
            return False, "launchctl is not available"
        return True, "launchd is available"

    def render(self, definition: GatewayDefinition) -> bytes:
        log_dir = Path(definition.log_dir)
        payload: dict[str, Any] = {
            "Label": self.identifier,
            "ProgramArguments": definition.launcher_arguments(
                log_file=log_dir / STDERR_LOG, start_limit_file=log_dir / START_LIMIT_FILE
            ),
            "RunAtLoad": True,
            # The launcher exits 0 once it hit the start limit, which ends the restarts.
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            # launchd sends SIGKILL after 20 seconds by default, before the Gateway's drain finishes.
            "ExitTimeOut": STOP_TIMEOUT_SECONDS,
            "ProcessType": "Standard",
            "StandardOutPath": str(log_dir / STDOUT_LOG),
            "StandardErrorPath": str(log_dir / STDERR_LOG),
            "EnvironmentVariables": {_OWNED_ENV: "true", _METADATA_ENV: encode_metadata(definition)},
        }
        return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)

    def parse(self, content: bytes) -> GatewayDefinition:
        try:
            payload = plistlib.loads(content)
        except (ValueError, plistlib.InvalidFileException) as error:
            raise GatewayServiceError("the Gateway LaunchAgent is not a valid plist") from error
        environment = paths.as_dict(paths.as_dict(payload).get("EnvironmentVariables"))
        metadata = environment.get(_METADATA_ENV)
        if not isinstance(metadata, str) or environment.get(_OWNED_ENV) != "true":
            raise GatewayServiceError("the Gateway LaunchAgent was not written by pc")
        return decode_metadata(metadata)

    def read(self) -> bytes | None:
        return _read_artifact(self.artifact_path)

    def write(self, content: bytes) -> None:
        log_dir = Path(self.parse(content).log_dir)
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(self.artifact_path, content)

    def remove(self) -> None:
        self.artifact_path.unlink(missing_ok=True)

    def start(self) -> None:
        content = self.read()
        if content is not None:
            # A fresh start resets the launcher's start counter.
            (Path(self.parse(content).log_dir) / START_LIMIT_FILE).unlink(missing_ok=True)
        _run(["launchctl", "enable", self._target])
        if self._loaded():
            self._bootout()
        _run(["launchctl", "bootstrap", f"gui/{self._uid}", str(self.artifact_path)])
        _run(["launchctl", "kickstart", self._target])

    def stop(self) -> None:
        if self._loaded():
            self._bootout()
        # The persistent override keeps launchd from loading the agent again at the next login.
        _run(["launchctl", "disable", self._target])

    def state(self) -> ManagerState:
        result = _run(["launchctl", "print", self._target], check=False)
        if result.returncode != 0:
            return ManagerState.INACTIVE if _launchd_missing(result) else ManagerState.UNKNOWN
        if re.search(r"^\s*state = running\s*$", result.stdout, re.MULTILINE):
            return ManagerState.ACTIVE
        exit_code = re.search(r"^\s*last exit code = (-?\d+)", result.stdout, re.MULTILINE)
        if exit_code is not None and int(exit_code.group(1)) != 0:
            return ManagerState.FAILED
        return ManagerState.INACTIVE

    def log_location(self, definition: GatewayDefinition | None) -> str | None:
        return str(Path(definition.log_dir) / STDERR_LOG) if definition is not None else None

    def _loaded(self) -> bool:
        return _run(["launchctl", "print", self._target], check=False).returncode == 0

    def _bootout(self) -> None:
        # bootout sends SIGTERM and waits up to ExitTimeOut; the loop covers launchd versions that return early.
        _run(["launchctl", "bootout", self._target], timeout=STOP_TIMEOUT_SECONDS + 10, check=False)
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS + 5
        while self._loaded():
            if time.monotonic() >= deadline:
                raise GatewayServiceError(f"launchd did not unload {self.identifier} within {STOP_TIMEOUT_SECONDS}s")
            time.sleep(0.1)


def _launchd_missing(result: subprocess.CompletedProcess[str]) -> bool:
    detail = f"{result.stdout}\n{result.stderr}".lower()
    return result.returncode == 113 or "could not find service" in detail or "not found" in detail


class SystemdGatewayAdapter:
    """A ``systemd --user`` unit; its output goes to the journal."""

    def __init__(self, *, config_home: Path | None = None) -> None:
        self.identifier = SYSTEMD_UNIT
        root = config_home or _systemd_config_home()
        self.artifact_path = root / "systemd" / "user" / SYSTEMD_UNIT
        self.lock_path = self.artifact_path.with_name(f".{SYSTEMD_UNIT}.lock")

    def support(self) -> tuple[bool, str]:
        if sys.platform != "linux" or shutil.which("systemctl") is None:
            return False, "systemctl is not available"
        if _run(["systemctl", "--user", "show-environment"], check=False).returncode != 0:
            return False, (
                "the systemd user manager is not running; under WSL2 enable systemd in /etc/wsl.conf "
                "([boot] systemd=true) and restart WSL"
            )
        return True, "systemd --user is available"

    def render(self, definition: GatewayDefinition) -> bytes:
        command = " ".join(_systemd_quote(argument) for argument in definition.launcher_arguments())
        return (
            "# Managed by PowerContext pc; do not edit, run `pc up` instead\n"
            f"# X-PowerContext-Gateway-Metadata: {encode_metadata(definition)}\n"
            "[Unit]\n"
            "Description=PowerContext Gateway\n"
            "After=network.target\n"
            f"StartLimitIntervalSec={START_LIMIT_INTERVAL_SECONDS}\n"
            f"StartLimitBurst={START_LIMIT_BURST}\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            f"Environment={_OWNED_ENV}=true\n"
            f"ExecStart={command}\n"
            "Restart=on-failure\n"
            "RestartSec=5s\n"
            f"RestartPreventExitStatus={CONFIGURATION_EXIT_STATUS}\n"
            "KillSignal=SIGTERM\n"
            f"TimeoutStopSec={STOP_TIMEOUT_SECONDS}s\n"
            "\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        ).encode()

    def parse(self, content: bytes) -> GatewayDefinition:
        match = _UNIT_METADATA.search(content)
        if match is None or not content.startswith(b"# Managed by PowerContext pc"):
            raise GatewayServiceError("the Gateway unit was not written by pc")
        return decode_metadata(match.group(1).decode("ascii"))

    def read(self) -> bytes | None:
        return _read_artifact(self.artifact_path)

    def write(self, content: bytes) -> None:
        atomic_write(self.artifact_path, content)
        _run(["systemctl", "--user", "daemon-reload"])

    def remove(self) -> None:
        self.artifact_path.unlink(missing_ok=True)
        _run(["systemctl", "--user", "daemon-reload"], check=False)

    def start(self) -> None:
        _run(["systemctl", "--user", "reset-failed", self.identifier], check=False)
        _run(["systemctl", "--user", "enable", self.identifier])
        _run(["systemctl", "--user", "restart", self.identifier])

    def stop(self) -> None:
        # `stop` blocks until the unit is down, which TimeoutStopSec bounds.
        _run(["systemctl", "--user", "stop", self.identifier], timeout=STOP_TIMEOUT_SECONDS + 15)
        _run(["systemctl", "--user", "disable", self.identifier])

    def state(self) -> ManagerState:
        result = _run(
            ["systemctl", "--user", "show", "--property=ActiveState", "--value", self.identifier], check=False
        )
        if result.returncode != 0:
            return ManagerState.UNKNOWN
        return {
            "active": ManagerState.ACTIVE,
            "activating": ManagerState.ACTIVE,
            "reloading": ManagerState.ACTIVE,
            "inactive": ManagerState.INACTIVE,
            "deactivating": ManagerState.INACTIVE,
            "failed": ManagerState.FAILED,
        }.get(result.stdout.strip(), ManagerState.UNKNOWN)

    def log_location(self, definition: GatewayDefinition | None) -> str | None:
        return f"journalctl --user --unit {self.identifier}"


class UnsupportedGatewayAdapter:
    """Platforms without a supported service manager for the Gateway (Windows, BSD)."""

    identifier = "pc-gateway"

    def __init__(self, detail: str) -> None:
        self._detail = detail
        self.artifact_path = Path("/unsupported/pc-gateway")
        self.lock_path = Path("/unsupported/.pc-gateway.lock")

    def support(self) -> tuple[bool, str]:
        return False, self._detail

    def render(self, definition: GatewayDefinition) -> bytes:
        raise GatewayServiceError(self._detail)

    def parse(self, content: bytes) -> GatewayDefinition:
        raise GatewayServiceError(self._detail)

    def read(self) -> bytes | None:
        return None

    def write(self, content: bytes) -> None:
        raise GatewayServiceError(self._detail)

    def remove(self) -> None:
        return None

    def start(self) -> None:
        raise GatewayServiceError(self._detail)

    def stop(self) -> None:
        return None

    def state(self) -> ManagerState:
        return ManagerState.INACTIVE

    def log_location(self, definition: GatewayDefinition | None) -> str | None:
        return None


def registered_env_file(adapter: GatewayServiceAdapter | None = None) -> Path | None:
    """Return the Gateway profile the registered service starts with, reading only the service file.

    Pruning old revisions must keep it: the launcher refuses to start once that exact file is gone.
    """

    adapter = native_gateway_adapter() if adapter is None else adapter
    try:
        content = adapter.read()
        return Path(adapter.parse(content).env_file.path) if content is not None else None
    except GatewayServiceError:
        return None


def native_gateway_adapter() -> GatewayServiceAdapter:
    if sys.platform == "darwin":
        return LaunchdGatewayAdapter()
    if sys.platform == "linux":
        return SystemdGatewayAdapter()
    return UnsupportedGatewayAdapter("the Gateway service is available only on macOS and Linux (including WSL2)")


@dataclass(frozen=True)
class Registration:
    state: RegistrationState
    definition: GatewayDefinition | None = None
    content: bytes | None = None
    manager: ManagerState = ManagerState.UNKNOWN
    log_location: str | None = None
    detail: str | None = None

    def as_json(self) -> dict[str, object]:
        definition = self.definition
        return {
            "registration": self.state.value,
            "manager": self.manager.value,
            "version": definition.version if definition is not None else None,
            "binary": definition.binary if definition is not None else None,
            "env_file": definition.env_file.path if definition is not None else None,
            "log_location": self.log_location,
            "detail": self.detail,
        }


class GatewayService:
    """Register, start and stop the Gateway service through one adapter."""

    def __init__(self, adapter: GatewayServiceAdapter | None = None) -> None:
        self.adapter = native_gateway_adapter() if adapter is None else adapter

    @contextmanager
    def locked(self, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Hold the Gateway's own service lock; never the Core one."""

        with profiles.exclusive_lock(
            self.adapter.lock_path, timeout=timeout, busy="another Gateway service operation is still running"
        ):
            yield

    def inspect(self) -> Registration:
        """Read the registration without changing anything."""

        supported, detail = self.adapter.support()
        if not supported:
            return Registration(RegistrationState.UNSUPPORTED, manager=ManagerState.INACTIVE, detail=detail)
        try:
            content = self.adapter.read()
        except GatewayServiceError as error:
            return Registration(RegistrationState.FOREIGN, detail=str(error))
        if content is None:
            return Registration(RegistrationState.NOT_INSTALLED, manager=self.adapter.state())
        try:
            definition = self.adapter.parse(content)
            owned = definition.ownership == OWNERSHIP_MARKER and self.adapter.render(definition) == content
        except GatewayServiceError as error:
            return Registration(RegistrationState.FOREIGN, content=content, detail=str(error))
        if not owned:
            return Registration(
                RegistrationState.FOREIGN,
                content=content,
                detail=f"{self.adapter.artifact_path} was changed outside pc",
            )
        return Registration(
            RegistrationState.INSTALLED,
            definition=definition,
            content=content,
            manager=self.adapter.state(),
            log_location=self.adapter.log_location(definition),
        )

    def install(self, definition: GatewayDefinition) -> bytes:
        """Write the service file for ``definition`` and (re)start it; return the bytes written."""

        content = self.adapter.render(definition)
        self.adapter.write(content)
        self.adapter.start()
        return content

    def restore(self, content: bytes | None, *, start: bool) -> None:
        """Put back a previous service file (``None`` removes it) and optionally start it again."""

        if content is None:
            self.adapter.stop()
            self.adapter.remove()
            return
        self.adapter.write(content)
        if start:
            self.adapter.start()
        else:
            self.adapter.stop()

    def stop(self) -> None:
        """Stop the Gateway, waiting for its drain, and keep it from starting at login."""

        self.adapter.stop()


def wait_for(check: Callable[[], bool], *, timeout: float, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Poll ``check`` until it is true or ``timeout`` seconds pass."""

    deadline = time.monotonic() + timeout
    while True:
        if check():
            return True
        if time.monotonic() >= deadline:
            return False
        sleep(0.25)


def log_tail(path: str | None, *, lines: int = 20) -> list[str]:
    """Return the last ``lines`` lines of a log file, or nothing when it cannot be read."""

    if path is None or not Path(path).is_file():
        return []
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 64 * 1024))
            data = stream.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-lines:]


def _systemd_quote(value: str) -> str:
    if any(character in value for character in "\x00\r\n"):
        raise GatewayServiceError("service command arguments must not contain control characters")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def _systemd_config_home() -> Path:
    configured = os.environ.get("XDG_CONFIG_HOME")
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return Path.home() / ".config"


__all__ = [
    "CONFIGURATION_EXIT_STATUS",
    "LAUNCHD_LABEL",
    "LAUNCHER_MODULE",
    "STOP_TIMEOUT_SECONDS",
    "SYSTEMD_UNIT",
    "GatewayDefinition",
    "GatewayService",
    "GatewayServiceAdapter",
    "GatewayServiceError",
    "LaunchdGatewayAdapter",
    "ManagerState",
    "Registration",
    "RegistrationState",
    "SystemdGatewayAdapter",
    "UnsupportedGatewayAdapter",
    "decode_metadata",
    "encode_metadata",
    "log_tail",
    "native_gateway_adapter",
    "registered_env_file",
    "wait_for",
]
