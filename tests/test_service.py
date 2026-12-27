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

from __future__ import annotations

import json
import os
import plistlib
import socket
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

import powercontext.service.cli as service_cli
import powercontext_service_bootstrap.__main__ as service_bootstrap
from powercontext.env_file import read_environment_file
from powercontext.paths import POWERCONTEXT_HOME_ENV, powercontext_data_dir
from powercontext.server import cli as server_cli
from powercontext.server.configuration import server_settings_context
from powercontext.service import launcher as service_launcher
from powercontext.service import probe as service_probe
from powercontext.service.adapters import windows as service_windows
from powercontext.service.adapters.base import decode_metadata, definition_state, encode_metadata
from powercontext.service.adapters.launchd import LaunchdUserAdapter
from powercontext.service.adapters.systemd import SystemdUserAdapter
from powercontext.service.adapters.windows import WindowsTaskSchedulerAdapter
from powercontext.service.cli import app as service_app
from powercontext.service.controller import ServiceController
from powercontext.service.environment import load_protected_environment_file
from powercontext.service.model import (
    DEFINITION_VERSION,
    OWNERSHIP_MARKER,
    DefinitionState,
    LivenessState,
    ManagerOwnershipState,
    ManagerRegistration,
    ManagerState,
    NativeRegistration,
    ProbeResult,
    ProbeState,
    RegistrationState,
    ServiceDefinition,
    ServiceError,
    ServiceStatus,
    SupportState,
)
from powercontext.service.probe import probe_server


def _definition(tmp_path: Path, **overrides: object) -> ServiceDefinition:
    values = {
        "ownership": OWNERSHIP_MARKER,
        "definition_version": DEFINITION_VERSION,
        "package_version": version("powercontext"),
        "python_executable": os.path.abspath(sys.executable),
        "endpoint": "http://127.0.0.1:8000",
        "data_dir": str(tmp_path / "data"),
        "env_file": None,
        **overrides,
    }
    return ServiceDefinition(**cast(dict[str, Any], values))


def _secure_windows_file(path: Path) -> None:
    if os.name != "nt":
        return
    account = (
        subprocess
        .run(
            ["whoami.exe"],  # noqa: S607
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
            check=True,
        )
        .stdout.decode("oem")
        .strip()
    )
    # An elevated shell — what hosted Windows runners use — creates files owned
    # by Administrators rather than by the account itself, which the loader rejects.
    subprocess.run(
        ["icacls.exe", str(path), "/setowner", account],  # noqa: S607
        capture_output=True,
        timeout=10,
        check=True,
    )
    subprocess.run(
        [  # noqa: S607
            "icacls.exe",
            str(path),
            "/inheritance:r",
            "/grant:r",
            f"{account}:(F)",
            "SYSTEM:(F)",
            "Administrators:(F)",
        ],
        capture_output=True,
        timeout=10,
        check=True,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows Task Scheduler command decoding")
def test_windows_support_preserves_native_command_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message = "Access denied: café"
    try:
        output = message.encode("oem")
    except UnicodeEncodeError:
        pytest.skip("The system OEM code page cannot represent this diagnostic")
    account, sid = "test\\user", "S-1-5-21-1000"
    adapter = WindowsTaskSchedulerAdapter(home=tmp_path, user_account=account, user_sid=sid)
    monkeypatch.setattr(service_windows, "current_windows_user", lambda: (account, sid))

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 5, b"", output)

    monkeypatch.setattr(subprocess, "run", run)

    support, detail = adapter.support()

    assert support is SupportState.UNSUPPORTED
    assert "Task Scheduler is unavailable" in detail
    assert message in detail


class FakeAdapter:
    identifier = "powercontext.test"

    def __init__(self, tmp_path: Path) -> None:
        self.artifact_path = tmp_path / "powercontext.test"
        self.lock_path = tmp_path / ".powercontext.test.lock"
        self.definition: ServiceDefinition | None = None
        self.content: bytes | None = None
        self.manager = ManagerState.INACTIVE
        self.loaded_definition: ServiceDefinition | None = None
        self.manager_registration_override: ManagerRegistration | None = None
        self.events: list[str] = []
        self.fail_enable = False
        self.fail_start = False
        self.fail_stop = False
        self.fail_disable = False
        self.fail_remove = False
        self.fail_reload = False
        self.suspended = False

    def support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake manager available"

    def platform_support(self) -> tuple[SupportState, str]:
        return SupportState.SUPPORTED, "fake platform available"

    def inspect(self) -> NativeRegistration:
        if self.definition is None:
            return NativeRegistration(RegistrationState.NOT_INSTALLED)
        return NativeRegistration(RegistrationState.INSTALLED, self.definition, self.content)

    def loaded_registration(self) -> ManagerRegistration:
        if self.manager_registration_override is not None:
            return self.manager_registration_override
        if self.loaded_definition is None:
            return ManagerRegistration(ManagerOwnershipState.NOT_LOADED)
        return ManagerRegistration(ManagerOwnershipState.OWNED, definition=self.loaded_definition)

    def render(self, definition: ServiceDefinition) -> bytes:
        return encode_metadata(definition).encode()

    def write(self, content: bytes) -> None:
        self.events.append("write")
        self.content = content
        self.definition = decode_metadata(content.decode())

    def restore(self, content: bytes | None) -> None:
        self.events.append("restore")
        self.content = content
        self.definition = decode_metadata(content.decode()) if content is not None else None

    def reload(self) -> None:
        self.events.append("reload")
        if self.fail_reload:
            raise ServiceError("reload failed")  # noqa: TRY003

    def enable(self) -> None:
        self.events.append("enable")
        if self.fail_enable:
            raise ServiceError("enable failed")  # noqa: TRY003

    def start(self, *, reload_definition: bool) -> None:
        self.events.append(f"start:{reload_definition}")
        if self.fail_start:
            raise ServiceError("start failed")  # noqa: TRY003
        self.manager = ManagerState.ACTIVE
        self.loaded_definition = self.definition

    def stop(self) -> None:
        self.events.append("stop")
        if self.fail_stop:
            raise ServiceError("stop failed")  # noqa: TRY003
        self.manager = ManagerState.INACTIVE
        self.loaded_definition = None

    def disable(self) -> None:
        self.events.append("disable")
        if self.fail_disable:
            raise ServiceError("disable failed")  # noqa: TRY003

    def suspend(self, marker: Path) -> None:
        self.events.append("suspend")
        self.suspended = True

    def resume(self) -> None:
        self.events.append("resume")
        self.suspended = False

    def update_suspended(self) -> None:
        self.events.append("update_suspended")
        self.loaded_definition = self.definition

    def remove(self) -> None:
        self.events.append("remove")
        if self.fail_remove:
            raise ServiceError("remove failed")  # noqa: TRY003
        self.definition = None
        self.content = None

    def manager_state(self) -> ManagerState:
        return self.manager

    def log_location(self, definition: ServiceDefinition | None) -> str | None:
        return "fake logs"

    def uninstall_recovery(self, stage: str) -> str:
        return f"fake-manager recover {stage} {self.artifact_path}"


def _manager_probe(adapter: FakeAdapter):
    def probe(endpoint: str) -> ProbeResult:
        if adapter.manager is ManagerState.ACTIVE:
            return ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok")
        return ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}")

    return probe


@pytest.fixture(autouse=True)
def _clear_server_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in tuple(os.environ):
        if name == "POWERCONTEXT_HOME" or name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name, raising=False)


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtualenv executables may be symbolic links")
def test_service_definition_preserves_virtualenv_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    virtualenv_python = tmp_path / "venv" / "bin" / "python"
    virtualenv_python.parent.mkdir(parents=True)
    virtualenv_python.symlink_to(Path(sys.executable))
    monkeypatch.setattr(sys, "executable", str(virtualenv_python))
    adapter = FakeAdapter(tmp_path)

    ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install()

    assert adapter.definition is not None
    assert adapter.definition.python_executable == str(virtualenv_python)
    assert adapter.definition.python_executable != str(virtualenv_python.resolve())


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtualenv executables may be symbolic links")
def test_recorded_virtualenv_python_can_import_service_launcher() -> None:
    virtualenv_python = Path(sys.executable)
    if virtualenv_python.resolve() == virtualenv_python:
        pytest.skip("the verification Python is not reached through a virtualenv symbolic link")

    result = subprocess.run(
        [str(virtualenv_python), "-m", "powercontext.service.launcher", "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "powercontext-personal-service-launcher" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtualenv executables may be symbolic links")
def test_resolved_base_python_definition_is_stale(tmp_path: Path) -> None:
    virtualenv_python = tmp_path / "venv" / "bin" / "python"
    virtualenv_python.parent.mkdir(parents=True)
    virtualenv_python.symlink_to(Path(sys.executable).resolve())
    definition = _definition(tmp_path, python_executable=str(virtualenv_python.resolve()))

    assert (
        definition_state(
            definition,
            package_version=version("powercontext"),
            python_executable=str(virtualenv_python),
        )
        is DefinitionState.STALE
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtualenv executables may be symbolic links")
def test_install_reconciles_resolved_base_python_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    virtualenv_python = tmp_path / "venv" / "bin" / "python"
    virtualenv_python.parent.mkdir(parents=True)
    virtualenv_python.symlink_to(Path(sys.executable).resolve())
    monkeypatch.setattr(sys, "executable", str(virtualenv_python))
    adapter = FakeAdapter(tmp_path)
    old_definition = _definition(tmp_path, python_executable=str(virtualenv_python.resolve()))
    adapter.definition = old_definition
    adapter.content = adapter.render(old_definition)
    adapter.loaded_definition = old_definition
    adapter.manager = ManagerState.ACTIVE

    status = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install()

    assert status.definition is DefinitionState.CURRENT
    assert adapter.definition is not None
    assert adapter.definition.python_executable == str(virtualenv_python)
    assert adapter.events == ["write", "reload", "enable", "start:True"]


def test_missing_recorded_python_executable_is_reported(tmp_path: Path) -> None:
    definition = _definition(tmp_path, python_executable=str(tmp_path / "removed-venv" / "python"))

    assert (
        definition_state(
            definition,
            package_version=version("powercontext"),
            python_executable=definition.python_executable,
        )
        is DefinitionState.MISSING_EXECUTABLE
    )


def test_direct_python_executable_definition_remains_current(tmp_path: Path) -> None:
    executable = tmp_path / "python"
    executable.write_bytes(b"")
    definition = _definition(tmp_path, python_executable=str(executable))

    assert (
        definition_state(
            definition,
            package_version=definition.package_version,
            python_executable=str(executable),
        )
        is DefinitionState.CURRENT
    )


def test_service_controller_installs_and_starts_one_native_registration(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)

    status = controller.install()

    assert status.ok
    assert adapter.definition is not None
    assert adapter.definition.endpoint == "http://127.0.0.1:8000"
    assert adapter.events == ["write", "reload", "enable", "start:True"]


def test_service_controller_allows_slow_native_startup(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    clock = 0.0

    def monotonic() -> float:
        return clock

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    def probe(endpoint: str) -> ProbeResult:
        if clock >= 45.0:
            return ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok")
        return ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}")

    status = ServiceController(adapter, probe=probe, sleep=sleep, monotonic=monotonic).install()

    assert status.ok
    assert clock >= 45.0


def test_service_controller_keeps_waiting_while_the_native_job_runs(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    clock = 0.0

    def monotonic() -> float:
        return clock

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    def probe(endpoint: str) -> ProbeResult:
        # A first start with a cold bytecode cache: the port opens well after the
        # wall-clock budget, but the native job never stopped making progress.
        if clock >= 90.0:
            return ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok")
        return ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}")

    status = ServiceController(adapter, probe=probe, sleep=sleep, monotonic=monotonic).install()

    assert status.ok
    assert clock >= 90.0


def test_service_controller_stops_waiting_once_the_native_job_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeAdapter(tmp_path)
    clock = 0.0

    def monotonic() -> float:
        return clock

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    def probe(endpoint: str) -> ProbeResult:
        return ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}")

    def start(*, reload_definition: bool) -> None:
        adapter.events.append(f"start:{reload_definition}")
        adapter.manager = ManagerState.FAILED

    monkeypatch.setattr(adapter, "start", start)

    with pytest.raises(ServiceError, match="did not become live"):
        ServiceController(adapter, probe=probe, sleep=sleep, monotonic=monotonic).install()

    # The job is gone, so the grace period must not be entered at all.
    assert 60.0 <= clock < 62.0


def test_service_controller_gives_up_after_the_grace_budget(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    clock = 0.0

    def monotonic() -> float:
        return clock

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    def probe(endpoint: str) -> ProbeResult:
        return ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}")

    # FakeAdapter.start() leaves the manager ACTIVE, so the port is the only thing missing.
    with pytest.raises(ServiceError, match="did not become live"):
        ServiceController(adapter, probe=probe, sleep=sleep, monotonic=monotonic).install()

    # A running job earns a bounded extension, never an unbounded wait.
    assert 180.0 <= clock < 182.0


@pytest.mark.skipif(sys.platform != "win32", reason="login auto-start opt-out is Windows-specific")
def test_service_controller_can_install_without_login_autostart(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)

    status = controller.install(start_on_login=False)

    assert status.ok
    assert adapter.definition is not None and not adapter.definition.start_on_login
    assert adapter.manager is ManagerState.ACTIVE
    assert adapter.events == ["write", "reload", "enable", "start:True"]


def test_service_install_is_idempotent_when_definition_is_current(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)
    controller.install()
    adapter.events.clear()

    status = controller.install()

    assert status.ok
    assert adapter.events == ["enable"]


def test_service_install_reconciles_native_settings_with_unchanged_metadata(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)
    controller.install()
    assert adapter.definition is not None
    definition = adapter.definition
    # Native scheduling settings are not part of ServiceDefinition metadata.
    adapter.content = b"previous native settings"
    adapter.events.clear()

    status = controller.install()

    assert status.ok
    assert adapter.definition == definition
    assert adapter.content == adapter.render(definition)
    assert adapter.events == ["write", "reload", "enable", "start:True"]

    adapter.events.clear()
    assert controller.install().ok
    assert adapter.events == ["enable"]


def test_registration_status_does_not_query_manager_availability(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    definition = _definition(tmp_path)
    adapter.definition = definition
    adapter.content = adapter.render(definition)
    support = Mock(side_effect=AssertionError("registration metadata must not query the manager"))
    adapter.support = support

    status = ServiceController(adapter).registration_status()

    assert status.registration is RegistrationState.INSTALLED
    assert status.endpoint == definition.endpoint
    support.assert_not_called()


def test_install_reloads_a_stale_loaded_definition_even_when_a_foreground_server_is_live(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install()
    assert adapter.definition is not None
    current = adapter.definition
    adapter.loaded_definition = replace(current, package_version="old")
    adapter.manager = ManagerState.INACTIVE
    adapter.events.clear()
    controller = ServiceController(
        adapter,
        probe=lambda endpoint: ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok"),
        sleep=lambda _: None,
    )

    status = controller.install()

    assert status.ok
    assert adapter.loaded_definition == current
    assert adapter.events == ["enable", "start:True"]


def test_service_install_restarts_an_active_but_unreachable_registration(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install()
    adapter.events.clear()
    probes = iter([
        ProbeResult(ProbeState.UNREACHABLE, "hung process"),
        ProbeResult(ProbeState.LIVE, "restarted"),
        ProbeResult(ProbeState.LIVE, "restarted"),
    ])

    status = ServiceController(adapter, probe=lambda _: next(probes), sleep=lambda _: None).install()

    assert status.ok
    assert adapter.events == ["enable", "start:True"]


def test_service_install_rejects_a_non_powercontext_listener_before_writing(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(
        adapter,
        probe=lambda _: ProbeResult(ProbeState.CONFLICT, "invalid liveness response"),
    )

    with pytest.raises(ServiceError, match="another listener"):
        controller.install()

    assert adapter.events == []


def test_service_install_restores_the_previous_definition_when_enable_fails(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    previous = _definition(tmp_path, package_version="old")
    adapter.write(adapter.render(previous))
    adapter.events.clear()
    adapter.fail_enable = True
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)

    with pytest.raises(ServiceError, match="enable failed"):
        controller.install()

    assert adapter.definition == previous
    assert adapter.events == ["write", "reload", "enable", "disable", "restore", "reload", "enable"]


def test_service_install_preserves_status_when_the_native_start_command_fails(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    adapter.fail_start = True
    controller = ServiceController(
        adapter,
        probe=lambda endpoint: ProbeResult(ProbeState.UNREACHABLE, f"cannot reach {endpoint}"),
    )

    with pytest.raises(ServiceError, match="native manager could not start") as raised:
        controller.install()

    assert raised.value.status is not None
    assert raised.value.status.registration is RegistrationState.INSTALLED
    assert raised.value.status.manager is ManagerState.INACTIVE
    assert raised.value.status.server_liveness is LivenessState.UNREACHABLE
    assert raised.value.status.log_location == "fake logs"


def test_service_uninstall_stops_before_removing_the_owned_definition(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)
    controller.install()
    adapter.events.clear()

    status = controller.uninstall()

    assert status.registration is RegistrationState.NOT_INSTALLED
    assert adapter.events == ["stop", "disable", "remove", "reload"]


@pytest.mark.parametrize(
    ("stage", "flag", "expected_events"),
    [
        ("stop", "fail_stop", ["stop"]),
        ("disable", "fail_disable", ["stop", "disable"]),
        ("remove", "fail_remove", ["stop", "disable", "remove"]),
        ("reload", "fail_reload", ["stop", "disable", "remove", "reload"]),
    ],
)
def test_uninstall_partial_failure_reports_remaining_registration_and_recovery(
    tmp_path: Path,
    stage: str,
    flag: str,
    expected_events: list[str],
) -> None:
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)
    controller.install()
    adapter.events.clear()
    setattr(adapter, flag, True)

    with pytest.raises(ServiceError, match=f"during {stage}") as raised:
        controller.uninstall()

    assert adapter.events == expected_events
    assert raised.value.status is not None
    assert raised.value.status.recovery_action is not None
    assert f"recover {stage}" in raised.value.status.recovery_action
    if stage in {"stop", "disable", "remove"}:
        assert str(adapter.artifact_path) in raised.value.status.recovery_action


@pytest.mark.parametrize(
    ("adapter", "stage", "expected"),
    [
        pytest.param(
            SystemdUserAdapter(config_home=Path("relative-systemd-home"), identifier="powercontext-test.service"),
            "disable",
            "systemctl --user disable powercontext-test.service",
            id="systemd-disable",
        ),
        pytest.param(
            SystemdUserAdapter(config_home=Path("relative-systemd-home"), identifier="powercontext-test.service"),
            "reload",
            "systemctl --user daemon-reload",
            id="systemd-reload",
        ),
        pytest.param(
            LaunchdUserAdapter(home=Path("relative-launchd-home"), uid=501, identifier="powercontext.test"),
            "stop",
            "launchctl bootout gui/501/powercontext.test",
            id="launchd-stop",
        ),
        pytest.param(
            LaunchdUserAdapter(home=Path("relative-launchd-home"), uid=501, identifier="powercontext.test"),
            "disable",
            "launchctl disable gui/501/powercontext.test",
            id="launchd-disable",
        ),
    ],
)
def test_native_uninstall_recovery_uses_an_exact_scoped_command(
    adapter: LaunchdUserAdapter | SystemdUserAdapter,
    stage: str,
    expected: str,
) -> None:
    assert adapter.uninstall_recovery(stage) == expected


@pytest.mark.parametrize("ownership", [ManagerOwnershipState.FOREIGN, ManagerOwnershipState.UNKNOWN])
def test_install_rejects_unverified_loaded_service_without_mutation(
    tmp_path: Path,
    ownership: ManagerOwnershipState,
) -> None:
    adapter = FakeAdapter(tmp_path)
    adapter.manager_registration_override = ManagerRegistration(ownership, detail="unverified loaded service")

    with pytest.raises(ServiceError, match="unverified loaded service"):
        ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install()

    assert adapter.events == []
    assert adapter.definition is None


def test_uninstall_rejects_foreign_loaded_service_without_mutation(tmp_path: Path) -> None:
    adapter = FakeAdapter(tmp_path)
    definition = _definition(tmp_path)
    adapter.definition = definition
    adapter.content = adapter.render(definition)
    adapter.manager_registration_override = ManagerRegistration(
        ManagerOwnershipState.FOREIGN,
        detail="foreign loaded service",
    )

    with pytest.raises(ServiceError, match="foreign loaded service"):
        ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).uninstall()

    assert adapter.events == []
    assert adapter.definition == definition


def test_service_install_requires_persistent_config_for_shell_server_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_PORT", "8123")
    monkeypatch.setenv("POWERCONTEXT_HOME", "private-data-directory")
    monkeypatch.setenv("POWERCONTEXT_SERVER_API_KEY", "secret-test-token")
    adapter = FakeAdapter(tmp_path)

    with pytest.raises(ServiceError, match="do not copy shell environment variables") as raised:
        ServiceController(adapter).install()

    assert raised.value.exit_code == 2
    message = str(raised.value)
    assert "POWERCONTEXT_SERVER_HTTP_PORT" in message
    assert "POWERCONTEXT_HOME" in message
    assert "POWERCONTEXT_SERVER_HTTP_PORT=8123" in message
    assert "POWERCONTEXT_HOME=private-data-directory" in message
    assert "POWERCONTEXT_SERVER_API_KEY=<your-current-value>" in message
    assert "secret-test-token" not in message
    assert "powercontext service install --env-file" in message
    assert adapter.events == []


def test_service_install_accepts_a_private_environment_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8123\n", encoding="utf-8")
    environment.chmod(0o600)
    _secure_windows_file(environment)
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)

    status = controller.install(env_file=environment)

    assert status.ok
    assert adapter.definition is not None
    assert adapter.definition.endpoint == "http://127.0.0.1:8123"
    assert adapter.definition.env_file is not None
    assert adapter.definition.env_file.path == str(environment)


_PREFIX_HEADERS = "POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS"
_PREFIX_SETTINGS = (
    "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:test\n"
    "POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL=http://127.0.0.1:8787\n"
)


@pytest.fixture
def gateway_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if os.name == "nt":
        pytest.skip("Gateway installations use Linux or macOS")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    directory = tmp_path / "powercontext"
    directory.mkdir()
    server = directory / ".env"
    server.write_text(_PREFIX_SETTINGS)
    server.chmod(0o600)
    gateway = directory / "gateway.env"
    gateway.write_text("PC_GATEWAY_DEFAULT_SCOPE=existing\n")
    gateway.chmod(0o600)
    adapter = FakeAdapter(tmp_path)
    controller = ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None)
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    return server, gateway, adapter


def test_service_install_synchronizes_one_gateway_key_and_reloads_only_changed_settings(gateway_install) -> None:
    server, gateway, adapter = gateway_install
    command = ["install", "--env-file", str(server)]
    runner = CliRunner()
    result = runner.invoke(service_app, command)
    assert result.exit_code == 0, result.output
    key = read_environment_file(gateway)["PC_GATEWAY_API_KEY"]
    assert key and key not in result.output
    assert read_environment_file(gateway)["PC_GATEWAY_DEFAULT_SCOPE"] == "existing"
    assert json.loads(read_environment_file(server)[_PREFIX_HEADERS]) == {"Authorization": f"Bearer {key}"}
    assert adapter.loaded_definition.env_file == load_protected_environment_file(server).identity
    assert gateway.stat().st_mode & 0o777 == 0o600
    assert server.stat().st_mode & 0o777 == 0o600

    server.write_text(
        _PREFIX_SETTINGS + _PREFIX_HEADERS + '=\'{\n  "X-Other": "keep",\n  "authorization": "old"\n}\' # note\n'
    )
    adapter.events.clear()
    result = runner.invoke(service_app, command)
    assert result.exit_code == 0, result.output
    assert "start:True" in adapter.events
    assert json.loads(read_environment_file(server)[_PREFIX_HEADERS]) == {
        "X-Other": "keep",
        "Authorization": f"Bearer {key}",
    }
    assert "# note" in server.read_text()
    adapter.events.clear()
    before = [path.stat().st_ino for path in (server, gateway)]
    assert runner.invoke(service_app, command).exit_code == 0
    assert [path.stat().st_ino for path in (server, gateway)] == before
    assert not any(event.startswith("start:") for event in adapter.events)


def test_service_upgrade_separates_shared_credentials_and_migrates_host_launchers(
    gateway_install, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, gateway, _ = gateway_install
    gateway.write_text("export PC_GATEWAY_API_KEY=original # note\nPC_GATEWAY_CORE_TOKEN=original\n")
    launchers = tmp_path / ".local/bin"
    launchers.mkdir(parents=True)
    codex = launchers / "codex-pc"
    codex.write_text('#!/bin/sh\nexport PC_GATEWAY_KEY=local\nexec codex --profile powercontext-gateway "$@"\n')
    opencode = launchers / "opencode-pc"
    opencode.write_text(
        '#!/bin/sh\nexport OPENCODE_CONFIG="$HOME/powercontext/opencode-gateway.json"\nexec opencode "$@"\n'
    )
    for launcher in (codex, opencode):
        launcher.chmod(0o755)
    config = server.parent / "opencode-gateway.json"
    options = {"baseURL": "http://127.0.0.1:8787/gateway/v1", "apiKey": "local"}
    config.write_text(json.dumps({"provider": {"powercontext-gateway": {"options": options}}, "model": "keep"}))
    config.chmod(0o600)
    unit = tmp_path / ".config/systemd/user/powercontext-gateway.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart=/bin/sh {server.parent}/run-gateway.sh\n")
    monkeypatch.setattr(sys, "platform", "linux")
    restart = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr("powercontext.service.native_command.run_native_command", restart)

    command = ["install", "--env-file", str(server)]
    result = CliRunner().invoke(service_app, command)
    assert result.exit_code == 0, result.output
    values = read_environment_file(gateway)
    key = values["PC_GATEWAY_API_KEY"]
    assert key != values["PC_GATEWAY_CORE_TOKEN"] == "original"
    assert key not in result.output and "original" not in result.output
    assert "# note" in gateway.read_text()
    assert json.loads(read_environment_file(server)[_PREFIX_HEADERS]) == {"Authorization": f"Bearer {key}"}
    for launcher in (codex, opencode):
        script = launcher.read_text()
        assert "PC_GATEWAY_KEY=local" not in script
        assert "export PC_GATEWAY_KEY=" in script and '"$HOME/powercontext/gateway.env"' in script
        assert key not in script and launcher.stat().st_mode & 0o777 == 0o755
    migrated = json.loads(config.read_text())
    assert migrated["provider"]["powercontext-gateway"]["options"]["apiKey"] == "{env:PC_GATEWAY_KEY}"
    assert migrated["model"] == "keep"
    assert restart.call_args.args[0] == ["systemctl", "--user", "try-restart", unit.name]
    restart.reset_mock()
    assert CliRunner().invoke(service_app, command).exit_code == 0
    restart.assert_not_called()


def test_gateway_upgrade_preserves_nested_callback_headers_and_custom_host_endpoints(gateway_install, tmp_path) -> None:
    server, gateway, _ = gateway_install
    inference = {
        "generation_model": "openai-chat:test",
        "prefix_extraction_gateway_url": "http://127.0.0.1:8787",
        "prefix_extraction_gateway_headers": {"authorization": "old", "X-Other": "keep"},
    }
    server.write_text(f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(inference)}'\n")
    codex = tmp_path / ".local/bin/codex-pc"
    codex.parent.mkdir(parents=True)
    codex.write_text('#!/bin/sh\nexport PC_GATEWAY_KEY=local\nexec codex --profile powercontext-gateway "$@"\n')
    codex.chmod(0o755)
    profile = tmp_path / ".codex/powercontext-gateway.config.toml"
    profile.parent.mkdir()
    profile.write_text('[model_providers.powercontext-gateway]\nbase_url="https://example.org/gateway/v1"\n')
    config = server.parent / "opencode-gateway.json"
    options = {"baseURL": "http://127.0.0.1:8788/gateway/v1", "apiKey": "local"}
    config.write_text(json.dumps({"provider": {"powercontext-gateway": {"options": options}}}))
    config.chmod(0o600)
    before = (codex.read_bytes(), config.read_bytes())
    result = CliRunner().invoke(service_app, ["install", "--env-file", str(server)])
    assert result.exit_code == 0, result.output
    with server_settings_context(env_file=server) as installed:
        headers = installed.inference.prefix_extraction_gateway_headers
        assert {k.lower(): v.get_secret_value() for k, v in headers.items()} == {
            "authorization": "Bearer " + read_environment_file(gateway)["PC_GATEWAY_API_KEY"],
            "x-other": "keep",
        }
    assert (codex.read_bytes(), config.read_bytes()) == before


@pytest.mark.parametrize("invalid", ["shell", "headers", "opencode", "token", "symlink"])
def test_invalid_gateway_upgrade_leaves_both_environment_files_intact(gateway_install, invalid: str) -> None:
    server, gateway, adapter = gateway_install
    if invalid == "shell":
        gateway.write_text('PC_GATEWAY_API_KEY="$MY_GATEWAY_KEY"\n')
    elif invalid == "headers":
        server.write_text(_PREFIX_SETTINGS + _PREFIX_HEADERS + "='invalid'\n")
    elif invalid == "token":
        gateway.write_text("PC_GATEWAY_API_KEY='not a token'\n")
    elif invalid == "symlink":
        gateway.symlink_to(gateway.rename(gateway.with_suffix(".other")))
    else:
        (server.parent / "opencode-gateway.json").write_text("{")
    before = (server.read_bytes(), gateway.read_bytes())
    result = CliRunner().invoke(service_app, ["install", "--env-file", str(server)])
    assert result.exit_code == 2, result.output
    assert (server.read_bytes(), gateway.read_bytes()) == before
    assert adapter.definition is None


@pytest.mark.parametrize("failure", ["write", "reload", "registration", "start"])
def test_failed_gateway_upgrade_preserves_registered_files_for_retry(
    gateway_install, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    server, gateway, adapter = gateway_install
    command = ["install", "--env-file", str(server)]
    runner = CliRunner()
    gateway.unlink()
    assert runner.invoke(service_app, command).exit_code == 0
    gateway.write_text("PC_GATEWAY_DEFAULT_SCOPE=old\n")
    gateway.chmod(0o600)
    previous = gateway.read_bytes(), server.read_bytes()
    unit = tmp_path / ".config/systemd/user/powercontext-gateway.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart=/bin/sh {server.parent}/run-gateway.sh\n")
    monkeypatch.setattr(sys, "platform", "linux")
    restart = Mock(return_value=subprocess.CompletedProcess([], int(failure == "reload")))
    monkeypatch.setattr("powercontext.service.native_command.run_native_command", restart)
    with monkeypatch.context() as failing:
        if failure == "write":
            from powercontext.cli.installation import write_bytes

            def fail_server_write(path: Path, value: bytes) -> None:
                if path == server:
                    raise OSError("disk full")  # noqa: TRY003
                write_bytes(path, value)

            failing.setattr("powercontext.cli.installation.write_bytes", fail_server_write)
        if failure == "registration":
            failing.setattr(adapter, "fail_enable", True)
        if failure == "start":
            failing.setattr(adapter, "fail_start", True)
        assert runner.invoke(service_app, command).exit_code == 1
    assert gateway.read_bytes() == previous[0]
    if failure == "start":
        restart.assert_not_called()
        assert _PREFIX_HEADERS in read_environment_file(server)
    else:
        assert server.read_bytes() == previous[1]
        assert adapter.loaded_definition == adapter.definition
    assert adapter.definition.env_file == load_protected_environment_file(server).identity
    assert not list(server.parent.glob("*.bak"))
    restart.reset_mock()
    restart.return_value = subprocess.CompletedProcess([], 0)
    assert runner.invoke(service_app, command).exit_code == 0
    restart.assert_called_once()
    assert adapter.loaded_definition.env_file == load_protected_environment_file(server).identity
    assert read_environment_file(gateway)["PC_GATEWAY_API_KEY"]


@pytest.mark.parametrize("running", [True, False])
def test_gateway_upgrade_reloads_active_launch_agent_after_core_is_live(
    gateway_install, monkeypatch, tmp_path, running
) -> None:
    server, _, adapter = gateway_install
    live_version = "legacy"

    def probe(endpoint: str) -> ProbeResult:
        nonlocal live_version
        live_version = adapter.loaded_definition.package_version
        return ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok")

    controller = ServiceController(adapter, probe=probe)
    previous = replace(controller.preview_definition(server), package_version=live_version)
    adapter.write(adapter.render(previous))
    adapter.start(reload_definition=False)
    label = "io.oceanbase.powercontext.gateway"
    plist = tmp_path / f"Library/LaunchAgents/{label}.plist"
    plist.parent.mkdir(parents=True)
    arguments = ["/bin/sh", str(server.parent / "run-gateway.sh")]
    plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": arguments}))
    monkeypatch.setattr(sys, "platform", "darwin")
    state = ManagerState.ACTIVE if running else ManagerState.INACTIVE
    monkeypatch.setattr(LaunchdUserAdapter, "manager_state", lambda _: state)
    discoveries = []

    def launchctl(command, **kwargs):
        discoveries.append((command, live_version))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("powercontext.service.native_command.run_native_command", launchctl)
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    result = CliRunner().invoke(service_app, ["install", "--env-file", str(server)])
    assert result.exit_code == 0, result.output
    target = f"gui/{os.getuid()}/{label}"
    restart = ["launchctl", "kickstart", "-k", target]
    assert discoveries == ([(restart, version("powercontext"))] if running else [])


@pytest.mark.parametrize("url", [None, "https://example.com", "http://127.0.0.1:8788", "http://127.0.0.2:8787"])
def test_install_does_not_inject_gateway_credentials_into_other_callbacks(gateway_install, url: str | None) -> None:
    server, gateway, _ = gateway_install
    content = _PREFIX_SETTINGS.replace("http://127.0.0.1:8787", url) if url else ""
    server.write_text(content)
    result = CliRunner().invoke(service_app, ["install", "--env-file", str(server)])
    assert result.exit_code == 0, result.output
    assert server.read_text() == content
    assert read_environment_file(gateway)["PC_GATEWAY_API_KEY"]


def test_explicit_server_run_loads_synchronized_gateway_callback(
    gateway_install, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, gateway, _ = gateway_install
    gateway.write_text("PC_GATEWAY_LISTEN=0.0.0.0:8787\nPC_GATEWAY_API_KEY=existing+/==\n")
    started = Mock()
    monkeypatch.setattr(server_cli, "_run_configured_server", started)
    result = CliRunner().invoke(server_cli.app, ["run", "--env-file", str(server)])
    assert result.exit_code == 0, result.output
    headers = started.call_args.args[0].inference.prefix_extraction_gateway_headers
    assert headers["Authorization"].get_secret_value() == "Bearer existing+/=="
    assert "existing+/==" not in result.output
    assert server.read_text() == _PREFIX_SETTINGS


def test_implicit_server_run_ignores_sibling_gateway(gateway_install, monkeypatch: pytest.MonkeyPatch) -> None:
    server, gateway, _ = gateway_install
    monkeypatch.chdir(server.parent)
    started = Mock()
    monkeypatch.setattr(server_cli, "_run_configured_server", started)
    result = CliRunner().invoke(server_cli.app, ["run"])
    assert result.exit_code == 0, result.output
    assert not started.call_args.args[0].inference.prefix_extraction_gateway_headers
    assert "PC_GATEWAY_API_KEY" not in read_environment_file(gateway)


@pytest.mark.skipif(os.name == "nt", reason="UDS listeners are supported on Unix platforms")
def test_service_install_rejects_uds_before_registering_or_starting(tmp_path: Path) -> None:
    environment = tmp_path / "powercontext.env"
    content = "POWERCONTEXT_SERVER_HTTP_UDS=/run/powercontext/core.sock\n"
    environment.write_text(content, encoding="utf-8")
    environment.chmod(0o600)
    adapter = FakeAdapter(tmp_path)

    with pytest.raises(ServiceError, match="require a TCP Server listener") as raised:
        ServiceController(adapter).install(env_file=environment)

    assert raised.value.exit_code == 2
    assert adapter.events == []
    assert adapter.definition is None
    assert environment.read_text(encoding="utf-8") == content


def test_service_install_does_not_inherit_an_unrecorded_shell_data_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8123\n", encoding="utf-8")
    environment.chmod(0o600)
    _secure_windows_file(environment)
    ambient_data = tmp_path / "ambient-data"
    monkeypatch.setenv(POWERCONTEXT_HOME_ENV, str(ambient_data))
    adapter = FakeAdapter(tmp_path)

    ServiceController(adapter, probe=_manager_probe(adapter), sleep=lambda _: None).install(env_file=environment)

    assert adapter.definition is not None
    assert Path(adapter.definition.data_dir).is_absolute()
    assert Path(adapter.definition.data_dir) != ambient_data


def test_service_install_rejects_a_group_readable_environment_file(tmp_path: Path) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8123\n", encoding="utf-8")
    environment.chmod(0o640)
    if os.name == "nt":
        _secure_windows_file(environment)
        subprocess.run(
            ["icacls.exe", str(environment), "/grant", "*S-1-5-32-545:(R)"],  # noqa: S607
            capture_output=True,
            timeout=10,
            check=True,
        )

    expected = "unexpected account" if os.name == "nt" else "chmod 600"
    with pytest.raises(ServiceError, match=expected):
        ServiceController(FakeAdapter(tmp_path)).install(env_file=environment)


def test_systemd_definition_round_trips_and_detects_tampering(tmp_path: Path) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    executable = str(tmp_path / "Power Context" / "bin" / "python")
    definition = _definition(tmp_path, python_executable=executable)
    rendered = adapter.render(definition)

    adapter.write(rendered)
    installed = adapter.inspect()

    assert installed.state is RegistrationState.INSTALLED
    assert installed.definition == definition
    assert f'"{executable.replace(chr(92), chr(92) * 2)}"'.encode() in rendered

    adapter.artifact_path.write_bytes(rendered + b"# changed\n")
    assert adapter.inspect().state is RegistrationState.INVALID


def test_systemd_inspect_accepts_only_an_intact_legacy_owned_definition(tmp_path: Path) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    definition = _definition(tmp_path, definition_version=1)
    legacy = adapter.render(definition).replace(
        (
            "Environment=POWERCONTEXT_SERVICE_OWNED=true\n"
            f"Environment=POWERCONTEXT_SERVICE_METADATA={encode_metadata(definition)}\n"
        ).encode(),
        b"",
    )
    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(legacy)

    registration = adapter.inspect()

    assert registration.state is RegistrationState.INSTALLED
    assert registration.definition == definition
    assert (
        definition_state(
            definition,
            package_version=definition.package_version,
            python_executable=definition.python_executable,
        )
        is DefinitionState.STALE
    )

    adapter.artifact_path.write_bytes(legacy.replace(b"RestartSec=5s", b"RestartSec=1s"))
    assert adapter.inspect().state is RegistrationState.INVALID


@pytest.mark.parametrize("configured", ["", "relative/config"])
def test_systemd_ignores_non_absolute_xdg_config_home(
    configured: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", configured)

    adapter = SystemdUserAdapter()

    assert adapter.artifact_path == Path.home() / ".config" / "systemd" / "user" / "powercontext.service"


def test_launchd_definition_round_trips_with_argument_array_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    executable = str(tmp_path / "Power Context" / "bin" / "python")
    definition = _definition(tmp_path, python_executable=executable)
    rendered = adapter.render(definition)

    adapter.write(rendered)
    installed = adapter.inspect()
    payload = plistlib.loads(rendered)

    assert installed.state is RegistrationState.INSTALLED
    assert installed.definition == definition
    assert payload["ProgramArguments"][0] == executable
    assert payload["ProcessType"] == "Standard"
    assert payload["StandardOutPath"].replace("\\", "/").endswith("logs/server.stdout.log")
    retry_token = Path(definition.data_dir) / "logs" / "launchd-retry.enabled"
    assert payload["KeepAlive"] == {"PathState": {str(retry_token): True}}
    assert payload["ProgramArguments"][1:3] == ["-m", "powercontext_service_bootstrap"]
    assert payload["ProgramArguments"][3:11] == [
        "--retry-state",
        str(Path(definition.data_dir) / "logs" / "launchd-retry-state.json"),
        "--retry-token",
        str(retry_token),
        "--retry-limit",
        "3",
        "--retry-window-seconds",
        "60",
    ]
    assert (Path(definition.data_dir) / "logs").is_dir()

    failure_state = Path(definition.data_dir) / "logs" / "launchd-retry-state.json"
    failure_state.write_text("[]", encoding="utf-8")
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess(["launchctl"], 113, "", "Could not find service"),
            subprocess.CompletedProcess(["launchctl"], 0, "", ""),
        ]
    )
    monkeypatch.setattr(adapter, "_run", run)
    adapter.enable()
    assert not failure_state.exists()
    assert retry_token.read_text(encoding="utf-8") == "enabled\n"
    assert run.call_args_list == [
        (("print", "gui/501/com.oceanbase.powercontext"), {"check": False}),
        (("enable", "gui/501/com.oceanbase.powercontext"), {}),
    ]


def test_windows_definition_round_trips_with_task_scheduler_logs(tmp_path: Path) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
        user_account=r"CONTOSO\alice",
        user_sid="S-1-5-21-100-200-300-1001",
    )
    definition = _definition(tmp_path)
    rendered = adapter.render(definition)

    adapter.write(rendered)
    installed = adapter.inspect()
    root = ET.fromstring(rendered)  # noqa: S314
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"

    assert installed.state is RegistrationState.INSTALLED
    assert installed.definition == definition
    assert rendered.startswith(b"\xff\xfe")
    uri = root.find(f"{namespace}RegistrationInfo/{namespace}URI")
    principal_user = root.find(f"{namespace}Principals/{namespace}Principal/{namespace}UserId")
    hidden = root.find(f"{namespace}Settings/{namespace}Hidden")
    restart_count = root.find(f"{namespace}Settings/{namespace}RestartOnFailure/{namespace}Count")
    logon_user = root.find(f"{namespace}Triggers/{namespace}LogonTrigger/{namespace}UserId")
    arguments = root.find(f"{namespace}Actions/{namespace}Exec/{namespace}Arguments")
    assert uri is not None and uri.text == r"\PowerContext Test"
    assert principal_user is not None and principal_user.text == "S-1-5-21-100-200-300-1001"
    assert hidden is not None and hidden.text == "true"
    assert restart_count is not None and restart_count.text == "3"
    assert logon_user is not None and logon_user.text == r"CONTOSO\alice"
    assert arguments is not None
    assert arguments.text is not None and arguments.text.endswith(
        r"--stderr " + str(Path(definition.data_dir) / "logs" / "server.stderr.log")
    )
    assert (Path(definition.data_dir) / "logs").is_dir()


def test_windows_inspection_accepts_the_previous_priority_without_accepting_other_changes(tmp_path: Path) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
        user_account=r"CONTOSO\alice",
        user_sid="S-1-5-21-100-200-300-1001",
    )
    definition = _definition(tmp_path)
    rendered = adapter.render(definition).decode("utf-16")
    assert "<Priority>6</Priority>" in rendered
    legacy = rendered.replace("<Priority>6</Priority>", "<Priority>7</Priority>")

    adapter.write(legacy.encode("utf-16"))
    assert adapter.inspect().state is RegistrationState.INSTALLED
    assert adapter.inspect().definition == definition

    changed = legacy.replace("<Hidden>true</Hidden>", "<Hidden>false</Hidden>")
    adapter.write(changed.encode("utf-16"))
    assert adapter.inspect().state is RegistrationState.INVALID


def test_windows_definition_can_disable_login_trigger(tmp_path: Path) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
        user_account=r"CONTOSO\alice",
        user_sid="S-1-5-21-100-200-300-1001",
    )
    definition = _definition(tmp_path, start_on_login=False)
    rendered = adapter.render(definition)
    root = ET.fromstring(rendered)  # noqa: S314
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"

    adapter.write(rendered)

    assert root.find(f"{namespace}Triggers/{namespace}LogonTrigger") is None
    assert adapter.inspect().definition == definition


def test_windows_loaded_registration_requires_owned_task_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
        user_account=r"CONTOSO\alice",
        user_sid="S-1-5-21-100-200-300-1001",
    )
    definition = _definition(tmp_path)
    rendered = adapter.render(definition)
    output = rendered.decode("utf-16")
    run = Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], 0, output, ""))
    monkeypatch.setattr(adapter, "_run", run)

    assert adapter.loaded_registration().state is ManagerOwnershipState.OWNED

    foreign = output.replace("<Hidden>true</Hidden>", "<Hidden>false</Hidden>", 1)
    run.return_value = subprocess.CompletedProcess(["schtasks.exe"], 0, foreign, "")

    registration = adapter.loaded_registration()

    assert registration.state is ManagerOwnershipState.FOREIGN
    assert registration.detail is not None
    assert "hidden-window policy" in registration.detail


@pytest.mark.parametrize("extra_parent", ["Actions", "Triggers", "Principals"])
def test_windows_loaded_registration_rejects_extra_task_elements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_parent: str,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
        user_account=r"CONTOSO\alice",
        user_sid="S-1-5-21-100-200-300-1001",
    )
    definition = _definition(tmp_path)
    root = ET.fromstring(adapter.render(definition))  # noqa: S314
    parent = next(child for child in root if child.tag.endswith(extra_parent))
    ET.SubElement(
        parent,
        parent.tag.rsplit("}", 1)[0]
        + "}"
        + {
            "Actions": "Exec",
            "Triggers": "TimeTrigger",
            "Principals": "Principal",
        }[extra_parent],
    )
    output = ET.tostring(root, encoding="utf-16", xml_declaration=True).decode("utf-16")
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], 0, output, "")),
    )

    registration = adapter.loaded_registration()

    assert registration.state is ManagerOwnershipState.FOREIGN
    assert registration.detail is not None
    assert "structure" in registration.detail


@pytest.mark.parametrize(
    ("status", "last_result", "expected"),
    [
        ("Running", "0", ManagerState.ACTIVE),
        ("Running", "267009", ManagerState.ACTIVE),
        ("Ready", "267011", ManagerState.INACTIVE),
        ("Ready", "1", ManagerState.FAILED),
        ("Disabled", "0", ManagerState.INACTIVE),
        # The status text is localized, but the running result code is stable.
        ("正在运行", "267009", ManagerState.ACTIVE),
        ("准备就绪", "0", ManagerState.INACTIVE),
        ("unknown", "not-a-result", ManagerState.UNKNOWN),
    ],
)
def test_windows_manager_state_uses_schtasks_task_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    last_result: str,
    expected: ManagerState,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(config_home=tmp_path)
    output = f'"HOST","{adapter.identifier}","N/A","{status}","Interactive only","Never","{last_result}"\n'
    monkeypatch.setattr(
        adapter,
        "_run_task_info",
        Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], 0, output, "")),
    )

    assert adapter.manager_state() is expected


def test_windows_manager_state_accepts_schtasks_csv_without_a_host_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(config_home=tmp_path)
    output = f'"{adapter.identifier}","N/A","Running","Interactive only","Never","0"\n'
    monkeypatch.setattr(
        adapter,
        "_run_task_info",
        Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], 0, output, "")),
    )

    assert adapter.manager_state() is ManagerState.ACTIVE


def test_windows_manager_state_treats_a_missing_task_as_inactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(config_home=tmp_path)
    monkeypatch.setattr(
        adapter,
        "_run_task_info",
        Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], -2147024894, "", "")),
    )

    assert adapter.manager_state() is ManagerState.INACTIVE


def test_windows_task_info_uses_schtasks_instead_of_powershell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = WindowsTaskSchedulerAdapter(config_home=tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess(["schtasks.exe"], 0, "", ""))
    monkeypatch.setattr(adapter, "_run", run)

    adapter._run_task_info(check=False)

    run.assert_called_once_with(
        "/Query",
        "/TN",
        adapter.identifier,
        "/FO",
        "CSV",
        "/NH",
        "/V",
        "/HRESULT",
        check=False,
    )


def test_windows_uninstall_recovery_uses_scoped_task_commands(tmp_path: Path) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier=r"\PowerContext Test",
    )

    assert adapter.uninstall_recovery("stop") == 'schtasks.exe /End /TN "\\PowerContext Test" /HRESULT'
    assert adapter.uninstall_recovery("disable") == 'schtasks.exe /Change /TN "\\PowerContext Test" /DISABLE /HRESULT'
    assert adapter.uninstall_recovery("remove") == 'schtasks.exe /Delete /TN "\\PowerContext Test" /F /HRESULT'


@pytest.mark.parametrize("changed_field", ["ProcessType", "ThrottleInterval", "ProgramArguments"])
def test_launchd_inspect_accepts_only_an_intact_background_definition(tmp_path: Path, changed_field: str) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    definition = _definition(tmp_path)
    payload = plistlib.loads(adapter.render(definition))
    payload["ProcessType"] = "Background"
    adapter.write(plistlib.dumps(payload))

    registration = adapter.inspect()

    assert registration.state is RegistrationState.INSTALLED
    assert registration.definition == definition

    payload[changed_field] = {
        "ProcessType": "Interactive",
        "ThrottleInterval": 1,
        "ProgramArguments": ["/bin/sleep", "30"],
    }[changed_field]
    adapter.artifact_path.write_bytes(plistlib.dumps(payload))
    assert adapter.inspect().state is RegistrationState.INVALID


def test_launchd_inspect_accepts_only_an_intact_legacy_owned_definition(tmp_path: Path) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    definition = _definition(tmp_path, definition_version=1)
    payload = plistlib.loads(adapter.render(definition))
    failure_state = Path(definition.data_dir) / "logs" / "launchd-retry-state.json"
    payload["ProgramArguments"] = [
        *definition.launcher_arguments(include_env_identity=False),
        "--failure-state",
        str(failure_state),
        "--failure-limit",
        "3",
        "--failure-window-seconds",
        "60",
    ]
    payload["KeepAlive"] = {"SuccessfulExit": False}
    payload["ProcessType"] = "Background"
    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))

    registration = adapter.inspect()

    assert registration.state is RegistrationState.INSTALLED
    assert registration.definition == definition
    assert (
        definition_state(
            definition,
            package_version=definition.package_version,
            python_executable=definition.python_executable,
        )
        is DefinitionState.STALE
    )

    payload["ThrottleInterval"] = 1
    adapter.artifact_path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))
    assert adapter.inspect().state is RegistrationState.INVALID


@pytest.mark.parametrize(
    ("output", "returncode", "expected"),
    [
        ("state = running\n", 0, ManagerState.ACTIVE),
        ("state = exited\nlast exit code = 0\n", 0, ManagerState.INACTIVE),
        ("state = exited\nlast exit code = 1\n", 0, ManagerState.FAILED),
        ("state = exited\nlast terminating signal = Terminated: 15\n", 0, ManagerState.FAILED),
        ("state = exited\n", 0, ManagerState.UNKNOWN),
        ("state = not running\nlast exit code = 0\n", 0, ManagerState.INACTIVE),
        ("state = not running\nlast exit code = 1\n", 0, ManagerState.FAILED),
        ("state = not running\n", 0, ManagerState.INACTIVE),
        ("", 113, ManagerState.INACTIVE),
        ("unexpected output\n", 0, ManagerState.UNKNOWN),
    ],
)
def test_launchd_manager_state_uses_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    returncode: int,
    expected: ManagerState,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    result = subprocess.CompletedProcess(["launchctl"], returncode, stdout=output, stderr="Could not find service")
    monkeypatch.setattr(adapter, "_run", Mock(return_value=result))

    assert adapter.manager_state() is expected


@pytest.mark.parametrize("corruption", ["path", "program", "arguments", "marker", "metadata"])
def test_launchd_loaded_registration_requires_matching_path_arguments_and_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    definition = _definition(tmp_path)
    arguments = plistlib.loads(adapter.render(definition))["ProgramArguments"]

    def output(path: Path, values: list[str]) -> str:
        rendered_arguments = "\n".join(f"    {value}" for value in values)
        return (
            f"path = {path}\n"
            f"program = {values[0]}\n"
            "arguments = {\n"
            f"{rendered_arguments}\n"
            "}\n"
            "environment = {\n"
            "    POWERCONTEXT_SERVICE_OWNED => true\n"
            f"    POWERCONTEXT_SERVICE_METADATA => {encode_metadata(definition)}\n"
            "}\n"
            "state = running\n"
        )

    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["launchctl"], 0, output(adapter.artifact_path, arguments), "")),
    )
    assert adapter.loaded_registration().state is ManagerOwnershipState.OWNED

    foreign = output(adapter.artifact_path, arguments)
    replacements = {
        "path": (str(adapter.artifact_path), str(tmp_path / "foreign.plist")),
        "program": (f"program = {arguments[0]}", f"program = {arguments[0]}.foreign"),
        "arguments": (definition.endpoint, "http://127.0.0.1:9000"),
        "marker": ("POWERCONTEXT_SERVICE_OWNED", "FOREIGN_SERVICE_OWNED"),
        "metadata": (encode_metadata(definition), "invalid-metadata"),
    }
    old, new = replacements[corruption]
    foreign = foreign.replace(old, new, 1)
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["launchctl"], 0, foreign, "")),
    )
    assert adapter.loaded_registration().state is ManagerOwnershipState.FOREIGN


@pytest.mark.parametrize("padding", [1, 2], ids=["single-padding", "double-padding"])
def test_launchd_loaded_registration_reads_metadata_with_consumed_equals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    padding: int,
) -> None:
    """`launchctl` echoes `=`-terminated values as `NAME=value =>` and drops the padding."""
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    base = _definition(tmp_path)
    definition: ServiceDefinition | None = None
    metadata = ""
    for suffix in range(3):
        candidate = replace(base, data_dir=f"{base.data_dir}{'x' * suffix}")
        encoded = encode_metadata(candidate)
        if encoded.endswith("=" * padding) and not encoded.endswith("=" * (padding + 1)):
            definition, metadata = candidate, encoded
            break
    assert definition is not None

    arguments = plistlib.loads(adapter.render(definition))["ProgramArguments"]
    rendered_arguments = "\n".join(f"    {value}" for value in arguments)
    echoed_metadata = metadata.rstrip("=")
    output = (
        f"path = {adapter.artifact_path}\n"
        f"program = {arguments[0]}\n"
        "arguments = {\n"
        f"{rendered_arguments}\n"
        "}\n"
        "environment = {\n"
        "    POWERCONTEXT_SERVICE_OWNED => true\n"
        f"    POWERCONTEXT_SERVICE_METADATA={echoed_metadata} =>\n"
        "}\n"
        "state = running\n"
    )
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["launchctl"], 0, output, "")),
    )

    assert adapter.loaded_registration().state is ManagerOwnershipState.OWNED


def test_launchd_loaded_registration_recognizes_an_intact_legacy_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    definition = _definition(tmp_path, definition_version=1)
    failure_state = Path(definition.data_dir) / "logs" / "launchd-retry-state.json"
    arguments = [
        *definition.launcher_arguments(include_env_identity=False),
        "--failure-state",
        str(failure_state),
        "--failure-limit",
        "3",
        "--failure-window-seconds",
        "60",
    ]
    rendered_arguments = "\n".join(f"    {value}" for value in arguments)
    output = (
        f"path = {adapter.artifact_path}\n"
        f"program = {arguments[0]}\n"
        "arguments = {\n"
        f"{rendered_arguments}\n"
        "}\n"
        "environment = {\n"
        "    POWERCONTEXT_SERVICE_OWNED => true\n"
        f"    POWERCONTEXT_SERVICE_METADATA => {encode_metadata(definition)}\n"
        "}\n"
        "state = not running\n"
    )
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["launchctl"], 0, output, "")),
    )

    registration = adapter.loaded_registration()

    assert registration.state is ManagerOwnershipState.OWNED
    assert registration.definition == definition


def test_launchd_stop_waits_until_bootout_removes_the_loaded_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    definition = _definition(tmp_path)
    states = iter((
        ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition),
        ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition),
        ManagerRegistration(ManagerOwnershipState.NOT_LOADED),
    ))
    monkeypatch.setattr(adapter, "loaded_registration", lambda: next(states))
    run = Mock()
    monkeypatch.setattr(adapter, "_run", run)
    monkeypatch.setattr("powercontext.service.adapters.launchd.time.sleep", lambda _delay: None)

    adapter.stop()

    run.assert_called_once_with("bootout", "gui/501/com.oceanbase.powercontext")


def test_launchd_start_kickstarts_a_newly_bootstrapped_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = LaunchdUserAdapter(home=tmp_path, uid=501)
    monkeypatch.setattr(
        adapter,
        "loaded_registration",
        lambda: ManagerRegistration(ManagerOwnershipState.NOT_LOADED),
    )
    run = Mock()
    monkeypatch.setattr(adapter, "_run", run)

    adapter.start(reload_definition=False)

    assert run.call_args_list == [
        (("bootstrap", "gui/501", str(adapter.artifact_path)), {}),
        (("kickstart", "gui/501/com.oceanbase.powercontext"), {}),
    ]


@pytest.mark.parametrize("corruption", ["fragment", "path", "arguments", "marker", "metadata"])
def test_systemd_loaded_registration_requires_matching_fragment_command_and_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    definition = _definition(tmp_path)

    def output(endpoint: str) -> str:
        arguments = definition.launcher_arguments()
        arguments[arguments.index("--endpoint") + 1] = endpoint
        return (
            "LoadState=loaded\n"
            f"FragmentPath={adapter.artifact_path}\n"
            f"ExecStart={{ path={arguments[0]} ; argv[]={' '.join(arguments)} ; ignore_errors=no ; }}\n"
            "Environment=POWERCONTEXT_SERVICE_OWNED=true "
            f"POWERCONTEXT_SERVICE_METADATA={encode_metadata(definition)}\n"
        )

    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["systemctl"], 0, output(definition.endpoint), "")),
    )
    assert adapter.loaded_registration().state is ManagerOwnershipState.OWNED

    foreign = output(definition.endpoint)
    replacements = {
        "fragment": (str(adapter.artifact_path), str(tmp_path / "foreign.service")),
        "path": (f"path={definition.python_executable}", f"path={definition.python_executable}.foreign"),
        "arguments": (definition.endpoint, "http://127.0.0.1:9000"),
        "marker": ("POWERCONTEXT_SERVICE_OWNED", "FOREIGN_SERVICE_OWNED"),
        "metadata": (encode_metadata(definition), "invalid-metadata"),
    }
    old, new = replacements[corruption]
    foreign = foreign.replace(old, new, 1)
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["systemctl"], 0, foreign, "")),
    )
    assert adapter.loaded_registration().state is ManagerOwnershipState.FOREIGN


def test_systemd_loaded_registration_recognizes_an_intact_legacy_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    definition = _definition(tmp_path, definition_version=1)
    metadata = encode_metadata(definition)
    legacy = adapter.render(definition).replace(
        (
            f"Environment=POWERCONTEXT_SERVICE_OWNED=true\nEnvironment=POWERCONTEXT_SERVICE_METADATA={metadata}\n"
        ).encode(),
        b"",
    )
    adapter.artifact_path.parent.mkdir(parents=True)
    adapter.artifact_path.write_bytes(legacy)
    arguments = definition.launcher_arguments(include_env_identity=False)
    output = (
        "LoadState=loaded\n"
        f"FragmentPath={adapter.artifact_path}\n"
        f"ExecStart={{ path={arguments[0]} ; argv[]={' '.join(arguments)} ; ignore_errors=no ; }}\n"
        "Environment=\n"
    )
    monkeypatch.setattr(
        adapter,
        "_run",
        Mock(return_value=subprocess.CompletedProcess(["systemctl"], 0, output, "")),
    )

    registration = adapter.loaded_registration()

    assert registration.state is ManagerOwnershipState.OWNED
    assert registration.definition == definition


@pytest.mark.parametrize(
    "adapter_type",
    [pytest.param("launchd", id="launchd"), pytest.param("systemd", id="systemd")],
)
def test_manager_query_failure_reports_unknown_ownership(
    tmp_path: Path,
    adapter_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = (
        LaunchdUserAdapter(home=tmp_path, uid=501)
        if adapter_type == "launchd"
        else SystemdUserAdapter(config_home=tmp_path)
    )
    result = subprocess.CompletedProcess(["manager"], 1, stdout="", stderr="permission denied")
    monkeypatch.setattr(adapter, "_run", Mock(return_value=result))

    registration = adapter.loaded_registration()

    assert registration.state is ManagerOwnershipState.UNKNOWN
    assert registration.detail is not None
    assert "permission denied" in registration.detail


@pytest.mark.parametrize("state", ["activating", "deactivating"])
def test_systemd_transitional_manager_state_remains_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    result = subprocess.CompletedProcess(["systemctl"], 0, stdout=state, stderr="")
    monkeypatch.setattr(adapter, "_run", Mock(return_value=result))

    assert adapter.manager_state() is ManagerState.UNKNOWN


def test_systemd_stop_does_not_skip_a_transitional_loaded_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    definition = _definition(tmp_path)
    monkeypatch.setattr(
        adapter,
        "loaded_registration",
        lambda: ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition),
    )
    monkeypatch.setattr(adapter, "manager_state", lambda: ManagerState.UNKNOWN)
    run = Mock()
    monkeypatch.setattr(adapter, "_run", run)

    adapter.stop()

    run.assert_called_once_with("stop", "powercontext.service")


def test_systemd_definition_reload_restarts_a_transitional_loaded_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path)
    definition = _definition(tmp_path)
    monkeypatch.setattr(
        adapter,
        "loaded_registration",
        lambda: ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition),
    )
    run = Mock()
    monkeypatch.setattr(adapter, "_run", run)

    adapter.start(reload_definition=True)

    run.assert_called_once_with("restart", "powercontext.service")


class _LivenessHandler(BaseHTTPRequestHandler):
    include_request_id = True

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.include_request_id:
            self.send_header("X-PowerContext-Request-ID", "0123456789abcdef")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, format: str, *_args: object) -> None:  # noqa: A002
        return None


def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = cast(tuple[str, int], server.server_address)
    return server, thread, f"http://{host}:{port}"


def test_service_probe_recognizes_the_powercontext_liveness_contract() -> None:
    server, thread, endpoint = _serve(_LivenessHandler)
    try:
        assert probe_server(endpoint).state is ProbeState.LIVE
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_service_probe_bypasses_process_http_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    server, thread, endpoint = _serve(_LivenessHandler)
    try:
        assert service_probe.probe_server(endpoint).state is ProbeState.LIVE
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_service_probe_treats_an_invalid_listener_as_a_conflict() -> None:
    class InvalidHandler(_LivenessHandler):
        include_request_id = False

    server, thread, endpoint = _serve(InvalidHandler)
    try:
        assert probe_server(endpoint).state is ProbeState.CONFLICT
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_service_probe_reports_an_absent_listener_as_unreachable() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    _, port = listener.getsockname()
    listener.close()

    assert probe_server(f"http://127.0.0.1:{port}").state is ProbeState.UNREACHABLE


def test_service_status_json_preserves_the_stable_state_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.ACTIVE,
        server_liveness=LivenessState.LIVE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.status.return_value = status
    monkeypatch.setattr("powercontext.service.cli._controller", lambda: controller)

    result = CliRunner().invoke(service_app, ["status", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == status.as_json()


def test_service_install_cli_renders_post_commit_failure_status(monkeypatch: pytest.MonkeyPatch) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.FAILED,
        server_liveness=LivenessState.UNREACHABLE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        recovery_action="inspect logs",
        detail="cannot reach endpoint",
    )
    controller = Mock()
    controller.install.side_effect = ServiceError("start failed", status=status)
    monkeypatch.setattr("powercontext.service.cli._controller", lambda: controller)

    result = CliRunner().invoke(service_app, ["install", "--start-on-login"])

    assert result.exit_code == 1
    assert "installation failed: start failed" in result.output
    assert "registration: installed" in result.output
    assert "manager: failed" in result.output
    assert "server liveness: unreachable (http://127.0.0.1:8000)" in result.output
    assert "logs: fake logs" in result.output


def test_service_install_cli_prompts_for_login_autostart(monkeypatch: pytest.MonkeyPatch) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.INACTIVE,
        server_liveness=LivenessState.UNREACHABLE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.install.return_value = status
    confirm = Mock(return_value=False)
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    monkeypatch.setattr(service_cli.sys, "platform", "win32")
    monkeypatch.setattr(service_cli.typer, "confirm", confirm)

    result = CliRunner().invoke(service_app, ["install"])

    assert result.exit_code == 0
    confirm.assert_called_once_with("Enable automatic Server startup when you log in?", default=False)
    controller.install.assert_called_once_with(env_file=None, start_on_login=False)
    assert "without login auto-start" in result.output
    assert "environment file: not configured" in result.output
    assert "POWERCONTEXT_SERVER_AUTH_TOKEN" in result.output
    assert "the value is never printed" in result.output
    assert "Inference capability notice" in result.output
    assert "可能影响部分制品功能" in result.output
    assert "https://powercontext.oceanbase.io/en/docs/reference/configuration/" in result.output


def test_service_install_cli_reports_the_environment_file_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.ACTIVE,
        server_liveness=LivenessState.LIVE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.install.return_value = status
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_ACCESS_MODE=disabled\n", encoding="utf-8")

    result = CliRunner().invoke(service_app, ["install", "--env-file", str(environment), "--start-on-login"])

    assert result.exit_code == 0
    assert f"environment file: {environment.resolve()} (mode 0600)" in result.output
    assert "token location: POWERCONTEXT_SERVER_AUTH_TOKEN" in result.output
    assert "the value is never printed" in result.output
    assert "Inference capability notice" in result.output


def test_service_install_preflight_keeps_the_environment_file_authoritative(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.ACTIVE,
        server_liveness=LivenessState.LIVE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.install.return_value = status
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1\n", encoding="utf-8")
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_HOST", "0.0.0.0")  # noqa: S104 - exercise the rejected non-loopback shell value.

    result = CliRunner().invoke(service_app, ["install", "--env-file", str(environment), "--start-on-login"])

    assert result.exit_code == 0
    controller.install.assert_called_once_with(env_file=environment, start_on_login=True)


def test_service_install_cli_expands_the_environment_file_home_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.ACTIVE,
        server_liveness=LivenessState.LIVE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.install.return_value = status
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Windows expanduser reads USERPROFILE rather than HOME.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_ACCESS_MODE=disabled\n", encoding="utf-8")

    result = CliRunner().invoke(
        service_app,
        ["install", "--env-file", "~/powercontext.env", "--start-on-login"],
    )

    assert result.exit_code == 0
    controller.install.assert_called_once_with(env_file=environment, start_on_login=True)
    assert f"environment file: {environment.resolve()} (mode 0600)" in result.output


def test_service_install_cli_omits_inference_notice_when_models_are_configured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.ACTIVE,
        server_liveness=LivenessState.LIVE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.install.return_value = status
    monkeypatch.setattr(service_cli, "_controller", lambda: controller)
    environment = tmp_path / "powercontext.env"
    environment.write_text(
        "\n".join((
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:test-generation",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:test-embedding",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=test-profile",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=3",
            "",
        )),
        encoding="utf-8",
    )

    result = CliRunner().invoke(service_app, ["install", "--env-file", str(environment), "--start-on-login"])

    assert result.exit_code == 0
    assert "Inference capability notice" not in result.output


def test_service_uninstall_cli_renders_partial_failure_status(monkeypatch: pytest.MonkeyPatch) -> None:
    status = ServiceStatus(
        support=SupportState.SUPPORTED,
        registration=RegistrationState.INSTALLED,
        definition=DefinitionState.CURRENT,
        manager=ManagerState.INACTIVE,
        server_liveness=LivenessState.UNREACHABLE,
        endpoint="http://127.0.0.1:8000",
        log_location="fake logs",
        recovery_action="remaining artifact: /tmp/powercontext.service; run `fake recovery`",
        manager_ownership=ManagerOwnershipState.OWNED,
    )
    controller = Mock()
    controller.uninstall.side_effect = ServiceError("disable failed", status=status)
    monkeypatch.setattr("powercontext.service.cli._controller", lambda: controller)

    result = CliRunner().invoke(service_app, ["uninstall"])

    assert result.exit_code == 1
    assert "uninstall failed: disable failed" in result.output
    assert "registration: installed" in result.output
    assert "remaining artifact" in result.output
    assert "fake recovery" in result.output


def test_service_launcher_hands_control_to_the_foreground_server_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_server = Mock()
    monkeypatch.setattr(
        service_probe,
        "probe_server",
        lambda _endpoint: ProbeResult(ProbeState.UNREACHABLE, "not listening"),
    )
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    data_dir = tmp_path / "data"
    exit_code = service_launcher.main(["--endpoint", "http://127.0.0.1:8000", "--data-dir", str(data_dir)])

    assert exit_code == 0
    run_server.assert_called_once()
    assert run_server.call_args.args[0].http.host == "127.0.0.1"
    assert run_server.call_args.args[0].http.port == 8000


@pytest.mark.skipif(os.name == "nt", reason="UDS listeners are supported on Unix platforms")
def test_service_launcher_rejects_uds_before_probing_or_starting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_UDS=/run/powercontext/core.sock\n", encoding="utf-8")
    environment.chmod(0o600)
    definition = _definition(tmp_path, env_file=load_protected_environment_file(environment).identity)
    probe = Mock()
    run_server = Mock()
    monkeypatch.setattr(service_probe, "probe_server", probe)
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    exit_code = service_launcher.main(definition.launcher_arguments()[3:])

    assert exit_code == 1
    assert "require a TCP Server listener" in caplog.text
    probe.assert_not_called()
    run_server.assert_not_called()


def test_service_launcher_pins_the_recorded_data_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text(f"{POWERCONTEXT_HOME_ENV}={tmp_path / 'other-data'}\n", encoding="utf-8")
    environment.chmod(0o600)
    _secure_windows_file(environment)
    recorded_data = tmp_path / "recorded-data"
    observed_data: list[Path] = []
    monkeypatch.setattr(
        service_probe,
        "probe_server",
        lambda _endpoint: ProbeResult(ProbeState.UNREACHABLE, "not listening"),
    )
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server",
        lambda _settings: observed_data.append(powercontext_data_dir()),
    )

    definition = _definition(
        tmp_path,
        data_dir=str(recorded_data),
        env_file=load_protected_environment_file(environment).identity,
    )
    exit_code = service_launcher.main(definition.launcher_arguments()[3:])

    assert exit_code == 0
    assert observed_data == [recorded_data]


def test_service_launcher_does_not_start_over_an_existing_powercontext_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_server = Mock()
    monkeypatch.setattr(
        service_probe,
        "probe_server",
        lambda endpoint: ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok"),
    )
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    exit_code = service_launcher.main(["--endpoint", "http://127.0.0.1:8000", "--data-dir", str(tmp_path / "data")])

    assert exit_code == 0
    run_server.assert_not_called()


def test_service_launcher_can_redirect_server_output_to_owned_log_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout_path = tmp_path / "logs" / "server.stdout.log"
    stderr_path = tmp_path / "logs" / "server.stderr.log"
    monkeypatch.setattr(
        service_probe,
        "probe_server",
        lambda _endpoint: ProbeResult(ProbeState.UNREACHABLE, "not listening"),
    )

    def run_server(_settings: object) -> None:
        print("server output")
        print("server error", file=sys.stderr)

    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    exit_code = service_launcher.main([
        "--endpoint",
        "http://127.0.0.1:8000",
        "--data-dir",
        str(tmp_path / "data"),
        "--stdout",
        str(stdout_path),
        "--stderr",
        str(stderr_path),
    ])

    assert exit_code == 0
    assert stdout_path.read_text(encoding="utf-8") == "server output\n"
    assert stderr_path.read_text(encoding="utf-8") == "server error\n"


@pytest.mark.parametrize("file_enabled", [True, False])
def test_service_launcher_uses_bounded_file_logging_for_redirected_output(tmp_path, monkeypatch, file_enabled) -> None:
    observed = []
    environment = tmp_path / "service.env"
    values = "POWERCONTEXT_SERVER_LOGGING_FORMAT=json\n" if file_enabled else "POWERCONTEXT_SERVER_LOGGING_FILE=false\n"
    environment.write_text(values, encoding="utf-8")
    environment.chmod(0o600)
    _secure_windows_file(environment)
    definition = _definition(
        tmp_path, data_dir=str(tmp_path), env_file=load_protected_environment_file(environment).identity
    )
    monkeypatch.setattr(
        service_probe, "probe_server", lambda _endpoint: ProbeResult(ProbeState.UNREACHABLE, "not listening")
    )
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server", lambda settings: observed.append(settings.logging)
    )
    assert (
        service_launcher.main([
            *definition.launcher_arguments()[3:],
            "--stdout",
            str(tmp_path / "logs" / "server.stdout.log"),
        ])
        == 0
    )
    assert observed[0].file == file_enabled
    assert observed[0].directory == tmp_path / "logs"


@pytest.mark.skipif(os.name == "nt", reason="launchd bootstrap retry state is POSIX-specific")
def test_launchd_launcher_stops_after_a_bounded_number_of_rapid_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_launcher, "main", lambda _arguments: 1)
    failure_state = tmp_path / "logs" / "launchd-retry-state.json"
    retry_token = tmp_path / "logs" / "launchd-retry.enabled"
    retry_token.parent.mkdir(parents=True)
    retry_token.write_text("enabled\n", encoding="utf-8")
    arguments = [
        "--retry-state",
        str(failure_state),
        "--retry-token",
        str(retry_token),
        "--retry-limit",
        "3",
        "--retry-window-seconds",
        "60",
        "--",
    ]

    assert [service_bootstrap.main(arguments) for _ in range(4)] == [1, 1, 0, 0]
    assert not retry_token.exists()


@pytest.mark.parametrize("adapter_kind", ["launchd", "systemd", "windows"])
def test_v2_artifacts_keep_writing_device_and_tolerate_shifted_or_omitted_device(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter_kind: str,
) -> None:
    environment = tmp_path / "powercontext.env"
    environment.write_text(
        f"{POWERCONTEXT_HOME_ENV}={tmp_path / 'data'}\nPOWERCONTEXT_SERVER_HTTP_PORT=8000\n",
        encoding="utf-8",
    )
    environment.chmod(0o600)
    _secure_windows_file(environment)

    identity = load_protected_environment_file(environment).identity
    if adapter_kind == "launchd":
        adapter: LaunchdUserAdapter | SystemdUserAdapter | WindowsTaskSchedulerAdapter = LaunchdUserAdapter(
            home=tmp_path, uid=501
        )
    elif adapter_kind == "systemd":
        adapter = SystemdUserAdapter(config_home=tmp_path)
    else:
        adapter = WindowsTaskSchedulerAdapter(
            config_home=tmp_path,
            user_account="DESKTOP\\user",
            user_sid="S-1-5-21-1",
        )
        if os.name != "nt":
            identity = replace(identity, owner_sid="S-1-5-21-1")

    encoding = "utf-16" if adapter_kind == "windows" else "utf-8"
    for expected_device in (environment.stat().st_dev + 99, None):
        candidate_identity = replace(identity, device=expected_device)
        candidate_definition = _definition(tmp_path, env_file=candidate_identity)
        rendered = adapter.render(candidate_definition)
        assert ("--env-file-device" in rendered.decode(encoding)) is (expected_device is not None)
        adapter.write(rendered)

        inspected = adapter.inspect()
        assert inspected.state is RegistrationState.INSTALLED
        assert inspected.definition == candidate_definition
        assert inspected.definition is not None and inspected.definition.env_file is not None
        assert inspected.definition.env_file.device == expected_device
        if adapter_kind != "windows" or os.name == "nt":
            assert (
                definition_state(
                    inspected.definition,
                    package_version=candidate_definition.package_version,
                    python_executable=candidate_definition.python_executable,
                )
                is DefinitionState.CURRENT
            )

    if adapter_kind == "windows" and os.name != "nt":
        return

    monkeypatch.setattr(adapter, "platform_support", lambda: (SupportState.SUPPORTED, "supported"))
    monkeypatch.setattr(adapter, "support", lambda: (SupportState.SUPPORTED, "supported"))
    monkeypatch.setattr(
        adapter,
        "loaded_registration",
        lambda: ManagerRegistration(ManagerOwnershipState.NOT_LOADED),
    )
    monkeypatch.setattr(adapter, "reload", lambda: None)
    monkeypatch.setattr(adapter, "enable", lambda: None)
    monkeypatch.setattr(adapter, "start", lambda *, reload_definition: None)
    controller = ServiceController(
        adapter,
        probe=lambda endpoint: ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok"),
        readiness_probe=lambda endpoint: ProbeResult(ProbeState.LIVE, f"{endpoint} status=ok"),
    )

    status = controller.install(env_file=environment)

    assert status.definition is DefinitionState.CURRENT
    updated = adapter.inspect()
    assert updated.state is RegistrationState.INSTALLED
    assert updated.content is not None and "--env-file-device" in updated.content.decode(encoding)
    assert updated.definition is not None and updated.definition.env_file is not None
    assert updated.definition.env_file.device == environment.stat().st_dev
