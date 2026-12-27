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


@pytest.mark.parametrize("key", [None, "test-key"])
def test_rerank_preserves_endpoint_query_and_uses_only_adapter_credentials(key: str | None) -> None:
    endpoint = f"{_ENDPOINT}?api-version=2026-01-01&tag=a&tag=b"

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL(endpoint)
        assert request.headers.get("Authorization") == (None if key is None else f"Bearer {key}")
        assert "Cookie" not in request.headers
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(provider),
            params={"api-version": "client-default"},
            headers={"Authorization": "Bearer other-key"},
            auth=("other-user", "other-password"),
            cookies={"session": "other-session"},
        ) as client:
            reranker = HTTPReranker(client, endpoint=endpoint, model="ranking-model", api_key=key)
            assert await reranker.rerank("query", ["passage"], top_k=1) == [(0, 0.5)]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("endpoint", "model", "api_key", "timeout"),
    [
        ("/rerank", "rank", None, 0.8),
        ("ftp://rank.example.test/rerank", "rank", None, 0.8),
        ("https://user:password@rank.example.test/rerank", "rank", None, 0.8),
        ("http://rank.example.test/rerank", "rank", "test-key", 0.8),
        (_ENDPOINT, " ", None, 0.8),
        (_ENDPOINT, "rank", None, 0),
        (_ENDPOINT, "rank", None, float("nan")),
    ],
)
def test_reranker_rejects_invalid_configuration(endpoint: str, model: str, api_key: str | None, timeout: float) -> None:
    async def scenario() -> None:
        async with httpx.AsyncClient() as client:
            with pytest.raises(ValueError):
                HTTPReranker(client, endpoint=endpoint, model=model, api_key=api_key, timeout=timeout)

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:8000/rerank", "http://[::1]:8000/rerank"])
def test_reranker_accepts_credentials_on_loopback_http(endpoint: str) -> None:
    async def scenario() -> None:
        async with httpx.AsyncClient() as client:
            HTTPReranker(client, endpoint=endpoint, model="ranking-model", api_key="test-key")

    asyncio.run(scenario())


def test_rerank_limits_the_serialized_request_size_before_sending() -> None:
    passage = "知识库"
    body = '{"model":"rank","query":"query","documents":["知识库"],"top_n":1}'.encode()
    sent = []

    def provider(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            with pytest.raises(ValueError):
                HTTPReranker(client, endpoint=_ENDPOINT, model="rank", max_request_bytes=0)
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="rank", max_request_bytes=len(body))
            with pytest.raises(RerankError, match=r"^upstream_error$"):
                await reranker.rerank("query", [f"{passage}甲"], top_k=1)
            assert not sent
            assert await reranker.rerank("query", [passage], top_k=1) == [(0, 0.5)]
            assert sent == [body]

    asyncio.run(scenario())


def test_rerank_truncates_valid_provider_results_after_sorting() -> None:
    def provider(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["top_n"] == 1
        return httpx.Response(
            200,
            json={"results": [{"index": 0, "relevance_score": 0.5}, {"index": 1, "relevance_score": 0.9}]},
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            reranker = HTTPReranker(client, endpoint=_ENDPOINT, model="ranking-model")
            assert await reranker.rerank("query", ["one", "two"], top_k=1) == [(1, 0.9)]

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
        pytest.param(b"[" * 10_000 + b"]" * 10_000, 1, id="deeply-nested-json"),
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
        (b'{"results":[{"index":0,"relevance_score":0.5},{"index":0,"relevance_score":0.4}]}', 1),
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
