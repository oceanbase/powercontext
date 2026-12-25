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

"""Behavior of the native initialization, approval and upgrade contracts."""

import os
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from powercontext.builtin.persistence.migrations.deployment import deployment_runner, server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.mysql_native import Table, fresh_operations, sql_document
from powercontext.builtin.persistence.migrations.mysql_schema import MySQLSchema, _parse_table, compatible_inventory
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.server.settings import ServerSettings


def _inventory(statement):
    return {"tables": dict([_parse_table(statement)]), "views": [], "triggers": []}


@pytest.mark.parametrize(
    ("extension", "accepted"),
    [
        ("actor VARCHAR(16) DEFAULT NULL COMMENT 'last editor'", True),
        ("created DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)", True),
        ("created DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)", False),
        ("created DATETIME(3) DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)", False),
        ("actor VARCHAR(16) NOT NULL", False),
        ("actor VARCHAR(16) NOT NULL DEFAULT 'unknown'", True),
        ("actor INT GENERATED ALWAYS AS (id + 1)", False),
        ("actor INT DEFAULT (random())", False),
    ],
)
def test_extension_must_be_omittable_and_have_a_supported_default(extension, accepted):
    expected = _inventory("CREATE TABLE example (id INT NOT NULL,PRIMARY KEY (id))")
    try:
        actual = _inventory(
            "CREATE TABLE example (id INT NOT NULL COMMENT 'id'," + extension + ",PRIMARY KEY (id)) COMMENT = 'example'"
        )
    except MigrationError:
        assert not accepted
    else:
        assert compatible_inventory(actual, expected) is accepted


def test_annotation_preserves_identity_precision_and_existing_comments():
    ddl = """CREATE TABLE example (
        id VARCHAR(24) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        recorded DATETIME(6) DEFAULT NULL COMMENT 'custom, (UTC)',
        extension VARCHAR(32) NOT NULL DEFAULT 'a,b',
        PRIMARY KEY(id)
    ) COMMENT='owner''s note'"""
    table = Table.reflect(ddl)
    statement = table.annotate("example", {"comment": "example", "columns": {"id": "identifier", "recorded": "time"}})
    assert (
        statement
        == "ALTER TABLE `example` MODIFY COLUMN id VARCHAR(24) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT 'identifier'"
    )
    assert table.comments == {"": "owner's note", "recorded": "custom, (UTC)", "id": "identifier", "extension": ""}


def _reviewed(ddl, added):
    return ddl.replace(
        "CONSTRAINT `ck_pc_scopes_version_positive` CHECK ((`version` > 0))",
        "CONSTRAINT `ck_pc_scopes_version_positive` CHECK ((`version` > 0)), " + added,
        1,
    )


@pytest.fixture(scope="module")
def schema():
    return MySQLSchema(server_bundle())


def test_reviewed_columns_are_appended_only_to_the_requested_table(schema):
    registered = fresh_operations(schema)
    ddl = sql_document(tuple(op.sql for op in registered))
    assert "FOREIGN KEY" not in ddl and "TABLE_MODE = 'EXTREME'" in ddl
    edited = _reviewed(ddl, "created_by VARCHAR(16), created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)")
    modified = fresh_operations(schema, edited)
    assert [op.table for op, old in zip(modified, registered, strict=True) if op != old] == ["pc_scopes"]
    assert "`created_at` DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)" in sql_document(
        tuple(op.sql for op in modified)
    )


@pytest.mark.parametrize(
    "extra",
    [
        "status INT NOT NULL",
        "version INT",
        "VERSION INT",
        "other INT DEFAULT (1+2)",
        "UNIQUE KEY bad (title)",
        "owner INT); DROP TABLE pc_scopes; --",
    ],
)
def test_reviewed_sql_cannot_change_constraints_or_execute_other_statements(schema, extra):
    ddl = sql_document(tuple(op.sql for op in fresh_operations(schema)))
    with pytest.raises(MigrationError):
        fresh_operations(schema, _reviewed(ddl, extra))


def test_local_index_name_cannot_satisfy_a_pending_change(schema):
    source = schema.revisions[-2]
    inventory = schema.required(source)
    name = "ix_pc_scopes_parent"
    inventory["tables"]["pc_scopes"]["indexes"][name] = schema.required(schema.bundle.head)["tables"]["pc_scopes"][
        "indexes"
    ][name]
    with pytest.raises(MigrationError, match=r"pc_scopes\.ix_pc_scopes_parent"):
        schema.preflight_extensions(inventory, source)


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_reviewed_initialization_and_interrupted_seed(short_tmp_path: Path):
    database = SeekDBConfig(path=short_tmp_path / "fresh")
    runner = deployment_runner(ServerSettings(database=database))
    assert isinstance(runner, MySQLMigrationRunner)
    base = runner.plan()
    runner.reviewed_sql = _reviewed(
        sql_document(runner.review_sql), "actor VARCHAR(16), mtime DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)"
    )
    plan = runner.plan()
    assert base.plan_id != plan.plan_id

    class Interrupted(Exception):
        pass

    def interrupt(_connection, _cursor, statement, *_):
        if statement.startswith("INSERT INTO pc_artifact_processing_schema"):
            raise Interrupted

    event.listen(Engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(Interrupted):
            runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    finally:
        event.remove(Engine, "after_cursor_execute", interrupt)
    resumed = runner.plan()
    assert resumed.state == "recovery_required"
    assert runner.apply(plan_id=resumed.plan_id, accepted=True, maintenance_confirmed=True).changed
    assert runner.verify().state == "ready"

    def inspect(connection, *_):
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM pc_artifact_processing_schema").scalar_one() == 1
        assert "CURRENT_TIMESTAMP(3)" in connection.exec_driver_sql("SHOW CREATE TABLE pc_scopes").one()[1]

    runner.connections.run(inspect)


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_non_nullable_vector_copy_survives_both_ddl_boundaries(short_tmp_path: Path):
    from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
    from powercontext.builtin.persistence.migrations.mysql_native import vector_rebuild
    from powercontext.builtin.persistence.migrations.mysql_schema import execute_registered_ddl, mysql_inventory

    def migrate(connection, *_):
        name = "pc_topic_memory_vector_chunks"
        catalog = {"comment": "chunks", "columns": {"vector_id": "identifier", "embedding": "vector"}}
        connection.exec_driver_sql(
            "CREATE TABLE pc_topic_memory_vector_chunks "
            "(vector_id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, embedding VECTOR(3) NOT NULL, "
            "actor VARCHAR(16) DEFAULT 'owner' COMMENT 'local', KEY local_idx(actor))"
        )
        connection.exec_driver_sql(
            "INSERT INTO pc_topic_memory_vector_chunks(vector_id,embedding,actor) VALUES(9,'[0.1,2,3]','test')"
        )
        for remaining in (3, 2, 1):
            definitions = {}
            mysql_inventory(connection, definitions=definitions)
            operations = vector_rebuild(name, definitions[name], catalog, definitions, resuming=remaining != 3)
            assert len(operations) == remaining
            if remaining == 2:
                with pytest.raises(MigrationError, match="conflicting vector"):
                    vector_rebuild(name, definitions[name], catalog, definitions, resuming=False)
            operation = operations[0]
            operation.prepare(connection)
            if remaining == 2:
                operation.prepare(connection)  # Interrupted after a committed copy, before the swap.
            execute_registered_ddl(connection, operation.sql)
        assert connection.exec_driver_sql("SHOW TABLES").scalars().all() == [name]
        assert connection.exec_driver_sql(
            "SELECT vector_id,embedding,actor FROM pc_topic_memory_vector_chunks"
        ).one() == (9, "[0.1,2,3]", "test")
        table = Table.reflect(connection.exec_driver_sql("SHOW CREATE TABLE pc_topic_memory_vector_chunks").one()[1])
        assert table.comments == {"": "chunks", "vector_id": "identifier", "embedding": "vector", "actor": "local"}
        assert "local_idx" in table.layout["indexes"]

    MaintenanceConnections(SeekDBConfig(path=short_tmp_path / "vector")).run(
        migrate, writable=True, allow_missing_database=True
    )


def test_same_registered_addition_preserves_reviewed_columns_and_refuses_name_collision(schema, tmp_path):
    """Exercise a subsequent, cumulative native revision without changing frozen resources."""
    import json
    import shutil

    from powercontext.builtin.persistence.migrations.bundle import MigrationBundle
    from powercontext.builtin.persistence.migrations.mysql_native import initialization_sql, upgrade_operations

    resources = tmp_path / "resources"
    shutil.copytree(schema.bundle.directory, resources)
    revision = schema.bundle.head
    paths = schema.native_resources[revision]
    catalog_path = resources / paths["comments"]
    catalog = json.loads(catalog_path.read_text())
    catalog["tables"]["pc_example"] = {"comment": "sample", "columns": {"id": "identity", "status": "state"}}
    catalog_path.write_text(json.dumps(catalog))
    manifest = json.loads((resources / "manifest.json").read_text())
    layout_path = resources / manifest["mysql_state_layouts"][-1]
    layouts = json.loads(layout_path.read_text())
    entry = layouts["revisions"][revision]
    initial = "CREATE TABLE pc_example (id INT NOT NULL COMMENT 'identity', PRIMARY KEY(id)) DEFAULT CHARSET=utf8mb4 COMMENT 'sample'"
    addition = "ALTER TABLE pc_example ADD COLUMN status INT NOT NULL DEFAULT 0 COMMENT 'state'"
    final = initial.replace("PRIMARY KEY(id)", "status INT NOT NULL DEFAULT 0 COMMENT 'state', PRIMARY KEY(id)")
    start = len(entry["statements"])
    entry["statements"].extend([initial, addition])
    entry["changes"].extend({"pc_example": _parse_table(statement)[1]} for statement in (initial, final))
    layout_path.write_text(json.dumps(layouts))
    extended = MySQLSchema(MigrationBundle(resources))
    # Start at the end of the existing migration, then exercise both new changes.
    previous = initialization_sql(schema)
    plain = upgrade_operations(extended, revision, previous, "sample", start)
    assert [op.sql for op in plain] == [initial, addition]
    custom = initial.replace(") DEFAULT CHARSET", ", actor VARCHAR(16) COMMENT 'creator') DEFAULT CHARSET")
    approved = upgrade_operations(extended, revision, previous, "sample", start, reviewed=[custom, addition])
    assert approved[1].sql == plain[1].sql
    assert approved[1].before == approved[0].after
    assert (
        approved[1].after
        == Table.reflect(
            final.replace(") DEFAULT CHARSET", ", actor VARCHAR(16) COMMENT 'creator') DEFAULT CHARSET")
        ).fingerprint()
    )
    collision = custom.replace("actor VARCHAR(16)", "status INT")
    with pytest.raises(MigrationError, match=r"pc_example\.status"):
        upgrade_operations(extended, revision, previous, "sample", start, reviewed=[collision, addition])


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_external_ddl_accepts_only_the_authorized_step(short_tmp_path: Path):
    runner = deployment_runner(ServerSettings(database=SeekDBConfig(path=short_tmp_path / "external")))
    assert isinstance(runner, MySQLMigrationRunner)
    plan = runner.plan()
    first, second, *_ = runner.review_sql
    ticket = short_tmp_path / "approved.sql"
    runner.external_ddl = ticket
    result = runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    assert result.state == "awaiting_ddl"
    assert ticket.read_text(encoding="utf-8") == first + ";\n"

    def execute(statement):
        def apply_one(connection, *_):
            connection.exec_driver_sql(statement, execution_options={"no_parameters": True})

        runner.connections.run(apply_one, writable=True)

    execute(first)
    assert runner.plan().state == "recovery_required"
    assert runner.review_sql[0] == second
    execute(second)
    with pytest.raises(MigrationError, match="recovery_required"):
        runner.plan()
