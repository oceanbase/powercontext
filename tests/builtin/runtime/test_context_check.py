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

"""Stateless scans cover actual protocol content without target or reuse approval."""

import json
import logging

import pytest
from pydantic import SecretStr, ValidationError

from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyPolicy, UpstreamProfile
from powercontext.builtin.runtime.context_check import (
    CHECK_CONTEXT_REQUEST,
    CheckContextBeforeRelease,
    CheckContextBeforeSend,
    ContextCheckTooLargeError,
    ModelJsonPayload,
    UpstreamResponsePayload,
    check_context,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _config(**changes):
    return InferenceProtectionConfig.model_validate({
        "mode": "enforcing",
        "forbidden_values": (SecretStr("synthetic-forbidden-value"),),
        **changes,
    })


def _payload(value):
    return ModelJsonPayload(headers={"content-type": "application/json"}, body=json.dumps(value))


def _send(text="safe", **changes):
    return CheckContextBeforeSend.model_validate({
        "phase": "before_send",
        "protocol": "openai-chat",
        "payload": _payload({"model": "gateway-model", "messages": [{"role": "user", "content": text}]}),
        **changes,
    })


def _release(text="safe", **changes):
    return CheckContextBeforeRelease.model_validate({
        "phase": "before_release",
        "protocol": "openai-chat",
        "completion": "complete",
        "payload": _payload({
            "model": "provider-reported-model",
            "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        }),
        **changes,
    })


async def _check(request, **changes):
    return await check_context(request, config=changes.get("config", _config()))


@pytest.mark.anyio
async def test_duplicate_fields_preserve_privacy_evidence():
    # Last-key-wins decoding would discard the first value.
    payload = ModelJsonPayload(
        headers={"content-type": "application/json"},
        body=r'{"model":"test","messages":["synthetic-\u0066orbidden-value"],"messages":[],"max_tokens":64}',
    )
    result = await _check(_send(payload=payload))
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.anyio
async def test_standalone_checks_need_no_target_budget_or_prior_request():
    # The deployment targets apply to Core-owned inference, not Gateway calls.
    config = _config(
        targets={
            "internal": UpstreamProfile(
                endpoint="https://internal.invalid/v1/chat/completions", model="other", protocol="openai-chat"
            )
        }
    )
    for request in (_send(), _release()):
        result = await _check(request, config=config)
        assert result.decision == "allow" and result.coverage.complete
        assert set(result.model_dump(by_alias=True)) == {
            "schema",
            "phase",
            "decision",
            "reason_codes",
            "coverage",
            "policy_version",
            "mode",
        }
        assert result.schema_version == "powercontext.context-check.v2"


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["openai-chat", "openai-responses", "anthropic-messages"])
async def test_null_error_does_not_hide_incomplete_output(protocol):
    payloads = {
        "openai-chat": {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]},
        "openai-responses": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
        "anthropic-messages": {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]},
    }
    result = await _check(_release(protocol=protocol, payload=_payload({"error": None, **payloads[protocol]})))
    assert result.decision == "withhold"
    assert result.reason_codes == ("response_incomplete",)
    assert not result.coverage.complete


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_send_and_release_honor_privacy_mode(mode, caplog):
    caplog.set_level(logging.INFO)
    config = _config(mode=mode)
    assert (await _check(_send(), config=config)).decision == "allow"
    send = await _check(_send("synthetic-forbidden-value"), config=config)
    release = await _check(_release("synthetic-forbidden-value"), config=config)
    assert send.mode == release.mode == mode
    assert send.decision == ("block" if mode == "enforcing" else "allow")
    assert release.decision == ("block" if mode == "enforcing" else "allow")
    if mode in ("shadow", "advisory"):
        assert send.reason_codes == ("forbidden_content",)
        assert release.reason_codes == ("response_observation_skipped",)
    assert release.coverage.complete is (mode == "enforcing")
    assert "synthetic-forbidden-value" not in send.model_dump_json() + release.model_dump_json()
    observations = [r for r in caplog.records if getattr(r, "event", None) == "context.privacy.observed"]
    expected = [(mode, "input", "forbidden_content")] if mode in ("shadow", "advisory") else []
    assert [(r.mode, r.stage, r.reason) for r in observations] == expected
    assert "synthetic-forbidden-value" not in repr([vars(r) for r in observations])


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_scan_failure_only_blocks_enforcing(mode, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(PrivacyPolicy, "inspect_content", unavailable)
    result = await _check(_send(), config=_config(mode=mode))
    assert result.decision == ("withhold" if mode == "enforcing" else "allow")
    assert result.reason_codes == (("protection_disabled",) if mode == "disabled" else ("inspection_failed",))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_opaque_content_is_only_blocking_in_enforcing(mode):
    request = _send([{"type": "image_url", "image_url": {"url": "test-image"}}])
    result = await _check(request, config=_config(mode=mode))
    assert result.decision == ("withhold" if mode == "enforcing" else "allow")
    assert not result.coverage.complete


@pytest.mark.anyio
@pytest.mark.parametrize(
    "text",
    [
        [{"type": "text", "text": "synthetic-forbidden-"}, {"type": "text", "text": "value"}],
        r'{"argument":"synthetic-forbidden-\u0076alue"}',
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1 synthetic-forbidden-value",
    ],
)
async def test_scans_complete_logical_text_including_nested_and_adjacent_content(text):
    result = await _check(_send(text))
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.anyio
async def test_historical_context_markers_need_no_binding():
    result = await _check(_send("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1 safe historical content"))
    assert result.decision == "allow" and result.coverage.complete


@pytest.mark.anyio
async def test_total_utf8_budget_is_enforced_before_policy():
    with pytest.raises(ContextCheckTooLargeError):
        await _check(_send("中文" * 100), config=_config(max_payload_bytes=256))


def test_old_approval_fields_and_authority_headers_are_rejected():
    for field, value in [("target_profile", "old"), ("prepared_contexts", []), ("request_binding", "old")]:
        with pytest.raises(ValidationError):
            CHECK_CONTEXT_REQUEST.validate_python({**_send().model_dump(), field: value})
    with pytest.raises(ValidationError):
        ModelJsonPayload(headers={"content-type": "application/json", "authorization": "private"}, body="{}")
    with pytest.raises(ValidationError):
        CHECK_CONTEXT_REQUEST.validate_python({**_release().model_dump(), "completion": "incomplete"})


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
async def test_only_enforcing_withholds_native_chat_streams_before_send(mode):
    request = _send(
        payload=_payload({"model": "test", "messages": [{"role": "user", "content": "hi"}], "stream": True})
    )
    result = await _check(request, config=_config(mode=mode))
    if mode == "enforcing":
        assert result.decision == "withhold" and result.reason_codes == ("streaming_unsupported",)
    else:
        assert result.decision == "allow"


@pytest.mark.anyio
async def test_responses_streaming_needs_coverage_but_no_model_approval():
    request = _send(
        protocol="openai-responses",
        payload=_payload({"model": "gateway-model", "input": "safe", "store": False, "stream": True}),
    )
    assert (await _check(request)).decision == "allow"
    response = {
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "safe"}]}],
    }
    assert (await _check(_release(protocol="openai-responses", payload=_payload(response)))).decision == "allow"
    result = await _check(_release(protocol="openai-responses", payload=_payload({**response, "status": "incomplete"})))
    assert result.decision == "withhold" and result.reason_codes == ("response_incomplete",)


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["google-codeassist", "google-codeassist-chat"])
@pytest.mark.parametrize("candidate_count", [None, 1, 2])
async def test_codeassist_checks_actual_envelope_and_final_release(protocol, candidate_count):
    envelope = {
        "model": "gateway-model",
        "project": "synthetic",
        "request": {"contents": [{"role": "user", "parts": [{"text": "safe"}]}], "generationConfig": {}},
    }
    if candidate_count is not None:
        envelope["request"]["generationConfig"]["candidateCount"] = candidate_count
    result = await _check(_send(protocol=protocol, payload=_payload(envelope)))
    if candidate_count == 2:
        assert result.decision == "withhold" and result.reason_codes == ("multiple_choices_unsupported",)
        return
    assert result.decision == "allow"
    native = {
        "response": {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "safe"}]}, "finishReason": "STOP"}]
        }
    }
    output = native if protocol == "google-codeassist" else json.loads(_release().payload.body)
    assert (await _check(_release(protocol=protocol, payload=_payload(output)))).decision == "allow"
    wrong = json.loads(_release().payload.body) if protocol == "google-codeassist" else native
    assert (await _check(_release(protocol=protocol, payload=_payload(wrong)))).decision == "withhold"
    envelope["request"]["contents"][0]["parts"] = [{"text": "synthetic-forbidden-"}, {"text": "value"}]
    assert (await _check(_send(protocol=protocol, payload=_payload(envelope)))).decision == "block"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "parts",
    [
        [{"inlineData": {"mimeType": "image/png", "data": "opaque"}}],
        [{"text": "safe", "thoughtSignature": "opaque"}],
        [{"fileData": {"fileUri": "gs://synthetic/private"}}],
    ],
)
async def test_codeassist_opaque_content_has_incomplete_coverage(parts):
    result = await _check(
        _send(
            protocol="google-codeassist",
            payload=_payload({
                "model": "test",
                "project": "synthetic",
                "request": {"contents": [{"role": "user", "parts": parts}]},
            }),
        )
    )
    assert result.decision == "withhold" and result.reason_codes == ("content_unsupported",)


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["google-codeassist", "google-codeassist-chat"])
async def test_codeassist_provider_errors_are_still_scanned(protocol):
    for error, expected in [
        ({"code": 429, "message": "Quota exceeded"}, "allow"),
        ({"code": 429, "message": "synthetic-forbidden-value"}, "block"),
        ({}, "withhold"),
    ]:
        assert (await _check(_release(protocol=protocol, payload=_payload({"error": error})))).decision == expected


@pytest.mark.anyio
async def test_upstream_and_final_response_bodies_share_the_response_limit():
    release = _release("safe" * 130)
    assert len(release.payload.body.encode()) < 1024
    with pytest.raises(ContextCheckTooLargeError):
        await _check(
            release.model_copy(
                update={
                    "upstream_payload": UpstreamResponsePayload(
                        content_type="application/json", body=release.payload.body
                    )
                }
            ),
            config=_config(max_response_bytes=1024),
        )


@pytest.mark.anyio
async def test_safe_upstream_evidence_cannot_override_forbidden_final_output():
    result = await _check(
        _release(
            "synthetic-forbidden-value",
            upstream_payload=UpstreamResponsePayload(content_type="application/json", body=_release().payload.body),
        )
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
    events = [
        {"type": event_type, "output_index": 0, "item_id": "first", "delta": fragments[0]},
        {"type": event_type, "output_index": 0, "item_id": "second", "delta": fragments[1]},
        {"type": "response.completed", "response": {"status": "completed", "output": []}},
    ]
    result = await _check(
        _release(
            protocol="openai-responses",
            payload=_payload({"status": "completed", "output": []}),
            upstream_payload=UpstreamResponsePayload(
                content_type="text/event-stream", body="".join(f"data: {json.dumps(event)}\n\n" for event in events)
            ),
        )
    )
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event_type,field,carrier",
    [
        ("response.output_item.done", "item", {"type": "reasoning", "encrypted_content": "opaque"}),
        ("response.content_part.done", "part", {"type": "image_generation_call"}),
    ],
)
async def test_upstream_responses_evidence_withholds_opaque_event_carriers(event_type, field, carrier):
    event = {"type": event_type, field: carrier}
    result = await _check(
        _release(
            protocol="openai-responses",
            payload=_payload({"status": "completed", "output": []}),
            upstream_payload=UpstreamResponsePayload(
                content_type="text/event-stream", body=f"data: {json.dumps(event)}\n\n"
            ),
        )
    )
    assert result.decision == "withhold" and result.reason_codes == ("content_unsupported",)
