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

"""Shared startup DDL with frozen layouts and controlled metadata transitions."""

import asyncio
from typing import cast
from unittest.mock import Mock

import pytest
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import Connection, create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.util import greenlet_spawn

from powercontext.builtin.persistence.migrations import mysql, mysql_schema
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.mysql_schema import _parse_table, verify_indexes
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from tests.builtin.persistence.test_mysql_migration_schema import _ReflectedDatabase

_SOURCE = "v1_6_0"
_TARGET = "v1_6_3"
_TABLE = "pc_artifact_processing_intents"


@pytest.fixture
def runner():
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4"})
    return MySQLMigrationRunner(MaintenanceConnections(config), server_bundle(), evidence_directory=None, startup=True)


@pytest.mark.parametrize("revision", ["v1_4_1_005", "v1_6_0", "v1_6_3", "v1_6_4", "v1_6_5"])
def test_interrupted_additions_resume_from_every_registered_prefix(runner, revision):
    source = runner.bundle.revisions[runner.bundle.revisions.index(revision) - 1]
    assert mysql._reviewed_additions(runner.schema, revision)
    statements = runner.schema.statements(revision)
    for position, layout in enumerate(runner.schema._prefixes[revision]):
        recovery = runner._startup_recovery(layout, source, locked=True)
        # The v1_6_3 UPDATE leaves no schema change. Until the next DDL
        # appears, both sides of that interrupt must resume at the UPDATE.
        resume = position - 1 if position and statements[position - 1].startswith("UPDATE ") else position
        assert recovery.revision == revision
        assert recovery.pending_statements == statements[resume:]


def test_startup_rechecks_an_added_column_even_when_the_old_layout_still_matches(runner):
    before = runner.schema.required(_SOURCE)
    columns = before["tables"][_TABLE]["columns"]
    columns["is_requested"] = runner.schema.required(_TARGET)["tables"][_TABLE]["columns"]["is_requested"]
    runner.schema.verify(before, _SOURCE)
    observed = runner._startup_recovery(before, _SOURCE, locked=False)
    assert observed.revision == _TARGET
    assert observed.pending_statements == runner.schema.statements(_TARGET)[1:]
    assert runner._startup_recovery(before, _SOURCE, locked=True) == observed

    # A compatible extension can still conflict with the pending column.
    columns["is_requested"]["nullable"] = True
    runner.schema.verify(before, _SOURCE)
    with pytest.raises(MigrationError, match="recovery_required"):
        runner._startup_recovery(before, _SOURCE, locked=True)


@pytest.mark.parametrize(
    ("source", "target", "object_name"),
    [
        ("v1_4_1_005", "v1_4_1_006", "pc_source_write_plugins"),
        ("v1_4_1_006", "v1_5_0_001", "pc_artifact_processing_binding_states"),
    ],
)
def test_transient_additions_cannot_be_reissued_by_a_new_owner(runner, monkeypatch, source, target, object_name):
    initial = runner.schema.required(source)
    identity = BackendIdentity("oceanbase", "db", "test")
    runner._inspected_identity = identity
    previous = runner.bundle.revisions[runner.bundle.revisions.index(source) - 1]
    plan = Mock(
        state="migration_required",
        source_revision=previous,
        revisions=(source, target),
        adopt_baseline=False,
        compatibility_steps=(),
    )
    monkeypatch.setattr(runner, "_inspect", lambda *_args, **_kwargs: plan)
    monkeypatch.setattr(mysql, "mysql_inventory", lambda _: initial)
    monkeypatch.setattr(
        mysql.command, "upgrade", lambda config, revision: config.attributes["execute_revision"](revision)
    )
    upgrade = runner._upgrade

    def after_predecessor(work, config, current, revision, guard, *, advanced_here):
        if revision == source:
            return  # A just committed the predecessor under its own guard.
        upgrade(work, config, current, revision, guard, advanced_here=advanced_here)

    monkeypatch.setattr(runner, "_upgrade", after_predecessor)
    dispatch = Mock(side_effect=MigrationError("migration_lock_lost", "lost after dispatch"))
    monkeypatch.setattr(runner.schema, "execute", dispatch)
    with pytest.raises(MigrationError, match="migration_lock_lost"):
        runner._startup_locked(Mock(), identity, lambda: None)
    assert dispatch.call_args.args[1] == runner.schema.statements(target)[0]
    # B sees the same committed predecessor, but cannot tell if A's request is in flight.
    plan.source_revision, plan.revisions = source, (target,)
    with pytest.raises(MigrationError, match=f"recovery_required.*{object_name}") as blocked:
        runner._startup_locked(Mock(), identity, lambda: None)
    assert "retrying startup will not resolve it" in str(blocked.value)
    dispatch.assert_called_once()
    complete = runner.schema.required(target)
    assert runner._startup_recovery(complete, source, locked=True).completed_revision == target


@pytest.mark.parametrize("conflict", ["column", "index", "order"])
def test_conflicting_or_out_of_order_additions_are_not_replayed(runner, conflict):
    layout = runner.schema.required(_TARGET)
    table = layout["tables"][_TABLE]
    if conflict == "column":
        table["columns"]["is_requested"]["nullable"] = True
    elif conflict == "index":
        table["indexes"]["ix_pc_processing_intent_requested"]["columns"].reverse()
    else:
        del table["indexes"]["ix_pc_processing_intent_requested"]
    with pytest.raises(MigrationError, match=f"recovery_required.*{_TARGET}.*{_TABLE}"):
        runner._startup_recovery(layout, _SOURCE, locked=True)


def test_reflection_refreshes_changed_table_and_foreign_keys_only(runner):
    reads = []

    class Catalog(_ReflectedDatabase):
        def exec_driver_sql(self, statement):
            if statement.startswith("SHOW CREATE TABLE "):
                reads.append(statement.split()[-1].strip("`"))
            return super().exec_driver_sql(statement)

    catalog = Catalog({
        "parent": "CREATE TABLE parent (id INT PRIMARY KEY)",
        _TABLE: f"CREATE TABLE {_TABLE} (id INT PRIMARY KEY, FOREIGN KEY (id) REFERENCES parent(id))",
        "child": f"CREATE TABLE child (id INT PRIMARY KEY, FOREIGN KEY (id) REFERENCES {_TABLE}(id))",
        "other": "CREATE TABLE other (id INT PRIMARY KEY)",
    })
    connection = cast(Connection, catalog)
    initial = mysql.mysql_inventory(connection)
    assert len(reads) == 4
    reads.clear()
    catalog.tables[_TABLE] = catalog.tables[_TABLE][:-1] + ", is_requested INT NOT NULL DEFAULT 0)"
    sql = runner.schema.statements(_TARGET)[0]
    reuse = runner.schema.reusable_tables(initial, _TARGET, sql)
    actual = mysql.mysql_inventory(connection, reuse=reuse)
    assert sorted(reads) == sorted(["parent", _TABLE, "child"])
    assert "is_requested" in actual["tables"][_TABLE]["columns"]
    assert actual == mysql.mysql_inventory(connection)


def test_reusing_reflection_still_checks_extension_data(runner):
    # Admission includes constraints on reflected extensions in addition to
    # those in the frozen revision. No second SHOW pass is necessary.
    catalog = _ReflectedDatabase({
        "extra": "CREATE TABLE extra (id INT PRIMARY KEY, CONSTRAINT ck_positive CHECK (id > 0))"
    })
    inventory = mysql.mysql_inventory(cast(Connection, catalog))
    with create_engine("sqlite://").begin() as connection:
        connection.exec_driver_sql("CREATE TABLE extra (id INT)")
        connection.exec_driver_sql("INSERT INTO extra VALUES (-1)")
        with pytest.raises(MigrationError, match="data_integrity_error"):
            runner.schema.validate_data(connection, _TARGET, inventory=inventory)


def test_frozen_additions_reinspect_one_table_and_fallback_on_opaque_dependencies(runner):
    schema = runner.schema
    original = schema.required(_SOURCE)
    for sql in schema.statements(_TARGET):
        if sql in schema.data_statements:
            continue
        reuse = schema.reusable_tables(original, _TARGET, sql)
        assert original["tables"].keys() - reuse.keys() == {_TABLE}
    assert not schema.reusable_tables(original, "s1400", "@mysql_operations.py:drop_candidate_head_version_fk")
    original["views"].append("extension_view")
    assert not schema.reusable_tables(original, _TARGET, schema.statements(_TARGET)[0])


@pytest.mark.parametrize(
    ("source", "target", "table"),
    [(None, "s1300", "pc_access_audit"), ("v1_5_0_004", "v1_5_0_005", "pc_artifact_search_text")],
)
def test_partial_remote_ddl_identifies_interrupted_step_without_replay(runner, source, target, table):
    layout = runner.schema._prefixes[target][1]
    with pytest.raises(MigrationError, match=f"recovery_required.*{target}.*step 2 .*{table}") as error:
        runner._startup_recovery(layout, source, locked=True)
    assert "in-flight DDL" in str(error.value)
    assert runner.schema.statements(target)[0] not in str(error.value)


def test_completed_remote_ddl_needs_no_replay_before_revision_commit(runner):
    layout = runner.schema._prefixes["v1_5_0_005"][-1]
    assert not runner._startup_recovery(layout, "v1_5_0_004", locked=True).pending_statements


def _duplicate(code):
    return OperationalError("DDL", (), MySQLError(code, "duplicate"))


@pytest.mark.parametrize(
    ("states", "expected_writes"),
    [
        (["unavailable", "available"], 0),
        (["index_error", None, "available"], 1),
        ([None, "unavailable", "available"], 1),
        ([None, None, "available"], 2),
    ],
)
def test_interrupted_index_waits_or_rechecks_duplicate_before_one_replay(runner, monkeypatch, states, expected_writes):
    # The first four steps have committed. The last index may be cleaning up,
    # building, or absent, even after a 1061 response.
    work = Mock()
    layouts = runner.schema._prefixes[_TARGET]
    events = iter(states)
    inventory = layouts[4]
    writes = []

    def inspect(_statement):
        return inventory

    def status(_work, table, index):
        nonlocal inventory
        assert table == _TABLE
        if index == "ix_pc_processing_intent_requested":
            return "available"
        state = next(events)
        inventory = layouts[4 if state is None else 5]
        return state

    def execute(_work, statement, _configuration, *, revision):
        writes.append(statement)
        if len(writes) == 1 and states[0] is None:
            raise _duplicate(1061)

    monkeypatch.setattr(mysql, "_intent_flags_incomplete", lambda _: False)
    monkeypatch.setattr(mysql, "_index_status", status)
    monkeypatch.setattr(runner.schema, "execute", execute)
    recovery = runner.schema.recovery(layouts[4 if states[0] is None else 5], _SOURCE)
    asyncio.run(
        greenlet_spawn(runner._execute_statements, work, _SOURCE, recovery, lambda: None, lambda: None, inspect)
    )
    assert writes == [runner.schema.statements(_TARGET)[-1]] * expected_writes
    assert not list(events)


@pytest.mark.parametrize("state", ["available", "unavailable", "index_error"])
def test_index_readiness_uses_engine_state_not_visibility_or_user_comment(state):
    work = Mock()
    row = {"Key_name": "ix", "Visible": "YES", "Index_comment": "available", "Comment": state}
    work.exec_driver_sql.return_value.mappings.return_value = [row]
    assert mysql._index_status(work, _TABLE, "ix") == state


@pytest.mark.parametrize(
    "row", [{"Comment": "available"}, {"Key_name": "ix", "Comment": "unknown"}, {"Key_name": "ix", "Comment": None}]
)
def test_incomplete_index_metadata_cannot_authorize_replay(row):
    work = Mock()
    work.exec_driver_sql.return_value.mappings.return_value = [{**row, "Visible": "YES", "Index_comment": "available"}]
    with pytest.raises(MigrationError, match="recovery_required"):
        mysql._index_status(work, _TABLE, "ix")


@pytest.mark.parametrize(
    ("index", "state"),
    [("ix_normal", "unavailable"), ("ix_unique", "index_error"), ("ix_search", None), ("ix_vector", "building")],
)
def test_required_indexes_need_engine_confirmation_before_publication(index, state):
    table, layout = _parse_table(
        "CREATE TABLE docs (id INT, body VARCHAR(200), embedding VECTOR(3), "
        "KEY ix_normal (id), UNIQUE KEY ix_unique (id), FULLTEXT KEY ix_search (body), "
        "VECTOR KEY ix_vector (embedding) WITH (DISTANCE=L2, TYPE=HNSW))"
    )
    connection = Mock()
    rows = [{"Key_name": name, "Comment": "available"} for name in layout["indexes"] if name != index]
    if state is not None:
        rows.append({"Key_name": index, "Comment": state, "Visible": "YES", "Index_comment": "available"})
    connection.exec_driver_sql.return_value.mappings.return_value = rows
    with pytest.raises(MigrationError, match=rf"recovery_required.*docs.*{index}"):
        verify_indexes(connection, {"tables": {table: layout}})
    connection.exec_driver_sql.assert_called_once_with("SHOW INDEX FROM `docs`")


@pytest.mark.parametrize("lost", [False, True])
def test_guarded_index_acceptance_waits_only_for_builds(lost):
    connection = Mock()
    expected = {"tables": {"docs": {"indexes": {"ix": {}}}}}
    connection.exec_driver_sql.return_value.mappings.side_effect = [
        [{"Key_name": "ix", "Comment": state}] for state in ("unavailable", "available")
    ]
    guard = Mock()
    if lost:
        guard.side_effect = MigrationError("migration_lock_lost", "lost guard")
        with pytest.raises(MigrationError, match="migration_lock_lost"):
            asyncio.run(greenlet_spawn(verify_indexes, connection, expected, guard=guard))
    else:
        asyncio.run(greenlet_spawn(verify_indexes, connection, expected, guard=guard))
    guard.assert_called_once()
    assert connection.exec_driver_sql.call_count == (1 if lost else 2)
    assert all(call.args == ("SHOW INDEX FROM `docs`",) for call in connection.exec_driver_sql.call_args_list)


def test_index_acceptance_groups_new_and_changed_keys_by_table():
    previous = {"tables": {"docs": {"indexes": {"same": {}, "changed": {"unique": False}}}}}
    expected = {"tables": {"docs": {"indexes": {"same": {}, "changed": {"unique": True}, "added": {}}}}}
    connection = Mock()
    rows = [
        {"Key_name": "extension", "Comment": "unknown"},
        {"Key_name": "changed", "Comment": "available"},
        {"Key_name": "added", "Comment": "available"},
        {"Key_name": "added", "Comment": "AVAILABLE"},
    ]
    connection.exec_driver_sql.return_value.mappings.return_value = rows
    verify_indexes(connection, previous, previous=previous)
    connection.exec_driver_sql.assert_not_called()
    verify_indexes(connection, expected, previous=previous)
    connection.exec_driver_sql.assert_called_once_with("SHOW INDEX FROM `docs`")
    rows[-1]["Comment"] = "unavailable"
    with pytest.raises(MigrationError, match=r"recovery_required.*docs.*added"):
        verify_indexes(connection, expected, previous=previous)
    rows.pop()
    rows.pop(1)
    with pytest.raises(MigrationError, match=r"recovery_required.*docs.*changed"):
        verify_indexes(connection, expected, previous=previous)


def test_unavailable_unique_index_blocks_alembic_stamp_until_retry(runner, monkeypatch):
    source, target = "s1402", "v1_4_1_004"
    assert not mysql._reviewed_additions(runner.schema, target)
    # The CREATE TABLE is already visible after interruption. Keep the real
    # revision transaction and Alembic stamp, supplying native metadata only.
    layout = runner.schema.required(target)
    monkeypatch.setattr(mysql, "mysql_inventory", lambda _: layout)
    monkeypatch.setattr(runner.schema, "validate_data", Mock())
    monkeypatch.setattr(runner.bundle.domains, "apply", Mock())
    monkeypatch.setattr(runner.bundle.domains, "validate", Mock())
    status = "unavailable"
    monkeypatch.setattr(mysql_schema, "INDEX_WAIT_SECONDS", 0)
    with create_engine("sqlite://").connect() as work:
        work.exec_driver_sql("CREATE TABLE pc_schema_revision (version_num TEXT PRIMARY KEY)")
        work.exec_driver_sql("INSERT INTO pc_schema_revision VALUES (?)", (source,))
        work.commit()

        @event.listens_for(work, "before_cursor_execute", retval=True)
        def translate(_connection, _cursor, statement, parameters, _context, _many):
            if statement == "SHOW INDEX FROM `pc_access_owner_recovery`":
                return "SELECT 'uq_pc_access_owner_recovery_pending' AS Key_name, ? AS Comment", (status,)
            if statement == "START TRANSACTION":
                return "BEGIN", parameters
            return statement.removesuffix(" FOR UPDATE"), parameters

        config = runner._config(work)
        with pytest.raises(MigrationError, match=r"recovery_required.*uq_pc_access_owner_recovery_pending"):
            runner._upgrade(work, config, source, target, lambda: None)
        work.rollback()
        assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == source
        status = "available"
        runner._upgrade(work, config, source, target, lambda: None)
        assert work.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == target


@pytest.mark.parametrize("code", [1050, 1060])
def test_duplicate_object_needs_the_frozen_definition(runner, monkeypatch, code):
    revision = "v1_6_4" if code == 1050 else _TARGET
    position = 4 if code == 1050 else 0
    source = runner.bundle.revisions[runner.bundle.revisions.index(revision) - 1]
    layouts = runner.schema._prefixes[revision]
    work = Mock()
    inventory = Mock(side_effect=[layouts[position], layouts[position + 1]])
    execute = Mock(side_effect=_duplicate(code))
    monkeypatch.setattr(runner.schema, "execute", execute)
    sql = runner.schema.statements(revision)[position]
    runner._ensure_addition(
        work, source, runner.schema.recovery(layouts[position], source), sql, lambda: None, lambda: None, inventory
    )
    execute.assert_called_once()
    assert inventory.call_count == 2


@pytest.mark.parametrize("case", ["repeat", "cleanup", "timeout", "lost", "wrong_error", "wrong_object"])
def test_unresolved_ddl_does_not_authorize_another_write(runner, monkeypatch, case):
    work = Mock()
    layouts = runner.schema._prefixes[_TARGET]
    sql = runner.schema.statements(_TARGET)[-1]
    inventory = layouts[4]
    if case == "wrong_object":
        inventory = runner.schema.required(_TARGET)
        inventory["tables"][_TABLE]["indexes"]["ix_pc_processing_intent_dirty"]["columns"].reverse()
    status = Mock(return_value="unavailable" if case == "timeout" else None)
    monkeypatch.setattr(mysql, "_index_status", status)
    if case == "timeout":
        monkeypatch.setattr(mysql, "_INDEX_WAIT_SECONDS", 0)
    execute = Mock(side_effect=_duplicate(1142 if case == "wrong_error" else 1061))
    monkeypatch.setattr(runner.schema, "execute", execute)

    def guard():
        if case == "lost" and execute.called:
            raise MigrationError("migration_lock_lost", "guard ended")

    error = OperationalError if case == "wrong_error" else MigrationError
    with pytest.raises(error):
        initial = layouts[5] if case == "cleanup" else layouts[4]
        runner._ensure_addition(
            work, _SOURCE, runner.schema.recovery(initial, _SOURCE), sql, guard, lambda: None, lambda _: inventory
        )
    assert execute.call_count == {"repeat": 2, "cleanup": 1, "lost": 1, "wrong_error": 1}.get(case, 0)
