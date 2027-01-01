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

"""Admission is exact, phase-bound, and cannot promote historical text to authority."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from powercontext.builtin.inference.carrier_checks import inspect_upstream_response
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyPolicy, UpstreamProfile
from powercontext.builtin.runtime.context_bindings import BindingCodec
from powercontext.builtin.runtime.context_check import (
    CHECK_CONTEXT_REQUEST,
    CheckContextBeforeRelease,
    CheckContextBeforeSend,
    ContextCheckTooLargeError,
    ModelJsonPayload,
    UpstreamResponsePayload,
    check_context,
)
from powercontext.builtin.runtime.context_reuse import ContextReuseError, ValidatedContextReuse
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError

NOW = datetime(2026, 10, 26, tzinfo=UTC)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _config(**changes):
    value = {
        "mode": "enforcing",
        "forbidden_values": (SecretStr("synthetic-forbidden-value"),),
        "targets": {
            "test": UpstreamProfile(
                endpoint="https://model.example/v1/chat/completions",
                model="test",
                protocol="openai-chat",
                context_window_tokens=65536,
                max_output_tokens=64,
                validated_utf8_token_bound=True,
            )
        },
    }
    value.update(changes)
    return InferenceProtectionConfig.model_validate(value)


def _config_with_endpoint(endpoint: str) -> InferenceProtectionConfig:
    config = _config()
    return config.model_copy(
        update={"targets": {"test": config.targets["test"].model_copy(update={"endpoint": endpoint})}}
    )


def _payload(value):
    return ModelJsonPayload(headers={"content-type": "application/json"}, body=json.dumps(value))


def _send(text="safe", **changes):
    value = {
        "phase": "before_send",
        "target_profile": "test",
        "payload": _payload({"model": "test", "max_tokens": 64, "messages": [{"role": "user", "content": text}]}),
        "prepared_contexts": (),
    }
    value.update(changes)
    return CheckContextBeforeSend.model_validate(value)


def _release(binding, text="safe"):
    return CheckContextBeforeRelease(
        phase="before_release",
        target_profile="test",
        request_binding=binding,
        completion="complete",
        payload=_payload({
            "model": "test",
            "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        }),
    )


async def _no_reuse(_binding):
    pytest.fail("pure checking must not retrieve or validate an unrelated prepared context")


async def _check(request, codec, **changes):
    arguments: dict[str, Any] = {
        "scope_id": "test:scope",
        "config": _config(),
        "codec": codec,
        "binding_identity": "user:alice",
        "now": NOW,
        "validate_reuse": _no_reuse,
    }
    arguments.update(changes)
    return await check_context(request, **arguments)


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses", "anthropic-messages"])
async def test_null_error_does_not_authorize_incomplete_output(protocol):
    config = _config()
    config = config.model_copy(
        update={"targets": {"test": config.targets["test"].model_copy(update={"protocol": protocol})}}
    )
    codec = BindingCodec()
    request = _send()
    if protocol == "openai-responses":
        request = request.model_copy(
            update={"payload": _payload({"model": "test", "max_output_tokens": 64, "input": "safe", "store": False})}
        )
    send = await _check(request, codec, config=config)
    assert send.decision == "allow" and send.binding
    payloads = {
        "openai-chat": {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]},
        "openai-responses": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
        "anthropic-messages": {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]},
    }
    release = _release(send.binding).model_copy(
        update={"payload": _payload({"model": "test", "error": None, **payloads[protocol]})}
    )
    result = await _check(release, codec, config=config)
    assert result.decision == "withhold" and result.binding is None
    assert result.reason_codes == ("response_incomplete",)
    assert not result.coverage.complete


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_separate_send_deadline_and_response_correlation(mode):
    codec = BindingCodec()
    config = _config(mode=mode)
    send = await _check(_send(), codec, config=config)
    assert send.decision == "allow" and send.binding
    assert send.valid_until == NOW + timedelta(seconds=60)
    assert send.correlate_until == NOW + timedelta(seconds=300)
    release = await _check(_release(send.binding), codec, config=config, now=NOW + timedelta(seconds=90))
    assert release.decision == "allow" and release.binding
    assert release.correlate_until is None
    wrong_phase = await _check(_release(release.binding), codec, config=config)
    assert wrong_phase.decision == "withhold"
    expired = await _check(_release(send.binding), codec, config=config, now=NOW + timedelta(seconds=301))
    assert expired.decision == "withhold"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changed",
    [
        {"binding_identity": "user:bob"},
        {"scope_id": "other:scope"},
        {"config": _config(forbidden_values=(SecretStr("a different rule under the same version"),))},
        {"config": _config_with_endpoint("https://replacement.example/v1/chat/completions")},
    ],
)
async def test_request_binding_cannot_cross_identity_scope_or_current_policy(changed):
    codec = BindingCodec()
    send = await _check(_send(), codec)
    assert send.binding
    result = await _check(_release(send.binding), codec, **changed)
    assert result.decision == "withhold" and result.binding is None


@pytest.mark.anyio
async def test_raw_request_and_response_block_without_echoing_content():
    codec = BindingCodec()
    blocked = await _check(_send("synthetic-forbidden-value"), codec)
    assert blocked.decision == "block" and blocked.binding is None
    assert "synthetic-forbidden-value" not in blocked.model_dump_json()
    allowed = await _check(_send(), codec)
    assert allowed.binding
    blocked = await _check(_release(allowed.binding, "synthetic-forbidden-value"), codec)
    assert blocked.decision == "block" and blocked.binding is None


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_send_and_release_honor_privacy_mode(mode):
    codec = BindingCodec()
    config = _config(mode=mode)
    send = await _check(_send("synthetic-forbidden-value"), codec, config=config)
    if mode == "enforcing":
        assert send.decision == "block" and send.binding is None
        send = await _check(_send(), codec, config=config)
    assert send.decision == "allow" and send.binding
    assert send.coverage.complete is (mode == "enforcing")
    if mode in ("shadow", "advisory"):
        assert send.reason_codes == ("forbidden_content",)
    release = await _check(_release(send.binding, "synthetic-forbidden-value"), codec, config=config)
    if mode == "enforcing":
        assert release.decision == "block" and release.binding is None
    else:
        assert release.decision == "allow" and release.binding and not release.coverage.complete
    assert "synthetic-forbidden-value" not in send.model_dump_json() + release.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_only_a_disabled_send_admission_permits_early_release(mode):
    codec = BindingCodec()
    config = _config(mode=mode)
    send = await _check(_send(), codec, config=config)
    assert send.decision == "allow"
    assert send.early_release is (True if mode == "disabled" else None)
    assert ("early_release" in send.model_dump(exclude_none=True)) is (mode == "disabled")
    release = await _check(_release(send.binding), codec, config=config)
    assert release.decision == "allow" and release.early_release is None
    unknown = await _check(_send().model_copy(update={"target_profile": "missing"}), codec, config=config)
    assert unknown.decision == "withhold" and unknown.early_release is None


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory"])
async def test_non_enforcing_modes_allow_uninspected_content(mode):
    codec = BindingCodec()
    config = _config(mode=mode)
    request = _send(
        payload=_payload({
            "model": "test",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "test-image"}}]}],
        })
    )
    send = await _check(request, codec, config=config)
    assert send.decision == "allow" and send.binding and not send.coverage.complete
    release = _release(send.binding).model_copy(update={"payload": _payload({"image": "test-image"})})
    result = await _check(release, codec, config=config)
    assert result.decision == "allow" and result.binding and not result.coverage.complete


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_unknown_target_is_withheld(mode):
    result = await _check(_send(target_profile="missing"), BindingCodec(), config=_config(mode=mode))
    assert result.decision == "withhold" and result.reason_codes == ("target_unsupported",)
    assert result.binding is None


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_utf8_exact_block_requires_user_position_and_complete_binding(mode):
    block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n历史资料\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1"
    prefix = "当前任务: \n"

    async def validate(binding):
        assert binding == "opaque"
        return ValidatedContextReuse(
            content_digest=sha256(block.encode()).hexdigest(),
            content_bytes=len(block.encode()),
            expires_at=NOW + timedelta(minutes=5),
            ordered_roots=(),
        )

    location = {
        "binding": "opaque",
        "location": {
            "pointer": "/messages/0/content",
            "start_byte": len(prefix.encode()),
            "end_byte": len((prefix + block).encode()),
        },
    }
    request = _send(prefix + block, prepared_contexts=(location,))
    config = _config(mode=mode)
    result = await _check(request, BindingCodec(), config=config, validate_reuse=validate)
    assert result.decision == "allow"
    with pytest.raises(InvalidRuntimeRequestError, match="binding-required"):
        await _check(_send(prefix + block), BindingCodec(), config=config)
    promoted = _send(
        payload=_payload({
            "model": "test",
            "max_tokens": 64,
            "messages": [{"role": "system", "content": prefix + block}],
        }),
        prepared_contexts=(location,),
    )
    with pytest.raises(InvalidRuntimeRequestError, match="location-trust"):
        await _check(promoted, BindingCodec(), config=config, validate_reuse=validate)
    altered = _send(prefix + block.replace("资料", "伪造"), prepared_contexts=(location,))
    with pytest.raises(InvalidRuntimeRequestError, match="location-content"):
        await _check(altered, BindingCodec(), config=config, validate_reuse=validate)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory"])
async def test_a_replayed_turn_with_appended_items_still_needs_its_injected_block_bound(mode):
    # The gateway's prefixed extraction replays the request it sent, injected block included, and appends the
    # response output and one instruction message.
    block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n历史资料\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1"
    prefix = "fix the bug\n"

    async def validate(binding):
        assert binding == "opaque"
        return ValidatedContextReuse(
            content_digest=sha256(block.encode()).hexdigest(),
            content_bytes=len(block.encode()),
            expires_at=NOW + timedelta(minutes=5),
            ordered_roots=(),
        )

    location = {
        "binding": "opaque",
        "location": {
            "pointer": "/input/0/content/0/text",
            "start_byte": len(prefix.encode()),
            "end_byte": len((prefix + block).encode()),
        },
    }
    payload = _payload({
        "model": "test",
        "max_output_tokens": 64,
        "tool_choice": "none",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": prefix + block}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Extract memories from the turn above."}]},
        ],
    })
    base = _config(mode=mode)
    config = base.model_copy(
        update={
            "targets": {
                "test": base.targets["test"].model_copy(
                    update={"endpoint": "https://model.example/v1/responses", "protocol": "openai-responses"}
                )
            }
        }
    )
    bound = _send(payload=payload, prepared_contexts=(location,))
    result = await _check(bound, BindingCodec(), config=config, validate_reuse=validate)
    assert result.decision == "allow"
    with pytest.raises(InvalidRuntimeRequestError, match="binding-required"):
        await _check(_send(payload=payload), BindingCodec(), config=config)


@pytest.mark.anyio
async def test_current_dependency_failure_withholds_instead_of_refreshing():
    async def revoked(_binding):
        raise ContextReuseError("context-reuse-source-changed")

    item = {"binding": "opaque", "location": {"pointer": "/messages/0/content", "start_byte": 0, "end_byte": 4}}
    result = await _check(_send(prepared_contexts=(item,)), BindingCodec(), validate_reuse=revoked)
    assert result.decision == "withhold" and result.reason_codes == ("context-refresh-required",)


@pytest.mark.anyio
async def test_multiple_retained_blocks_require_every_exact_ordered_utf8_location():
    blocks = [
        f"BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n历史资料{index}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1"
        for index in range(2)
    ]
    prefix, separator = "任务:\n", "\n下一份:\n"
    text = prefix + separator.join(blocks)
    starts = [len(prefix.encode()), len((prefix + blocks[0] + separator).encode())]
    items: list[dict[str, Any]] = [
        {
            "binding": str(index),
            "location": {
                "pointer": "/messages/0/content",
                "start_byte": start,
                "end_byte": start + len(block.encode()),
            },
        }
        for index, (start, block) in enumerate(zip(starts, blocks, strict=True))
    ]

    async def validate(binding):
        block = blocks[int(binding)]
        return ValidatedContextReuse(
            content_digest=sha256(block.encode()).hexdigest(),
            content_bytes=len(block.encode()),
            expires_at=NOW + timedelta(minutes=5),
            ordered_roots=(),
        )

    codec = BindingCodec()
    result = await _check(_send(text, prepared_contexts=items), codec, validate_reuse=validate)
    assert result.decision == "allow" and result.binding
    released = await _check(_release(result.binding), codec, validate_reuse=validate)
    assert released.decision == "allow"
    for remaining in ([items[0]], [items[1]]):
        with pytest.raises(InvalidRuntimeRequestError, match="binding-required"):
            await _check(_send(text, prepared_contexts=remaining), codec, validate_reuse=validate)
    with pytest.raises(InvalidRuntimeRequestError, match="location-order"):
        await _check(_send(text, prepared_contexts=list(reversed(items))), codec, validate_reuse=validate)
    overlapping = [items[0], {"binding": "1", "location": dict(items[1]["location"], start_byte=starts[0] + 1)}]
    with pytest.raises(InvalidRuntimeRequestError, match="location-overlap"):
        await _check(_send(text, prepared_contexts=overlapping), codec, validate_reuse=validate)
    split_character = [dict(items[0], location=dict(items[0]["location"], start_byte=1)), items[1]]
    with pytest.raises(InvalidRuntimeRequestError, match="location-character-boundary"):
        await _check(_send(text, prepared_contexts=split_character), codec, validate_reuse=validate)


@pytest.mark.anyio
async def test_total_utf8_budget_is_enforced_before_policy():
    with pytest.raises(ContextCheckTooLargeError):
        await _check(_send("数据" * 90), BindingCodec(), config=_config(max_payload_bytes=256))


@pytest.mark.anyio
async def test_large_request_capacity_does_not_enlarge_the_release_budget():
    config = _config(max_payload_bytes=8_388_608, max_response_bytes=8_388_608)
    codec = BindingCodec()
    admitted = await _check(_send(), codec, config=config)
    with pytest.raises(ContextCheckTooLargeError):
        await _check(_release(admitted.binding, text="x" * 1_048_576), codec, config=config)


@pytest.mark.anyio
async def test_only_an_optional_injection_can_be_rechecked_after_window_exhaustion():
    codec = BindingCodec()
    item = {"binding": "opaque", "location": {"pointer": "/messages/0/content", "start_byte": 0, "end_byte": 4}}
    text = "x" * 65_536
    request = _send(text, prepared_contexts=(item,))
    optional = await _check(request, codec)
    assert optional.decision == "withhold" and optional.binding is None
    assert optional.reason_codes == ("context_window_exceeded", "optional-context-does-not-fit")

    profile = _config().targets["test"].model_copy(update={"require_prepared_contexts": True})
    required = await _check(request, codec, config=_config(targets={"test": profile}))
    plain = await _check(_send(text), codec)
    for result in (required, plain):
        assert result.decision == "withhold" and result.reason_codes == ("context_window_exceeded",)

    forbidden = await _check(_send(text + "synthetic-forbidden-value", prepared_contexts=(item,)), codec)
    assert forbidden.decision == "block" and forbidden.reason_codes == ("forbidden_content",)


def test_phase_dto_and_headers_do_not_accept_cross_phase_or_authority_override():
    value = _send().model_dump(mode="json")
    value["request_binding"] = "a request permit"
    with pytest.raises(ValidationError):
        CHECK_CONTEXT_REQUEST.validate_python(value)
    with pytest.raises(ValidationError):
        ModelJsonPayload(headers={"content-type": "application/json", "authorization": "arbitrary"}, body="{}")


@pytest.mark.anyio
async def test_duplicate_fields_preserve_privacy_evidence_and_prevent_target_resolution():
    codec = BindingCodec()
    # The first value is visible only after decoding and would be lost by last-key-wins parsing.
    payload = ModelJsonPayload(
        headers={"content-type": "application/json"},
        body=r'{"model":"test","messages":["synthetic-\u0066orbidden-value"],"messages":[],"max_tokens":64}',
    )
    request = _send(payload=payload)
    result = await _check(request, codec)
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)
    assert result.binding is None
    for mode in ("enforcing", "disabled"):
        with pytest.raises(InvalidRuntimeRequestError, match="context-payload-invalid"):
            await _check(request, codec, config=_config(mode=mode), resolve_target=True)


@pytest.mark.anyio
async def test_target_resolution_keeps_nested_forbidden_content_visible_to_privacy_checks():
    result = await _check(_send(r'{"note":"synthetic-\u0066orbidden-value"}'), BindingCodec(), resolve_target=True)
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)
    assert result.binding is None and result.target_endpoint is None


@pytest.mark.anyio
async def test_gateway_target_is_issued_by_the_same_final_payload_admission():
    codec = BindingCodec()
    ordinary = await _check(_send(), codec)
    assert ordinary.decision == "allow"
    assert ordinary.target_endpoint is None
    approved = await _check(_send(), codec, resolve_target=True)
    assert approved.decision == "allow"
    assert approved.target_endpoint == "https://model.example/v1/chat/completions"
    assert approved.target_protocol == "openai-chat"
    assert approved.binding

    blocked = await _check(_send(text="synthetic-forbidden-value"), codec, resolve_target=True)
    assert blocked.decision == "block"
    assert blocked.target_endpoint is None
    missing = await _check(_send(target_profile="missing"), codec, resolve_target=True)
    assert missing.decision == "withhold"
    assert missing.target_endpoint is None


@pytest.mark.anyio
async def test_new_admission_uses_changed_core_target_without_reusing_old_target():
    codec = BindingCodec()
    first = await _check(_send(), codec, resolve_target=True)
    assert first.decision == "allow" and first.binding
    revised = _config_with_endpoint("https://replacement.example/v1/chat/completions")
    next_send = await _check(_send(), codec, resolve_target=True, config=revised)
    assert next_send.decision == "allow"
    assert next_send.target_endpoint == "https://replacement.example/v1/chat/completions"
    old_release = await _check(_release(first.binding), codec, config=revised)
    assert old_release.decision == "withhold"


@pytest.mark.anyio
@pytest.mark.parametrize("allow_streaming", [False, True])
async def test_responses_streaming_send_requires_approval_and_complete_json_release(allow_streaming):
    profile = UpstreamProfile(
        endpoint="https://model.example/v1/responses",
        model="test",
        protocol="openai-responses",
        allow_streaming=allow_streaming,
        context_window_tokens=65536,
        max_output_tokens=64,
        validated_utf8_token_bound=True,
    )
    protection = _config(targets={"test": profile})
    codec = BindingCodec()
    request = _send(
        payload=_payload({
            "model": "test",
            "input": "safe",
            "store": False,
            "stream": True,
            "max_output_tokens": 64,
        })
    )
    admitted = await _check(request, codec, config=protection)
    if not allow_streaming:
        assert admitted.decision == "withhold" and admitted.reason_codes == ("streaming_unsupported",)
        return
    assert admitted.decision == "allow" and admitted.binding
    output = {
        "model": "test",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "safe"}],
            }
        ],
    }
    released = await _check(
        _release(admitted.binding).model_copy(update={"payload": _payload(output)}), codec, config=protection
    )
    assert released.decision == "allow"
    partial = await _check(
        _release(admitted.binding).model_copy(
            update={
                "payload": _payload({**output, "status": "incomplete"}),
            }
        ),
        codec,
        config=protection,
    )
    assert partial.decision == "withhold" and partial.reason_codes == ("response_incomplete",)
    no_limit = await _check(
        _send(
            payload=_payload({
                "model": "test",
                "input": "safe",
                "store": False,
                "stream": True,
            })
        ),
        codec,
        config=protection,
    )
    assert no_limit.decision == "withhold" and no_limit.reason_codes == ("output_limit_required",)


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["google-codeassist", "google-codeassist-chat"])
@pytest.mark.parametrize("candidate_count", [None, 1, 2])
async def test_codeassist_checks_final_envelope_and_selected_release_format(protocol, candidate_count):
    profile = UpstreamProfile(
        endpoint="https://cloudcode-pa.googleapis.com/v1internal:generateContent",
        model="test",
        protocol=protocol,
        context_window_tokens=65536,
        max_output_tokens=64,
        validated_utf8_token_bound=True,
    )
    protection = _config(targets={"test": profile})
    codec = BindingCodec()
    envelope = {
        "model": "test",
        "project": "synthetic-project",
        "request": {
            "contents": [{"role": "user", "parts": [{"text": "safe"}]}],
            "generationConfig": {"maxOutputTokens": 64},
        },
    }
    if candidate_count is not None:
        envelope["request"]["generationConfig"]["candidateCount"] = candidate_count
    admitted = await _check(_send(payload=_payload(envelope)), codec, config=protection)
    if candidate_count == 2:
        assert admitted.decision == "withhold" and admitted.reason_codes == ("multiple_choices_unsupported",)
        assert admitted.binding is None
        return
    assert admitted.decision == "allow" and admitted.binding
    raw = {
        "response": {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "safe"}]}, "finishReason": "STOP"}]
        }
    }
    output = (
        raw
        if protocol == "google-codeassist"
        else {
            "model": "test",
            "choices": [{"message": {"role": "assistant", "content": "safe"}, "finish_reason": "stop"}],
        }
    )
    released = await _check(
        _release(admitted.binding).model_copy(update={"payload": _payload(output)}), codec, config=protection
    )
    assert released.decision == "allow"
    # Checking the intermediate carrier cannot authorize a different final release format.
    wrong = output if protocol == "google-codeassist" else raw
    if protocol == "google-codeassist":
        wrong = {"choices": [{"message": {"content": "safe"}, "finish_reason": "stop"}]}
    refused = await _check(
        _release(admitted.binding).model_copy(update={"payload": _payload(wrong)}), codec, config=protection
    )
    assert refused.decision == "withhold"
    poisoned = {
        **envelope,
        "request": {
            **envelope["request"],
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "synthetic-forbidden-"},
                        {"text": "value"},
                    ],
                }
            ],
        },
    }
    blocked = await _check(_send(payload=_payload(poisoned)), codec, config=protection)
    assert blocked.decision == "block" and blocked.reason_codes == ("forbidden_content",)
    oversized = {**envelope, "request": {**envelope["request"], "generationConfig": {"maxOutputTokens": 65}}}
    blocked = await _check(_send(payload=_payload(oversized)), codec, config=protection)
    assert blocked.decision == "withhold" and blocked.reason_codes == ("output_limit_required",)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "parts",
    [
        [{"inlineData": {"mimeType": "image/png", "data": "opaque"}}],
        [{"text": "safe", "thoughtSignature": "opaque"}],
        [{"fileData": {"fileUri": "gs://synthetic/private"}}],
    ],
)
async def test_codeassist_opaque_content_never_receives_a_send_binding(parts):
    profile = UpstreamProfile(
        endpoint="https://cloudcode-pa.googleapis.com/v1internal:generateContent",
        model="test",
        protocol="google-codeassist",
        context_window_tokens=65536,
        max_output_tokens=64,
        validated_utf8_token_bound=True,
    )
    result = await _check(
        _send(
            payload=_payload({
                "model": "test",
                "project": "synthetic",
                "request": {
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": {"maxOutputTokens": 64},
                },
            })
        ),
        BindingCodec(),
        config=_config(targets={"test": profile}),
    )
    assert result.decision == "withhold" and result.binding is None
    assert result.reason_codes == ("content_unsupported",)


@pytest.mark.anyio
async def test_codeassist_prepared_context_retains_exact_native_user_text_location():
    block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\nreference\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1"
    profile = UpstreamProfile(
        endpoint="https://cloudcode-pa.googleapis.com/v1internal:generateContent",
        model="test",
        protocol="google-codeassist-chat",
        context_window_tokens=65536,
        max_output_tokens=64,
        validated_utf8_token_bound=True,
    )
    protection = _config(targets={"test": profile})
    envelope = {
        "model": "test",
        "project": "synthetic",
        "request": {
            "contents": [{"role": "user", "parts": [{"text": block}]}],
            "generationConfig": {"maxOutputTokens": 64},
        },
    }
    location = {
        "binding": "opaque",
        "location": {
            "pointer": "/request/contents/0/parts/0/text",
            "start_byte": 0,
            "end_byte": len(block.encode()),
        },
    }

    async def validate(_binding):
        return ValidatedContextReuse(
            content_digest=sha256(block.encode()).hexdigest(),
            content_bytes=len(block.encode()),
            expires_at=NOW + timedelta(minutes=5),
            ordered_roots=(),
        )

    request = _send(payload=_payload(envelope), prepared_contexts=(location,))
    result = await _check(request, BindingCodec(), config=protection, validate_reuse=validate)
    assert result.decision == "allow" and result.binding
    promoted = {
        **envelope,
        "request": {**envelope["request"], "contents": [{"role": "model", "parts": [{"text": block}]}]},
    }
    with pytest.raises(InvalidRuntimeRequestError, match="location-trust"):
        await _check(
            _send(payload=_payload(promoted), prepared_contexts=(location,)),
            BindingCodec(),
            config=protection,
            validate_reuse=validate,
        )
    split = {
        **envelope,
        "request": {
            **envelope["request"],
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "BEGIN_POWERCONTEXT_PREPARED_"},
                        {"text": "CONTEXT_V1"},
                    ],
                }
            ],
        },
    }
    with pytest.raises(InvalidRuntimeRequestError, match="binding-required"):
        await _check(_send(payload=_payload(split)), BindingCodec(), config=protection)


@pytest.mark.anyio
async def test_claude_prompt_approval_does_not_authorize_unobserved_http_when_policy_becomes_enforcing():
    profile = (
        _config()
        .targets["test"]
        .model_copy(update={"protocol": "claude-cli-prompt", "endpoint": "claude-cli://execute"})
    )
    prompt_only = _config(mode="advisory", targets={"test": profile})
    codec = BindingCodec()
    send = await _check(_send(), codec, config=prompt_only)
    assert send.decision == "allow" and send.binding
    release = await _check(_release(send.binding), codec, config=prompt_only)
    assert release.decision == "allow"
    enforcing = prompt_only.model_copy(update={"mode": "enforcing"})
    refused_send = await _check(_send(), codec, config=enforcing)
    assert refused_send.decision == "withhold" and refused_send.reason_codes == ("cli_http_unobservable",)
    refused_release = await _check(_release(send.binding), codec, config=enforcing)
    assert refused_release.decision == "withhold" and refused_release.reason_codes == ("cli_http_unobservable",)


@pytest.mark.parametrize(
    "endpoint",
    [
        "claude-cli://other",
        "claude-cli://execute/path",
        "claude-cli://execute?x=1",
        "https://api.anthropic.com/v1/messages",
    ],
)
def test_cli_profile_has_one_exact_destination(endpoint):
    with pytest.raises(ValueError):
        UpstreamProfile(endpoint=endpoint, model="test-model", protocol="claude-cli-prompt")
    profile = UpstreamProfile(endpoint="claude-cli://execute", model="test-model", protocol="claude-cli-prompt")
    assert profile.endpoint == "claude-cli://execute"
    with pytest.raises(ValueError):
        UpstreamProfile(endpoint="claude-cli://execute", model="test-model", protocol="openai-chat")


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["google-codeassist", "google-codeassist-chat"])
async def test_codeassist_error_release_still_requires_content_inspection(protocol):
    config = _config(
        targets={
            "test": UpstreamProfile(
                endpoint="https://cloudcode-pa.googleapis.com/v1internal:generateContent",
                model="test",
                protocol=protocol,
                context_window_tokens=65536,
                max_output_tokens=64,
                validated_utf8_token_bound=True,
            )
        }
    )
    envelope = {
        "model": "test",
        "project": "project",
        "request": {
            "contents": [{"role": "user", "parts": [{"text": "safe"}]}],
            "generationConfig": {"maxOutputTokens": 64},
        },
    }
    codec = BindingCodec()
    admitted = await _check(_send(payload=_payload(envelope)), codec, config=config)
    assert admitted.decision == "allow" and admitted.binding
    for error, expected in [
        ({"code": 429, "message": "Quota exceeded"}, "allow"),
        ({"code": 429, "message": "synthetic-forbidden-value"}, "block"),
        ({}, "withhold"),
    ]:
        result = await _check(
            _release(admitted.binding).model_copy(update={"payload": _payload({"error": error})}), codec, config=config
        )
        assert result.decision == expected


@pytest.mark.anyio
async def test_upstream_and_final_response_bodies_share_the_response_limit():
    config = _config(max_response_bytes=1024)
    codec = BindingCodec()
    send = await _check(_send(), codec, config=config)
    release = _release(send.binding, text="safe" * 130)
    assert len(release.payload.body.encode()) < config.max_response_bytes
    with pytest.raises(ContextCheckTooLargeError):
        await _check(
            release.model_copy(
                update={
                    "upstream_payload": UpstreamResponsePayload(
                        content_type="application/json", body=release.payload.body
                    )
                }
            ),
            codec,
            config=config,
        )


@pytest.mark.anyio
async def test_safe_upstream_evidence_cannot_override_forbidden_final_output():
    codec = BindingCodec()
    send = await _check(_send(), codec)
    safe = _release(send.binding).payload
    result = await _check(
        _release(send.binding, text="synthetic-forbidden-value").model_copy(
            update={"upstream_payload": UpstreamResponsePayload(content_type="application/json", body=safe.body)},
        ),
        codec,
    )
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event_type,fragments",
    [
        ("response.output_text.delta", ("synthetic-forbidden-", "value")),
        ("response.function_call_arguments.delta", (r'{"name":"synthetic-forb\u0069', 'dden-value"}')),
    ],
)
async def test_upstream_responses_evidence_joins_deltas_by_output_position(event_type, fragments):
    config = _config()
    config = config.model_copy(
        update={"targets": {"test": config.targets["test"].model_copy(update={"protocol": "openai-responses"})}}
    )
    codec = BindingCodec()
    send = await _check(
        _send(payload=_payload({"model": "test", "input": "safe", "store": False, "max_output_tokens": 64})),
        codec,
        config=config,
    )
    events = [
        {"type": event_type, "output_index": 0, "item_id": "first", "delta": fragments[0]},
        {"type": event_type, "output_index": 0, "item_id": "second", "delta": fragments[1]},
        {"type": "response.completed", "response": {"status": "completed", "output": []}},
    ]
    upstream = UpstreamResponsePayload(
        content_type="text/event-stream",
        body="".join(f"data: {json.dumps(event)}\n\n" for event in events),
    )
    result = await _check(
        _release(send.binding).model_copy(
            update={"payload": _payload({"status": "completed", "output": []}), "upstream_payload": upstream}
        ),
        codec,
        config=config,
    )
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.parametrize(
    "event_type,field,carrier",
    [
        ("response.output_item.done", "item", {"type": "reasoning", "encrypted_content": "opaque"}),
        ("response.content_part.done", "part", {"type": "image_generation_call"}),
    ],
)
def test_upstream_responses_evidence_withholds_opaque_event_carriers(event_type, field, carrier):
    config = _config()
    config = config.model_copy(
        update={"targets": {"test": config.targets["test"].model_copy(update={"protocol": "openai-responses"})}}
    )
    event = {"type": event_type, field: carrier}
    result = inspect_upstream_response(
        PrivacyPolicy(config), f"data: {json.dumps(event)}\n\n".encode(), {"content-type": "text/event-stream"}, "test"
    )
    assert result.decision == "withhold" and result.reason_codes == ("content_unsupported",)
