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

"""v1_5_0_005 and v1_5_0_006 remove the previous plugin frameworks' storage only when it holds no data."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from powercontext.builtin.persistence.migrations.bundle import MigrationBundle
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql_schema import MySQLSchema, _parse_table
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest

PREVIOUS = "v1_5_0_004"
RETIRED_TABLES = {
    "pc_artifact_family_schemas",
    "pc_artifact_vector_spaces",
    "pc_artifact_vector_indexes",
    "pc_artifact_search_states",
    "pc_artifact_index_coverage",
    "pc_artifact_index_changes",
    "pc_artifact_vectors",
    "pc_artifact_search_text",
    "pc_artifact_search_fts",
}
RETIRED_COLUMNS = {
    "plugin_id",
    "plugin_family",
    "plugin_spec",
    "binding_generation",
    "desired_state",
    "phase",
    "last_error",
}
MYSQL_RETIRED_TABLES = (
    "pc_artifact_search_text",
    "pc_artifact_index_changes",
    "pc_artifact_index_coverage",
    "pc_artifact_search_states",
    "pc_artifact_vector_indexes",
    "pc_artifact_vector_spaces",
    "pc_artifact_family_schemas",
)


@pytest.mark.parametrize("completed", [0, 1, 7, 8, 9])
def test_mysql_plugin_cleanup_recovers_only_completed_ddl(completed):
    schema = MySQLSchema(server_bundle())
    inventory = schema.required(PREVIOUS)
    target = schema.required("v1_5_0_005")
    tables = inventory["tables"]
    for name in MYSQL_RETIRED_TABLES[:completed]:
        del tables[name]
    if completed >= 8:
        for column in RETIRED_COLUMNS:
            del tables["pc_artifact_processing_binding_states"]["columns"][column]
    metadata = target["tables"]["pc_artifacts"]["columns"]["metadata"]
    if completed == 9:
        tables["pc_artifacts"]["columns"]["metadata"] = metadata
    # Independently owned storage remains allowed at every migration boundary.
    tables["plugin_owned"] = _parse_table("CREATE TABLE plugin_owned (id INT NOT NULL, PRIMARY KEY (id))")[1]
    tables["pc_artifact_processing_binding_states"]["columns"]["plugin_extension"] = metadata

    recovery = schema.recovery(inventory, PREVIOUS)
    assert recovery.pending_statements == schema.statements("v1_5_0_005")[completed:]
    assert recovery.completed_revision == ("v1_5_0_005" if completed == 9 else None)
    if completed == 9:
        schema.verify(inventory, "v1_5_0_005")
    else:
        with pytest.raises(MigrationError, match="incompatible_schema"):
            schema.verify(inventory, "v1_5_0_005")


def test_mysql_plugin_cleanup_rejects_external_references_to_managed_storage():
    schema = MySQLSchema(server_bundle())
    inventory = schema.required(PREVIOUS)
    inventory["tables"]["plugin_owned"] = _parse_table(
        "CREATE TABLE plugin_owned (id INT NOT NULL, scope_id VARCHAR(256), PRIMARY KEY (id), "
        "FOREIGN KEY (scope_id) REFERENCES pc_scopes (scope_id))"
    )[1]
    with pytest.raises(MigrationError, match="incompatible_schema"):
        schema.recovery(inventory, PREVIOUS)


@pytest.mark.parametrize("retained", ["table", "column"])
def test_mysql_plugin_revision_rejects_incomplete_cleanup(retained):
    schema = MySQLSchema(server_bundle())
    inventory = schema.required("v1_5_0_005")
    old = schema.required(PREVIOUS)["tables"]
    if retained == "table":
        inventory["tables"]["pc_artifact_family_schemas"] = old["pc_artifact_family_schemas"]
    else:
        inventory["tables"]["pc_artifact_processing_binding_states"]["columns"]["plugin_id"] = old[
            "pc_artifact_processing_binding_states"
        ]["columns"]["plugin_id"]
    with pytest.raises(MigrationError, match="incompatible_schema"):
        schema.verify(inventory, "v1_5_0_005")


def previous_bundle(directory: Path) -> MigrationBundle:
    """The current resources without the revisions registered after ``PREVIOUS``."""

    current = server_bundle()
    shutil.copytree(current.directory, directory, ignore=shutil.ignore_patterns("__pycache__"))
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    appended = current.revisions[current.revisions.index(PREVIOUS) + 1 :]
    for revision in appended:
        for resource in manifest["revision_resources"].pop(revision):
            (directory / resource).unlink()
        (directory / Path(current.script.get_revision(revision).path).relative_to(current.snapshot_directory)).unlink()
        (directory / "mysql" / "versions" / f"{revision}.py").unlink()
        del manifest["sqlite_fingerprints"][revision]
        del manifest["domain_readiness"][revision]
    manifest["domain_steps"] = [step for step in manifest["domain_steps"] if step["revision"] not in appended]
    manifest["mysql_state_layouts"] = [name for name in manifest["mysql_state_layouts"] if (directory / name).exists()]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return MigrationBundle(directory)


def configuration():
    return {"processing_manifest": canonical_processing_manifest(BuiltinConfig()), "embedding_enabled": False}


def apply(runner):
    return runner.apply(plan_id=runner.plan().plan_id, accepted=True, maintenance_confirmed=True)


def test_upgrade_refuses_retained_plugin_data_and_drops_only_empty_storage(tmp_path):
    database = tmp_path / "managed.db"
    old = SQLiteMigrationRunner(database, previous_bundle(tmp_path / "previous"), configuration=configuration())
    assert apply(old).revision == PREVIOUS
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version) "
            "VALUES ('kept','title','summary','kept','title','summary',1)"
        )
        connection.execute(
            "INSERT INTO pc_artifact_family_schemas (family,schema_version,declaration) VALUES ('tickets','1','{}')"
        )

    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration())
    with pytest.raises(MigrationError) as refused:
        upgraded.plan()
    assert refused.value.code == "unsupported_plugin_data"
    assert "pc_artifact_family_schemas" in str(refused.value)
    assert "no supported in-place upgrade path" in str(refused.value)

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DELETE FROM pc_artifact_family_schemas")
    plan = upgraded.plan()
    assert old.bundle.revisions + plan.revisions == upgraded.bundle.revisions
    assert plan.domain_steps == ("plugin_artifacts", "source_collection", "vector_backfill")
    assert apply(upgraded).revision == upgraded.bundle.head
    assert upgraded.verify().state == "ready"
    with closing(sqlite3.connect(database)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert not RETIRED_TABLES & tables
        states = {row[1] for row in connection.execute("PRAGMA table_info(pc_artifact_processing_binding_states)")}
        assert not RETIRED_COLUMNS & states
        artifacts = {row[1]: row for row in connection.execute("PRAGMA table_info(pc_artifacts)")}
        assert artifacts["metadata"][3] == 0
        assert connection.execute("SELECT scope_id FROM pc_scopes").fetchall() == [("kept",)]


def test_upgrade_refuses_loaded_source_write_plugins_and_adds_collection_tables(tmp_path):
    database = tmp_path / "managed.db"
    old = SQLiteMigrationRunner(database, previous_bundle(tmp_path / "previous"), configuration=configuration())
    assert apply(old).revision == PREVIOUS
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("INSERT INTO pc_source_write_plugins VALUES (?, ?)", ("tickets", b"loaded definition"))

    upgraded = SQLiteMigrationRunner(database, server_bundle(), configuration=configuration())
    with pytest.raises(MigrationError) as refused:
        upgraded.plan()
    assert refused.value.code == "unsupported_plugin_data"

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DELETE FROM pc_source_write_plugins")
    assert apply(upgraded).revision == upgraded.bundle.head
    with closing(sqlite3.connect(database)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    assert "pc_source_write_plugins" not in tables
    assert {"pc_source_runners", "pc_source_collect_targets"} <= tables
