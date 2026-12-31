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

import asyncio
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import Connection, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError

from powercontext.builtin.persistence.database import is_transaction_contention
from powercontext.builtin.persistence.migrations import mysql, startup_guard
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.mysql_schema import MySQLRecovery, addition_target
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


@pytest.mark.parametrize(
    ("blocked", "code", "expected"),
    [
        ("INSERT INTO pc_maintenance_state (singleton) VALUES (1)", 1213, "maintenance_busy"),
        ("SELECT singleton FROM pc_maintenance_state WHERE singleton = 1", 1205, "maintenance_busy"),
        ("SELECT version_num FROM pc_schema_revision", 1205, "storage_lock_contention"),
        ("UPDATE pc_schema_revision", 1213, "storage_lock_contention"),
        ("SELECT singleton FROM pc_maintenance_state WHERE singleton = 0", 2013, "storage_connection_unavailable"),
        ("UPDATE pc_schema_revision", 2013, "storage_connection_unavailable"),
    ],
)
def test_startup_storage_errors_preserve_context_without_driver_details(sessions, blocked, code, expected):
    guard, work = sessions

    @event.listens_for(guard.engine, "before_cursor_execute")
    def conflict(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith(blocked):
            raise OperationalError(statement, None, MySQLError(code, "private lock details"))

    with pytest.raises(MigrationError) as caught:
        guarded_startup(
            guard, work, lambda _verify: work.exec_driver_sql("UPDATE pc_schema_revision SET version_num='next'")
        )
    assert caught.value.code == expected
    message = str(caught.value)
    assert "private lock details" not in message
    if expected == "maintenance_busy":
        assert "another instance" in message.lower() and "readiness" in message
    if code == 2013:
        checking_guard = blocked.startswith("SELECT singleton")
        assert ("Lock ownership is unknown" in message) == checking_guard
        assert ("SQL may still be running" in message) == checking_guard
    assert not guard.in_transaction() and not work.in_transaction()


@pytest.mark.parametrize("stage", ["dispatch", "commit", "return"])
def test_guard_deadline_is_not_renewed_by_successful_checks(sessions, monkeypatch, stage):
    guard, work = sessions
    now = 0
    monkeypatch.setattr(startup_guard, "monotonic", lambda: now)

    def upgrade(verify):
        nonlocal now
        now = startup_guard.STARTUP_TIMEOUT_SECONDS - 1
        verify()
        if stage == "commit":
            work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
        now += 1
        if stage == "dispatch":
            work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
            pytest.fail("must not dispatch a write after the deadline")
        if stage == "commit":
            work.commit()
            pytest.fail("must not publish a revision after the deadline")

    with pytest.raises(MigrationError, match="migration_lock_lost"):
        guarded_startup(guard, work, upgrade)
    assert not guard.in_transaction() and not work.in_transaction()
    assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "first"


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
        else:
            work.commit()
        pytest.fail(f"Lost guard did not prevent {stage}")

    with pytest.raises(MigrationError, match="migration_lock_lost"):
        guarded_startup(guard, work, upgrade)
    assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "first"


def test_commit_preserves_lost_lock_when_work_connection_also_died(sessions):
    guard, work = sessions

    def upgrade(_verify):
        work.exec_driver_sql("UPDATE pc_schema_revision SET version_num = 'second'")
        guard.connection.driver_connection.rollback()
        work.connection.driver_connection.close()
        work.commit()

    with pytest.raises(MigrationError, match="migration_lock_lost"):
        guarded_startup(guard, work, upgrade)
    assert work.invalidated
    assert not guard.in_transaction()


@pytest.mark.parametrize("interrupted", [True, False])
def test_guard_release_error_only_fails_an_otherwise_successful_startup(sessions, interrupted):
    guard, work = sessions

    def upgrade(_verify):
        @event.listens_for(guard, "rollback")
        def disconnected(_connection):
            raise OperationalError("ROLLBACK", None, MySQLError(2013, "private driver details"))

        if interrupted:
            lock_revision(work, "wrong")

    expected = "schema_changed" if interrupted else "storage_connection_unavailable"
    with pytest.raises(MigrationError, match=expected) as caught:
        guarded_startup(guard, work, upgrade)
    assert "private driver details" not in str(caught.value)
    assert guard.invalidated


def test_cancelled_startup_discards_both_sessions_without_another_round_trip(sessions, monkeypatch):
    guard, work = sessions

    def upgrade(_verify):
        lock_revision(work, "first")

        def stalled(_connection):
            pytest.fail("The startup deadline already expired. A new rollback could wait indefinitely.")

        monkeypatch.setattr(guard.dialect, "do_rollback", stalled)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        guarded_startup(guard, work, upgrade)
    assert guard.invalidated and work.invalidated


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


@pytest.fixture
def startup_runner(monkeypatch):
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4"})
    runner = MySQLMigrationRunner(
        MaintenanceConnections(config), server_bundle(), evidence_directory=None, startup=True
    )

    # Use the frozen native SQL with real transactions. SQLite cannot reflect
    # MySQL table definitions, which have their own schema recognition tests.
    def inspect(work):
        present = {
            "columns": {row[1] for row in work.exec_driver_sql("PRAGMA table_info(pc_artifact_processing_intents)")},
            "indexes": {row[1] for row in work.exec_driver_sql("PRAGMA index_list(pc_artifact_processing_intents)")},
        }
        pending = []
        for sql in runner.schema.statements("v1_6_3"):
            if sql in runner.schema.data_statements:
                continue
            _, kind, name = addition_target(sql)
            if name not in present[kind]:
                pending.append(sql)
        return MySQLRecovery("v1_6_3", tuple(pending))

    monkeypatch.setattr(mysql, "mysql_inventory", inspect)
    monkeypatch.setattr(
        mysql,
        "_index_status",
        lambda work, table, index: (
            "available"
            if work.exec_driver_sql("SELECT 1 FROM sqlite_temp_master WHERE name=?", (index,)).first()
            else None
        ),
    )
    monkeypatch.setattr(runner, "_startup_recovery", lambda inventory, *_, **__: inventory)
    monkeypatch.setattr(runner.schema, "recovery", lambda *_: None)
    return runner


def test_startup_commits_verified_backfill_before_index(sessions, startup_runner):
    _, work = sessions
    runner = startup_runner
    work.exec_driver_sql(
        "CREATE TEMP TABLE pc_artifact_processing_intents (requested_generation, handled_generation, "
        "dirty_generation, clean_generation, binding_name, pending_sequence)"
    )
    work.exec_driver_sql("INSERT INTO pc_artifact_processing_intents VALUES (2, 1, 3, 4, 'binding', 1)")
    work.commit()

    def lock():
        lock_revision(work, "first")

    @event.listens_for(work, "before_cursor_execute")
    def interrupt(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("CREATE INDEX"):
            raise InterruptedError

    steps = MySQLRecovery("v1_6_3", runner.schema.statements("v1_6_3"))

    def refresh(statement):
        assert not statement.startswith("UPDATE "), "A guarded data-only batch must not re-read schema"
        return mysql.mysql_inventory(work)

    with pytest.raises(InterruptedError):
        runner._execute_statements(work, "first", steps, lambda: None, lock, refresh)
    work.rollback()
    assert work.exec_driver_sql("SELECT is_requested, is_dirty FROM pc_artifact_processing_intents").one() == (1, 0)
    assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == "first"


def test_trailing_insert_checks_predecessor_and_rolls_back_with_revision(sessions, startup_runner):
    _, work = sessions
    runner = startup_runner
    # The final INSERT in this older revision is not replayable on its own.
    work.exec_driver_sql("CREATE TEMP TABLE pc_atomic_memory_evidence_schema (schema_version PRIMARY KEY)")
    work.commit()
    tail = MySQLRecovery("v1_5_0_002", runner.schema.statements("v1_5_0_002")[-1:])

    def no_schema_change(_sql):
        pytest.fail("Trailing data-only operations do not require schema reflection")

    with pytest.raises(MigrationError, match="schema_changed"):
        runner._execute_statements(
            work, "stale", tail, lambda: None, lambda: lock_revision(work, "stale"), no_schema_change
        )
    runner._execute_statements(
        work, "first", tail, lambda: None, lambda: lock_revision(work, "first"), no_schema_change
    )
    work.rollback()
    assert not work.exec_driver_sql("SELECT * FROM pc_atomic_memory_evidence_schema").all()


@pytest.mark.parametrize("ignore_update", [False, True])
def test_indexed_intents_require_verified_flags_before_publication(sessions, startup_runner, ignore_update):
    _, work = sessions
    runner = startup_runner
    work.exec_driver_sql(
        "CREATE TEMP TABLE pc_artifact_processing_intents (requested_generation, handled_generation, "
        "dirty_generation, clean_generation, binding_name, pending_sequence, is_requested, is_dirty)"
    )
    work.exec_driver_sql(
        "INSERT INTO pc_artifact_processing_intents VALUES (1, 1, 2, 1, 'a', 1, 0, 0), (2, 1, 1, 1, 'b', 2, 0, 0)"
    )
    for index in runner.schema.statements("v1_6_3")[-2:]:
        work.exec_driver_sql(index)
    if ignore_update:
        work.exec_driver_sql(
            "CREATE TEMP TRIGGER skip_update BEFORE UPDATE ON pc_artifact_processing_intents BEGIN SELECT RAISE(IGNORE); END"
        )
    work.commit()

    def resume():
        runner._execute_statements(
            work,
            "first",
            MySQLRecovery("v1_6_3", ()),
            lambda: None,
            lambda: lock_revision(work, "first"),
            lambda _: mysql.mysql_inventory(work),
        )

    if ignore_update:
        with pytest.raises(MigrationError, match="data_integrity_error"):
            resume()
    else:
        resume()
        assert work.exec_driver_sql(
            "SELECT is_requested, is_dirty FROM pc_artifact_processing_intents ORDER BY pending_sequence"
        ).all() == [(0, 1), (1, 0)]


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
        lock_wait, statement, idle, total, session = work.exec_driver_sql(
            "SELECT @@ob_trx_lock_timeout, @@ob_query_timeout, @@ob_trx_idle_timeout, @@ob_trx_timeout, @@wait_timeout"
        ).one()
        assert 0 < lock_wait < statement < idle < total == startup_guard.STARTUP_TIMEOUT_SECONDS * 1_000_000
        assert statement < session * 1_000_000
        for _ in range(2):
            assert work.exec_driver_sql("SELECT singleton FROM pc_maintenance_state").scalars().all() == [1]
            work.commit()
            verify()

        # The work session must still be excluded from the guard's row after its commits.
        work.exec_driver_sql("SET SESSION ob_trx_lock_timeout = 1000000")
        work.exec_driver_sql("START TRANSACTION")
        with pytest.raises(DBAPIError) as conflict:
            work.exec_driver_sql("SELECT singleton FROM pc_maintenance_state WHERE singleton = 1 FOR UPDATE")
        assert is_transaction_contention(conflict.value)
        work.rollback()
        verify()
        raise RuntimeError("interrupted upgrade")  # noqa: TRY003

    with pytest.raises(RuntimeError, match="interrupted upgrade"):
        adapter.run_startup(upgrade, expected_identity=identity)
    adapter.run_startup(lambda _work, _target, verify: verify(), expected_identity=identity)
