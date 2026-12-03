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

"""Generic writes remain visible through family reads, tags and publication."""

import asyncio
import logging
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference import EmbeddingResult, InferenceUnavailableError, InferenceUsage
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.tag_schema import ensure_topic_memory_tag_schema
from powercontext.builtin.runtime import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.statistics import RelationalScopedStatistics
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings


class Embeddings:
    profile = EmbeddingProfile(profile_id="topic-api", model="test", dimension=3)
    unavailable = False

    async def embed(self, texts, /):
        if self.unavailable:
            raise InferenceUnavailableError("embed")
        return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))


class UsageEmbeddings(Embeddings):
    async def embed(self, texts, /):
        result = await super().embed(texts)
        return result.model_copy(update={"usage": InferenceUsage(requests=1, input_tokens=len(texts), output_tokens=0)})


def _app(
    tmp_path,
    embedding=None,
    *,
    embedding_timeout=30.0,
    busy_timeout_ms=5_000,
    model_usage_write_timeout_seconds=1.0,
    model_usage_flush_timeout_seconds=0.5,
):
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'topics.db'}", busy_timeout_ms=busy_timeout_ms),
            runtime=RuntimeConfig(
                artifact_processing_families=(),
                model_usage_write_timeout_seconds=model_usage_write_timeout_seconds,
                model_usage_flush_timeout_seconds=model_usage_flush_timeout_seconds,
            ),
            inference=InferenceConfig(embedding_timeout_seconds=embedding_timeout),
            auth=BearerAuthConfig(enabled=False),
            access=AccessControlConfig(mode="disabled"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=embedding,
    )


def _scope(client, name):
    response = client.post("/v1/scopes", json={"title": name, "summary": name, "idempotency_key": name})
    assert response.status_code == 201, response.text
    return response.json()["scope_id"]


def _content(word):
    return {"title": word, "summary": f"{word} recovery", "detail": f"# {word}\nDurable {word} recovery."}


def _create(client, scope, word):
    response = client.post(f"/v1/scopes/{scope}/artifacts", json={"family": "topic-memory", "content": _content(word)})
    assert response.status_code == 201, response.text
    return response


@pytest.mark.parametrize("mode", ["text", "hybrid"])
@pytest.mark.parametrize("floor", [4, 2**63 - 1, 2**63, 10**100], ids=["four", "sqlite-max", "sqlite-overflow", "huge"])
def test_topic_search_impossible_lexical_floor_keeps_semantic_candidates(tmp_path, mode, floor):
    embedding = Embeddings() if mode == "hybrid" else None
    with TestClient(_app(tmp_path, embedding), raise_server_exceptions=False) as client:
        scope = _scope(client, "impossible-floor")
        path = f"/v1/scopes/{scope}/artifacts/topic-memory/search"
        request = {
            "query": "alpha beta gamma",
            "mode": mode,
            "admission": {"lexical_min_matched_terms": floor},
            "include_scores": True,
        }
        empty = client.post(path, json=request)
        assert empty.status_code == 200, empty.text
        assert empty.json() == {"results": []}

        topic = _create(client, scope, "alpha beta gamma").json()
        ordinary = client.post(path, json={"query": "alpha beta gamma", "mode": mode, "include_scores": True})
        assert ordinary.status_code == 200, ordinary.text
        assert ordinary.json()["results"][0]["artifact_id"] == topic["artifact_id"]
        assert {"topic_fts", "detail_fts"} <= ordinary.json()["results"][0]["scores"]["channels"].keys()

        response = client.post(path, json=request)
        assert response.status_code == 200, response.text
        if mode == "text":
            assert response.json() == {"results": []}
        else:
            result = response.json()["results"][0]
            assert result["artifact_id"] == topic["artifact_id"]
            assert result["content"] == _content("alpha beta gamma")
            assert set(result["scores"]["channels"]) == {"topic_vector", "detail_vector"}


@pytest.mark.parametrize("query", ["alpha", "alpha beta"])
def test_topic_search_large_floor_preserves_short_query_admission(tmp_path, query):
    with TestClient(_app(tmp_path)) as client:
        scope = _scope(client, "short-floor")
        topic = _create(client, scope, "alpha beta gamma").json()
        response = client.post(
            f"/v1/scopes/{scope}/artifacts/topic-memory/search",
            json={
                "query": query,
                "mode": "text",
                "admission": {"lexical_min_matched_terms": 2**63},
                "include_scores": True,
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        assert result["artifact_id"] == topic["artifact_id"]
        assert set(result["scores"]["channels"]) == {"topic_fts", "detail_fts"}


def _topic_embedding_requests(database, scope=None):
    """Read the recorded topic-memory embedding requests directly from the store."""

    query = (
        "SELECT coalesce(sum(requests), 0) FROM pc_model_usage_daily "
        "WHERE purpose = 'topic_memory_indexing' AND operation = 'embedding'"
    )
    parameters: tuple[object, ...] = ()
    if scope is not None:
        query += " AND scope_id = ?"
        parameters = (scope,)
    with sqlite3.connect(database) as connection:
        return connection.execute(query, parameters).fetchone()[0]


async def _await_usage_record(database, scope, write_budget, *, minimum_requests=1):
    """Wait until at least the requested number of usage requests is visible.

    A visible row means the recorder's transaction committed, so it no longer
    holds SQLite's write lock. A later write that upgrades from a read does not
    consult the busy handler and fails immediately instead of waiting, so a
    health check issued while that write is still in flight measures contention
    rather than the runtime's health.

    The window must exceed the recorder's own write budget: a record that
    consumes its whole budget commits late but still commits, and a window
    smaller than the budget would report a healthy runtime as wedged.
    """

    async with asyncio.timeout(write_budget + 5):
        while _topic_embedding_requests(database, scope) < minimum_requests:  # noqa: ASYNC110 - bounded observation of committed database state
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("vector", [False, True])
def test_topic_lifecycle_tags_filtered_pages_and_publication_survive_restart(tmp_path, vector):
    embedding = Embeddings() if vector else None
    with TestClient(_app(tmp_path, embedding)) as client:
        scope, target = _scope(client, "source"), _scope(client, "target")
        created = _create(client, scope, "amber")
        path = created.headers["Location"]
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        tags = client.get(path + "/tags")
        tagged = client.put(
            path + "/tags", headers={"If-Match": tags.headers["ETag"]}, json={"tags": ["Chosen", "运维"]}
        )
        assert tagged.status_code == 200, tagged.text
        assert (
            client.put(path + "/tags", headers={"If-Match": tags.headers["ETag"]}, json={"tags": []}).status_code == 412
        )
        assert client.put(path, json={"content": _content("cobalt")}).status_code == 428
        revised = client.put(path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("cobalt")})
        assert revised.status_code == 200, revised.text
        assert revised.json()["revision"] == 2
        assert (
            client.put(
                path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("stale")}
            ).status_code
            == 412
        )
        assert client.get(path + "/revisions/1").json()["content"] == _content("amber")
        assert [item["revision"] for item in client.get(path + "/revisions").json()["items"]] == [2, 1]
        assert client.get(path + "/tags").headers["ETag"] == tagged.headers["ETag"]
        second = _create(client, scope, "silver")
        second_path = second.headers["Location"]
        empty = client.get(second_path + "/tags")
        assert (
            client.put(
                second_path + "/tags", headers={"If-Match": empty.headers["ETag"]}, json={"tags": ["chosen"]}
            ).status_code
            == 200
        )
        _create(client, scope, "unmatched")
        listing = f"/v1/scopes/{scope}/artifacts/topic-memory"
        assert client.get(listing, params={"limit": 101}).status_code == 400
        first = client.get(listing, params={"tag": "CHOSEN", "limit": 1}).json()
        assert first["next_cursor"] and len(first["items"]) == 1
        assert first["items"][0]["artifact_id"] == second.json()["artifact_id"]
        after = {"tag": "chosen", "limit": 1, "cursor": first["next_cursor"]}
        final = client.get(listing, params=after).json()
        assert final["next_cursor"] is None and final["items"][0]["artifact_id"] == ref["artifact_id"]
        assert final["items"][0]["source_count"] == 1
        assert client.get(listing, params=after | {"tag": "other"}).status_code == 400
        assert client.get(listing, params=after | {"tag_match": "any"}).status_code == 400
        assert client.get(f"/v1/scopes/{target}/artifacts/topic-memory", params=after).status_code == 400
        all_tags = client.get(listing, params=[("tag", "chosen"), ("tag", "运维")]).json()["items"]
        assert [item["artifact_id"] for item in all_tags] == [ref["artifact_id"]]
        assert (
            len(client.get(listing, params=[("tag", "chosen"), ("tag", "运维"), ("tag_match", "any")]).json()["items"])
            == 2
        )
        query = client.post(f"/v1/scopes/{scope}/artifact-tags/query", json={"tags": ["chosen"]})
        assert query.status_code == 200 and len(query.json()["items"]) == 2, query.text
        request = {
            "source": {"scope_id": scope, "artifact": ref},
            "target_scope_id": target,
            "idempotency_key": "publish",
        }
        published = client.post("/v1/artifact-publications", json=request)
        assert published.status_code == 201, published.text
        target_ref = published.json()["target"]["artifact"]
        if embedding:
            embedding.unavailable = True
        assert client.post("/v1/artifact-publications", json=request).json() == published.json()
        conflict = request | {
            "source": {"scope_id": scope, "artifact": ref | {"artifact_id": second.json()["artifact_id"]}}
        }
        assert client.post("/v1/artifact-publications", json=conflict).status_code == 409
        if embedding:
            refresh = request | {"source": {"scope_id": scope, "artifact": ref | {"revision": 2}}}
            unavailable = client.post("/v1/artifact-publications", json=refresh)
            assert unavailable.status_code == 503, unavailable.text
            failed = client.post(
                f"/v1/scopes/{target}/artifacts", json={"family": "topic-memory", "content": _content("failure")}
            )
            assert failed.status_code == 503, failed.text
            embedding.unavailable = False
        published_list = client.get(f"/v1/scopes/{target}/artifacts/topic-memory").json()["items"]
        assert len(published_list) == 1 and published_list[0]["source_count"] == 0
        exact = client.post("/v1/topic-memory/get", json={"scope_id": target, "artifact": target_ref})
        assert exact.status_code == 200 and exact.json()["title"] == "amber", exact.text
        search = client.post("/v1/topic-memory/search", json={"scope_id": target, "query": "amber"})
        assert search.status_code == 200 and search.json()["hits"], search.text
        assert (
            client.get(f"/v1/scopes/{target}/artifacts/topic-memory/{target_ref['artifact_id']}/tags").json()["tags"]
            == []
        )

    with TestClient(_app(tmp_path, embedding)) as client:
        assert client.get(path).json()["content"] == _content("cobalt")
        search = client.post("/v1/topic-memory/search", json={"scope_id": target, "query": "amber"})
        assert search.status_code == 200 and search.json()["hits"], search.text


def test_topic_publication_refresh_preserves_target_and_exact_provenance(tmp_path):
    embedding = Embeddings()
    endpoint = "/v1/artifact-publications"
    with TestClient(_app(tmp_path, embedding)) as client:
        source, target = _scope(client, "refresh-source"), _scope(client, "refresh-target")
        created = _create(client, source, "amber")
        source_path = created.headers["Location"]
        source_ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        request = {
            "source": {"scope_id": source, "artifact": source_ref},
            "target_scope_id": target,
            "idempotency_key": "stable-publication",
        }

        first = client.post(endpoint, json=request)
        assert first.status_code == 201, first.text
        target_ref = first.json()["target"]["artifact"]
        target_path = f"/v1/scopes/{target}/artifacts/topic-memory/{target_ref['artifact_id']}"
        updated = client.put(
            source_path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("cobalt")}
        )
        assert updated.status_code == 200, updated.text
        newer = request | {"source": {"scope_id": source, "artifact": source_ref | {"revision": 2}}}
        refreshed = client.post(endpoint, json=newer)
        assert refreshed.status_code == 201, refreshed.text
        assert first.headers["X-Publication-Outcome"] == "created"
        assert refreshed.headers["X-Publication-Outcome"] == "replaced"
        latest_ref = target_ref | {"revision": 2}
        assert refreshed.json()["target"]["artifact"] == latest_ref

        embedding.unavailable = True
        for retry in (request, newer):
            skipped = client.post(endpoint, json=retry)
            assert skipped.status_code == 201, skipped.text
            assert skipped.headers["X-Publication-Outcome"] == "skipped"
            assert skipped.json() == refreshed.json()

        ordinary = client.get(source_path)
        assert ordinary.status_code == 200, ordinary.text
        assert "published_from" not in ordinary.json()
        for revision, word in ((1, "amber"), (2, "cobalt")):
            details = client.get(f"{target_path}/revisions/{revision}")
            assert details.status_code == 200, details.text
            assert details.json()["content"] == _content(word)
            expected = {"scope_id": source, "artifact_id": source_ref["artifact_id"], "revision": revision}
            assert details.json()["published_from"] == expected
            exact = client.post(
                "/v1/topic-memory/get", json={"scope_id": target, "artifact": target_ref | {"revision": revision}}
            )
            assert exact.status_code == 200, exact.text
            assert exact.json()["published_from"] == expected
        assert client.get(target_path).json() == details.json()
        items = client.get(f"/v1/scopes/{target}/artifacts/topic-memory").json()["items"]
        assert [(item["artifact_id"], item["revision"]) for item in items] == [(target_ref["artifact_id"], 2)]
        for word, found in (("amber", False), ("cobalt", True)):
            search = client.post(
                f"/v1/scopes/{target}/artifacts/topic-memory/search", json={"query": word, "mode": "text"}
            )
            assert search.status_code == 200, search.text
            assert bool(search.json()["results"]) == found


def test_topic_publication_skips_identical_content_and_keeps_relay_source_after_restart(tmp_path):
    embedding = Embeddings()
    endpoint = "/v1/artifact-publications"
    with TestClient(_app(tmp_path, embedding)) as client:
        source, target, relay = (_scope(client, name) for name in ("source", "target", "relay"))
        created = _create(client, source, "amber")
        path = created.headers["Location"]
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        request = {
            "source": {"scope_id": source, "artifact": ref},
            "target_scope_id": target,
            "idempotency_key": "published-topic",
        }
        published = client.post(endpoint, json=request)
        assert published.status_code == 201, published.text
        target_ref = published.json()["target"]["artifact"]
        changed = client.put(path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("cobalt")})
        assert changed.status_code == 200, changed.text
        refreshed = client.post(
            endpoint, json=request | {"source": {"scope_id": source, "artifact": ref | {"revision": 2}}}
        )
        assert refreshed.status_code == 201, refreshed.text
        assert refreshed.headers["X-Publication-Outcome"] == "replaced"
        assert refreshed.json()["target"]["artifact"] == target_ref | {"revision": 2}
        identical = client.put(
            path, headers={"If-Match": changed.headers["ETag"]}, json={"content": _content("cobalt")}
        )
        assert identical.status_code == 200, identical.text
        identical_request = request | {"source": {"scope_id": source, "artifact": ref | {"revision": 3}}}
        embedding.unavailable = True
        skipped = client.post(endpoint, json=identical_request)
        assert skipped.status_code == 201, skipped.text
        assert skipped.headers["X-Publication-Outcome"] == "skipped"
        assert skipped.json() == refreshed.json()
        embedding.unavailable = False

        relayed = client.post(endpoint, json=request | {"source": refreshed.json()["target"], "target_scope_id": relay})
        assert relayed.status_code == 201, relayed.text
        relay_ref = relayed.json()["target"]["artifact"]

    with TestClient(_app(tmp_path, embedding)) as client:
        retried = client.post(endpoint, json=request)
        assert retried.status_code == 201, retried.text
        assert retried.headers["X-Publication-Outcome"] == "skipped"
        assert retried.json() == refreshed.json()
        details = client.get(f"/v1/scopes/{relay}/artifacts/topic-memory/{relay_ref['artifact_id']}")
        assert details.status_code == 200, details.text
        assert details.json()["published_from"] == {
            "scope_id": target,
            "artifact_id": target_ref["artifact_id"],
            "revision": 2,
        }


@pytest.mark.parametrize("content", [{"title": "x"}, _content("x") | {"extra": 1}, _content("x") | {"title": " "}])
def test_manual_topic_rejects_incomplete_blank_and_extra_content(tmp_path, content):
    with TestClient(_app(tmp_path)) as client:
        scope = _scope(client, "invalid")
        response = client.post(f"/v1/scopes/{scope}/artifacts", json={"family": "topic-memory", "content": content})
        assert response.status_code == 422, response.text
        assert client.get(f"/v1/scopes/{scope}/artifacts/topic-memory").json()["items"] == []


def test_valid_emoji_and_punctuation_content_has_empty_lexical_projection(tmp_path):
    with TestClient(_app(tmp_path)) as client:
        source, target = _scope(client, "lexical-source"), _scope(client, "lexical-target")
        content = {
            "title": "😀",
            "summary": "!!!",
            "detail": "Durable recovery procedures remain available.",
        }
        created = client.post(
            f"/v1/scopes/{source}/artifacts",
            json={"family": "topic-memory", "content": content},
        )
        assert created.status_code == 201, created.text
        path = created.headers["Location"]
        assert client.get(path).json()["content"] == content
        search = client.post(
            "/v1/topic-memory/search",
            json={"scope_id": source, "query": "Durable"},
        )
        assert search.status_code == 200 and search.json()["hits"], search.text
        replaced = client.put(
            path,
            headers={"If-Match": created.headers["ETag"]},
            json={
                "content": {
                    "title": ";",
                    "summary": "🤖",
                    "detail": "Changed recovery procedures remain available.",
                }
            },
        )
        assert replaced.status_code == 200, replaced.text
        assert client.get(path).json()["content"]["title"] == ";"
        old_search = client.post(
            "/v1/topic-memory/search",
            json={"scope_id": source, "query": "Durable"},
        )
        assert old_search.status_code == 200 and old_search.json()["hits"] == []
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        published = client.post(
            "/v1/artifact-publications",
            json={
                "source": {"scope_id": source, "artifact": ref},
                "target_scope_id": target,
                "idempotency_key": "emoji-publish",
            },
        )
        assert published.status_code == 201, published.text
        target_ref = published.json()["target"]["artifact"]
        exact = client.post(
            "/v1/topic-memory/get",
            json={"scope_id": target, "artifact": target_ref},
        )
        assert exact.status_code == 200 and exact.json()["title"] == "😀"


def test_consecutive_manual_replaces_link_only_the_previous_revision(tmp_path):
    with TestClient(_app(tmp_path)) as client:
        scope = _scope(client, "lineage")
        response = _create(client, scope, "amber")
        path = response.headers["Location"]
        artifact_id = response.json()["artifact_id"]
        for word in ("cobalt", "silver", "zircon"):
            previous = response.json()["revision"]
            response = client.put(
                path, headers={"If-Match": response.headers["ETag"]}, json={"content": _content(word)}
            )
            assert response.status_code == 200, response.text
            assert response.json()["artifacts"] == [
                {"family": "topic-memory", "artifact_id": artifact_id, "revision": previous}
            ]
            assert len(response.json()["sources"]) == 1
        exact = [client.get(f"{path}/revisions/{revision}").json()["artifacts"] for revision in (1, 2, 3, 4)]
        assert [[ref["revision"] for ref in refs] for refs in exact] == [[], [1], [2], [3]]


def test_write_embeddings_are_attributed_to_the_operation_scope(tmp_path):
    embedding = UsageEmbeddings()
    # Check attribution, not how quickly a loaded runner can persist telemetry.
    with TestClient(_app(tmp_path, embedding, model_usage_write_timeout_seconds=30.0)) as client:
        source, target = _scope(client, "usage-source"), _scope(client, "usage-target")
        created = _create(client, source, "create")
        path = created.headers["Location"]
        replaced = client.put(
            path,
            headers={"If-Match": created.headers["ETag"]},
            json={"content": _content("replace")},
        )
        assert replaced.status_code == 200, replaced.text
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        published = client.post(
            "/v1/artifact-publications",
            json={
                "source": {"scope_id": source, "artifact": ref},
                "target_scope_id": target,
                "idempotency_key": "usage-publish",
            },
        )
        assert published.status_code == 201, published.text

    with sqlite3.connect(tmp_path / "topics.db") as connection:
        rows = connection.execute(
            "SELECT scope_id, purpose, operation, requests, input_tokens, output_tokens "
            "FROM pc_model_usage_daily WHERE purpose = 'topic_memory_indexing' ORDER BY scope_id"
        ).fetchall()
    assert {(scope_id, purpose, operation, requests) for scope_id, purpose, operation, requests, *_ in rows} == {
        (source, "topic_memory_indexing", "embedding", 2),
        (target, "topic_memory_indexing", "embedding", 1),
    }
    assert all(input_tokens > 0 and output_tokens == 0 for _, _, _, _, input_tokens, output_tokens in rows)


def test_statistics_outage_does_not_block_topic_memory_writes(tmp_path, monkeypatch):
    async def fail_record(repository, connection, *args):
        raise RuntimeError("injected statistics storage failure")  # noqa: TRY003

    # The runtime-owned recorder owns this call, so it is where an outage lands.
    monkeypatch.setattr(StatisticsRepository, "record", fail_record)
    embedding = UsageEmbeddings()
    with TestClient(_app(tmp_path, embedding)) as client:
        source, target = _scope(client, "statistics-source"), _scope(client, "statistics-target")
        created = _create(client, source, "create")
        path = created.headers["Location"]
        replaced = client.put(
            path,
            headers={"If-Match": created.headers["ETag"]},
            json={"content": _content("replace")},
        )
        assert replaced.status_code == 200, replaced.text
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        published = client.post(
            "/v1/artifact-publications",
            json={
                "source": {"scope_id": source, "artifact": ref},
                "target_scope_id": target,
                "idempotency_key": "statistics-outage",
            },
        )
        assert published.status_code == 201, published.text
        assert client.get(path).json()["content"] == _content("replace")
        target_ref = published.json()["target"]["artifact"]
        assert client.get(f"/v1/scopes/{target}/artifacts/topic-memory/{target_ref['artifact_id']}").status_code == 200


@pytest.mark.parametrize("operation", ["create", "replace", "publish"])
def test_usage_lock_wait_does_not_expire_successful_topic_embedding(tmp_path, monkeypatch, operation):
    """A competing writer must not fail the write nor spend the embedding deadline.

    Usage is best-effort, and this holds SQLite's write lock for as long as the
    recorder is willing to wait, so that one record may legitimately be dropped.
    What must hold is that the business write still succeeds with exactly one
    model call, and that the recorder keeps accounting once the contender is gone.
    """

    class CountedEmbeddings(UsageEmbeddings):
        completed_calls = 0

        async def embed(self, texts, /):
            result = await super().embed(texts)
            self.completed_calls += 1
            return result

    embedding = CountedEmbeddings()
    original = StatisticsRepository.record

    async def locked_record(repository, connection, *args):
        """Keep a competing writer on the lock for the whole recorder attempt."""

        async with connection.engine.connect() as locker:
            await locker.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                return await original(repository, connection, *args)
            finally:
                await locker.rollback()

    with TestClient(_app(tmp_path, embedding, embedding_timeout=0.1, busy_timeout_ms=300)) as client:
        source, target = _scope(client, "usage-lock-source"), _scope(client, "usage-lock-target")
        initial = None
        if operation != "create":
            initial = _create(client, source, "original")
        embedding.completed_calls = 0
        with monkeypatch.context() as injected:
            injected.setattr(StatisticsRepository, "record", locked_record)
            if operation == "create":
                response = client.post(
                    f"/v1/scopes/{source}/artifacts", json={"family": "topic-memory", "content": _content("updated")}
                )
            elif operation == "replace":
                assert initial is not None
                response = client.put(
                    initial.headers["Location"],
                    headers={"If-Match": initial.headers["ETag"]},
                    json={"content": _content("updated")},
                )
            else:
                assert initial is not None
                ref = {key: initial.json()[key] for key in ("family", "artifact_id", "revision")}
                response = client.post(
                    "/v1/artifact-publications",
                    json={
                        "source": {"scope_id": source, "artifact": ref},
                        "target_scope_id": target,
                        "idempotency_key": "usage-lock-publish",
                    },
                )
        assert response.status_code == (200 if operation == "replace" else 201), response.text
        assert embedding.completed_calls == 1
        if operation == "publish":
            ref = response.json()["target"]["artifact"]
            saved = client.get(f"/v1/scopes/{target}/artifacts/topic-memory/{ref['artifact_id']}")
            assert saved.json()["content"] == _content("original")
        else:
            saved = client.get(f"/v1/scopes/{source}/artifacts/topic-memory/{response.json()['artifact_id']}")
            assert saved.json()["content"] == _content("updated")
        # A statistics read drains the accepted prefix after the contender is
        # gone; ordinary writes no longer wait for accounting to catch up.
        _create(client, source, "accounting-recovered")
        statistics = client.post("/v1/stats", json={"selection": {"mode": "exact", "scope_ids": [source]}})
        assert statistics.status_code == 200, statistics.text
        assert _topic_embedding_requests(tmp_path / "topics.db", source) >= 1


@pytest.mark.parametrize("flush_timeout", [0.05, 30.0])
def test_stalled_usage_write_does_not_delay_or_fail_the_topic_write(tmp_path, monkeypatch, flush_timeout):
    """Usage recording is best-effort and runs outside the request's own path.

    The recorder is blocked on its own write here. That must not delay or fail
    the business write, and must not turn a completed model call into a failure.
    """

    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()
        settled = asyncio.Event()
        cancelled = asyncio.Event()
        original = StatisticsRepository.record

        async def stalled_record(repository, connection, *args):
            entered.set()
            try:
                await release.wait()
                return await original(repository, connection, *args)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                settled.set()

        def assert_usage_is_still_held():
            assert not release.is_set()
            if flush_timeout == 30.0:
                assert not cancelled.is_set(), "Usage recording expired before the business response"
                assert not settled.is_set()

        # This test stalls the recorder itself, so the budget must stay far beyond
        # the hold: a record dropped for spending its budget is never entered.
        app = _app(
            tmp_path,
            UsageEmbeddings(),
            model_usage_write_timeout_seconds=30.0,
            model_usage_flush_timeout_seconds=flush_timeout,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            created_scope = await client.post(
                "/v1/scopes", json={"title": "Stalled", "summary": "Stalled", "idempotency_key": "stalled"}
            )
            scope = created_scope.json()["scope_id"]
            path = f"/v1/scopes/{scope}/artifacts"
            payload = {"family": "topic-memory", "content": _content("stalled")}
            with monkeypatch.context() as injected:
                injected.setattr(StatisticsRepository, "record", stalled_record)
                writing = asyncio.create_task(client.post(path, json=payload))
                try:
                    # Observe completion before either long accounting budget can
                    # expire, while the events prove the recorder is still held.
                    # This test watchdog is not a business-response latency SLA.
                    async with asyncio.timeout(15):
                        await entered.wait()
                        response = await writing
                        assert response.status_code == 201, response.text
                        assert_usage_is_still_held()
                        captured = await client.post(
                            "/v1/sources/content",
                            json={"scope_id": scope, "source_id": "available", "content": "Still available"},
                        )
                        assert captured.status_code == 202, captured.text
                        assert_usage_is_still_held()
                        searched = await client.post(
                            "/v1/atomic-memory/search",
                            json={"scope_id": scope, "query": "Still available", "mode": "text"},
                        )
                        assert searched.status_code == 200, searched.text
                        assert_usage_is_still_held()
                    reading = asyncio.create_task(
                        client.post("/v1/stats", json={"selection": {"mode": "exact", "scope_ids": [scope]}})
                    )
                    if flush_timeout == 30.0:
                        await asyncio.sleep(0.05)
                        assert not reading.done()
                        release.set()
                    statistics = await asyncio.wait_for(reading, 5)
                    assert statistics.status_code == 200, statistics.text
                    assert statistics.json()["usage"]["totals"]["embedding"]["requests"] == int(release.is_set())
                    release.set()
                finally:
                    release.set()
                    if not writing.done():
                        writing.cancel()
                    await asyncio.gather(writing, return_exceptions=True)
            assert len((await client.get(path + "/topic-memory")).json()["items"]) == 1
            await _await_usage_record(tmp_path / "topics.db", scope, 30.0)
            assert (await client.post(path, json=payload)).status_code == 201

    asyncio.run(scenario())


def test_concurrent_writes_under_a_held_writer_lock_keep_every_usage_record(tmp_path):
    """The issue's own setting: concurrent scopes plus a competing writer holding the lock.

    Concurrency alone does not reproduce the report, because an in-memory model
    yields no long await. The lock has to be held across the requests, which is
    what a slow generation or embedding call does in a real deployment.

    The budgets must stay ordered, or the test measures the wrong thing:

        embedding timeout  <  lock hold  <  busy timeout
                            lock hold  <  record write budget

    Holding the lock past the busy timeout fails the *business* write on its own
    terms, which has nothing to do with accounting; holding it below the embedding
    timeout leaves the original defect unexercised; holding it past the recorder's
    own write budget lets a record be dropped before the final count is read.
    """

    writes = 6
    embedding_timeout = 0.2
    lock_hold_seconds = 0.6
    busy_timeout_ms = 2_000
    # Observe healthy accounting through contention, as in the stalled-write
    # cancellation case. The model, lock-hold and business-write budgets stay short.
    record_write_budget = 30.0

    async def scenario():
        app = _app(
            tmp_path,
            UsageEmbeddings(),
            embedding_timeout=embedding_timeout,
            busy_timeout_ms=busy_timeout_ms,
            model_usage_write_timeout_seconds=record_write_budget,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            created_scope = await client.post(
                "/v1/scopes", json={"title": "Concurrent", "summary": "Concurrent", "idempotency_key": "concurrent"}
            )
            scope = created_scope.json()["scope_id"]
            path = f"/v1/scopes/{scope}/artifacts"
            payloads = [{"family": "topic-memory", "content": _content(f"c{index}")} for index in range(writes)]
            holder = sqlite3.connect(tmp_path / "topics.db")
            try:
                holder.execute("BEGIN IMMEDIATE")
                holder.execute("SELECT * FROM pc_scopes").fetchall()

                async def release_later() -> None:
                    await asyncio.sleep(lock_hold_seconds)
                    holder.rollback()

                releasing = asyncio.create_task(release_later())
                responses = await asyncio.gather(*(client.post(path, json=payload) for payload in payloads))
                await releasing
            finally:
                holder.rollback()
                holder.close()
            assert [response.status_code for response in responses] == [201] * writes

    asyncio.run(scenario())

    # Drain at shutdown: the competing lock can outlast a request's flush
    # checkpoint, but must end inside the recorder's write budget.
    # Every accepted record must be present once contention ends.
    assert _topic_embedding_requests(tmp_path / "topics.db") == writes


def test_usage_write_failure_logs_no_traceback_and_keeps_the_round(tmp_path, monkeypatch, caplog):
    """Request 1 of the issue: the reported traceback is gone and the round survives."""

    async def fail_record(repository, connection, *args):
        raise OperationalError("INSERT INTO pc_model_usage_daily", {}, Exception("database is locked"))  # noqa: TRY003

    monkeypatch.setattr(StatisticsRepository, "record", fail_record)
    with caplog.at_level(logging.DEBUG), TestClient(_app(tmp_path, UsageEmbeddings())) as client:
        scope = _scope(client, "outage-round")
        created = _create(client, scope, "survives")
        assert created.status_code == 201, created.text
        saved = client.get(f"/v1/scopes/{scope}/artifacts/topic-memory/{created.json()['artifact_id']}")
        assert saved.json()["content"] == _content("survives")

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize("record_fails", [False, True], ids=["normal", "storage-failure"])
def test_cancelling_a_statistics_read_during_a_stalled_usage_write_leaves_the_runtime_healthy(
    tmp_path, monkeypatch, record_fails
):
    """Cancellation may lose a usage record, but later work must still be recorded."""

    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()
        failed = asyncio.Event()
        settled = asyncio.Event()
        original_record = StatisticsRepository.record
        flushing = asyncio.Event()
        original_flush = RelationalScopedStatistics.flush_model_usage
        record_write_budget = 30.0

        async def observed_flush(statistics):
            flushing.set()
            await original_flush(statistics)

        async def stalled_record(repository, connection, *args):
            entered.set()
            try:
                await release.wait()
                if record_fails:
                    failed.set()
                    raise ValueError("injected closed usage connection")  # noqa: TRY003
                return await original_record(repository, connection, *args)
            finally:
                settled.set()

        # Cancelling an await does not end SQLite's native busy-handler wait.
        # Keep that wait below the cancellation assertion's five-second bound.
        app = _app(
            tmp_path,
            UsageEmbeddings(),
            busy_timeout_ms=100,
            model_usage_write_timeout_seconds=record_write_budget,
            model_usage_flush_timeout_seconds=record_write_budget,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            created_scope = await client.post(
                "/v1/scopes", json={"title": "Cancelled", "summary": "Cancelled", "idempotency_key": "cancelled"}
            )
            assert created_scope.status_code == 201, created_scope.text
            scope = created_scope.json()["scope_id"]
            path = f"/v1/scopes/{scope}/artifacts"
            payload = {"family": "topic-memory", "content": _content("cancelled")}
            with monkeypatch.context() as injected:
                injected.setattr(StatisticsRepository, "record", stalled_record)
                injected.setattr(RelationalScopedStatistics, "flush_model_usage", observed_flush)
                stats_payload = {"selection": {"mode": "exact", "scope_ids": [scope]}}
                pending = None
                try:
                    # Setup has no response-time SLA. Observe the business write
                    # before accounting can expire, with the recorder still held.
                    async with asyncio.timeout(15):
                        created = await client.post(path, json=payload)
                        assert created.status_code == 201, created.text
                        await entered.wait()
                    assert not release.is_set()
                    assert not settled.is_set(), "Usage recording ended before the cancellation scenario"
                    pending = asyncio.create_task(client.post("/v1/stats", json=stats_payload))
                    # Statistics reads still wait for their accepted prefix;
                    # cancelling the reader must not cancel the owned recorder.
                    await asyncio.wait_for(asyncio.gather(entered.wait(), flushing.wait()), 5)
                    assert not pending.done()
                    pending.cancel()
                    done, _ = await asyncio.wait({pending}, timeout=5)
                    assert pending in done, "cancelled request did not finish"
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                finally:
                    release.set()
                    if pending is not None:
                        if not pending.done():
                            pending.cancel()
                        done, _ = await asyncio.wait({pending}, timeout=5)
                        assert pending in done, "request cleanup did not finish"
                        await asyncio.gather(pending, return_exceptions=True)
                drained = await asyncio.wait_for(client.post("/v1/stats", json=stats_payload), record_write_budget + 5)
                assert drained.status_code == 200, drained.text
            assert failed.is_set() == record_fails
            if not record_fails:
                await _await_usage_record(tmp_path / "topics.db", scope, record_write_budget)
                assert _topic_embedding_requests(tmp_path / "topics.db", scope) == 1
            listed = await client.get(path + "/topic-memory")
            assert listed.status_code == 200, listed.text
            assert len(listed.json()["items"]) == 1
            artifact_id = listed.json()["items"][0]["artifact_id"]
            saved = await client.get(f"{path}/topic-memory/{artifact_id}")
            assert saved.status_code == 200, saved.text
            assert saved.json()["content"] == payload["content"]
            previous_requests = _topic_embedding_requests(tmp_path / "topics.db", scope)
            recovered = await client.post(path, json={"family": "topic-memory", "content": _content("recovered")})
            assert recovered.status_code == 201, recovered.text
            saved = await client.get(recovered.headers["Location"])
            assert saved.status_code == 200, saved.text
            assert saved.json()["content"] == _content("recovered")
            await _await_usage_record(
                tmp_path / "topics.db", scope, record_write_budget, minimum_requests=previous_requests + 1
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("topic_family", [False, True])
def test_legacy_tags_survive_transactional_upgrade_and_repeated_startup(tmp_path, topic_family):
    with TestClient(_app(tmp_path)) as client:
        scope = _scope(client, "legacy")
        created = client.post(
            f"/v1/scopes/{scope}/artifacts",
            json={
                "family": "experience",
                "content": {"situation": "Legacy", "action": "Upgrade", "outcome": "Preserved", "lesson": "Keep tags"},
            },
        )
        assert created.status_code == 201, created.text
        path = created.headers["Location"] + "/tags"
        empty = client.get(path)
        tagged = client.put(path, headers={"If-Match": empty.headers["ETag"]}, json={"tags": ["客户A", "Release"]})
        assert tagged.status_code == 200, tagged.text
    database = tmp_path / "topics.db"
    # Reproduce the previous release's constraint, retaining its persisted tag rows.
    with sqlite3.connect(database) as connection:
        ddl = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'pc_artifact_tags'").fetchone()[0]
        rows = connection.execute("SELECT * FROM pc_artifact_tags").fetchall()
        connection.execute("DROP TABLE pc_artifact_tags")
        families = "'memory', 'experience', 'skill', 'handoff'" + (", 'topic-memory'" if topic_family else "")
        connection.execute(
            ddl.replace(
                "CONSTRAINT ck_pc_artifact_tags_target",
                f"CONSTRAINT ck_pc_artifact_tags_family CHECK (family IN ({families})), "
                "CONSTRAINT ck_pc_artifact_tags_target",
            )
        )
        connection.executemany("INSERT INTO pc_artifact_tags VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    class InterruptedUpgrade(Exception):
        pass

    async def upgrade(*, interrupt=False):
        engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
        try:
            async with engine.begin() as connection:
                await ensure_topic_memory_tag_schema(connection)
                if interrupt:
                    raise InterruptedUpgrade
        finally:
            await engine.dispose()

    with pytest.raises(InterruptedUpgrade):
        asyncio.run(upgrade(interrupt=True))
    with sqlite3.connect(database) as connection:
        assert (
            "ck_pc_artifact_tags_family"
            in connection.execute("SELECT sql FROM sqlite_master WHERE name = 'pc_artifact_tags'").fetchone()[0]
        )
        assert connection.execute("SELECT * FROM pc_artifact_tags").fetchall() == rows
    # Repair the isolated legacy constraint before normal Server admission.
    asyncio.run(upgrade())
    configuration_tags = {}
    for restart in range(2):
        with TestClient(_app(tmp_path)) as client:
            current = client.get(path)
            assert current.json() == tagged.json()
            assert current.headers["ETag"] == tagged.headers["ETag"]
            topic = _create(client, scope, "upgraded")
            topic_tags = topic.headers["Location"] + "/tags"
            empty = client.get(topic_tags)
            assert (
                client.put(
                    topic_tags, headers={"If-Match": empty.headers["ETag"]}, json={"tags": ["Release"]}
                ).status_code
                == 200
            )
            if restart == 0:
                for request in (
                    {"family": "profile", "content": {"content": "# Preserve labels"}},
                    {
                        "family": "prompt",
                        "prompt_key": "memory.extract",
                        "content": {
                            "schema_version": "powercontext.prompt.v1",
                            "mode": "auto",
                            "instructions": "",
                            "demonstrations": [],
                        },
                    },
                ):
                    configuration = client.post(f"/v1/scopes/{scope}/artifacts", json=request)
                    assert configuration.status_code == 201, configuration.text
                    tag_path = configuration.headers["Location"] + "/tags"
                    empty = client.get(tag_path)
                    saved = client.put(
                        tag_path, headers={"If-Match": empty.headers["ETag"]}, json={"tags": ["Release"]}
                    )
                    assert saved.status_code == 200, saved.text
                    configuration_tags[tag_path] = saved.json()
            for tag_path, saved_tags in configuration_tags.items():
                assert client.get(tag_path).json() == saved_tags
    with sqlite3.connect(database) as connection:
        ddl = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'pc_artifact_tags'").fetchone()[0]
        assert "ck_pc_artifact_tags_family" not in ddl
        assert "ck_pc_artifact_tags_target" in ddl
        assert connection.execute("PRAGMA foreign_key_list('pc_artifact_tags')").fetchall()
        assert any(row[5] for row in connection.execute("PRAGMA table_info('pc_artifact_tags')"))
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        indexes = {row[1] for row in connection.execute("PRAGMA index_list('pc_artifact_tags')")}
        assert {"ix_pc_artifact_tags_family_key", "ix_pc_artifact_tags_key"} <= indexes


def test_prepared_replace_rechecks_head_and_publication_races_are_idempotent(tmp_path):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class DelayedEmbeddings(Embeddings):
            async def embed(self, texts, /):
                if texts[0].startswith("slow\n"):
                    entered.set()
                    await release.wait()
                return await super().embed(texts)

        app = _app(tmp_path, DelayedEmbeddings())
        competing_app = _app(tmp_path, Embeddings())
        async with (
            app.router.lifespan_context(app),
            competing_app.router.lifespan_context(competing_app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=competing_app), base_url="http://test"
            ) as competing_client,
        ):
            scopes = []
            for name in ("race-source", "race-target"):
                result = await client.post("/v1/scopes", json={"title": name, "summary": name, "idempotency_key": name})
                scopes.append(result.json()["scope_id"])
            source, target = scopes
            created = await client.post(
                f"/v1/scopes/{source}/artifacts", json={"family": "topic-memory", "content": _content("initial")}
            )
            assert created.status_code == 201, created.text
            path = created.headers["Location"]
            headers = {"If-Match": created.headers["ETag"]}
            slow = asyncio.create_task(client.put(path, headers=headers, json={"content": _content("slow")}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                winner = await asyncio.wait_for(
                    competing_client.put(path, headers=headers, json={"content": _content("winner")}), 5
                )
                assert winner.status_code == 200, winner.text
            finally:
                release.set()
            assert (await slow).status_code == 412
            assert (await client.get(path)).json()["content"] == _content("winner")
            assert len((await client.get(path + "/revisions")).json()["items"]) == 2
            ref = {key: winner.json()[key] for key in ("family", "artifact_id", "revision")}
            request = {
                "source": {"scope_id": source, "artifact": ref},
                "target_scope_id": target,
                "idempotency_key": "race",
            }
            results = await asyncio.gather(
                *(worker.post("/v1/artifact-publications", json=request) for worker in (client, competing_client))
            )
            assert [result.status_code for result in results] == [201, 201]
            assert results[0].json() == results[1].json()
            assert len((await client.get(f"/v1/scopes/{target}/artifacts/topic-memory")).json()["items"]) == 1

            target_ref = results[0].json()["target"]["artifact"]
            target_path = f"/v1/scopes/{target}/artifacts/topic-memory/{target_ref['artifact_id']}"
            slow_revision = await competing_client.put(
                path, headers={"If-Match": winner.headers["ETag"]}, json={"content": _content("slow")}
            )
            assert slow_revision.status_code == 200, slow_revision.text
            newest = await competing_client.put(
                path, headers={"If-Match": slow_revision.headers["ETag"]}, json={"content": _content("newest")}
            )
            assert newest.status_code == 200, newest.text
            entered.clear()
            release.clear()
            older_request = request | {"source": {"scope_id": source, "artifact": ref | {"revision": 3}}}
            newer_request = request | {"source": {"scope_id": source, "artifact": ref | {"revision": 4}}}
            delayed = asyncio.create_task(client.post("/v1/artifact-publications", json=older_request))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                refreshed = await asyncio.wait_for(
                    competing_client.post("/v1/artifact-publications", json=newer_request), 5
                )
                assert refreshed.status_code == 201, refreshed.text
                assert refreshed.headers["X-Publication-Outcome"] == "replaced"
            finally:
                release.set()
            skipped = await delayed
            assert skipped.status_code == 201, skipped.text
            assert skipped.headers["X-Publication-Outcome"] == "skipped"
            assert skipped.json() == refreshed.json()
            assert refreshed.json()["target"]["artifact"] == target_ref | {"revision": 2}
            details = (await client.get(target_path)).json()
            assert details["content"] == _content("newest")
            assert details["published_from"]["revision"] == 4

    asyncio.run(scenario())


def test_index_failure_rolls_back_create_replace_and_publication(tmp_path):
    with TestClient(_app(tmp_path), raise_server_exceptions=False) as client:
        source, target = _scope(client, "atomic-source"), _scope(client, "atomic-target")
        created = _create(client, source, "original")
        path = created.headers["Location"]
        ref = {key: created.json()[key] for key in ("family", "artifact_id", "revision")}
        request = {
            "source": {"scope_id": source, "artifact": ref},
            "target_scope_id": target,
            "idempotency_key": "atomic",
        }
        reject_projection = (
            "CREATE TRIGGER reject_topic_projection BEFORE INSERT ON pc_topic_memory_active_topics "
            "BEGIN SELECT RAISE(ABORT, 'index storage failure'); END"
        )
        with sqlite3.connect(tmp_path / "topics.db") as connection:
            source_count = connection.execute("SELECT count(*) FROM pc_sources").fetchone()[0]
            connection.execute(reject_projection)
        try:
            failed_create = client.post(
                f"/v1/scopes/{source}/artifacts", json={"family": "topic-memory", "content": _content("failed")}
            )
            assert failed_create.status_code == 500
            assert (
                client.put(
                    path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("failed")}
                ).status_code
                == 500
            )
            assert client.post("/v1/artifact-publications", json=request).status_code == 500
        finally:
            with sqlite3.connect(tmp_path / "topics.db") as connection:
                connection.execute("DROP TRIGGER reject_topic_projection")
        assert client.get(path).json()["content"] == _content("original")
        assert len(client.get(path + "/revisions").json()["items"]) == 1
        assert len(client.get(f"/v1/scopes/{source}/artifacts/topic-memory").json()["items"]) == 1
        assert client.get(f"/v1/scopes/{target}/artifacts/topic-memory").json()["items"] == []
        search = client.post("/v1/topic-memory/search", json={"scope_id": source, "query": "original"})
        assert search.status_code == 200 and search.json()["hits"]
        with sqlite3.connect(tmp_path / "topics.db") as connection:
            assert connection.execute("SELECT count(*) FROM pc_sources").fetchone()[0] == source_count
            assert connection.execute("SELECT count(*) FROM pc_artifact_publications").fetchone()[0] == 0
        published = client.post("/v1/artifact-publications", json=request)
        assert published.status_code == 201, published.text
        target_id = published.json()["target"]["artifact"]["artifact_id"]
        target_path = f"/v1/scopes/{target}/artifacts/topic-memory/{target_id}"
        changed = client.put(path, headers={"If-Match": created.headers["ETag"]}, json={"content": _content("changed")})
        assert changed.status_code == 200, changed.text
        refresh = request | {"source": {"scope_id": source, "artifact": ref | {"revision": 2}}}
        with sqlite3.connect(tmp_path / "topics.db") as connection:
            connection.execute(reject_projection)
        try:
            assert client.post("/v1/artifact-publications", json=refresh).status_code == 500
        finally:
            with sqlite3.connect(tmp_path / "topics.db") as connection:
                connection.execute("DROP TRIGGER reject_topic_projection")
        assert client.get(target_path).json()["content"] == _content("original")
        assert client.get(target_path + "/revisions/2").status_code == 404
        assert client.post("/v1/artifact-publications", json=request).json() == published.json()
        refreshed = client.post("/v1/artifact-publications", json=refresh)
        assert refreshed.status_code == 201, refreshed.text
        assert refreshed.headers["X-Publication-Outcome"] == "replaced"
        assert client.get(target_path).json()["content"] == _content("changed")


def test_manual_embedding_obeys_configured_timeout_without_writing(tmp_path):
    class SlowEmbeddings(Embeddings):
        async def embed(self, texts, /):
            if texts[0].startswith("blocked\n"):
                await asyncio.Event().wait()
            return await super().embed(texts)

    with TestClient(_app(tmp_path, SlowEmbeddings(), embedding_timeout=0.02)) as client:
        scope = _scope(client, "timeout")
        failed = client.post(
            f"/v1/scopes/{scope}/artifacts", json={"family": "topic-memory", "content": _content("blocked")}
        )
        assert failed.status_code == 503, failed.text
        assert client.get(f"/v1/scopes/{scope}/artifacts/topic-memory").json()["items"] == []
        _create(client, scope, "recovered")


def test_direct_topic_writes_keep_structural_validation_for_literal_templates(tmp_path):
    content = {
        "title": "T-19",
        "summary": "S-19 coordinated without merging historical identities.",
        "detail": "D-19 coordinated detail preserving distinct historical identity.",
    }
    with TestClient(_app(tmp_path)) as client:
        scope = _scope(client, "literal-template")
        created = client.post(f"/v1/scopes/{scope}/artifacts", json={"family": "topic-memory", "content": content})
        assert created.status_code == 201, created.text
        artifact_id = created.json()["artifact_id"]
        exact = client.get(f"/v1/scopes/{scope}/artifacts/topic-memory/{artifact_id}/revisions/1")
        assert exact.status_code == 200, exact.text
        assert exact.json()["content"] == content
