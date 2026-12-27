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

"""Preserve exact cache-read counts from OpenAI-compatible Chat completions."""

from collections.abc import Callable
from typing import TypeVar

from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.completion_usage import PromptTokensDetails
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIStreamedResponse
from pydantic_ai.usage import RequestUsage
from typing_extensions import override

from powercontext.builtin.inference.model_payload import known_token_count, reported_cache_read_tokens

_ChatResponse = TypeVar("_ChatResponse", ChatCompletion, ChatCompletionChunk)


def _map_chat_usage(response: _ChatResponse, map_usage: Callable[[_ChatResponse], RequestUsage]) -> RequestUsage:
    reported = response.usage
    if reported is None:
        return map_usage(response)
    fields = reported.model_dump(exclude_none=True)
    count = reported_cache_read_tokens(fields, openai_chat=True)

    # The SDK's usage mapper can discard the entire usage record on an invalid cache field.
    updates: dict[str, object] = {}
    prompt_details = reported.prompt_tokens_details
    if (
        isinstance(prompt_details, PromptTokensDetails)
        and prompt_details.cached_tokens is not None
        and known_token_count(prompt_details.cached_tokens) is None
    ):
        updates["prompt_tokens_details"] = prompt_details.model_copy(update={"cached_tokens": None})
    input_details = fields.get("input_tokens_details")
    if (
        isinstance(input_details, dict)
        and "cached_tokens" in input_details
        and known_token_count(input_details["cached_tokens"]) is None
    ):
        updates["input_tokens_details"] = {key: value for key, value in input_details.items() if key != "cached_tokens"}
    for key in ("prompt_cache_hit_tokens", "cache_read_input_tokens"):
        if key in fields and known_token_count(fields[key]) is None:
            updates[key] = None
    if updates:
        response = response.model_copy(update={"usage": reported.model_copy(update=updates)})

    usage = map_usage(response)
    if count is not None:
        usage.cache_read_tokens = count
        if count == 0:
            # Pydantic AI initializes its sum to zero. Keep a reported zero in its details too.
            usage.details["cache_read_tokens"] = 0
    return usage


class _ChatStreamedResponse(OpenAIStreamedResponse):
    @override
    def _map_usage(self, response: ChatCompletionChunk) -> RequestUsage:
        return _map_chat_usage(response, super()._map_usage)

    @override
    def _add_usage(self, usage: RequestUsage, *, reported: bool, cumulative: bool = False) -> None:
        # Chat usage snapshots describe the whole request, including when only the last chunk reports usage.
        if reported:
            super()._add_usage(usage, reported=True, cumulative=True)


class OpenAIChatUsageModel(OpenAIChatModel):
    @property
    @override
    def _streamed_response_cls(self) -> type[OpenAIStreamedResponse]:
        return _ChatStreamedResponse

    @override
    def _map_usage(self, response: ChatCompletion) -> RequestUsage:
        return _map_chat_usage(response, super()._map_usage)
