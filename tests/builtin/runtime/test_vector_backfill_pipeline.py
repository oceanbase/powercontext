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

"""Concurrent model work preserves durable, ordered Artifact publication."""

import asyncio
import json
import sqlite3
import struct
import threading
import time

import pytest
import sqlite_vec
from fastapi.testclient import TestClient

from powercontext.builtin.artifacts.topic_memory import TopicMemoryContent, TopicMemoryDraft
from powercontext.builtin.artifacts.topic_memory.chunking import prepare_topic_memory_projection
from powercontext.builtin.inference.errors import InferencePrivacyError, InferenceUnavailableError
from powercontext.builtin.inference.models import EmbeddingResult
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.server.factory import create_server_app
from tests.builtin.runtime.test_vector_online_backfill import (
    BACKFILL_CAPABILITIES,
    PROFILE,
    AsyncThreadEvent,
    assert_backfill_failed,
    migrate,
    seed_history,
    settings,
    wait_ready,
)

_HISTORICAL_TOPIC = TopicMemoryContent(
    title="Historical topic",
    summary="Project history",
    detail="\n\n".join(f"Historical detail section {number}. " * 80 for number in range(4)),
)


def seed_pipeline_history(path, count, *, topic=None):
    seed_history(path, tuple(f"Historical pipeline record {number:03d}." for number in range(count)))

    async def create_topic(content):
        async with (
            open_builtin_contexts(BuiltinConfig(database=settings(path).database)) as contexts,
            contexts.database.transaction() as connection,
        ):
            await contexts.repositories.topic_memories.publish_create(
                connection,
                "scope",
                "topic-history",
                TopicMemoryDraft(content=content),
                prepare_topic_memory_projection(content),
            )

    if topic is not None:
        asyncio.run(create_topic(topic))
    with sqlite3.connect(path) as connection:
        records = connection.execute(
            "SELECT artifact_id,text FROM pc_atomic_memory_current ORDER BY artifact_id"
        ).fetchall()
    migrate(path, PROFILE)
    return records


def pipeline_settings(path, *, embedding_batch_size=5, **overrides):
    options = {
        "vector_backfill_batch_size": 20,
        "vector_backfill_concurrency": 3,
        "vector_backfill_requests_per_second": 1000,
        "vector_backfill_commit_max_vectors": 5,
        "vector_backfill_write_pause_ms": 0,
    }
    options.update(overrides)
    return settings(path).model_copy(
        update={
            "runtime": RuntimeConfig.model_validate(options),
            "inference": InferenceConfig(embedding_batch_size=embedding_batch_size),
        }
    )


def read_progress(path, family="atomic-memory"):
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT status,cursor_json,progress_json FROM pc_vector_backfill_state WHERE family=?", (family,)
        ).fetchone()
        count = connection.execute(
            "SELECT count(*) FROM pc_atomic_memory_current WHERE embedding IS NOT NULL"
        ).fetchone()[0]
    if row is None:
        return None
    return {
        "status": row[0],
        "cursor": json.loads(row[1]) if row[1] else None,
        "progress": json.loads(row[2]),
        "vectors": count,
    }


def wait_for(check, *, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.01)
    pytest.fail("The expected backfill condition did not become observable")


class GroupedEmbedding:
    profile = PROFILE

    def __init__(self, records, *, group_size=5):
        self.groups = {"fact\n" + text: i // group_size for i, (_, text) in enumerate(records)}
        size = max(self.groups.values(), default=-1) + 1
        self.started = [threading.Event() for _ in range(size)]
        self.returned = [threading.Event() for _ in range(size)]
        self.cancelled = [threading.Event() for _ in range(size)]
        self.release = [AsyncThreadEvent() for _ in range(size)]
        self.fail = set()
        self.calls = []

    async def embed(self, texts, /):
        self.calls.append(tuple(texts))
        groups = {self.groups[value] for value in texts if value in self.groups}
        for group in groups:
            self.started[group].set()
        try:
            for group in groups:
                await self.release[group].wait()
                if group in self.fail:
                    raise RuntimeError("secret-provider-body")
            for group in groups:
                self.returned[group].set()
        except asyncio.CancelledError:
            for group in groups:
                self.cancelled[group].set()
            raise
        return EmbeddingResult(
            vectors=tuple(
                (0.0, 1.0, 0.0) if value.startswith("fact\nReplacement") else (1.0, 0.0, 0.0) for value in texts
            )
        )

    def release_all(self):
        for gate in self.release:
            gate.set()


def test_same_scope_requests_overlap_but_out_of_order_results_do_not_advance_cursor(tmp_path):
    path = tmp_path / "ordered.db"
    records = seed_pipeline_history(path, 20)
    model = GroupedEmbedding(records)
    model.release[1].set()
    with TestClient(create_server_app(settings=pipeline_settings(path), embedding_model=model)) as client:
        try:
            assert model.started[0].wait(5)
            assert model.started[1].wait(5)
            assert model.returned[1].wait(5)
            assert model.started[2].wait(5)
            # A public request can run while the first model request is held.
            found = client.post(
                "/v1/memory/search", json={"scope_id": "scope", "query": "Historical pipeline", "mode": "fts"}
            )
            assert found.status_code == 200 and found.json()["hits"], found.text
            state = read_progress(path)
            assert state["cursor"] is None
            assert state["progress"]["processed"] == 0
            assert state["vectors"] == 0
        finally:
            model.release_all()
        wait_ready(client)
    state = read_progress(path)
    assert state["cursor"] == ["scope", records[-1][0]]
    assert state["vectors"] == state["progress"]["written"] == 20


def test_failed_earlier_job_preserves_committed_prefix_and_cancels_later_requests(tmp_path, caplog):
    path = tmp_path / "failure.db"
    records = seed_pipeline_history(path, 20)
    model = GroupedEmbedding(records)
    model.release[0].set()
    model.fail.add(1)
    config = pipeline_settings(path)
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        assert model.started[1].wait(5)
        assert model.started[2].wait(5)
        wait_for(lambda: read_progress(path)["vectors"] == 5)
        model.release[1].set()
        assert_backfill_failed(client, caplog, "backfill_execution_failed")
        assert model.cancelled[2].wait(5)
    committed = read_progress(path)
    assert committed["cursor"] == ["scope", records[4][0]]
    assert committed["vectors"] == committed["progress"]["written"] == 5
    assert committed["progress"]["processed"] == 5
    resumed = GroupedEmbedding(records)
    resumed.release_all()
    with TestClient(create_server_app(settings=config, embedding_model=resumed)) as client:
        wait_ready(client)
    historical_calls = {value for call in resumed.calls for value in call if value in resumed.groups}
    assert historical_calls == {"fact\n" + text for _, text in records[5:]}
    assert read_progress(path)["vectors"] == 20


@pytest.mark.parametrize("concurrency", [1, 3])
def test_backfill_preserves_new_revision_and_forget_during_model_requests(tmp_path, concurrency):
    path = tmp_path / "concurrent-changes.db"
    records = seed_pipeline_history(path, 10)
    config = pipeline_settings(path, vector_backfill_concurrency=concurrency)
    model = GroupedEmbedding(records)
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        try:
            assert model.started[0].wait(5)
            if concurrency > 1:
                assert model.started[1].wait(5)
            revised_id = records[0][0]
            revised_url = f"/v1/scopes/scope/artifacts/atomic-memory/{revised_id}"
            current = client.get(revised_url)
            updated = client.put(
                revised_url,
                headers={"If-Match": current.headers["etag"]},
                json={"content": {"kind": "fact", "text": "Replacement knowledge with a different vector."}},
            )
            assert updated.status_code == 200, updated.text
            forgotten_id = records[5 if concurrency > 1 else 1][0]
            forgotten_url = f"/v1/scopes/scope/artifacts/atomic-memory/{forgotten_id}"
            governance = client.get(forgotten_url + "/governance").json()
            forgotten = client.post(
                forgotten_url + "/forget", json={"revision": 1, "state_version": governance["state_version"]}
            )
            assert forgotten.status_code == 200, forgotten.text
        finally:
            model.release_all()
        wait_ready(client)
        current = client.get(revised_url).json()
        assert current["revision"] == 2
        assert current["content"]["text"] == "Replacement knowledge with a different vector."
        assert client.get(forgotten_url + "/governance").json()["lifecycle_state"] == "deprecated"
        for mode in ("fts", "vector", "hybrid"):
            found = client.post(
                "/v1/memory/search",
                json={"scope_id": "scope", "query": "Historical pipeline", "mode": mode, "limit": 20},
            )
            assert found.status_code == 200 and found.json()["hits"], found.text
            assert forgotten_id not in json.dumps(found.json()["hits"])
    with sqlite3.connect(path) as connection:
        revision, vector = connection.execute(
            "SELECT revision,embedding FROM pc_atomic_memory_current WHERE artifact_id=?", (revised_id,)
        ).fetchone()
    assert revision == 2
    assert struct.unpack("<3f", vector) == (0.0, 1.0, 0.0)
    state = read_progress(path)
    assert state["progress"]["written"] == 8
    assert state["progress"]["skipped"] == 2
    assert state["progress"]["skip_reasons"] == {"changed": 1, "ineligible": 1}
    resumed = GroupedEmbedding(records)
    resumed.release_all()
    with TestClient(create_server_app(settings=config, embedding_model=resumed)) as client:
        wait_ready(client)
    assert not any(value in resumed.groups for call in resumed.calls for value in call)
    assert read_progress(path)["progress"] == state["progress"]


def test_deleted_heads_do_not_block_survivors_in_the_same_slice(tmp_path):
    path = tmp_path / "deleted.db"
    records = seed_pipeline_history(path, 5)
    model = GroupedEmbedding(records)
    with TestClient(create_server_app(settings=pipeline_settings(path), embedding_model=model)) as client:
        try:
            assert model.started[0].wait(5)
            with sqlite3.connect(path) as connection:
                connection.enable_load_extension(True)
                sqlite_vec.load(connection)
                connection.enable_load_extension(False)
                for key, _ in records[1:3]:
                    connection.execute("DELETE FROM pc_atomic_memory_current WHERE artifact_id=?", (key,))
                    connection.execute("DELETE FROM pc_artifact_heads WHERE artifact_id=?", (key,))
        finally:
            model.release_all()
        wait_ready(client)
    state = read_progress(path)
    assert state["vectors"] == state["progress"]["written"] == 3
    assert state["progress"]["skip_reasons"] == {"ineligible": 2}
    assert state["cursor"] == ["scope", records[-1][0]]
    assert sum(text in model.groups for call in model.calls for text in call) == len(records)


def test_model_free_scan_ranges_still_advance_checkpoint_after_concurrent_revisions(tmp_path):
    path = tmp_path / "skipped.db"
    records = seed_pipeline_history(path, 10)
    model = GroupedEmbedding(records)
    config = pipeline_settings(path, vector_backfill_batch_size=5, vector_backfill_concurrency=1)
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        try:
            assert model.started[0].wait(5)
            for artifact_id, _ in records[5:]:
                url = f"/v1/scopes/scope/artifacts/atomic-memory/{artifact_id}"
                current = client.get(url)
                revised = client.put(
                    url,
                    headers={"If-Match": current.headers["etag"]},
                    json={"content": {"kind": "fact", "text": f"Replacement knowledge for {artifact_id}."}},
                )
                assert revised.status_code == 200, revised.text
        finally:
            model.release_all()
        wait_ready(client)
    state = read_progress(path)
    assert state["cursor"] == ["scope", records[-1][0]]
    assert state["progress"]["processed"] == 10
    assert state["progress"]["written"] == state["progress"]["skipped"] == 5
    assert state["progress"]["skip_reasons"] == {"complete": 5}
    assert not model.started[1].is_set()
    with sqlite3.connect(path) as connection:
        versions = dict(connection.execute("SELECT artifact_id,revision FROM pc_atomic_memory_current"))
    assert all(versions[artifact_id] == 2 for artifact_id, _ in records[5:])


def test_write_pause_releases_writer_for_other_family_and_normal_writes(tmp_path):
    path = tmp_path / "yield-writer.db"
    seed_pipeline_history(path, 20, topic=_HISTORICAL_TOPIC)

    class TopicGatedEmbedding:
        profile = PROFILE

        def __init__(self):
            self.topic_release = AsyncThreadEvent()

        async def embed(self, texts, /):
            if any(value.startswith(("Historical topic", "Historical detail")) for value in texts):
                await self.topic_release.wait()
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    model = TopicGatedEmbedding()
    config = pipeline_settings(
        path,
        embedding_batch_size=20,
        vector_backfill_concurrency=2,
        vector_backfill_write_pause_ms=10_000,
    )
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        wait_for(lambda: read_progress(path)["progress"]["written"] == 5)
        created = client.post(
            "/v1/memory/remember", json={"scope_id": "scope", "kind": "fact", "text": "New online knowledge."}
        )
        assert created.status_code == 200, created.text
        model.topic_release.set()
        # This must commit during the Atomic writer's configured ten-second pause.
        wait_for(lambda: read_progress(path, "topic-memory")["progress"]["written"] == 1, timeout=5)
        assert read_progress(path)["progress"]["written"] == 5
    state = read_progress(path)
    assert state["progress"]["written"] == 5
    assert state["vectors"] == 6


def test_topic_backfill_uses_the_declared_embedding_limits_for_long_inputs(tmp_path):
    path = tmp_path / "long-topic.db"
    topic = TopicMemoryContent(title="主题" * 150, summary="摘要" * 4000, detail="One short chunk.")
    seed_pipeline_history(path, 0, topic=topic)
    header = f"{topic.title}\n{topic.summary}"  # 8301 estimated tokens, including the separator.
    requests = []

    class RecordingEmbedding:
        profile = PROFILE

        async def embed(self, texts, /):
            if header in texts or topic.detail in texts:
                requests.append(texts)
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    config = pipeline_settings(path)
    too_small = InferenceConfig(embedding_input_tokens_per_text_limit=8300)
    with TestClient(
        create_server_app(
            settings=config.model_copy(update={"inference": too_small}), embedding_model=RecordingEmbedding()
        )
    ) as client:

        def status():
            return client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["topic-memory"]

        wait_for(lambda: status()["status"] == "failed")
        assert status()["last_error_code"] == "inference_budget_exceeded"
        assert requests == []

    # A restart with enough capacity must recover, splitting only between inputs.
    limits = InferenceConfig(embedding_input_tokens_per_text_limit=8301, embedding_input_tokens_per_batch_limit=8301)
    with TestClient(
        create_server_app(
            settings=config.model_copy(update={"inference": limits}), embedding_model=RecordingEmbedding()
        )
    ) as client:
        wait_ready(client, "topic-memory")
        assert requests == [(header,), (topic.detail,)]


def test_topic_exceeding_commit_budget_is_not_published_until_all_requests_finish(tmp_path):
    path = tmp_path / "whole-topic.db"
    seed_pipeline_history(path, 0, topic=_HISTORICAL_TOPIC)
    with sqlite3.connect(path) as connection:
        chunks = connection.execute("SELECT * FROM pc_topic_memory_active_chunks ORDER BY chunk_ordinal").fetchall()
    assert len(chunks) > 1
    vector_count = len(chunks) + 1

    class LastTopicRequestGated:
        profile = PROFILE

        def __init__(self):
            self.received = 0
            self.last_started = threading.Event()
            self.release = AsyncThreadEvent()

        async def embed(self, texts, /):
            if any(value.startswith(("Historical topic", "Historical detail")) for value in texts):
                self.received += len(texts)
                if self.received == vector_count:
                    self.last_started.set()
                    await self.release.wait()
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    model = LastTopicRequestGated()
    config = pipeline_settings(
        path,
        embedding_batch_size=2,
        vector_backfill_commit_max_vectors=1,
        vector_backfill_concurrency=1,
    )
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        try:
            assert model.last_started.wait(5)
            with sqlite3.connect(path) as connection:
                assert connection.execute("SELECT count(*) FROM pc_topic_memory_vector_topics").fetchone()[0] == 0
                assert connection.execute("SELECT count(*) FROM pc_topic_memory_vector_chunks").fetchone()[0] == 0
            assert read_progress(path, "topic-memory")["cursor"] is None
        finally:
            model.release.set()
        wait_ready(client, "topic-memory")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM pc_topic_memory_vector_topics").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM pc_topic_memory_vector_chunks").fetchone()[0] == len(chunks)
        assert (
            connection.execute("SELECT * FROM pc_topic_memory_active_chunks ORDER BY chunk_ordinal").fetchall()
            == chunks
        )


def test_topic_revised_during_backfill_keeps_only_its_new_chunk_vectors(tmp_path):
    from tests.builtin.runtime.test_vector_online_backfill import BlockingEmbedding

    path = tmp_path / "topic-revision.db"
    seed_pipeline_history(path, 0, topic=_HISTORICAL_TOPIC)
    model = BlockingEmbedding()
    url = "/v1/scopes/scope/artifacts/topic-memory/topic-history"
    with TestClient(create_server_app(settings=pipeline_settings(path), embedding_model=model)) as client:
        try:
            assert model.started.wait(5)
            current = client.get(url)
            revised = client.put(
                url,
                headers={"If-Match": current.headers["etag"]},
                json={"content": {"title": "Revised", "summary": "Update", "detail": "One short replacement."}},
            )
            assert revised.status_code == 200, revised.text
        finally:
            model.release.set()
        wait_ready(client, "topic-memory")
    assert read_progress(path, "topic-memory")["progress"]["skip_reasons"] == {"changed": 1}
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT revision FROM pc_topic_memory_vector_topics").fetchall() == [(2,)]
        assert connection.execute("SELECT revision,chunk_ordinal FROM pc_topic_memory_vector_chunks").fetchall() == [
            (2, 0)
        ]


def test_model_concurrency_limit_is_shared_across_families(tmp_path):
    path = tmp_path / "global-concurrency.db"
    seed_pipeline_history(path, 6, topic=_HISTORICAL_TOPIC)

    class ConcurrentEmbedding:
        profile = PROFILE

        def __init__(self):
            self.started = threading.Event()
            self.release = AsyncThreadEvent()
            self.active = 0
            self.maximum = 0

        async def embed(self, texts, /):
            historical = any("Historical" in value for value in texts)
            if historical:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
                if self.active == 2:
                    self.started.set()
                try:
                    await self.release.wait()
                finally:
                    self.active -= 1
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    model = ConcurrentEmbedding()
    config = pipeline_settings(path, embedding_batch_size=2, vector_backfill_concurrency=2)
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        try:
            assert model.started.wait(5)
            assert client.get("/v1/capabilities").status_code == 200
            assert model.maximum == 2
        finally:
            model.release.set()
        wait_ready(client)
        wait_ready(client, "topic-memory")
    assert model.maximum == 2


@pytest.mark.parametrize("permanent", [False, True])
def test_model_retries_obey_rate_budget_and_never_retry_privacy_rejection(tmp_path, permanent):
    path = tmp_path / "retry.db"
    seed_pipeline_history(path, 1)

    class FailingEmbedding:
        profile = PROFILE

        def __init__(self):
            self.attempts = []

        async def embed(self, texts, /):
            if any("Historical" in value for value in texts):
                self.attempts.append(time.monotonic())
                if permanent:
                    raise InferencePrivacyError("before_send", "block", ("fixture",))
                if len(self.attempts) < 3:
                    raise InferenceUnavailableError("embedding")
            return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))

    model = FailingEmbedding()
    config = pipeline_settings(path, vector_backfill_requests_per_second=2)
    with TestClient(create_server_app(settings=config, embedding_model=model)) as client:
        if permanent:
            wait_for(
                lambda: (
                    client.get(BACKFILL_CAPABILITIES).json()["vector_backfill"]["atomic-memory"]["status"] == "failed"
                )
            )
            assert len(model.attempts) == 1
            assert read_progress(path)["cursor"] is None
        else:
            wait_ready(client)
            assert len(model.attempts) == 3
            # The first retry's 250ms backoff alone cannot satisfy the 500ms QPS budget.
            assert all(
                later - earlier >= 0.45 for earlier, later in zip(model.attempts, model.attempts[1:], strict=False)
            )
            with sqlite3.connect(path) as connection:
                vector = connection.execute("SELECT embedding FROM pc_atomic_memory_current").fetchone()[0]
            assert struct.unpack("<3f", vector) == (1.0, 0.0, 0.0)
