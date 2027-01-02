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

"""Real native storage acceptance with deterministic embedding responses."""

import asyncio
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from powercontext.builtin.artifacts.topic_memory import TopicMemoryContent, TopicMemoryDraft
from powercontext.builtin.artifacts.topic_memory.chunking import prepare_topic_memory_projection
from powercontext.builtin.inference.errors import InferenceUnavailableError
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.mysql import MySQLMigrationRunner
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from tests.builtin.persistence import test_mysql_migration_runner as native_migrations
from tests.builtin.persistence.test_mysql_migration_runner import (
    _apply,
    _full_server_runner,
)
from tests.builtin.persistence.test_portable_storage_migration import configuration, previous_bundle
from tests.builtin.runtime.test_vector_online_backfill import (
    BACKFILL_CAPABILITIES,
    BACKFILL_VALUES,
    COMPLETED_BACKFILL,
    PROFILE,
    AsyncThreadEvent,
    BlockingEmbedding,
    wait_ready,
)

# Reuse the fixture that owns and removes an isolated native database.
backend = native_migrations.backend


class FamilyGatedEmbedding(BlockingEmbedding):
    def __init__(self, *, fail_topic=False):
        super().__init__()
        self.topic_started = threading.Event()
        self.topic_release = AsyncThreadEvent()
        self.fail_topic = fail_topic

    async def embed(self, texts, /):
        if any("Historical topic" in text or "Historical detail" in text for text in texts):
            self.topic_started.set()
            if self.fail_topic:
                raise InferenceUnavailableError("embed", "fixture unavailable")
            await self.topic_release.wait()
        return await super().embed(texts)


def test_native_backfill_preserves_concurrent_changes_and_resumes_per_family(backend):
    _apply(_full_server_runner(backend), policy="skip")
    settings = ServerSettings(
        database=backend.config,
        mcp=McpConfig(enabled=False),
        runtime=RuntimeConfig(vector_backfill_concurrency=2),
    )

    async def seed():
        async with open_builtin_contexts(BuiltinConfig(database=backend.config)) as contexts:
            scope = await contexts.scopes.create(
                ScopeDraft(title="Backfill", summary="Native acceptance", idempotency_key="native-backfill")
            )
            content = TopicMemoryContent(
                title="Historical topic",
                summary="Project knowledge",
                detail="\n\n".join(f"Historical detail section {number}. " * 80 for number in range(4)),
            )
            async with contexts.database.transaction() as connection:
                await contexts.repositories.topic_memories.publish_create(
                    connection,
                    scope.scope_id,
                    "topic-history",
                    TopicMemoryDraft(content=content),
                    prepare_topic_memory_projection(content),
                )
            return scope.scope_id

    scope_id = asyncio.run(seed())
    refs = []
    with TestClient(create_server_app(settings=settings)) as client:
        for suffix in ("retained", "revised", "forgotten"):
            response = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "fact", "text": f"Historical atomic {suffix}"},
            )
            assert response.status_code == 200, response.text
            refs.append(response.json()["records"][0]["artifact"]["artifact_id"])

    def rows(statement):
        return backend.connections().run(
            lambda connection, _identity, _guard: connection.exec_driver_sql(statement).all()
        )

    chunks = rows("SELECT * FROM pc_topic_memory_active_chunks ORDER BY chunk_ordinal")
    bodies = rows("SELECT revision,content FROM pc_artifacts WHERE family='topic-memory' ORDER BY revision")
    assert len(chunks) > 1
    runner = MySQLMigrationRunner(
        backend.connections(),
        server_bundle(embedding_profile=PROFILE),
        evidence_directory=backend.evidence_directory,
        configuration={
            "processing_manifest": canonical_processing_manifest(BuiltinConfig()),
            "embedding_enabled": True,
            "embedding_profile": PROFILE.model_dump(mode="json"),
        },
    )
    _apply(runner, policy="skip")
    assert runner.verify().state == "ready"

    model = FamilyGatedEmbedding()
    atomic_base = f"/v1/scopes/{scope_id}/artifacts/atomic-memory"
    topic_search = f"/v1/scopes/{scope_id}/artifacts/topic-memory/search"
    query = {"scope_id": scope_id, "query": "Historical atomic"}
    with TestClient(create_server_app(settings=settings, embedding_model=model)) as client:
        assert model.started.wait(10)
        for mode in ("auto", "fts"):
            found = client.post("/v1/memory/search", json={**query, "mode": mode})
            assert found.status_code == 200 and len(found.json()["hits"]) == 3, found.text
        for mode in ("vector", "hybrid"):
            pending = client.post("/v1/memory/search", json={**query, "mode": mode})
            assert pending.status_code == 503, pending.text
            assert pending.json()["error"]["code"] == "vector_not_ready"
        revised_url = f"{atomic_base}/{refs[1]}"
        previous = client.get(revised_url)
        revised = client.put(
            revised_url,
            headers={"If-Match": previous.headers["etag"]},
            json={"content": {"kind": "fact", "text": "Replacement atomic knowledge"}},
        )
        assert revised.status_code == 200, revised.text
        forgotten_url = f"{atomic_base}/{refs[2]}"
        governance = client.get(forgotten_url + "/governance").json()
        forgotten = client.post(
            forgotten_url + "/forget", json={"revision": 1, "state_version": governance["state_version"]}
        )
        assert forgotten.status_code == 200, forgotten.text
        written = client.post(
            "/v1/memory/remember", json={"scope_id": scope_id, "kind": "fact", "text": "New atomic knowledge"}
        )
        assert written.status_code == 200, written.text
        model.release.set()
        wait_ready(client)
        assert model.topic_started.wait(10)
        assert client.get(revised_url).json()["revision"] == 2
        assert client.get(revised_url).json()["content"]["text"] == "Replacement atomic knowledge"
        found = client.post("/v1/memory/search", json={**query, "mode": "vector"})
        assert found.status_code == 200 and len(found.json()["hits"]) == 3, found.text
        assert refs[2] not in json.dumps(found.json())
        assert client.get(forgotten_url + "/governance").json()["lifecycle_state"] == "deprecated"
        found = client.post(topic_search, json={"query": "Historical"})
        assert found.status_code == 200 and found.json()["results"], found.text
        assert client.post(topic_search, json={"query": "Historical", "mode": "hybrid"}).status_code == 503

    # Atomic's committed work survives a shutdown while Topic is still awaiting the model.
    state_sql = "SELECT status,cursor_json,progress_json FROM pc_vector_backfill_state WHERE family='atomic-memory'"
    atomic_state = rows(state_sql)
    assert atomic_state[0][0] == "completed"
    assert json.loads(atomic_state[0][2])["written"] == 1
    assert rows("SELECT count(*) FROM pc_topic_memory_vector_chunks")[0][0] == 0
    failing = FamilyGatedEmbedding(fail_topic=True)
    failing.release.set()
    with TestClient(create_server_app(settings=settings, embedding_model=failing)) as client:
        state = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["topic-memory"]
            if state["status"] == "failed":
                break
            time.sleep(0.02)
        assert state == {"status": "failed", "last_error_code": "inference_unavailable"}
        assert client.get("/health/ready").json()["status"] == "ready"
        found = client.post(topic_search, json={"query": "Historical", "mode": "text"})
        assert found.status_code == 200 and found.json()["results"], found.text
        assert client.post(topic_search, json={"query": "Historical", "mode": "hybrid"}).status_code == 503

    resumed = FamilyGatedEmbedding()
    resumed.release.set()
    resumed.topic_release.set()
    with TestClient(create_server_app(settings=settings, embedding_model=resumed)) as client:
        wait_ready(client, "topic-memory")
        found = client.post(topic_search, json={"query": "Historical", "mode": "hybrid"})
        assert found.status_code == 200 and found.json()["results"], found.text
    assert resumed.topic_started.is_set()
    assert not any("Historical atomic" in text for texts in resumed.calls for text in texts)
    assert rows(state_sql) == atomic_state
    assert rows("SELECT * FROM pc_topic_memory_active_chunks ORDER BY chunk_ordinal") == chunks
    assert rows("SELECT revision,content FROM pc_artifacts WHERE family='topic-memory' ORDER BY revision") == bodies
    assert rows("SELECT count(*) FROM pc_topic_memory_vector_chunks")[0][0] == len(chunks)

    complete = FamilyGatedEmbedding()
    with TestClient(create_server_app(settings=settings, embedding_model=complete)) as client:
        states = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]
        assert all(state["status"] == "ready" for state in states.values())
    assert not complete.started.is_set() and not complete.topic_started.is_set()


@pytest.mark.parametrize("through", ["v1_6_4", "v1_6_5"])
def test_native_released_profile_upgrade_prepares_state_without_model_work(backend, tmp_path, through):
    previous = MySQLMigrationRunner(
        backend.connections(),
        previous_bundle(tmp_path / "released-bundle", PROFILE, through=through),
        evidence_directory=backend.evidence_directory,
        configuration=configuration(PROFILE),
    )
    assert _apply(previous, policy="skip").revision == through

    def seed(connection, _identity, _guard):
        connection.execute(text(COMPLETED_BACKFILL), BACKFILL_VALUES)
        connection.commit()

    def tasks(connection, _identity, _guard):
        return connection.exec_driver_sql("SELECT * FROM pc_vector_backfill_state").all()

    saved = []
    if through == "v1_6_5":
        backend.connections().run(seed)
        saved = backend.connections().run(tasks)
    target = MySQLMigrationRunner(
        backend.connections(),
        server_bundle(embedding_profile=PROFILE),
        evidence_directory=backend.evidence_directory,
        configuration=configuration(PROFILE),
    )
    plan = target.plan(backup_policy="skip")
    assert previous.bundle.revisions + plan.revisions == target.bundle.revisions
    assert "experience_vectors" in plan.domain_steps
    assert ("vector_backfill" in plan.domain_steps) is (through == "v1_6_4")
    assert "embedding_enablement" not in plan.domain_steps
    assert _apply(target, policy="skip").revision == target.bundle.head
    assert target.verify().state == "ready"
    assert not _apply(target, policy="skip").changed

    assert backend.connections().run(tasks) == saved
    model = BlockingEmbedding()
    settings = ServerSettings(database=backend.config, mcp=McpConfig(enabled=False))
    with TestClient(create_server_app(settings=settings, embedding_model=model)) as client:
        states = client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]
        assert set(states) == {"atomic-memory", "topic-memory", "experience"}
        assert all(state["status"] == "ready" for state in states.values())
    assert not model.started.is_set()
    assert len(backend.connections().run(tasks)) == len(states)
