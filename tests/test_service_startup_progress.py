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

"""Local observations are bound to one managed startup, never used as migration evidence."""

import asyncio
import json
import multiprocessing
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from powercontext.server.configuration import server_settings_context
from powercontext.service import cli, launcher
from powercontext.service.adapters import native_service_adapter
from powercontext.service.adapters.systemd import SystemdUserAdapter
from powercontext.service.controller import ServiceController
from powercontext.service.environment import write_protected_file
from powercontext.service.model import ManagerState, ProbeResult, ProbeState, ServiceDefinition, ServiceError
from powercontext.service.startup_progress import StartupProgress, managed_startup, ready_notification, report_startup
from tests.test_service import FakeAdapter, _definition, _manager_probe
from tests.test_service_maintenance import _installed


def _child(arguments, channel, succeed):
    # The real launcher runs in a new process. Replace the OS manager and
    # listener only, so each reported stage can be observed deterministically.
    def run(_settings):
        channel.send("checking")
        channel.recv()
        asyncio.run(asyncio.to_thread(report_startup, "committed", revision="v1_6_4"))
        report_startup("applying", applying="000")
        channel.send("applying")
        channel.recv()
        if succeed:
            notify = ready_notification()
            assert notify is not None
            channel.send(notify())
            channel.recv()
            return
        report_startup("failed", error_code="migration_lock_lost")
        raise RuntimeError("sensitive failure details")  # noqa: TRY003

    with (
        patch("powercontext.service.probe.probe_server", return_value=ProbeResult(ProbeState.UNREACHABLE, "")),
        patch("powercontext.server.cli._run_configured_server", run),
    ):
        assert launcher.main(arguments) == (0 if succeed else 1)


@pytest.mark.parametrize("custom", [False, True], ids=["default-failure", "custom-ready"])
def test_real_launcher_reports_progress_across_processes(tmp_path, monkeypatch, custom):
    # The manager may launch with a different user configuration directory.
    home_vars = ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_CONFIG_HOME")
    for key in home_vars:
        monkeypatch.setenv(key, str(tmp_path / "controller"))
    monkeypatch.delenv("POWERCONTEXT_HOME", raising=False)
    adapter = native_service_adapter()
    if custom:
        adapter = SystemdUserAdapter(config_home=tmp_path, identifier="powercontext-other.service")
    definition = replace(ServiceController(adapter).preview_definition(), data_dir=str(tmp_path / "data"))
    arguments = ServiceDefinition.from_dict(definition.as_dict()).launcher_arguments()
    output = []
    observer = StartupProgress.observe(adapter, definition, launch=True, emit=output.append)
    assert observer is not None
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe()
    for key in home_vars:
        monkeypatch.setenv(key, str(tmp_path / "launcher"))
    child = context.Process(target=_child, args=(arguments[arguments.index("-m") + 2 :], sender, custom))
    child.start()
    sender.close()
    try:
        assert receiver.poll(30) and receiver.recv() == "checking"
        assert observer.poll() == "checking" and observer.event.pid == child.pid
        receiver.send(None)
        assert receiver.poll(30) and receiver.recv() == "applying"
        assert observer.poll() == "applying"
        assert "committed=v1_6_4" in output[-1] and "applying=000" in output[-1]
        repeat = StartupProgress.observe(adapter, definition, launch=False, emit=output.append)
        assert repeat is not None and repeat.poll() == "applying"
        assert repeat.event.attempt == observer.event.attempt
        receiver.send(None)
        if custom:
            assert receiver.poll(30)
            instance = receiver.recv()
            # A second registration in the same data directory cannot claim or replace this attempt.
            default = StartupProgress.observe(
                native_service_adapter(), replace(definition, service_identifier=None), launch=True, emit=None
            )
            assert default is not None and not default.owns_listener(instance, None)
            assert observer.owns_listener(instance, child.pid)
            receiver.send(None)
        child.join(30)
        assert child.exitcode == 0
        if not custom:
            assert observer.poll() == "failed"
            assert "migration_lock_lost" in output[-1] and "db-migrate status" in output[-1]
            assert "applying=" not in output[-1] and observer.event.applying is None
        assert "sensitive" not in str(output) + observer.path.read_text()
        new = StartupProgress.observe(adapter, definition, launch=True, emit=output.append)
        assert new is not None and new.event.attempt != observer.event.attempt
        assert new.poll() is None
    finally:
        receiver.close()
        if child.is_alive():
            child.terminate()
            child.join(5)


@pytest.mark.parametrize("exit_code", [0, 3])
def test_launcher_only_reports_abnormal_exit_as_failure(tmp_path, monkeypatch, exit_code):
    definition, adapter = _definition(tmp_path), FakeAdapter(tmp_path)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    observer = StartupProgress.observe(adapter, definition, launch=True, emit=None)
    assert observer is not None
    with (
        pytest.raises(SystemExit),
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        raise SystemExit(exit_code)
    assert observer.poll() == ("failed" if exit_code else "checking")


@pytest.mark.parametrize("change", ["target", "service", "attempt", "pid", "expired", "missing", "invalid"])
def test_mismatched_or_unavailable_observations_cannot_advance_startup(tmp_path, change, monkeypatch):
    definition, adapter = _definition(tmp_path), FakeAdapter(tmp_path)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    output = []
    observer = StartupProgress.observe(adapter, definition, launch=True, emit=output.append)
    assert observer is not None
    with (
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        assert observer.poll() == "checking"
        progress = json.loads(observer.path.read_text())
        progress.update(phase="committed", revision="v1_6_4")
        if change == "missing":
            observer.path.unlink()
        elif change == "invalid":
            write_protected_file(observer.path, b"broken")
        else:
            if change == "expired":
                # Advance the observer's clock without making the record go backwards.
                monkeypatch.setattr(time, "time", lambda: progress["updated"] + 600)
            elif change == "pid":
                progress["pid"] += 1
                monkeypatch.setattr("powercontext.service.startup_progress.native_process_exited", lambda _: False)
            else:
                # Change one hex digit so the record still passes format validation.
                original = progress[change]
                progress[change] = original[:-1] + ("1" if original.endswith("0") else "0")
            write_protected_file(observer.path, json.dumps(progress).encode())
        assert observer.poll() is None
        assert "unknown" in output[-1] and "Last confirmed" in output[-1]
        assert "v1_6_4" not in str(output)
        assert observer.poll() is None and len(output) == 2
        report_startup("verified")


@pytest.mark.parametrize(
    ("phase", "code", "hint"),
    [
        ("waiting_for_lock", "maintenance_busy", "readiness"),
        ("applying", "storage_connection_unavailable", "SQL may still be running"),
        ("checking", "storage_connection_unavailable", "db-migrate status"),
    ],
)
def test_managed_startup_failure_guidance(tmp_path, monkeypatch, phase, code, hint):
    definition, adapter = _definition(tmp_path), FakeAdapter(tmp_path)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    output = []
    observer = StartupProgress.observe(adapter, definition, launch=True, emit=output.append)
    assert observer is not None
    with (
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        report_startup(phase)
        report_startup("failed", error_code=code)
    assert observer.poll() == "failed"
    assert code in output[-1] and hint in output[-1]
    if phase == "applying":
        assert "db-migrate status" in output[-1]
    if phase == "checking":
        assert "SQL may still be running" not in output[-1]


@pytest.mark.parametrize("outcome", ["failed", "replacement", "unreachable"])
def test_cli_displays_main_process_progress_and_still_checks_readiness(tmp_path, monkeypatch, outcome):
    _, adapter = _installed(tmp_path, running=False, current=True)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    definition = adapter.definition
    assert definition is not None
    start = adapter.start
    clock = 0

    def launch(*, reload_definition):
        start(reload_definition=reload_definition)
        with (
            server_settings_context(data_dir=Path(definition.data_dir)) as settings,
            managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
        ):
            report_startup("waiting_for_lock")
            report_startup("committed", revision="000")
            if outcome == "unreachable":
                report_startup("ready")
            else:
                report_startup("failed", error_code="migration_lock_lost")
                if outcome == "failed":
                    adapter.manager = ManagerState.FAILED

    def sleep(delay):
        nonlocal clock
        clock += delay
        assert clock < 100

    monkeypatch.setattr(adapter, "start", launch)

    replacement = None

    def probe(endpoint):
        nonlocal replacement
        # A manager restart gets a fresh attempt and PID. A real ready
        # response includes an instance token, even after a replacement.
        if outcome == "replacement" and clock >= 85:
            if replacement is None:
                pid = os.getpid() + 1
                monkeypatch.setattr("powercontext.service.startup_progress.native_process_exited", lambda p: p != pid)
                with (
                    patch("os.getpid", return_value=pid),
                    server_settings_context(data_dir=Path(definition.data_dir)) as settings,
                    managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
                ):
                    notify = ready_notification()
                    assert notify is not None
                    replacement = notify()
                adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=pid)
            return ProbeResult(ProbeState.LIVE, endpoint, replacement)
        return ProbeResult(ProbeState.UNREACHABLE, "starting")

    controller = ServiceController(
        adapter,
        probe=probe,
        readiness_probe=probe,
        sleep=sleep,
        monotonic=lambda: clock,
    )
    monkeypatch.setattr(cli, "ServiceController", lambda: controller)
    result = CliRunner().invoke(cli.app, ["start"])
    assert "committed=000" in result.output
    assert result.stderr.count("No automatic backup or restore") == 1
    assert "backup" not in result.stdout
    if outcome == "unreachable":
        # A readiness snapshot cannot substitute for a live endpoint.
        assert "phase=ready" in result.output
        assert "stop" in adapter.events and result.exit_code == 1
        assert clock >= 60
    else:
        assert "migration_lock_lost" in result.output and "manager logs" in result.output
        if outcome == "failed":
            assert result.exit_code == 1 and clock == 0
        else:
            assert "stop" not in adapter.events and result.exit_code == 0
            assert clock >= 85


@pytest.mark.parametrize("outcome", ["ready", "exited", "cancelled"])
def test_start_keeps_observing_the_original_job_when_manager_state_is_unknown(tmp_path, monkeypatch, outcome):
    _, adapter = _installed(tmp_path, running=False, current=True)
    clock = 0.0

    def sleep(delay):
        nonlocal clock
        clock += delay
        assert clock < 210, "the controller did not recheck the manager"
        if clock < 190:
            # The manager is unreachable for longer than the install grace period.
            adapter.manager = ManagerState.UNKNOWN
        elif outcome == "cancelled":
            raise KeyboardInterrupt
        else:
            adapter.manager = ManagerState.ACTIVE if outcome == "ready" else ManagerState.INACTIVE

    def probe(endpoint):
        state = ProbeState.LIVE if clock >= 195 and outcome == "ready" else ProbeState.UNREACHABLE
        return ProbeResult(state, endpoint)

    controller = ServiceController(adapter, probe=probe, readiness_probe=probe, sleep=sleep, monotonic=lambda: clock)
    monkeypatch.setattr(cli, "ServiceController", lambda: controller)
    result = CliRunner().invoke(cli.app, ["start"])

    assert 190 <= clock < 210
    assert result.output.count("manager logs") == 1
    assert "still running" not in result.output
    assert adapter.events.count("start:False") == 1
    if outcome == "ready":
        assert result.exit_code == 0
        assert "stop" not in adapter.events and not controller.maintenance_path.exists()
    else:
        assert result.exit_code != 0
        assert "stop" in adapter.events and adapter.suspended and controller.maintenance_path.exists()


def test_target_distinguishes_oceanbase_host_overrides_but_excludes_passwords():
    from pydantic import SecretStr

    from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
    from powercontext.service.startup_progress import _target

    def target(host, password):
        url = f"mysql+aoceanbase://alice:{password}@proxy:2881/powercontext?charset=utf8mb4&host={host}"
        return _target(OceanBaseConfig(url=SecretStr(url)))

    assert target("a", "first") == target("a", "second")
    assert target("a", "first") != target("b", "first")


@pytest.mark.parametrize("changes", [True, False])
def test_status_json_reports_committed_progress_and_warns_only_for_changes(tmp_path, monkeypatch, changes):
    controller, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    monkeypatch.setattr(cli, "ServiceController", lambda: controller)
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    messages = []
    progress = StartupProgress.observe(adapter, definition, launch=True, emit=messages.append)
    assert progress is not None

    def status():
        result = CliRunner().invoke(cli.app, ["status", "--json"])
        assert result.exit_code == 0, result.stdout
        assert not result.stderr and str(tmp_path) not in result.stdout
        return json.loads(result.stdout)["startup"]

    with (
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        if changes:
            report_startup("waiting_for_lock")
            report_startup("applying", revision="v1_6_4", applying="000")
            snapshot = status()
            assert snapshot["phase"] == "applying"
            assert snapshot["committed_revision"] == "v1_6_4" and snapshot["applying"] == "000"
            assert snapshot["pid"] == os.getpid() and snapshot["attempt"] == progress.event.attempt[:8]
            assert snapshot["updated"] > 0
            assert progress.poll() == "applying"
            report_startup("committed", revision="000")
        report_startup("verified", revision="000")
        assert progress.poll() == "verified"
        verified = status()
        assert verified["phase"] == "verified" and verified["committed_revision"] == "000"
        assert verified["applying"] is None
        assert sum("No automatic backup" in text for text in messages) == int(changes)
        if not changes:
            return
        adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=os.getpid() + 1)
        assert status() == {"phase": "unknown"}
        adapter.manager_registration_override = None
        stale = json.loads(progress.path.read_text())
        stale["updated"] -= 300
        write_protected_file(progress.path, json.dumps(stale).encode())
        assert status()["phase"] == "unknown" and status()["committed_revision"] == "000"
        progress.path.unlink()
        assert status() == {"phase": "unknown"}


def _probe_ready_twice(notify):
    from fastapi.testclient import TestClient

    from powercontext.http import ReadinessResponse, ReadinessStatus
    from powercontext.server.app import create_app

    async def ready():
        return ReadinessResponse(status=ReadinessStatus.READY, checks={"application": "ready"})

    app = create_app(readiness_probe=ready)
    app.state.on_startup_ready = notify
    with TestClient(app) as client:
        first = client.get("/health/ready")
        with patch("powercontext.service.startup_progress.write_protected_file") as write:
            second = client.get("/health/ready")
            write.assert_not_called()
    assert first.status_code == second.status_code == 200
    instance = second.headers["X-PowerContext-Service-Instance"]
    assert instance == first.headers["X-PowerContext-Service-Instance"]
    return instance


@pytest.mark.parametrize(
    "case", ["matching", "no_pid", "wrong_pid", "wrong_listener", "unmanaged", "new_attempt", "missing"]
)
def test_managed_readiness_matches_the_current_listener(tmp_path, monkeypatch, case):
    controller, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    progress = StartupProgress.observe(adapter, definition, launch=True, emit=None)
    assert progress is not None
    with (
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        notify = ready_notification()
        assert notify is not None
        instance = _probe_ready_twice(notify) if case == "matching" else notify()
        assert progress.event.attempt not in instance
        assert progress.poll() == "ready"
        if case == "new_attempt":
            StartupProgress.observe(adapter, definition, launch=True, emit=None)
        if case == "missing":
            progress.path.unlink()
        if case in {"wrong_listener", "unmanaged"}:
            instance = "0" * 16 if case == "wrong_listener" else ""
        if case != "no_pid":
            pid = os.getpid() + int(case == "wrong_pid")
            adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=pid)
        monkeypatch.setattr(controller, "_readiness_probe", lambda _: ProbeResult(ProbeState.LIVE, "ready", instance))
        if case in {"matching", "no_pid"}:
            assert controller.start().ok
            assert controller.verify_running().ok
        else:
            with pytest.raises(ServiceError, match="ready listener"):
                controller._wait_until_ready(definition, progress)
            with pytest.raises(ServiceError, match="ready listener"):
                controller.start()


def test_waiter_keeps_listener_deadline_when_verified_progress_expires(tmp_path, monkeypatch):
    _, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    data_dir = Path(definition.data_dir)
    now = time.time()
    elapsed = 0.0

    def sleep(delay):
        nonlocal elapsed
        elapsed += delay
        assert elapsed < 90, "stale progress must not cancel the listener timeout"

    waiter = ServiceController(
        adapter, probe=lambda _: ProbeResult(ProbeState.UNREACHABLE, "starting"), sleep=sleep, monotonic=lambda: elapsed
    )
    with (
        server_settings_context(data_dir=data_dir) as settings,
        managed_startup(definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier),
    ):
        report_startup("verified", revision="000")
        # Join a login start 100s after verification. The event goes stale 20s into the wait.
        monkeypatch.setattr(time, "time", lambda: now + 100 + elapsed)
        with pytest.raises(ServiceError, match="did not become live"):
            waiter.start()
        assert elapsed >= 60
        status = waiter.status().startup
        assert status and status["phase"] == "unknown"
        assert not adapter.events


def test_login_start_issues_a_new_instance_when_another_process_has_the_old_pid(tmp_path, monkeypatch):
    _, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    data_dir = Path(definition.data_dir)
    monkeypatch.setattr("powercontext.service.startup_progress.native_process_exited", lambda _: False)
    with server_settings_context(data_dir=data_dir) as settings:

        def launch():
            return managed_startup(
                definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier
            )

        with patch("os.getpid", return_value=os.getpid() + 1), launch():
            notify = ready_notification()
            assert notify is not None
            old_instance = notify()
        with launch():
            notify = ready_notification()
            assert notify is not None
            assert notify() != old_instance


@pytest.mark.parametrize("replaced", [False, True])
def test_waiter_without_manager_pid_only_stops_the_original_attempt(tmp_path, replaced):
    owner, adapter = _installed(tmp_path, current=True)
    owner._write_maintenance_record({"phase": "manual_stopped"})
    definition = adapter.definition
    assert definition is not None and adapter.loaded_registration().pid is None
    data_dir = Path(definition.data_dir)

    with server_settings_context(data_dir=data_dir) as settings:

        def readiness(endpoint):
            if not replaced:
                return ProbeResult(ProbeState.CONFLICT, "readiness failed")
            # The task scheduler restarted the service before the waiter saw the exit.
            report_startup("failed", error_code="startup_failed")
            with managed_startup(endpoint, data_dir, settings.database, service_identifier=adapter.identifier):
                notify = ready_notification()
                assert notify is not None
                return ProbeResult(ProbeState.LIVE, "ready", notify())

        waiter = ServiceController(adapter, probe=_manager_probe(adapter), readiness_probe=readiness)
        with (
            managed_startup(definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier),
            pytest.raises(ServiceError, match="ready listener" if replaced else "failed readiness"),
        ):
            waiter.start()
    assert adapter.events == ([] if replaced else ["suspend", "stop"])
    assert waiter.maintenance_path.exists()


@pytest.mark.parametrize("phase", [None, "database_ready", "start_failed"])
def test_start_observes_a_running_migration_before_the_listener_opens(tmp_path, phase, monkeypatch):
    owner, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    data_dir = Path(definition.data_dir)
    listener = ProbeResult(ProbeState.UNREACHABLE, "starting")

    def probe(_endpoint):
        return listener

    def finish(_delay):
        nonlocal listener
        notify = ready_notification()
        assert notify is not None
        listener = ProbeResult(ProbeState.LIVE, "ready", notify())

    controller = ServiceController(adapter, probe=probe, readiness_probe=probe, sleep=finish)
    if phase is not None:
        controller._write_maintenance_record({"phase": phase})
    with (
        server_settings_context(data_dir=data_dir) as settings,
        managed_startup(definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier),
    ):
        report_startup("applying", applying="000")
        status = controller.status()
        assert status.startup and status.startup["phase"] == "applying"
        assert "db-migrate status" in (status.recovery_action or "")
        if phase is None:
            # A long step on login can outlive progress freshness and the first waiter's lock timeout.
            monkeypatch.setattr("powercontext.service.startup_progress._STALE_SECONDS", -1)
            stale = controller.status().startup
            assert stale and stale["phase"] == "unknown"
            mutation = controller.mutation
            monkeypatch.setattr(controller, "mutation", lambda *, timeout=0: mutation(timeout=timeout))
            monkeypatch.setattr("powercontext.service.controller._START_GRACE_SECONDS", 0)
            with owner.mutation(), pytest.raises(ServiceError, match="still waiting for the original operation"):
                controller.start()
        with patch.object(controller, "_sleep", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            controller.start()
        assert not adapter.events
        assert controller.maintenance_path.exists() == (phase is not None)
        assert controller.start().ok
    assert adapter.events == ([] if phase is None else ["resume"])
    assert not controller.maintenance_path.exists()


@pytest.mark.parametrize("restart", [False, True])
def test_waiter_confirms_the_listener_after_the_owner_finishes(tmp_path, monkeypatch, restart):
    owner, adapter = _installed(tmp_path, running=restart, current=True)
    definition = adapter.definition
    assert definition is not None
    data_dir = Path(definition.data_dir)
    with server_settings_context(data_dir=data_dir) as settings:
        with managed_startup(definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier):
            if restart:
                report_startup("ready")
            else:
                report_startup("failed", error_code="maintenance_busy")

        # A concurrent restart may still expose the previous ready listener.
        waiting = Event()
        waiter = ServiceController(adapter, probe=owner._probe, readiness_probe=lambda _: ready)
        mutation = waiter.mutation

        def wait_for_owner(*, timeout=10):
            if timeout and waiter._probe is owner._probe and not restart:
                # One lock timeout while the listener is live but the manager still says inactive.
                waiter._probe = lambda _: ProbeResult(ProbeState.LIVE, "starting")
                return mutation(timeout=0)
            if timeout:
                waiting.set()
            return mutation(timeout=timeout)

        monkeypatch.setattr(waiter, "mutation", wait_for_owner)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with owner.mutation():
                if not restart:
                    owner._write_maintenance_record({"phase": "manual_stopped"})
                second = pool.submit(waiter.start)
                second.add_done_callback(lambda _: waiting.set())
                assert waiting.wait(5)
                assert (owner.restart() if restart else owner.start()).ok
                with managed_startup(
                    definition.endpoint, data_dir, settings.database, service_identifier=adapter.identifier
                ):
                    notify = ready_notification()
                    assert notify is not None
                    ready = ProbeResult(ProbeState.LIVE, "ready", notify())
            assert second.result(timeout=5).ok
        assert adapter.events.count("start:False") == 1


@pytest.mark.parametrize("phase", ["failed", "ready", "unknown"], ids=["failed", "ready", "abrupt-exit"])
def test_manager_activation_replaces_an_unrelated_request_and_preserves_terminal_status(tmp_path, monkeypatch, phase):
    controller, adapter = _installed(tmp_path, current=True)
    definition = adapter.definition
    assert definition is not None
    monkeypatch.setattr("powercontext.service.adapters.native_service_adapter", lambda: adapter)
    old = StartupProgress.observe(
        adapter, replace(definition, endpoint="http://127.0.0.1:8123"), launch=True, emit=None
    )
    assert old is not None
    with (
        server_settings_context(data_dir=Path(definition.data_dir)) as settings,
        managed_startup(definition.endpoint, Path(definition.data_dir), settings.database),
    ):
        report_startup("applying", revision="v1_6_4", applying="000")
        assert old.poll() is None
        if phase == "failed":
            report_startup("failed", error_code="maintenance_busy")
            adapter.manager = ManagerState.FAILED
        elif phase == "unknown":
            adapter.manager = ManagerState.FAILED
            monkeypatch.setattr("powercontext.service.startup_progress.native_process_exited", lambda _: True)
        else:
            report_startup("ready", revision="000")
    # No new events after a terminal report. Its timestamp does not imply a stale migration.
    event = json.loads(old.path.read_text())
    assert old.event.attempt != event["attempt"] and event["changes_required"]
    if phase != "unknown":
        event["updated"] -= 300
        write_protected_file(old.path, json.dumps(event).encode())
    if phase != "ready":
        # systemd and launchd report PID zero when the job has exited.
        adapter.manager_registration_override = replace(adapter.loaded_registration(), pid=0)
    result = controller.status().startup
    assert result is not None and result["phase"] == phase
    assert result["error_code"] == ("maintenance_busy" if phase == "failed" else None)
    if phase != "ready":
        assert result["updated"] == event["updated"]
        assert result["committed_revision"] == "v1_6_4" and result["applying"] is None
        adapter.manager_registration_override = None
        adapter.stop()  # launchd bootout leaves an installed but unloaded service.
        monkeypatch.setattr(cli, "ServiceController", lambda: controller)
        status = CliRunner().invoke(cli.app, ["status", "--json"])
        assert status.exit_code == 1 and json.loads(status.stdout)["startup"] == result
        plain = CliRunner().invoke(cli.app, ["status"])
        assert plain.exit_code == 1 and "committed=v1_6_4" in plain.stdout
        StartupProgress.observe(adapter, definition, launch=True, emit=None)
        assert controller.status().startup is None
