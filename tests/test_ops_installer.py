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

"""Managed operations use real protected files and a simulated native manager."""

from __future__ import annotations

import os
import socket
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from powercontext.ops import Ops
from powercontext.ops import installer as installer_module
from powercontext.ops.installer import ManagedInstaller, ManagedLayout
from powercontext.ops.resources import PreparedResource, ResourceCatalog, validate_owned_tree, verify
from powercontext.service.controller import ServiceController
from powercontext.service.environment import protect_directory, write_protected_file
from powercontext.service.model import ManagerState, ServiceTarget
from tests.test_ops import _apply_request, _plan, _request
from tests.test_ops_resources import _FILES, _archive, _spec
from tests.test_service import FakeAdapter, _manager_probe


def make_managed_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, layout: ManagedLayout | None = None
) -> tuple[Ops, FakeAdapter, ManagedInstaller]:
    for key in tuple(os.environ):
        if key == "POWERCONTEXT_HOME" or key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr("powercontext.ops.resources._current_platform", lambda: ("windows", "x86_64"))
    root = protect_directory(tmp_path / "managed", create=True)
    layout = layout or ManagedLayout(*(root / name for name in ("programs", "config", "state", "cache", "data")))
    spec = _spec(_archive())
    installer = ManagedInstaller(ResourceCatalog("a" * 64, (spec,)), spec, layout)
    prepared_count = 0

    def prepare(spec, staging_parent, *, cancelled):
        nonlocal prepared_count
        prepared_count += 1
        directory = protect_directory(staging_parent / f"resource-{prepared_count}", create=True)
        for name, content in _FILES.items():
            path = directory / name
            protect_directory(path.parent, create=True)
            path.write_bytes(content)
            if sys.platform != "win32":
                path.chmod(0o700 if name.endswith(".exe") else 0o600)
        verify(spec, directory)
        return PreparedResource(directory, spec, validate_owned_tree(directory))

    monkeypatch.setattr(installer.resources, "prepare", prepare)
    target = installer.target()
    adapter = FakeAdapter(root)
    controller = ServiceController(
        adapter,
        target=ServiceTarget(target.python_executable, target.package_version, isolated_runtime=True),
        probe=_manager_probe(adapter),
        readiness_probe=_manager_probe(adapter),
    )
    return Ops(target, layout.state, controller=controller, installer=installer), adapter, installer


def test_linux_layout_uses_user_xdg_locations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(installer_module.sys, "platform", "linux")
    monkeypatch.setattr(installer_module, "default_data_dir", lambda: tmp_path / "application-data")
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))

    layout = ManagedLayout.current_user()

    assert layout.programs == tmp_path / "xdg_data_home/PowerContextManaged/programs"
    assert layout.configuration == tmp_path / "xdg_config_home/PowerContextManaged"
    assert layout.state == tmp_path / "xdg_state_home/PowerContextManaged"
    assert layout.cache == tmp_path / "xdg_cache_home/PowerContextManaged"
    assert layout.data == tmp_path / "xdg_data_home/powercontext"


def test_linux_layout_ignores_relative_xdg_locations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(installer_module.sys, "platform", "linux")
    relative = {
        "XDG_DATA_HOME": "relative-data",
        "XDG_CONFIG_HOME": "relative-config",
        "XDG_STATE_HOME": "relative-state",
        "XDG_CACHE_HOME": "relative-cache",
    }
    for name, value in relative.items():
        monkeypatch.setenv(name, value)

    layout = ManagedLayout.current_user()
    home = Path.home()

    assert layout.programs == home / ".local/share/PowerContextManaged/programs"
    assert layout.configuration == home / ".config/PowerContextManaged"
    assert layout.state == home / ".local/state/PowerContextManaged"
    assert layout.cache == home / ".cache/PowerContextManaged"
    assert layout.data == home / ".local/share/powercontext"


def test_linux_layout_ignores_parent_xdg_locations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(installer_module.sys, "platform", "linux")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / "xdg/child/../" / name.lower()))

    layout = ManagedLayout.current_user()

    assert layout.programs == home / ".local/share/PowerContextManaged/programs"
    assert layout.configuration == home / ".config/PowerContextManaged"
    assert layout.state == home / ".local/state/PowerContextManaged"
    assert layout.cache == home / ".cache/PowerContextManaged"
    assert layout.data == home / ".local/share/powercontext"


def test_linux_preflight_uses_validated_xdg_data_for_target_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(installer_module.sys, "platform", "linux")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", "relative-data")
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)

    ops, _adapter, _installer = make_managed_ops(tmp_path, monkeypatch, layout=ManagedLayout.current_user())
    plan = _plan(ops, "install", http_port=_free_port())

    assert plan["target_summary"]["data_dir"] == str(home / ".local/share/powercontext")


def test_linux_preflight_preserves_absolute_xdg_data_for_target_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(installer_module.sys, "platform", "linux")
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "custom-data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)

    ops, _adapter, _installer = make_managed_ops(tmp_path, monkeypatch, layout=ManagedLayout.current_user())
    plan = _plan(ops, "install", http_port=_free_port())

    assert plan["target_summary"]["data_dir"] == str(data / "powercontext")


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Ops, FakeAdapter, ManagedInstaller]:
    return make_managed_ops(tmp_path, monkeypatch)


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def install(ops: Ops, port: int | None = None) -> dict[str, Any]:
    preflight: dict[str, Any] = {}
    for _ in range(3 if port is None else 1):
        selected_port = port if port is not None else _free_port()
        preflight = ops.handle(_request("preflight", operation="install", options={"http_port": selected_port}))
        if port is None and preflight.get("error", {}).get("code") == "port_conflict":
            continue
        assert preflight["outcome"] == "succeeded", preflight
        result = ops.handle(_apply_request(preflight["plan"], "install"))
        assert result["outcome"] == "succeeded", result
        return result
    raise AssertionError(preflight)


def _renumber_device(monkeypatch: pytest.MonkeyPatch) -> None:
    owned_identity = installer_module.owned_directory_identity
    tree_identity = installer_module.validate_owned_tree

    def renumber(identity: dict[str, int]) -> dict[str, int]:
        return {**identity, "device": identity["device"] + 1}

    monkeypatch.setattr(installer_module, "owned_directory_identity", lambda path: renumber(owned_identity(path)))
    monkeypatch.setattr(installer_module, "validate_owned_tree", lambda path: renumber(tree_identity(path)))
    monkeypatch.setattr(
        sys.modules[__name__],
        "validate_owned_tree",
        lambda path: renumber(tree_identity(path)),
    )


def test_automatic_port_selection_recovers_from_preflight_collision(managed, monkeypatch):
    ops, _adapter, _installer = managed
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        blocked_port = occupied.getsockname()[1]
        available_port = _free_port()
        ports = iter((blocked_port, available_port))
        monkeypatch.setattr("tests.test_ops_installer._free_port", lambda: next(ports))

        result = install(ops)

    assert result["result"]["components"]["endpoint"] == f"http://127.0.0.1:{available_port}"


def test_install_is_readonly_until_approval_and_repeated_install_does_not_restart(managed, monkeypatch):
    ops, adapter, installer = managed
    port = _free_port()
    plan = _plan(ops, "install", http_port=port)
    assert plan["installation"]["database"]["classification"] == "new"
    assert not installer.layout.programs.exists()
    assert not installer.layout.configuration.exists()
    assert not installer.layout.state.exists()
    result = install(ops, port)
    assert adapter.manager == ManagerState.ACTIVE
    assert adapter.definition.isolated_runtime
    assert result["result"]["components"]["endpoint"] == f"http://127.0.0.1:{port}"
    before = list(adapter.events)
    monkeypatch.setattr(
        installer_module,
        "verify",
        lambda *_args, **_kwargs: pytest.fail("an unchanged identity must not re-hash the installed runtime"),
    )
    again = ops.handle(_apply_request(_plan(ops, "install"), "again"))
    assert again["outcome"] == "succeeded", again
    assert again["result"]["components"]["installation_id"] == result["result"]["components"]["installation_id"]
    assert adapter.events == before


def test_setup_offers_install_connect_or_start_without_changing_service_state(managed):
    ops, adapter, installer = managed
    port = _free_port()
    setup = {
        "protocol_version": 1,
        "request_id": "setup",
        "action": "preflight",
        "operation": "install",
        "options": {"http_port": port},
        "setup": True,
    }
    plan = ops.handle(setup)["plan"]
    assert plan["operation"] == "install"
    assert not installer.layout.programs.exists()

    assert ops.handle(_apply_request(plan, "install"))["outcome"] == "succeeded"
    assert ops.handle(setup)["connect"] is True
    assert ops.handle(_apply_request(_plan(ops, "stop"), "stop"))["outcome"] == "succeeded"

    startup = ops.handle(setup)["plan"]
    assert startup["operation"] == "start"
    assert startup["options"] == {}
    assert adapter.manager is ManagerState.INACTIVE
    assert ops.handle(_apply_request(startup, "start"))["outcome"] == "succeeded"


@pytest.mark.parametrize("change", ["endpoint", "start_on_login"])
def test_setup_rejects_mismatched_loaded_definition(managed, change):
    ops, adapter, _installer = managed
    install(ops)
    registered = adapter.definition
    assert registered is not None
    adapter.loaded_definition = (
        replace(registered, endpoint="http://127.0.0.1:1")
        if change == "endpoint"
        else replace(registered, start_on_login=not registered.start_on_login)
    )
    setup = ops.handle(_request("preflight", operation="install", options={}, setup=True))
    assert setup.get("error", {}).get("code") == "ownership_conflict", setup
    components = ops.handle(_request("inspect"))["components"]
    assert components["definition"] == "stale"
    assert components["liveness"] != "live"


def test_separate_stop_and_start_recover_an_interrupted_restart(managed, monkeypatch):
    ops, adapter, _installer = managed
    install(ops)
    stop = ops.controller.stop

    def interrupt_after_stop():
        stop()
        raise KeyboardInterrupt

    with monkeypatch.context() as interruption:
        interruption.setattr(ops.controller, "stop", interrupt_after_stop)
        with pytest.raises(KeyboardInterrupt):
            ops.handle(_apply_request(_plan(ops, "restart"), "restart"))

    monkeypatch.setattr("powercontext.ops.runtime.native_process_exited", lambda _pid: True)
    status = ops.handle(_request("operation_status", operation_id="restart", observe=False))
    assert status["phase"] == "executing"
    assert status["execution_state"] == "interrupted"
    assert adapter.manager == ManagerState.INACTIVE
    blocked = ops.handle(_apply_request(_plan(ops, "start"), "premature"))
    assert blocked["error"]["code"] == "outcome_uncertain"
    resumed = ops.handle({
        **_apply_request(_plan(ops, "restart"), "restart"),
        "action": "resume",
        "expected_attempt": status["attempt"],
    })
    assert resumed["error"]["code"] == "outcome_uncertain"
    stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop"))
    assert stopped["outcome"] == "succeeded", stopped
    assert adapter.manager == ManagerState.INACTIVE
    started = ops.handle(_apply_request(_plan(ops, "start"), "approved"))
    assert started["outcome"] == "succeeded", started
    assert adapter.manager == ManagerState.ACTIVE


def test_setup_does_not_skip_a_stop_behind_a_missing_reference(managed, monkeypatch):
    ops, _adapter, _installer = managed
    install(ops)
    stop = ops.controller.stop

    def interrupt_after_stop():
        stop()
        raise KeyboardInterrupt

    with monkeypatch.context() as interruption:
        interruption.setattr(ops.controller, "stop", interrupt_after_stop)
        with pytest.raises(KeyboardInterrupt):
            ops.handle(_apply_request(_plan(ops, "stop"), "stop"))

    monkeypatch.setattr("powercontext.ops.runtime.native_process_exited", lambda _pid: True)

    def setup(previous):
        return ops.handle(_request("preflight", operation="install", options={}, setup=True, operation_id=previous))

    rejected = ops.handle(_apply_request(_plan(ops, "start"), "unrecorded"))
    assert rejected["error"]["code"] == "outcome_uncertain"
    missing = setup("unrecorded")
    assert missing.get("error", {}).get("code") == "operation_missing", missing
    previous = setup("stop")["previous"]
    assert previous["execution_state"] == "interrupted"
    resumed = ops.handle({
        **_apply_request(_plan(ops, "stop"), "stop"),
        "action": "resume",
        "expected_attempt": previous["attempt"],
    })
    assert resumed["outcome"] == "succeeded", resumed
    start = setup("stop")["plan"]
    assert start["operation"] == "start"
    assert ops.handle(_apply_request(start, "approved"))["outcome"] == "succeeded"


@pytest.mark.parametrize("operation", ["start", "restart", "register", "config_apply", "repair", "install"])
def test_device_renumbering_preserves_verified_installation(managed, monkeypatch, operation):
    ops, _adapter, installer = managed
    installed = install(ops)
    persisted = ops.store.read("_installation.json")
    assert persisted is not None
    if operation == "start":
        stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop-before-renumbering"))
        assert stopped["outcome"] == "succeeded", stopped

    _renumber_device(monkeypatch)

    options = {"restart": True} if operation == "config_apply" else {}
    plan = ops.handle(_request("preflight", operation=operation, options=options))
    assert plan["outcome"] == "succeeded", plan
    assert ops.store.read("_installation.json") == persisted
    result = ops.handle(_apply_request(plan["plan"], f"{operation}-after-renumbering"))
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == installed["result"]["components"]["installation_id"]
    verify(installer.spec, installer.directory)
    migrated = ops.store.read("_installation.json")
    assert migrated is not None
    assert migrated["resource_identity"] == installer_module.owned_directory_identity(installer.directory)

    monkeypatch.setattr(
        installer_module,
        "verify",
        lambda *_args, **_kwargs: pytest.fail("a migrated identity must not re-hash the installed runtime"),
    )
    repeated = ops.handle(_request("preflight", operation=operation, options=options))
    assert repeated["outcome"] == "succeeded", repeated


@pytest.mark.parametrize("restart", [False, True])
def test_model_configuration_after_device_renumbering_preserves_verified_identity(managed, monkeypatch, restart):
    ops, _adapter, installer = managed
    install(ops)
    persisted = ops.store.read("_installation.json")
    _renumber_device(monkeypatch)

    options = {
        "generation_model": "test-model",
        "generation_base_url": "https://example.invalid/v1",
        "generation_protocol": "openai_chat",
        "restart": restart,
    }
    plan = _plan(ops, "config_apply", **options)
    assert ops.store.read("_installation.json") == persisted

    result = ops.handle({
        **_apply_request(plan, "model-after-renumbering"),
        "secrets": {"generation_api_key": "test-key"},
    })

    assert result["outcome"] == "succeeded", result
    migrated = ops.store.read("_installation.json")
    assert migrated is not None
    assert migrated["resource_identity"] == installer_module.owned_directory_identity(installer.directory)
    status = ops.handle(_request("model_status"))
    assert status["outcome"] == "succeeded", status
    assert status["models"]["generation"]["model"] == "test-model"

    monkeypatch.setattr(
        installer_module,
        "verify",
        lambda *_args, **_kwargs: pytest.fail("a migrated identity must not re-hash the installed runtime"),
    )
    repeated = ops.handle(_request("preflight", operation="config_apply", options=options))
    assert repeated["outcome"] == "succeeded", repeated


def test_device_renumbering_does_not_authorize_an_unverifiable_tree(managed, monkeypatch):
    ops, _adapter, installer = managed
    install(ops)
    sentinel = installer.directory / "user-owned"
    sentinel.write_bytes(b"retain")

    _renumber_device(monkeypatch)

    denied = ops.handle(_request("preflight", operation="repair", options={}))
    assert denied["outcome"] == "rejected", denied
    assert denied["error"]["code"] == "ownership_conflict", denied
    assert sentinel.read_bytes() == b"retain"


@pytest.mark.skipif(os.name == "nt", reason="UDS listeners are supported on Unix platforms")
def test_repair_rejects_uds_with_supported_configuration_error_without_mutation(managed):
    ops, adapter, installer = managed
    install(ops)
    content = installer.environment.read_bytes() + (
        b"POWERCONTEXT_SERVER_HTTP_UDS=/run/private-desktop/core.sock\nPRIVATE_TOKEN=private-configuration-token\n"
    )
    write_protected_file(installer.environment, content)
    events = list(adapter.events)
    records = {path: path.read_bytes() for path in ops.store.directory.rglob("*") if path.is_file()}

    result = ops.handle(_request("preflight", operation="repair", options={}))

    assert result["outcome"] == "rejected"
    assert result["error"] == {"code": "configuration_invalid"}
    assert "plan" not in result
    assert "private-desktop" not in str(result)
    assert "private-configuration-token" not in str(result)
    assert adapter.events == events
    assert installer.environment.read_bytes() == content
    assert {path: path.read_bytes() for path in ops.store.directory.rglob("*") if path.is_file()} == records


def test_repair_missing_python_keeps_manual_stop_and_configuration_revision(managed):
    ops, adapter, installer = managed
    first = install(ops)
    stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop"))
    assert stopped["outcome"] == "succeeded", stopped
    changed = ops.handle(
        _apply_request(_plan(ops, "config_apply", http_port=_free_port(), dashboard_enabled=False), "configure")
    )
    assert changed["outcome"] == "succeeded", changed
    definition = adapter.definition
    Path(ops.target.python_executable).unlink()
    result = ops.handle(_apply_request(_plan(ops, "repair"), "repair"))
    assert result["outcome"] == "succeeded", result
    assert adapter.manager == ManagerState.INACTIVE
    assert adapter.definition == definition
    assert result["result"]["components"]["installation_id"] == first["result"]["components"]["installation_id"]
    verify(installer.spec, installer.directory)


@pytest.mark.parametrize("phase", ["resources_published", "configuration_prepared", "configured", "registering"])
def test_interrupted_install_resumes_existing_identity_and_configuration(managed, phase):
    ops, adapter, installer = managed
    port = _free_port()
    request = _apply_request(_plan(ops, "install", http_port=port), "install")

    def interrupted(message):
        if message.get("phase") == phase:
            raise SystemExit(99)

    with pytest.raises(SystemExit):
        ops.handle(request, emit=interrupted)
    setup = ops.handle(
        _request("preflight", operation="install", options={"http_port": port}, setup=True, operation_id="install")
    )
    assert setup["previous"]["outcome"] == "pending"
    assert "plan" not in setup
    previous = ops.store.operation("install")
    assert previous is not None
    identity = previous["attempts"][-1]["installation"]["installation_id"]
    plan = _plan(ops, "install", http_port=port)
    resumed = ops.handle({**_apply_request(plan, "install"), "action": "resume", "expected_attempt": 1})
    assert resumed["outcome"] == "succeeded", resumed
    assert resumed["result"]["components"]["installation_id"] == identity
    assert sum(event.startswith("start:") for event in adapter.events) == 1
    assert installer.environment.exists()


def test_cancel_after_download_resumes_the_same_installation(managed):
    ops, adapter, installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            response = ops.handle(_request("cancel", operation_id="install", attempt=1))
            assert response["cancel_requested"]

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first
    assert adapter.definition is None
    record = ops.store.operation("install")
    assert record is not None
    pending = record["attempts"][-1]["installation"]
    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == pending["installation_id"]
    assert adapter.manager == ManagerState.ACTIVE
    verify(installer.spec, installer.directory)


def test_setup_can_change_port_after_confirmed_install_cancellation(managed):
    ops, adapter, _installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            ops.handle(_request("cancel", operation_id="install", attempt=1))

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first

    def setup(selected_port):
        return ops.handle(
            _request(
                "preflight",
                operation="install",
                options={"http_port": selected_port},
                setup=True,
                operation_id="install",
            )
        )

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", port))
        assert setup(port)["previous"]["outcome"] == "cancelled"
        new_port = _free_port()
        reply = setup(new_port)
        assert "plan" in reply, reply
        assert reply["plan"]["target_summary"]["endpoint"] == f"http://127.0.0.1:{new_port}"
        assert adapter.definition is None
        result = ops.handle(_apply_request(reply["plan"], "new-install"))
        assert result["outcome"] == "succeeded", result
        assert result["result"]["components"]["endpoint"] == f"http://127.0.0.1:{new_port}"


def test_interrupted_install_resumes_after_device_renumbering(managed, monkeypatch):
    ops, adapter, installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            ops.handle(_request("cancel", operation_id="install", attempt=1))

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first
    record = ops.store.operation("install")
    assert record is not None
    state = record["attempts"][-1]["installation"]
    prepared = Path(state["prepared"]["directory"])

    _renumber_device(monkeypatch)

    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == state["installation_id"]
    assert adapter.manager == ManagerState.ACTIVE
    assert not prepared.exists()
    verify(installer.spec, installer.directory)


def test_device_renumbering_preserves_unverifiable_staging(managed, monkeypatch):
    ops, adapter, _installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            ops.handle(_request("cancel", operation_id="install", attempt=1))

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first
    record = ops.store.operation("install")
    assert record is not None
    prepared = Path(record["attempts"][-1]["installation"]["prepared"]["directory"])
    sentinel = prepared / "user-owned"
    sentinel.write_bytes(b"retain")

    _renumber_device(monkeypatch)

    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "failed", result
    assert result["result"]["error"]["code"] == "resource_identity_changed", result
    assert sentinel.read_bytes() == b"retain"
    assert adapter.definition is None


def test_existing_staging_inode_collision_is_not_treated_as_published(managed, monkeypatch):
    ops, _adapter, installer = managed
    install(ops)
    Path(ops.target.python_executable).unlink()

    def interrupted(message):
        if message.get("phase") == "prepared":
            raise SystemExit(99)

    with pytest.raises(SystemExit):
        ops.handle(_apply_request(_plan(ops, "repair"), "repair"), emit=interrupted)
    record = ops.store.operation("repair")
    assert record is not None
    state = record["attempts"][-1]["installation"]
    prepared = Path(state["prepared"]["directory"])
    owned_identity = installer_module.owned_directory_identity
    current_identity = owned_identity(installer.directory)
    collision = {**current_identity, "device": current_identity["device"] + 1}
    state["prepared"]["identity"] = collision
    ops.store.save(record)
    monkeypatch.setattr(
        installer_module,
        "owned_directory_identity",
        lambda path: collision if Path(path) == prepared else owned_identity(path),
    )

    plan = _plan(ops, "repair")

    assert prepared.exists()
    assert plan["installation"]["space_required"] == installer.spec.archive_size + installer.spec.unpacked_size * 2


@pytest.mark.parametrize("failure", ["port_conflict", "dispatching_interruption"])
def test_first_registration_failure_can_resume(managed, monkeypatch, failure):
    from powercontext.service.probe import probe_server

    ops, adapter, _installer = managed
    port = _free_port()
    request = _apply_request(_plan(ops, "install", http_port=port), "install")
    with socket.socket() as listener, monkeypatch.context() as fault:
        if failure == "port_conflict":
            fault.setattr(ops.controller, "_probe", lambda endpoint: probe_server(endpoint, timeout=0.1))

            def occupy_port(message):
                if message.get("phase") == "registering":
                    listener.bind(("127.0.0.1", port))
                    listener.listen()

            failed = ops.handle(request, emit=occupy_port)
            assert failed["outcome"] == "uncertain", failed
        else:

            def interrupted(**kwargs):
                raise SystemExit(99)

            fault.setattr(ops.controller, "install", interrupted)
            with pytest.raises(SystemExit):
                ops.handle(request)
    assert adapter.definition is None
    assert adapter.events == []
    record = ops.store.operation("install")
    identity = record["attempts"][-1]["installation"]["installation_id"]
    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == identity
    assert adapter.manager == ManagerState.ACTIVE


def test_resuming_first_install_starts_the_previously_registered_server(managed):
    ops, adapter, _installer = managed
    port = _free_port()
    adapter.fail_start = True
    failed = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"))
    assert failed["outcome"] == "partial_failure", failed
    assert adapter.manager == ManagerState.INACTIVE

    assert ops.inspect()["installation_stage"] == "registration_dispatching"
    denied = ops.handle(_request("preflight", operation="start", options={}))
    assert denied["error"]["code"] == "installation_missing"
    adapter.fail_start = False
    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["liveness"] == "live"
    assert result["result"]["components"]["readiness"] == "verified_during_operation"


@pytest.mark.parametrize("resume", [True, False])
def test_corrupt_owned_staging_can_be_prepared_again(managed, resume):
    ops, adapter, installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            ops.handle(_request("cancel", operation_id="install", attempt=1))

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first
    record = ops.store.operation("install")
    state = record["attempts"][-1]["installation"]
    damaged = Path(state["prepared"]["directory"])
    (damaged / next(iter(_FILES))).write_bytes(b"corrupt")
    request = _apply_request(_plan(ops, "install", http_port=port), "install" if resume else "retry")
    if resume:
        request.update(action="resume", expected_attempt=1)
    result = ops.handle(request)
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == state["installation_id"]
    assert adapter.manager == ManagerState.ACTIVE
    assert not damaged.exists()
    verify(installer.spec, installer.directory)


def test_replaced_staging_is_preserved_and_not_reacquired(managed):
    ops, adapter, _installer = managed
    port = _free_port()

    def cancel(message):
        if message.get("phase") == "prepared":
            ops.handle(_request("cancel", operation_id="install", attempt=1))

    first = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"), emit=cancel)
    assert first["outcome"] == "cancelled", first
    record = ops.store.operation("install")
    directory = Path(record["attempts"][-1]["installation"]["prepared"]["directory"])
    directory.rename(directory.with_name("previous"))
    protect_directory(directory, create=True)
    foreign = directory / "user-owned"
    foreign.write_bytes(b"retain")
    result = ops.handle({
        **_apply_request(_plan(ops, "install", http_port=port), "install"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "failed", result
    assert result["result"]["error"]["code"] == "resource_identity_changed", result
    assert foreign.read_bytes() == b"retain"
    assert adapter.definition is None


def test_existing_unknown_database_blocks_start_but_allows_repair(managed):
    ops, adapter, installer = managed
    install(ops)
    stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop"))
    assert stopped["outcome"] == "succeeded", stopped
    protect_directory(installer.layout.data, create=True)
    import sqlite3

    with sqlite3.connect(installer.layout.data / "powercontext.db") as database:
        database.execute("CREATE TABLE user_owned(value TEXT)")
        database.execute("INSERT INTO user_owned VALUES ('retained')")
    denied = ops.handle(_request("preflight", operation="start", options={}))
    assert denied["error"]["code"] == "database_compatibility_unknown", denied
    Path(ops.target.python_executable).unlink()
    result = ops.handle(_apply_request(_plan(ops, "repair"), "repair"))
    assert result["outcome"] == "succeeded", result
    assert adapter.manager == ManagerState.INACTIVE
    with sqlite3.connect(installer.layout.data / "powercontext.db") as database:
        assert database.execute("SELECT value FROM user_owned").fetchall() == [("retained",)]


def test_readiness_failure_then_stop_retains_installation_ownership(managed):
    from powercontext.service.model import ProbeResult, ProbeState

    ops, adapter, installer = managed
    port = _free_port()
    ops.controller = ServiceController(
        adapter,
        target=ServiceTarget(ops.target.python_executable, ops.target.package_version, isolated_runtime=True),
        probe=_manager_probe(adapter),
        readiness_probe=lambda _: ProbeResult(ProbeState.CONFLICT, "test readiness conflict"),
    )
    failed = ops.handle(_apply_request(_plan(ops, "install", http_port=port), "install"))
    assert failed["outcome"] in {"partial_failure", "uncertain"}, failed
    stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop"))
    assert stopped["outcome"] == "succeeded", stopped
    plan = _plan(ops, "install", http_port=port)
    assert not plan["effects"]["may_start"]
    events = list(adapter.events)
    result = ops.handle(_apply_request(plan, "settle"))
    assert result["outcome"] == "succeeded", result
    assert adapter.manager == ManagerState.INACTIVE
    assert adapter.events == events
    assert installer.environment.exists()


def test_missing_registered_configuration_is_not_reset_or_guessed(managed):
    ops, adapter, installer = managed
    install(ops)
    endpoint = adapter.definition.endpoint
    installer.environment.unlink()
    denied = ops.handle(_request("preflight", operation="repair", options={}))
    assert denied["error"]["code"] == "configuration_invalid", denied
    observed = ops.handle(_request("inspect"))
    assert observed["components"]["endpoint"] == endpoint
    assert observed["components"]["configuration"] == "missing_or_invalid"
    assert not installer.environment.exists()
    assert observed["components"]["manager_ownership"] == "owned"
    stopped = ops.handle(_apply_request(_plan(ops, "stop"), "stop"))
    assert stopped["outcome"] == "succeeded", stopped
    assert adapter.manager == ManagerState.INACTIVE


@pytest.mark.parametrize("after_stop", [False, True])
def test_repair_resource_publication_interruption_preserves_identity(managed, monkeypatch, after_stop):
    import powercontext.ops.installer as module

    ops, adapter, installer = managed
    original = install(ops)
    Path(ops.target.python_executable).unlink()
    replace = module.os.replace
    crashed = False

    def interrupted(source, target):
        nonlocal crashed
        replace(source, target)
        if Path(target) == installer.directory and not crashed:
            crashed = True
            raise SystemExit(99)

    monkeypatch.setattr(module.os, "replace", interrupted)
    with pytest.raises(SystemExit):
        ops.handle(_apply_request(_plan(ops, "repair"), "repair"))
    assert adapter.manager == ManagerState.INACTIVE
    published = validate_owned_tree(installer.directory)
    if after_stop:
        stopped = ops.handle(_apply_request(_plan(ops, "stop"), "intervening-stop"))
        assert stopped["outcome"] == "succeeded", stopped
    plan = _plan(ops, "repair")
    assert plan["installation"]["repair_owner"] == "repair"
    if after_stop:
        superseded = ops.handle({**_apply_request(plan, "repair"), "action": "resume", "expected_attempt": 1})
        assert superseded["error"]["code"] == "operation_superseded", superseded
        result = ops.handle(_apply_request(plan, "continued-repair"))
    else:
        result = ops.handle({**_apply_request(plan, "repair"), "action": "resume", "expected_attempt": 1})
    assert result["outcome"] == "succeeded", result
    assert validate_owned_tree(installer.directory) == published
    assert result["result"]["components"]["installation_id"] == original["result"]["components"]["installation_id"]
    assert adapter.manager == ManagerState.INACTIVE


def test_interrupted_repair_resumes_with_renumbered_backup(managed, monkeypatch):
    import powercontext.ops.installer as module

    ops, adapter, installer = managed
    original = install(ops)
    replace = module.os.replace
    crashed = False

    def interrupted(source, target):
        nonlocal crashed
        replace(source, target)
        if Path(target).name.startswith(".repair-") and not crashed:
            crashed = True
            raise SystemExit(99)

    monkeypatch.setattr(module.os, "replace", interrupted)
    with pytest.raises(SystemExit):
        ops.handle(_apply_request(_plan(ops, "repair"), "repair"))
    assert not installer.directory.exists()
    assert adapter.manager == ManagerState.INACTIVE

    _renumber_device(monkeypatch)

    plan = _plan(ops, "repair")
    result = ops.handle({
        **_apply_request(plan, "repair"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == original["result"]["components"]["installation_id"]
    assert adapter.manager == ManagerState.INACTIVE
    verify(installer.spec, installer.directory)


def test_repair_resume_reconciles_published_identity_after_device_renumbering(managed, monkeypatch):
    ops, adapter, installer = managed
    original = install(ops)
    Path(ops.target.python_executable).unlink()
    commit = installer._commit
    failures_remaining = 2

    def interrupted_commit(ops, state):
        nonlocal failures_remaining
        if failures_remaining:
            failures_remaining -= 1
            raise OSError
        commit(ops, state)

    monkeypatch.setattr(installer, "_commit", interrupted_commit)
    first = ops.handle(_apply_request(_plan(ops, "repair"), "repair"))
    assert first["outcome"] != "succeeded", first
    assert failures_remaining == 1
    first_record = ops.store.operation("repair")
    assert first_record is not None
    first_state = first_record["attempts"][-1]["installation"]
    assert first_state["stage"] == "resources_published"
    first_prepared_identity = dict(first_state["prepared"]["identity"])

    _renumber_device(monkeypatch)

    second_plan = _plan(ops, "repair")
    assert second_plan["installation"]["space_required"] == 0
    second = ops.handle({
        **_apply_request(second_plan, "repair"),
        "action": "resume",
        "expected_attempt": 1,
    })
    assert second["outcome"] != "succeeded", second
    assert failures_remaining == 0
    record = ops.store.operation("repair")
    assert record is not None
    assert record["attempts"][0]["installation"]["prepared"]["identity"] == first_prepared_identity
    state = record["attempts"][1]["installation"]
    assert state["resource_identity"] == state["prepared"]["identity"]

    third_plan = _plan(ops, "repair")
    assert third_plan["installation"]["space_required"] == 0
    result = ops.handle({
        **_apply_request(third_plan, "repair"),
        "action": "resume",
        "expected_attempt": 2,
    })
    assert result["outcome"] == "succeeded", result
    assert result["result"]["components"]["installation_id"] == original["result"]["components"]["installation_id"]
    assert adapter.manager == ManagerState.INACTIVE
    verify(installer.spec, installer.directory)


def test_registration_cannot_revert_a_saved_model_after_removal(managed):
    ops, adapter, _installer = managed
    install(ops)
    plan = _plan(
        ops,
        "config_apply",
        generation_model="saved-model",
        generation_base_url="https://example.invalid/v1",
        generation_protocol="openai_chat",
    )
    result = ops.handle({**_apply_request(plan, "model"), "secrets": {"generation_api_key": "test-key"}})
    assert result["outcome"] == "succeeded", result
    assert ops.handle(_request("model_status"))["models"]["generation"]["configured"]
    revision = Path(adapter.definition.env_file.path)
    assert ops.handle(_apply_request(_plan(ops, "remove_registration"), "remove"))["outcome"] == "succeeded"

    denied = ops.handle(_request("preflight", operation="register", options={}))
    assert denied.get("error", {}).get("code") == "configuration_conflict", denied
    assert ops.handle(_request("inspect"))["components"]["configuration"] == "unknown"
    assert revision.is_file()
    assert adapter.definition is None


def test_registration_requires_proof_after_legacy_removal(managed):
    ops, _adapter, _installer = managed
    install(ops)
    assert ops.handle(_apply_request(_plan(ops, "remove_registration"), "remove"))["outcome"] == "succeeded"
    write_protected_file(
        ops.controller.registration_removal_path,
        b'{"format_version":1,"removal_id":"c1c62d09-0417-43a6-b43b-00c381c14055"}',
    )

    assert ops.handle(_request("inspect"))["components"]["configuration"] == "unknown"
    denied = ops.handle(_request("preflight", operation="register", options={}))
    assert denied["error"]["code"] == "configuration_conflict"


@pytest.mark.parametrize("repeat_uninstall", [False, True])
def test_explicit_registration_removal_does_not_reinstall(managed, repeat_uninstall):
    ops, adapter, _installer = managed
    install(ops)
    removed = ops.handle(_apply_request(_plan(ops, "remove_registration"), "remove"))
    assert removed["outcome"] == "succeeded", removed
    if repeat_uninstall:
        ops.controller.uninstall()
    denied = ops.handle(_request("preflight", operation="install", options={}))
    assert denied["error"]["code"] == "registration_missing", denied
    assert adapter.definition is None
    components = ops.handle(_request("inspect"))["components"]
    assert components["registration"] == "not_installed"
    assert components["manager_ownership"] == "not_loaded"
    assert components.get("installation_stage") is None
    registered = ops.handle(_apply_request(_plan(ops, "register"), "register-again"))
    assert registered["outcome"] == "succeeded", registered
    assert ops.handle(_request("inspect"))["components"]["registration"] == "installed"


def test_cancel_at_registration_progress_never_starts(managed):
    ops, adapter, _installer = managed

    def cancel(message):
        if message.get("phase") == "registering":
            response = ops.handle(_request("cancel", operation_id="install", attempt=1))
            assert response["cancel_requested"]

    result = ops.handle(_apply_request(_plan(ops, "install", http_port=_free_port()), "install"), emit=cancel)
    assert result["outcome"] == "cancelled", result
    assert adapter.definition is None
    assert not any(event.startswith("start:") for event in adapter.events)
    assert ops.inspect()["installation_stage"] == "registering"
    denied = ops.handle(_request("preflight", operation="register", options={}))
    assert denied["error"]["code"] == "installation_missing"
    setup = ops.handle(
        _request(
            "preflight", operation="install", options={"http_port": _free_port()}, setup=True, operation_id="install"
        )
    )
    assert setup["previous"]["outcome"] == "cancelled"


@pytest.mark.parametrize("replace_database", [False, True])
def test_repair_tolerates_committed_database_writes_but_rejects_replacement(managed, replace_database):
    import sqlite3

    ops, adapter, installer = managed
    install(ops)
    protect_directory(installer.layout.data, create=True)
    path = installer.layout.data / "powercontext.db"
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("CREATE TABLE user_owned(value TEXT)")
        database.execute("INSERT INTO user_owned VALUES ('before')")
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("INSERT INTO user_owned VALUES ('in-wal')")
    writer.commit()
    Path(ops.target.python_executable).unlink()
    plan = _plan(ops, "repair")
    # A live Server can commit and checkpoint between approval and repair.
    writer.execute("INSERT INTO user_owned VALUES ('after-plan')")
    writer.commit()
    writer.close()
    if replace_database:
        replacement = path.with_name("replacement.db")
        with closing(sqlite3.connect(replacement)) as database, database:
            database.execute("CREATE TABLE replacement(value TEXT)")
        os.replace(replacement, path)
    events = list(adapter.events)
    result = ops.handle(_apply_request(plan, "repair"))
    if replace_database:
        assert result["outcome"] == "rejected", result
        assert result["error"]["code"] == "plan_stale", result
        assert adapter.events == events
        assert not Path(ops.target.python_executable).exists()
    else:
        assert result["outcome"] == "succeeded", result
        assert adapter.manager == ManagerState.INACTIVE
        with closing(sqlite3.connect(path)) as database:
            assert database.execute("SELECT value FROM user_owned ORDER BY rowid").fetchall() == [
                ("before",),
                ("in-wal",),
                ("after-plan",),
            ]
        verify(installer.spec, installer.directory)


def test_malformed_database_url_returns_bounded_configuration_errors(managed):
    ops, adapter, installer = managed
    install(ops)
    write_protected_file(installer.environment, b"POWERCONTEXT_SERVER_DATABASE_URL=bad\n")
    for request in (
        _request("preflight", operation="repair", options={}),
        _request("preflight", operation="start", options={}),
        _request("config_validate"),
    ):
        rejected = ops.handle(request)
        assert rejected["outcome"] == "rejected", rejected
        assert rejected["error"]["code"] == "configuration_invalid", rejected
        assert "bad" not in str(rejected)
    observed = ops.handle(_request("inspect"))
    assert observed["outcome"] == "succeeded", observed
    assert observed["components"]["configuration"] == "missing_or_invalid"
    assert adapter.manager == ManagerState.ACTIVE


def test_repair_rejects_database_inside_managed_program_tree(managed):
    import shlex
    import sqlite3

    from powercontext.paths import sqlite_url

    ops, adapter, installer = managed
    install(ops)
    path = installer.directory / "user.db"
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE user_owned(value TEXT)")
        database.execute("INSERT INTO user_owned VALUES ('retained')")
    lines = [
        line
        for line in installer.environment.read_text(encoding="utf-8").splitlines()
        if not line.startswith("POWERCONTEXT_SERVER_DATABASE_URL=")
    ]
    lines.append(f"POWERCONTEXT_SERVER_DATABASE_URL={shlex.quote(sqlite_url(path))}")
    write_protected_file(installer.environment, ("\n".join(lines) + "\n").encode())
    events = list(adapter.events)
    denied = ops.handle(_request("preflight", operation="repair", options={}))
    assert denied["error"]["code"] == "configuration_path_unsupported", denied
    assert adapter.events == events
    with sqlite3.connect(path) as database:
        assert database.execute("SELECT value FROM user_owned").fetchall() == [("retained",)]


@pytest.mark.parametrize("checkpoint", ["failed", "dispatched", "continued", "before_registration"])
def test_uninstalled_partial_install_cannot_be_revived_by_old_recovery(managed, monkeypatch, checkpoint):
    ops, adapter, _installer = managed
    request = _apply_request(_plan(ops, "install", http_port=_free_port()), "install")
    operation_id = "install"
    if checkpoint in {"dispatched", "before_registration"}:
        install_target = ops.controller.install

        def interrupted_install(**kwargs):
            if checkpoint == "dispatched":
                install_target(**kwargs)
            raise SystemExit(99)

        monkeypatch.setattr(ops.controller, "install", interrupted_install)
        with pytest.raises(SystemExit):
            ops.handle(request)
    else:
        adapter.fail_start = True
        failed = ops.handle(request)
        assert failed["outcome"] == "partial_failure", failed
        adapter.fail_start = False
        if checkpoint == "continued":
            request = _apply_request(_plan(ops, "install"), "continued")
            operation_id = "continued"

            def interrupted(message):
                if message.get("phase") == "registering":
                    raise SystemExit(99)

            with pytest.raises(SystemExit):
                ops.handle(request, emit=interrupted)
    # The shared CLI path does not update Ops' latest-operation pointer.
    ops.controller.uninstall()
    events = list(adapter.events)
    denied = ops.handle(_request("preflight", operation="install", options=request["plan"]["options"]))
    assert denied["error"]["code"] == "registration_missing", denied
    resumed = ops.handle({**request, "action": "resume", "expected_attempt": 1, "operation_id": operation_id})
    assert resumed["error"]["code"] == "registration_missing", resumed
    assert adapter.definition is None
    assert adapter.events == events


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary-path budget")
def test_unsupported_managed_path_rejects_preflight_without_creating_resources(managed):
    from dataclasses import replace

    _ops, adapter, installer = managed
    layout = replace(installer.layout, programs=installer.layout.programs.parent / ("p" * 230))
    installer = ManagedInstaller(installer.catalog, installer.spec, layout)
    target = installer.target()
    controller = ServiceController(
        adapter,
        target=ServiceTarget(target.python_executable, target.package_version, isolated_runtime=True),
        probe=_manager_probe(adapter),
        readiness_probe=_manager_probe(adapter),
    )
    ops = Ops(target, layout.state, controller=controller, installer=installer)
    result = ops.handle(_request("preflight", operation="install", options={}))
    assert result["outcome"] == "rejected", result
    assert result["error"]["code"] == "resource_path_unsupported", result
    assert not any(path.exists() for path in (layout.programs, layout.configuration, layout.state, layout.cache))
    assert adapter.events == []
