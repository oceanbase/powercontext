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

"""Stable state and definition models for the personal Server service."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

DEFINITION_VERSION = 2
OWNERSHIP_MARKER = "powercontext.personal-server"


@dataclass(frozen=True)
class ServiceTarget:
    """Exact Server resource identity supplied by a trusted distribution caller."""

    python_executable: str
    package_version: str
    isolated_runtime: bool = False

    def __post_init__(self) -> None:
        if not Path(self.python_executable).is_absolute() or not self.package_version.strip():
            raise ValueError("a service target requires an absolute executable and package version")  # noqa: TRY003
        if type(self.isolated_runtime) is not bool:
            raise TypeError("isolated_runtime must be a boolean")  # noqa: TRY003


class SupportState(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"


class RegistrationState(StrEnum):
    INSTALLED = "installed"
    NOT_INSTALLED = "not_installed"
    INVALID = "invalid"
    UNKNOWN = "unknown"


class DefinitionState(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    MISSING_EXECUTABLE = "missing_executable"
    UNKNOWN = "unknown"


class ManagerState(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ManagerOwnershipState(StrEnum):
    NOT_LOADED = "not_loaded"
    OWNED = "owned"
    FOREIGN = "foreign"
    UNKNOWN = "unknown"


class LivenessState(StrEnum):
    LIVE = "live"
    UNREACHABLE = "unreachable"
    UNKNOWN = "unknown"


class ProbeState(StrEnum):
    LIVE = "live"
    UNREACHABLE = "unreachable"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class EnvironmentFileIdentity:
    path: str
    inode: int
    size: int
    modified_ns: int
    owner_uid: int
    mode: int
    owner_sid: str | None = None
    # Equality ignores st_dev; _same_open_file checks replacement within one read.
    device: int | None = field(default=None, compare=False)

    def fingerprint(self) -> str:
        """Compare the last registration with a candidate without retaining its path or file contents."""
        fields = asdict(self)
        del fields["device"]  # Match identity equality across device renumbering.
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()

    @classmethod
    def from_stat(
        cls,
        path: Path,
        status: os.stat_result,
        *,
        owner_sid: str | None = None,
    ) -> EnvironmentFileIdentity:
        return cls(
            path=os.path.abspath(path),
            device=status.st_dev,
            inode=status.st_ino,
            size=status.st_size,
            modified_ns=status.st_mtime_ns,
            owner_uid=status.st_uid,
            mode=stat.S_IMODE(status.st_mode),
            owner_sid=owner_sid,
        )

    @classmethod
    def from_path(cls, path: Path) -> EnvironmentFileIdentity:
        return cls.from_stat(path, path.stat())


@dataclass(frozen=True)
class ServiceDefinition:
    ownership: str
    definition_version: int
    package_version: str
    python_executable: str
    endpoint: str
    data_dir: str
    env_file: EnvironmentFileIdentity | None = None
    start_on_login: bool = True
    isolated_runtime: bool = False
    observability_home: str | None = None
    service_identifier: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.observability_home is None:
            payload.pop("observability_home", None)
        if self.service_identifier is None:
            payload.pop("service_identifier", None)
        # Omit the default so definitions written before this option was added remain byte-for-byte valid.
        if self.start_on_login:
            payload.pop("start_on_login", None)
        if not self.isolated_runtime:
            payload.pop("isolated_runtime", None)
        environment = payload.get("env_file")
        if isinstance(environment, dict):
            if environment.get("owner_sid") is None:
                # POSIX identities do not have a Windows owner SID. Keep their metadata compatible with older files.
                environment.pop("owner_sid", None)
            if environment.get("device") is None:
                environment.pop("device", None)
        return payload

    @classmethod
    def from_dict(cls, value: object) -> ServiceDefinition:
        if not isinstance(value, dict):
            raise TypeError("service definition must be an object")  # noqa: TRY003
        payload = cast(dict[str, object], value)
        expected = {
            "ownership",
            "definition_version",
            "package_version",
            "python_executable",
            "endpoint",
            "data_dir",
            "env_file",
        }
        optional = {"start_on_login", "isolated_runtime", "observability_home", "service_identifier"}
        if set(payload) - optional != expected:
            raise ValueError("service definition fields do not match the supported contract")  # noqa: TRY003
        environment = payload["env_file"]
        env_file = None
        if environment is not None:
            if not isinstance(environment, dict):
                raise ValueError("service env-file identity must be an object")  # noqa: TRY003
            environment_payload = cast(dict[str, object], environment)
            env_file = EnvironmentFileIdentity(
                path=_required_string(environment_payload, "path"),
                inode=_required_int(environment_payload, "inode"),
                size=_required_int(environment_payload, "size"),
                modified_ns=_required_int(environment_payload, "modified_ns"),
                owner_uid=_optional_int(environment_payload, "owner_uid", default=-1),
                mode=_optional_int(environment_payload, "mode", default=-1),
                owner_sid=_optional_string(environment_payload, "owner_sid", default=None),
                device=_optional_nullable_int(environment_payload, "device"),
            )
        start_on_login = payload.get("start_on_login", True)
        if not isinstance(start_on_login, bool):
            raise TypeError("service definition field 'start_on_login' must be a boolean")  # noqa: TRY003
        isolated_runtime = payload.get("isolated_runtime", False)
        if type(isolated_runtime) is not bool:
            raise TypeError("service definition field 'isolated_runtime' must be a boolean")  # noqa: TRY003
        return cls(
            ownership=_required_string(payload, "ownership"),
            definition_version=_required_int(payload, "definition_version"),
            package_version=_required_string(payload, "package_version"),
            python_executable=_required_string(payload, "python_executable"),
            endpoint=_required_string(payload, "endpoint"),
            data_dir=_required_string(payload, "data_dir"),
            env_file=env_file,
            start_on_login=start_on_login,
            isolated_runtime=isolated_runtime,
            observability_home=_optional_observability_home(payload),
            service_identifier=_optional_string(payload, "service_identifier", default=None),
        )

    def launcher_arguments(
        self,
        *,
        module: str = "powercontext.service.launcher",
        include_env_identity: bool = True,
    ) -> list[str]:
        arguments = [
            self.python_executable,
            # Managed resource files are immutable and must not import code
            # from the user's site packages, working directory or PYTHONPATH.
            *(["-I", "-B"] if self.isolated_runtime else []),
            "-m",
            module,
            "--endpoint",
            self.endpoint,
            "--data-dir",
            self.data_dir,
        ]
        if self.service_identifier is not None:
            arguments.extend(("--service-identifier", self.service_identifier))
        if self.observability_home is not None:
            arguments.extend(("--observability-home", self.observability_home))
        if self.env_file is not None:
            arguments.extend(("--env-file", self.env_file.path))
            if include_env_identity:
                if self.env_file.device is not None:
                    arguments.extend(("--env-file-device", str(self.env_file.device)))
                arguments.extend((
                    "--env-file-inode",
                    str(self.env_file.inode),
                    "--env-file-size",
                    str(self.env_file.size),
                    "--env-file-modified-ns",
                    str(self.env_file.modified_ns),
                    "--env-file-owner-uid",
                    str(self.env_file.owner_uid),
                    "--env-file-mode",
                    str(self.env_file.mode),
                ))
                if self.env_file.owner_sid is not None:
                    arguments.extend(("--env-file-owner-sid", self.env_file.owner_sid))
        return arguments


@dataclass(frozen=True)
class NativeRegistration:
    state: RegistrationState
    definition: ServiceDefinition | None = None
    content: bytes | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ManagerRegistration:
    state: ManagerOwnershipState
    definition: ServiceDefinition | None = None
    detail: str | None = None
    # Task Scheduler does not report the PID of the registered action.
    pid: int | None = None


@dataclass(frozen=True)
class ProbeResult:
    state: ProbeState
    detail: str
    instance: str | None = None


@dataclass(frozen=True)
class ServiceStatus:
    support: SupportState
    registration: RegistrationState
    definition: DefinitionState
    manager: ManagerState
    server_liveness: LivenessState
    endpoint: str | None
    log_location: str | None
    recovery_action: str | None = None
    detail: str | None = None
    manager_ownership: ManagerOwnershipState = ManagerOwnershipState.UNKNOWN
    startup: dict[str, object] | None = None

    @property
    def ok(self) -> bool:
        return (
            self.support is SupportState.SUPPORTED
            and self.registration is RegistrationState.INSTALLED
            and self.definition is DefinitionState.CURRENT
            and self.manager_ownership is ManagerOwnershipState.OWNED
            and self.manager is ManagerState.ACTIVE
            and self.server_liveness is LivenessState.LIVE
        )

    def as_json(self) -> dict[str, object]:
        return {
            "support": self.support.value,
            "registration": self.registration.value,
            "definition": self.definition.value,
            "manager_ownership": self.manager_ownership.value,
            "startup": self.startup or {"phase": "unknown"},
            "manager": self.manager.value,
            "server_liveness": self.server_liveness.value,
            "endpoint": self.endpoint,
            "log_location": self.log_location,
            "recovery_action": self.recovery_action,
            "detail": self.detail,
        }


class ServiceError(RuntimeError):
    """Report a safe, actionable personal-service operation failure."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        status: ServiceStatus | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.status = status


def _required_string(value: dict[str, object], name: str) -> str:
    field = value.get(name)
    if not isinstance(field, str) or not field:
        raise ValueError(  # noqa: TRY003
            f"service definition field {name!r} must be a non-empty string"
        )
    return field


def _required_int(value: dict[str, object], name: str) -> int:
    field = value.get(name)
    if not isinstance(field, int) or isinstance(field, bool):
        raise TypeError(f"service definition field {name!r} must be an integer")  # noqa: TRY003
    return field


def _optional_int(value: dict[str, object], name: str, *, default: int) -> int:
    if name not in value:
        return default
    return _required_int(value, name)


def _optional_nullable_int(value: dict[str, object], name: str) -> int | None:
    if name not in value or value[name] is None:
        return None
    return _required_int(value, name)


def _optional_string(value: dict[str, object], name: str, *, default: str | None) -> str | None:
    if name not in value:
        return default
    field = value[name]
    if field is None and default is None:
        return None
    if not isinstance(field, str) or not field:
        raise TypeError(f"service definition field {name!r} must be a non-empty string")  # noqa: TRY003
    return field


__all__ = [
    "DEFINITION_VERSION",
    "OWNERSHIP_MARKER",
    "DefinitionState",
    "EnvironmentFileIdentity",
    "LivenessState",
    "ManagerOwnershipState",
    "ManagerRegistration",
    "ManagerState",
    "NativeRegistration",
    "ProbeResult",
    "ProbeState",
    "RegistrationState",
    "ServiceDefinition",
    "ServiceError",
    "ServiceStatus",
    "ServiceTarget",
    "SupportState",
]


def _optional_observability_home(payload: dict[str, object]) -> str | None:
    value = payload.get("observability_home")
    if value is not None and (not isinstance(value, str) or not Path(value).is_absolute()):
        raise ValueError("service observability home must be an absolute path")  # noqa: TRY003
    return value
