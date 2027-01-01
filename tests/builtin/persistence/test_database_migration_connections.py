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

"""Maintenance owns its backend lifetime without creating business schema."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import Connection, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.persistence import dream_schema
from powercontext.builtin.persistence.bootstrap import MissingDatabaseError
from powercontext.builtin.persistence.migrations import connections, server_readiness, startup_guard
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.oceanbase import profile as oceanbase_profile
from powercontext.builtin.persistence.seekdb import SeekDBConfig


def test_missing_seekdb_inspection_creates_no_directory_or_database(tmp_path: Path) -> None:
    path = tmp_path / "missing-parent" / "database"

    def inspect(connection: Connection | None, identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is None
        assert identity.product == "seekdb"
        assert identity.database_name == "powercontext"
        verify()
        return identity

    identity = MaintenanceConnections(SeekDBConfig(path=path)).run(inspect)
    assert len(identity.database_id) == 64
    assert not path.parent.exists()


def test_empty_seekdb_inspection_does_not_initialize_the_directory(tmp_path: Path) -> None:
    path = tmp_path / "empty-database"
    path.mkdir()
    assert (
        MaintenanceConnections(SeekDBConfig(path=path)).run(lambda connection, _identity, _verify: connection) is None
    )
    assert list(path.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory permissions are required")
@pytest.mark.parametrize("precreated", [False, True], ids=["absent", "empty"])
def test_read_only_seekdb_inspection_does_not_need_a_writable_parent(tmp_path: Path, precreated: bool) -> None:
    parent = tmp_path / "read-only-target"
    parent.mkdir()
    path = parent / "database"
    if precreated:
        path.mkdir()
    parent.chmod(0o555)

    def inspect(connection: Connection | None, identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is None
        verify()
        return identity

    try:
        identity = MaintenanceConnections(SeekDBConfig(path=path)).run(inspect)
    finally:
        parent.chmod(0o700)

    assert identity.product == "seekdb"
    assert not path.with_name(path.name + ".pc-migration.lock").exists()
    assert sorted(entry.name for entry in parent.iterdir()) == (["database"] if precreated else [])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory permissions are required")
@pytest.mark.parametrize("held", [False, True], ids=["stale-lock", "held-lock"])
def test_read_only_empty_seekdb_inspection_respects_an_existing_lock(tmp_path: Path, held: bool) -> None:
    path = tmp_path / "database"
    path.mkdir()
    lock_path = path.with_name(path.name + ".pc-migration.lock")
    with local_migration_lock(path):
        pass
    operation = Mock()

    def inspect(connection: Connection | None, identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is None
        verify()
        return identity

    tmp_path.chmod(0o555)
    try:
        if held:
            with local_migration_lock(path), pytest.raises(MigrationError) as error:
                MaintenanceConnections(SeekDBConfig(path=path)).run(operation)
            assert error.value.code == "migration_locked"
        else:
            assert MaintenanceConnections(SeekDBConfig(path=path)).run(inspect).product == "seekdb"
    finally:
        tmp_path.chmod(0o700)

    operation.assert_not_called()
    assert lock_path.exists()
    assert list(path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX nonblocking open and pipe descriptors")
@pytest.mark.parametrize("precreated", [False, True], ids=["absent", "empty"])
def test_read_only_seekdb_inspection_rejects_a_nonregular_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, precreated: bool
) -> None:
    path = tmp_path / "database"
    if precreated:
        path.mkdir()
    lock_path = path.resolve().with_name(path.name + ".pc-migration.lock")
    inspect = Mock()
    original_open = os.open

    def open_pipe(name, flags, *args, **kwargs):
        if name != lock_path:
            return original_open(name, flags, *args, **kwargs)
        assert flags & os.O_NONBLOCK
        reader, writer = os.pipe()
        os.close(writer)
        return reader

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_pipe)
        with pytest.raises(MigrationError) as error:
            MaintenanceConnections(SeekDBConfig(path=path)).run(inspect)

    assert error.value.code == "migration_lock_unsupported"
    inspect.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX advisory locks")
def test_empty_seekdb_inspection_holds_existing_lock_through_callback(tmp_path: Path) -> None:
    path = tmp_path / "empty-database"
    path.mkdir()
    with local_migration_lock(path):
        pass

    def inspect(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]) -> None:
        assert connection is None
        verify()
        with pytest.raises(MigrationError) as blocked, local_migration_lock(path):
            pytest.fail("A writer acquired the lock during the empty-target inspection")
        assert blocked.value.code == "migration_locked"

    MaintenanceConnections(SeekDBConfig(path=path)).run(inspect)
    with local_migration_lock(path):
        assert list(path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX advisory locks")
def test_seekdb_inspection_guards_target_populated_between_checks(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "database"
    path.mkdir()
    read_lock = connections.read_migration_lock

    @contextmanager
    def initialize_before_lock(target: Path, **options):
        with local_migration_lock(target):
            (target / "unknown-data").touch()
        with read_lock(target, **options):
            yield

    def check_storage(target: Path) -> bool:
        assert target == path
        with pytest.raises(MigrationError) as blocked, local_migration_lock(target):
            pytest.fail("Storage validation ran without the exclusive migration lock")
        assert blocked.value.code == "migration_locked"
        return False

    monkeypatch.setattr(connections, "read_migration_lock", initialize_before_lock)
    monkeypatch.setattr(connections.seekdb_profile, "has_native_storage", check_storage)
    inspect = Mock()
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path)).run(inspect)
    assert error.value.code == "unsupported_target"
    inspect.assert_not_called()


@pytest.mark.parametrize("writable", [False, True], ids=["inspect", "apply"])
def test_unknown_nonempty_seekdb_directory_is_not_initialized(tmp_path: Path, writable: bool) -> None:
    path = tmp_path / "unrelated-directory"
    path.mkdir()
    existing = path / "user-content.txt"
    existing.write_text("preserve", encoding="utf-8")
    operation = Mock()
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path)).run(operation, writable=writable)
    assert error.value.code == "unsupported_target"
    operation.assert_not_called()
    assert list(path.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "preserve"


@pytest.mark.parametrize(
    ("binding_version", "markers"),
    [
        ("1.4.0.post2", ("store/local/data", "store/sstable/block_file")),
        ("1.4.1.post2", ("etc/seekdb.data_version.bin", "store/sstable/meta.db")),
    ],
)
def test_seekdb_rejects_incompatible_engine_before_opening_existing_storage(
    tmp_path, monkeypatch, binding_version, markers
):
    for marker in markers:
        file = tmp_path / marker
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    binding = Mock()
    monkeypatch.setattr(connections.seekdb_profile, "_load_binding", lambda: binding)
    monkeypatch.setattr(connections.seekdb_profile, "version", lambda _name: binding_version)

    with pytest.raises(MigrationError, match="logical export/import") as error:
        MaintenanceConnections(SeekDBConfig(path=tmp_path)).run(Mock(), writable=True)
    assert error.value.code == "unsupported_target"
    binding.aopen.assert_not_called()


def test_seekdb_startup_failure_is_safe_to_report_and_releases_the_lock(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "seekdb"
    private_diagnostic = "private engine diagnostic"

    async def fail_open(_path: str):
        raise RuntimeError(private_diagnostic)

    monkeypatch.setattr(connections.seekdb_profile, "_load_binding", lambda: SimpleNamespace(aopen=fail_open))
    operation = Mock()
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path)).run(operation, writable=True)
    assert error.value.code == "backend_open_failed"
    assert "private" not in str(error.value)
    operation.assert_not_called()
    with local_migration_lock(path):
        pass


def _fake_seekdb(tmp_path: Path, monkeypatch):
    path = tmp_path / "seekdb"
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'maintenance.db'}")
    disposed = False

    def assert_locked() -> None:
        with pytest.raises(MigrationError) as error, local_migration_lock(path):
            pytest.fail("A second maintenance operation acquired the engine directory lock")
        assert error.value.code == "migration_locked"

    @event.listens_for(engine.sync_engine, "connect")
    def configure_database(connection, _record) -> None:
        connection.create_function("DATABASE", 0, lambda: "powercontext")

    @event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def translate_transaction(_connection, _cursor, statement, parameters, _context, _many):
        # This lifecycle double uses SQLite while the real adapter speaks MySQL.
        return ("BEGIN" if statement == "START TRANSACTION" else statement), parameters

    class Instance:
        def connection_options(self):
            return {}

        def close(self) -> None:
            assert disposed
            assert_locked()

    async def open_instance(_path: str):
        assert_locked()
        path.mkdir(exist_ok=True)
        return Instance()

    dispose = engine.dispose

    async def dispose_engine() -> None:
        nonlocal disposed
        assert_locked()
        await dispose()
        disposed = True

    maintained_engine = SimpleNamespace(connect=engine.connect, dispose=dispose_engine, dialect=engine.dialect)
    monkeypatch.setattr(connections.seekdb_profile, "_load_binding", lambda: SimpleNamespace(aopen=open_instance))
    monkeypatch.setattr(connections.seekdb_profile, "_create_engine", lambda _config, _options: maintained_engine)
    return path, assert_locked


def test_seekdb_lock_outlives_callback_failure_and_engine_shutdown(tmp_path: Path, monkeypatch) -> None:
    path, assert_locked = _fake_seekdb(tmp_path, monkeypatch)

    def fail(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is not None
        assert_locked()
        verify()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        MaintenanceConnections(SeekDBConfig(path=path, database="powercontext")).run(fail, writable=True)
    with local_migration_lock(path):
        pass


def test_seekdb_directory_replacement_is_rejected_before_success(tmp_path: Path, monkeypatch) -> None:
    path, _assert_locked = _fake_seekdb(tmp_path, monkeypatch)

    def replace(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is not None
        verify()
        path.rename(tmp_path / "original-directory")
        path.mkdir()

    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path, database="powercontext")).run(replace, writable=True)
    assert error.value.code == "migration_lock_lost"
    with local_migration_lock(path):
        pass


class _RemoteSession:
    def __init__(self, cluster_id: int, *, triggers_visible: bool = True) -> None:
        self.connection = Mock(spec=Connection)

        def query(statement: str):
            result = Mock()
            if "ob_compatibility_mode" in statement:
                result.first.return_value = ("ob_compatibility_mode", "MYSQL")
            elif "SELECT DATABASE()" in statement:
                result.one.return_value = ("scratch", 1002)
            elif "SCHEMA_PRIVILEGES" in statement:
                result.first.return_value = (1,) if triggers_visible else None
            elif "GV$OB_PARAMETERS" in statement:
                result.scalars.return_value.all.return_value = [str(cluster_id)]
            elif "DBA_OB_TENANTS" in statement:
                result.one.return_value = (datetime(2026, 1, 1, tzinfo=UTC), "USER")
            else:
                pytest.fail(f"Unexpected identity query: {statement}")
            return result

        self.connection.exec_driver_sql.side_effect = query

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def run_sync(self, operation):
        return operation(self.connection)


def test_startup_bounds_stalled_driver_without_dispatching_work(monkeypatch):
    class StalledSession(_RemoteSession):
        async def __aenter__(self):
            await asyncio.sleep(0)
            return self

    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
    engine = SimpleNamespace(connect=lambda: StalledSession(1), dispose=AsyncMock())
    factory = Mock(return_value=engine)
    monkeypatch.setattr(connections, "create_async_engine", factory)
    monkeypatch.setattr(startup_guard, "STARTUP_TIMEOUT_SECONDS", 0)
    operation = Mock()
    with pytest.raises(MigrationError, match="recovery_required"):
        MaintenanceConnections(config).run_startup(operation)
    operation.assert_not_called()
    engine.dispose.assert_awaited_once()
    assert factory.call_args.kwargs["connect_args"]["connect_timeout"] > 0


@pytest.mark.parametrize("stall", ["login", "inspection"])
def test_remote_server_preflight_times_out_before_opening_a_write_session(monkeypatch, stall):
    from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
    from powercontext.server.settings import ServerSettings

    class StalledSession(_RemoteSession):
        async def __aenter__(self):
            if stall == "login":
                await asyncio.sleep(0)
                pytest.fail("Startup did not bound the connection attempt")
            return self

        async def run_sync(self, operation):
            if operation is connections._maintenance_identity:
                return await super().run_sync(operation)
            await asyncio.sleep(0)
            pytest.fail("Startup did not bound inspection after login")

    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
    engine = SimpleNamespace(connect=Mock(return_value=StalledSession(1)), dispose=AsyncMock())
    factory = Mock(return_value=engine)
    monkeypatch.setattr(connections, "create_async_engine", factory)
    monkeypatch.setattr(connections, "begin_mysql_read_snapshot", AsyncMock())
    monkeypatch.setattr(connections, "_PREFLIGHT_TIMEOUT_SECONDS", 0)
    with pytest.raises(MigrationError, match=r"storage_connection_unavailable.*preflight"):
        prepare_server_storage(ServerSettings(database=config))
    engine.connect.assert_called_once()
    engine.dispose.assert_awaited_once()
    options = factory.call_args.kwargs["connect_args"]
    assert "connect_timeout" not in options
    assert "timeout" not in options.get("init_command", "").lower()


def test_remote_preflight_preserves_inner_timeout_and_leaves_regular_reads_unbounded(monkeypatch):
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
    adapter = MaintenanceConnections(config)
    driver_timeout = TimeoutError("driver timed out")
    driver = AsyncMock(side_effect=driver_timeout)
    monkeypatch.setattr(adapter, "_oceanbase", driver)
    with pytest.raises(TimeoutError) as caught:
        adapter.run(Mock(), preflight=True)
    assert caught.value is driver_timeout

    async def read(*_args, **_kwargs):
        await asyncio.sleep(0)
        return "result"

    monkeypatch.setattr(adapter, "_oceanbase", read)
    monkeypatch.setattr(connections, "_PREFLIGHT_TIMEOUT_SECONDS", 0)
    assert adapter.run(Mock()) == "result"


def test_oceanbase_write_requires_an_explicit_single_host_coordinator() -> None:
    config = OceanBaseConfig.model_validate({
        "url": "mysql+aoceanbase://probe:secret@example.invalid:2881/scratch?charset=utf8mb4"
    })
    operation = Mock()
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(config).run(operation, writable=True)
    assert error.value.code == "coordination_required"
    operation.assert_not_called()


@pytest.mark.parametrize("phase", ["preflight", "work", "guard"])
def test_remote_migration_requires_trigger_visibility_before_dispatch(monkeypatch, phase):
    sessions = iter((_RemoteSession(1, triggers_visible=phase == "guard"), _RemoteSession(1, triggers_visible=False)))
    engine = SimpleNamespace(connect=lambda: next(sessions), dispose=AsyncMock())
    monkeypatch.setattr(connections, "create_async_engine", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(connections, "begin_mysql_read_snapshot", AsyncMock())
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
    adapter = MaintenanceConnections(config)
    operation = Mock()
    with pytest.raises(MigrationError, match=r"database_access_denied.*TRIGGER"):
        if phase == "preflight":
            adapter.run(operation, preflight=True)
        else:
            adapter.run_startup(operation)
    operation.assert_not_called()


def test_oceanbase_routes_to_different_database_identity_before_write_are_rejected(tmp_path: Path, monkeypatch) -> None:
    sessions = iter((_RemoteSession(1), _RemoteSession(2)))
    engine = Mock()
    engine.connect.side_effect = lambda: next(sessions)

    async def dispose() -> None:
        pass

    engine.dispose = dispose
    monkeypatch.setattr(connections, "create_async_engine", lambda *_args, **_options: engine)
    operation = Mock()
    config = OceanBaseConfig.model_validate({
        "url": "mysql+aoceanbase://private-user:private-password@private-route:2881/scratch?charset=utf8mb4"
    })
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(config, evidence_directory=tmp_path, lock_coordination="single-host").run(
            operation, writable=True
        )
    assert error.value.code == "target_identity_unavailable"
    assert "private" not in str(error.value)
    operation.assert_not_called()


def _fake_seekdb_identity_connection(*, compatibility: object, version: str, database: object, server_uuid: object):
    """Identity double for a standalone seekdb server reached through the OceanBase URL."""
    connection = Mock(spec=Connection)

    def query(statement: str):
        result = Mock()
        if "ob_compatibility_mode" in statement:
            result.first.return_value = compatibility
        elif "SELECT VERSION()" in statement:
            result.scalar_one.return_value = version
        elif "@@server_uuid" in statement:
            result.one.return_value = (database, server_uuid)
        else:
            pytest.fail(f"Unexpected identity query: {statement}")
        return result

    connection.exec_driver_sql.side_effect = query
    return connection


def _tenant_gate_connection(*, row: tuple[str, str] | None, version: str):
    """AsyncConnection double answering the server-run tenant gate in oceanbase.profile."""

    class Result:
        def __init__(self, rows: tuple[tuple[str, ...], ...]) -> None:
            self._rows = rows

        def first(self) -> tuple[str, ...] | None:
            return self._rows[0] if self._rows else None

    class Connection:
        async def exec_driver_sql(self, statement: str, parameters: object | None = None) -> Result:
            if "ob_compatibility_mode" in statement:
                return Result(() if row is None else (row,))
            if "SELECT VERSION()" in statement:
                return Result(((version,),))
            pytest.fail(f"Unexpected tenant gate query: {statement}")

    return Connection()


def test_oceanbase_startup_validation_distinguishes_host_overrides():
    oceanbase_profile._register_official_dialect()

    def connection(host):
        url = make_url(f"mysql+aoceanbase://user@proxy:2881/powercontext?charset=utf8mb4&host={host}")
        return SimpleNamespace(
            dialect=url.get_dialect()(),
            engine=SimpleNamespace(url=url),
            exec_driver_sql=lambda _sql: SimpleNamespace(scalar_one=lambda: "powercontext"),
        )

    first, second = connection("server-a"), connection("server-b")
    assert first.dialect.create_connect_args(first.engine.url)[1]["host"] == "server-a"
    assert second.dialect.create_connect_args(second.engine.url)[1]["host"] == "server-b"
    target = BackendIdentity("oceanbase", "tenant", "powercontext")
    assert server_readiness._connection_target(first, target) != server_readiness._connection_target(second, target)


@pytest.mark.parametrize("needs_upgrade", [False, True])
def test_standalone_seekdb_reuses_only_the_admitted_instance(monkeypatch, needs_upgrade):
    from powercontext.builtin.persistence.migrations.deployment import deployment_runner
    from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
    from powercontext.server.settings import ServerSettings

    oceanbase_profile._register_official_dialect()
    url = make_url("mysql+aoceanbase://user@standalone:2881/powercontext?charset=utf8mb4")

    def connect(uuid):
        work = _fake_seekdb_identity_connection(
            compatibility=None, version="5.7.25-OceanBase seekdb-v1.4.0.0", database=url.database, server_uuid=uuid
        )
        work.dialect = url.get_dialect()()
        work.engine = SimpleNamespace(url=url)
        return work

    settings = ServerSettings(database=OceanBaseConfig.model_validate({"url": str(url)}))
    runner = deployment_runner(settings, startup=True)
    assert isinstance(runner, MySQLMigrationRunner)
    # A concurrent upgrader can finish before we acquire the guard.
    states = iter(["migration_required", "ready"] if needs_upgrade else ["ready"])
    monkeypatch.setattr(runner, "_inspect", lambda *args, **opts: SimpleNamespace(state=next(states)))

    def inspect(operation, **opts):
        work = connect("instance-a")
        return operation(work, connections._oceanbase_identity(work), lambda: None)

    monkeypatch.setattr(runner.connections, "run", inspect)
    monkeypatch.setattr(runner.connections, "run_startup", inspect)
    if runner.plan(admission_only=True).state != "ready":
        runner.upgrade_at_startup()
    assert runner.inspected_target == server_readiness._connection_target(connect("instance-a"))
    assert runner.inspected_target != server_readiness._connection_target(connect("instance-b"))


def test_standalone_seekdb_identity_uses_server_uuid_and_database_name() -> None:
    connection = _fake_seekdb_identity_connection(
        compatibility=None,
        version="5.7.25-OceanBase seekdb-v1.4.0.0",
        database="pc_test",
        server_uuid="uuid-1",
    )
    identity = connections._oceanbase_identity(connection)
    assert identity.product == "seekdb"
    assert identity.database_name == "pc_test"
    assert len(identity.database_id) == 64


def test_standalone_seekdb_identity_is_stable_and_unique_per_target() -> None:
    def identity(**overrides: object) -> BackendIdentity:
        kwargs: dict[str, object] = {
            "compatibility": None,
            "version": "5.7.25-OceanBase seekdb-v1.4.0.0",
            "database": "pc_test",
            "server_uuid": "uuid-1",
        }
        kwargs.update(overrides)
        return connections._oceanbase_identity(_fake_seekdb_identity_connection(**kwargs))

    assert identity() == identity()
    assert identity(server_uuid="uuid-2").database_id != identity().database_id
    assert identity(database="other_context").database_id != identity().database_id


def test_standalone_seekdb_identity_accepts_an_empty_compatibility_mode() -> None:
    connection = _fake_seekdb_identity_connection(
        compatibility=("ob_compatibility_mode", ""),
        version="5.7.25-OceanBase seekdb-v1.4.0.0",
        database="pc_test",
        server_uuid="uuid-1",
    )
    assert connections._oceanbase_identity(connection).product == "seekdb"


def test_empty_compatibility_seekdb_is_accepted_by_both_entry_points() -> None:
    """One input, both entries: the db-migrate identity probe and the server-run
    tenant gate (oceanbase.profile) must agree on a present-but-empty
    ob_compatibility_mode with a standalone seekdb banner."""
    compatibility = ("ob_compatibility_mode", "")
    version = "5.7.25-OceanBase seekdb-v1.4.0.0"

    identity = connections._oceanbase_identity(
        _fake_seekdb_identity_connection(
            compatibility=compatibility,
            version=version,
            database="pc_test",
            server_uuid="uuid-1",
        )
    )
    assert identity.product == "seekdb"
    assert identity.database_name == "pc_test"

    asyncio.run(oceanbase_profile._require_mysql_tenant(_tenant_gate_connection(row=compatibility, version=version)))


@pytest.mark.parametrize(
    ("database", "server_uuid"),
    [
        ("pc_test", ""),
        ("pc_test", None),
        ("", "uuid-1"),
        (None, "uuid-1"),
    ],
)
def test_standalone_seekdb_incomplete_identity_is_unavailable(database: object, server_uuid: object) -> None:
    connection = _fake_seekdb_identity_connection(
        compatibility=None,
        version="5.7.25-OceanBase seekdb-v1.4.0.0",
        database=database,
        server_uuid=server_uuid,
    )
    with pytest.raises(MigrationError) as error:
        connections._oceanbase_identity(connection)
    assert error.value.code == "target_identity_unavailable"


def test_plain_mysql_server_without_seekdb_version_is_unsupported() -> None:
    connection = _fake_seekdb_identity_connection(
        compatibility=None,
        version="8.0.36",
        database="pc_test",
        server_uuid="uuid-1",
    )
    with pytest.raises(MigrationError) as error:
        connections._oceanbase_identity(connection)
    assert error.value.code == "unsupported_target"


def test_seekdb_version_with_a_real_compatibility_mode_is_unsupported() -> None:
    connection = _fake_seekdb_identity_connection(
        compatibility=("ob_compatibility_mode", "ORACLE"),
        version="5.7.25-OceanBase seekdb-v1.4.0.0",
        database="pc_test",
        server_uuid="uuid-1",
    )
    with pytest.raises(MigrationError) as error:
        connections._oceanbase_identity(connection)
    assert error.value.code == "unsupported_target"


def _fake_oceanbase_tenant_connection(
    *, database: str, tenant_id: int, cluster_id: int, tenant_created: datetime, tenant_type: str
):
    connection = Mock(spec=Connection)

    def query(statement: str):
        result = Mock()
        if "ob_compatibility_mode" in statement:
            result.first.return_value = ("ob_compatibility_mode", "MYSQL")
        elif "SELECT DATABASE()" in statement:
            result.one.return_value = (database, tenant_id)
        elif "GV$OB_PARAMETERS" in statement:
            result.scalars.return_value.all.return_value = [str(cluster_id)]
        elif "DBA_OB_TENANTS" in statement:
            result.one.return_value = (tenant_created, tenant_type)
        else:
            pytest.fail(f"Unexpected identity query: {statement}")
        return result

    connection.exec_driver_sql.side_effect = query
    return connection


def test_oceanbase_mysql_tenant_identity_keeps_the_existing_shape() -> None:
    connection = _fake_oceanbase_tenant_connection(
        database="scratch",
        tenant_id=1002,
        cluster_id=7,
        tenant_created=datetime(2026, 1, 1, tzinfo=UTC),
        tenant_type="USER",
    )
    identity = connections._oceanbase_identity(connection)
    assert identity.product == "oceanbase"
    assert identity.database_name == "scratch"
    assert len(identity.database_id) == 64


def test_oceanbase_non_user_tenant_remains_unsupported() -> None:
    connection = _fake_oceanbase_tenant_connection(
        database="scratch",
        tenant_id=1,
        cluster_id=7,
        tenant_created=datetime(2026, 1, 1, tzinfo=UTC),
        tenant_type="SYSTEM",
    )
    with pytest.raises(MigrationError) as error:
        connections._oceanbase_identity(connection)
    assert error.value.code == "unsupported_target"


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_real_seekdb_maintenance_preserves_committed_data_without_initializing_business_tables(
    short_tmp_path: Path, caplog
) -> None:
    pytest.importorskip("pylibseekdb")
    path = short_tmp_path / "seekdb"
    adapter = MaintenanceConnections(SeekDBConfig(path=path, echo=True))
    missing = adapter.run(lambda connection, identity, _verify: (connection, identity))
    assert missing[0] is None
    assert not path.exists()

    def write(connection: Connection | None, identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is not None
        assert connection.exec_driver_sql("SHOW TABLES").all() == []
        with pytest.raises(MigrationError) as locked, local_migration_lock(path):
            pytest.fail("Another maintenance operation entered the live seekdb directory")
        assert locked.value.code == "migration_locked"
        verify()
        connection.exec_driver_sql("CREATE TABLE pc_maintenance_probe (id INT PRIMARY KEY, value VARCHAR(32))")
        connection.exec_driver_sql("INSERT INTO pc_maintenance_probe VALUES (1, 'preserved')")
        connection.commit()
        verify()
        return identity

    written = adapter.run(write, writable=True)

    def read(connection: Connection | None, identity: BackendIdentity, verify: Callable[[], None]):
        assert connection is not None
        verify()
        assert connection.exec_driver_sql("SHOW TABLES").all() == [("pc_maintenance_probe",)]
        assert (
            connection.exec_driver_sql("SELECT value FROM pc_maintenance_probe WHERE id = 1").scalar_one()
            == "preserved"
        )
        return identity

    assert adapter.run(read) == written == missing[1]
    assert "preserved" not in caplog.text


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_real_seekdb_maintenance_excludes_another_process_and_reopens_after_release(short_tmp_path: Path) -> None:
    pytest.importorskip("pylibseekdb")
    path = short_tmp_path / "seekdb"
    ready = short_tmp_path / "owner-ready"
    owner_log = short_tmp_path / "owner-stderr.log"

    def owner_diagnostic() -> str:
        with owner_log.open("rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 16_384))
            return log.read().decode("utf-8", errors="replace")

    code = """
from pathlib import Path
import sys
from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
from powercontext.builtin.persistence.seekdb import SeekDBConfig

# Startup diagnostics must not block readiness even if no reader is attached.
sys.stderr.write("startup diagnostic\\n" * 65_536)
sys.stderr.flush()

def own(connection, identity, verify):
    verify()
    connection.exec_driver_sql("CREATE TABLE pc_lock_probe (id INT PRIMARY KEY, value VARCHAR(32))")
    connection.exec_driver_sql("INSERT INTO pc_lock_probe VALUES (1, 'preserved')")
    connection.commit()
    Path(sys.argv[2]).write_text("ready", encoding="utf-8")
    sys.stdin.read()
    verify()

MaintenanceConnections(SeekDBConfig(path=Path(sys.argv[1]))).run(own, writable=True)
"""
    with owner_log.open("w", encoding="utf-8") as log:
        # Native startup can emit more stderr than an unread pipe can hold.
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(path), str(ready)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            text=True,
        )
        try:
            deadline = time.monotonic() + 60
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists(), f"The isolated seekdb owner did not become ready\n{owner_diagnostic()}"
            alias = short_tmp_path / "seekdb-alias"
            alias.symlink_to(path, target_is_directory=True)
            operation = Mock()
            with pytest.raises(MigrationError) as locked:
                MaintenanceConnections(SeekDBConfig(path=alias)).run(operation, writable=True)
            assert locked.value.code == "migration_locked"
            operation.assert_not_called()
        finally:
            try:
                process.communicate(input="", timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=10)
                pytest.fail(
                    f"The isolated seekdb owner did not release its maintenance resources\n{owner_diagnostic()}"
                )
            assert process.returncode == 0, owner_diagnostic()

    def read(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]) -> str:
        assert connection is not None
        verify()
        return connection.exec_driver_sql("SELECT value FROM pc_lock_probe WHERE id = 1").scalar_one()

    assert MaintenanceConnections(SeekDBConfig(path=path)).run(read) == "preserved"


@pytest.mark.skipif(
    not os.environ.get("POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL"),
    reason="dedicated real OceanBase target not configured",
)
def test_real_oceanbase_single_host_coordinator_excludes_other_maintenance_and_survives_commit(tmp_path: Path) -> None:
    """Run maintenance only on one host and evidence directory, without business DDL."""
    value = os.environ["POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL"]
    url = make_url(value)
    assert url.database and url.database.startswith("pc_migration_probe_"), (
        "Only a dedicated scratch database is allowed"
    )
    config = OceanBaseConfig.model_validate({"url": value})
    adapter = MaintenanceConnections(config, evidence_directory=tmp_path, lock_coordination="single-host")
    identity = adapter.run(lambda _connection, target, _verify: target)
    assert identity.product == "oceanbase"
    assert identity.database_name == url.database

    def diagnostic(error: MigrationError) -> str:
        details = f"code={error.code}: {error}"
        cause = error.__cause__
        if cause is not None:
            details += f"; cause={type(cause).__name__}: {cause}"
        for secret in (value, url.render_as_string(hide_password=False), url.password):
            if secret:
                details = details.replace(secret, "[redacted]")
        return details

    def maintain(connection: Connection | None, target: BackendIdentity, verify: Callable[[], None]) -> BackendIdentity:
        assert connection is not None
        assert target == identity
        verify()
        contender = MaintenanceConnections(config, evidence_directory=tmp_path, lock_coordination="single-host")
        operation = Mock()
        with ThreadPoolExecutor(max_workers=1) as executor:
            attempt = executor.submit(contender.run, operation, writable=True)
            with pytest.raises(MigrationError) as locked:
                attempt.result(timeout=30)
        assert locked.value.code == "migration_locked", diagnostic(locked.value)
        operation.assert_not_called()
        connection.commit()
        verify()
        assert connection.exec_driver_sql("SELECT DATABASE()").scalar_one() == target.database_name
        return target

    assert adapter.run(maintain, writable=True) == identity

    def reacquire(
        connection: Connection | None, target: BackendIdentity, verify: Callable[[], None]
    ) -> BackendIdentity:
        assert connection is not None
        verify()
        connection.commit()
        verify()
        return target

    assert adapter.run(reacquire, writable=True) == identity


def test_seekdb_legacy_database_refusal_is_a_maintenance_error(tmp_path: Path, monkeypatch) -> None:
    path, _assert_locked = _fake_seekdb(tmp_path, monkeypatch)

    async def refuse(_config, _options) -> None:
        from powercontext.builtin.persistence.seekdb import LegacySeekDBDatabaseError

        raise LegacySeekDBDatabaseError(path)

    monkeypatch.setattr(connections.seekdb_profile, "_require_explicit_legacy_database", refuse)

    def unexpected(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]):
        pytest.fail("An expected legacy refusal must not run the maintenance operation")

    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path)).run(unexpected, writable=True)
    assert error.value.code == "explicit_database_required"
    assert "POWERCONTEXT_SERVER_DATABASE_DATABASE" in str(error.value)


@pytest.mark.parametrize(
    ("error_factory", "code"),
    [
        (
            lambda: connections.DatabaseAccessError("custom-db", "CREATE DATABASE IF NOT EXISTS `custom-db`"),
            "database_access_denied",
        ),
        (
            lambda: connections.DatabaseCreationError("custom-db", "CREATE DATABASE IF NOT EXISTS `custom-db`"),
            "database_creation_required",
        ),
    ],
)
def test_seekdb_provisioning_failure_is_a_maintenance_error(tmp_path: Path, monkeypatch, error_factory, code) -> None:
    path, _assert_locked = _fake_seekdb(tmp_path, monkeypatch)

    async def refuse(*_args, **_options):
        raise error_factory()

    monkeypatch.setattr(connections, "ensure_database", refuse)

    def unexpected(connection: Connection | None, _identity: BackendIdentity, verify: Callable[[], None]):
        pytest.fail("a provisioning failure must not run the maintenance operation")

    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path, database="custom-db")).run(unexpected, writable=True)
    assert error.value.code == code
    assert "administrator" in str(error.value)


@pytest.mark.parametrize(
    ("error_factory", "code"),
    [
        (lambda: MissingDatabaseError("custom-db"), "database_missing"),
        (
            lambda: connections.DatabaseAccessError("custom-db", "CREATE DATABASE IF NOT EXISTS `custom-db`"),
            "database_access_denied",
        ),
    ],
)
def test_seekdb_read_only_inspection_reports_selected_database_error(
    tmp_path: Path, monkeypatch, error_factory, code
) -> None:
    path, _assert_locked = _fake_seekdb(tmp_path, monkeypatch)
    path.mkdir()
    (path / "fixture").touch()
    monkeypatch.setattr(connections.seekdb_profile, "has_native_storage", lambda _path: True)

    async def refuse(_engine, *, name: str) -> None:
        assert name == "custom-db"
        raise error_factory()

    monkeypatch.setattr(connections, "require_existing_database", refuse)
    operation = Mock()
    with pytest.raises(MigrationError) as error:
        MaintenanceConnections(SeekDBConfig(path=path, database="custom-db")).run(operation)
    assert error.value.code == code
    assert "custom-db" in str(error.value)
    operation.assert_not_called()


def _statement_snapshot_adapter(target):
    engine = create_async_engine(f"sqlite+aiosqlite:///{target}")

    class NativeReadConnection:
        dialect = SimpleNamespace(name="mysql")

        def __init__(self):
            self.connection = engine.connect()

        async def __aenter__(self):
            await self.connection.__aenter__()
            return self

        async def __aexit__(self, *args):
            return await self.connection.__aexit__(*args)

        async def exec_driver_sql(self, statement):
            translated = {
                "START TRANSACTION WITH CONSISTENT SNAPSHOT": "BEGIN",
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ": "SELECT 1",
                "START TRANSACTION": "SELECT 1",
            }.get(statement, statement)
            return await self.connection.exec_driver_sql(translated)

        async def run_sync(self, operation, *args, **kwargs):
            return await self.connection.run_sync(operation, *args, **kwargs)

        async def invalidate(self):
            await self.connection.invalidate()

    @event.listens_for(engine.sync_engine, "connect")
    def database_name(connection, _record):
        connection.create_function("DATABASE", 0, lambda: "test")

    @event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def ordinary_transaction(_connection, _cursor, statement, parameters, _context, _many):
        # An ordinary READ COMMITTED transaction does not pin a snapshot.
        return ("SELECT 1" if statement == "START TRANSACTION" else statement), parameters

    return SimpleNamespace(connect=NativeReadConnection, dispose=engine.dispose)


@pytest.mark.parametrize("entry", ["profile", "oceanbase", "seekdb"])
def test_native_read_admission_keeps_one_snapshot(tmp_path, monkeypatch, entry):
    # A real SQLite WAL file models MySQL READ COMMITTED's statement snapshots.
    # Only the connection/protocol boundary is substituted; the native E2E
    # suite proves these semantics on OceanBase and embedded seekDB themselves.
    target = tmp_path / "read-consistency.db"
    with sqlite3.connect(target) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE snapshot_values (value INTEGER NOT NULL)")
        writer.execute("INSERT INTO snapshot_values VALUES (1)")
    adapter = _statement_snapshot_adapter(target)

    def read_twice(connection, *_args, **_kwargs):
        first = connection.exec_driver_sql("SELECT value FROM snapshot_values").scalar_one()
        with sqlite3.connect(target) as writer:
            writer.execute("UPDATE snapshot_values SET value=2")
        second = connection.exec_driver_sql("SELECT value FROM snapshot_values").scalar_one()
        assert (first, second) == (1, 1)

    if entry == "profile":
        monkeypatch.setattr(dream_schema, "check_dream_schema", read_twice)
        try:
            asyncio.run(dream_schema.assert_dream_schema_ready(adapter))
        finally:
            asyncio.run(adapter.dispose())
    elif entry == "oceanbase":
        monkeypatch.setattr(connections, "create_async_engine", lambda *_args, **_kwargs: adapter)
        monkeypatch.setattr(
            connections, "_maintenance_identity", lambda _connection: BackendIdentity("oceanbase", "isolated", "test")
        )
        config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
        MaintenanceConnections(config).run(read_twice)
    else:
        path = tmp_path / "seekdb"
        path.mkdir()
        (path / "fixture").touch()

        async def open_instance(_path):
            return SimpleNamespace(connection_options=lambda: {}, close=lambda: None)

        monkeypatch.setattr(connections.seekdb_profile, "has_native_storage", lambda _path: True)
        monkeypatch.setattr(connections.seekdb_profile, "_load_binding", lambda: SimpleNamespace(aopen=open_instance))
        monkeypatch.setattr(connections.seekdb_profile, "_create_engine", lambda *_args: adapter)
        MaintenanceConnections(SeekDBConfig(path=path, database="test")).run(read_twice)
    with sqlite3.connect(target) as writer:
        assert writer.execute("SELECT value FROM snapshot_values").fetchone() == (2,)
