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
import json
import sys
import traceback
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.reranker import HTTPReranker, Reranker, RerankError

_ENDPOINT = "https://rank.example.test/provider/v1/rerank"


@pytest.mark.parametrize("key", [None, "test-key"])
def test_rerank_posts_the_standard_request_and_returns_ranked_indices(key: str | None) -> None:
    passages = ["First passage", "Second passage", "Third passage"]

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == httpx.URL(_ENDPOINT)
        assert request.headers.get("Authorization") == (None if key is None else f"Bearer {key}")
        assert json.loads(request.content) == {
            "model": "ranking-model",
            "query": "Search query",
            "documents": passages,
            "top_n": 2,
        }
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": -1},
                    {"index": 2, "relevance_score": 2.5, "document": {"text": "Ignored"}},
                ]
            },
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            reranker: Reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model", api_key=key)
            assert await reranker.rerank("Search query", passages, top_k=2) == [(2, 2.5), (0, -1.0)]

    asyncio.run(scenario())


def test_rerank_caps_top_n_at_the_number_of_passages_and_skips_empty_input() -> None:
    def provider(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["top_n"] == 1
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model")
            assert await reranker.rerank("query", [], top_k=3) == []
            assert await reranker.rerank("query", ["passage"], top_k=3) == [(0, 0.5)]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("body", "top_k"),
    [
        (b"not-json", 1),
        (b"[]", 1),
        (b'{"results":{}}', 1),
        (b'{"results":[]}', 1),
        (b'{"results":[null]}', 1),
        (b'{"results":[{"index":true,"relevance_score":0.5}]}', 1),
        (b'{"results":[{"index":2,"relevance_score":0.5}]}', 1),
        (b'{"results":[{"index":-1,"relevance_score":0.5}]}', 1),
        (b'{"results":[{"index":0,"relevance_score":true}]}', 1),
        (b'{"results":[{"index":0,"relevance_score":"0.5"}]}', 1),
        (b'{"results":[{"index":0,"relevance_score":1e400}]}', 1),
        (b'{"results":[{"index":0,"relevance_score":0.5}]}', 2),
        (b'{"results":[{"index":0,"relevance_score":0.5},{"index":0,"relevance_score":0.4}]}', 2),
    ],
)
def test_rerank_rejects_malformed_or_incomplete_provider_results(body: bytes, top_k: int) -> None:
    async def scenario() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
        async with httpx.AsyncClient(transport=transport) as client:
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model")
            with pytest.raises(RerankError, match=r"^upstream_error$") as rejected:
                await reranker.rerank("query", ["one", "two"], top_k=top_k)
            assert rejected.value.reason == "upstream_error"

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [503, 307, httpx.ConnectError, httpx.ReadTimeout])
def test_rerank_classifies_http_failures_without_exposing_provider_details(
    failure: int | type[httpx.RequestError],
) -> None:
    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL(_ENDPOINT)
        if isinstance(failure, int):
            return httpx.Response(
                failure, headers={"Location": "https://other.example.test"}, content=b"private upstream details"
            )
        raise failure("private upstream details", request=request)  # noqa: TRY003

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider), follow_redirects=True) as client:
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model", api_key="test-key")
            reason = "timeout" if failure is httpx.ReadTimeout else "upstream_error"
            with pytest.raises(RerankError, match=f"^{reason}$") as rejected:
                await reranker.rerank("query", ["passage"], top_k=1)
            assert rejected.value.reason == reason
            assert "private upstream details" not in "".join(traceback.format_exception(rejected.value))

    asyncio.run(scenario())


def test_rerank_enforces_the_total_request_deadline() -> None:
    async def scenario() -> None:
        async def provider(request: httpx.Request) -> httpx.Response:
            await asyncio.Event().wait()
            pytest.fail("The request should have been cancelled")

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model", timeout=0.01)
            async with asyncio.timeout(5):
                with pytest.raises(RerankError, match=r"^timeout$"):
                    await reranker.rerank("query", ["passage"], top_k=1)

    asyncio.run(scenario())
