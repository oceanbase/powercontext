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

"""Evaluation clients must count every provider attempt within max_requests."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

import evaluation.memory.topic_evidence.client as client_module
from evaluation.memory.topic_evidence.client import evaluation_model
from powercontext.builtin.inference.errors import InferenceUnavailableError
from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator


class _Input(BaseModel):
    text: str


class _Output(BaseModel):
    answer: str


def _completion(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-flash",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


@pytest.mark.parametrize("status_code", [429, 500])
def test_evaluation_client_does_not_retry_provider_failure(monkeypatch: pytest.MonkeyPatch, status_code: int) -> None:
    async def scenario() -> None:
        calls: list[httpx2.Request] = []

        async def fail(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(
                status_code,
                headers={"retry-after": "0"},
                json={"error": {"message": "provider busy", "type": "provider_error"}},
                request=request,
            )

        transport = httpx2.AsyncClient(transport=httpx2.MockTransport(fail), follow_redirects=False)
        sdk_factory = client_module.AsyncOpenAI

        def make_sdk(*, base_url: str, api_key: str, max_retries: int) -> Any:
            return sdk_factory(base_url=base_url, api_key=api_key, max_retries=max_retries, http_client=transport)

        monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
        monkeypatch.setattr(client_module, "AsyncOpenAI", make_sdk)
        try:
            generator = PydanticAIStructuredGenerator(
                model=evaluation_model("deepseek-flash"),
                instructions="Return an answer.",
                input_type=_Input,
                output_type=_Output,
                limits=InferenceLimits(timeout_seconds=5, max_requests=2),
            )
            with pytest.raises(InferenceUnavailableError):
                await generator.generate(_Input(text="hello"))
            assert len(calls) == 1
        finally:
            await transport.aclose()

    asyncio.run(scenario())


def test_evaluation_client_counts_each_provider_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        calls: list[httpx2.Request] = []
        responses = [_completion("not JSON"), _completion(json.dumps({"answer": "ok"}))]

        async def reply(request: httpx2.Request) -> httpx2.Response:
            calls.append(request)
            return httpx2.Response(200, json=responses[len(calls) - 1], request=request)

        transport = httpx2.AsyncClient(transport=httpx2.MockTransport(reply), follow_redirects=False)
        sdk_factory = client_module.AsyncOpenAI

        def make_sdk(*, base_url: str, api_key: str, max_retries: int) -> Any:
            return sdk_factory(base_url=base_url, api_key=api_key, max_retries=max_retries, http_client=transport)

        monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
        monkeypatch.setattr(client_module, "AsyncOpenAI", make_sdk)
        try:
            generator = PydanticAIStructuredGenerator(
                model=evaluation_model("deepseek-flash"),
                instructions="Return an answer.",
                input_type=_Input,
                output_type=_Output,
                limits=InferenceLimits(timeout_seconds=5, max_requests=2),
            )
            result = await generator.generate(_Input(text="hello"))
            assert result.output == _Output(answer="ok")
            assert result.usage.requests == 2
            assert len(calls) == 2
        finally:
            await transport.aclose()

    asyncio.run(scenario())
