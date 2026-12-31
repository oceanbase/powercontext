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
import os
import shutil
import sqlite3
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
from multiprocessing import get_context
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import Engine, event
from sqlalchemy.engine import make_url

from powercontext.builtin.artifacts.topic_memory import (
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    TopicMemoryCapabilityError,
    TopicMemoryStorageInvariantError,
)
from powercontext.builtin.persistence.migrations import deployment
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import (
    WorkerSQLiteChecks,
    prepare_server_storage,
    worker_sqlite_checks,
)
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.processing_migration import ProcessingSchemaNotReadyError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.portability import BundleRecoveryRequiredError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS, FamilyWorkerSpec, run_family_worker
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_queue import InMemoryArtifactProcessingQueue
from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryWorkerSpec, run_topic_memory_worker
from powercontext.builtin.sources import ContentCapture
from powercontext.server.factory import create_server_app
from powercontext.server.settings import ServerSettings
from tests.builtin.persistence.test_server_vector_migrations import ControlledEmbedding, profile
from tests.e2e.server_storage import prepare_server_database
from tests.e2e.topic_memory_product.common import start_loopback_server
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


@pytest.fixture(params=["cold", "reused"])
def worker_open(request):
    """Check the same admission contract on a fresh and an already initialized worker."""

    def warm_up(config):
        if request.param == "reused":
            asyncio.run(_open_worker(config))

    token = worker_sqlite_checks.set(WorkerSQLiteChecks() if request.param == "reused" else None)
    try:
        yield warm_up
    finally:
        worker_sqlite_checks.reset(token)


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
def test_worker_rejects_unready_database(tmp_path, sql, error, match, worker_open):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    worker_open(config)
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
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as executor:

        def invoke():
            return executor.submit(_observe_admission, config, embedding, error, match).result(timeout=60)

        reads, snapshot = invoke()
        if vector and error is None:
            assert snapshot.atomic_memory.pending and snapshot.topic_memory.pending
            # The Server verifies both empty families while the spawned worker stays alive.
            with TestClient(
                create_server_app(settings=ServerSettings(database=config.database), embedding_model=embedding)
            ):
                next_reads, refreshed = invoke()
            assert refreshed.atomic_memory.status == refreshed.topic_memory.status == "ready"
            reads |= next_reads

    assert "pc_topic_memory_retrieval_shape" in reads
    # Each vector-enabled invocation needs the current per-family readiness
    # snapshot. Projection and Artifact tables must still remain untouched.
    if vector and error is None:
        assert "pc_vector_backfill_state" in reads
        reads = reads - {"pc_vector_backfill_state"}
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


def test_worker_rejects_incomplete_maintenance_history(tmp_path, worker_open):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"))
    settings = ServerSettings(database=config.database)
    prepare_server_database(settings)
    worker_open(config)
    path = tmp_path / "worker.db.pc-migration-state" / "maintenance.json"
    evidence = json.loads(path.read_text())
    evidence["state"] = "active"
    path.write_text(json.dumps(evidence))
    with pytest.raises(MigrationError, match="recovery_required"):
        asyncio.run(_open_worker(config))


def test_worker_rejects_incomplete_restore_even_in_recovery(tmp_path, worker_open):
    path = tmp_path / "worker.db"
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
    prepare_server_database(ServerSettings(database=config.database))
    worker_open(config)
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


@pytest.mark.parametrize("resource", ["server_resources/manifest.json", "server_sources/1.4.0/registration.json"])
def test_worker_rechecks_installed_resources_between_opens(tmp_path, monkeypatch, resource):
    config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"))
    prepare_server_database(ServerSettings(database=config.database))
    installed = Path(deployment.__file__).parent
    for folder in ("server_resources", "server_sources"):
        shutil.copytree(installed / folder, tmp_path / folder)
    monkeypatch.setattr(deployment, "__file__", str(tmp_path / "deployment.py"))

    checks = WorkerSQLiteChecks()
    token = worker_sqlite_checks.set(checks)
    try:
        asyncio.run(_open_worker(config))
        base, bridge = checks.base, checks.bridge
        assert base is not None and bridge is not None
        asyncio.run(_open_worker(config))
        assert checks.base is base and checks.bridge is bridge
        # Leave the live database untouched. Either input changing invalidates the pair.
        path = tmp_path / resource
        data = json.loads(path.read_text())
        if path.name == "registration.json":
            data["remove_resources"] = ["unknown.sql"]
        else:
            data["sqlite_fingerprints"] = {}
        path.write_text(json.dumps(data))
        with pytest.raises(MigrationError, match="invalid_bundle"):
            asyncio.run(_open_worker(config))
    finally:
        worker_sqlite_checks.reset(token)


_last_assignment: ContextVar[str | None] = ContextVar("last_assignment", default=None)


def _observe_topic_assignment(spec, trace, assignment):
    # Deliberately leave a value behind to detect leaking a job's context into its successor.
    assert _last_assignment.get() is None
    _last_assignment.set(assignment.worker_id)
    checks = worker_sqlite_checks.get()
    assert checks is not None
    previous = checks.base
    result = run_topic_memory_worker(spec, assignment)
    observation = {
        "pid": os.getpid(),
        "scope": assignment.scope_id,
        "worker_id": assignment.worker_id,
        "generation": assignment.claimed_request_generation,
        "reused": previous is not None and checks.base is previous,
        "noop": result.noop,
    }
    with trace.open("a") as stream:
        print(json.dumps(observation), file=stream)
    return result


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker reuse")
@pytest.mark.parametrize(("next_scope", "idle_seconds"), [("b", 0), ("a", 2.5)], ids=["different-scope", "after-idle"])
def test_topic_worker_reuses_layout_across_scopes_and_idle_periods(tmp_path, next_scope, idle_seconds):
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"),
        inference=InferenceConfig(generation_model="test"),
    )
    prepare_server_database(
        ServerSettings(database=config.database, runtime=config.runtime, inference=config.inference)
    )
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    trace = tmp_path / "assignments.jsonl"

    async def run():
        launcher = SpawnArtifactProcessingWorkerLauncher(
            partial(_observe_topic_assignment, TopicMemoryWorkerSpec(config=config), trace), reuse=True
        )
        intents = ArtifactProcessingIntentRepository()
        async with open_builtin_contexts(config) as contexts:
            try:
                for worker_id, scope in (("first", "a"), ("second", next_scope)):
                    async with contexts.database.transaction() as connection:
                        request = await intents.request(connection, scope, binding)
                        await claim_intent(connection, scope, binding, worker_id)
                    generation = request.requested_generation
                    assignment = ArtifactProcessingWorkAssignment(binding, scope, "topic-memory", generation, worker_id)
                    handle = await launcher.start(assignment)
                    assert (await asyncio.wait_for(handle.wait(), timeout=60)).outcome == "succeeded"
                    async with contexts.database.transaction() as connection:
                        intent = await intents.load(connection, scope, binding)
                        assert intent is not None and intent.handled_generation == generation
                    if worker_id == "first" and idle_seconds:
                        await asyncio.sleep(idle_seconds)
            finally:
                await launcher.drain_idle()

    asyncio.run(run())
    first, second = map(json.loads, trace.read_text().splitlines())
    assert first["pid"] == second["pid"]
    assert not first["reused"] and second["reused"]


@pytest.fixture
def topic_generation():
    app = FastAPI()
    generating = threading.Event()
    resume = threading.Event()
    history = []

    @app.post("/v1/chat/completions")
    async def generate(request: Request):
        payload = await request.json()
        window = json.loads(payload["messages"][-1]["content"])
        (evidence,) = window["evidence"]
        evidence_ids = [evidence["evidence_id"]]
        if "TopicMemoryProbeOutput" in json.dumps(payload):
            output = {"probes": [{"query": "zircon", "evidence_ids": evidence_ids}]}
        else:
            candidates = window["historical"]
            detail = json.loads(evidence["content"])["content"]
            history.append((detail, [item["detail"] for item in candidates]))
            if len(history) == 1:
                generating.set()
                assert await asyncio.to_thread(resume.wait, 60)
            content = {"title": "Zircon release", "summary": detail, "detail": detail}
            proposal = {"content": content, "evidence_ids": evidence_ids}
            if candidates:
                proposal["candidate_id"] = candidates[0]["candidate_id"]
            output = {"proposals": [proposal]}
        return {
            "id": "topic-reuse",
            "object": "chat.completion",
            "created": 0,
            "model": "test",
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(output)}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }

    provider = start_loopback_server(app)
    try:
        yield provider.base_url, history, generating, resume
    finally:
        resume.set()
        provider.stop()


async def _assert_topic_revisions(contexts, scope_id, sources):
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    (head,) = await contexts.browse_topic_memories(scope_id, limit=2)
    async with contexts.database.transaction() as connection:
        revisions = await contexts.repositories.artifacts.revisions(
            connection, scope_id, "topic-memory", head.artifact_ref.artifact_id
        )
        cursor = await contexts.repositories.cursors.load(connection, scope_id, binding)
        intent = await ArtifactProcessingIntentRepository().load(connection, scope_id, binding)
    assert cursor is not None and cursor.cursor.sequence == len(sources)
    assert intent is not None and intent.requested_generation == intent.handled_generation == len(sources)
    assert [(rev.content.detail, [ref.source_id for ref in rev.lineage.sources]) for rev in revisions] == sources


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker reuse")
@pytest.mark.parametrize("interleave", [False, True], ids=["same-scope", "queued-scope"])
def test_reused_topic_worker_reads_late_source_and_isolates_committed_history(tmp_path, interleave, topic_generation):
    base_url, history, generating, resume = topic_generation
    trace = tmp_path / "assignments.jsonl"
    binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING

    async def run():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}"),
            inference=InferenceConfig(
                generation_model="openai-chat:topic-reuse",
                generation_base_url=AnyHttpUrl(f"{base_url}/v1"),
                generation_headers={"Authorization": SecretStr("Bearer local-fixture")},
            ),
        )
        prepare_server_database(
            ServerSettings(database=config.database, runtime=config.runtime, inference=config.inference)
        )
        launcher = SpawnArtifactProcessingWorkerLauncher(
            partial(_observe_topic_assignment, TopicMemoryWorkerSpec(config=config), trace), reuse=True
        )
        completed = asyncio.Queue()
        queued = asyncio.Event()

        class Queue(InMemoryArtifactProcessingQueue):
            async def put(self, binding_name, items, put_at):
                await super().put(binding_name, items, put_at)
                if any(item.scope_id == "b" for item in items):
                    queued.set()

        async with open_builtin_contexts(config) as contexts:

            async def capture(scope_id, source_id, detail):
                scope = await contexts.get(scope_id)
                await scope.sources.capture(ContentCapture(source_id=source_id, content=detail))
                assert await contexts.request_topic_memory_flush(scope_id)

            pending = "Zircon release is pending."
            delayed = "Zircon release is delayed."
            shipped = "Zircon release shipped."
            await capture("a", "first", pending)
            async with (
                ArtifactProcessingSupervisor(
                    database=contexts.database,
                    bindings=(ArtifactProcessingBinding(binding, "topic-memory", launcher, max_workers=1),),
                    lease_mode="single-process",
                    queue=Queue(),
                    processing_observer=lambda _family, outcome, _duration: completed.put_nowait(outcome),
                ) as supervisor,
                asyncio.timeout(90),
            ):
                # Freeze A's first Target. If B is waiting, it must get the only slot before A's successor.
                assert await asyncio.to_thread(generating.wait, 60)
                try:
                    if interleave:
                        await capture("b", "other", delayed)
                        supervisor.wake(binding)
                        await queued.wait()
                    await capture("a", "second", shipped)
                    supervisor.wake(binding)
                finally:
                    resume.set()
                for _ in range(3 if interleave else 2):
                    assert await completed.get() == "success"

            jobs = list(map(json.loads, trace.read_text().splitlines()))
            expected = [("a", 1), ("b", 1), ("a", 2)] if interleave else [("a", 1), ("a", 2)]
            assert [(job["scope"], job["generation"]) for job in jobs] == expected
            assert len({job["pid"] for job in jobs}) == 1
            assert len({job["worker_id"] for job in jobs}) == len(jobs)
            assert not any(job["noop"] for job in jobs)
            assert not jobs[0]["reused"] and all(job["reused"] for job in jobs[1:])
            # Both Scopes probe for the same term. Only A's second proposal may see A's first revision.
            expected_history = [(pending, [])]
            if interleave:
                expected_history.append((delayed, []))
            assert history == [*expected_history, (shipped, [pending])]

            await _assert_topic_revisions(contexts, "a", [(pending, ["first"]), (shipped, ["second"])])
            if interleave:
                await _assert_topic_revisions(contexts, "b", [(delayed, ["other"])])

    asyncio.run(run())
