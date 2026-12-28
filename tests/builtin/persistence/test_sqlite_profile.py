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
import sqlite3
import sys
from functools import partial
from importlib.machinery import ModuleSpec
from threading import Event as ThreadEvent
from types import SimpleNamespace
from typing import cast

import aiosqlite
import anyio
import pytest
from pydantic import ValidationError
from sqlalchemy import Connection as SyncConnection
from sqlalchemy import create_engine, event, func, insert, select, text
from sqlalchemy.exc import IntegrityError, OperationalError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import QueuePool

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.migrations.vector_profile import load_sqlite_vector_extension
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite import profile as sqlite_profile
from powercontext.builtin.persistence.tables import (
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACTS_TABLE,
    SHARED_TABLES,
)


@pytest.mark.parametrize("connection_kind", ["profile", "migration-sync", "migration-async"])
def test_sqlite_vector_extension_loads_from_package(monkeypatch, connection_kind) -> None:
    import sqlite_vec

    expected_path = sqlite_vec.loadable_path()
    monkeypatch.delitem(sys.modules, "sqlite_vec")
    assert sqlite_profile.sqlite_vec_loadable_path() == expected_path

    create = "CREATE VIRTUAL TABLE vectors USING vec0(embedding float[2])"
    insert_vector = "INSERT INTO vectors(rowid, embedding) VALUES (1, '[1, 0]')"
    nearest = "SELECT rowid FROM vectors WHERE embedding MATCH '[1, 0]' AND k = 1"

    def check_vectors(connection: SyncConnection) -> None:
        connection.exec_driver_sql(create)
        connection.exec_driver_sql(insert_vector)
        assert connection.exec_driver_sql(nearest).scalar_one() == 1
        with pytest.raises(OperationalError, match="not authorized"):
            connection.exec_driver_sql("SELECT load_extension(?)", (expected_path,))

    if connection_kind == "migration-sync":
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                load_sqlite_vector_extension(connection)
                check_vectors(connection)
        finally:
            engine.dispose()
        return

    async def scenario() -> None:
        async with (
            SQLiteProfile.open(
                SQLiteConfig(), tables=(), load_vector_extension=connection_kind == "profile"
            ) as profile,
            profile.database.transaction() as connection,
        ):
            if connection_kind == "migration-async":
                await connection.run_sync(load_sqlite_vector_extension)
            await connection.run_sync(check_vectors)

    asyncio.run(scenario())


def test_sqlite_vector_extension_honors_already_loaded_path(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "sqlite_vec", SimpleNamespace(loadable_path=lambda: "custom-vec0"))

    assert sqlite_profile.sqlite_vec_loadable_path() == "custom-vec0"


def test_sqlite_vector_extension_without_filesystem_spec_uses_package(monkeypatch) -> None:
    import sqlite_vec

    monkeypatch.delitem(sys.modules, "sqlite_vec")
    monkeypatch.setattr(sqlite_profile, "find_spec", lambda name: ModuleSpec(name, loader=None))

    assert sqlite_profile.sqlite_vec_loadable_path() == sqlite_vec.loadable_path()


@pytest.mark.parametrize("existing", (False, True))
@pytest.mark.parametrize("version", ((3, 34, 1), (3, 37, 2)))
def test_unsupported_sqlite_is_rejected_without_changing_storage(tmp_path, monkeypatch, existing, version) -> None:
    database = tmp_path / "legacy.db"
    if existing:
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE preserved (value TEXT)")
            connection.execute("INSERT INTO preserved VALUES ('keep')")
    before = database.read_bytes() if existing else None
    # Simulate the linked-library version; the test host still runs its installed SQLite.
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    monkeypatch.setattr(sqlite3, "sqlite_version", ".".join(map(str, version)))

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{database}")
        with pytest.raises(PersistenceError, match=r"SQLite 3\.38\.0.*this Python uses SQLite"):
            async with SQLiteProfile.open(config, tables=SHARED_TABLES):
                pytest.fail("Unsupported SQLite must not accept database operations")

    asyncio.run(scenario())
    assert (database.read_bytes() if database.exists() else None) == before


@pytest.mark.parametrize("read_only", [False, True])
def test_failed_sqlite_open_drains_its_worker_before_reporting_the_error(tmp_path, monkeypatch, read_only) -> None:
    path = tmp_path / "unavailable.db"
    if not read_only:
        path.mkdir()
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}")
    release = ThreadEvent()
    stopping = []
    original_stop = aiosqlite.Connection.stop

    def delayed_stop(driver):
        # Hold the real worker at shutdown so a failed open cannot win the race
        # with its final event-loop callback.
        driver._tx.put_nowait((None, lambda: release.wait(2)))
        asyncio.get_running_loop().call_later(0.02, release.set)
        future = original_stop(driver)
        if future is not None:
            stopping.append(future)
        return future

    monkeypatch.setattr(aiosqlite.Connection, "stop", delayed_stop)

    async def scenario() -> None:
        try:
            with pytest.raises(OperationalError, match="unable to open database file"):
                opened = SQLiteProfile.open_readonly(config) if read_only else SQLiteProfile.open(config, tables=())
                async with opened:
                    pytest.fail("Unavailable storage must not be opened")
            assert stopping, "failed open did not expose a worker shutdown waiter"
            assert all(future.done() for future in stopping), "open returned before its worker finished stopping"
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*stopping), timeout=2)

    asyncio.run(scenario())
    assert path.is_dir() if not read_only else not path.exists()


def test_sqlite_worker_start_failure_is_reported_without_waiting_for_shutdown(tmp_path, monkeypatch) -> None:
    message = "SQLite worker unavailable"

    def unavailable_thread(_thread) -> None:
        raise RuntimeError(message)

    monkeypatch.setattr(aiosqlite.core.Thread, "start", unavailable_thread)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match=message):
            async with SQLiteProfile.open(SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"), tables=()):
                pytest.fail("Unavailable worker must not open storage")

    asyncio.run(scenario())
    assert not (tmp_path / "worker.db").exists()


def test_sqlite_stop_waiters_finish_when_another_waiter_is_cancelled(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'stop.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile, profile.database.engine.connect() as connection:
            driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
            entered = ThreadEvent()
            release = ThreadEvent()

            def hold_worker() -> None:
                entered.set()
                assert release.wait(5)

            blocked = asyncio.create_task(driver._execute(hold_worker))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                first, second = driver.stop(), driver.stop()
                assert first is not None and second is not None
                first.cancel()
                release.set()
                await asyncio.wait_for(blocked, 2)
                await asyncio.wait_for(second, 2)
                assert not second.cancelled()
            finally:
                release.set()
                await asyncio.gather(blocked, return_exceptions=True)
                await connection.invalidate()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["rollback", "close"])
def test_transaction_finishes_cleanup_before_propagating_repeated_cancellation(tmp_path, monkeypatch, phase) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cleanup.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            database = profile.database
            pool = cast(QueuePool, database.engine.pool)
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

            async def operation() -> None:
                async with database.transaction() as connection:
                    if phase == "rollback":
                        driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                        original_rollback = driver.rollback

                        async def delayed_rollback() -> None:
                            if not cleaning.is_set():
                                cleaning.set()
                                await release.wait()
                            await original_rollback()

                        monkeypatch.setattr(driver, "rollback", delayed_rollback)
                    else:
                        original_close = AsyncConnection.close

                        async def delayed_close(closing: AsyncConnection) -> None:
                            if closing is connection:
                                cleaning.set()
                                await release.wait()
                            await original_close(closing)

                        monkeypatch.setattr(AsyncConnection, "close", delayed_close)
                    await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")
                    entered.set()
                    await asyncio.Event().wait()

            pending = asyncio.create_task(operation())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                pending.cancel()
                await asyncio.wait_for(cleaning.wait(), 2)
                pending.cancel()
                done, _ = await asyncio.wait({pending}, timeout=0.02)
                assert not done, "cancellation returned before transaction cleanup finished"
                assert pool.checkedout() == 1
                assert database._active_transactions == 1
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 2)
            assert pending.cancelled()
            assert pool.checkedout() == 0
            async with database.transaction() as connection:
                assert (await connection.exec_driver_sql("SELECT count(*) FROM probe")).scalar_one() == 0

    asyncio.run(scenario())


def test_shared_transaction_keeps_its_lock_until_cancelled_rollback_finishes(monkeypatch) -> None:
    async def scenario() -> None:
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        contender_started, contender_entered = asyncio.Event(), asyncio.Event()
        async with SQLiteProfile.open(SQLiteConfig(), tables=()) as profile:
            database = profile.database
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

            async def operation() -> None:
                async with database.transaction() as connection:
                    async with database.transaction() as nested:
                        assert nested is connection
                        await nested.exec_driver_sql("INSERT INTO probe VALUES (1)")
                    driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                    original = driver.rollback

                    async def delayed_rollback() -> None:
                        if not cleaning.is_set():
                            cleaning.set()
                            await release.wait()
                        await original()

                    monkeypatch.setattr(driver, "rollback", delayed_rollback)
                    entered.set()
                    await asyncio.Event().wait()

            async def contender() -> None:
                contender_started.set()
                async with database.transaction() as connection:
                    contender_entered.set()
                    assert (await connection.exec_driver_sql("SELECT count(*) FROM probe")).scalar_one() == 0
                    await connection.exec_driver_sql("INSERT INTO probe VALUES (2)")

            pending = asyncio.create_task(operation())
            competing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                pending.cancel()
                await asyncio.wait_for(cleaning.wait(), 2)
                competing = asyncio.create_task(contender())
                await asyncio.wait_for(contender_started.wait(), 2)
                pending.cancel()
                done, _ = await asyncio.wait({competing}, timeout=0.02)
                assert not done
                assert not contender_entered.is_set()
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 2)
            assert pending.cancelled()
            assert competing is not None
            await asyncio.wait_for(competing, 2)
            async with database.transaction() as connection:
                assert (await connection.exec_driver_sql("SELECT value FROM probe")).scalar_one() == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["body", "sql"])
def test_repeated_transaction_cancellation_does_not_exhaust_the_pool(tmp_path, monkeypatch, phase) -> None:
    monkeypatch.setattr(
        sqlite_profile,
        "create_async_engine",
        partial(create_async_engine, pool_size=1, max_overflow=0, pool_timeout=0.5),
    )

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'repeated.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            database = profile.database
            pool = cast(QueuePool, database.engine.pool)
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")
            for _ in range(10):
                entered = asyncio.Event()
                release = ThreadEvent()

                async def operation(entered: asyncio.Event = entered, release: ThreadEvent = release) -> None:
                    async with database.transaction() as connection:
                        await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")
                        if phase == "sql":
                            driver = cast(
                                aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection
                            )
                            loop = asyncio.get_running_loop()

                            def wait_for_release() -> int:
                                loop.call_soon_threadsafe(entered.set)
                                assert release.wait(5)
                                return 1

                            await driver.create_function("wait_for_release", 0, wait_for_release)
                            await connection.exec_driver_sql("SELECT wait_for_release()")
                        else:
                            entered.set()
                            await asyncio.Event().wait()

                try:
                    async with anyio.create_task_group() as group:
                        group.start_soon(operation)
                        await asyncio.wait_for(entered.wait(), 2)
                        group.cancel_scope.cancel()
                        release.set()
                finally:
                    release.set()
                assert pool.checkedout() == 0
                await asyncio.wait_for(database.ping(), 2)
                async with database.transaction() as connection:
                    assert (await connection.exec_driver_sql("SELECT count(*) FROM probe")).scalar_one() == 0

    asyncio.run(scenario())


def test_cancelled_checkout_does_not_keep_the_only_pool_slot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        sqlite_profile,
        "create_async_engine",
        partial(create_async_engine, pool_size=1, max_overflow=0, pool_timeout=0.5),
    )

    async def scenario() -> None:
        entered = asyncio.Event()
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'checkout.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            database = profile.database
            pool = cast(QueuePool, database.engine.pool)

            async def blocked_checkout() -> None:
                entered.set()
                async with database.transaction():
                    pytest.fail("the held pool slot was unexpectedly available")

            async with database.transaction():
                pending = asyncio.create_task(blocked_checkout())
                await asyncio.wait_for(entered.wait(), 2)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 2)
                assert pool.checkedout() == 1
            assert pool.checkedout() == 0
            await asyncio.wait_for(database.ping(), 2)

    asyncio.run(scenario())


def test_cancelled_sqlite_connection_initialization_does_not_leave_a_worker_running(tmp_path) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        driver: aiosqlite.Connection | None = None
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'initialization.db'}")

        async def hold_admission(connection) -> None:
            nonlocal driver
            driver = connection
            entered.set()
            await release.wait()

        def hold_new_connection(dbapi_connection, _record) -> None:
            dbapi_connection.run_async(hold_admission)

        try:
            async with SQLiteProfile.open(config, tables=()) as profile:
                database = profile.database
                event.listen(database.engine.sync_engine, "connect", hold_new_connection)
                try:
                    # Occupy the warm connection so this checkout creates a real
                    # driver, then cancel before the pool finishes admitting it.
                    async with database.transaction():

                        async def operation() -> None:
                            async with database.statistics_transaction(30):
                                pytest.fail("Cancelled connection initialization reached the transaction")

                        pending = asyncio.create_task(operation())
                        try:
                            await asyncio.wait_for(entered.wait(), 5)
                            pending.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await pending
                        finally:
                            pending.cancel()
                            await asyncio.gather(pending, return_exceptions=True)
                finally:
                    event.remove(database.engine.sync_engine, "connect", hold_new_connection)
                await database.ping()
            assert driver is not None
            await asyncio.to_thread(driver._thread.join, 2)
            assert not driver._thread.is_alive(), "Cancelled initialization left SQLite's worker running"
        finally:
            release.set()
            if driver is not None:
                # A regression must report the orphan without keeping pytest alive.
                await driver.close()
                await asyncio.to_thread(driver._thread.join, 2)

    asyncio.run(scenario())


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "memory"])
def test_interrupted_write_cannot_commit_earlier_work(tmp_path, in_memory) -> None:
    """An interrupted write rolls SQLite's whole native transaction back.

    SQLite discards the entire transaction when an INSERT, UPDATE or DELETE is
    interrupted, so a caller that catches the error and keeps writing must not
    be able to commit the later work on top of that rollback.
    """

    release = ThreadEvent()

    async def scenario() -> None:
        url = "sqlite+aiosqlite:///:memory:" if in_memory else f"sqlite+aiosqlite:///{tmp_path / 'atomicity.db'}"

        def slow(value: int) -> int:
            release.wait(10)
            return value

        async with SQLiteProfile.open(SQLiteConfig(url=url), tables=()) as profile:
            database = profile.database
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

            try:
                async with database.transaction() as connection:
                    await connection.exec_driver_sql("INSERT INTO probe VALUES (3)")
                    driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                    await driver.create_function("slow", 1, slow)
                    try:
                        async with asyncio.timeout(0.5):
                            await connection.exec_driver_sql("UPDATE probe SET value = slow(value)")
                    except TimeoutError:
                        release.set()
                    await connection.exec_driver_sql("INSERT INTO probe VALUES (4)")
            except PendingRollbackError:
                pass
            else:
                pytest.fail("an interrupted transaction committed instead of failing")

            async with database.transaction() as connection:
                rows = (await connection.exec_driver_sql("SELECT value FROM probe")).fetchall()
                assert [row[0] for row in rows] == []

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_interrupt_marked_outside_the_transaction_does_not_fail_it(tmp_path) -> None:
    """A mark left by a statement outside transaction() must not fail a later one.

    The usage recorder owns its own transaction and never passes through
    ``AsyncDatabase.transaction()``, so a mark an interrupt left on that pooled
    connection survives until another transaction picks the connection up. That
    later transaction has nothing to do with the interrupt and must commit.
    """

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'stale-mark.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            database = profile.database
            async with database.engine.connect() as connection:
                connection.info["_powercontext_sqlite_interrupted"] = True
            async with database.transaction() as connection:
                await connection.exec_driver_sql("SELECT 1")

    asyncio.run(scenario())


def test_invalidated_connection_still_reaches_transaction_cleanup() -> None:
    """Cleanup must not read ``connection.info`` directly.

    A cancelled statement can invalidate the connection through SQLAlchemy's
    normal path, and from then on ``connection.info`` raises
    PendingRollbackError. Reading it inside the failure path skipped the rest of
    the cleanup and left the transaction counted as active, which also kept
    database shutdown from finishing.
    """

    class Boom(Exception):
        pass

    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        database = AsyncDatabase.attach(engine)
        try:
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

            async def operation() -> None:
                async with database.transaction() as connection:
                    await connection.invalidate()
                    raise Boom

            with pytest.raises(Boom):
                await operation()

            assert database._active_transactions == 0
            await asyncio.wait_for(database.close(), 5)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_invalidated_connection_preserves_the_original_cancellation() -> None:
    """A cancelled statement must still surface as cancellation.

    Once the connection is invalidated, reading ``connection.info`` raises
    PendingRollbackError. Cleanup must not turn that into the caller's error:
    the operation was cancelled, and the caller has to see that.
    """

    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        database = AsyncDatabase.attach(engine)
        try:
            async with database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")

            async def operation() -> None:
                async with database.transaction() as connection:
                    await connection.invalidate()
                    raise asyncio.CancelledError

            task = asyncio.create_task(operation())
            with pytest.raises(asyncio.CancelledError):
                await task

            assert database._active_transactions == 0
            await asyncio.wait_for(database.close(), 5)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_marker_recorded_during_commit_does_not_survive_the_transaction(tmp_path) -> None:
    """The interruption check runs before COMMIT.

    A mark recorded while the commit is still in flight therefore lands after
    that check, and has to be cleared on the way out -- otherwise the next
    borrower of this pooled connection inherits an interrupt that was never
    theirs.
    """

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'commit-mark.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            database = profile.database

            def plant_mark(connection: SyncConnection) -> None:
                connection.info["_powercontext_sqlite_interrupted"] = True

            event.listen(database.engine.sync_engine, "commit", plant_mark)
            try:
                async with database.transaction() as connection:
                    await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")
            finally:
                event.remove(database.engine.sync_engine, "commit", plant_mark)

            async with database.engine.connect() as connection:
                assert "_powercontext_sqlite_interrupted" not in connection.info

            async with database.transaction() as connection:
                await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")

    asyncio.run(scenario())


def test_sqlite_config_requires_the_async_dialect() -> None:
    with pytest.raises(ValidationError, match=r"sqlite\+aiosqlite"):
        SQLiteConfig(url="sqlite:///:memory:")


@pytest.mark.parametrize(
    "url",
    [
        "sqlite+aiosqlite:///:memory:",
        "sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared&uri=true",
        "sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared&uri=1",
        "sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared&uri=yes",
        "sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared&uri=on",
        "sqlite+aiosqlite:///file::memory:?cache=shared&uri=true",
        "sqlite+aiosqlite:///file:%3Amemory%3A?cache=shared&uri=true",
        "sqlite+aiosqlite:///file:%3Amemory%3A%00tail?uri=true",
        "sqlite+aiosqlite:///file:deployment?mode=memory%2500tail&uri=true",
        "sqlite+aiosqlite:///file:deployment?mode%2500tail=memory&uri=true",
        "sqlite+aiosqlite:///file:deployment?mode=rwc&mode%2500tail=memory&uri=true",
        "sqlite+aiosqlite:///file:deployment?vfs=memdb&uri=true",
    ],
)
def test_sqlite_config_recognizes_memory_urls(url: str) -> None:
    config = SQLiteConfig(url=url)
    assert config.is_in_memory
    assert not config.is_persistent


@pytest.mark.parametrize("uri", ["", "&uri=false", "&uri=0", "&uri=no", "&uri=off"])
def test_sqlite_config_does_not_treat_uri_like_filename_as_memory_without_uri_mode(uri: str) -> None:
    assert not SQLiteConfig(url=f"sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared{uri}").is_in_memory


@pytest.mark.parametrize(
    "filename",
    [
        "FILE:deployment?mode=memory",
        " file:deployment?mode=memory",
        "file::mem\nory:",
        "file:deployment?mode=memory&mode%2500tail=rwc",
    ],
)
def test_sqlite_config_preserves_persistent_targets(filename: str) -> None:
    separator = "&" if "?" in filename else "?"
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{filename}{separator}uri=true")
    assert config.is_persistent
    assert not config.is_in_memory


@pytest.mark.parametrize("uri", ["file:?uri=true", "file:?cache=shared&uri=true", "file:%00tail?uri=true"])
def test_temporary_sqlite_database_is_connection_local_and_not_persistent(uri: str) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{uri}")
        assert not config.is_in_memory
        assert not config.is_persistent
        async with SQLiteProfile.open(config, tables=()) as profile:
            async with profile.database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER)")
                await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")
            async with profile.database.transaction() as connection:
                assert (await connection.exec_driver_sql("SELECT value FROM probe")).scalar_one() == 1
        async with (
            SQLiteProfile.open(config, tables=()) as reopened,
            reopened.database.transaction() as connection,
        ):
            assert (
                await connection.exec_driver_sql("SELECT count(*) FROM sqlite_master WHERE name = 'probe'")
            ).scalar_one() == 0

    asyncio.run(scenario())


def test_sqlite_profile_creates_a_missing_database_directory(tmp_path) -> None:
    async def scenario() -> None:
        database = tmp_path / "nested" / "powercontext.db"
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            tables=SHARED_TABLES,
        ):
            assert database.is_file()

    asyncio.run(scenario())


def test_sqlite_pragmas_enforce_lineage_source_foreign_keys() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                assert await connection.scalar(select(func.sqlite_version())) is not None
                pragma = await connection.exec_driver_sql("PRAGMA foreign_keys")
                assert int(pragma.scalar() or 0) == 1
                await connection.execute(
                    insert(ARTIFACTS_TABLE).values(
                        scope_id="scope",
                        family="memory",
                        artifact_id="memory-1",
                        revision=1,
                        content=b"{}",
                    )
                )

            with pytest.raises(IntegrityError):
                async with profile.database.transaction() as connection:
                    await connection.execute(
                        insert(ARTIFACT_LINEAGE_SOURCES_TABLE).values(
                            scope_id="scope",
                            family="memory",
                            artifact_id="memory-1",
                            revision=1,
                            ordinal=0,
                            source_type="content",
                            source_id="missing",
                        )
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("statement", "parameters", "error_type", "message"),
    [
        pytest.param("INSERT INTO probe VALUES (?)", (1,), IntegrityError, "UNIQUE constraint failed", id="execute"),
        pytest.param(
            "INSERT INTO probe VALUES (?)", [(1,), (1,)], IntegrityError, "UNIQUE constraint failed", id="executemany"
        ),
        # A decoding failure leaves a native statement active even on Python
        # versions that already clear it after a duplicate-key error.
        pytest.param("SELECT CAST(x'ff' AS TEXT)", (), OperationalError, "Could not decode", id="fetchall"),
    ],
)
def test_failed_statement_collection_does_not_block_another_writer(
    tmp_path, statement, parameters, error_type, message
) -> None:
    import gc
    import weakref

    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cursor.db'}", busy_timeout_ms=2_000)
        async with (
            SQLiteProfile.open(config, tables=()) as profile,
            profile.database.engine.connect() as contender,
            profile.database.engine.connect() as writer,
        ):
            await writer.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
            await writer.exec_driver_sql("INSERT INTO probe VALUES (1)")
            await writer.commit()

            async def fail_statement():
                with pytest.raises(error_type, match=message) as raised:
                    await contender.exec_driver_sql(statement, parameters)
                # Model an error retained by cyclic request/diagnostic state
                # so native cleanup cannot rely on immediate refcount disposal.
                retained = [raised.value]
                retained.append(retained)
                return retained, weakref.ref(raised.value)

            pending = None
            driver = cast(aiosqlite.Connection, (await contender.get_raw_connection()).driver_connection)
            # Clear unrelated garbage before either connection holds a write lock.
            gc.collect()
            collecting = gc.isenabled()
            gc.disable()
            try:
                failed, error_ref = await fail_statement()
                await contender.rollback()
                await writer.exec_driver_sql("INSERT INTO probe VALUES (2)")
                started = asyncio.Event()
                loop = asyncio.get_running_loop()

                def trace(statement: str) -> None:
                    if statement == "INSERT INTO probe VALUES (3)":
                        loop.call_soon_threadsafe(started.set)

                await driver.set_trace_callback(trace)
                pending = asyncio.create_task(contender.exec_driver_sql("INSERT INTO probe VALUES (3)"))
                await asyncio.wait_for(started.wait(), 5)
                # Collect the earlier exception while this connection's worker
                # waits for the other writer. Collection must leave the event
                # loop free to release that writer, rather than await its lock.
                del failed
                gc.collect(0)
                assert error_ref() is None
                await writer.commit()
                await pending
                await contender.commit()
                assert (await contender.exec_driver_sql("SELECT value FROM probe ORDER BY value")).scalars().all() == [
                    1,
                    2,
                    3,
                ]
            finally:
                await writer.rollback()
                if pending is not None:
                    await asyncio.gather(pending, return_exceptions=True)
                await driver.set_trace_callback(lambda _statement: None)
                if collecting:
                    gc.enable()

    asyncio.run(scenario())


def test_failed_cursor_cleanup_preserves_the_statement_error(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cleanup-error.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile, profile.database.engine.connect() as connection:
            await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
            await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")
            await connection.commit()
            driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)

            class UnclosableCursor(sqlite3.Cursor):
                def close(self) -> None:
                    raise RuntimeError("cursor cleanup unavailable")  # noqa: TRY003

            open_native = partial(driver._conn.cursor, UnclosableCursor)
            with monkeypatch.context() as patch:
                patch.setattr(driver, "_connection", SimpleNamespace(cursor=open_native))
                with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
                    await connection.exec_driver_sql("INSERT INTO probe VALUES (1)")
            await connection.rollback()
            assert (await connection.exec_driver_sql("SELECT value FROM probe")).scalar_one() == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("count", [0, 1, 2, 3, 50])
def test_statements_report_every_row(count) -> None:
    async def scenario() -> None:
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            values = list(range(count))
            await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
            if values:
                added = await connection.exec_driver_sql("INSERT INTO probe VALUES (?)", [(value,) for value in values])
                assert added.rowcount == count
            select_all = text("SELECT value FROM probe ORDER BY value")
            assert (await connection.scalars(select_all)).all() == values
            for size in (1, 2, 7):
                stream = await connection.stream_scalars(select_all, execution_options={"yield_per": size})
                assert [value async for value in stream] == values
            moved = await connection.exec_driver_sql("UPDATE probe SET value = value + 100 RETURNING value")
            assert sorted(moved.scalars()) == [value + 100 for value in values]
            assert (await connection.exec_driver_sql("DELETE FROM probe")).rowcount == count

    asyncio.run(scenario())


def test_raw_driver_cursor_keeps_the_driver_api() -> None:
    async def scenario() -> None:
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=()) as profile,
            profile.database.engine.connect() as connection,
        ):
            driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
            async with driver.cursor() as cursor:
                assert (cursor.rowcount, cursor.lastrowid, cursor.description) == (-1, None, None)
                assert await cursor.fetchmany() == []
                await cursor.executescript(
                    "CREATE TEMP TABLE probe (value INTEGER); INSERT INTO probe VALUES (1), (2), (3);"
                )
            async with driver.cursor() as cursor:
                cursor.row_factory = sqlite3.Row
                cursor.arraysize = 3
                # Both settings belong to the cursor, not to one statement.
                for _ in range(2):
                    await cursor.execute("SELECT value FROM probe ORDER BY value")
                    assert [row["value"] for row in await cursor.fetchmany()] == [1, 2, 3]

    asyncio.run(scenario())


def test_closing_a_stream_early_ends_its_statement() -> None:
    async def scenario() -> None:
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
            await connection.exec_driver_sql("INSERT INTO probe VALUES (?)", [(value,) for value in range(10)])
            async with connection.stream(text("SELECT value FROM probe"), execution_options={"yield_per": 1}) as rows:
                assert await rows.fetchone() is not None
                # Closing must not depend on the cursor being collected.
                retained = tuple(connection.info["_powercontext_sqlite_cursors"])
            assert retained
            # SQLite refuses to drop a table while a statement still reads it.
            await connection.exec_driver_sql("DROP TABLE probe")

    asyncio.run(scenario())


def test_cancelled_read_with_remaining_rows_leaves_the_connection_usable() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=()) as profile:
            async with profile.database.transaction() as connection:
                await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
                await connection.exec_driver_sql("INSERT INTO probe VALUES (?)", [(value,) for value in range(10)])
                driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
            loop = asyncio.get_running_loop()

            async def read() -> None:
                async with profile.database.transaction() as connection:
                    await connection.exec_driver_sql("SELECT cancel_at_second(value) FROM probe ORDER BY value")

            def cancel_at_second(value: int) -> int:
                if value == 1:
                    loop.call_soon_threadsafe(reading.cancel)
                return value

            await driver.create_function("cancel_at_second", 1, cancel_at_second)
            reading = asyncio.create_task(read())
            with pytest.raises(asyncio.CancelledError):
                await reading
            # The in-memory profile reuses this connection for every transaction.
            async with profile.database.transaction() as connection:
                await connection.exec_driver_sql("DROP TABLE probe")

    asyncio.run(scenario())


def test_statement_on_a_closed_driver_reports_a_lost_connection(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'closed.db'}")
        async with SQLiteProfile.open(config, tables=()) as profile:
            async with profile.database.engine.connect() as connection:
                driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
                await driver.close()
                with pytest.raises(OperationalError) as raised:
                    await connection.exec_driver_sql("SELECT 1")
                assert raised.value.connection_invalidated
            # The pool replaces the lost connection.
            await profile.database.ping()

    asyncio.run(scenario())


def test_short_statement_waits_for_the_sqlite_worker_once(monkeypatch) -> None:
    # A write transaction holds SQLite's only writer lock during every wait, so
    # an additional wait per statement delays all other writers.
    statements = (
        "INSERT INTO probe VALUES (1)",
        "UPDATE probe SET value = 2 WHERE value = 1",
        "SELECT value FROM probe",
        "DELETE FROM probe RETURNING value",
    )

    async def scenario() -> None:
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            await connection.exec_driver_sql("CREATE TABLE probe (value INTEGER PRIMARY KEY)")
            driver = cast(aiosqlite.Connection, (await connection.get_raw_connection()).driver_connection)
            execute = driver._execute
            waits = []

            async def count_wait(*args, **kwargs):
                waits.append(args)
                return await execute(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(driver, "_execute", count_wait)
                for statement in statements:
                    await connection.exec_driver_sql(statement)
            assert len(waits) == len(statements)

    asyncio.run(scenario())
