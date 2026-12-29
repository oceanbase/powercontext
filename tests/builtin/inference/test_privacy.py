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
import gc
import json
import tracemalloc
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any, Literal

import httpx2
import pytest
from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from pydantic import AnyHttpUrl, BaseModel, SecretStr, ValidationError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from powercontext.builtin.inference.carrier_checks import inspect_sse
from powercontext.builtin.inference.errors import InferencePrivacyError, InvalidInferenceOutputError, find_privacy_error
from powercontext.builtin.inference.models import ConversationTurn, InferenceUsage
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyPolicy, UpstreamProfile
from powercontext.builtin.inference.protected_transport import ProtectedAsyncTransport
from powercontext.builtin.inference.pydantic_ai import (
    InferenceLimits,
    PydanticAIConversationGenerator,
    PydanticAIStructuredGenerator,
)
from powercontext.builtin.runtime.composition import _open_pydantic_ai_model

SECRET = "synthetic-forbidden-secret"  # noqa: S105 - synthetic forbidden-value fixture
ENDPOINT = "https://example.invalid/v1/chat/completions"


def config(endpoint: str = ENDPOINT, **profile_values: Any) -> InferenceProtectionConfig:
    profile_values = {
        "protocol": "openai-chat",
        "context_window_tokens": 100000,
        "max_output_tokens": 256,
        "validated_utf8_token_bound": True,
        **profile_values,
    }
    return InferenceProtectionConfig(
        mode="enforcing",
        forbidden_values=(SecretStr(SECRET),),
        targets={"test": UpstreamProfile(endpoint=endpoint, model="test-model", **profile_values)},
    )


def body(content: Any, **extra: Any) -> bytes:
    extra = {"max_tokens": 10, **extra}
    return json.dumps({"model": "test-model", "messages": [{"role": "user", "content": content}], **extra}).encode()


def test_completed_checks_release_large_json_strings() -> None:
    policy = PrivacyPolicy(config(context_window_tokens=2_000_000))
    payload = body("x" * (256 * 1024))
    gc.collect()
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(16):
            assert policy.inspect_json(payload, phase="before_send", target_profile="test").decision == "allow"
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        if not tracing:
            tracemalloc.stop()

    # Completed checks should not keep a batch of decoded strings alive until the next cyclic collection.
    assert retained < 2 * len(payload)


@pytest.mark.parametrize(
    "content",
    [
        SECRET,
        [{"type": "text", "text": "synthetic-forbidden-"}, {"type": "text", "text": "secret"}],
        '{"argument":"synthetic-forbidden-\\u0073ecret"}',
    ],
)
def test_rule_checks_decoded_nested_and_adjacent_text(content: Any) -> None:
    result = PrivacyPolicy(config()).inspect_json(body(content), phase="before_send", target_profile="test")
    assert result.decision == "block"
    assert result.reason_codes == ("forbidden_content",)
    assert SECRET not in result.model_dump_json()


@pytest.mark.parametrize("forbidden", ["sensitive\nvalue", 'sensitive"value'])
@pytest.mark.parametrize("phase", ["before_send", "before_release"])
def test_nested_json_arrays_do_not_hide_escaped_forbidden_scalars(forbidden: str, phase) -> None:
    policy = PrivacyPolicy(config().model_copy(update={"forbidden_values": (SecretStr(forbidden),)}))
    nested = json.dumps([{"argument": json.dumps([forbidden])}])
    raw = body(nested) if phase == "before_send" else response(nested)
    assert forbidden not in raw.decode()
    result = policy.inspect_json(raw, phase=phase, target_profile="test")
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.parametrize("root", ["[]", '[{"value":"safe"}]'])
def test_support_for_nested_arrays_does_not_admit_array_root_protocol_requests(root: str) -> None:
    result = PrivacyPolicy(config()).inspect_json(root.encode(), phase="before_send", target_profile="test")
    assert result.decision == "withhold"
    assert result.reason_codes == ("json_invalid_or_too_deep",)


@pytest.mark.parametrize("nested", ['[{"value":"safe","value":"other"}]', '{"items":[{"x":1,"x":2}]}'])
def test_nested_array_duplicate_keys_are_withheld(nested: str) -> None:
    result = PrivacyPolicy(config()).inspect_json(body(nested), phase="before_send", target_profile="test")
    assert result.decision == "withhold" and result.reason_codes == ("json_duplicate_key",)


def test_json_looking_prose_is_preserved_but_nested_json_over_profile_depth_is_withheld() -> None:
    policy = PrivacyPolicy(config().model_copy(update={"max_json_depth": 8}))
    ordinary = policy.inspect_json(
        body("[pytest failed; no JSON document follows"), phase="before_send", target_profile="test"
    )
    assert ordinary.decision == "allow"
    nested = "[" * 10 + '"safe"' + "]" * 10
    result = policy.inspect_json(body(nested), phase="before_send", target_profile="test")
    assert result.decision == "withhold" and result.reason_codes == ("json_invalid_or_too_deep",)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"test-model","messages":[],"hidden":"synthetic-forbidden-secret","hidden":"clean"}',
        b'{"model":"test-model","messages":[{"role":"user","content":"synthetic-forbidden-\\u0073ecret"}]}',
    ],
)
def test_rule_scans_values_before_duplicate_key_normalization(raw: bytes) -> None:
    assert PrivacyPolicy(config()).inspect_json(raw, phase="before_send", target_profile="test").decision == "block"


def test_numeric_spelling_is_not_lost_before_inspection() -> None:
    policy = PrivacyPolicy(config().model_copy(update={"forbidden_values": (SecretStr("1.2300e+20"),)}))
    result = policy.inspect_json(
        b'{"model":"test-model","messages":[],"temperature":1.2300e+20}',
        phase="before_send",
        target_profile="test",
    )
    assert result.decision == "block"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b'{"model":"test-model","model":"test-model"}', "json_duplicate_key"),
        (b'{"model":"test-model",', "json_invalid_or_too_deep"),
        (b'{"model":"test-model","temperature":1e8192}', "json_invalid_or_too_deep"),
        (b'{"model":"test-model","\\ud800":"invalid key"}', "json_invalid_or_too_deep"),
        (body([{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]), "content_unsupported"),
        (body("clean", previous_response_id="opaque-state"), "content_field_unsupported"),
        (body("clean", stream=True), "streaming_unsupported"),
        (body("clean", n=2), "multiple_choices_unsupported"),
    ],
)
def test_unverified_carriers_and_hidden_state_are_withheld(raw: bytes, reason: str) -> None:
    result = PrivacyPolicy(config()).inspect_json(raw, phase="before_send", target_profile="test")
    assert result.decision == "withhold"
    assert result.reason_codes == (reason,)
    assert result.coverage.complete is False


@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses", "anthropic-messages"])
@pytest.mark.parametrize("schema_location", ["tool", "output"])
def test_text_schemas_can_define_opaque_carrier_property_names(protocol, schema_location) -> None:
    schema = {
        "type": "object",
        "properties": {
            name: {"type": "string"}
            for name in ("file_id", "image", "audio", "id", "source", "url", "data", "document")
        },
    }
    request = {"model": "test-model", "max_tokens": 10, "messages": [{"role": "user", "content": "clean"}]}
    if protocol == "openai-chat":
        request.update(
            {"tools": [{"type": "function", "function": {"name": "describe_file", "parameters": schema}}]}
            if schema_location == "tool"
            else {"response_format": {"type": "json_schema", "json_schema": {"name": "file", "schema": schema}}}
        )
    elif protocol == "openai-responses":
        request = {"model": "test-model", "max_output_tokens": 10, "input": "clean", "store": False}
        request.update(
            {"tools": [{"type": "function", "name": "describe_file", "parameters": schema}]}
            if schema_location == "tool"
            else {"text": {"format": {"type": "json_schema", "name": "file", "schema": schema}}}
        )
    else:
        request.update(
            {"tools": [{"name": "describe_file", "input_schema": schema}]}
            if schema_location == "tool"
            else {"output_config": {"format": {"type": "json_schema", "schema": schema}}}
        )
    protection = config()
    protection = protection.model_copy(
        update={"targets": {"test": protection.targets["test"].model_copy(update={"protocol": protocol})}}
    )
    policy = PrivacyPolicy(protection)
    admitted = policy.inspect_json(json.dumps(request).encode(), phase="before_send", target_profile="test")
    assert admitted.decision == "allow" and admitted.coverage.complete

    schema["description"] = SECRET
    rejected = policy.inspect_json(json.dumps(request).encode(), phase="before_send", target_profile="test")
    assert rejected.decision == "block" and rejected.reason_codes == ("forbidden_content",)


def test_anthropic_tool_input_property_names_are_text_data_but_result_images_are_opaque() -> None:
    protection = config()
    protection = protection.model_copy(
        update={"targets": {"test": protection.targets["test"].model_copy(update={"protocol": "anthropic-messages"})}}
    )
    policy = PrivacyPolicy(protection)
    request: dict[str, Any] = {
        "model": "test-model",
        "max_tokens": 10,
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call",
                        "name": "describe_file",
                        "input": {
                            "file_id": "local-name",
                            "id": "user-data-id",
                            "type": "document",
                            "source": {"type": "url", "url": "https://example.invalid/manual.pdf"},
                        },
                    }
                ],
            },
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "clean"}]},
        ],
    }
    admitted = policy.inspect_json(json.dumps(request).encode(), phase="before_send", target_profile="test")
    assert admitted.decision == "allow" and admitted.coverage.complete
    request["messages"] = [
        request["messages"][0],
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
                    ],
                }
            ],
        },
    ]
    rejected = policy.inspect_json(json.dumps(request).encode(), phase="before_send", target_profile="test")
    assert rejected.decision == "withhold" and rejected.reason_codes == ("content_unsupported",)


def test_destination_and_output_window_are_independent_of_secrets() -> None:
    policy = PrivacyPolicy(config(context_window_tokens=100, max_output_tokens=10, validated_utf8_token_bound=True))
    result = policy.inspect_json(body("clean", max_tokens=10), phase="before_send", target_profile="test")
    assert result.reason_codes == ("context_window_exceeded",)
    changed = policy.inspect_json(
        body("clean"), phase="before_send", target_profile="test", endpoint=ENDPOINT + "/other"
    )
    assert changed.reason_codes == ("target_mismatch",)
    unverified = PrivacyPolicy(config(context_window_tokens=10000, validated_utf8_token_bound=False))
    assert unverified.inspect_json(body("clean"), phase="before_send", target_profile="test").reason_codes == (
        "token_bound_unverified",
    )


def sse(content: tuple[str, ...], *, field: str = "content", complete: bool = True) -> bytes:
    events: list[dict[str, Any]] = [
        {
            "id": "test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test-model",
            "choices": [{"index": 0, "delta": {field: piece}, "finish_reason": None}],
        }
        for piece in content
    ]
    if complete:
        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    return (
        "".join(f"data: {json.dumps(event)}\n\n" for event in events) + ("data: [DONE]\n\n" if complete else "")
    ).encode()


@pytest.mark.parametrize("field", ["content", "reasoning_content", "reasoning"])
def test_strict_sse_scans_content_split_across_provider_events(field: str) -> None:
    policy = PrivacyPolicy(config(allow_streaming=True))
    assert inspect_sse(policy, sse(("synthetic-forbidden-", "secret"), field=field), "test").decision == "block"
    assert inspect_sse(policy, sse(("clean",), field=field), "test").decision == "allow"
    assert inspect_sse(policy, sse(("clean",), field=field, complete=False), "test").decision == "withhold"


class _Server(ThreadingHTTPServer):
    def __init__(self, responses: list[tuple[int, str, bytes]]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.responses = responses
        self.requests: list[bytes] = []


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self) -> None:
        self.server.requests.append(self.rfile.read(int(self.headers["Content-Length"])))
        status, content_type, content = self.server.responses[
            min(len(self.server.requests) - 1, len(self.server.responses) - 1)
        ]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


@contextmanager
def server(responses: list[tuple[int, str, bytes]]) -> Iterator[tuple[_Server, str]]:
    instance = _Server(responses)
    thread = Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield instance, f"http://127.0.0.1:{instance.server_port}/v1/chat/completions"
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join()


def response(content: str = '{"value":"ok"}') -> bytes:
    return json.dumps({
        "id": "test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 7,
            "total_tokens": 19,
            "prompt_tokens_details": {"cached_tokens": 8},
        },
    }).encode()


def test_native_responses_sdk_requires_non_storing_expanded_input_before_real_send() -> None:
    async def run(endpoint: str) -> None:
        endpoint = endpoint.replace("/chat/completions", "/responses")
        protection = config(endpoint)
        protection = protection.model_copy(
            update={"targets": {"test": protection.targets["test"].model_copy(update={"protocol": "openai-responses"})}}
        )
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(protection)) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/responses"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            cases: tuple[tuple[dict[str, Any], str], ...] = (
                ({"input": "clean"}, "provider_state_unsupported"),
                (
                    {"input": [{"type": "item_reference", "id": "msg_prior_private"}], "store": False},
                    "content_unsupported",
                ),
                ({"input": [{"id": "msg_prior_private"}], "store": False}, "content_unsupported"),
                ({"input": [{"id": "msg_prior_private", "type": None}], "store": False}, "content_unsupported"),
            )
            for extra, reason in cases:
                with pytest.raises(InferencePrivacyError) as caught:
                    await sdk.responses.create(model="test-model", max_output_tokens=10, **extra)
                refusal = find_privacy_error(caught.value)
                assert refusal is not None and refusal.phase == "before_send"
                assert refusal.reason_codes == (reason,)
            result = await sdk.responses.create(model="test-model", input="clean", store=False, max_output_tokens=10)
            assert result.status == "completed"

    payload = json.dumps({"id": "resp_test", "model": "test-model", "status": "completed", "output": []}).encode()
    with server([(200, "application/json", payload)]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1
        assert json.loads(upstream.requests[0])["store"] is False


def test_native_anthropic_sdk_withholds_opaque_documents_before_real_send() -> None:
    async def run(endpoint: str) -> None:
        endpoint = endpoint.replace("/chat/completions", "/messages")
        protection = config(endpoint)
        protection = protection.model_copy(
            update={
                "targets": {"test": protection.targets["test"].model_copy(update={"protocol": "anthropic-messages"})}
            }
        )
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(protection)) as http,
            AsyncAnthropic(
                base_url=endpoint.removesuffix("/v1/messages"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            sources = [
                {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"},
                {"type": "url", "url": "https://example.invalid/private.pdf"},
                {"type": "file", "file_id": "file_private"},
                {
                    "type": "content",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
                    ],
                },
            ]
            for source in sources:
                request: dict[str, Any] = {
                    "model": "test-model",
                    "max_tokens": 10,
                    "messages": [{"role": "user", "content": [{"type": "document", "source": source}]}],
                }
                with pytest.raises(AnthropicConnectionError) as caught:
                    await sdk.messages.create(**request)
                refusal = find_privacy_error(caught.value)
                assert refusal is not None and refusal.phase == "before_send"
                assert refusal.reason_codes == ("content_unsupported",)
            accepted = await sdk.messages.create(
                model="test-model", max_tokens=10, messages=[{"role": "user", "content": "clean"}]
            )
            assert accepted.stop_reason == "end_turn"

    payload = json.dumps({
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": [{"type": "text", "text": "safe"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }).encode()
    with server([(200, "application/json", payload)]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1
        assert json.loads(upstream.requests[0])["messages"] == [{"role": "user", "content": "clean"}]


class Value(BaseModel):
    value: str


async def generate(
    endpoint: str,
    *,
    instructions: str = "Return a value.",
    requests: int = 2,
    configuration: InferenceProtectionConfig | None = None,
    model_settings: Any = None,
    usages: list[InferenceUsage] | None = None,
) -> Value:
    async with (
        httpx2.AsyncClient(transport=ProtectedAsyncTransport(configuration or config(endpoint))) as http,
        AsyncOpenAI(
            base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
        ) as sdk,
    ):
        model = OpenAIChatModel("test-model", provider=OpenAIProvider(openai_client=sdk))
        generator = PydanticAIStructuredGenerator(
            model=model,
            instructions=instructions,
            input_type=Value,
            output_type=Value,
            limits=InferenceLimits(max_requests=requests),
            model_settings={"max_tokens": 256, **(model_settings or {})},
        )
        result = await generator.generate(Value(value="clean"))
        if usages is not None:
            usages.append(result.usage)
        return result.output


def test_final_sdk_rendered_instructions_are_blocked_before_real_http_send() -> None:
    with server([(200, "application/json", response())]) as (upstream, endpoint):
        with pytest.raises(InferencePrivacyError) as caught:
            asyncio.run(generate(endpoint, instructions=f"Return {SECRET}."))
        assert caught.value.phase == "before_send"
        assert upstream.requests == []


@pytest.mark.parametrize("status", [200, 429, 500])
def test_raw_response_and_error_are_blocked_before_sdk_or_host_can_receive_them(status: int) -> None:
    payload = (
        response(f'{{"value":"{SECRET}"}}') if status == 200 else json.dumps({"error": {"message": SECRET}}).encode()
    )
    with server([(status, "application/json", payload)]) as (upstream, endpoint):
        with pytest.raises(InferencePrivacyError) as caught:
            asyncio.run(generate(endpoint))
        assert caught.value.phase == "before_release"
        assert len(upstream.requests) == 1
        assert SECRET not in str(caught.value)
        assert caught.value.usage is not None
        assert caught.value.usage.input_tokens == (12 if status == 200 else None)
        assert caught.value.usage.cache_read_tokens == (8 if status == 200 else None)


def test_each_schema_retry_is_checked_at_final_provider_boundary() -> None:
    responses = [(200, "application/json", response("not valid JSON")), (200, "application/json", response())]
    with server(responses) as (upstream, endpoint):
        assert asyncio.run(generate(endpoint)).value == "ok"
        assert len(upstream.requests) == 2
        second = json.loads(upstream.requests[1])
        assert len(second["messages"]) > len(json.loads(upstream.requests[0])["messages"])


def test_shadow_reports_input_rejection_without_blocking_real_request() -> None:
    async def run(endpoint: str) -> None:
        observed = []
        shadow = config(endpoint).model_copy(update={"mode": "shadow"})
        async with httpx2.AsyncClient(transport=ProtectedAsyncTransport(shadow, observer=observed.append)) as client:
            received = await client.post(endpoint, content=body(SECRET), headers={"content-type": "application/json"})
        assert received.status_code == 200
        assert observed[0].decision == "block"

    with server([(200, "application/json", response())]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1


def test_strict_response_buffer_limit_releases_no_raw_content() -> None:
    async def run(endpoint: str) -> None:
        bounded = config(endpoint).model_copy(update={"max_response_bytes": 256})
        async with httpx2.AsyncClient(transport=ProtectedAsyncTransport(bounded)) as client:
            with pytest.raises(InferencePrivacyError, match="before_release") as caught:
                await client.post(endpoint, content=body("clean"), headers={"content-type": "application/json"})
            assert caught.value.reason_codes == ("payload_too_large",)

    with server([(200, "application/json", response("a" * 1000))]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1


def test_native_cache_settings_are_checked_after_render_without_reordering_messages() -> None:
    with server([(200, "application/json", response())]) as (upstream, endpoint):
        asyncio.run(generate(endpoint))
        approved = config(endpoint, allowed_cache_retention=("in_memory",))
        settings = {"openai_prompt_cache_key": "partition-key", "openai_prompt_cache_retention": "in_memory"}
        asyncio.run(generate(endpoint, configuration=approved, model_settings=settings))
        original, cached = (json.loads(value) for value in upstream.requests)
        assert original["messages"] == cached["messages"]
        assert cached["prompt_cache_key"] == "partition-key"
        assert cached["prompt_cache_retention"] == "in_memory"
        with pytest.raises(InferencePrivacyError) as caught:
            asyncio.run(generate(endpoint, model_settings=settings))
        assert caught.value.reason_codes == ("cache_retention_unapproved",)
        assert len(upstream.requests) == 2


def test_unconfigured_or_unverified_generation_budget_cannot_claim_complete_admission() -> None:
    cases: tuple[tuple[dict[str, Any], str], ...] = (
        ({"context_window_tokens": None}, "budget_unconfigured"),
        ({"max_output_tokens": None}, "budget_unconfigured"),
        ({"validated_utf8_token_bound": False}, "token_bound_unverified"),
    )
    for values, reason in cases:
        decision = PrivacyPolicy(config(**values)).inspect_json(
            body("clean"), phase="before_send", target_profile="test"
        )
        assert decision.decision == "withhold"
        assert decision.reason_codes == (reason,)
        assert decision.coverage.complete is False


def test_blocked_schema_retry_preserves_usage_of_the_prior_attempt() -> None:
    responses = [
        (200, "application/json", response("not valid JSON")),
        (200, "application/json", response(f'{{"value":"{SECRET}"}}')),
    ]
    with server(responses) as (upstream, endpoint):
        with pytest.raises(InferencePrivacyError) as caught:
            asyncio.run(generate(endpoint))
        assert len(upstream.requests) == 2
        assert caught.value.usage is not None
        assert caught.value.usage.requests == 2
        assert caught.value.usage.input_tokens == 24
        assert caught.value.usage.output_tokens == 14


def test_numeric_canonical_value_is_scanned_alongside_original_lexical_value() -> None:
    policy = PrivacyPolicy(config().model_copy(update={"forbidden_values": (SecretStr("123"),)}))
    result = policy.inspect_json(body("clean", temperature=1.23e2), phase="before_send", target_profile="test")
    assert result.decision == "block"
    lexical = body("clean").replace(b'"max_tokens": 10', b'"max_tokens": 1.23e2')
    assert policy.inspect_json(lexical, phase="before_send", target_profile="test").decision == "block"


@pytest.mark.parametrize("field", ["content", "reasoning_content", "reasoning"])
@pytest.mark.parametrize(
    "fragments",
    [("synthetic-forbidden-", "secret"), ('{"value":"synthetic-forbidden-', '\\u0073ecret"}')],
)
def test_sse_strict_transport_releases_no_content_before_joined_inspection(
    field: str, fragments: tuple[str, ...]
) -> None:
    safe_payload = sse(("safe ", "text"), field=field)

    async def run(endpoint: str) -> None:
        released: list[bytes] = []
        async with httpx2.AsyncClient(
            transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))
        ) as client:
            with pytest.raises(InferencePrivacyError) as caught:
                async with client.stream(
                    "POST", endpoint, content=body("clean", stream=True), headers={"content-type": "application/json"}
                ) as result:
                    released.extend([piece async for piece in result.aiter_bytes()])
            assert caught.value.phase == "before_release"
            assert caught.value.reason_codes == ("forbidden_content",)
            assert released == []
            async with client.stream(
                "POST", endpoint, content=body("clean", stream=True), headers={"content-type": "application/json"}
            ) as result:
                assert await result.aread() == safe_payload

    with server([
        (200, "text/event-stream", sse(fragments, field=field)),
        (200, "text/event-stream", safe_payload),
    ]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 2


def test_embedding_transport_preserves_inputs_and_blocks_before_real_send() -> None:
    from pydantic_ai import Embedder
    from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel

    from powercontext.builtin.artifacts.memory.models import EmbeddingProfile
    from powercontext.builtin.inference.pydantic_ai import PydanticAIEmbeddingModel

    async def run(endpoint: str) -> None:
        configuration = InferenceProtectionConfig(
            mode="enforcing",
            forbidden_values=(SecretStr(SECRET),),
            targets={"embed": UpstreamProfile(endpoint=endpoint, model="test-model", protocol="openai-embeddings")},
        )
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(configuration)) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/embeddings"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            model = PydanticAIEmbeddingModel(
                embedder=Embedder(OpenAIEmbeddingModel("test-model", provider=OpenAIProvider(openai_client=sdk))),
                profile=EmbeddingProfile(
                    profile_id="test", model="test-model", dimension=3, distance="l2", normalization="none"
                ),
            )
            with pytest.raises(InferencePrivacyError) as caught:
                await model.embed((SECRET,))
            assert caught.value.phase == "before_send"
            result = await model.embed_query(("first", "second"))
            assert result.vectors == ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))

    payload = json.dumps({
        "object": "list",
        "model": "test-model",
        "usage": {"prompt_tokens": 4, "total_tokens": 4},
        "data": [
            {"object": "embedding", "index": 0, "embedding": [1, 0, 0]},
            {"object": "embedding", "index": 1, "embedding": [0, 1, 0]},
        ],
    }).encode()
    with server([(200, "application/json", payload)]) as (upstream, endpoint):
        asyncio.run(run(endpoint.replace("/chat/completions", "/embeddings")))
        assert len(upstream.requests) == 1
        assert json.loads(upstream.requests[0])["input"] == ["first", "second"]


@pytest.mark.parametrize(
    ("cache_fields", "cached_tokens"),
    [
        ({}, None),
        ({"prompt_tokens_details": {"cached_tokens": 0}}, 0),
        ({"prompt_tokens_details": {"cached_tokens": 8}}, 8),
        ({"prompt_cache_hit_tokens": 8}, 8),
        ({"prompt_cache_hit_tokens": 0}, 0),
        ({"prompt_cache_hit_tokens": -1}, None),
        ({"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 8}, 0),
        ({"prompt_tokens_details": {"cached_tokens": None}, "prompt_cache_hit_tokens": 8}, 8),
        (
            {"prompt_tokens_details": {}, "input_tokens_details": {"cached_tokens": 5}, "prompt_cache_hit_tokens": 8},
            5,
        ),
    ],
)
def test_successful_generation_records_reported_cache_usage(
    cache_fields: dict[str, Any], cached_tokens: int | None
) -> None:
    payload = json.loads(response())
    payload["usage"].pop("prompt_tokens_details")
    payload["usage"].update(cache_fields)
    usages: list[InferenceUsage] = []
    with server([(200, "application/json", json.dumps(payload).encode())]) as (_upstream, endpoint):
        assert asyncio.run(generate(endpoint, usages=usages)).value == "ok"
    assert usages[0].cache_read_tokens == cached_tokens
    assert usages[0].target_model == "test-model"
    assert usages[0].input_tokens == 12


def _chat_fixture(
    completion: dict[str, Any], *, stream: bool, first_usage: dict[str, Any] | None = None
) -> tuple[int, str, bytes]:
    if not stream:
        return 200, "application/json", json.dumps(completion).encode()
    chunk = {key: completion[key] for key in ("id", "created", "model")}
    chunk["object"] = "chat.completion.chunk"
    events = [
        {**chunk, "choices": [{"index": 0, "delta": completion["choices"][0]["message"]}], "usage": first_usage},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**chunk, "choices": [], "usage": completion["usage"]},
    ]
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()
    return 200, "text/event-stream", payload


async def _generate_direct_chat(
    endpoint: str | None,
    *,
    model_name: str = "openai-chat:test-model",
    streaming: Literal["disabled", "auto"] = "disabled",
    protection: InferenceProtectionConfig | None = None,
) -> InferenceUsage:
    return await _generate_with_provider(
        None if endpoint is None else endpoint.removesuffix("/chat/completions"),
        model_name=model_name,
        streaming=streaming,
        protection=protection,
    )


async def _generate_with_provider(
    base_url: str | None,
    *,
    model_name: str,
    streaming: Literal["disabled", "auto"] = "disabled",
    protection: InferenceProtectionConfig | None = None,
    conversation: bool = False,
) -> InferenceUsage:
    def check(text: str) -> Value:
        try:
            return Value.model_validate_json(text)
        except ValidationError as error:
            raise InvalidInferenceOutputError("generate", "Return a value field.") from error

    async with AsyncExitStack() as resources:
        _, model = await _open_pydantic_ai_model(
            model_name,
            base_url=None if base_url is None else AnyHttpUrl(base_url),
            headers={},
            resources=resources,
            instrumentation=None,
            streaming=streaming,
            protection=protection,
        )
        if conversation:
            reply = await PydanticAIConversationGenerator(model=model).generate(
                ConversationTurn(instructions="Return a value.", message="clean", check=check)
            )
            assert reply.output.output.value == "ok"
            return reply.usage
        generator = PydanticAIStructuredGenerator(
            model=model, instructions="Return a value.", input_type=Value, output_type=Value
        )
        result = await generator.generate(Value(value="clean"))
    assert result.output.value == "ok"
    return result.usage


@pytest.mark.parametrize("mode", [None, "shadow", "advisory"])
@pytest.mark.parametrize("streaming", ["disabled", "auto"])
@pytest.mark.parametrize(
    ("cache_fields", "cached_tokens"),
    [
        ({}, None),
        ({"prompt_cache_hit_tokens": 8}, 8),
        ({"prompt_cache_hit_tokens": 0}, 0),
        ({"prompt_cache_hit_tokens": -1}, None),
        ({"prompt_tokens_details": {"cached_tokens": -1}}, None),
        ({"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 8}, 0),
        ({"input_tokens_details": {"cached_tokens": 5}, "prompt_cache_hit_tokens": 8}, 5),
    ],
)
def test_direct_chat_generation_preserves_reported_cache_usage(
    mode: Literal["shadow", "advisory"] | None,
    streaming: Literal["disabled", "auto"],
    cache_fields: dict[str, Any],
    cached_tokens: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    completion = json.loads(response())
    completion["usage"].pop("prompt_tokens_details")
    completion["usage"].update(cache_fields)
    with server([_chat_fixture(completion, stream=streaming == "auto")]) as (_, endpoint):
        protection = config(endpoint).model_copy(update={"mode": mode}) if mode is not None else None
        usage = asyncio.run(_generate_direct_chat(endpoint, streaming=streaming, protection=protection))
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (
        1,
        12,
        7,
        cached_tokens,
    )


@pytest.mark.parametrize("cached_tokens", [0, 2688])
def test_native_deepseek_chat_reports_cache_usage(cached_tokens: int, monkeypatch: pytest.MonkeyPatch) -> None:
    completion = json.loads(response())
    completion["model"] = "deepseek-chat"
    completion["usage"] = {
        "prompt_tokens": 3219,
        "completion_tokens": 126,
        "total_tokens": 3345,
        "prompt_cache_hit_tokens": cached_tokens,
        "prompt_cache_miss_tokens": 3219 - cached_tokens,
    }

    async def send(_client: httpx2.AsyncClient, request: httpx2.Request, **_kwargs: Any) -> httpx2.Response:
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        return httpx2.Response(200, json=completion, request=request)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    usage = asyncio.run(_generate_direct_chat(None, model_name="deepseek:deepseek-chat"))
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (
        1,
        3219,
        126,
        cached_tokens,
    )


@pytest.mark.parametrize("last_count", [2688, 3000, 0, None])
def test_chat_stream_uses_the_last_reported_usage_snapshot(
    last_count: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    completion = json.loads(response())
    completion["usage"].pop("prompt_tokens_details")
    first_usage = {**completion["usage"], "prompt_cache_hit_tokens": 2688}
    completion["usage"].update(prompt_tokens=3219, total_tokens=3226)
    if last_count is not None:
        completion["usage"]["prompt_cache_hit_tokens"] = last_count
    fixture = _chat_fixture(completion, stream=True, first_usage=first_usage)
    with server([fixture]) as (_, endpoint):
        usage = asyncio.run(_generate_direct_chat(endpoint, streaming="auto"))
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (
        1,
        3219,
        7,
        last_count,
    )


@pytest.mark.parametrize("streaming", ["disabled", "auto"])
@pytest.mark.parametrize(
    ("counts", "total"), [((0, None), None), ((8, None), None), ((None, 8), None), ((5, 8), 13), ((0, 0), 0)]
)
def test_chat_retries_require_cache_usage_from_every_response(
    streaming: Literal["disabled", "auto"],
    counts: tuple[int | None, int | None],
    total: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    fixtures = []
    for content, count in zip(("{}", '{"value":"ok"}'), counts, strict=True):
        completion = json.loads(response(content))
        completion["usage"].pop("prompt_tokens_details")
        if count is not None:
            completion["usage"]["prompt_cache_hit_tokens"] = count
        fixtures.append(_chat_fixture(completion, stream=streaming == "auto"))
    with server(fixtures) as (upstream, endpoint):
        usage = asyncio.run(_generate_direct_chat(endpoint, streaming=streaming))
        assert len(upstream.requests) == 2
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (2, 24, 14, total)


@pytest.mark.parametrize("provider", ["openai-responses", "anthropic"])
@pytest.mark.parametrize("conversation", [False, True], ids=["structured", "conversation"])
@pytest.mark.parametrize("counts", [(0, 8), (8, 0)])
@pytest.mark.parametrize("mode", [None, "shadow", "advisory"])
def test_non_chat_retries_preserve_reported_cache_usage(
    provider: Literal["openai-responses", "anthropic"],
    conversation: bool,
    counts: tuple[int, int],
    mode: Literal["shadow", "advisory"] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    fixtures = []
    for attempt, count in enumerate(counts):
        content = "{}" if attempt == 0 else '{"value":"ok"}'
        if provider == "openai-responses":
            payload = {
                "id": f"resp_{attempt}",
                "model": "test-model",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": f"msg_{attempt}",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": content, "annotations": []}],
                    }
                ],
                "usage": {
                    "input_tokens": 12,
                    "input_tokens_details": {"cached_tokens": count},
                    "output_tokens": 7,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 19,
                },
            }
        else:
            payload = {
                "id": f"msg_{attempt}",
                "model": "test-model",
                "type": "message",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": content}],
                "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": count},
            }
        fixtures.append((200, "application/json", json.dumps(payload).encode()))

    with server(fixtures) as (upstream, endpoint):
        origin = endpoint.removesuffix("/v1/chat/completions")
        base_url = f"{origin}/v1" if provider == "openai-responses" else origin
        protection = None
        if mode is not None:
            target = f"{origin}/v1/responses" if provider == "openai-responses" else f"{origin}/v1/messages"
            protocol = "openai-responses" if provider == "openai-responses" else "anthropic-messages"
            protection = config(target, protocol=protocol).model_copy(update={"mode": mode})
        usage = asyncio.run(
            _generate_with_provider(
                base_url, model_name=f"{provider}:test-model", conversation=conversation, protection=protection
            )
        )
        assert len(upstream.requests) == 2
    assert (usage.requests, usage.cache_read_tokens) == (2, 8)


@pytest.mark.parametrize("arguments", ['{"amount":', '{"amount":1,"amount":2}', "[]"])
def test_incomplete_or_ambiguous_tool_arguments_are_withheld_before_release(arguments: str) -> None:
    payload = json.loads(response())
    payload["choices"][0] = {
        "index": 0,
        "message": {
            "role": "assistant",
            "tool_calls": [{"id": "call", "type": "function", "function": {"name": "pay", "arguments": arguments}}],
        },
        "finish_reason": "tool_calls",
    }
    decision = PrivacyPolicy(config()).inspect_json(
        json.dumps(payload).encode(), phase="before_release", target_profile="test"
    )
    assert decision.decision == "withhold"
    assert decision.coverage.complete is False


def test_sse_rejects_incomplete_tools_extra_choices_and_data_after_finish() -> None:
    policy = PrivacyPolicy(config(allow_streaming=True))
    choices = [
        {"index": 0, "delta": {}, "finish_reason": "stop"},
        {"index": 1, "delta": {"content": "unfinished"}, "finish_reason": None},
    ]
    payload = f"data: {json.dumps({'choices': choices})}\n\ndata: [DONE]\n\n".encode()
    assert inspect_sse(policy, payload, "test").reason_codes == ("multiple_choices_unsupported",)
    payload = sse(("clean",)).replace(
        b"data: [DONE]", b'data: {"choices":[{"index":0,"delta":{"content":"more"}}]}\n\ndata: [DONE]'
    )
    assert inspect_sse(policy, payload, "test").reason_codes == ("sse_data_after_finish",)
    events = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"amount":'}}]},
                    "finish_reason": None,
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()
    assert inspect_sse(policy, payload, "test").reason_codes == ("tool_arguments_incomplete",)


def test_unbounded_request_stream_stops_before_send_at_the_byte_budget() -> None:
    reads = 0
    sent = False

    async def chunks():
        nonlocal reads
        while True:
            reads += 1
            yield b"x" * 128

    async def upstream(_request: httpx2.Request) -> httpx2.Response:
        nonlocal sent
        sent = True
        return httpx2.Response(200, json={})

    async def run() -> None:
        protection = config().model_copy(update={"max_payload_bytes": 256})
        async with httpx2.AsyncClient(
            transport=ProtectedAsyncTransport(protection, transport=httpx2.MockTransport(upstream))
        ) as client:
            with pytest.raises(InferencePrivacyError) as caught:
                await client.post(ENDPOINT, content=chunks())
            assert caught.value.reason_codes == ("payload_too_large",)

    asyncio.run(run())
    assert reads == 3
    assert sent is False


def test_failed_schema_validation_keeps_the_provider_reported_bill() -> None:
    from powercontext.builtin.inference.errors import InvalidInferenceOutputError

    with server([(200, "application/json", response("not valid JSON"))]) as (upstream, endpoint):
        with pytest.raises(InvalidInferenceOutputError) as caught:
            asyncio.run(generate(endpoint, requests=1))
        assert len(upstream.requests) == 1
        assert caught.value.usage is not None
        assert caught.value.usage.input_tokens == 12
        assert caught.value.usage.output_tokens == 7
        assert caught.value.usage.cache_read_tokens == 8


def test_rejected_sse_preserves_its_cumulative_provider_usage() -> None:
    async def run(endpoint: str) -> None:
        async with httpx2.AsyncClient(
            transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))
        ) as client:
            with pytest.raises(InferencePrivacyError) as caught:
                await client.post(
                    endpoint, content=body("clean", stream=True), headers={"content-type": "application/json"}
                )
            assert caught.value.usage is not None
            assert caught.value.usage.input_tokens == 12
            assert caught.value.usage.output_tokens == 7
            assert caught.value.usage.cache_read_tokens == 8

    usage = json.loads(response())["usage"]
    usage["prompt_cache_hit_tokens"] = usage.pop("prompt_tokens_details")["cached_tokens"]
    payload = sse(("synthetic-forbidden-", "secret")).replace(
        b"data: [DONE]", f"data: {json.dumps({'choices': [], 'usage': usage})}\n\ndata: [DONE]".encode()
    )
    with server([(200, "text/event-stream", payload)]) as (_upstream, endpoint):
        asyncio.run(run(endpoint))


def test_shadow_leaves_request_stream_unread_until_the_actual_transport() -> None:
    observations = []

    async def chunks():
        yield b"first"
        yield b"second"

    async def upstream(request: httpx2.Request) -> httpx2.Response:
        assert await request.aread() == b"firstsecond"
        return httpx2.Response(200, content=b"unchanged")

    async def run() -> None:
        transport = ProtectedAsyncTransport(
            config().model_copy(update={"mode": "shadow"}),
            transport=httpx2.MockTransport(upstream),
            observer=observations.append,
        )
        async with httpx2.AsyncClient(transport=transport) as client:
            result = await client.post(ENDPOINT, content=chunks())
            assert result.content == b"unchanged"

    asyncio.run(run())
    assert observations[0].reason_codes == ("request_stream_uninspected",)
    assert observations[0].coverage.complete is False


@pytest.mark.parametrize("index", ["-0", "0.0", "0e0", '"0"', "null", "true"])
def test_native_stream_withholds_ambiguous_tool_indices(index: str) -> None:
    first = {
        "id": "test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_test",
                            "type": "function",
                            "function": {"name": "synthetic-forbidden-", "arguments": "{}"},
                        }
                    ],
                },
                "finish_reason": None,
            }
        ],
    }
    second = (
        '{"choices":[{"index":0,"delta":{"tool_calls":[{"index":'
        + index
        + ',"function":{"name":"secret"}}]},"finish_reason":null}]}'
    )
    payload = (
        f"data: {json.dumps(first)}\n\ndata: {second}\n\n"
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    async def run(endpoint: str) -> None:
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            with pytest.raises(InferencePrivacyError) as caught:
                async with sdk.chat.completions.stream(
                    model="test-model",
                    messages=[{"role": "user", "content": "clean"}],
                    max_tokens=10,
                ) as stream:
                    await stream.get_final_completion()
            refusal = find_privacy_error(caught.value)
            assert refusal is not None and refusal.phase == "before_release"
            assert refusal.reason_codes == ("tool_identity_unsupported",)

    with server([(200, "text/event-stream", payload)]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1


def test_responses_root_settings_are_not_opaque_content_but_output_images_are() -> None:
    # OpenAI echoes response settings at the root, including `image`, on every Responses result.
    policy = PrivacyPolicy(config(endpoint="https://example.invalid/v1/responses"))
    policy.config.targets["test"] = policy.config.targets["test"].model_copy(update={"protocol": "openai-responses"})
    text = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "done", "annotations": []}],
    }
    response = {
        "object": "response",
        "status": "completed",
        "model": "test-model",
        "image": {"context_compression": "disabled"},
        "output": [text],
    }
    allowed = policy.inspect_json(json.dumps(response).encode(), phase="before_release", target_profile="test")
    assert allowed.decision == "allow", allowed.reason_codes
    image = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "x", "image": "AAAA"}]}
    for output in ([image], [{"type": "image_generation_call", "id": "ig_1", "result": "AAAA"}]):
        withheld = policy.inspect_json(
            json.dumps({**response, "output": output}).encode(), phase="before_release", target_profile="test"
        )
        assert withheld.reason_codes == ("content_unsupported",), output


def test_native_responses_sdk_withholds_image_generation_input_and_output() -> None:
    item = {"type": "image_generation_call", "id": "ig_test", "status": "completed", "result": "iVBORw0KGgo="}
    payload = json.dumps({"id": "resp_test", "model": "test-model", "status": "completed", "output": [item]}).encode()

    async def run(endpoint: str) -> None:
        endpoint = endpoint.replace("/chat/completions", "/responses")
        protection = config(endpoint)
        protection = protection.model_copy(
            update={"targets": {"test": protection.targets["test"].model_copy(update={"protocol": "openai-responses"})}}
        )
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(protection)) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/responses"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            cases: tuple[dict[str, Any], ...] = (
                {"input": "clean", "tools": [{"type": "image_generation"}]},
                {"input": [item]},
            )
            for extra in cases:
                with pytest.raises(InferencePrivacyError) as caught:
                    await sdk.responses.create(model="test-model", max_output_tokens=10, store=False, **extra)
                refusal = find_privacy_error(caught.value)
                assert refusal is not None and refusal.phase == "before_send"
                assert refusal.reason_codes == ("content_unsupported",)
            with pytest.raises(InferencePrivacyError) as caught:
                await sdk.responses.create(model="test-model", input="clean", max_output_tokens=10, store=False)
            refusal = find_privacy_error(caught.value)
            assert refusal is not None and refusal.phase == "before_release"
            assert refusal.reason_codes == ("content_unsupported",)

    with server([(200, "application/json", payload)]) as (upstream, endpoint):
        asyncio.run(run(endpoint))
        assert len(upstream.requests) == 1


def test_sse_keeps_distinct_tool_names_separate_but_joins_same_tool() -> None:
    events: list[dict[str, Any]] = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": index,
                                "function": {"name": name, "arguments": "{}"},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ]
        }
        for index, name in enumerate(("synthetic-forbidden-", "secret"))
    ]
    events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()
    policy = PrivacyPolicy(config(allow_streaming=True))
    assert inspect_sse(policy, payload, "test").decision == "allow"
    assert inspect_sse(policy, payload.replace(b'"index": 1', b'"index": 0'), "test").decision == "block"


@pytest.mark.parametrize("metadata_at", ["event", "delta", "function", "event_type"])
def test_native_stream_rejects_split_secret_despite_extra_metadata(metadata_at: str) -> None:
    events = []
    for index, piece in enumerate(("synthetic-forbidden-", "secret")):
        delta: dict[str, Any] = {"content": piece}
        if metadata_at == "function":
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_test",
                        "type": "function",
                        "function": {"name": piece, "arguments": "{}" if index == 0 else "", "index": index},
                    }
                ]
            }
        if metadata_at == "delta":
            delta["index"] = index
        event = {
            "id": "test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        if metadata_at == "event":
            event["index"] = index
        if metadata_at == "event_type":
            event["type"] = "content_block_delta"
        events.append(event)
    finish_reason = "tool_calls" if metadata_at == "function" else "stop"
    events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()

    async def scenario(endpoint: str) -> None:
        async with (
            AsyncOpenAI(base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0) as sdk,
            sdk.chat.completions.stream(
                model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
            ) as stream,
        ):
            completion = await stream.get_final_completion()
        message = completion.choices[0].message
        if metadata_at == "function":
            assert message.tool_calls is not None
            assert message.tool_calls[0].type == "function"
            assert message.tool_calls[0].function.name == SECRET
        else:
            assert message.content == SECRET

        released = []
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            with pytest.raises(InferencePrivacyError) as caught:
                async with sdk.chat.completions.stream(
                    model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
                ) as stream:
                    released.extend([event async for event in stream])
            refusal = find_privacy_error(caught.value)
            assert refusal is not None and refusal.phase == "before_release"
            assert refusal.reason_codes == ("forbidden_content",)
            assert released == []

    with server([(200, "text/event-stream", payload)]) as (_upstream, endpoint):
        asyncio.run(scenario(endpoint))


@pytest.mark.parametrize("initialization", ["together", "empty_preamble", "incremental"])
def test_native_stream_allows_tool_updates_in_different_order(initialization: str) -> None:
    calls = [
        {
            "index": index,
            "id": "call_",
            "type": "function",
            "function": {"name": name, "arguments": '{"value":'},
        }
        for index, name in enumerate(("synthetic-forbidden-", "safe"))
    ]
    deltas: list[dict[str, Any]] = []
    if initialization == "incremental":
        deltas.extend({"tool_calls": [call]} for call in calls)
    else:
        deltas.append({"tool_calls": calls})
        if initialization == "empty_preamble":
            deltas.insert(0, {"tool_calls": []})
    deltas[0]["role"] = "assistant"
    deltas.extend([
        {
            "tool_calls": [
                {"index": 1, "id": "second", "function": {"name": "secret", "arguments": "2}"}},
                {"index": 0, "id": "first", "function": {"name": "safe", "arguments": "1}"}},
            ]
        },
        {},
    ])
    events = [
        {
            "id": "synthetic-forbidden-" if index == 0 else "secret",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test-model",
            "choices": [
                {"index": 0, "delta": delta, "finish_reason": "tool_calls" if index == len(deltas) - 1 else None}
            ],
        }
        for index, delta in enumerate(deltas)
    ]
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()

    async def scenario(endpoint: str) -> None:
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
            sdk.chat.completions.stream(
                model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
            ) as stream,
        ):
            completion = await stream.get_final_completion()
        assert completion.id == "synthetic-forbidden-"
        tools = completion.choices[0].message.tool_calls
        assert tools is not None and all(tool.type == "function" for tool in tools)
        assert [tool.id for tool in tools] == ["call_first", "call_second"]
        assert [tool.function.name for tool in tools if tool.type == "function"] == [
            "synthetic-forbidden-safe",
            "safesecret",
        ]
        assert [json.loads(tool.function.arguments) for tool in tools if tool.type == "function"] == [
            {"value": 1},
            {"value": 2},
        ]

    with server([(200, "text/event-stream", payload)]) as (_upstream, endpoint):
        asyncio.run(scenario(endpoint))


@pytest.mark.parametrize("extension", ["message", "response"])
def test_native_stream_checks_root_model_despite_unrelated_extension_fields(extension: str) -> None:
    def payload(model: str, nested: dict[str, str]) -> bytes:
        event = {
            "id": "test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            extension: nested,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "safe"}, "finish_reason": "stop"}],
        }
        return f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()

    async def scenario(endpoint: str) -> None:
        async with (
            AsyncOpenAI(base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0) as sdk,
            sdk.chat.completions.stream(
                model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
            ) as stream,
        ):
            unprotected = await stream.get_final_completion()
        assert unprotected.model == "unapproved-model"

        released = []
        async with (
            httpx2.AsyncClient(
                transport=ProtectedAsyncTransport(
                    config(endpoint, allow_streaming=True, response_models=("approved-alias",))
                )
            ) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            with pytest.raises(InferencePrivacyError) as caught:
                async with sdk.chat.completions.stream(
                    model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
                ) as stream:
                    released.extend([event async for event in stream])
            refusal = find_privacy_error(caught.value)
            assert refusal is not None and refusal.phase == "before_release"
            assert refusal.reason_codes == ("response_model_mismatch",)
            assert released == []

            for expected_model in ("test-model", "approved-alias"):
                async with sdk.chat.completions.stream(
                    model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
                ) as stream:
                    completion = await stream.get_final_completion()
                assert completion.model == expected_model
                assert completion.choices[0].message.content == "safe"

    wrong_model = payload("unapproved-model", {})
    responses = [
        (200, "text/event-stream", wrong_model),
        (200, "text/event-stream", wrong_model),
        (200, "text/event-stream", payload("test-model", {"model": "unapproved-extension-model"})),
        (200, "text/event-stream", payload("approved-alias", {"model": "unapproved-extension-model"})),
    ]
    with server(responses) as (upstream, endpoint):
        asyncio.run(scenario(endpoint))
        assert len(upstream.requests) == len(responses)


@pytest.mark.parametrize("carrier", ["reordered_name", "duplicate_name", "id"])
@pytest.mark.parametrize("preamble", [False, True])
def test_native_stream_withholds_ambiguous_or_forbidden_tool_identity(carrier: str, preamble: bool) -> None:
    first_call = {
        "index": 1 if carrier == "reordered_name" else 0,
        "id": "synthetic-forbidden-" if carrier == "id" else "call_first",
        "type": "function",
        "function": {"name": "safe" if carrier == "id" else "synthetic-forbidden-", "arguments": "{}"},
    }
    initial = [first_call]
    if carrier != "id":
        initial.append({
            "index": 0,
            "id": "call_second",
            "type": "function",
            "function": {"name": "safe", "arguments": "" if carrier == "duplicate_name" else "{}"},
        })
    continued = (
        {"index": 0, "function": {"name": "secret"}}
        if carrier != "id"
        else {"index": 0, "id": "secret", "function": {}}
    )
    deltas = ([{"role": "assistant"}] if preamble else []) + [
        {"tool_calls": initial},
        {"tool_calls": [continued]},
        {},
    ]
    deltas[0]["role"] = "assistant"
    events = [
        {
            "id": "test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test-model",
            "choices": [
                {"index": 0, "delta": delta, "finish_reason": "tool_calls" if index == len(deltas) - 1 else None}
            ],
        }
        for index, delta in enumerate(deltas)
    ]
    payload = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()

    async def scenario(endpoint: str) -> None:
        # Ambiguous indices must be withheld even when the SDK rejects or reinterprets them.
        # Only the valid identity fragments have a portable SDK assembly result.
        if carrier == "id":
            async with (
                AsyncOpenAI(base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0) as sdk,
                sdk.chat.completions.stream(
                    model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
                ) as stream,
            ):
                completion = await stream.get_final_completion()
            calls = completion.choices[0].message.tool_calls
            assert calls is not None and calls[0].type == "function"
            assert calls[0].id == SECRET

        released = []
        async with (
            httpx2.AsyncClient(transport=ProtectedAsyncTransport(config(endpoint, allow_streaming=True))) as http,
            AsyncOpenAI(
                base_url=endpoint.removesuffix("/chat/completions"), api_key="test", max_retries=0, http_client=http
            ) as sdk,
        ):
            with pytest.raises(InferencePrivacyError) as caught:
                async with sdk.chat.completions.stream(
                    model="test-model", messages=[{"role": "user", "content": "clean"}], max_tokens=10
                ) as stream:
                    released.extend([event async for event in stream])
            refusal = find_privacy_error(caught.value)
            assert refusal is not None and refusal.phase == "before_release"
            expected = "forbidden_content" if carrier == "id" else "tool_identity_unsupported"
            assert refusal.reason_codes == (expected,)
            assert released == []

    with server([(200, "text/event-stream", payload)]) as (_upstream, endpoint):
        asyncio.run(scenario(endpoint))


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://example.invalid:abc/v1",
        "https://example.invalid:99999/v1",
        "https://example.invalid:0/v1",
        "https://example.invalid/v1?",
        "https://example.invalid/v1#",
    ],
)
def test_upstream_profile_rejects_invalid_endpoint_configuration(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        UpstreamProfile(endpoint=endpoint, model="test", protocol="openai-chat")


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://example.invalid/v1",
        "http://127.0.0.1:8080/v1",
        "http://[::1]:65535/v1",
    ],
)
def test_upstream_profile_preserves_valid_endpoint(endpoint: str) -> None:
    assert UpstreamProfile(endpoint=endpoint, model="test", protocol="openai-chat").endpoint == endpoint
