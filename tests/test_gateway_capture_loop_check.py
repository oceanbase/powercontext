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

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner, Result

import powercontext.cli.config as config_cli
from powercontext.cli.app import create_cli
from powercontext.server.gateway_loop_check import (
    CheckStatus,
    GatewayCaptureSetting,
    RouteAssessment,
    TurnHeaderStatus,
    check_gateway_capture_loop,
    endpoints_match,
    format_text_report,
    normalize_endpoint_url,
    validate_turn_header,
)


def _write_env(path: Path, lines: list[str]) -> bytes:
    content = ("\n".join(lines) + "\n").encode("utf-8")
    path.write_bytes(content)
    return content


def _invoke_pair(args: list[str]) -> tuple[Result, Result, dict[str, Any]]:
    runner = CliRunner()
    text_res = runner.invoke(config_cli.app, ["check-gateway-loop", *args])
    json_res = runner.invoke(config_cli.app, ["check-gateway-loop", *args, "--json"])
    assert text_res.exit_code == json_res.exit_code
    payload = json.loads(json_res.output)
    assert f"Status: {payload['status']}" in text_res.output
    assert f"Reason: {payload['reason']}" in text_res.output
    assert f"Route assessment: {payload['route_assessment']}" in text_res.output
    assert f"Summary: {payload['summary']}" in text_res.output
    return text_res, json_res, payload


def test_nested_json_and_flat_env_produce_identical_results(tmp_path: Path) -> None:
    nested_file = tmp_path / "nested.env"
    flat_file = tmp_path / "flat.env"

    nested_before = _write_env(
        nested_file,
        [
            (
                'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4.1-mini",'
                '"generation_base_url":"http://127.0.0.1:8787/gateway/v1",'
                '"generation_headers":{"X-PowerContext-Turn":"Internal"}}\''
            ),
        ],
    )
    flat_before = _write_env(
        flat_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )

    nested_result = check_gateway_capture_loop(
        env_file=nested_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
    )
    flat_result = check_gateway_capture_loop(
        env_file=flat_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
    )

    assert nested_result == flat_result
    assert nested_result.to_json() == flat_result.to_json()
    assert format_text_report(nested_result) == format_text_report(flat_result)
    assert nested_result.status is CheckStatus.RULED_OUT
    assert nested_result.reason == "valid_internal_turn_header"
    assert nested_file.read_bytes() == nested_before
    assert flat_file.read_bytes() == flat_before


def test_conflicting_nested_json_and_flat_env_follow_core_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / "conflict.env"
    _write_env(
        env_file,
        [
            # Nested JSON points to a non-gateway URL with a valid internal marker;
            # flat variables override both to point at the Gateway with an invalid turn header.
            (
                'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4.1-mini",'
                '"generation_base_url":"https://api.openai.com/v1",'
                '"generation_headers":{"X-PowerContext-Turn":"internal"}}\''
            ),
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
        ],
    )

    result = check_gateway_capture_loop(
        env_file=env_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )

    assert result.status is CheckStatus.INVALID_CONFIGURATION
    assert result.reason == "invalid_turn_header"
    assert result.core.generation_base_url == "http://127.0.0.1:8787/gateway/v1"
    assert result.core.turn_header is TurnHeaderStatus.INVALID


def test_env_file_vs_process_environment_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / "core.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"internal"}\'',
        ],
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS", '{"X-PowerContext-Turn":"true"}')

    file_authoritative = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=False,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert file_authoritative.status is CheckStatus.RULED_OUT
    assert file_authoritative.core.config_source == "env_file"

    process_overrides = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=True,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert process_overrides.status is CheckStatus.INVALID_CONFIGURATION
    assert process_overrides.reason == "invalid_turn_header"
    assert process_overrides.core.config_source == "env_file_with_process_overrides"


def test_generation_base_url_overrides_openai_base_url_and_fallback_works(tmp_path: Path) -> None:
    fallback_file = tmp_path / "openai_env.env"
    _write_env(
        fallback_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "OPENAI_BASE_URL=http://127.0.0.1:8787/gateway/v1/",
        ],
    )
    fallback_result = check_gateway_capture_loop(
        env_file=fallback_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert fallback_result.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert fallback_result.core.endpoint_source == "OPENAI_BASE_URL"

    override_file = tmp_path / "override.env"
    _write_env(
        override_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "OPENAI_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    override_result = check_gateway_capture_loop(
        env_file=override_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert override_result.status is CheckStatus.RULED_OUT
    assert override_result.reason == "verified_direct_route"
    assert override_result.core.endpoint_source == "inference.generation_base_url"


def test_endpoint_normalization_and_matching_semantics() -> None:
    a = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test")
    b = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/", label="test")
    assert a == b
    assert a.canonical_url == "http://127.0.0.1:8787/gateway/v1"

    assert normalize_endpoint_url("HTTP://GATEWAY.EXAMPLE:80/gateway/v1/", label="test") == normalize_endpoint_url(
        "http://gateway.example/gateway/v1", label="test"
    )
    assert normalize_endpoint_url("HTTPS://Gateway.Example:443/gateway/v1", label="test") == normalize_endpoint_url(
        "https://gateway.example/gateway/v1/", label="test"
    )
    assert normalize_endpoint_url("http://[0:0:0:0:0:0:0:1]:8787/gateway/v1/", label="test") == normalize_endpoint_url(
        "http://[::1]:8787/gateway/v1", label="test"
    )

    # Path casing, double trailing slashes, and hostname vs IP are not falsely equated.
    assert normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/Gateway/v1", label="test"
    )
    assert normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/gateway/v1//", label="test"
    )
    assert normalize_endpoint_url("http://localhost:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/gateway/v1", label="test"
    )

    # Chat base URL matches full chat completions endpoint and listen origin, not responses endpoint.
    chat_request = a.with_path_suffix("/chat/completions")
    gw_chat = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/chat/completions/", label="gw")
    gw_responses = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/responses", label="gw")
    gw_root = normalize_endpoint_url("http://127.0.0.1:8787/", label="gw")
    assert endpoints_match(a, chat_request, gw_chat)
    assert endpoints_match(a, chat_request, gw_root)
    assert not endpoints_match(a, chat_request, gw_responses)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, TurnHeaderStatus.ABSENT),
        ({"Authorization": SecretStr("Bearer test")}, TurnHeaderStatus.ABSENT),
        ({"X-PowerContext-Turn": SecretStr("internal")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"x-powercontext-turn": SecretStr("Internal")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-POWERCONTEXT-TURN": SecretStr("INTERNAL")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-PowerContext-Turn": SecretStr("InTeRnAl")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-PowerContext-Turn": SecretStr("true")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("user")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr(" internal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("internal ")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("in ternal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("internal,internal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("x" * 257)}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("\u0456nternal")}, TurnHeaderStatus.INVALID),
        (
            [("X-PowerContext-Turn", "internal"), ("x-powercontext-turn", "internal")],
            TurnHeaderStatus.INVALID,
        ),
        (
            [("X-PowerContext-Turn", "internal"), ("X-PowerContext-Turn", "user")],
            TurnHeaderStatus.INVALID,
        ),
    ],
)
def test_turn_header_validation_matches_gateway_ingress(
    headers: dict[str, SecretStr] | list[tuple[str, str]],
    expected: TurnHeaderStatus,
) -> None:
    assert validate_turn_header(headers) is expected


def test_six_core_scenarios_cli_text_json_agreement_and_files_unchanged(tmp_path: Path) -> None:
    # 1. Absent marker -> potential feedback loop
    absent_file = tmp_path / "1_absent.env"
    absent_bytes = _write_env(
        absent_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(absent_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1/",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 1
    assert payload["status"] == "potential_feedback_loop"
    assert payload["route_assessment"] == "matches_gateway"
    assert any("Scope" in action for action in payload["operator_actions"])
    assert any("cannot establish" in note for note in payload["limitations"])
    assert absent_file.read_bytes() == absent_bytes

    # 2. Valid marker (case-insensitive 'Internal') -> ruled out
    valid_file = tmp_path / "2_valid.env"
    valid_bytes = _write_env(
        valid_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(valid_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1/chat/completions",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "valid_internal_turn_header"
    assert valid_file.read_bytes() == valid_bytes

    # 3. Invalid marker ('true') -> invalid_configuration (HTTP 400)
    invalid_file = tmp_path / "3_invalid.env"
    invalid_bytes = _write_env(
        invalid_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(invalid_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "invalid_turn_header"
    assert "HTTP 400" in str(payload["summary"])
    assert invalid_file.read_bytes() == invalid_bytes

    # Invalid marker on a known Gateway route is still HTTP 400 even when capture is off.
    capture_off_invalid = check_gateway_capture_loop(
        env_file=invalid_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="off",
    )
    assert capture_off_invalid.status is CheckStatus.INVALID_CONFIGURATION
    assert capture_off_invalid.reason == "invalid_turn_header"

    # 4. Disabled capture -> ruled out
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(absent_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "off",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "capture_disabled"
    assert absent_file.read_bytes() == absent_bytes

    # 5. Verified direct route -> ruled out
    direct_file = tmp_path / "5_direct.env"
    direct_bytes = _write_env(
        direct_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(direct_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
        "--verified-direct-route",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "verified_direct_route"
    assert payload["route_assessment"] == "verified_direct"
    assert direct_file.read_bytes() == direct_bytes

    # 6. Unresolved proxy / different URL without direct verification -> insufficient_information
    proxy_file = tmp_path / "6_proxy.env"
    proxy_bytes = _write_env(
        proxy_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://llm-proxy.example/v1",
            "HTTPS_PROXY=http://proxy.internal:8080",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(proxy_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 3
    assert payload["status"] == "insufficient_information"
    assert payload["reason"] == "proxy_routing_unresolved"
    assert payload["route_assessment"] == "unresolved"
    assert "HTTPS_PROXY" in payload["core"]["proxy_env_vars"]
    assert "http://proxy.internal:8080" not in text_res.output
    assert proxy_file.read_bytes() == proxy_bytes


def test_different_urls_without_verification_and_unknown_capture_return_insufficient_information(
    tmp_path: Path,
) -> None:
    direct_url_file = tmp_path / "different.env"
    _write_env(
        direct_url_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    different = check_gateway_capture_loop(
        env_file=direct_url_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert different.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert different.reason == "unverified_different_endpoint"
    assert "Different URL strings alone cannot prove a direct route" in different.limitations[0]

    # Proxy env var prevents treating a route as verified direct when capture is on.
    proxy_direct = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://api.openai.com/v1",
            "HTTPS_PROXY": "http://proxy.internal:3128",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert proxy_direct.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert proxy_direct.reason == "proxy_routing_unresolved"

    # Unknown capture on a known Gateway route without internal marker -> insufficient_information.
    unknown_capture = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture=GatewayCaptureSetting.UNKNOWN,
    )
    assert unknown_capture.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert unknown_capture.reason == "unknown_gateway_capture"

    # Missing gateway URL -> insufficient_information.
    missing_gw = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url=None,
        gateway_capture="on",
    )
    assert missing_gw.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert missing_gw.reason == "missing_gateway_endpoint"

    # Missing generation model -> insufficient_information.
    missing_model = check_gateway_capture_loop(
        environment={},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert missing_model.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert missing_model.reason == "missing_generation_model"

    # Unknown provider without explicit generation_base_url -> insufficient_information.
    unknown_provider = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "bedrock:anthropic.claude-sonnet"},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert unknown_provider.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert unknown_provider.reason == "unknown_generation_endpoint"


def test_invalid_configuration_is_reported_separately_from_missing_information(tmp_path: Path) -> None:
    missing_file = tmp_path / "does_not_exist.env"
    res_missing = check_gateway_capture_loop(
        env_file=missing_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert res_missing.status is CheckStatus.INVALID_CONFIGURATION
    assert res_missing.reason == "core_configuration_error"

    bad_capture = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini"},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="yes",
    )
    assert bad_capture.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_capture.reason == "invalid_gateway_capture"

    bad_gw_url = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini"},
        gateway_url="ftp://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert bad_gw_url.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_gw_url.reason == "invalid_gateway_url"

    contradictory = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert contradictory.status is CheckStatus.INVALID_CONFIGURATION
    assert contradictory.reason == "contradictory_direct_route_claim"
    assert contradictory.route_assessment is RouteAssessment.MATCHES_GATEWAY

    # --env-file and --no-env-file together produce structured invalid_configuration in both text and JSON.
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(missing_file),
        "--no-env-file",
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "conflicting_config_sources"


def test_secrets_are_never_exposed_in_text_json_or_errors(tmp_path: Path) -> None:
    secrets = [
        "sk-openai-secret-999",
        "Bearer-gw-secret-888",
        "core-bearer-secret-777",
        "db-password-secret-666",
        "proxy-pass-secret-555",
        "turn-secret-444",
        "url-pass-secret-333",
        "query-secret-222",
    ]

    # Case A: Normal check (loop / invalid turn / proxy) with secrets present in env file.
    env_file = tmp_path / "secrets.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_ACCESS_MODE=enforced",
            "POWERCONTEXT_SERVER_AUTH_TOKEN=core-bearer-secret-777",
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
            "POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///tmp/db-password-secret-666.db",
            "OPENAI_API_KEY=sk-openai-secret-999",
            "HTTPS_PROXY=http://proxyuser:proxy-pass-secret-555@proxy.internal:8080",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            (
                'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"Authorization":"Bearer Bearer-gw-secret-888",'
                '"X-PowerContext-Turn":"turn-secret-444"}\''
            ),
        ],
    )
    text_res, json_res, _ = _invoke_pair([
        "--env-file",
        str(env_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    for secret in secrets:
        assert secret not in text_res.output
        assert secret not in json_res.output

    # Case B: Embedded credentials in generation_base_url, gateway_url, and malformed JSON error.
    bad_url_file = tmp_path / "bad_url.env"
    _write_env(
        bad_url_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://user:url-pass-secret-333@127.0.0.1:8787/gateway/v1",
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(bad_url_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "url-pass-secret-333" not in text_res.output
    assert "url-pass-secret-333" not in json_res.output

    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(env_file),
        "--gateway-url",
        "http://user:url-pass-secret-333@127.0.0.1:8787/gateway/v1?api_key=query-secret-222",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "url-pass-secret-333" not in text_res.output
    assert "query-secret-222" not in text_res.output
    assert "url-pass-secret-333" not in json_res.output
    assert "query-secret-222" not in json_res.output

    broken_json_file = tmp_path / "broken_json.env"
    _write_env(
        broken_json_file,
        [
            'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_headers":{"Authorization":"Bearer Bearer-gw-secret-888"}\'',
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(broken_json_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "Bearer-gw-secret-888" not in text_res.output
    assert "Bearer-gw-secret-888" not in json_res.output


def test_offline_check_creates_no_database_and_supports_root_json_flag(tmp_path: Path) -> None:
    missing_db = tmp_path / "never_created" / "core.db"
    env_file = tmp_path / "offline.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
            f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{missing_db}",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-responses:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"internal"}\'',
        ],
    )

    result = CliRunner().invoke(
        create_cli(),
        [
            "--json",
            "config",
            "check-gateway-loop",
            "--env-file",
            str(env_file),
            "--gateway-url",
            "http://127.0.0.1:8787/gateway/v1/responses",
            "--gateway-capture",
            "on",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "valid_internal_turn_header"
    assert not missing_db.exists()
    assert not missing_db.parent.exists()
