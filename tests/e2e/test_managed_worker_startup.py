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

"""Cold-start admission for built-in workers on managed storage."""

import asyncio
import json
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from multiprocessing import get_context

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url

from powercontext.builtin.artifacts.topic_memory import (
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    TopicMemoryCapabilityError,
    TopicMemoryStorageInvariantError,
)
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import ProcessingSchemaNotReadyError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.portability import BundleRecoveryRequiredError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS, FamilyWorkerSpec, run_family_worker
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryWorkerSpec, run_topic_memory_worker
from powercontext.server.factory import create_server_app
from powercontext.server.settings import ServerSettings
from tests.builtin.persistence.test_server_vector_migrations import ControlledEmbedding, profile
from tests.e2e.server_storage import prepare_server_database
from tests.processing_claims import claim_intent


@contextmanager
def _worker_table_reads(config):
    database = make_url(config.database.url).database
    reads = set()

    def record(action, table, _column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and table.startswith("pc_"):
            reads.add(table)
        return sqlite3.SQLITE_OK

    def observe(connection):
        if connection.engine.url.database != database:
            return
        dbapi = connection.connection.dbapi_connection
        if isinstance(dbapi, sqlite3.Connection):
            dbapi.set_authorizer(record)
        else:
            dbapi.run_async(lambda driver: driver.set_authorizer(record))

    event.listen(Engine, "engine_connect", observe)
    try:
        yield reads
    finally:
        event.remove(Engine, "engine_connect", observe)


def _observe_dream_work(entrypoint, config, assignment):
    with _worker_table_reads(config) as reads:
        result = entrypoint(assignment)
    assert "pc_dream_runs" in reads
    return result


@pytest.mark.parametrize(
    ("family", "dream_enabled"), [("memory", False), ("topic-memory", False), ("topic-memory", True)]
)
def test_spawned_worker_completes_with_unregistered_intent(tmp_path, family, dream_enabled):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"),
        runtime=RuntimeConfig(dream_enabled=dream_enabled),
        inference=InferenceConfig(generation_model="test"),
    )
    prepare_server_database(settings)
    config = BuiltinConfig(database=settings.database, runtime=settings.runtime, inference=settings.inference)
    if family == "topic-memory":
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        entrypoint = partial(run_topic_memory_worker, TopicMemoryWorkerSpec(config=config))
    else:
        binding = FAMILY_BINDINGS[family]
        entrypoint = partial(run_family_worker, FamilyWorkerSpec(config=config))
    if dream_enabled:
        entrypoint = partial(_observe_dream_work, entrypoint, config)

    async def run():
        intents = ArtifactProcessingIntentRepository()
        async with open_builtin_contexts(config) as contexts:
            async with contexts.database.transaction() as connection:
                accepted = await intents.request(connection, "scope", binding)
                # A domain-wide scan rejects this unrelated row even when Atomic verification is skipped.
                await intents.request(connection, "scope", "unregistered-binding")
                # The Worker commits under the claim that the consuming node took for it.
                await claim_intent(connection, "scope", binding, "managed-worker")
            assignment = ArtifactProcessingWorkAssignment(
                binding_name=binding,
                artifact_family=family,
                scope_id="scope",
                worker_id="managed-worker",
                claimed_request_generation=accepted.requested_generation,
            )
            launcher = SpawnArtifactProcessingWorkerLauncher(entrypoint)
            handle = await launcher.start(assignment)
            try:
                completion = await asyncio.wait_for(handle.wait(), timeout=60)
                assert completion.outcome == "succeeded"
            finally:
                await handle.terminate()
            async with contexts.database.transaction() as connection:
                acknowledged = await intents.load(connection, "scope", binding)
                assert acknowledged is not None and acknowledged.handled_generation == accepted.requested_generation

        with pytest.raises(MigrationError, match="unsupported_task_format"):
            async with open_builtin_contexts(config):
                pass

    asyncio.run(run())
    with pytest.raises(MigrationError, match="unsupported_task_format"):
        prepare_server_storage(settings)
    with pytest.raises(MigrationError, match="unsupported_task_format"):
        deployment_runner(settings).verify()


@pytest.mark.parametrize(
    ("sql", "error", "match"),
    [
        ("UPDATE pc_schema_revision SET version_num='unknown'", MigrationError, "migration_required"),
        ("DROP INDEX ix_pc_processing_intent_binding_sequence", MigrationError, "incompatible_schema"),
        ("UPDATE pc_artifact_processing_schema SET phase='preparing'", ProcessingSchemaNotReadyError, "not ready"),
        (
            "UPDATE pc_artifact_processing_schema SET config_manifest=json_set(config_manifest, '$.mode', 'dedicated')",
            ProcessingSchemaNotReadyError,
            "configuration differs",
        ),
    ],
    ids=["revision", "layout", "processing-phase", "processing-config"],
)
def test_worker_rejects_unready_database(tmp_path, sql, error, match):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(sql)
    with pytest.raises(error, match=match):
        asyncio.run(_open_worker(config))


def _observe_admission(config, embedding, error, match):
    # Stop at admission so legitimate queries for an assigned job are outside the observation.
    snapshot = None
    with _worker_table_reads(config) as reads, pytest.raises(error, match=match) if error else nullcontext():
        snapshot = asyncio.run(_open_worker(config, embedding=embedding))
    return reads, snapshot


@pytest.mark.parametrize(
    ("vector", "sql", "error", "match"),
    [
        (False, None, None, None),
        (True, None, None, None),
        (
            False,
            "DELETE FROM pc_topic_memory_retrieval_shape",
            TopicMemoryStorageInvariantError,
            "missing-retrieval-shape",
        ),
        (
            True,
            "UPDATE pc_topic_memory_retrieval_shape SET shape='fts', profile_fingerprint=NULL",
            TopicMemoryCapabilityError,
            "retrieval-shape",
        ),
        (
            True,
            "UPDATE pc_topic_memory_retrieval_shape SET profile_fingerprint='other'",
            TopicMemoryCapabilityError,
            "retrieval-shape",
        ),
    ],
    ids=["fts", "hybrid", "missing", "wrong-shape", "wrong-fingerprint"],
)
def test_spawned_worker_checks_shape_without_business_table_reads(tmp_path, vector, sql, error, match):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    embedding = ControlledEmbedding(profile(3)) if vector else None
    prepare_server_database(
        ServerSettings(database=config.database), embedding_profile=embedding.profile if embedding else None
    )
    if sql:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(sql)
    reads = set()
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as executor:

        def invoke():
            observed, snapshot = executor.submit(_observe_admission, config, embedding, error, match).result(timeout=60)
            if vector and error is None:
                assert "pc_vector_backfill_state" in observed
                observed.remove("pc_vector_backfill_state")
            reads.update(observed)
            return snapshot

        snapshot = invoke()
        if vector and error is None:
            assert snapshot.atomic_memory.status == snapshot.topic_memory.status == "ready"
            # Empty families start ready. Simulate unfinished verification while the worker stays alive.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE pc_vector_backfill_state SET status='running', verified_at=NULL")
            pending = invoke()
            assert pending.atomic_memory.status == pending.topic_memory.status == "running"
            with TestClient(
                create_server_app(settings=ServerSettings(database=config.database), embedding_model=embedding)
            ):
                refreshed = invoke()
            assert refreshed.atomic_memory.status == refreshed.topic_memory.status == "ready"

    assert "pc_topic_memory_retrieval_shape" in reads
    assert reads <= {
        "pc_schema_revision",
        "pc_server_storage_profile",
        "pc_portable_restore_receipts",
        "pc_artifact_processing_schema",
        "pc_topic_memory_retrieval_shape",
        # Opening contexts also bootstraps the default Scope.
        "pc_scopes",
        "pc_scope_settings",
        "pc_scope_creation_requests",
        "pc_scope_context_references",
        "pc_scope_external_references",
    }


def test_storage_only_worker_validates_shape_without_reading_backfill_progress(tmp_path):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"))
    embedding_profile = profile(3)
    prepare_server_database(ServerSettings(database=config.database), embedding_profile=embedding_profile)

    async def open_worker():
        async with open_builtin_contexts(
            config, _topic_memory_worker=True, _storage_embedding_profile=embedding_profile
        ):
            pass

    with _worker_table_reads(config) as reads:
        asyncio.run(open_worker())
    assert "pc_topic_memory_retrieval_shape" in reads
    assert "pc_vector_backfill_state" not in reads


async def _open_worker(config, *, recovery=False, embedding=None):
    async with open_builtin_contexts(
        config, embedding_model=embedding, _topic_memory_worker=True, _archive_recovery=recovery
    ) as contexts:
        return contexts.vector_readiness.snapshot


def test_worker_rejects_incomplete_maintenance_history(tmp_path):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"))
    settings = ServerSettings(database=config.database)
    prepare_server_database(settings)
    path = tmp_path / "worker.db.pc-migration-state" / "maintenance.json"
    evidence = json.loads(path.read_text())
    evidence["state"] = "active"
    path.write_text(json.dumps(evidence))
    with pytest.raises(MigrationError, match="recovery_required"):
        asyncio.run(_open_worker(config))


def test_worker_rejects_incomplete_restore_even_in_recovery(tmp_path):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO pc_portable_restore_receipts "
            "(bundle_id, format_version, total_digest, status, record_count, inserted, already_present, "
            "projections_ready, updated_at) "
            "VALUES ('partial', 1, 'sha256:digest', 'authoritative_restored', 0, 0, 0, false, CURRENT_TIMESTAMP)"
        )
    for recovery in (False, True):
        with pytest.raises(BundleRecoveryRequiredError):
            asyncio.run(_open_worker(config, recovery=recovery))
