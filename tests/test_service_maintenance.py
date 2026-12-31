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

import errno
import json
import os
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from alembic import command
from sqlalchemy import create_engine
from typer.testing import CliRunner

import powercontext.service.cli as service_cli
from powercontext.builtin.persistence.migrations.deployment import deployment_runner, server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.server.configuration import server_settings_context
from powercontext.service.adapters.base import service_python_executable
from powercontext.service.adapters.systemd import SystemdUserAdapter
from powercontext.service.adapters.windows import WindowsTaskSchedulerAdapter
from powercontext.service.controller import ServiceController
from powercontext.service.model import (
    LivenessState,
    ManagerOwnershipState,
    ManagerRegistration,
    ManagerState,
    ProbeResult,
    ProbeState,
    RegistrationState,
    ServiceError,
)
from powercontext.service.probe import probe_readiness
from tests.test_service import FakeAdapter, _definition, _LivenessHandler, _manager_probe, _secure_windows_file, _serve

UPGRADE_VERSION = "1.6.5"


@pytest.fixture
def registered_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A shallow checkout can report a version older than the simulated registration.
    monkeypatch.setattr("powercontext.service.controller.version", lambda _: UPGRADE_VERSION)
    for name in tuple(os.environ):
        if name == "POWERCONTEXT_HOME" or name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name)
    database = tmp_path / "server.db"
    environment = tmp_path / "deployment.env"
    environment.write_text(
        f"POWERCONTEXT_HOME={tmp_path.as_posix()}\n"
        "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
        f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{database.as_posix()}\n",
        encoding="utf-8",
    )
    environment.chmod(0o600)
    _secure_windows_file(environment)
    controller, adapter = _installed(tmp_path)
    adapter.definition = replace(controller.preview_definition(environment), package_version="1.3.0")
    adapter.content = adapter.render(adapter.definition)
    adapter.loaded_definition = adapter.definition
    return controller, adapter, environment


@pytest.fixture
def managed_upgrade(registered_service, tmp_path, monkeypatch):
    controller, adapter, environment = registered_service
    database = tmp_path / "server.db"
    with server_settings_context(env_file=environment) as settings:
        runner = deployment_runner(settings)
    bundle = server_bundle()
    engine = create_engine(f"sqlite:///{database}")
    try:
        with engine.begin() as connection:
            config = bundle.config(connection)
            config.attributes["configuration"] = runner.configuration
            command.upgrade(config, "s1300")
            connection.exec_driver_sql("DROP TABLE pc_schema_revision")
    finally:
        engine.dispose()
    start = adapter.start

    def start_server(*, reload_definition: bool) -> None:
        start(reload_definition=reload_definition)
        with server_settings_context(env_file=environment) as settings:
            prepare_server_storage(settings)

    monkeypatch.setattr(adapter, "start", start_server)
    return controller, adapter, runner, environment


def test_managed_start_upgrades_in_place_after_stop(managed_upgrade):
    controller, adapter, runner, environment = managed_upgrade
    original = adapter.definition
    controller.stop()
    assert runner.plan().state == "migration_required"
    assert controller.start().ok
    assert runner.verify().state == "ready"
    assert adapter.definition == controller.preview_definition(environment)
    assert replace(adapter.definition, package_version="1.3.0") == original
    assert adapter.manager is ManagerState.ACTIVE
    assert not controller.maintenance_path.exists()
    assert not runner.database.with_name(runner.database.name + ".pc-migration-backups").exists()


def test_in_place_upgrade_binds_a_legacy_registration_to_its_native_identifier(registered_service):
    controller, adapter, _ = registered_service
    adapter.identifier = "powercontext.custom"
    controller.stop()
    original = adapter.definition
    assert original.service_identifier is None
    assert controller.maintenance_summary().target_definition.service_identifier == adapter.identifier
    assert controller.start().ok
    assert adapter.definition == replace(
        original, package_version=UPGRADE_VERSION, service_identifier=adapter.identifier
    )
    assert controller.start().ok


@pytest.mark.parametrize("running", [True, False])
def test_status_recommends_start_for_version_only_upgrade(registered_service, monkeypatch, running):
    controller, adapter, _ = registered_service
    if not running:
        controller.stop()
    before = adapter.definition
    adapter.events.clear()
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)
    result = CliRunner().invoke(service_cli.app, ["status", "--json"])
    assert result.exit_code == 1
    status = json.loads(result.stdout)
    assert status["definition"] == "stale"
    action = status["recovery_action"]
    assert "powercontext service start" in action and "service install" not in action
    assert ("powercontext service stop" in action) is running
    assert adapter.definition == before and not adapter.events


@pytest.mark.parametrize("change", ["downgrade", "interpreter", "configuration", "manager", "identifier"])
def test_status_does_not_offer_version_refresh_for_other_drift(registered_service, tmp_path, change):
    controller, adapter, environment = registered_service
    controller.stop()
    if change == "downgrade":
        adapter.definition = replace(adapter.definition, package_version="999.0")
    elif change == "identifier":
        adapter.definition = replace(adapter.definition, service_identifier="another.service")
        adapter.events.clear()
        with pytest.raises(ServiceError, match="service identifier"):
            controller.start()
        assert not adapter.events
    elif change == "interpreter":
        other = tmp_path / "another-python"
        other.touch()
        adapter.definition = replace(adapter.definition, python_executable=str(other))
    elif change == "configuration":
        environment.write_text(environment.read_text().replace("server.db", "another.db"))
    else:
        adapter.manager_registration_override = ManagerRegistration(ManagerOwnershipState.FOREIGN)
    adapter.content = adapter.render(adapter.definition)
    assert "service start" not in (controller.status().recovery_action or "")


@pytest.mark.parametrize("upgrade", [False, True])
def test_start_reuses_registered_observability_directory(registered_service, tmp_path, monkeypatch, upgrade):
    from powercontext.observability.connection import create_connection
    from powercontext.service import launcher
    from powercontext.service.startup_progress import ready_notification

    controller, adapter, environment = registered_service
    home = "POWERCONTEXT_OBSERVABILITY_HOME"
    for name in tuple(os.environ):
        if name.startswith("OTEL_"):
            monkeypatch.delenv(name)
    directory = tmp_path / "saved observability"
    monkeypatch.setenv(home, str(directory))
    monkeypatch.setattr("powercontext.observability.profile.find_spec", lambda _name: True)
    create_connection(
        directory,
        otlp_endpoint="http://127.0.0.1:4318",
        server_url="http://127.0.0.1:8000",
        token="",
        urls={},
        header_files={},
    )
    expected = controller.preview_definition(environment, observability=True)
    adapter.write(adapter.render(replace(expected, package_version="1.3.0") if upgrade else expected))
    adapter.loaded_definition = adapter.definition
    controller.stop()
    if upgrade:
        monkeypatch.setenv(home, str(tmp_path / "other"))
    else:
        monkeypatch.delenv(home)
    original = os.environ.get(home)
    start = adapter.start

    def run(_settings):
        notify = ready_notification()
        assert notify is not None
        ready = ProbeResult(ProbeState.LIVE, "ready", notify())
        monkeypatch.setattr(controller, "_readiness_probe", lambda _: ready)

    def launch(*, reload_definition):
        start(reload_definition=reload_definition)
        arguments = adapter.definition.launcher_arguments()
        assert launcher.main(arguments[arguments.index("-m") + 2 :]) == 0

    monkeypatch.setattr(adapter, "start", launch)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    monkeypatch.setattr("powercontext.service.probe.probe_server", lambda _: ProbeResult(ProbeState.UNREACHABLE, ""))
    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run)
    assert controller.start().ok
    assert controller.verify_running().ok
    assert adapter.definition == expected
    assert os.environ.get(home) == original


def test_status_recommends_start_for_interrupted_version_refresh(managed_upgrade, monkeypatch):
    controller, adapter, _, _ = managed_upgrade
    controller.stop()

    def interrupt():
        raise KeyboardInterrupt

    with monkeypatch.context() as fault:
        fault.setattr(adapter, "update_suspended", interrupt)
        with pytest.raises(KeyboardInterrupt):
            controller.start()
    assert "powercontext service start" in (controller.status().recovery_action or "")
    assert controller.start().ok


@pytest.mark.parametrize("phase", ["start_failed", "database_ready"])
def test_recovery_start_refreshes_only_the_version_before_launch(managed_upgrade, phase):
    controller, adapter, runner, environment = managed_upgrade
    controller.stop()
    controller._write_maintenance_record({"phase": phase})
    assert controller.start().ok
    assert adapter.loaded_definition == controller.preview_definition(environment)
    assert runner.verify().state == "ready"


@pytest.mark.parametrize(("phase", "operation"), [("stopping", "start"), ("stopping", "restart"), ("stopped", "start")])
def test_legacy_managed_stop_resumes_through_server_startup(managed_upgrade, monkeypatch, phase, operation):
    controller, adapter, runner, environment = managed_upgrade
    with monkeypatch.context() as old_package:
        old_package.setattr(controller, "_target", replace(controller._server_target(), package_version="1.4.0"))
        summary = controller.maintenance_summary()
        if phase == "stopped":
            with controller.maintenance(expected_fingerprint=summary.fingerprint):
                pass  # Previous CLI exited before completing the migration.
        else:
            controller._write_maintenance_record({"phase": phase, "summary": summary.as_dict()})
            if operation == "start":
                controller.stop()

    if operation == "restart":
        with pytest.raises(ServiceError, match="service stop"):
            controller.start()
        assert adapter.manager is ManagerState.ACTIVE
    else:
        assert "service start" in controller.status().recovery_action
    assert runner.plan().state == "migration_required"
    assert getattr(controller, operation)().ok
    assert runner.verify().state == "ready"
    assert adapter.loaded_definition == controller.preview_definition(environment)
    assert not controller.maintenance_path.exists()


@pytest.mark.parametrize("change", ["missing_summary", "fingerprint", "registration", "newer_target", "environment"])
def test_legacy_managed_stop_keeps_unverified_guard(managed_upgrade, change):
    controller, adapter, runner, environment = managed_upgrade
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint):
        pass
    if change == "missing_summary":
        controller._write_maintenance_record({"phase": "stopped"})
    elif change == "fingerprint":
        controller._write_maintenance_record({
            "phase": "stopped",
            "summary": {**summary.as_dict(), "fingerprint": "bad"},
        })
    elif change == "registration":
        adapter.content += b" "
    elif change == "environment":
        environment.write_text(environment.read_text().replace("server.db", "other.db"))
    else:
        newer = replace(summary, target_definition=replace(summary.target_definition, package_version="999.0"))
        controller._write_maintenance_record({"phase": "stopped", "summary": newer.as_dict()})

    guard = controller.maintenance_path.read_bytes()
    events = list(adapter.events)
    with pytest.raises(ServiceError):
        controller.start()
    assert controller.maintenance_path.read_bytes() == guard
    assert adapter.events == events
    assert runner.plan().state == "migration_required"


def test_failed_startup_migration_keeps_service_stopped_and_can_resume(managed_upgrade, monkeypatch):
    controller, adapter, runner, _environment = managed_upgrade
    controller.stop()
    from powercontext.builtin.persistence.migrations.domains import DomainRegistry

    original_invoke = DomainRegistry._invoke

    def interrupted(registry, step, operation, connection, configuration):
        original_invoke(registry, step, operation, connection, configuration)
        if step.id == "server_upgrade" and operation == "verify":
            raise MigrationError("injected_failure", "Interrupted domain verification")

    with monkeypatch.context() as fault:
        fault.setattr(DomainRegistry, "_invoke", interrupted)
        with pytest.raises(MigrationError, match="Interrupted domain verification"):
            controller.start()
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert controller.maintenance_path.exists()
    assert controller.start().ok
    assert runner.verify().state == "ready"
    assert adapter.manager is ManagerState.ACTIVE


def test_service_start_failure_retries_only_service(managed_upgrade, monkeypatch):
    controller, adapter, runner, _environment = managed_upgrade
    controller.stop()
    with monkeypatch.context() as fault:
        fault.setattr(controller, "_readiness_probe", lambda _: ProbeResult(ProbeState.CONFLICT, "startup failed"))
        with pytest.raises(ServiceError, match="failed readiness"):
            controller.start()
    assert runner.verify().state == "ready"
    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE
    before = runner.database.read_bytes()
    assert controller.start().ok
    assert runner.database.read_bytes() == before


def test_stopped_upgrade_rejects_configuration_drift(managed_upgrade, tmp_path):
    controller, adapter, runner, environment = managed_upgrade
    controller.stop()
    original = adapter.definition
    environment.write_text(environment.read_text().replace("server.db", "other.db"))
    with pytest.raises(ServiceError, match="configuration changed"):
        controller.start()
    assert adapter.definition == original
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert not (tmp_path / "other.db").exists()
    assert runner.plan().state == "migration_required"


def test_maintenance_rejects_a_different_environment_before_stopping_service(registered_service, tmp_path):
    controller, adapter, _ = registered_service
    different = tmp_path / "different.env"
    different.write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\n"
        f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{(tmp_path / 'other.db').as_posix()}\n",
        encoding="utf-8",
    )
    different.chmod(0o600)
    _secure_windows_file(different)
    with pytest.raises(ServiceError, match="environment file does not match"):
        controller.maintenance_summary(env_file=different)
    assert adapter.manager is ManagerState.ACTIVE
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()
    assert not (tmp_path / "other.db").exists()


def _installed(tmp_path: Path, *, running: bool = True, current: bool = False) -> tuple[ServiceController, FakeAdapter]:
    adapter = FakeAdapter(tmp_path)
    if current:
        adapter.definition = _definition(tmp_path, python_executable=service_python_executable())
    else:
        old_python = tmp_path / "old-python"
        old_python.touch()
        adapter.definition = _definition(tmp_path, python_executable=str(old_python), package_version="old")
    adapter.content = adapter.render(adapter.definition)
    adapter.loaded_definition = adapter.definition
    adapter.manager = ManagerState.ACTIVE if running else ManagerState.INACTIVE
    probe = _manager_probe(adapter)
    return ServiceController(adapter, probe=probe, readiness_probe=probe), adapter


@pytest.mark.parametrize(("operation", "running"), [("start", False), ("start", True), ("restart", True)])
def test_service_start_rejects_another_interpreter_even_at_the_same_version(tmp_path, monkeypatch, operation, running):
    controller, adapter = _installed(tmp_path, running=running)
    assert adapter.definition is not None
    adapter.definition = replace(adapter.definition, package_version=_definition(tmp_path).package_version)
    adapter.loaded_definition = adapter.definition
    adapter.content = adapter.render(adapter.definition)
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)
    result = CliRunner().invoke(service_cli.app, [operation])
    assert result.exit_code != 0
    assert "interpreter" in result.output and "powercontext service install" in result.output
    assert "completed" not in result.output
    assert not adapter.events and not controller.maintenance_path.exists()


@pytest.mark.parametrize("success", [False, True])
def test_concurrent_start_waits_for_same_job_and_never_relaunches_it(tmp_path, monkeypatch, success):
    _, adapter = _installed(tmp_path, running=False, current=True)
    entered, waiting, release = Event(), Event(), Event()
    probe = _manager_probe(adapter)

    def readiness(endpoint):
        entered.set()
        assert release.wait(5)
        return probe(endpoint) if success else ProbeResult(ProbeState.CONFLICT, "startup failed")

    owner = ServiceController(adapter, probe=probe, readiness_probe=readiness)
    waiter = ServiceController(adapter, probe=probe, readiness_probe=probe)
    # Force one full OS lock timeout without sleeping for the production ten seconds.
    retried = Event()
    mutation = waiter.mutation
    attempts = 0

    def short_lock(*, timeout=0.01):
        nonlocal attempts
        if timeout:
            attempts += 1
            if attempts > 1:
                retried.set()
        return mutation(timeout=timeout)

    monkeypatch.setattr(waiter, "mutation", short_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(owner.start)
        assert entered.wait(5)
        second = pool.submit(waiter.start, on_wait=waiting.set)
        try:
            assert waiting.wait(2) and retried.wait(2)
            assert not second.done()
        finally:
            release.set()
        for attempt in (first, second):
            if success:
                assert attempt.result(timeout=5).ok
            else:
                with pytest.raises(ServiceError):
                    attempt.result(timeout=5)
    assert adapter.events.count("start:False") == 1
    assert owner.maintenance_path.exists() == (not success)


@pytest.mark.parametrize(
    ("operation", "starting", "message"),
    [
        ("start", False, "another PowerContext service operation"),
        ("restart", True, "another PowerContext service operation"),
        ("start", True, "powercontext service status"),
    ],
)
def test_concurrent_operation_timeout_never_stops_or_replaces_the_owner(
    tmp_path, monkeypatch, operation, starting, message
):
    owner, adapter = _installed(tmp_path, current=True)
    if starting:
        owner._write_maintenance_record({"phase": "manual_stopped"})
    probe = _manager_probe(adapter)
    other = ServiceController(adapter, probe=probe, readiness_probe=probe)
    mutation = other.mutation
    monkeypatch.setattr(other, "mutation", lambda *, timeout=0.01: mutation(timeout=timeout))
    monkeypatch.setattr("powercontext.service.controller._START_GRACE_SECONDS", 0)
    with owner.mutation(), pytest.raises(ServiceError, match=message):
        getattr(other, operation)()
    assert not adapter.events and owner.maintenance_path.exists() == starting


@pytest.mark.parametrize("already_waiting", [False, True])
def test_start_finishes_an_interrupted_controller_without_dispatching_again(tmp_path, already_waiting):
    controller, adapter = _installed(tmp_path, current=True)
    controller._write_maintenance_record({"phase": "manual_stopped"})
    if already_waiting:
        waiting = Event()
        waiter = ServiceController(adapter, probe=_manager_probe(adapter), readiness_probe=_manager_probe(adapter))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with controller.mutation():
                result = pool.submit(waiter.start, on_wait=waiting.set)
                assert waiting.wait(5)
            # The first controller exited without removing its marker. The managed process is still live.
            assert result.result(timeout=5).ok
    else:
        assert controller.start().ok
    assert adapter.events == ["resume"]
    assert not controller.maintenance_path.exists()


@pytest.mark.parametrize("outcome", ["unready", "replaced", "login"])
def test_only_a_failed_guarded_start_is_cleaned_up_by_the_waiter(tmp_path, outcome):
    owner, adapter = _installed(tmp_path, current=True)
    if outcome != "login":
        owner._write_maintenance_record({"phase": "manual_stopped"})
    adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=123)

    def readiness(_endpoint):
        if outcome == "replaced":
            adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=456)
        return ProbeResult(ProbeState.CONFLICT, "readiness failed")

    waiter = ServiceController(adapter, probe=_manager_probe(adapter), readiness_probe=readiness)
    with pytest.raises(ServiceError, match=r"readiness|not ready"):
        waiter.start()
    assert adapter.events == (["suspend", "stop"] if outcome == "unready" else [])
    assert waiter.maintenance_path.exists() == (outcome != "login")


@pytest.mark.parametrize("outcome", ["ready", "closed_pipe", "exited", "unready"])
def test_start_waits_for_the_original_job_before_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    controller, adapter = _installed(tmp_path, current=True)
    controller.stop()
    clock = 0.0

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        if 181 <= clock < 182:
            status = controller.status()
            assert "db-migrate status" in (status.recovery_action or "")
        if outcome == "exited" and clock >= 210:
            adapter.manager = ManagerState.FAILED
        assert clock < 300, "the controller did not finish waiting"

    def probe(endpoint: str) -> ProbeResult:
        if clock < 210:
            return ProbeResult(ProbeState.UNREACHABLE, "no listener yet")
        return _manager_probe(adapter)(endpoint)

    def readiness(endpoint: str) -> ProbeResult:
        if outcome == "unready":
            return ProbeResult(ProbeState.CONFLICT, "readiness failed")
        return probe(endpoint)

    controller = ServiceController(
        adapter, probe=probe, readiness_probe=readiness, sleep=sleep, monotonic=lambda: clock
    )
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)
    adapter.events.clear()
    if outcome == "closed_pipe":
        notice = Mock(side_effect=BrokenPipeError)
        assert controller.start(on_wait=notice).ok
        notice.assert_called_once_with()
        assert clock >= 210 and "stop" not in adapter.events
        assert not controller.maintenance_path.exists()
        return
    result = CliRunner().invoke(service_cli.app, ["start"])
    assert result.output.count("powercontext server db-migrate status") == 1
    assert "For embedded seekDB, run it only after the engine stops" in result.output
    assert clock >= 210
    assert adapter.events.count("start:False") == 1
    if outcome == "ready":
        assert result.exit_code == 0
        assert "stop" not in adapter.events
        assert not controller.maintenance_path.exists()
    else:
        assert result.exit_code != 0
        assert adapter.suspended
        assert "stop" in adapter.events
        assert controller.maintenance_path.exists()


def test_service_lifecycle_commands_preserve_registration_and_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)
    runner = CliRunner()

    assert runner.invoke(service_cli.app, ["stop"]).exit_code == 0
    assert adapter.definition == definition
    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE
    assert runner.invoke(service_cli.app, ["start"]).exit_code == 0
    assert adapter.definition == definition
    assert not adapter.suspended
    assert adapter.manager is ManagerState.ACTIVE
    assert runner.invoke(service_cli.app, ["restart"]).exit_code == 0
    assert adapter.definition == definition
    assert adapter.manager is ManagerState.ACTIVE


@pytest.mark.parametrize("manager_loads_definition", [False, True])
def test_install_updates_a_manually_stopped_service_without_starting_the_removed_old_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager_loads_definition: bool
) -> None:
    controller, adapter = _installed(tmp_path)
    original = adapter.definition
    assert original is not None
    controller.stop()
    Path(original.python_executable).unlink()
    if not manager_loads_definition:
        # An unloaded manager, like launchd after bootout, reads the new
        # artifact only when the user explicitly starts the service.
        monkeypatch.setattr(adapter, "update_suspended", lambda: None)
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)
    runner = CliRunner()

    updated = runner.invoke(service_cli.app, ["install", "--start-on-login"])

    assert updated.exit_code == 0, updated.output
    assert "remains stopped" in updated.output
    assert "automatic activation suppressed" in updated.output
    assert "powercontext service start" in updated.output
    assert adapter.definition is not None
    assert adapter.definition.python_executable == service_python_executable()
    assert adapter.definition != original
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_stopped"
    assert "powercontext service start" in (controller.status().recovery_action or "")
    assert runner.invoke(service_cli.app, ["start"]).exit_code == 0
    assert adapter.manager is ManagerState.ACTIVE
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()


@pytest.mark.parametrize("error_type", [ServiceError, KeyboardInterrupt])
@pytest.mark.parametrize("recovery_operation", ["install", "start"])
def test_interrupted_manual_registration_update_remains_stopped_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException], recovery_operation: str
) -> None:
    controller, adapter = _installed(tmp_path)
    original = adapter.definition
    assert original is not None
    controller.stop()
    Path(original.python_executable).unlink()

    def fail_update() -> None:
        # A failed native replacement can retain the stopped old definition
        # after the artifact already contains the accepted new definition.
        adapter.loaded_definition = original
        raise error_type("interrupted native registration update")  # noqa: TRY003

    with monkeypatch.context() as injection:
        injection.setattr(adapter, "update_suspended", fail_update)
        with pytest.raises(error_type, match="interrupted native registration update"):
            controller.install()

    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_switching"
    if recovery_operation == "install":
        assert controller.install().manager is ManagerState.INACTIVE
        assert adapter.suspended
        assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_stopped"
    assert controller.start().ok
    assert adapter.definition is not None
    assert adapter.definition.python_executable == service_python_executable()
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()


def test_install_cannot_replace_a_service_with_an_unverified_migration(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    original = adapter.definition
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint):
        pass

    with pytest.raises(ServiceError, match="finish migration"):
        controller.install()

    assert adapter.definition == original
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "stopped"


@pytest.mark.parametrize("failed_stage", ["remove", "reload"])
def test_uninstall_retry_clears_the_stop_marker_and_permits_reinstallation(tmp_path: Path, failed_stage: str) -> None:
    controller, adapter = _installed(tmp_path)
    controller.stop()
    stopped_marker = controller.maintenance_path.read_bytes()
    setattr(adapter, f"fail_{failed_stage}", True)

    with pytest.raises(ServiceError, match=f"uninstall failed during {failed_stage}"):
        controller.uninstall()

    expected = RegistrationState.INSTALLED if failed_stage == "remove" else RegistrationState.NOT_INSTALLED
    assert adapter.inspect().state is expected
    assert controller.maintenance_path.read_bytes() == stopped_marker
    setattr(adapter, f"fail_{failed_stage}", False)

    assert controller.uninstall().registration is RegistrationState.NOT_INSTALLED
    assert not controller.maintenance_path.exists()
    reinstalled = controller.install()
    assert reinstalled.registration is RegistrationState.INSTALLED
    assert reinstalled.manager is ManagerState.ACTIVE
    assert reinstalled.server_liveness is LivenessState.LIVE


@pytest.mark.parametrize("ownership", [ManagerOwnershipState.FOREIGN, ManagerOwnershipState.UNKNOWN])
def test_uninstall_retry_preserves_the_stop_marker_when_manager_ownership_cannot_be_verified(
    tmp_path: Path, ownership: ManagerOwnershipState
) -> None:
    controller, adapter = _installed(tmp_path)
    controller.stop()
    adapter.fail_reload = True
    with pytest.raises(ServiceError, match="uninstall failed during reload"):
        controller.uninstall()
    marker = controller.maintenance_path.read_bytes()
    adapter.fail_reload = False
    manager_registration = ManagerRegistration(ownership, detail="manager ownership cannot be verified")
    adapter.manager_registration_override = manager_registration

    with pytest.raises(ServiceError, match="manager ownership cannot be verified"):
        controller.uninstall()

    assert adapter.inspect().state is RegistrationState.NOT_INSTALLED
    assert adapter.loaded_registration() == manager_registration
    assert controller.maintenance_path.read_bytes() == marker


def test_successful_maintenance_switches_to_confirmed_executable_and_preserves_configuration(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    original = adapter.definition
    assert original is not None
    summary = controller.maintenance_summary()
    assert summary.as_dict()["fingerprint"] == summary.fingerprint
    assert summary.target_definition.python_executable == service_python_executable()

    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        assert adapter.suspended
        assert adapter.manager is ManagerState.INACTIVE
        assert adapter.definition == original
        assert not session.completed
        completed = session.complete()

    assert completed.ok
    assert adapter.definition == summary.target_definition
    assert adapter.definition is not None
    assert adapter.definition.data_dir == original.data_dir
    assert adapter.definition.env_file == original.env_file
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()


def test_failed_migration_keeps_service_stopped_and_retry_preserves_original_running_state(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    summary = controller.maintenance_summary()
    original = adapter.definition

    with (
        pytest.raises(RuntimeError, match="migration failed"),
        controller.maintenance(expected_fingerprint=summary.fingerprint),
    ):
        raise RuntimeError("migration failed")  # noqa: TRY003

    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.definition == original
    with pytest.raises(ServiceError, match="not been verified"):
        controller.start()
    assert controller.maintenance_summary().fingerprint == summary.fingerprint
    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        session.complete()
    assert adapter.manager is ManagerState.ACTIVE


def test_maintenance_retains_an_originally_stopped_service_without_automatic_start(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path, running=False)
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        session.complete()

    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert adapter.definition == summary.target_definition
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "database_ready"
    assert not any(event.startswith("start:") for event in adapter.events)
    assert controller.start().ok


def test_changed_service_plan_is_rejected_before_stopping_the_service(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    summary = controller.maintenance_summary()
    assert adapter.definition is not None
    adapter.definition = replace(adapter.definition, endpoint="http://127.0.0.1:9000")
    adapter.loaded_definition = adapter.definition

    with pytest.raises(ServiceError, match="changed"), controller.maintenance(expected_fingerprint=summary.fingerprint):
        pytest.fail("a changed service plan must not enter maintenance")
    assert not adapter.suspended
    assert adapter.manager is ManagerState.ACTIVE
    assert not controller.maintenance_path.exists()


def test_service_completion_requires_the_still_locked_maintenance_session(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    original = adapter.definition
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        pass

    with pytest.raises(ServiceError, match="active, uncompleted"):
        session.complete()
    assert adapter.definition == original
    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE


@pytest.mark.parametrize("operation", ["stop", "start", "restart", "maintenance_summary"])
def test_foreign_native_registration_is_not_mutated(tmp_path: Path, operation: str) -> None:
    controller, adapter = _installed(tmp_path)
    adapter.manager_registration_override = ManagerRegistration(ManagerOwnershipState.FOREIGN, detail="foreign task")

    with pytest.raises(ServiceError, match="foreign task"):
        getattr(controller, operation)()
    assert adapter.events == []
    assert not controller.maintenance_path.exists()


def test_startup_readiness_failure_is_separate_from_database_ready_and_keeps_service_stopped(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    controller = ServiceController(
        adapter,
        probe=_manager_probe(adapter),
        readiness_probe=lambda _: ProbeResult(ProbeState.CONFLICT, "schema is not ready"),
    )
    summary = controller.maintenance_summary()
    with (
        controller.maintenance(expected_fingerprint=summary.fingerprint) as session,
        pytest.raises(ServiceError, match="failed readiness"),
    ):
        session.complete()
    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.definition == summary.target_definition
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "start_failed"


def test_start_rejects_an_external_listener_after_the_managed_launcher_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, adapter = _installed(tmp_path, running=False)
    adapter.definition = _definition(tmp_path, python_executable=service_python_executable())
    adapter.content = adapter.render(adapter.definition)
    adapter.loaded_definition = adapter.definition
    external_listener = False

    def probe(endpoint: str) -> ProbeResult:
        state = ProbeState.LIVE if external_listener else ProbeState.UNREACHABLE
        return ProbeResult(state, endpoint)

    def start(*, reload_definition: bool) -> None:
        nonlocal external_listener
        # The launcher exits successfully when a foreground PC wins the port.
        # systemd and Task Scheduler still retain the owned job definition.
        external_listener = True
        adapter.manager = ManagerState.INACTIVE
        adapter.loaded_definition = adapter.definition

    monkeypatch.setattr(adapter, "start", start)
    clock = 0.0

    def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    controller = ServiceController(
        adapter,
        probe=probe,
        readiness_probe=probe,
        sleep=sleep,
        monotonic=lambda: clock,
    )
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)

    result = CliRunner().invoke(service_cli.app, ["start"])

    assert result.exit_code != 0
    assert "start completed" not in result.output
    assert "not running" in result.output
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert controller.maintenance_path.exists()
    assert external_listener


def test_start_stops_the_service_when_restoring_automatic_activation_protection_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, adapter = _installed(tmp_path, current=True)
    controller.stop()

    def fail_suspend(_marker: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(adapter, "suspend", fail_suspend)
    controller = ServiceController(
        adapter,
        probe=_manager_probe(adapter),
        readiness_probe=lambda _: ProbeResult(ProbeState.CONFLICT, "schema is not ready"),
    )
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)

    result = CliRunner().invoke(service_cli.app, ["start"])

    assert result.exit_code != 0
    assert "failed readiness" in result.output
    assert "automatic activation suppression could not be confirmed" in result.output
    assert "No space left on device" in result.output
    assert "start completed" not in result.output
    assert adapter.manager is ManagerState.INACTIVE
    assert not adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_stopped"


def test_interrupted_start_reports_both_cleanup_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller, adapter = _installed(tmp_path, current=True)
    controller.stop()
    interruption = KeyboardInterrupt()

    def fail_suspend(_marker: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    def readiness(_endpoint: str) -> ProbeResult:
        raise interruption

    monkeypatch.setattr(adapter, "suspend", fail_suspend)
    adapter.fail_stop = True
    controller = ServiceController(adapter, probe=_manager_probe(adapter), readiness_probe=readiness)
    monkeypatch.setattr(service_cli, "ServiceController", lambda: controller)

    result = CliRunner().invoke(service_cli.app, ["start"])

    assert result.exit_code == 130
    assert "automatic activation suppression could not be confirmed" in result.output
    assert "stopping the managed service could not be confirmed" in result.output
    assert "stop failed" in result.output
    assert "start completed" not in result.output
    assert adapter.manager is ManagerState.ACTIVE
    assert not adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_stopped"


def test_maintenance_startup_preserves_the_failure_when_its_recovery_record_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, adapter = _installed(tmp_path)
    interruption = KeyboardInterrupt()

    replace_file = os.replace

    def fail_record_commit(source: Path, destination: Path) -> None:
        if destination == controller.maintenance_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        replace_file(source, destination)

    def readiness(_endpoint: str) -> ProbeResult:
        monkeypatch.setattr(os, "replace", fail_record_commit)
        raise interruption

    controller = ServiceController(adapter, probe=_manager_probe(adapter), readiness_probe=readiness)
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        with pytest.raises(KeyboardInterrupt) as caught:
            session.complete()
        assert caught.value is interruption
        assert "could not record the failed startup" in "\n".join(interruption.__notes__)
        assert not session.completed

    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "database_ready"


@pytest.mark.parametrize("startup_check", ["liveness", "readiness"])
def test_cancelled_maintenance_startup_stays_stopped_until_explicit_recovery(
    tmp_path: Path, startup_check: str
) -> None:
    _, adapter = _installed(tmp_path)
    manager_probe = _manager_probe(adapter)
    interrupt_pending = False

    def probe(endpoint: str) -> ProbeResult:
        nonlocal interrupt_pending
        result = manager_probe(endpoint)
        if startup_check == "liveness" and interrupt_pending and result.state is ProbeState.LIVE:
            interrupt_pending = False
            raise KeyboardInterrupt
        return result

    def readiness_probe(endpoint: str) -> ProbeResult:
        nonlocal interrupt_pending
        if startup_check == "readiness" and interrupt_pending:
            interrupt_pending = False
            raise KeyboardInterrupt
        return manager_probe(endpoint)

    controller = ServiceController(adapter, probe=probe, readiness_probe=readiness_probe)
    summary = controller.maintenance_summary()
    with controller.maintenance(expected_fingerprint=summary.fingerprint) as session:
        # Only the new service's startup check is interrupted, after migration
        # has stopped the old service and the caller has verified the database.
        interrupt_pending = True
        with pytest.raises(KeyboardInterrupt):
            session.complete()
        assert not session.completed

    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert adapter.definition == summary.target_definition
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "start_failed"
    assert controller.start().ok
    assert adapter.definition == summary.target_definition
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()


def test_cancelled_public_start_restores_stopped_service_and_allows_explicit_retry(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path, current=True)
    controller.stop()
    original = adapter.definition
    manager_probe = _manager_probe(adapter)
    interrupt_pending = True

    def readiness_probe(endpoint: str) -> ProbeResult:
        nonlocal interrupt_pending
        if interrupt_pending:
            interrupt_pending = False
            raise KeyboardInterrupt
        return manager_probe(endpoint)

    controller = ServiceController(adapter, probe=manager_probe, readiness_probe=readiness_probe)
    with pytest.raises(KeyboardInterrupt):
        controller.start()

    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended
    assert adapter.definition == original
    assert json.loads(controller.maintenance_path.read_text())["phase"] == "manual_stopped"
    recovered = controller.start()
    assert recovered.manager is ManagerState.ACTIVE
    assert recovered.server_liveness is LivenessState.LIVE
    assert adapter.definition == original
    assert not adapter.suspended
    assert not controller.maintenance_path.exists()


@pytest.mark.skipif(os.name == "nt", reason="requires creating a symlink without elevation")
def test_foreign_maintenance_record_is_not_overwritten(tmp_path: Path) -> None:
    controller, adapter = _installed(tmp_path)
    external = tmp_path / "external.json"
    external.write_text('{"phase":"manual_stopped"}')
    controller.maintenance_path.symlink_to(external)

    with pytest.raises(ServiceError, match="regular file"):
        controller.stop()
    assert adapter.events == []
    assert external.read_text() == '{"phase":"manual_stopped"}'


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [("ready", 200, ProbeState.LIVE), ("degraded", 200, ProbeState.LIVE), ("not_ready", 503, ProbeState.UNREACHABLE)],
)
def test_service_readiness_uses_business_readiness_beyond_liveness(
    status: str, code: int, expected: ProbeState
) -> None:
    class Handler(_LivenessHandler):
        def do_GET(self) -> None:
            if self.path == "/health/live":
                super().do_GET()
                return
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-PowerContext-Request-ID", "0123456789abcdef")
            if status == "ready":
                self.send_header("X-PowerContext-Service-Instance", "abcdef0123456789")
            self.end_headers()
            self.wfile.write(json.dumps({"status": status, "checks": {"application": status}}).encode())

    server, thread, endpoint = _serve(Handler)
    try:
        result = probe_readiness(endpoint)
        assert result.state is expected
        if code == 200:
            assert result.instance == ("abcdef0123456789" if status == "ready" else "")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_windows_definition_switch_registers_a_disabled_task_without_changing_login_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = WindowsTaskSchedulerAdapter(
        config_home=tmp_path,
        identifier="PowerContext Maintenance Test",
        user_account="test\\alice",
        user_sid="S-1-5-21-1",
    )
    definition = _definition(tmp_path)
    adapter.write(adapter.render(definition))
    monkeypatch.setattr(
        adapter, "loaded_registration", lambda: ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition)
    )
    registered: list[bytes] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "/XML" in arguments:
            registered.append(Path(arguments[arguments.index("/XML") + 1]).read_bytes())
        return subprocess.CompletedProcess(["schtasks.exe", *arguments], 0, "", "")

    monkeypatch.setattr(adapter, "_run", run)
    adapter.update_suspended()

    assert registered
    loaded = ET.fromstring(registered[-1])  # noqa: S314
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    enabled = loaded.find(f"{namespace}Settings/{namespace}Enabled")
    assert enabled is not None and enabled.text == "false"
    assert loaded.find(f"{namespace}Triggers/{namespace}LogonTrigger") is not None
    assert adapter.inspect().definition == definition


def test_systemd_maintenance_guard_uses_a_negated_absolute_path_and_preserves_the_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = SystemdUserAdapter(config_home=tmp_path / "config with $ and %")
    definition = _definition(tmp_path)
    unit = adapter.render(definition)
    adapter.write(unit)
    marker = adapter.lock_path.with_name(f"{adapter.lock_path.name}.maintenance.json")
    marker.write_text('{"phase":"stopped"}')
    monkeypatch.setattr(
        adapter, "loaded_registration", lambda: ManagerRegistration(ManagerOwnershipState.OWNED, definition=definition)
    )
    monkeypatch.setattr(adapter, "reload", lambda: None)

    adapter.suspend(marker)

    dropin = adapter.artifact_path.with_name(f"{adapter.identifier}.d") / "90-powercontext-maintenance.conf"
    assert f"ConditionPathExists=!{str(marker).replace('%', '%%')}\n" in dropin.read_text()
    assert adapter.artifact_path.read_bytes() == unit


@pytest.mark.parametrize("after_reload", [False, True])
def test_interrupted_definition_switch_can_resume_with_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after_reload: bool,
) -> None:
    controller, adapter = _installed(tmp_path)
    summary = controller.maintenance_summary()
    reload = adapter.update_suspended

    def fail():
        assert json.loads(controller.maintenance_path.read_text())["phase"] == "switching"
        if after_reload:
            reload()
        raise OSError("interrupted reload")  # noqa: TRY003

    with (
        controller.maintenance(expected_fingerprint=summary.fingerprint) as session,
        monkeypatch.context() as injection,
    ):
        injection.setattr(adapter, "update_suspended", fail)
        with pytest.raises(OSError, match="interrupted reload"):
            session.complete()
    assert adapter.suspended
    assert adapter.manager is ManagerState.INACTIVE
    assert controller.start().ok
    assert adapter.definition == summary.target_definition
    assert not controller.maintenance_path.exists()


def test_stop_waits_for_transient_connection_conflict(tmp_path: Path) -> None:
    _, adapter = _installed(tmp_path)
    outcomes = iter([
        ProbeResult(ProbeState.LIVE, "owned server"),
        ProbeResult(ProbeState.CONFLICT, "connection reset during shutdown"),
        ProbeResult(ProbeState.UNREACHABLE, "stopped"),
    ])
    controller = ServiceController(
        adapter,
        probe=lambda _: next(outcomes, ProbeResult(ProbeState.UNREACHABLE, "stopped")),
        sleep=lambda _: None,
    )
    controller.stop()
    assert adapter.manager is ManagerState.INACTIVE
    assert adapter.suspended


def test_stop_rejects_a_persistent_listener_after_wait_budget(tmp_path: Path) -> None:
    _, adapter = _installed(tmp_path)
    elapsed = iter([0.0, 0.1, 31.0])
    controller = ServiceController(
        adapter,
        probe=lambda _: ProbeResult(
            ProbeState.LIVE if adapter.manager is ManagerState.ACTIVE else ProbeState.CONFLICT, "listener remains"
        ),
        sleep=lambda _: None,
        monotonic=lambda: next(elapsed),
    )
    with pytest.raises(ServiceError, match=r"cannot prove.*stopped"):
        controller.stop()
    assert adapter.suspended
    assert controller.maintenance_path.exists()


@pytest.mark.parametrize("manual_update", [False, True], ids=["migration", "manual-update"])
@pytest.mark.parametrize("changed_registration", ["artifact", "loaded"])
def test_pending_switch_refuses_a_replaced_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual_update: bool, changed_registration: str
) -> None:
    controller, adapter = _installed(tmp_path)
    summary = controller.maintenance_summary()

    def fail():
        raise OSError("reload failed")  # noqa: TRY003

    with monkeypatch.context() as injection:
        injection.setattr(adapter, "update_suspended", fail)
        if manual_update:
            controller.stop()
            with pytest.raises(OSError):
                controller.install()
        else:
            with controller.maintenance(expected_fingerprint=summary.fingerprint) as session, pytest.raises(OSError):
                session.complete()
    assert adapter.definition is not None
    replacement = replace(adapter.definition, endpoint="http://127.0.0.1:9010")
    if changed_registration == "artifact":
        adapter.write(adapter.render(replacement))
    else:
        adapter.loaded_definition = replacement
    events = list(adapter.events)
    with pytest.raises(ServiceError, match="changed outside"):
        controller.start()
    assert adapter.events == events
    assert adapter.suspended
