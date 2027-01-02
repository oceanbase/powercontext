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

"""Default retrieval answers a query that is too long for the embedding model from text.

The embedding service is simulated at the HTTP transport, behind the real SDK and adapter. The rejections have the
wording that such services document or return.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic_ai import Embedder
from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
from pydantic_ai.providers.openai import OpenAIProvider

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference import InferenceBudgetExceededError, InferenceConfigurationError
from powercontext.builtin.inference.budget import EmbeddingBudget
from powercontext.builtin.inference.pydantic_ai import PydanticAIEmbeddingModel
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import BuiltinConfig, InferenceConfig, PrepareContextRequest, open_builtin_runtime
from powercontext.builtin.runtime.application import BuiltinRuntime
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.logging import JsonFormatter

_MEMORY = "alpha beta gamma memory"
_QUERY = "alpha beta gamma " * 40
_ACCEPTED_CHARACTERS = 200
_EVENT = "memory.search.embedding_fallback"
_PROFILE = EmbeddingProfile(
    profile_id="overlong-query", model="embedding-fixture", dimension=2, distance="l2", normalization="unit"
)

_TOO_LONG = {
    "openai": (
        400,
        {
            "error": {
                "message": "This model's maximum context length is 8192 tokens, however you requested 9000 tokens "
                "(9000 in your prompt; 0 for the completion). Please reduce your prompt; or completion length.",
                "type": "invalid_request_error",
            }
        },
    ),
    "openai-list": (
        400,
        {
            "error": {
                "message": "Invalid 'input[0]': maximum input length is 8192 tokens.",
                "type": "invalid_request_error",
            }
        },
    ),
    "ollama": (400, {"error": {"message": "the input length exceeds the context length", "type": "api_error"}}),
    "text-embeddings-inference": (
        413,
        {"message": "Input validation error: `inputs` must have less than 512 tokens. Given: 785", "code": 413},
    ),
    "compatible-service": (413, {"code": 20042, "message": "input must have less than 8192 tokens", "data": None}),
    "model-studio": (
        400,
        {
            "error": {
                "code": "InternalError.Algo.InvalidParameter",
                "message": "Range of input length should be [1, 8192]",
            }
        },
    ),
}


class _Service:
    """Embed short texts and reject longer ones with one provider's response."""

    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.body = body
        self.texts: list[str] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        self.texts.extend(texts)
        if self.body is not None and any(len(text) > _ACCEPTED_CHARACTERS for text in texts):
            return httpx2.Response(self.status, json=self.body)
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "embedding-fixture",
                "data": [
                    {"object": "embedding", "index": index, "embedding": [1.0, 0.0]} for index in range(len(texts))
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )


@asynccontextmanager
async def _scope(
    database: Path, service: _Service, budget: EmbeddingBudget | None = None
) -> AsyncIterator[tuple[BuiltinRuntime, str]]:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(service)) as client:
        sdk = AsyncOpenAI(api_key="synthetic", http_client=client, max_retries=0)
        embedding = PydanticAIEmbeddingModel(
            embedder=Embedder(
                OpenAIEmbeddingModel("embedding-fixture", provider=OpenAIProvider(openai_client=sdk)),
                settings={"dimensions": _PROFILE.dimension},
            ),
            profile=_PROFILE,
            budget=budget,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            inference=InferenceConfig(
                embedding_input_tokens_per_text_limit=budget.max_input_tokens_per_text if budget else None
            ),
        )
        async with open_builtin_runtime(config, embedding_model=embedding) as runtime:
            assert runtime.scopes is not None
            assert runtime.atomic_memory is not None
            created = await runtime.scopes.create(
                ScopeDraft(title="Long queries", summary="Overlong recall queries", idempotency_key="overlong")
            )
            await runtime.atomic_memory.for_scope(created.scope_id).create((
                AtomicMemoryContent(kind="fact", text=_MEMORY),
            ))
            yield runtime, created.scope_id


async def _prepare(runtime: BuiltinRuntime, scope_id: str, family: str = "memory") -> Any:
    return await runtime.context.for_scope(scope_id).prepare(
        PrepareContextRequest.model_validate({
            "query": _QUERY,
            "max_bytes": 8000,
            "assembly": {"sections": [{"family": family, "limit": 2 if family == "experience" else 8}]},
            "include_receipt": True,
        })
    )


def _assert_answered_from_text(prepared: Any, caplog: pytest.LogCaptureFixture) -> None:
    assert prepared.status == "ready"
    assert _MEMORY in (prepared.content or "")
    (search,) = [item for item in prepared.receipt.retrieval.searches if item.family == "atomic-memory"]
    assert (search.mode, search.fallback_reason) == ("fts", "inference_unavailable")
    (record,) = [item for item in caplog.records if getattr(item, "event", None) == _EVENT]
    serialized = JsonFormatter().format(record)
    assert json.loads(serialized)["failure_reason"] == "context_overflow"
    assert "alpha beta gamma" not in serialized


@pytest.mark.parametrize("provider", _TOO_LONG)
def test_recall_answers_from_text_when_the_provider_rejects_an_overlong_query(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, provider: str
) -> None:
    async def scenario() -> Any:
        async with _scope(tmp_path / "rejected.db", _Service(*_TOO_LONG[provider])) as (runtime, scope_id):
            return await _prepare(runtime, scope_id)

    _assert_answered_from_text(asyncio.run(scenario()), caplog)


def test_recall_answers_from_text_when_the_query_exceeds_the_configured_text_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = _Service()

    async def scenario() -> Any:
        budget = EmbeddingBudget(max_input_tokens_per_text=50)
        async with _scope(tmp_path / "limited.db", service, budget) as (runtime, scope_id):
            return await _prepare(runtime, scope_id)

    _assert_answered_from_text(asyncio.run(scenario()), caplog)
    assert max(map(len, service.texts)) < len(_QUERY.strip())


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("limited", [False, True], ids=["provider-limit", "configured-limit"])
def test_an_explicit_vector_search_still_reports_an_overlong_query(tmp_path: Path, mode: str, limited: bool) -> None:
    service = _Service() if limited else _Service(*_TOO_LONG["openai"])
    budget = EmbeddingBudget(max_input_tokens_per_text=50) if limited else None

    async def scenario() -> None:
        async with _scope(tmp_path / "explicit.db", service, budget) as (runtime, scope_id):
            assert runtime.atomic_memory is not None
            memories = runtime.atomic_memory.for_scope(scope_id)
            assert (await memories.search(_QUERY, mode="auto")).hits
            with pytest.raises(InferenceBudgetExceededError if limited else InferenceConfigurationError):
                await memories.search(_QUERY, mode=mode)

    asyncio.run(scenario())


@pytest.mark.parametrize("limited", [False, True], ids=["provider-limit", "configured-limit"])
def test_experience_write_indexes_both_vectors_for_overlong_input(tmp_path: Path, limited: bool) -> None:
    async def scenario() -> None:
        service = _Service() if limited else _Service(*_TOO_LONG["openai"])
        budget = EmbeddingBudget(max_input_tokens_per_text=50) if limited else None
        async with _scope(tmp_path / "documents.db", service, budget) as (runtime, scope_id):
            write = ArtifactWrite(
                content={"situation": "请求超时。" * 60, "lesson": "退避", "action": "重试", "outcome": "成功"}
            )
            created = await runtime.records.for_scope(scope_id).create_artifact("experience", write)
            if not limited:
                assert any(len(text) > _ACCEPTED_CHARACTERS for text in service.texts)
            result = await runtime.artifacts.for_scope(scope_id).search(
                "experience", {"query": "超时", "mode": "vector", "include_scores": True}
            )
            (match,) = result.matches
            assert match.artifact_ref.artifact_id == created.artifact_id
            assert set(match.channel_scores or {}) == {"trigger_vector", "resolution_vector"}

    asyncio.run(scenario())


@pytest.mark.parametrize("limited", [False, True], ids=["provider-limit", "configured-limit"])
def test_experience_overlong_query_falls_back_only_for_prepare(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, limited: bool
) -> None:
    service = _Service() if limited else _Service(*_TOO_LONG["openai-list"])
    budget = EmbeddingBudget(max_input_tokens_per_text=50) if limited else None
    situation = "alpha beta gamma rollout"

    async def scenario() -> None:
        async with _scope(tmp_path / "experience.db", service, budget) as (runtime, scope_id):
            await runtime.records.for_scope(scope_id).create_artifact(
                "experience",
                ArtifactWrite(
                    content={
                        "situation": situation,
                        "action": "Roll back",
                        "outcome": "Recovered",
                        "lesson": "Check the rollout",
                    }
                ),
            )
            prepared = await _prepare(runtime, scope_id, "experience")
            assert prepared.status == "ready" and situation in prepared.content
            (search,) = prepared.receipt.retrieval.searches
            assert (search.family, search.mode, search.fallback_reason) == (
                "experience",
                "fts",
                "inference_unavailable",
            )
            for mode in ("vector", "hybrid"):
                with pytest.raises(InferenceBudgetExceededError if limited else InferenceConfigurationError):
                    await runtime.artifacts.for_scope(scope_id).search("experience", {"query": _QUERY, "mode": mode})

    asyncio.run(scenario())
    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "experience.search.embedding_fallback"]
    serialized = JsonFormatter().format(record)
    fields = json.loads(serialized)
    assert fields["failure_reason"] == "context_overflow"
    assert fields["error_code"] == "inference_unavailable"
    assert "alpha beta gamma" not in serialized


@pytest.mark.parametrize("family", ["memory", "experience"])
def test_recall_still_reports_a_rejection_that_is_not_about_length(tmp_path: Path, family: str) -> None:
    service = _Service(400, {"error": {"message": "The model `embedding-fixture` does not exist", "code": "bad_model"}})

    async def scenario() -> None:
        async with _scope(tmp_path / "configuration.db", service) as (runtime, scope_id):
            with pytest.raises(InferenceConfigurationError):
                await _prepare(runtime, scope_id, family)

    asyncio.run(scenario())
