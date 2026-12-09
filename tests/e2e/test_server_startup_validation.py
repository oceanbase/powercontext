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
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.artifacts.topic_memory import TopicMemoryCapabilityError
from powercontext.builtin.persistence.migrations import server_readiness
from powercontext.builtin.persistence.migrations.locking import local_migration_lock
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage, server_startup_storage
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.seekdb import profile as seekdb_profile
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.portability import BundleRecoveryRequiredError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.builtin.persistence.test_server_vector_migrations import ControlledEmbedding, profile


def _damage_artifact_fts(path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_fts (scope_id,family,artifact_id,revision,searchable_text) "
            "VALUES ('scope','skill','stale',1,'text')"
        )


@pytest.mark.parametrize("entry", ["server", "sdk", "worker"])
def test_subsequent_opens_still_reject_projection_damage(tmp_path, entry):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))
    app = create_server_app(settings=settings)
    with TestClient(app):
        pass
    _damage_artifact_fts(path)

    async def reopen():
        async with open_builtin_contexts(
            BuiltinConfig(database=settings.database), _topic_memory_worker=entry == "worker"
        ):
            pytest.fail("Damaged storage was admitted")

    with pytest.raises(MigrationError, match="projection_verification_failed"):
        if entry == "server":
            with TestClient(app):
                pytest.fail("Damaged storage was admitted")
        else:
            asyncio.run(reopen())


@pytest.mark.parametrize("change", ["failed_startup", "spawned_task_during_scope", "replaced_database"])
def test_startup_scope_cannot_authorize_another_open(tmp_path, change):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))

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


@pytest.mark.parametrize("change", ["schema", "maintenance", "lock", "restore"])
def test_reused_data_validation_still_checks_live_admission(tmp_path, change):
    path = tmp_path / "managed.db"
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))

    async def reopen():
        assert isinstance(settings.database, SQLiteConfig)
        async with server_startup_storage(settings):
            if change == "maintenance":
                journal = path.with_name(path.name + ".pc-migration-state") / "maintenance.json"
                evidence = json.loads(journal.read_text())
                evidence["state"] = "active"
                journal.write_text(json.dumps(evidence))
            elif change in {"schema", "restore"}:
                with closing(sqlite3.connect(path)) as connection, connection:
                    if change == "schema":
                        connection.execute("DROP INDEX ix_pc_dream_runs_proposal_fingerprint")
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
        "maintenance": "recovery_required",
        "lock": "migration_locked",
        "restore": None,
    }
    with pytest.raises(BundleRecoveryRequiredError if change == "restore" else MigrationError, match=expected[change]):
        asyncio.run(reopen())


def test_startup_validation_does_not_cover_another_runtime_vector_profile(tmp_path):
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'managed.db'}"))
    embedding = profile(3)

    async def reopen():
        async with server_startup_storage(settings, embedding_profile=embedding):
            embedding.dimension = 4
            async with open_builtin_contexts(
                BuiltinConfig(database=settings.database),
                embedding_model=ControlledEmbedding(embedding),
            ):
                pytest.fail("Startup validation admitted another embedding space")

    with pytest.raises(TopicMemoryCapabilityError, match="retrieval-shape"):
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
        validated = server_readiness._record_validated_startup(config_a, "v1_6_0", None)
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
