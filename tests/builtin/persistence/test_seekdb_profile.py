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

import asyncio
import os
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import cast
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import Table
from sqlalchemy.dialects.mysql import dialect as mysql_dialect
from sqlalchemy.engine import URL, make_url
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.seekdb import SeekDBConfig, SeekDBProfile
from powercontext.builtin.persistence.seekdb import profile as seekdb_profile_module


class _EmptyResult:
    def first(self):
        return None

    def scalar_one(self):
        return "powercontext"


class _TrackedConnection:
    dialect = mysql_dialect()

    async def exec_driver_sql(self, _statement: str) -> _EmptyResult:
        return _EmptyResult()


class _Begin(AbstractAsyncContextManager[_TrackedConnection]):
    async def __aenter__(self) -> _TrackedConnection:
        return _TrackedConnection()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


class _TrackedEngine:
    dialect = mysql_dialect()

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def begin(self) -> _Begin:
        return _Begin()

    def connect(self) -> _Begin:
        return _Begin()

    async def dispose(self) -> None:
        self.events.append("engine.dispose")


class _SeekDBInstance:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def connection_options(self) -> dict[str, object]:
        return {"user": "root", "unix_socket": "seekdb.sock"}

    def close(self) -> None:
        self.events.append("instance.close")


class _SeekDBModule:
    def __init__(self, instance: _SeekDBInstance, events: list[str]) -> None:
        self.instance = instance
        self.events = events

    async def aopen(self, path: str) -> _SeekDBInstance:
        self.events.append(f"aopen:{path}")
        return self.instance


async def _skip_dream_preflight(
    _engine: AsyncEngine, *, _archive_recovery: bool = False, _spawned_worker: bool = False
) -> None:
    """These profile unit tests use engine doubles; read-only preflight has integration coverage."""


class _TerminatingConnection:
    def __init__(self) -> None:
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True


def test_config_requires_an_explicit_non_empty_path() -> None:
    with pytest.raises(ValidationError, match="path"):
        SeekDBConfig.model_validate({})
    with pytest.raises(ValidationError, match="seekdb path must not be empty"):
        SeekDBConfig.model_validate({"path": ""})


def test_dialect_terminates_connections_on_close() -> None:
    connection = _TerminatingConnection()

    seekdb_profile_module.AsyncSeekDBDialect().do_close(cast(DBAPIConnection, connection))

    assert connection.terminated


@pytest.mark.parametrize("database", [None, "test", "custom"])
def test_engine_uses_the_local_socket(tmp_path, monkeypatch: pytest.MonkeyPatch, database: str | None) -> None:
    captured: dict[str, object] = {}
    expected_engine = cast(AsyncEngine, SimpleNamespace(sync_engine=_TrackedEngine([])))

    def create_engine(url: object, **options: object) -> AsyncEngine:
        captured["url"] = url
        captured.update(options)
        return expected_engine

    monkeypatch.setattr(seekdb_profile_module, "create_async_engine", create_engine)
    monkeypatch.setattr(seekdb_profile_module, "_register_seekdb_dialect", lambda: None)

    config = (
        SeekDBConfig(path=tmp_path)
        if database is None
        else SeekDBConfig(path=tmp_path, database=database, pool_size=7, max_overflow=3, pool_timeout=0.25)
    )
    engine = seekdb_profile_module._create_engine(
        config,
        {"user": "root", "unix_socket": "seekdb.sock", "database": "test", "db": "test"},
    )

    captured_url = captured["url"]
    assert isinstance(captured_url, (str, URL))
    url = make_url(captured_url)
    assert engine is expected_engine
    assert url.drivername == "mysql+aseekdb"
    assert url.username == "root"
    assert url.host == "localhost"
    assert url.database == (database or "powercontext")
    assert url.query["charset"] == "utf8mb4"
    assert captured["connect_args"] == {
        "init_command": "SET autocommit = 0",
        "unix_socket": "seekdb.sock",
    }
    assert captured["isolation_level"] == "READ COMMITTED"
    assert (captured["pool_size"], captured["max_overflow"]) == ((32, 0) if database is None else (7, 3))
    assert captured["pool_timeout"] == (30 if database is None else 0.25)
    assert captured["hide_parameters"] is True


@pytest.mark.skipif(os.name != "posix", reason="embedded seekDB runs on POSIX hosts")
def test_shared_profiles_exclude_maintenance_until_the_last_engine_closes(tmp_path, monkeypatch):
    events: list[str] = []
    module = _SeekDBModule(_SeekDBInstance(events), events)
    config = SeekDBConfig(path=tmp_path / "seekdb", database="powercontext")
    monkeypatch.setattr(seekdb_profile_module, "_load_binding", lambda: module)
    monkeypatch.setattr(seekdb_profile_module, "_create_engine", lambda *_: _TrackedEngine(events))
    monkeypatch.setattr(seekdb_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)
    monkeypatch.setattr(seekdb_profile_module, "create_tables", AsyncMock())

    async def scenario():
        async with SeekDBProfile.open(config, tables=()):
            async with SeekDBProfile.open(config, tables=()):
                pass
            with pytest.raises(MigrationError, match="migration_locked"), local_migration_lock(config.path):
                pytest.fail("A profile still has the embedded engine open")
        with local_migration_lock(config.path):
            assert events.count("instance.close") == 2

    asyncio.run(scenario())


def test_profile_closes_engine_before_instance(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        events: list[str] = []
        instance = _SeekDBInstance(events)
        module = _SeekDBModule(instance, events)
        engine = _TrackedEngine(events)

        async def create_no_tables(_connection: object, _tables: tuple[Table, ...]) -> None:
            return None

        monkeypatch.setattr(seekdb_profile_module, "_load_binding", lambda: module)
        monkeypatch.setattr(seekdb_profile_module, "_create_engine", lambda _config, _options: engine)
        monkeypatch.setattr(seekdb_profile_module, "create_tables", create_no_tables)
        monkeypatch.setattr(seekdb_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)

        async with SeekDBProfile.open(SeekDBConfig(path=tmp_path / "seekdb", database="powercontext"), tables=()):
            pass

        assert events == [f"aopen:{(tmp_path / 'seekdb').resolve()}", "engine.dispose", "instance.close"]

    asyncio.run(scenario())


def test_profile_finishes_shutdown_before_propagating_repeated_cancellation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        close_started = asyncio.Event()
        transaction_started = asyncio.Event()
        release_transaction = asyncio.Event()
        instance = _SeekDBInstance(events)
        module = _SeekDBModule(instance, events)
        engine = _TrackedEngine(events)
        original_close = AsyncDatabase.close

        async def create_no_tables(_connection: object, _tables: tuple[Table, ...]) -> None:
            return None

        async def observe_close(database: AsyncDatabase) -> None:
            close_started.set()
            await original_close(database)

        monkeypatch.setattr(seekdb_profile_module, "_load_binding", lambda: module)
        monkeypatch.setattr(seekdb_profile_module, "_create_engine", lambda _config, _options: engine)
        monkeypatch.setattr(seekdb_profile_module, "create_tables", create_no_tables)
        monkeypatch.setattr(seekdb_profile_module, "assert_dream_schema_ready", _skip_dream_preflight)
        monkeypatch.setattr(AsyncDatabase, "close", observe_close)

        context = SeekDBProfile.open(SeekDBConfig(path=tmp_path / "seekdb", database="powercontext"), tables=())
        profile = await context.__aenter__()

        async def hold_transaction() -> None:
            async with profile.database.transaction():
                events.append("transaction.active")
                transaction_started.set()
                await release_transaction.wait()
            events.append("transaction.complete")

        transaction_task = asyncio.create_task(hold_transaction())
        await transaction_started.wait()
        shutdown_task = asyncio.create_task(context.__aexit__(None, None, None))
        await close_started.wait()

        shutdown_task.cancel("first")
        await asyncio.sleep(0)
        shutdown_task.cancel("second")
        await asyncio.sleep(0)

        assert not shutdown_task.done()
        assert shutdown_task.cancelling() == 2
        assert "instance.close" not in events

        release_transaction.set()
        await transaction_task
        with pytest.raises(asyncio.CancelledError) as cancellation:
            await shutdown_task

        assert cancellation.value.args == ("first",)
        assert shutdown_task.cancelled()
        assert events == [
            f"aopen:{(tmp_path / 'seekdb').resolve()}",
            "transaction.active",
            "transaction.complete",
            "engine.dispose",
            "instance.close",
        ]

    asyncio.run(scenario())


def test_profile_closes_instance_if_open_is_cancelled_repeatedly(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        events: list[str] = []
        started = asyncio.Event()
        finish = asyncio.Event()
        instance = _SeekDBInstance(events)

        class DelayedModule:
            async def aopen(self, path: str) -> _SeekDBInstance:
                events.append(f"aopen:{path}")
                started.set()
                await finish.wait()
                return instance

        monkeypatch.setattr(seekdb_profile_module, "_load_binding", DelayedModule)

        async def open_profile() -> None:
            async with SeekDBProfile.open(SeekDBConfig(path=tmp_path / "seekdb", database="powercontext"), tables=()):
                pass

        task = asyncio.create_task(open_profile())
        await started.wait()
        task.cancel("first")
        await asyncio.sleep(0)
        task.cancel("second")
        await asyncio.sleep(0)

        assert not task.done()
        assert task.cancelling() == 2

        finish.set()
        with pytest.raises(asyncio.CancelledError) as cancellation:
            await task

        assert cancellation.value.args == ("first",)
        assert task.cancelled()
        assert events == [f"aopen:{(tmp_path / 'seekdb').resolve()}", "instance.close"]

    asyncio.run(scenario())


def test_legacy_database_probe_never_echoes_sql(monkeypatch) -> None:
    """The probe writes to stdout for nobody: maintenance owns machine-readable output."""
    seen: list[SeekDBConfig] = []

    class _Connection:
        async def exec_driver_sql(self, _statement):
            return _EmptyResult()

    @asynccontextmanager
    async def connect():
        yield _Connection()

    def create_engine(config, _options, *, database=None):
        seen.append(config)
        return SimpleNamespace(connect=connect)

    async def dispose(_engine) -> None:
        return None

    monkeypatch.setattr(seekdb_profile_module, "_create_engine", create_engine)
    monkeypatch.setattr(seekdb_profile_module, "dispose_engine", dispose)

    asyncio.run(
        seekdb_profile_module._require_explicit_legacy_database(SeekDBConfig(path=Path("/nonexistent"), echo=True), {})
    )

    assert len(seen) == 1
    assert seen[0].echo is False
