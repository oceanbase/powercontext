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

"""Historical vectors become recallable without blocking normal Server operations."""

import asyncio
import json
import logging
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference.models import EmbeddingResult
from powercontext.builtin.persistence.atomic_memory_index import atomic_memory_profile_fingerprint
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.composition import open_builtin_contexts, open_builtin_runtime
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings

BACKFILL_CAPABILITIES = "/v1/capabilities?include_vector_backfill=true"
PROFILE = EmbeddingProfile(profile_id="backfill-test", model="fixture", dimension=3)


def migrate(path, profile=None):
    configuration = {"processing_manifest": canonical_processing_manifest(BuiltinConfig())}
    if profile is not None:
        configuration.update(embedding_enabled=True, embedding_profile=profile.model_dump(mode="json"))
    runner = SQLiteMigrationRunner(path, server_bundle(embedding_profile=profile), configuration=configuration)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    return runner, plan


def settings(path):
    return ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), mcp=McpConfig(enabled=False))


class AsyncThreadEvent:
    """A test gate signaled by the client thread, without blocking async shutdown."""

    def __init__(self):
        self._set = False
        self._lock = threading.Lock()
        self._waiters = []

    def set(self):
        with self._lock:
            self._set = True
            for loop, waiter in self._waiters:
                loop.call_soon_threadsafe(waiter.set)
            self._waiters.clear()

    async def wait(self):
        with self._lock:
            if self._set:
                return
            waiter = asyncio.Event()
            self._waiters.append((asyncio.get_running_loop(), waiter))
        await waiter.wait()


class BlockingEmbedding:
    profile = PROFILE

    def __init__(self):
        self.started = threading.Event()
        self.release = AsyncThreadEvent()
        self.calls = []

    async def embed(self, texts, /):
        self.calls.append(texts)
        if any("Historical" in text for text in texts):
            self.started.set()
            await self.release.wait()
        return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))


def wait_ready(client, family="atomic-memory"):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"][family]
        if state["status"] == "ready":
            return
        assert state["status"] != "failed", state
        time.sleep(0.02)
    pytest.fail("Backfill did not finish")


def seed_history(path, texts=("Historical project knowledge.",)):
    migrate(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version)"
            " VALUES ('scope','title','summary','scope','title','summary',1)"
        )

    async def seed():
        async with open_builtin_contexts(BuiltinConfig(database=settings(path).database)) as contexts:
            created = await contexts.records.create_atomic_memories(
                "scope", tuple({"kind": "fact", "text": text} for text in texts)
            )
            assert len(created) == len(texts)

    if texts:
        asyncio.run(seed())


def test_unmanaged_runtime_does_not_install_server_backfill_storage(tmp_path):
    path = tmp_path / "unmanaged.db"

    async def open_local():
        async with open_builtin_contexts(BuiltinConfig(database=settings(path).database)):
            pass

    asyncio.run(open_local())
    with sqlite3.connect(path) as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='pc_vector_backfill_state'").fetchone()


def test_standalone_runtime_does_not_start_backfill_during_export_or_maintenance(tmp_path):
    path = tmp_path / "managed.db"
    seed_history(path)
    migrate(path, PROFILE)
    model = BlockingEmbedding()

    async def open_offline():
        config = BuiltinConfig(database=settings(path).database)
        for dispatch in (True, False):
            async with open_builtin_runtime(config, embedding_model=model, dispatch_processing=dispatch) as runtime:
                states = (await runtime.capabilities()).vector_backfill
                assert states is not None and states["atomic-memory"]["status"] == "running"
                assert states["topic-memory"]["status"] == "ready"

    asyncio.run(open_offline())
    assert not model.calls
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM pc_vector_backfill_state").fetchone() == (0,)


def test_experience_first_enable_serves_text_until_both_vectors_are_ready(tmp_path):
    from powercontext.builtin.runtime import open_builtin_runtime
    from tests.builtin.runtime.test_artifact_search import _approve, _scope

    path = tmp_path / "experience.db"
    migrate(path)

    async def seed():
        async with open_builtin_runtime(BuiltinConfig(database=settings(path).database)) as runtime:
            scope = await _scope(runtime)
            ref, _ = await _approve(runtime, scope, "experience", "Historical rollback")
            return scope, ref

    scope, ref = asyncio.run(seed())
    runner, _ = migrate(path, PROFILE)
    model = BlockingEmbedding()
    endpoint = f"/v1/scopes/{scope}/artifacts/experience/search"

    def prepare_mode(client):
        response = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": scope,
                "query": "rollback",
                "include_receipt": True,
                "assembly": {"sections": [{"family": "experience", "limit": 1}]},
            },
        )
        assert response.status_code == 200, response.text
        groups = response.json()["receipt"]["retrieval"]["searches"]
        return next(group["mode"] for group in groups if group["family"] == "experience")

    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        assert model.started.wait(5)
        states = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]
        assert states["experience"]["status"] == "running"
        assert prepare_mode(client) == "fts"
        assert states["atomic-memory"]["status"] == states["topic-memory"]["status"] == "ready"
        assert client.post(endpoint, json={"query": "rollback"}).json()["results"][0]["artifact_id"] == ref.artifact_id
        for mode in ("vector", "hybrid"):
            response = client.post(endpoint, json={"query": "rollback", "mode": mode})
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "vector_not_ready"
        model.release.set()
        wait_ready(client, "experience")
        assert prepare_mode(client) == "hybrid"
        response = client.post(endpoint, json={"query": "rollback", "mode": "hybrid"})
        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["artifact_id"] == ref.artifact_id
    assert runner.verify().state == "ready"
    with sqlite3.connect(path) as connection:
        assert set(connection.execute("SELECT channel FROM pc_experience_embeddings")) == {
            ("trigger",),
            ("resolution",),
        }


def test_first_enable_at_current_head_serves_fts_then_publishes_ready(tmp_path):
    path = tmp_path / "managed.db"
    seed_history(path)
    evidence_path = path.with_name(path.name + ".pc-migration-state") / "maintenance.json"
    original_history = json.loads(evidence_path.read_text())["release_checksums"]
    with sqlite3.connect(path) as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='pc_vector_backfill_state'").fetchone()
    runner, plan = migrate(path, PROFILE)
    assert plan.revisions == ()
    assert plan.domain_steps == ("embedding_enablement",)
    assert runner.verify().state == "ready"
    evidence = json.loads(evidence_path.read_text())
    assert evidence["embedding_enablement"]["source_release_checksums"] == original_history
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM pc_vector_backfill_state").fetchone() == (0,)
    model = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        assert model.started.wait(5)
        assert "vector_backfill" not in client.get("/v1/capabilities").json()
        capabilities = client.get(BACKFILL_CAPABILITIES).json()
        assert capabilities["vector_backfill"]["atomic-memory"]["status"] == "running"
        assert capabilities["vector_backfill"]["topic-memory"]["status"] == "ready"
        assert "vector" not in capabilities["search_modes"]
        request = {"scope_id": "scope", "query": "Historical project", "mode": "fts"}
        result = client.post("/v1/memory/search", json=request)
        assert result.status_code == 200, result.text
        assert result.json()["hits"]
        automatic = client.post("/v1/memory/search", json={**request, "mode": "auto"})
        assert automatic.status_code == 200 and automatic.json()["hits"], automatic.text
        explicit = client.post("/v1/memory/search", json={**request, "mode": "vector"})
        assert explicit.status_code == 503, explicit.text
        assert explicit.json()["error"]["code"] == "vector_not_ready"
        written = client.post(
            "/v1/memory/remember", json={"scope_id": "scope", "kind": "fact", "text": "New project knowledge."}
        )
        assert written.status_code == 200, written.text
        model.release.set()
        wait_ready(client)
        assert "vector" in client.get("/v1/capabilities").json()["search_modes"]
        result = client.post("/v1/memory/search", json={**request, "mode": "vector"})
        assert result.status_code == 200, result.text
        assert len(result.json()["hits"]) == 2


@pytest.mark.parametrize("interrupted", ["running", "verifying"])
def test_shutdown_resumes_and_completed_restart_does_not_call_model(tmp_path, interrupted):
    path = tmp_path / "restart.db"
    seed_history(path)
    migrate(path, PROFILE)
    blocked = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=blocked)):
        assert blocked.started.wait(5)
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT status,cursor_json FROM pc_vector_backfill_state WHERE family='atomic-memory'"
        ).fetchone() == ("running", None)
        if interrupted == "verifying":
            # A completed scan with a missing vector must restart before the saved cursor.
            connection.execute(
                "UPDATE pc_vector_backfill_state SET status='verifying',cursor_json=? WHERE family='atomic-memory'",
                (json.dumps(["scope", "zzz"]),),
            )
    resumed = BlockingEmbedding()
    resumed.release.set()
    with TestClient(create_server_app(settings=settings(path), embedding_model=resumed)) as client:
        wait_ready(client)
    assert resumed.started.is_set()
    complete = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=complete)) as client:
        assert client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["atomic-memory"]["status"] == "ready"
    # The existing Server readiness probe may call the model independently.
    assert not complete.started.is_set()


def _seed_topic(path):
    from powercontext.builtin.artifacts.topic_memory import TopicMemoryContent, TopicMemoryDraft
    from powercontext.builtin.artifacts.topic_memory.chunking import prepare_topic_memory_projection

    migrate(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO pc_scopes (scope_id,title,summary,scope_id_search,title_search,summary_search,version)"
            " VALUES ('default','title','summary','default','title','summary',1)"
        )

    async def seed():
        async with open_builtin_contexts(BuiltinConfig(database=settings(path).database)) as contexts:
            content = TopicMemoryContent(
                title="Historical topic",
                summary="Project history",
                detail="Historical details. " * 120 + "\n\nMore project details.",
            )
            async with contexts.database.transaction() as connection:
                await contexts.repositories.topic_memories.publish_create(
                    connection,
                    "default",
                    "topic-a",
                    TopicMemoryDraft(content=content),
                    prepare_topic_memory_projection(content),
                )

    asyncio.run(seed())


def test_restore_unrelated_scope_before_first_topic_backfill(tmp_path):
    from powercontext.builtin.scope import ScopeDraft

    path = tmp_path / "target.db"
    _seed_topic(path)
    migrate(path, PROFILE)
    model = BlockingEmbedding()
    model.release.set()

    async def authorize(_scopes):
        pass

    async def restore():
        archive = tmp_path / "other.pcb"
        async with open_builtin_contexts(BuiltinConfig()) as source:
            scope = await source.scopes.create(ScopeDraft(title="Other", summary="Empty", idempotency_key="other"))
            await source.portability.export([scope.scope_id], archive, authorize=authorize)
        config = BuiltinConfig(database=settings(path).database)
        async with open_builtin_contexts(config, embedding_model=model, _archive_recovery=True) as target:
            assert (await target.portability.restore(archive)).projections_ready

    asyncio.run(restore())
    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        wait_ready(client, "topic-memory")


def test_first_enable_rejects_a_truncated_topic_even_when_fts_matches(tmp_path):
    from powercontext.builtin.persistence.migrations.models import MigrationError

    path = tmp_path / "truncated.db"
    _seed_topic(path)
    with sqlite3.connect(path) as connection:
        last = connection.execute("SELECT max(chunk_ordinal) FROM pc_topic_memory_active_chunks").fetchone()[0]
        assert last > 0
        connection.execute("DELETE FROM pc_topic_memory_active_chunks WHERE chunk_ordinal=?", (last,))
        connection.execute("DELETE FROM pc_topic_memory_chunk_fts WHERE chunk_ordinal=?", (last,))
    with pytest.raises(MigrationError, match="domain_validation_failed") as caught:
        migrate(path, PROFILE)
    assert getattr(caught.value.__cause__, "code", None) == "incomplete-active-chunks"


def test_topic_backfill_uses_saved_chunks_without_rewriting_content(tmp_path):
    path = tmp_path / "topic.db"
    _seed_topic(path)
    with sqlite3.connect(path) as connection:
        chunks = connection.execute("SELECT * FROM pc_topic_memory_active_chunks").fetchall()
        body = connection.execute("SELECT content FROM pc_artifacts WHERE family='topic-memory'").fetchall()
    migrate(path, PROFILE)
    # Reopen with complete Atomic history, a pending Topic and no prior task rows.
    blocked = BlockingEmbedding()
    atomic_text = "Already indexed atomic fact."
    with TestClient(create_server_app(settings=settings(path), embedding_model=blocked)) as client:
        assert blocked.started.wait(5)
        added = client.post("/v1/memory/remember", json={"scope_id": "default", "kind": "fact", "text": atomic_text})
        assert added.status_code == 200, added.text
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM pc_vector_backfill_state")
    model = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        assert model.started.wait(5)
        caps = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]
        assert caps["atomic-memory"]["status"] == "ready"
        assert caps["topic-memory"]["status"] == "running"
        search = client.post("/v1/scopes/default/artifacts/topic-memory/search", json={"query": "Historical"})
        assert search.status_code == 200, search.text
        explicit = client.post(
            "/v1/scopes/default/artifacts/topic-memory/search", json={"query": "Historical", "mode": "hybrid"}
        )
        assert explicit.status_code == 503, explicit.text
        assert explicit.json()["error"]["code"] == "vector_not_ready"
        model.release.set()
        wait_ready(client, "topic-memory")
    assert not any(atomic_text in value for call in model.calls for value in call)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT * FROM pc_topic_memory_active_chunks").fetchall() == chunks
        assert connection.execute("SELECT content FROM pc_artifacts WHERE family='topic-memory'").fetchall() == body
        assert connection.execute("SELECT count(*) FROM pc_topic_memory_vector_chunks").fetchone()[0] == len(chunks)


def assert_backfill_failed(client, caplog, error_code):
    from powercontext.server.logging import JsonFormatter

    state = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["atomic-memory"]
        if state["status"] == "failed":
            break
        time.sleep(0.02)
    assert state == {"status": "failed", "last_error_code": error_code}
    logs = [record for record in caplog.records if getattr(record, "event", None) == "vector_backfill.failed"]
    assert len(logs) == 1
    record = json.loads(JsonFormatter().format(logs[0]))
    assert record["family"] == "atomic-memory"
    assert record["error_code"] == error_code
    assert "secret-provider-body" not in caplog.text
    assert "exception" not in record


def test_failed_model_preserves_service_and_retries_after_restart(tmp_path, caplog):
    from powercontext.builtin.inference.errors import InferenceUnavailableError

    class FailingEmbedding(BlockingEmbedding):
        async def embed(self, texts, /):
            if any("Historical" in text for text in texts):
                raise InferenceUnavailableError("embed", "secret-provider-body")
            return await super().embed(texts)

    path = tmp_path / "failed.db"
    seed_history(path)
    migrate(path, PROFILE)
    with TestClient(create_server_app(settings=settings(path), embedding_model=FailingEmbedding())) as client:
        assert_backfill_failed(client, caplog, "inference_unavailable")
        health = client.get("/health/ready")
        assert health.status_code == 200, health.text
        assert health.json()["status"] == "ready"
        assert client.post(
            "/v1/memory/search", json={"scope_id": "scope", "query": "Historical", "mode": "fts"}
        ).json()["hits"]
        assert (
            client.post(
                "/v1/memory/remember", json={"scope_id": "scope", "kind": "fact", "text": "New fact"}
            ).status_code
            == 200
        )
    resumed = BlockingEmbedding()
    resumed.release.set()
    with TestClient(create_server_app(settings=settings(path), embedding_model=resumed)) as client:
        wait_ready(client)
        assert client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["atomic-memory"]["last_error_code"] is None
    retry = [record for record in caplog.records if getattr(record, "event", None) == "vector_backfill.retry"]
    assert len(retry) == 1 and retry[0].levelno == logging.WARNING
    assert retry[0].family == "atomic-memory"


def test_invocation_keeps_its_readiness_snapshot_until_it_finishes():
    from powercontext.builtin.persistence.vector_backfill import BackfillState
    from powercontext.builtin.runtime.vector_readiness import VectorReadiness

    readiness = VectorReadiness(enabled=True)
    state = BackfillState(family="atomic-memory", profile_fingerprint="fixture", status="running")
    readiness.publish(state)
    with readiness.capture():
        assert readiness.snapshot.atomic_memory.pending
        readiness.publish(state.model_copy(update={"status": "completed"}))
        assert readiness.snapshot.atomic_memory.pending
    assert readiness.snapshot.atomic_memory.status == "ready"


def test_sqlite_recovers_interrupted_fresh_vector_initialization(tmp_path, monkeypatch):
    path = tmp_path / "vector-initialization.db"

    def interrupt_before_first_revision(runner, connection):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMigrationRunner, "_upgrade", interrupt_before_first_revision)
        with pytest.raises(OSError):
            migrate(path, PROFILE)

    runner, plan = migrate(path, PROFILE)
    assert plan.state == "recovery_required"
    assert "embedding_enablement" not in plan.domain_steps
    assert runner.verify().state == "ready"


def test_sqlite_enablement_recovers_after_commit_before_journal_completion(tmp_path, monkeypatch):
    from powercontext.builtin.persistence.migrations.models import MigrationError

    path = tmp_path / "enablement-recovery.db"
    seed_history(path)
    with (
        pytest.raises(MigrationError, match=r"migration_required.*Stop writers.*db-migrate apply"),
        TestClient(create_server_app(settings=settings(path), embedding_model=BlockingEmbedding())),
    ):
        pytest.fail("An existing database must prepare vector storage explicitly")
    original = SQLiteMigrationRunner._write_evidence

    def interrupt(runner, evidence):
        if evidence["state"] == "complete" and evidence.get("embedding_enablement") is not None:
            raise OSError
        original(runner, evidence)

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMigrationRunner, "_write_evidence", interrupt)
        with pytest.raises(OSError):
            migrate(path, PROFILE)
    # The vector schema and declaration committed, but the original recovery
    # point must still be reused to close the maintenance window.
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM pc_server_storage_profile").fetchone() == (1,)
    evidence_path = path.with_name(path.name + ".pc-migration-state") / "maintenance.json"
    interrupted = json.loads(evidence_path.read_text())
    assert interrupted["state"] == "active"
    runner, _ = migrate(path, PROFILE)
    assert runner.verify().state == "ready"
    completed = json.loads(evidence_path.read_text())
    assert completed["backup"] == interrupted["backup"]
    assert completed["embedding_enablement"]["completed"] is True


def test_lost_commit_reply_does_not_erase_committed_cursor(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from contextvars import ContextVar

    from sqlalchemy import Engine, event

    from powercontext.builtin.persistence.database import AsyncDatabase

    path = tmp_path / "commit-unknown.db"
    seed_history(path)
    migrate(path, PROFILE)
    wrote_vector = ContextVar("test_wrote_vector", default=False)
    original = AsyncDatabase.transaction
    interrupted = False

    def observe(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE pc_atomic_memory_current SET embedding="):
            wrote_vector.set(True)

    @asynccontextmanager
    async def transaction(database, **options):
        nonlocal interrupted
        async with original(database, **options) as connection:
            yield connection
        if wrote_vector.get() and not interrupted:
            interrupted = True
            wrote_vector.set(False)
            raise OSError

    model = BlockingEmbedding()
    model.release.set()
    event.listen(Engine, "after_cursor_execute", observe)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncDatabase, "transaction", transaction)
            with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
                deadline = time.monotonic() + 10
                state = None
                while time.monotonic() < deadline:
                    state = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["atomic-memory"]
                    if state["status"] == "failed":
                        break
                    time.sleep(0.02)
                assert interrupted and state is not None and state["status"] == "failed"
    finally:
        event.remove(Engine, "after_cursor_execute", observe)
    with sqlite3.connect(path) as connection:
        cursor, progress = connection.execute(
            "SELECT cursor_json,progress_json FROM pc_vector_backfill_state WHERE family='atomic-memory'"
        ).fetchone()
        assert cursor is not None
        assert json.loads(progress) == {"processed": 1, "written": 1, "skipped": 0, "skip_reasons": {}, "failed": 1}
    resumed = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=resumed)) as client:
        wait_ready(client)
        assert not resumed.started.is_set()


COMPLETED_BACKFILL = """
    INSERT INTO pc_vector_backfill_state
        (family, profile_fingerprint, status, progress_json, verified_at, updated_at)
    VALUES ('atomic-memory', :profile, 'completed', :progress, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
"""
BACKFILL_VALUES = {"profile": atomic_memory_profile_fingerprint(PROFILE), "progress": '{"processed":7,"written":7}'}


@pytest.mark.parametrize("through", ["v1_6_4", "v1_6_5"])
@pytest.mark.parametrize("existing_profile", [False, True])
def test_released_schema_upgrade_prepares_runtime_state_without_model_work(tmp_path, existing_profile, through):
    from tests.builtin.persistence.test_portable_storage_migration import previous_bundle

    path = tmp_path / "released.db"
    profile = PROFILE if existing_profile else None
    old = previous_bundle(tmp_path / "released-bundle", profile, through=through)
    configuration = {"processing_manifest": canonical_processing_manifest(BuiltinConfig())}
    if profile is not None:
        configuration.update(embedding_enabled=True, embedding_profile=profile.model_dump(mode="json"))
    previous = SQLiteMigrationRunner(path, old, configuration=configuration)
    previous.apply(plan_id=previous.plan().plan_id, accepted=True, maintenance_confirmed=True)
    saved = []
    if existing_profile and through == "v1_6_5":
        with sqlite3.connect(path) as connection:
            connection.execute(COMPLETED_BACKFILL, BACKFILL_VALUES)
            connection.execute("ALTER TABLE pc_vector_backfill_state ADD COLUMN note TEXT")
            connection.execute("UPDATE pc_vector_backfill_state SET note='preserved'")
            connection.execute("CREATE INDEX backfill_note ON pc_vector_backfill_state(note)")
            connection.execute("CREATE VIEW backfill_notes AS SELECT note FROM pc_vector_backfill_state")
            connection.row_factory = sqlite3.Row
            saved = [dict(row) for row in connection.execute("SELECT * FROM pc_vector_backfill_state")]
    original = json.loads(previous.evidence_path.read_text())["release_checksums"]
    runner, plan = migrate(path, PROFILE)
    assert previous.bundle.revisions + plan.revisions == runner.bundle.revisions
    assert "experience_vectors" in plan.domain_steps
    assert ("vector_backfill" in plan.domain_steps) is (through == "v1_6_4")
    assert ("embedding_enablement" in plan.domain_steps) is not existing_profile
    evidence = json.loads(runner.evidence_path.read_text())
    history = (
        evidence["release_checksums"]
        if existing_profile
        else evidence["embedding_enablement"]["source_release_checksums"]
    )
    assert all(history[revision] == checksum for revision, checksum in original.items())
    with sqlite3.connect(path) as connection:
        if saved:
            assert connection.execute("SELECT note FROM backfill_notes").fetchone() == ("preserved",)
            assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name='backfill_note'").fetchone()
        connection.row_factory = sqlite3.Row
        assert [dict(row) for row in connection.execute("SELECT * FROM pc_vector_backfill_state")] == saved
    model = BlockingEmbedding()
    with TestClient(create_server_app(settings=settings(path), embedding_model=model)) as client:
        state = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]
        assert all(value["status"] == "ready" for value in state.values())
        assert not model.started.is_set()
