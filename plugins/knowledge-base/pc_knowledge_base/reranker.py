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

"""Remote reranking for the knowledge-base plugin."""

from __future__ import annotations

import asyncio
from math import isfinite
from typing import Literal, Protocol

import httpx


class Reranker(Protocol):
    async def rerank(self, query: str, passages: list[str], *, top_k: int) -> list[tuple[int, float]]:
        """Return up to top_k original passage indices with scores in descending order."""
        ...


class RerankError(RuntimeError):
    """A sanitized failure that the retrieval pipeline can use to select a fallback."""

    def __init__(self, reason: Literal["timeout", "upstream_error"]) -> None:
        self.reason = reason
        super().__init__(reason)


class HTTPReranker:
    """Use a complete rerank endpoint URL and a caller-owned, reusable HTTP client."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 0.8,
    ) -> None:
        try:
            url = httpx.URL(endpoint)
        except httpx.InvalidURL:
            raise ValueError("Reranking requires a valid HTTP(S) endpoint") from None  # noqa: TRY003
        if url.scheme not in {"https", "http"} or not url.host or url.userinfo:
            raise ValueError("Reranking requires an absolute HTTP(S) endpoint without user info")  # noqa: TRY003
        if not model.strip():
            raise ValueError("Reranking requires a model name")  # noqa: TRY003
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Reranking timeout must be finite and positive")  # noqa: TRY003
        self._client = client
        self._url = url
        self._model = model
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._timeout = timeout

    async def rerank(self, query: str, passages: list[str], *, top_k: int) -> list[tuple[int, float]]:
        if top_k <= 0:
            raise ValueError("top_k must be positive")  # noqa: TRY003
        if not passages:
            return []
        limit = min(top_k, len(passages))
        try:
            # HTTPX timeouts apply to individual I/O phases, while reranking has one deadline.
            async with asyncio.timeout(self._timeout):
                response = await self._client.post(
                    self._url,
                    json={"model": self._model, "query": query, "documents": passages, "top_n": limit},
                    headers=self._headers,
                    timeout=self._timeout,
                    follow_redirects=False,
                )
                response.raise_for_status()
                return _parse_results(response.json(), passage_count=len(passages), limit=limit)
        except (TimeoutError, httpx.TimeoutException):
            raise RerankError("timeout") from None
        except (httpx.HTTPError, ValueError, OverflowError):
            raise RerankError("upstream_error") from None


def _parse_results(payload: object, *, passage_count: int, limit: int) -> list[tuple[int, float]]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or len(results) != limit:
        raise RerankError("upstream_error")

    scores: dict[int, float] = {}
    for item in results:
        if not isinstance(item, dict):
            raise RerankError("upstream_error")
        index = item.get("index")
        score = item.get("relevance_score")
        if type(index) is not int or not 0 <= index < passage_count or index in scores:
            raise RerankError("upstream_error")
        if not isinstance(score, (int, float)) or isinstance(score, bool) or not isfinite(score):
            raise RerankError("upstream_error")
        scores[index] = float(score)
    return sorted(scores.items(), key=lambda rank: rank[1], reverse=True)
