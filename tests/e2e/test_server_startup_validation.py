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

"""Server startup reuse preserves correctness and live admission boundaries."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from typer.testing import CliRunner

from powercontext.builtin.persistence.migrations import connections, server_readiness
from powercontext.builtin.persistence.migrations.deployment import deployment_runner, server_bundle
from powercontext.builtin.persistence.migrations.domains import DomainRegistry
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage, server_startup_storage
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.oceanbase import profile as oceanbase_profile
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.seekdb import profile as seekdb_profile
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.vector_backfill import VectorBackfillError
from powercontext.builtin.portability import BundleRecoveryRequiredError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.cli.app import create_cli
from powercontext.server.cli import app as server_cli
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.builtin.persistence.test_server_vector_migrations import ControlledEmbedding, profile


def _damage_artifact_fts(path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_fts (scope_id,family,artifact_id,revision,searchable_text) "
            "VALUES ('scope','skill','stale',1,'text')"
        )


def test_only_server_startup_recovers_sqlite_hot_journal(tmp_path):
    path = tmp_path / "managed.db"
    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}")
    settings = ServerSettings(database=database)
    prepare_server_storage(settings)

    # Spill dirty pages to disk, then exit without closing or rolling back.
    writer = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=DELETE")
db.execute("PRAGMA cache_size=5")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE pc_schema_revision SET version_num='unfinished'")
db.execute("CREATE TABLE unfinished AS SELECT zeroblob(1048576)")
os._exit(9)
"""
    assert subprocess.run([sys.executable, "-c", writer, str(path)], check=False, timeout=30).returncode == 9
    journal = path.with_name(path.name + "-journal")
    before = path.read_bytes(), journal.read_bytes()
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader,
        pytest.raises(sqlite3.Error) as error,
    ):
        reader.execute("SELECT * FROM pc_schema_revision")
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK

    environment = tmp_path / "deployment.env"
    environment.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_KIND=sqlite\nPOWERCONTEXT_SERVER_DATABASE_URL={database.url}\n"
    )
    cli = create_cli([server_cli])
    for command in ("status", "verify"):
        result = CliRunner().invoke(cli, ["server", "db-migrate", command, "--env-file", str(environment)])
        assert result.exit_code == 1 and json.loads(result.stdout)["state"] == "blocked", result.output
    with local_migration_lock(path), pytest.raises(MigrationError, match="migration_locked"):
        prepare_server_storage(settings)
    assert (path.read_bytes(), journal.read_bytes()) == before

    prepare_server_storage(settings)
    assert not journal.exists()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT version_num FROM pc_schema_revision").fetchone() == (server_bundle().head,)
        assert not reader.execute("SELECT name FROM sqlite_schema WHERE name='unfinished'").fetchone()
    prepare_server_storage(settings)


@pytest.mark.parametrize("entry", ["server", "sdk"])
def test_full_validation_still_rejects_projection_damage(tmp_path, entry):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    app = create_server_app(settings=settings)
    with TestClient(app):
        pass
    _damage_artifact_fts(path)

    async def reopen():
        async with open_builtin_contexts(BuiltinConfig(database=settings.database)):
            pytest.fail("Damaged storage was admitted")

    with pytest.raises(MigrationError, match="projection_verification_failed"):
        if entry == "server":
            with TestClient(app):
                pytest.fail("Damaged storage was admitted")
        else:
            asyncio.run(reopen())


@pytest.fixture(scope="module")
def sqlite_search_database(tmp_path_factory):
    path = tmp_path_factory.mktemp("search") / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    with TestClient(create_server_app(settings=settings)) as client:
        scope = client.post(
            "/v1/scopes", json={"title": "Search", "summary": "Test readiness", "idempotency_key": "search"}
        ).json()["scope_id"]
        for name in ("first", "second"):
            skill = {"name": name, "description": "Check readiness", "instructions": "Restart", "validation": ["Ready"]}
            topic = {"title": name, "summary": "Startup", "detail": f"Restore the {name} index."}
            memory = {"kind": "fact", "text": f"Preserve the {name} memory."}
            for family, content in (("skill", skill), ("topic-memory", topic), ("atomic-memory", memory)):
                response = client.post(f"/v1/scopes/{scope}/artifacts", json={"family": family, "content": content})
                assert response.status_code == 201, response.text
    assert deployment_runner(settings).verify().state == "ready"
    with TestClient(create_server_app(settings=settings)) as client:
        assert client.get("/health/ready").status_code == 200
    return path.read_bytes()


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM pc_artifact_fts WHERE rowid=(SELECT min(rowid) FROM pc_artifact_fts)",
        "INSERT INTO pc_artifact_fts SELECT * FROM pc_artifact_fts LIMIT 1",
        "UPDATE pc_artifact_fts SET family='experience'",
        "UPDATE pc_atomic_memory_current SET state_version=state_version+1",
        "UPDATE pc_atomic_memory_current_fts SET state_version=state_version+1",
        "UPDATE pc_topic_memory_topic_fts SET revision=revision+1",
        "UPDATE pc_topic_memory_chunk_fts SET chunk_ordinal=chunk_ordinal+1",
    ],
    ids=["missing-skill", "duplicate-skill", "family", "current-state", "fts-state", "topic-revision", "chunk-ordinal"],
)
def test_server_rejects_inconsistent_keys_in_nonempty_sqlite_search_indexes(tmp_path, sqlite_search_database, damage):
    path = tmp_path / "current.db"
    path.write_bytes(sqlite_search_database)
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(damage).rowcount > 0
    before = path.read_bytes()
    with pytest.raises(MigrationError, match="projection_verification_failed"):
        deployment_runner(settings).verify()
    app = create_server_app(settings=settings)
    with pytest.raises(MigrationError, match="projection_verification_failed"), TestClient(app):
        pytest.fail("Server admitted inconsistent full-text keys")
    assert path.read_bytes() == before


@pytest.mark.parametrize("restore_original", [False, True], ids=["replace-after-plan", "restore-after-plan"])
def test_server_rechecks_sqlite_replaced_after_preflight(tmp_path, monkeypatch, restore_original):
    path = tmp_path / "managed.db"
    replacement = tmp_path / "replacement.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    prepare_server_storage(settings)
    prepare_server_storage(ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{replacement}")))
    _damage_artifact_fts(path if restore_original else replacement)
    plan = SQLiteMigrationRunner.plan

    def replace_after_audit(runner, **kwargs):
        if restore_original:
            path.rename(tmp_path / "original.db")
            replacement.replace(path)
        result = plan(runner, **kwargs)
        (tmp_path / "original.db" if restore_original else replacement).replace(path)
        return result

    monkeypatch.setattr(SQLiteMigrationRunner, "plan", replace_after_audit)
    app = create_server_app(settings=settings)
    with pytest.raises(MigrationError, match="projection_verification_failed"), TestClient(app):
        pytest.fail("Server admitted an unaudited replacement database")


def test_startup_discards_an_empty_plan_when_another_instance_finished(tmp_path):
    path = tmp_path / "race.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    waiter = deployment_runner(settings, startup=True)
    assert isinstance(waiter, SQLiteMigrationRunner)
    assert waiter.plan(backup_policy="skip").state == "uninitialized"
    prepare_server_storage(settings)
    before = path.read_bytes()
    waiter.upgrade_at_startup()
    assert waiter.inspected_target == ("sqlite", (path.stat().st_dev, path.stat().st_ino))
    assert path.read_bytes() == before
    assert not path.with_name(path.name + ".pc-migration-state").exists()
    assert waiter.verify().state == "ready"


def test_startup_does_not_initialize_unknown_tables_beside_an_empty_version_table(tmp_path):
    path = tmp_path / "unknown.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, "
            "CONSTRAINT pc_schema_revision_pkc PRIMARY KEY (version_num))"
        )
        db.execute("CREATE TABLE unrelated (value INTEGER)")
    before = path.read_bytes()
    with pytest.raises(MigrationError, match="unknown_baseline"):
        prepare_server_storage(settings)
    assert path.read_bytes() == before


def test_remote_startup_rechecks_the_column_even_when_old_layout_still_matches():
    # Frozen metadata only. This does not require a driver session or establish
    # that a backend can detect in-flight DDL after a connection loss.
    database = OceanBaseConfig(url=SecretStr("mysql+aoceanbase://test@localhost:2881/test?charset=utf8mb4"))
    runner = deployment_runner(ServerSettings(database=database), startup=True)
    assert isinstance(runner, MySQLMigrationRunner)
    before = runner.schema.required("v1_6_0")
    after = runner.schema.required("v1_6_3")
    table = "pc_artifact_processing_intents"
    before["tables"][table]["columns"]["is_requested"] = after["tables"][table]["columns"]["is_requested"]
    runner.schema.verify(before, "v1_6_0")
    observed = runner._startup_recovery(before, "v1_6_0", locked=False)
    assert observed.revision == "v1_6_3"
    assert observed.pending_statements == runner.schema.statements("v1_6_3")[1:]
    assert runner._startup_recovery(before, "v1_6_0", locked=True) == observed
    # The previous layout also accepts an independent nullable extension.
    # It must never authorize skipping or overwriting a conflicting column.
    before["tables"][table]["columns"]["is_requested"]["nullable"] = True
    runner.schema.verify(before, "v1_6_0")
    with pytest.raises(MigrationError, match="recovery_required"):
        runner._startup_recovery(before, "v1_6_0", locked=True)


def test_oceanbase_startup_validation_distinguishes_host_overrides():
    oceanbase_profile._register_official_dialect()

    def connection(host):
        url = make_url(f"mysql+aoceanbase://user@proxy:2881/powercontext?charset=utf8mb4&host={host}")
        return SimpleNamespace(
            dialect=url.get_dialect()(),
            engine=SimpleNamespace(url=url),
            exec_driver_sql=lambda _sql: SimpleNamespace(scalar_one=lambda: "powercontext"),
        )

    first, second = connection("server-a"), connection("server-b")
    assert first.dialect.create_connect_args(first.engine.url)[1]["host"] == "server-a"
    assert second.dialect.create_connect_args(second.engine.url)[1]["host"] == "server-b"
    target = connections.BackendIdentity("oceanbase", "tenant", "powercontext")
    assert server_readiness._connection_target(first, target) != server_readiness._connection_target(second, target)


@pytest.mark.parametrize("needs_upgrade", [False, True])
def test_standalone_seekdb_reuses_only_the_admitted_instance(monkeypatch, needs_upgrade):
    oceanbase_profile._register_official_dialect()
    url = make_url("mysql+aoceanbase://user@standalone:2881/powercontext?charset=utf8mb4")
    work = SimpleNamespace(dialect=url.get_dialect()(), engine=SimpleNamespace(url=url))
    target = connections.BackendIdentity("seekdb", "instance-a", "powercontext")
    settings = ServerSettings(database=OceanBaseConfig(url=SecretStr(str(url))))
    runner = deployment_runner(settings, startup=True)
    assert isinstance(runner, MySQLMigrationRunner)
    # A concurrent upgrader can finish before we acquire the guard.
    states = iter(["migration_required", "ready"] if needs_upgrade else ["ready"])
    monkeypatch.setattr(runner, "_inspect", lambda *args, **opts: SimpleNamespace(state=next(states)))

    def inspect(operation, **opts):
        return operation(work, target, lambda: None)

    monkeypatch.setattr(runner.connections, "run", inspect)
    monkeypatch.setattr(runner.connections, "run_startup", inspect)
    if runner.plan(admission_only=True).state != "ready":
        runner.upgrade_at_startup()
    monkeypatch.setattr(connections, "_oceanbase_identity", lambda _: target)
    assert runner.inspected_target == server_readiness._connection_target(work)
    target = connections.BackendIdentity("seekdb", "instance-b", "powercontext")
    assert runner.inspected_target != server_readiness._connection_target(work)


@pytest.mark.parametrize("change", ["failed_startup", "spawned_task_during_scope", "replaced_database"])
def test_startup_scope_cannot_authorize_another_open(tmp_path, change):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_storage(settings)

    async def scenario():
        database = settings.database
        assert isinstance(database, SQLiteConfig)
        if change == "failed_startup":

            class _StartupAborted(RuntimeError):
                pass

            with pytest.raises(_StartupAborted):
                async with server_startup_storage(settings):
                    raise _StartupAborted
            _damage_artifact_fts(path)
            async with SQLiteProfile.open(database, tables=()):
                pytest.fail("Failed startup scope admitted damaged storage")
        elif change == "spawned_task_during_scope":

            async def independent_open():
                async with open_builtin_contexts(BuiltinConfig(database=database)):
                    pytest.fail("Concurrent child task admitted damaged storage while startup scope was active")

            async with server_startup_storage(settings):
                _damage_artifact_fts(path)
                await asyncio.create_task(independent_open())
        else:
            replacement = tmp_path / "replacement.db"
            prepare_server_storage(ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{replacement}")))
            _damage_artifact_fts(replacement)
            async with server_startup_storage(settings):
                replacement.replace(path)
                async with SQLiteProfile.open(database, tables=()):
                    pytest.fail("Startup scope admitted a replaced database file")

    with pytest.raises(MigrationError, match="projection_verification_failed"):
        asyncio.run(scenario())


@pytest.mark.parametrize("change", ["schema", "revision", "maintenance", "lock", "restore"])
def test_reused_data_validation_still_checks_live_admission(tmp_path, change):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    if change == "maintenance":
        # A legacy journal must still block startup. New startup creates none.
        runner = deployment_runner(settings)
        runner.apply(plan_id=runner.plan().plan_id, accepted=True, maintenance_confirmed=True)
    elif change != "revision":
        prepare_server_storage(settings)

    async def reopen():
        assert isinstance(settings.database, SQLiteConfig)
        async with server_startup_storage(settings):
            if change == "maintenance":
                journal = path.with_name(path.name + ".pc-migration-state") / "maintenance.json"
                evidence = json.loads(journal.read_text())
                evidence["state"] = "active"
                journal.write_text(json.dumps(evidence))
            elif change in {"schema", "revision", "restore"}:
                with closing(sqlite3.connect(path)) as connection, connection:
                    if change == "schema":
                        connection.execute("DROP INDEX ix_pc_dream_runs_proposal_fingerprint")
                    elif change == "revision":
                        connection.execute("UPDATE pc_schema_revision SET version_num='future_unknown'")
                    else:
                        connection.execute(
                            "INSERT INTO pc_portable_restore_receipts "
                            "(bundle_id,format_version,total_digest,record_count,status,inserted,already_present,"
                            "projections_ready,updated_at) VALUES ('restore',1,'digest',0,'authoritative_restored',"
                            "0,0,0,'2026-01-01 00:00:00')"
                        )
            with local_migration_lock(path) if change == "lock" else nullcontext():
                async with SQLiteProfile.open(settings.database, tables=()):
                    pytest.fail("Startup reused validation across a failed live admission gate")

    expected = {
        "schema": "incompatible_schema",
        "revision": "migration_required",
        "maintenance": "recovery_required",
        "lock": "migration_locked",
        "restore": None,
    }
    with pytest.raises(BundleRecoveryRequiredError if change == "restore" else MigrationError, match=expected[change]):
        asyncio.run(reopen())


def test_startup_validation_does_not_cover_another_runtime_vector_profile(tmp_path):
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'managed.db'}"))
    embedding = profile(3)
    prepare_server_storage(settings, embedding_profile=embedding)

    async def reopen():
        async with server_startup_storage(settings, embedding_profile=embedding):
            embedding.dimension = 4
            async with open_builtin_contexts(
                BuiltinConfig(database=settings.database),
                embedding_model=ControlledEmbedding(embedding),
            ):
                pytest.fail("Startup validation admitted another embedding space")

    # The persisted task fingerprints now reject this before retrieval-shape checks.
    with pytest.raises(VectorBackfillError, match="embedding_profile_mismatch"):
        asyncio.run(reopen())


def test_seekdb_startup_validation_binds_to_current_connection_instance(tmp_path):
    dir_a, dir_b = tmp_path / "seekdb-a", tmp_path / "seekdb-b"
    dir_a.mkdir()
    dir_b.mkdir()
    config_a = SeekDBConfig(path=dir_a, database="powercontext")
    engine_a = seekdb_profile._create_engine(config_a, {})
    engine_b = seekdb_profile._create_engine(SeekDBConfig(path=dir_b, database="powercontext"), {})
    external_engine = create_async_engine("mysql+aseekdb://root@localhost/powercontext")

    def fake_connection(engine, database_name="powercontext"):
        return SimpleNamespace(
            dialect=SimpleNamespace(name="mysql"),
            engine=engine.sync_engine,
            exec_driver_sql=lambda _sql: SimpleNamespace(scalar_one=lambda: database_name),
        )

    async def scenario():
        target = server_readiness._connection_target(fake_connection(engine_a))
        validated = server_readiness._record_validated_startup(target, "v1_6_0", None)
        assert validated is not None
        validated.task = asyncio.current_task()
        token = server_readiness._STARTUP_DATA_VALIDATION.set(validated)
        try:
            assert server_readiness.startup_data_validated(fake_connection(engine_a), embedding_profile=None)
            assert not server_readiness.startup_data_validated(fake_connection(engine_b), embedding_profile=None)
            assert not server_readiness.startup_data_validated(fake_connection(external_engine), embedding_profile=None)
            assert not server_readiness.startup_data_validated(
                fake_connection(engine_a, database_name="other_db"), embedding_profile=None
            )
            replacement = tmp_path / "seekdb-replacement"
            replacement.mkdir()
            dir_a.rename(tmp_path / "seekdb-a-old")
            replacement.rename(dir_a)
            assert not server_readiness.startup_data_validated(fake_connection(engine_a), embedding_profile=None)
        finally:
            validated.active = False
            server_readiness._STARTUP_DATA_VALIDATION.reset(token)
            await engine_a.dispose()
            await engine_b.dispose()
            await external_engine.dispose()

    asyncio.run(scenario())


def test_first_server_start_audits_the_head_once_without_weakening_verify(tmp_path, monkeypatch):
    path = tmp_path / "first.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    head = server_bundle().head
    audited = []
    validate = DomainRegistry.validate

    def audit(registry, connection, revision, **options):
        audited.append(revision)
        return validate(registry, connection, revision, **options)

    monkeypatch.setattr(DomainRegistry, "validate", audit)
    with TestClient(create_server_app(settings=settings)):
        assert audited.count(head) == 1
    assert deployment_runner(settings, startup=True).verify().state == "ready"
    assert audited.count(head) == 2


def test_sqlite_rechecks_external_writes_after_final_commit(tmp_path, monkeypatch):
    path = tmp_path / "interrupted.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    upgrade = SQLiteMigrationRunner._upgrade

    def external_write(runner, connection):
        upgrade(runner, connection)
        _damage_artifact_fts(path)

    monkeypatch.setattr(SQLiteMigrationRunner, "_upgrade", external_write)
    with pytest.raises(MigrationError, match="verification_failed"):
        prepare_server_storage(settings)


def test_current_server_skips_store_wide_audits_but_verify_still_runs_them(tmp_path):
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    path = tmp_path / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    prepare_server_storage(settings)
    statements = []

    def capture(connection, _cursor, sql, *_args):
        if connection.dialect.name == "sqlite":
            statements.append(sql.lower())

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        with TestClient(create_server_app(settings=settings)):
            pass
        assert any("pc_artifact_processing_schema" in sql for sql in statements)
        assert not any("foreign_key_check" in sql or "quick_check" in sql for sql in statements)
        assert not any("from pc_dream_runs" in sql and "principal_key" in sql for sql in statements)
        statements.clear()
        assert deployment_runner(settings, startup=True).verify().state == "ready"
        assert any("foreign_key_check" in sql for sql in statements)
        assert any("quick_check" in sql for sql in statements)
        assert any("from pc_dream_runs" in sql and "principal_key" in sql for sql in statements)
    finally:
        event.remove(Engine, "before_cursor_execute", capture)


@pytest.mark.parametrize(
    ("statement", "code"),
    [
        ("DELETE FROM pc_lexical_projection_versions", "projection_migration_required"),
        ("DELETE FROM pc_topic_memory_retrieval_shape", "embedding_profile_mismatch"),
        ("DELETE FROM pc_artifact_processing_schema", "recovery_required"),
        ("UPDATE pc_artifact_processing_schema SET config_manifest='[]'", "incompatible_processing_configuration"),
    ],
)
def test_current_storage_still_requires_persisted_declarations(tmp_path, statement, code):
    path = tmp_path / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_storage(settings)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(statement)
    with pytest.raises(MigrationError, match=code):
        prepare_server_storage(settings)


def test_admission_requires_binding_declaration_even_without_a_comparison_target(tmp_path):
    path = tmp_path / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_storage(settings)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE pc_artifact_processing_schema SET config_manifest='{}'")
    runner = SQLiteMigrationRunner(path, server_bundle(), startup=True)
    with pytest.raises(MigrationError, match="incompatible_processing_configuration"):
        runner.plan(backup_policy="skip", admission_only=True)


def test_upgrade_progress_only_reports_committed_revisions_and_safe_error_codes(tmp_path, monkeypatch):
    from powercontext.service import startup_progress

    path = tmp_path / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    events = []

    def capture(phase, **fields):
        if phase == "committed":
            with closing(sqlite3.connect(path)) as other:
                assert other.execute("SELECT version_num FROM pc_schema_revision").fetchall() == [(fields["revision"],)]
        events.append((phase, fields))

    monkeypatch.setattr(startup_progress, "report_startup", capture)
    prepare_server_storage(settings)
    assert events[0][0] == "checking"
    assert events[1][0] == "waiting_for_lock"
    committed = [fields["revision"] for phase, fields in events if phase == "committed"]
    assert tuple(committed) == server_bundle().revisions
    applying = [fields for phase, fields in events if phase == "applying"]
    assert [fields["applying"] for fields in applying] == committed
    assert [fields["revision"] for fields in applying] == [None, *committed[:-1]]
    assert events[-1][0] == "verified"
    events.clear()
    prepare_server_storage(settings)
    assert events == [("checking", {}), ("verified", {"revision": committed[-1]})]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP INDEX ix_pc_dream_runs_proposal_fingerprint")
    with pytest.raises(MigrationError, match="incompatible_schema"):
        prepare_server_storage(settings)
    assert events[-1] == ("failed", {"error_code": "incompatible_schema"})


def test_current_startup_rejects_incompatible_or_missing_vector_profile(tmp_path):
    path = tmp_path / "current.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_storage(settings, embedding_profile=profile(3))
    with pytest.raises(MigrationError, match="embedding_profile_mismatch"):
        prepare_server_storage(settings, embedding_profile=profile(4))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DELETE FROM pc_server_storage_profile")
    with pytest.raises(MigrationError, match="embedding_profile_mismatch"):
        prepare_server_storage(settings, embedding_profile=profile(3))
