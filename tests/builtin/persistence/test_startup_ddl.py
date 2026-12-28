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
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.util import greenlet_spawn

from powercontext.builtin.persistence.migrations import mysql
from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from tests.builtin.persistence.test_mysql_migration_schema import _ReflectedDatabase

_SOURCE = "v1_6_0"
_TARGET = "v1_6_3"
_TABLE = "pc_artifact_processing_intents"


@pytest.fixture
def runner():
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4"})
    return MySQLMigrationRunner(MaintenanceConnections(config), server_bundle(), evidence_directory=None, startup=True)


@pytest.mark.parametrize("revision", ["v1_4_1_005", "v1_6_0", "v1_6_3", "v1_6_4", "000"])
def test_interrupted_additions_resume_from_every_registered_prefix(runner, revision):
    source = runner.bundle.revisions[runner.bundle.revisions.index(revision) - 1]
    assert mysql._reviewed_additions(runner.schema, revision)
    for layout in runner.schema._prefixes[revision]:
        recovery = runner._startup_recovery(layout, source, locked=True)
        assert recovery == runner.schema.recovery(layout, source)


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
    with pytest.raises(MigrationError, match="recovery_required"):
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
    assert reads == ["parent", _TABLE, "child"]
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


def test_partial_destructive_revision_is_not_eligible(runner):
    layout = runner.schema._prefixes["v1_5_0_005"][1]
    with pytest.raises(MigrationError, match="recovery_required"):
        runner._startup_recovery(layout, "v1_5_0_004", locked=True)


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


@pytest.mark.parametrize("state", ["available", "unavailable", "index_error", "unknown", "", None])
def test_index_readiness_uses_engine_state_not_visibility_or_user_comment(state):
    work = Mock()
    row = {"Key_name": "ix", "Visible": "YES", "Index_comment": "available", "Comment": state}
    work.exec_driver_sql.return_value.mappings.return_value = [row]
    if state in {"unknown", "", None}:
        with pytest.raises(MigrationError, match="recovery_required"):
            mysql._index_status(work, _TABLE, "ix")
    else:
        assert mysql._index_status(work, _TABLE, "ix") == state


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
