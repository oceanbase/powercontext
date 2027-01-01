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
from sqlalchemy import create_engine, event

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.migrations import mysql as migration
from powercontext.builtin.persistence.migrations import mysql_compatibility, mysql_schema
from powercontext.builtin.persistence.migrations.bundle import MigrationBundle
from powercontext.builtin.persistence.migrations.connections import BackendIdentity, MaintenanceConnections
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql_schema import _parse_table
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.migrations.vector_profile import load_sqlite_vector_extension
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest


@pytest.fixture(scope="module")
def vector_source(tmp_path_factory):
    profile = EmbeddingProfile(profile_id="stored-space", model="fixture", dimension=3)
    bundle = server_bundle(embedding_profile=profile)
    configuration = {
        "embedding_enabled": True,
        "embedding_profile": profile.model_dump(mode="json"),
        "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
    }
    database = tmp_path_factory.mktemp("vector-source") / "database.sqlite3"
    sqlite = SQLiteMigrationRunner(database, bundle, configuration=configuration)
    sqlite.apply(plan_id=sqlite.plan().plan_id, accepted=True, maintenance_confirmed=True)
    return SimpleNamespace(database=database, profile=profile, bundle=bundle, configuration=configuration)


@pytest.fixture
def modeled(tmp_path, monkeypatch, vector_source):
    profile, bundle, configuration = vector_source.profile, vector_source.bundle, vector_source.configuration
    database = tmp_path / "database.sqlite3"
    directory = tmp_path / "mysql-evidence"
    connections = MaintenanceConnections(SeekDBConfig(path=tmp_path / "native"))
    identity = BackendIdentity("seekdb", "fixture-vectors", "test")

    def runner(selected=bundle, configured=configuration, *, startup=False, source_bundles=()):
        return migration.MySQLMigrationRunner(
            connections,
            selected,
            evidence_directory=None if startup else directory,
            configuration=configured,
            startup=startup,
            source_bundles=source_bundles,
        )

    original = runner()
    inventory = original.schema.required(bundle.head)
    control = _parse_table(
        "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
    )
    inventory["tables"][control[0]] = control[1]
    monkeypatch.setattr(migration, "mysql_inventory", lambda _connection: copy.deepcopy(inventory))
    monkeypatch.setattr(mysql_schema, "mysql_inventory", lambda _connection: copy.deepcopy(inventory))
    monkeypatch.setattr(mysql_compatibility, "mysql_inventory", migration.mysql_inventory)

    def index_states(_connection, table, required):
        return {name: "available" for name in required if name in inventory["tables"][table]["indexes"]}

    monkeypatch.setattr(mysql_schema, "_index_states", index_states)

    def execute(operation, *, writable):
        engine = create_engine(f"sqlite:///{database}")
        try:
            with engine.connect() as connection:
                load_sqlite_vector_extension(connection)
                if writable:

                    @event.listens_for(connection, "before_cursor_execute", retval=True)
                    def begin(_connection, _cursor, statement, parameters, _context, _many):
                        return ("BEGIN" if statement == "START TRANSACTION" else statement), parameters

                else:
                    connection.exec_driver_sql("PRAGMA query_only=ON")
                return operation(connection, identity, lambda: None)
        finally:
            engine.dispose()

    def run(operation, *, writable=False, allow_missing_database=False, preflight=False):
        del allow_missing_database, preflight
        if writable:
            evidence = journal.read()
            assert evidence and evidence.pending_revision, "Only interrupted offline maintenance may request writes"
        return execute(operation, writable=writable)

    def run_startup(operation, *, expected_identity):
        assert expected_identity == identity
        return execute(operation, writable=True)

    monkeypatch.setattr(connections, "run", run)
    monkeypatch.setattr(connections, "run_startup", run_startup)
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
def managed(modeled, vector_source):
    # Only copy the closed SQLite data file. Each test has its own native inventory and journal.
    shutil.copyfile(vector_source.database, modeled.database)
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


@pytest.mark.parametrize("source", ["s1300", "r1400"])
def test_startup_rechecks_a_released_baseline_after_interrupted_stamp(modeled, source):
    default, bridge = server_bundle(), server_bundle(source_release="1.4.0")
    configuration = {"processing_manifest": modeled.configuration["processing_manifest"], "embedding_enabled": False}
    runner = modeled.runner(default, configuration, startup=True, source_bundles=(bridge,))
    baseline = bridge if source == "r1400" else default
    with _seed(modeled.database) as connection:
        config = baseline.config(connection)
        config.attributes["configuration"] = configuration
        command.upgrade(config, source)
        # DDL created the version table, but the first INSERT did not commit.
        connection.exec_driver_sql("DELETE FROM pc_schema_revision")
    modeled.inventory.update(mysql_schema.MySQLSchema(baseline).required(source))
    modeled.inventory["tables"][modeled.control[0]] = modeled.control[1]
    plan = runner.plan()
    assert plan.adopt_baseline and plan.source_revision == source
    assert plan.revisions[0] == "s1400" and not plan.compatibility_steps

    # Only the default chain can be a fresh database waiting for its first seed.
    with _seed(modeled.database) as connection:
        connection.exec_driver_sql("DELETE FROM pc_artifact_processing_schema")
    if source == "s1300":
        plan = runner.plan()
        assert not plan.adopt_baseline and plan.source_revision is None
    else:
        with pytest.raises(MigrationError, match="recovery_required"):
            runner.plan()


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
    with pytest.raises(MigrationError, match="migration_required"):
        modeled.runner(startup=True).prepare_vectors()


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
def test_embedded_startup_rechecks_committed_head_before_closing_legacy_journal(managed, ambiguous, monkeypatch):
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
    with monkeypatch.context() as patch:
        patch.setattr(mysql_schema, "_index_states", lambda *_: {})
        with pytest.raises(MigrationError, match="not available"):
            runner.upgrade_at_startup()
    assert managed.journal.path.read_bytes() == before
    runner.plan()
    runner.upgrade_at_startup()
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


@pytest.fixture
def full_text(modeled, monkeypatch):
    source = server_bundle()
    configuration = {**modeled.configuration, "embedding_enabled": False}
    del configuration["embedding_profile"]
    sqlite = SQLiteMigrationRunner(modeled.database, source, configuration=configuration)
    sqlite.apply(plan_id=sqlite.plan().plan_id, accepted=True, maintenance_confirmed=True)
    fixture = modeled.runner(source, configuration)
    modeled.inventory.update(fixture.schema.required(source.head))
    modeled.inventory["tables"][modeled.control[0]] = modeled.control[1]
    evidence = modeled.journal.read()
    evidence.release_checksums = fixture.checksums
    modeled.journal.write(evidence)

    def prepare_layout(layout, connection, guard):
        guard()
        if layout.position(modeled.inventory) == 0:
            for revision in modeled.bundle.revisions:
                modeled.bundle.vector_profile.sqlite_upgrade(connection, revision)
            connection.commit()
            modeled.inventory.update(layout.target_schema.required(modeled.bundle.head))
            modeled.inventory["tables"][modeled.control[0]] = modeled.control[1]

    monkeypatch.setattr(migration.NativeVectorEnablement, "prepare_layout", prepare_layout)
    return modeled


@pytest.mark.parametrize("legacy", [False, True])
def test_prepare_vectors_retries_interrupted_publication_without_switching_on_startup(full_text, monkeypatch, legacy):
    def runner():
        instance = full_text.runner(startup=True)
        if legacy:
            instance.evidence_directory = full_text.journal.path.parent.parent
        return instance

    before = full_text.journal.read()
    ordinary = runner()
    assert "embedding_enablement" in ordinary.plan().domain_steps
    with pytest.raises(MigrationError, match="server prepare-vectors"):
        runner().verify()
    with pytest.raises(MigrationError, match="embedding_profile_mismatch"):
        ordinary.upgrade_at_startup()

    def interrupt(connection, profile):
        assert connection.exec_driver_sql("SELECT count(*) FROM pc_server_storage_profile").scalar_one() == 1
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(migration, "ensure_vector_backfill", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            runner().prepare_vectors()
    with _seed(full_text.database) as connection:
        assert not connection.exec_driver_sql("SELECT 1 FROM pc_server_storage_profile").first()
        assert not connection.exec_driver_sql("SELECT 1 FROM pc_vector_backfill_state").first()
    runner().prepare_vectors()
    assert runner().verify().state == "ready"
    runner().prepare_vectors()
    with _seed(full_text.database) as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM pc_server_storage_profile").scalar_one() == 1
        assert dict(connection.exec_driver_sql("SELECT family,status FROM pc_vector_backfill_state").all()) == {
            "atomic-memory": "completed",
            "topic-memory": "completed",
        }
    after = full_text.journal.read()
    if legacy:
        assert after.state == "complete" and after.embedding_enablement["completed"]
        assert after.embedding_enablement["source_release_checksums"] == before.release_checksums
    else:
        assert after == before


def test_current_native_startup_persists_missing_tasks_and_preserves_progress(managed):
    runner = managed.runner(startup=True)
    with _seed(managed.database) as connection:
        connection.exec_driver_sql("DELETE FROM pc_vector_backfill_state WHERE family='topic-memory'")
        connection.exec_driver_sql("UPDATE pc_vector_backfill_state SET status='running',verified_at=NULL")
    plan = runner.plan()
    assert plan.state == "migration_required" and plan.revisions == ()
    runner.upgrade_at_startup()
    assert runner.verify().state == "ready"
    with _seed(managed.database) as connection:
        assert dict(connection.exec_driver_sql("SELECT family,status FROM pc_vector_backfill_state").all()) == {
            "atomic-memory": "running",
            "topic-memory": "completed",
        }
        connection.exec_driver_sql("DELETE FROM pc_server_storage_profile")
    with pytest.raises(MigrationError, match="embedding_profile_mismatch"):
        runner.prepare_vectors()


def test_prepare_vectors_rejects_unregistered_vector_objects(full_text):
    table = full_text.inventory["tables"]["pc_atomic_memory_current"]
    table["indexes"]["legacy_embedding"] = {"kind": "vector", "unique": False}
    with pytest.raises(MigrationError, match="incompatible_schema"):
        full_text.runner(startup=True).prepare_vectors()


def test_prepare_vectors_rejects_standalone_seekdb_before_writes(full_text, monkeypatch):
    config = OceanBaseConfig.model_validate({"url": "mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"})
    connections = MaintenanceConnections(config)
    runner = migration.MySQLMigrationRunner(
        connections, full_text.bundle, startup=True, evidence_directory=None, configuration=full_text.configuration
    )

    def remote(operation, *, preflight):
        assert preflight
        with _seed(full_text.database) as connection:
            connection.connection.driver_connection.create_function(
                "VERSION", 0, lambda: "5.7.25-OceanBase seekdb-v1.4.1.1"
            )
            return operation(connection, BackendIdentity("seekdb", "remote", "test"), lambda: None)

    def reject_write(*args, **kwargs):
        pytest.fail("Unsupported backends must be rejected before taking the startup lock or executing DDL")

    monkeypatch.setattr(connections, "run", remote)
    monkeypatch.setattr(connections, "run_startup", reject_write)
    with pytest.raises(MigrationError, match="vector_backfill_unsupported"):
        runner.prepare_vectors()


@pytest.fixture
def pending_native_revision(managed):
    # Nontransactional DDL survived, but the old revision is still current.
    predecessor = managed.bundle.revisions[-2]
    with _seed(managed.database) as connection:
        connection.exec_driver_sql("UPDATE pc_schema_revision SET version_num=?", (predecessor,))
        connection.exec_driver_sql("DELETE FROM pc_vector_backfill_state")

    return predecessor


def test_offline_apply_registers_native_tasks_before_verification(managed, pending_native_revision):
    evidence = managed.journal.read()
    evidence.state = "active"
    evidence.last_revision = pending_native_revision
    evidence.pending_revision = managed.bundle.head
    managed.journal.write(evidence)
    runner = managed.runner()
    plan = runner.plan(backup_policy="skip")
    result = runner.apply(
        plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True, backup_policy="skip", accept_no_backup=True
    )
    assert result.changed and result.revision == managed.bundle.head
    assert managed.runner(startup=True).verify().state == "ready"


def test_startup_publishes_native_tasks_and_revision_together(managed, pending_native_revision, monkeypatch):
    runner = managed.runner(startup=True)
    predecessor = pending_native_revision
    assert runner.plan().revisions == (runner.bundle.head,)

    def interrupt(connection, profile):
        ensure(connection, profile)
        assert connection.exec_driver_sql("SELECT count(*) FROM pc_vector_backfill_state").scalar_one() == 2
        raise RuntimeError("interrupted")

    ensure = migration.ensure_vector_backfill
    with monkeypatch.context() as patch:
        patch.setattr(migration, "ensure_vector_backfill", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            runner.upgrade_at_startup()
    with _seed(managed.database) as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one() == predecessor
        assert not connection.exec_driver_sql("SELECT 1 FROM pc_vector_backfill_state").first()
    assert runner.inspected_target is None
    runner.upgrade_at_startup()
    assert runner.inspected_target is not None
    assert runner.verify().state == "ready"


def test_current_native_admission_avoids_full_audit_but_verify_checks_data(
    managed, pending_native_revision, monkeypatch
):
    runner = managed.runner(startup=True)
    assert runner.plan().source_revision == pending_native_revision
    reflected = []
    inventory = migration.mysql_inventory

    def reflect(connection):
        reflected.append(connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one())
        return inventory(connection)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "mysql_inventory", reflect)
        runner.upgrade_at_startup()
    assert reflected.count(runner.bundle.head) == 1

    audits = []
    original = mysql_schema.MySQLSchema.validate_data

    def audit(schema, connection, revision, **options):
        audits.append(revision)
        return original(schema, connection, revision, **options)

    monkeypatch.setattr(mysql_schema.MySQLSchema, "validate_data", audit)
    assert runner.plan(admission_only=True).state == "ready"
    assert not audits
    assert runner.verify().state == "ready"
    assert audits == [runner.bundle.head]
    monkeypatch.setattr(mysql_schema, "_index_states", lambda *_: {})
    with pytest.raises(MigrationError, match="not available"):
        runner.verify()


@pytest.mark.parametrize("kind", ["fulltext", "vector"])
def test_startup_rechecks_index_availability_when_another_owner_finished(managed, monkeypatch, kind):
    with _seed(managed.database) as connection:
        connection.exec_driver_sql("DELETE FROM pc_vector_backfill_state")
    waiter = managed.runner(startup=True)
    plan = waiter.plan(admission_only=True)
    assert plan.state == "migration_required" and plan.revisions == ()
    owner = managed.runner(startup=True)
    owner.plan()
    owner.upgrade_at_startup()
    index = (
        "ix_pc_atomic_memory_current_fts"
        if kind == "fulltext"
        else migration.NativeVectorEnablement(managed.bundle).vector_index_name
    )

    def index_states(_connection, table, required):
        return {name: "index_error" if name == index else "available" for name in required}

    monkeypatch.setattr(mysql_schema, "_index_states", index_states)
    if kind == "fulltext":
        with pytest.raises(MigrationError, match=index):
            owner.plan(admission_only=True)
    else:
        assert owner.plan(admission_only=True).state == "ready"
    with pytest.raises(MigrationError, match=index):
        waiter.upgrade_at_startup()
    with pytest.raises(MigrationError, match=index):
        owner.verify()


def test_vector_layout_rechecks_unavailable_index_without_replaying_ddl(managed, monkeypatch):
    layout = migration.NativeVectorEnablement(managed.bundle)
    checked = []

    def index_states(_connection, table, required):
        checked.append(table)
        return {name: "unavailable" if name == layout.vector_index_name else "available" for name in required}

    monkeypatch.setattr(mysql_schema, "_index_states", index_states)
    monkeypatch.setattr(mysql_schema, "INDEX_WAIT_SECONDS", 0)
    with _seed(managed.database) as connection, pytest.raises(MigrationError, match=layout.vector_index_name):
        connection.exec_driver_sql("PRAGMA query_only=ON")
        layout.prepare_layout(connection, lambda: None)
    assert "pc_atomic_memory_current" in checked
