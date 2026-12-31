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

"""Recovery planning with modeled MySQL DDL and real domain seed checks.

These tests do not establish native backend acceptance.
"""

import copy
import json

import pytest
from alembic import command
from pydantic import SecretStr
from sqlalchemy import create_engine

from powercontext.builtin.persistence.migrations import mysql as migration
from powercontext.builtin.persistence.migrations import mysql_schema
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql_schema import _parse_table
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from tests.builtin.persistence.test_portable_storage_migration import previous_bundle


def _model_database(monkeypatch, connections, connection, identity, inventory):
    # These historical steps use semantic layouts. Native SHOW CREATE and
    # reviewed DDL are exercised separately on a real backend.
    for module in (migration, mysql_schema):
        monkeypatch.setattr(
            module, "mysql_inventory", lambda _connection, *, definitions=None: copy.deepcopy(inventory)
        )
    monkeypatch.setattr(connections, "run", lambda operation, **_options: operation(connection, identity, lambda: None))
    monkeypatch.setattr(connections, "coordination", lambda _identity: {})


@pytest.mark.parametrize(
    ("extension", "object_name"),
    [
        ("updated DATETIME(3) NULL ON UPDATE CURRENT_TIMESTAMP(3)", "pc_scopes.updated"),
        ("derived INT GENERATED ALWAYS AS (version + 1)", "pc_scopes.derived"),
        ("FULLTEXT KEY local_search (title)", "pc_scopes.local_search"),
        ("FOREIGN KEY (scope_id) REFERENCES pc_scopes (scope_id)", "local_refs"),
    ],
)
def test_plan_names_unsupported_extensions_on_a_released_database(tmp_path, monkeypatch, extension, object_name):
    directory = tmp_path / "evidence"
    connections = MaintenanceConnections(SeekDBConfig(path=tmp_path / "native"), evidence_directory=directory)
    runner = migration.MySQLMigrationRunner(connections, server_bundle(), evidence_directory=directory)
    inventory = runner.schema.required("v1_6_4")
    control = "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
    inventory["tables"].update([_parse_table(control)])
    if extension.startswith("FOREIGN KEY"):
        inventory["tables"].update([_parse_table(f"CREATE TABLE local_refs (scope_id VARCHAR(64), {extension})")])
    else:
        _, local = _parse_table(f"CREATE TABLE pc_scopes ({extension})")
        for field in ("columns", "indexes"):
            inventory["tables"]["pc_scopes"][field].update(local[field])

    with create_engine("sqlite://").connect() as connection:
        connection.exec_driver_sql(control)
        connection.exec_driver_sql("INSERT INTO pc_schema_revision VALUES ('v1_6_4')")
        identity = BackendIdentity("seekdb", "fixture-extensions", "test")
        _model_database(monkeypatch, connections, connection, identity, inventory)
        with pytest.raises(MigrationError, match="extension_conflict") as caught:
            runner.plan()
        assert object_name in str(caught.value)


@pytest.mark.parametrize("backend", ["seekdb", "oceanbase"])
@pytest.mark.parametrize("damage", [None, "missing-evidence", "independent-table", "native-without-intent"])
def test_initialization_recovery_defers_seed_checks_only_for_registered_prefix(tmp_path, monkeypatch, backend, damage):
    directory = tmp_path / "evidence"
    config = (
        SeekDBConfig(path=tmp_path / "native")
        if backend == "seekdb"
        else OceanBaseConfig(url=SecretStr("mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4"))
    )
    connections = MaintenanceConnections(
        config, evidence_directory=directory, lock_coordination="single-host" if backend == "oceanbase" else None
    )
    # Only historical bundles initialize through s1300. The native initializer
    # requires a per-statement intent before resuming an unversioned database.
    bundle = (
        server_bundle()
        if damage == "native-without-intent"
        else previous_bundle(tmp_path / "historical", None, through="v1_6_4")
    )
    runner = migration.MySQLMigrationRunner(
        connections,
        bundle,
        evidence_directory=directory,
        configuration={
            "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
            "embedding_enabled": False,
        },
    )
    identity = BackendIdentity(backend, "fixture-initialization", "test")
    inventory = copy.deepcopy(
        next(state for state in runner.schema._prefixes["s1300"] if "pc_artifact_candidate_versions" in state["tables"])
    )
    control = "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
    name, definition = _parse_table(control)
    inventory["tables"][name] = definition
    journal = migration._Journal(directory, identity)
    journal.write(
        migration._Evidence(
            state="active",
            database_id=identity.database_id,
            source_revision=None,
            source_fingerprint=runner.schema.fingerprint({"tables": {}, "views": [], "triggers": []}),
            bundle_checksum=runner.checksum,
            configuration_digest=runner.configuration_digest,
            last_revision=None,
            pending_revision="s1300",
            maintenance_window_id="interrupted-initialization",
            backup_policy="auto",
            backup_state="not_required",
        )
    )
    if damage == "missing-evidence":
        journal.path.unlink()
    elif damage == "independent-table":
        name, definition = _parse_table("CREATE TABLE unregistered (id INTEGER PRIMARY KEY)")
        inventory["tables"][name] = definition

    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            resource = json.loads((runner.bundle.snapshot_directory / "schemas/sqlite.json").read_text())
            for statement in resource["initialize"]:
                connection.exec_driver_sql(statement)
            connection.exec_driver_sql(control)
            if damage == "independent-table":
                connection.exec_driver_sql("CREATE TABLE unregistered (id INTEGER PRIMARY KEY)")
                connection.exec_driver_sql("INSERT INTO unregistered VALUES (7)")
            connection.commit()
            # The baseline table DDL exists, but its final manifest seed has not
            # run. Domain preflight cannot validate this intermediate state yet.
            with pytest.raises(MigrationError, match="domain_validation_failed"):
                runner.bundle.domains.preflight(connection, None, backend=backend, configuration=runner.configuration)
            _model_database(monkeypatch, connections, connection, identity, inventory)
            if damage in {"missing-evidence", "native-without-intent"}:
                with pytest.raises(MigrationError, match="recovery_required"):
                    runner.plan()
            else:
                plan = runner.plan()
                assert plan.state == "recovery_required"
                assert plan.source_revision is None
                assert plan.revisions[0] == "s1300"
                assert plan.domain_steps
                assert not plan.compatibility_steps
                native_execute = runner.schema.execute

                def execute_revision(connection, _config, _source, target, guard, _journal, _evidence):
                    # Model native DDL with the matching frozen SQLite schema
                    # revisions. The public runner still uses its real domain
                    # checks and durable evidence throughout plan/apply/verify.
                    config = runner.bundle.config(connection)
                    config.attributes["configuration"] = runner.configuration
                    if target == "s1300":
                        native_execute(
                            connection,
                            "@mysql_operations.py:initialize_processing",
                            runner.configuration,
                            revision=target,
                        )
                        command.stamp(config, target)
                    else:
                        command.upgrade(config, target)
                    runner.bundle.domains.apply(
                        connection, target, backend=backend, configuration=runner.configuration, guard=guard
                    )
                    inventory.clear()
                    inventory.update(copy.deepcopy(runner.schema._schemas[target]))
                    inventory["tables"]["pc_schema_revision"] = _parse_table(control)[1]
                    if damage == "independent-table":
                        inventory["tables"]["unregistered"] = _parse_table(
                            "CREATE TABLE unregistered (id INTEGER PRIMARY KEY)"
                        )[1]
                    connection.commit()

                monkeypatch.setattr(runner, "_upgrade", execute_revision)
                result = runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
                assert result.state == "ready" and result.revision == runner.bundle.head
                assert result.backup_state == "not_required"
                assert runner.verify().state == "ready"
                assert not runner.apply(
                    plan_id=runner.plan().plan_id, accepted=True, maintenance_confirmed=True
                ).changed
                completed = journal.read()
                assert completed is not None and completed.state == "complete"
                assert completed.maintenance_window_id == "interrupted-initialization"
                if damage == "independent-table":
                    assert connection.exec_driver_sql("SELECT id FROM unregistered").all() == [(7,)]
    finally:
        engine.dispose()


@pytest.mark.parametrize("backend", ["seekdb", "oceanbase"])
@pytest.mark.parametrize("created_tables", [1, 2, 3])
def test_evidence_recovery_resumes_before_final_schema_marker(tmp_path, monkeypatch, backend, created_tables):
    from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
    from tests.builtin.persistence.test_atomic_evidence_upgrade_history import (
        configuration as evidence_configuration,
    )
    from tests.builtin.persistence.test_atomic_evidence_upgrade_history import (
        previous_upstream_bundle,
    )

    configuration = evidence_configuration(None)
    previous = previous_upstream_bundle(tmp_path / "previous-bundle", None)
    assert previous.head == "v1_4_1_004"
    predecessor = "v1_5_0_001"
    database = tmp_path / "managed.db"
    sqlite = SQLiteMigrationRunner(database, previous, configuration=configuration)
    sqlite.apply(plan_id=sqlite.plan().plan_id, accepted=True, maintenance_confirmed=True)
    directory = tmp_path / "native-evidence"
    config = (
        SeekDBConfig(path=tmp_path / "native")
        if backend == "seekdb"
        else OceanBaseConfig(url=SecretStr("mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4"))
    )
    connections = MaintenanceConnections(
        config, evidence_directory=directory, lock_coordination="single-host" if backend == "oceanbase" else None
    )
    runner = migration.MySQLMigrationRunner(
        connections, server_bundle(), evidence_directory=directory, configuration=configuration
    )
    identity = BackendIdentity(backend, "fixture-evidence-recovery", "test")
    marker = "pc_atomic_memory_evidence_schema"
    history = "pc_atomic_memory_evidence_history"
    bindings = "pc_source_evidence_bindings"
    inventory = copy.deepcopy(
        next(
            state
            for state in runner.schema._prefixes["v1_5_0_002"]
            if len({marker, history, bindings} & state["tables"].keys()) == created_tables
        )
    )
    control = "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
    inventory["tables"]["pc_schema_revision"] = _parse_table(control)[1]
    journal = migration._Journal(directory, identity)
    journal.write(
        migration._Evidence(
            state="active",
            database_id=identity.database_id,
            source_revision=None,
            source_fingerprint=runner.schema.fingerprint({"tables": {}, "views": [], "triggers": []}),
            bundle_checksum=runner.checksum,
            configuration_digest=runner.configuration_digest,
            last_revision=predecessor,
            pending_revision="v1_5_0_002",
            maintenance_window_id="interrupted-evidence-ddl",
            backup_policy="auto",
            backup_state="not_required",
            release_checksums={
                revision: runner.checksums[revision]
                for revision in runner.bundle.revisions[: runner.bundle.revisions.index(predecessor) + 1]
            },
        )
    )
    engine = create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection:
            # The interrupted evidence DDL starts only after the released
            # description and plugin migrations, including their real version advancement.
            config = runner.bundle.config(connection)
            config.attributes["configuration"] = configuration
            command.upgrade(config, predecessor)
            assert connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == predecessor
            statements = json.loads((runner.bundle.snapshot_directory / "schemas/sqlite-v1_5_0_002.json").read_text())[
                "create"
            ]
            for statement in statements[:created_tables]:
                connection.exec_driver_sql(statement)
            connection.commit()
            assert connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == predecessor
            _model_database(monkeypatch, connections, connection, identity, inventory)
            before = database.read_bytes(), journal.path.read_bytes()
            plan = runner.plan()
            assert plan.state == "recovery_required" and plan.source_revision == predecessor

            revisions = runner.bundle.revisions
            assert plan.revisions == revisions[revisions.index("v1_5_0_002") :]

            assert (database.read_bytes(), journal.path.read_bytes()) == before
            assert connection.exec_driver_sql("SELECT schema_version FROM pc_atomic_memory_evidence_schema").all() == []

            def execute_revision(connection, _config, _source, target, guard, _journal, _evidence):
                # Model the remaining native DDL, retaining the real domain work,
                # version advancement, and original durable recovery evidence.
                config = runner.bundle.config(connection)
                config.attributes["configuration"] = runner.configuration
                if target == "v1_5_0_002":
                    for statement in statements[created_tables:]:
                        connection.exec_driver_sql(statement)
                    command.stamp(config, target)
                else:
                    command.upgrade(config, target)
                runner.bundle.domains.apply(
                    connection, target, backend=backend, configuration=runner.configuration, guard=guard
                )
                inventory.clear()
                inventory.update(copy.deepcopy(runner.schema._schemas[target]))
                inventory["tables"]["pc_schema_revision"] = _parse_table(control)[1]
                connection.commit()

            monkeypatch.setattr(runner, "_upgrade", execute_revision)
            result = runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
            assert result.state == "ready" and result.revision == runner.bundle.head
            assert result.backup_state == "not_required"
            assert runner.verify().state == "ready"
            assert connection.exec_driver_sql("SELECT schema_version FROM pc_atomic_memory_evidence_schema").all() == [
                ("p0005",)
            ]
            completed = journal.read()
            assert completed is not None and completed.state == "complete"
            assert completed.maintenance_window_id == "interrupted-evidence-ddl"
            assert completed.source_revision is None and completed.backup_state == "not_required"
            assert completed.last_revision == runner.bundle.head and completed.pending_revision is None
            assert completed.release_checksums == runner.checksums
            assert not runner.apply(plan_id=runner.plan().plan_id, accepted=True, maintenance_confirmed=True).changed

            # An empty marker is resumable only while the original evidence
            # records pending DDL, never a repair authorization at completed head.
            connection.exec_driver_sql("DELETE FROM pc_atomic_memory_evidence_schema")
            connection.commit()
            before = database.read_bytes(), journal.path.read_bytes()
            for inspect in (runner.plan, runner.verify, runner.apply):
                with pytest.raises(MigrationError, match="domain_validation_failed"):
                    inspect()
                assert (database.read_bytes(), journal.path.read_bytes()) == before
    finally:
        engine.dispose()
