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

"""Work is safe to repeat only while none of its writes can be stored."""

from __future__ import annotations

import asyncio
import sqlite3

import pymysql
import pytest
from sqlalchemy import Column, Integer, MetaData, Table, event, insert, select
from sqlalchemy.exc import OperationalError

from powercontext.builtin.persistence.database import nothing_committed, track_committed_writes
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile

_METADATA = MetaData()
NOTES = Table("notes", _METADATA, Column("id", Integer, primary_key=True))
AUDIT = Table("audit", _METADATA, Column("id", Integer, primary_key=True))


async def _read(database):
    async with database.transaction() as connection:
        await connection.execute(select(NOTES))


async def _audit(database):
    async with database.transaction() as connection:
        await connection.execute(insert(AUDIT).values(id=1))


async def _rolled_back(database):
    with pytest.raises(LookupError):
        async with database.transaction() as connection:
            await connection.execute(insert(NOTES).values(id=1))
            raise LookupError


async def _insert(database):
    async with database.transaction() as connection:
        await connection.execute(insert(AUDIT).values(id=1))
        await connection.execute(insert(NOTES), [{"id": 1}, {"id": 2}])


async def _driver_sql(database):
    async with database.transaction() as connection:
        await connection.exec_driver_sql("INSERT INTO notes VALUES (1)")


async def _child_task(database):
    await asyncio.create_task(_insert(database))


async def _nested_work(database):
    with track_committed_writes():
        await _insert(database)


@pytest.mark.parametrize(
    ("work", "repeatable"),
    [
        pytest.param(_read, True, id="read"),
        pytest.param(_audit, True, id="ignored-table"),
        pytest.param(_rolled_back, True, id="rolled-back"),
        pytest.param(_insert, False, id="insert"),
        pytest.param(_driver_sql, False, id="driver-sql"),
        pytest.param(_child_task, False, id="child-task"),
        pytest.param(_nested_work, False, id="nested-work"),
    ],
)
def test_a_committed_write_makes_a_repeat_unsafe(tmp_path, work, repeatable) -> None:
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'notes.db'}")
        async with SQLiteProfile.open(config, tables=(NOTES, AUDIT)) as profile:
            with track_committed_writes(ignoring=(AUDIT,)):
                await work(profile.database)
                assert nothing_committed() is repeatable
            assert not nothing_committed()

    asyncio.run(scenario())


def _busy() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


@pytest.mark.parametrize(
    ("driver_error", "repeatable"),
    [
        pytest.param(_busy(), True, id="lost-lock"),
        # The database can finish the commit after the connection is lost.
        pytest.param(pymysql.err.OperationalError(2013, "Lost connection"), False, id="lost-connection"),
    ],
)
def test_a_failed_commit_is_safe_to_repeat_only_when_it_was_rolled_back(tmp_path, driver_error, repeatable) -> None:
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'notes.db'}")
        async with SQLiteProfile.open(config, tables=(NOTES, AUDIT)) as profile:

            def fail(_connection):
                raise OperationalError("COMMIT", {}, driver_error)

            event.listen(profile.database.engine.sync_engine, "commit", fail)
            with track_committed_writes():
                with pytest.raises(OperationalError):
                    await _insert(profile.database)
                assert nothing_committed() is repeatable

    asyncio.run(scenario())
