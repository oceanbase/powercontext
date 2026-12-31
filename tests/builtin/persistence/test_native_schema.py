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


@pytest.mark.parametrize("logical", [False, True])
def test_reviewed_columns_are_appended_only_to_the_requested_table(logical):
    schema = MySQLSchema(server_bundle(), logical_references=logical)
    registered = fresh_operations(schema)
    ddl = sql_document(tuple(op.sql for op in registered))
    assert ddl.count("FOREIGN KEY") == (0 if logical else 32)
    assert "TABLE_MODE = 'EXTREME'" in ddl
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


def test_local_index_name_cannot_satisfy_a_pending_change():
    schema = MySQLSchema(server_bundle(), logical_references=True)
    source = schema.revisions[-2]
    inventory = schema.required(source)
    name = "ix_pc_scopes_parent"
    inventory["tables"]["pc_scopes"]["indexes"][name] = schema.required(schema.bundle.head)["tables"]["pc_scopes"][
        "indexes"
    ][name]
    with pytest.raises(MigrationError, match=r"pc_scopes\.ix_pc_scopes_parent"):
        schema.preflight_extensions(inventory, source)


@pytest.mark.skipif(os.environ.get("POWERCONTEXT_TEST_MIGRATION_SEEKDB") != "1", reason="real seekdb probe not enabled")
def test_seekdb_reviewed_initialization_and_interrupted_seed(short_tmp_path: Path):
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
def test_seekdb_released_topic_vectors_and_indexes_are_annotated_in_place(short_tmp_path: Path):
    from powercontext.builtin.artifacts.memory import EmbeddingProfile
    from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
    from powercontext.builtin.persistence.migrations.mysql_native import initialization_sql, upgrade_operations
    from powercontext.builtin.persistence.migrations.mysql_schema import execute_registered_ddl, mysql_inventory

    profile = EmbeddingProfile(profile_id="native-vectors", model="fixture", dimension=3)
    bundle = server_bundle(embedding_profile=profile)
    schema = MySQLSchema(bundle)
    assert bundle.vector_profile is not None
    released = bundle.vector_profile.mysql_tables()
    names = {"pc_topic_memory_vector_chunks", "pc_topic_memory_vector_topics"}

    def migrate(connection, *_):
        for name in names:
            assert _parse_table(released[name])[1] == schema.required("v1_6_4")["tables"][name]
            execute_registered_ddl(connection, released[name])
        connection.exec_driver_sql(
            "ALTER TABLE pc_topic_memory_vector_chunks ADD COLUMN actor VARCHAR(16) DEFAULT 'owner' COMMENT 'local', "
            "ADD KEY local_idx(actor)"
        )
        connection.exec_driver_sql(
            "INSERT INTO pc_topic_memory_vector_chunks VALUES (9,'scope','topic',1,0,'profile','[1,0,0]','test')"
        )
        connection.exec_driver_sql(
            "INSERT INTO pc_topic_memory_vector_topics VALUES (8,'scope','topic',1,'profile','[0,1,0]')"
        )
        connection.commit()

        def ids():
            return dict(
                connection.exec_driver_sql(
                    "SELECT table_name,table_id FROM oceanbase.__all_table "
                    "WHERE table_name IN ('pc_topic_memory_vector_chunks','pc_topic_memory_vector_topics')"
                ).all()
            )

        # Reproduce the comment phase with every other table already at head.
        definitions = initialization_sql(schema)
        database = connection.exec_driver_sql("SELECT DATABASE()").scalar_one()
        start = len(schema.statements(bundle.head))
        original = ids()
        assert original.keys() == names
        before = mysql_inventory(connection, definitions=definitions)
        operations = upgrade_operations(schema, bundle.head, definitions, database, start)
        assert {op.table for op in operations} == names
        for operation in operations:
            assert operation.sql.startswith("ALTER TABLE ") and "embedding" not in operation.sql.lower()
            execute_registered_ddl(connection, operation.sql)
        assert ids() == original
        assert mysql_inventory(connection, definitions=definitions) == before
        assert not upgrade_operations(schema, bundle.head, definitions, database, start)
        for name in names:
            comments = Table.reflect(definitions[name]).comments
            assert {column for column, value in comments.items() if not value} == {"embedding"}
        assert Table.reflect(definitions["pc_topic_memory_vector_chunks"]).comments["actor"] == "local"
        assert connection.exec_driver_sql(
            "SELECT vector_id,embedding,actor FROM pc_topic_memory_vector_chunks"
        ).one() == (9, "[1,0,0]", "test")
        assert connection.exec_driver_sql("SELECT vector_id,embedding FROM pc_topic_memory_vector_topics").one() == (
            8,
            "[0,1,0]",
        )

    MaintenanceConnections(SeekDBConfig(path=short_tmp_path / "vector")).run(
        migrate, writable=True, allow_missing_database=True
    )


def test_optional_creates_match_reviewed_upgrade_and_fresh_storage():
    from powercontext.builtin.artifacts.memory import EmbeddingProfile
    from powercontext.builtin.persistence.migrations.mysql_native import initialization_sql, upgrade_operations

    profile = EmbeddingProfile(profile_id="optional-tables", model="fixture", dimension=3)
    bundle = server_bundle(embedding_profile=profile, gateway_state=True)
    schema = MySQLSchema(bundle)
    tables = initialization_sql(schema)
    added = {"pc_vector_backfill_state", "pc_gateway_epoch_admission", "pc_gateway_conversations"}
    # Resume before the first optional CREATE. The two access indexes
    # follow that operation, so use the released table at this checkpoint.
    previous = {name: sql for name, sql in tables.items() if name not in added}
    access = "pc_access_relationships"
    previous[access] = next(
        sql
        for revision in bundle.revisions[:-1]
        for sql in schema.statements(revision)
        if sql.startswith(f"CREATE TABLE `{access}`")
    )
    recovery = schema.recovery(
        {"tables": {name: Table.reflect(sql).layout for name, sql in previous.items()}, "views": [], "triggers": []},
        bundle.revisions[-2],
    )
    start = len(schema.statements(bundle.head)) - len(recovery.pending_statements)
    operations = upgrade_operations(schema, bundle.head, previous, "sample", start)
    creates = [op for op in operations if op.before is None]
    assert {op.table for op in creates} == added
    for op in creates:
        assert op.sql == tables[op.table]
        assert all(Table.reflect(op.sql).comments.values())
    changes = [op for op in operations if op.table == access]
    assert sum(op.sql.startswith("CREATE INDEX") for op in changes) == 2
    assert changes[-1].after == Table.reflect(tables[access]).fingerprint()
    reviewed = [op.sql for op in operations]
    assert upgrade_operations(schema, bundle.head, previous, "sample", start, reviewed=reviewed) == operations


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
    start = len(schema.statements(revision))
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
def test_seekdb_external_ddl_accepts_only_the_authorized_step(short_tmp_path: Path):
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
