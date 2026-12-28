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

"""Startup protocol tests. SQLite exercises dispatch and rollback, not remote locking semantics."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import Connection, create_engine, event
from sqlalchemy.engine import make_url

from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.startup_guard import guarded_startup, lock_revision
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig


@pytest.fixture
def sessions(tmp_path: Path) -> Iterator[tuple[Connection, Connection]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'protocol.db'}")

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def translate(_conn, _cursor, statement, parameters, _context, _many):
        queries = {
            "SELECT @@autocommit": "SELECT 0",
            "SHOW FULL TABLES": "SELECT name FROM sqlite_master UNION ALL SELECT name FROM sqlite_temp_master",
            "SHOW CREATE TABLE pc_maintenance_state": (
                "SELECT name, sql FROM sqlite_master WHERE name = 'pc_maintenance_state'"
            ),
            "SHOW TRIGGERS": "SELECT tbl_name AS 'Table' FROM sqlite_master WHERE type = 'trigger'",
            "START TRANSACTION": "BEGIN IMMEDIATE",
        }
        return queries.get(statement, statement.removesuffix(" FOR UPDATE")), parameters

    try:
        with engine.connect() as guard, engine.connect() as work:
            # SQLite permits a single main database writer. Keep W's business
            # changes in a separate store while G owns the real control table.
            work.exec_driver_sql("CREATE TEMP TABLE pc_schema_revision (version_num TEXT PRIMARY KEY)")
            work.exec_driver_sql("INSERT INTO pc_schema_revision VALUES ('first')")
            work.commit()
            yield guard, work
    finally:
        engine.dispose()


def test_committing_revisions_preserves_guard_and_rejects_a_stale_predecessor(sessions) -> None:
    guard, work = sessions

    def upgrade(verify):
        lock_revision(work, "first")
        work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
        work.commit()
        verify()
        assert work.exec_driver_sql("SELECT singleton FROM pc_maintenance_state").scalars().all() == [1]
        with pytest.raises(MigrationError, match="schema_changed"):
            lock_revision(work, "first")
        work.rollback()
        lock_revision(work, "second")
        work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'third'")
        work.commit()
        return "done"

    assert guarded_startup(guard, work, upgrade) == "done"
    assert guard.exec_driver_sql("SELECT singleton FROM pc_maintenance_state").scalars().all() == [1]
    assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "third"
    assert guarded_startup(guard, work, lambda verify: verify()) is None


@pytest.mark.parametrize("stage", ["dispatch", "commit"])
def test_lost_guard_transaction_stops_work_even_on_live_session(sessions, stage: str) -> None:
    guard, work = sessions

    def upgrade(verify):
        verify()
        lock_revision(work, "first")
        if stage == "commit":
            work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
        # Simulate a server-side timeout with no local SQLAlchemy transaction change.
        guard.connection.driver_connection.rollback()
        if stage == "dispatch":
            work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
        work.commit()

    with pytest.raises(MigrationError, match="migration_lock_lost"):
        guarded_startup(guard, work, upgrade)
    assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "first"


@pytest.mark.parametrize(
    "definition",
    [
        "singleton INT NOT NULL",
        "singleton INT NOT NULL, extra TEXT, PRIMARY KEY(singleton)",
        "singleton VARCHAR(32) NOT NULL, PRIMARY KEY(singleton)",
    ],
)
def test_incompatible_mutex_is_never_replaced(sessions, definition: str) -> None:
    guard, work = sessions
    guard.exec_driver_sql(f"CREATE TABLE pc_maintenance_state ({definition})")
    guard.commit()
    with pytest.raises(MigrationError, match="incompatible_schema"):
        guarded_startup(guard, work, lambda _verify: pytest.fail("must not reach the runner"))
    assert guard.exec_driver_sql("SELECT * FROM pc_maintenance_state").all() == []


@pytest.mark.skipif(
    not os.environ.get("POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL"),
    reason="dedicated remote migration database required",
)
def test_remote_startup_releases_guard_after_worker_commits_and_exceptions() -> None:
    value = os.environ["POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL"]
    database = make_url(value).database
    assert database and database.startswith("pc_migration_probe_")
    adapter = MaintenanceConnections(OceanBaseConfig.model_validate({"url": value}))
    identity = adapter.run(lambda _work, target, _verify: target)

    def upgrade(work: Connection | None, target: BackendIdentity, verify: Callable[[], None]) -> None:
        assert target == identity
        assert work is not None
        for _ in range(2):
            assert work.exec_driver_sql("SELECT singleton FROM pc_maintenance_state").scalars().all() == [1]
            work.commit()
            verify()
        raise RuntimeError("interrupted upgrade")  # noqa: TRY003

    with pytest.raises(RuntimeError, match="interrupted upgrade"):
        adapter.run_startup(upgrade, expected_identity=identity)
    adapter.run_startup(lambda _work, _target, verify: verify(), expected_identity=identity)
