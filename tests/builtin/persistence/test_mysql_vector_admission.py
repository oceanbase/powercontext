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

"""Public MySQL admission with modeled reflection and real vector declarations.

SQLite supplies the stored data; native backend acceptance has separate tests.
"""

import copy
import shutil
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.migrations import mysql as migration
from powercontext.builtin.persistence.migrations import mysql_schema
from powercontext.builtin.persistence.migrations.bundle import MigrationBundle
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql_schema import _parse_table
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.migrations.vector_profile import load_sqlite_vector_extension
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest


@pytest.fixture
def modeled(tmp_path, monkeypatch):
    profile = EmbeddingProfile(profile_id="stored-space", model="fixture", dimension=3)
    bundle = server_bundle(embedding_profile=profile)
    configuration = {
        "embedding_enabled": True,
        "embedding_profile": profile.model_dump(mode="json"),
        "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
    }
    database = tmp_path / "database.sqlite3"
    directory = tmp_path / "mysql-evidence"
    connections = MaintenanceConnections(SeekDBConfig(path=tmp_path / "native"))
    identity = BackendIdentity("seekdb", "fixture-vectors", "test")

    def runner(selected=bundle, configured=configuration, *, startup=False):
        return migration.MySQLMigrationRunner(
            connections,
            selected,
            evidence_directory=None if startup else directory,
            configuration=configured,
            startup=startup,
        )

    original = runner()
    inventory = copy.deepcopy(original.schema._schemas[bundle.head])
    control = _parse_table(
        "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
    )
    inventory["tables"][control[0]] = control[1]
    monkeypatch.setattr(migration, "mysql_inventory", lambda _connection: copy.deepcopy(inventory))
    monkeypatch.setattr(mysql_schema, "mysql_inventory", lambda _connection: copy.deepcopy(inventory))

    def run(operation, *, writable=False, allow_missing_database=False):
        # This fixture always has a database, so missing-database admission has no effect.
        del allow_missing_database
        assert not writable, "Admission must fail before requesting a write connection"
        # This fixture always supplies an existing database, so the policy for
        # missing databases does not change the connection passed to admission.
        engine = create_engine(f"sqlite:///{database}")
        try:
            with engine.connect() as connection:
                load_sqlite_vector_extension(connection)
                connection.exec_driver_sql("PRAGMA query_only=ON")
                return operation(connection, identity, lambda: None)
        finally:
            engine.dispose()

    monkeypatch.setattr(connections, "run", run)
    monkeypatch.setattr(connections, "coordination", lambda _identity: {})
    journal = migration._Journal(directory, identity)
    journal.write(
        migration._Evidence(
            state="complete",
            database_id=identity.database_id,
            source_revision=None,
            source_fingerprint=original.schema.fingerprint({"tables": {}, "views": [], "triggers": []}),
            bundle_checksum=original.checksum,
            configuration_digest=original.configuration_digest,
            last_revision=bundle.head,
            maintenance_window_id="vector-upgrade",
            backup_policy="auto",
            backup_state="not_required",
            release_checksums=original.checksums,
        )
    )
    return SimpleNamespace(
        database=database,
        profile=profile,
        bundle=bundle,
        configuration=configuration,
        runner=runner,
        journal=journal,
        inventory=inventory,
        control=control,
    )


@pytest.fixture
def managed(modeled):
    sqlite = SQLiteMigrationRunner(modeled.database, modeled.bundle, configuration=modeled.configuration)
    sqlite.apply(plan_id=sqlite.plan().plan_id, accepted=True, maintenance_confirmed=True)
    assert modeled.runner().verify().state == "ready"
    return modeled


@pytest.mark.parametrize("change", ["profile", "resource"])
def test_vector_configuration_drift_is_distinct_from_changed_migration_resources(managed, tmp_path, change):
    if change == "profile":
        profile = managed.profile.model_copy(update={"profile_id": "different-space"})
        bundle = server_bundle(embedding_profile=profile)
        configuration = {**managed.configuration, "embedding_profile": profile.model_dump(mode="json")}
        expected = "embedding_profile_mismatch"
    else:
        copied = tmp_path / "changed-bundle"
        shutil.copytree(managed.bundle.directory, copied)
        resource = copied / "versions/s1402_portable_storage.py"
        resource.write_text(resource.read_text() + "\n# Changed historical migration resource\n")
        bundle = MigrationBundle(copied, embedding_profile=managed.profile)
        configuration = managed.configuration
        expected = "checksum_conflict"
    replacement = managed.runner(bundle, configuration)
    before = managed.database.read_bytes(), managed.journal.path.read_bytes()
    for operation in (replacement.plan, replacement.verify, replacement.apply):
        with pytest.raises(MigrationError) as error:
            operation()
        assert error.value.code == expected
        assert (managed.database.read_bytes(), managed.journal.path.read_bytes()) == before


@contextmanager
def _seed(database):
    engine = create_engine(f"sqlite:///{database}")
    try:
        with engine.begin() as connection:
            load_sqlite_vector_extension(connection)
            yield connection
    finally:
        engine.dispose()


def test_startup_with_only_the_maintenance_lock_is_still_empty(modeled):
    with _seed(modeled.database) as connection:
        connection.exec_driver_sql(mysql_schema.MAINTENANCE_DDL)
    # mysql_inventory excludes the validated lock table, but domain readers see it.
    modeled.inventory["tables"].clear()
    assert modeled.runner(startup=True).plan().state == "uninitialized"


@pytest.mark.parametrize("vector", [False, True])
def test_startup_only_resumes_vector_initialization_on_a_vector_baseline(modeled, vector):
    bundle = modeled.bundle if vector else server_bundle()
    with _seed(modeled.database) as connection:
        config = bundle.config(connection)
        config.attributes["configuration"] = modeled.configuration
        command.upgrade(config, "s1300")
        if vector:
            assert bundle.vector_profile is not None
            bundle.vector_profile.sqlite_upgrade(connection, "s1300")
    modeled.inventory.update(modeled.runner(bundle).schema.required("s1300"))
    modeled.inventory["tables"][modeled.control[0]] = modeled.control[1]
    plan = modeled.runner(startup=True).plan()
    assert plan.source_revision == "s1300" and plan.revisions[0] == "s1400"
    assert ("embedding_enablement" in plan.domain_steps) is not vector


def _interrupt_at_profile_table(managed, schema, *, empty=True):
    with _seed(managed.database) as connection:
        if empty:
            connection.exec_driver_sql("DELETE FROM pc_server_storage_profile")
        connection.exec_driver_sql("UPDATE pc_schema_revision SET version_num='s1300'")
    managed.inventory.clear()
    managed.inventory.update(schema.required("s1400"))
    managed.inventory["tables"][managed.control[0]] = managed.control[1]


def test_startup_resumes_registered_vector_baseline_before_profile_seed(managed):
    runner = managed.runner(startup=True)
    _interrupt_at_profile_table(managed, runner.schema)
    plan = runner.plan()
    assert plan.source_revision == "s1300" and plan.revisions[0] == "s1400"
    assert "embedding_enablement" not in plan.domain_steps


def test_startup_checks_existing_declaration_before_resuming_vector_baseline(managed):
    _interrupt_at_profile_table(managed, managed.runner().schema, empty=False)
    profile = managed.profile.model_copy(update={"profile_id": "different-space"})
    configuration = {**managed.configuration, "embedding_profile": profile.model_dump(mode="json")}
    with pytest.raises(MigrationError) as error:
        managed.runner(server_bundle(embedding_profile=profile), configuration, startup=True).plan()
    assert error.value.code == "embedding_profile_mismatch"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_embedded_startup_rechecks_committed_head_before_closing_legacy_journal(managed, ambiguous):
    runner = managed.runner(startup=True)
    runner.evidence_directory = managed.journal.path.parent.parent
    evidence = managed.journal.read()
    assert evidence is not None
    evidence.state = "active"
    evidence.last_revision = runner.bundle.revisions[-2]
    evidence.pending_revision = runner.bundle.head
    if ambiguous:
        evidence.compatibility_complete = False
        evidence.compatibility_steps = ("rebuild",)
        evidence.compatibility_checksum = "old"
        evidence.compatibility_fingerprint = "unknown"
    managed.journal.write(evidence)
    before = managed.journal.path.read_bytes()
    if ambiguous:
        with pytest.raises(MigrationError, match="recovery_required"):
            runner.plan()
        assert managed.journal.path.read_bytes() == before
        return
    plan = runner.plan()
    assert plan.state == "migration_required" and plan.revisions == ()
    assert managed.journal.path.read_bytes() == before
    runner.connections.run(runner._startup_locked)
    assert runner.verify().state == "ready"
    completed = managed.journal.read()
    assert completed is not None and completed.state == "complete"
    assert completed.last_revision == runner.bundle.head and completed.pending_revision is None


def test_vector_recovery_allows_declaration_table_before_domain_seed(managed):
    original = managed.runner()
    _interrupt_at_profile_table(managed, original.schema)
    evidence = managed.journal.read()
    assert evidence is not None
    evidence.state = "active"
    evidence.last_revision = "s1300"
    evidence.pending_revision = "s1400"
    evidence.release_checksums = {"s1300": original.checksums["s1300"]}
    managed.journal.write(evidence)
    before = managed.database.read_bytes(), managed.journal.path.read_bytes()
    plan = original.plan()
    assert plan.state == "recovery_required"
    assert plan.source_revision == "s1300" and plan.revisions[0] == "s1400"
    assert (managed.database.read_bytes(), managed.journal.path.read_bytes()) == before
