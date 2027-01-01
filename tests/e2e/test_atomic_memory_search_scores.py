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

from __future__ import annotations

import asyncio
import math
from pathlib import Path

import httpx
import pytest

from powercontext.builtin.artifacts.memory import EmbeddingProfile, MemoryRerankDecision
from powercontext.builtin.inference import EmbeddingResult, InferenceUsage
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings

# The query vector is (1, 0, 0); each memory is placed at a known cosine angle to it.
_VECTORS = {"near": (1.0, 0.0, 0.0), "mid": (0.8, 0.6, 0.0), "far": (0.4, math.sqrt(0.84), 0.0)}
_SIMILARITY = {"alpha near": 1.0, "alpha mid": 0.8, "alpha far": 0.4, "far only": 0.4}


class _Embedding:
    profile = EmbeddingProfile(profile_id="search-scores", model="fixture", dimension=3)

    async def embed(self, texts, /):
        vectors = []
        for text in texts:
            vector = (1.0, 0.0, 0.0)
            for key, candidate in _VECTORS.items():
                if key in text:
                    vector = candidate
            vectors.append(vector)
        return EmbeddingResult(vectors=tuple(vectors))


class _ReversingReranker:
    policy_id = "search-scores-reranker"
    supports_atomic_memory = True

    async def rerank(self, query, candidates, limit, /):
        return MemoryRerankDecision(
            selected_ranks=tuple(range(len(candidates), 0, -1))[:limit], usage=InferenceUsage(requests=1)
        )


def _app(tmp_path: Path):
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scores.db'}"),
            runtime=RuntimeConfig(),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=_Embedding(),
    )


async def _remember(client: httpx.AsyncClient, scope_id: str, texts: tuple[str, ...]) -> None:
    for text in texts:
        response = await client.post("/v1/memory/remember", json={"scope_id": scope_id, "kind": "fact", "text": text})
        assert response.status_code == 200, response.text


async def _scope_id(client: httpx.AsyncClient) -> str:
    response = await client.get("/v1/scopes/default")
    assert response.status_code == 200, response.text
    return response.json()["scope_id"]


def _texts(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [hit["memory"]["text"] for hit in response.json()["hits"]]


def test_http_memory_search_omits_unset_channel_scores(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            await _remember(client, scope_id, ("alpha near",))
            response = await client.post(
                "/v1/memory/search", json={"scope_id": scope_id, "query": "alpha", "mode": "fts"}
            )
            assert _texts(response) == ["alpha near"]
            body = response.json()
            assert set(body) == {"mode", "hits"}
            (hit,) = body["hits"]
            assert set(hit) == {"memory", "score", "matched_by"}
            assert hit["memory"]["merged_into_id"] is None

    asyncio.run(scenario())


def test_atomic_search_preserves_the_released_response_shape_by_default(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            path = "/v1/atomic-memory/search"
            search = {"scope_id": scope_id, "query": "alpha"}

            # Released clients reject unknown fields even when their value is null.
            empty = await client.post(path, json=search)
            assert empty.json() == {"mode": "text", "hits": []}
            await _remember(client, scope_id, ("alpha near",))
            response = await client.post(path, json=search)
            assert _texts(response) == ["alpha near"]
            body = response.json()
            assert set(body) == {"mode", "hits"}
            (hit,) = body["hits"]
            assert set(hit) == {"memory", "score", "matched_by"}
            assert hit["memory"]["merged_into_id"] is None
            disabled = await client.post(path, json={**search, "include_scores": False})
            assert disabled.json() == body

    asyncio.run(scenario())


def test_http_atomic_search_returns_each_channel_score(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            await _remember(client, scope_id, ("alpha near", "alpha mid", "alpha far", "far only"))

            response = await client.post(
                "/v1/atomic-memory/search",
                json={"scope_id": scope_id, "query": "alpha", "mode": "hybrid", "limit": 10, "include_scores": True},
            )
            body = response.json()
            assert (body["mode"], body["fusion"], body["reranked"]) == ("hybrid", "rrf", False)
            hits = {hit["memory"]["text"]: hit for hit in body["hits"]}
            assert set(hits) == {"alpha near", "alpha mid", "alpha far", "far only"}
            assert all(hit["matched_by"] == ["text", "vector"] for text, hit in hits.items() if text != "far only")
            assert hits["far only"]["matched_by"] == ["vector"]

            vector_only = await client.post(
                "/v1/atomic-memory/search",
                json={"scope_id": scope_id, "query": "alpha", "mode": "vector", "limit": 10, "include_scores": True},
            )
            vector_hits = {hit["memory"]["text"]: hit for hit in vector_only.json()["hits"]}
            assert set(vector_hits) == set(hits)
            for text, hit in hits.items():
                scores = hit["scores"]
                # The same memory has the same similarity in hybrid and vector-only searches.
                assert scores["vector"]["similarity"] == pytest.approx(_SIMILARITY[text])
                assert scores["vector"] == vector_hits[text]["scores"]["vector"]
                assert scores["vector"]["similarity"] == pytest.approx(1 - scores["vector"]["distance"] ** 2 / 2)
                if text != "far only":
                    assert 0 <= scores["text"]["relevance"] <= 1
                    # SQLite BM25 is a negative number; OceanBase match() is a positive one.
                    strength = abs(scores["text"]["raw"])
                    assert scores["text"]["relevance"] == pytest.approx(strength / (1 + strength), rel=1e-6)
                else:
                    # Only the channels in matched_by are present.
                    assert set(scores) == {"vector"}
            text_only = await client.post(
                "/v1/atomic-memory/search",
                json={"scope_id": scope_id, "query": "alpha", "mode": "text", "limit": 10, "include_scores": True},
            )
            text_hits = {hit["memory"]["text"]: hit for hit in text_only.json()["hits"]}
            assert set(text_hits) == {"alpha near", "alpha mid", "alpha far"}
            assert all(set(hit["scores"]) == {"text"} for hit in text_hits.values())

    asyncio.run(scenario())


def test_http_atomic_search_min_similarity_filters_only_the_vector_channel(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            await _remember(client, scope_id, ("alpha near", "alpha mid", "alpha far", "far only"))
            search = {"scope_id": scope_id, "query": "alpha", "mode": "hybrid", "limit": 10, "include_scores": True}

            default = await client.post("/v1/atomic-memory/search", json=search)
            explicit_null = await client.post("/v1/atomic-memory/search", json={**search, "min_similarity": None})
            assert default.json() == explicit_null.json()

            raised = await client.post("/v1/atomic-memory/search", json={**search, "min_similarity": 0.6})
            hits = {hit["memory"]["text"]: hit for hit in raised.json()["hits"]}
            plain = await client.post(
                "/v1/atomic-memory/search",
                json={"scope_id": scope_id, "query": "alpha", "mode": "hybrid", "limit": 10, "min_similarity": 0.6},
            )
            assert plain.json() == {
                "mode": "hybrid",
                "hits": [{k: v for k, v in hit.items() if k != "scores"} for hit in raised.json()["hits"]],
            }
            # A memory below the floor is still returned when the lexical channel matched it.
            assert set(hits) == {"alpha near", "alpha mid", "alpha far"}
            assert hits["alpha far"]["matched_by"] == ["text"]
            assert "vector" not in hits["alpha far"]["scores"]
            assert all(
                hit["scores"]["vector"]["similarity"] >= 0.6 for text, hit in hits.items() if text != "alpha far"
            )

            vector = await client.post(
                "/v1/atomic-memory/search",
                json={**search, "mode": "vector", "min_similarity": 0.6},
            )
            assert _texts(vector) == ["alpha near", "alpha mid"]
            limited = await client.post(
                "/v1/atomic-memory/search",
                json={**search, "mode": "vector", "min_similarity": 0.6, "limit": 1},
            )
            assert _texts(limited) == ["alpha near"]

            # Nothing else is more similar than the returned hits, so a higher floor can only shrink the page.
            every_memory = await client.post("/v1/atomic-memory/search", json={**search, "mode": "vector"})
            assert set(_texts(every_memory)) == set(_SIMILARITY)

            # The lexical channel has no similarity, so the field leaves a text search unchanged.
            text = await client.post("/v1/atomic-memory/search", json={**search, "mode": "text", "min_similarity": 1.0})
            assert set(_texts(text)) == {"alpha near", "alpha mid", "alpha far"}

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["-0.1", "1.5", '"0.6"', "NaN", "Infinity"])
def test_http_atomic_search_rejects_min_similarity_outside_zero_to_one(tmp_path: Path, value: str) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            # JSON itself cannot carry NaN or Infinity, so the body is sent as raw text.
            response = await client.post(
                "/v1/atomic-memory/search",
                content=f'{{"scope_id": "{scope_id}", "query": "alpha", "min_similarity": {value}}}',
                headers={"Content-Type": "application/json"},
            )
            assert response.status_code == 422, response.text

    asyncio.run(scenario())


def test_http_atomic_search_marks_reranked_order_and_keeps_rrf_score(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def scenario():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            scope_id = await _scope_id(client)
            await _remember(client, scope_id, ("alpha near", "alpha mid"))
            search = {"scope_id": scope_id, "query": "alpha", "mode": "hybrid", "limit": 10, "include_scores": True}
            original = await client.post("/v1/atomic-memory/search", json=search)
            assert original.status_code == 200, original.text
            baseline = original.json()
            assert baseline["reranked"] is False
            assert set(_texts(original)) == {"alpha near", "alpha mid"}

            app.state.application.atomic_memory._application.reranker = _ReversingReranker()
            response = await client.post("/v1/atomic-memory/search", json=search)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["reranked"] is True
            assert body["hits"] == baseline["hits"][::-1]

    asyncio.run(scenario())
