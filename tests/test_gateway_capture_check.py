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

"""Behavior tests for the offline Gateway capture feedback loop check (#3609)."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.server.cli import app as server_cli
from powercontext.server.gateway_capture_check import (
    CHECKED_ROUTE,
    GatewayCaptureCheckResult,
    check_gateway_capture_loop,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_gateway_capture_loop.py"

GATEWAY_URL = "http://127.0.0.1:18080/gateway/v1"
UPSTREAM_URL = "https://api.openai.com/v1"


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "OPENAI_BASE_URL",
        "OPENAI_CUSTOM_HEADERS",
        "ANTHROPIC_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def _assert_text_and_json_parity(result: GatewayCaptureCheckResult) -> None:
    text = result.format_text()
    payload = json.loads(result.format_json())

    assert payload["checked_route"] == CHECKED_ROUTE
    assert payload["finding"] == result.finding
    assert payload["reason"] == result.reason
    assert payload["next_step"] == result.next_step
    assert f"Finding: {payload['finding']}" in text
    assert f"Checked route: {payload['checked_route']}" in text
    assert f"Reason: {payload['reason']}" in text
    assert f"Next step: {payload['next_step']}" in text


def test_absent_marker_reports_potential_feedback_loop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_proxy_env(monkeypatch)
    env_file = tmp_path / "core.env"
    original = (
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}\n"
    )
    env_file.write_text(original, encoding="utf-8")

    result = check_gateway_capture_loop(
        env_file=env_file,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )

    assert result.finding == "potential_feedback_loop"
    assert result.exit_code == 1
    assert result.details.route_status == "matches_gateway"
    assert result.details.turn_header_status == "absent"
    assert result.details.gateway_capture == "on"
    assert "Scope" in result.next_step
    assert "cannot establish that a loop occurred" in result.reason
    assert "never mark ordinary user traffic as internal" in result.next_step.lower()
    _assert_text_and_json_parity(result)
    assert env_file.read_bytes() == original.encode("utf-8")


@pytest.mark.parametrize(
    ("header_name", "header_value"),
    [
        ("X-PowerContext-Turn", "internal"),
        ("X-PowerContext-Turn", "Internal"),
        ("x-powercontext-turn", "INTERNAL"),
        ("X-POWERCONTEXT-TURN", "InTeRnAl"),
    ],
)
def test_valid_internal_marker_case_insensitive_rules_out_path(
    monkeypatch: pytest.MonkeyPatch,
    header_name: str,
    header_value: str,
) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({header_name: header_value}),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )

    assert result.finding == "ruled_out"
    assert result.exit_code == 0
    assert result.details.route_status == "matches_gateway"
    assert result.details.turn_header_status == "valid_internal"
    assert "checked background" in result.reason.lower()
    _assert_text_and_json_parity(result)


@pytest.mark.parametrize(
    "invalid_value",
    [
        "true",
        "user",
        "internal, internal",
        " internal ",
        "intérnal",
    ],
)
def test_invalid_turn_header_on_known_gateway_route_is_input_error(
    monkeypatch: pytest.MonkeyPatch,
    invalid_value: str,
) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": invalid_value}),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )

    assert result.finding == "invalid_configuration"
    assert result.exit_code == 2
    assert result.details.route_status == "matches_gateway"
    assert result.details.turn_header_status == "invalid"
    assert "400" in result.reason
    # Never echo the raw header value back in output.
    if invalid_value not in {"true", "user"}:
        assert invalid_value not in result.format_text()
        assert invalid_value not in result.format_json()
    _assert_text_and_json_parity(result)


def test_invalid_turn_header_still_reported_even_when_capture_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": "true"}),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="off",
    )

    assert result.finding == "invalid_configuration"
    assert result.exit_code == 2
    assert result.details.turn_header_status == "invalid"
    _assert_text_and_json_parity(result)


def test_disabled_capture_rules_out_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="off",
    )

    assert result.finding == "ruled_out"
    assert result.exit_code == 0
    assert result.details.gateway_capture == "off"
    assert result.details.route_status == "matches_gateway"
    _assert_text_and_json_parity(result)


def test_different_urls_alone_cannot_prove_direct_route(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )

    assert result.finding == "insufficient_information"
    assert result.exit_code == 3
    assert result.details.route_status == "unresolved_different_endpoint"
    assert "different URL strings alone cannot prove a direct route" in result.reason
    assert "--direct-route-verified" in result.next_step
    _assert_text_and_json_parity(result)


def test_verified_direct_route_rules_out_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        direct_route_verified=True,
    )

    assert result.finding == "ruled_out"
    assert result.exit_code == 0
    assert result.details.route_status == "verified_direct"
    _assert_text_and_json_parity(result)


def test_direct_route_verified_conflicts_with_matching_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
        },
        gateway_endpoint=f"{GATEWAY_URL}/",
        gateway_capture="on",
        direct_route_verified=True,
    )

    assert result.finding == "invalid_configuration"
    assert result.exit_code == 2
    _assert_text_and_json_parity(result)


def test_unresolved_proxy_route_from_env_and_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    env_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
            "HTTPS_PROXY": "http://proxyuser:proxypass@127.0.0.1:8888",
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        direct_route_verified=True,
        debug=True,
    )

    assert env_result.finding == "insufficient_information"
    assert env_result.exit_code == 3
    assert env_result.details.route_status == "unresolved_proxy"
    assert env_result.details.proxy_detected is True
    assert "proxypass" not in env_result.format_text()
    assert "proxypass" not in env_result.format_json()
    _assert_text_and_json_parity(env_result)

    # NO_PROXY matching the target host clears proxy ambiguity.
    bypassed = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
            "HTTPS_PROXY": "http://127.0.0.1:8888",
            "NO_PROXY": "api.openai.com",
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert bypassed.finding == "ruled_out"
    assert bypassed.details.proxy_detected is False

    # Explicit --proxy-routing flag also yields insufficient_information.
    flag_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        proxy_routing=True,
    )
    assert flag_result.finding == "insufficient_information"
    assert flag_result.details.route_status == "unresolved_proxy"
    _assert_text_and_json_parity(flag_result)


def test_no_proxy_port_exception_applies_only_to_matching_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    other_gateway = "http://127.0.0.1:19090/gateway/v1"

    # Port 18080 does NOT match NO_PROXY=localhost:18081 -> proxy still applies.
    env_18080 = tmp_path / "port_18080.env"
    env_18080.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://localhost:18080/v1\n"
        "HTTP_PROXY=http://127.0.0.1:18888\n"
        "NO_PROXY=localhost:18081\n",
        encoding="utf-8",
    )
    res_18080 = check_gateway_capture_loop(
        env_file=env_18080,
        gateway_endpoint=other_gateway,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert res_18080.finding == "insufficient_information"
    assert res_18080.exit_code == 3
    assert res_18080.details.proxy_detected is True
    assert res_18080.details.route_status == "unresolved_proxy"
    _assert_text_and_json_parity(res_18080)

    # Port 18081 DOES match NO_PROXY=localhost:18081 -> proxy is bypassed.
    env_18081 = tmp_path / "port_18081.env"
    env_18081.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://localhost:18081/v1\n"
        "HTTP_PROXY=http://127.0.0.1:18888\n"
        "NO_PROXY=localhost:18081\n",
        encoding="utf-8",
    )
    res_18081 = check_gateway_capture_loop(
        env_file=env_18081,
        gateway_endpoint=other_gateway,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert res_18081.finding == "ruled_out"
    assert res_18081.exit_code == 0
    assert res_18081.details.proxy_detected is False
    assert res_18081.details.route_status == "verified_direct"
    _assert_text_and_json_parity(res_18081)

    # HTTPX2 normalizes default ports (http:80, https:443) on the request URL to None
    # while keeping explicit ports on scheme-less NO_PROXY entries, so scheme-less
    # localhost:80 / localhost:443 does NOT bypass HTTP_PROXY / HTTPS_PROXY.
    for target_url, proxy_var, no_proxy in (
        ("http://localhost/v1", "HTTP_PROXY", "localhost:80"),
        ("http://localhost:80/v1", "HTTP_PROXY", "localhost:80"),
        ("https://localhost/v1", "HTTPS_PROXY", "localhost:443"),
        ("https://localhost:443/v1", "HTTPS_PROXY", "localhost:443"),
        ("http://localhost/v1", "HTTP_PROXY", "localhost:443"),
    ):
        env_map = {
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": target_url,
            proxy_var: "http://127.0.0.1:18888",
            "NO_PROXY": no_proxy,
        }
        different_url_result = check_gateway_capture_loop(
            environment=env_map,
            gateway_endpoint=other_gateway,
            gateway_capture="on",
            direct_route_verified=True,
        )
        assert different_url_result.finding == "insufficient_information"
        assert different_url_result.exit_code == 3
        assert different_url_result.details.proxy_detected is True
        assert different_url_result.details.route_status == "unresolved_proxy"
        _assert_text_and_json_parity(different_url_result)

        equal_url_result = check_gateway_capture_loop(
            environment=env_map,
            gateway_endpoint=target_url,
            gateway_capture="on",
        )
        assert equal_url_result.finding == "insufficient_information"
        assert equal_url_result.exit_code == 3
        assert equal_url_result.details.proxy_detected is True
        assert equal_url_result.details.route_status == "unresolved_proxy"
        _assert_text_and_json_parity(equal_url_result)

    # Scheme-qualified default-port NO_PROXY entries normalize to port None in HTTPX2 and DO bypass.
    for target_url, proxy_var, no_proxy in (
        ("http://localhost/v1", "HTTP_PROXY", "http://localhost:80"),
        ("https://localhost/v1", "HTTPS_PROXY", "https://localhost:443"),
    ):
        scheme_bypassed = check_gateway_capture_loop(
            environment={
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": target_url,
                proxy_var: "http://127.0.0.1:18888",
                "NO_PROXY": no_proxy,
            },
            gateway_endpoint=other_gateway,
            gateway_capture="on",
            direct_route_verified=True,
        )
        assert scheme_bypassed.finding == "ruled_out"
        assert scheme_bypassed.exit_code == 0
        assert scheme_bypassed.details.proxy_detected is False
        assert scheme_bypassed.details.route_status == "verified_direct"


def test_matching_gateway_url_with_applicable_proxy_returns_insufficient_information(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    target_gateway = "http://127.0.0.1:8787/gateway/v1"

    # Equal URLs with HTTP_PROXY active and NO_PROXY only covering :8989 -> proxy intercepts :8787.
    env_mismatched_no_proxy = tmp_path / "matching_proxy_mismatch.env"
    env_mismatched_no_proxy.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:synthetic\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={target_gateway}\n"
        "HTTP_PROXY=http://127.0.0.1:18888\n"
        "NO_PROXY=127.0.0.1:8989\n",
        encoding="utf-8",
    )
    proxied = check_gateway_capture_loop(
        env_file=env_mismatched_no_proxy,
        gateway_endpoint=target_gateway,
        gateway_capture="on",
    )
    assert proxied.finding == "insufficient_information"
    assert proxied.exit_code == 3
    assert proxied.details.route_status == "unresolved_proxy"
    assert proxied.details.proxy_detected is True
    assert proxied.details.generation_endpoint == target_gateway
    assert proxied.details.gateway_endpoint == target_gateway
    _assert_text_and_json_parity(proxied)

    # When NO_PROXY covers the actual target port :8787, direct Gateway delivery is retained.
    env_matching_no_proxy = tmp_path / "matching_proxy_bypassed.env"
    env_matching_no_proxy.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:synthetic\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={target_gateway}\n"
        "HTTP_PROXY=http://127.0.0.1:18888\n"
        "NO_PROXY=127.0.0.1:8787\n",
        encoding="utf-8",
    )
    bypassed = check_gateway_capture_loop(
        env_file=env_matching_no_proxy,
        gateway_endpoint=target_gateway,
        gateway_capture="on",
    )
    assert bypassed.finding == "potential_feedback_loop"
    assert bypassed.exit_code == 1
    assert bypassed.details.route_status == "matches_gateway"
    assert bypassed.details.proxy_detected is False
    _assert_text_and_json_parity(bypassed)

    # Valid internal marker or capture off still rules out the path even when proxied.
    proxied_with_marker = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:synthetic",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": target_gateway,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": "internal"}),
            "HTTP_PROXY": "http://127.0.0.1:18888",
            "NO_PROXY": "127.0.0.1:8989",
        },
        gateway_endpoint=target_gateway,
        gateway_capture="on",
    )
    assert proxied_with_marker.finding == "ruled_out"
    assert proxied_with_marker.exit_code == 0
    assert proxied_with_marker.details.proxy_detected is True


def test_file_mode_inherits_process_provider_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    target_gateway = "http://127.0.0.1:8787/gateway/v1"

    # Core env file sets only generation model + dummy key; process sets OPENAI_BASE_URL.
    env_file = tmp_path / "core_inherited.env"
    env_file.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:synthetic\nOPENAI_API_KEY=sk-dummy\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_BASE_URL", target_gateway)

    inherited = check_gateway_capture_loop(
        env_file=env_file,
        gateway_endpoint=target_gateway,
        gateway_capture="on",
    )
    assert inherited.finding == "potential_feedback_loop"
    assert inherited.exit_code == 1
    assert inherited.details.route_status == "matches_gateway"
    assert inherited.details.generation_endpoint == target_gateway
    assert inherited.details.turn_header_status == "absent"
    _assert_text_and_json_parity(inherited)

    # Inherited OPENAI_CUSTOM_HEADERS is also respected when absent from core.env.
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-PowerContext-Turn: Internal")
    inherited_with_marker = check_gateway_capture_loop(
        env_file=env_file,
        gateway_endpoint=target_gateway,
        gateway_capture="on",
    )
    assert inherited_with_marker.finding == "ruled_out"
    assert inherited_with_marker.exit_code == 0
    assert inherited_with_marker.details.turn_header_status == "valid_internal"

    # File-mode still lets core.env override process OPENAI_BASE_URL when explicitly present in the file.
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS", raising=False)
    override_file = tmp_path / "core_override.env"
    override_file.write_text(
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:synthetic\nOPENAI_BASE_URL={UPSTREAM_URL}\n",
        encoding="utf-8",
    )
    file_wins = check_gateway_capture_loop(
        env_file=override_file,
        gateway_endpoint=target_gateway,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert file_wins.finding == "ruled_out"
    assert file_wins.details.generation_endpoint == UPSTREAM_URL


def test_openai_custom_headers_turn_marker_and_precedence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)

    # 1. Valid Internal marker in OPENAI_CUSTOM_HEADERS via core.env rules out the path.
    valid_env = tmp_path / "openai_custom_valid.env"
    valid_env.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}\n"
        "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: Internal'\n",
        encoding="utf-8",
    )
    valid_res = check_gateway_capture_loop(
        env_file=valid_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert valid_res.finding == "ruled_out"
    assert valid_res.exit_code == 0
    assert valid_res.details.route_status == "matches_gateway"
    assert valid_res.details.turn_header_status == "valid_internal"
    _assert_text_and_json_parity(valid_res)

    # 2. Invalid turn marker value ('true') in OPENAI_CUSTOM_HEADERS reports invalid_configuration.
    invalid_env = tmp_path / "openai_custom_invalid.env"
    invalid_env.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}\n"
        "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true'\n",
        encoding="utf-8",
    )
    invalid_res = check_gateway_capture_loop(
        env_file=invalid_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert invalid_res.finding == "invalid_configuration"
    assert invalid_res.exit_code == 2
    assert invalid_res.details.route_status == "matches_gateway"
    assert invalid_res.details.turn_header_status == "invalid"
    assert "400" in invalid_res.reason
    _assert_text_and_json_parity(invalid_res)

    # 3. Explicit generation_headers take precedence over OPENAI_CUSTOM_HEADERS (both directions, case-insensitive).
    explicit_invalid_wins = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"x-powercontext-turn": "true"}),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert explicit_invalid_wins.finding == "invalid_configuration"
    assert explicit_invalid_wins.exit_code == 2
    assert explicit_invalid_wins.details.turn_header_status == "invalid"

    explicit_valid_wins = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: true",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"x-powercontext-turn": "internal"}),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert explicit_valid_wins.finding == "ruled_out"
    assert explicit_valid_wins.exit_code == 0
    assert explicit_valid_wins.details.turn_header_status == "valid_internal"

    # 4. Non-OpenAI provider ignores OPENAI_CUSTOM_HEADERS.
    anthropic_res = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "anthropic:claude-3-5-haiku-latest",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert anthropic_res.finding == "potential_feedback_loop"
    assert anthropic_res.details.turn_header_status == "absent"

    # 5. Header names and values from OPENAI_CUSTOM_HEADERS never leak into text, JSON, or debug output.
    fake_bearer_value = "FAKE_OPENAI_CUSTOM_HEADER_VALUE_777111"
    fake_turn_value = "FAKE_CUSTOM_TURN_VALUE_888222"
    redacted_res = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "OPENAI_CUSTOM_HEADERS": f"Authorization: Bearer {fake_bearer_value}\nX-PowerContext-Turn: {fake_turn_value}",
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        debug=True,
    )
    assert redacted_res.finding == "invalid_configuration"
    assert redacted_res.details.turn_header_status == "invalid"
    combined = redacted_res.format_text() + "\n" + redacted_res.format_json()
    assert fake_bearer_value not in combined
    assert fake_turn_value not in combined
    assert "Authorization" not in combined
    assert "OPENAI_CUSTOM_HEADERS" not in combined


def test_missing_capture_or_endpoint_returns_insufficient_information(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    missing_capture = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture=None,
    )
    assert missing_capture.finding == "insufficient_information"
    assert missing_capture.exit_code == 3
    assert missing_capture.details.gateway_capture == "unknown"
    _assert_text_and_json_parity(missing_capture)

    missing_gateway = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
        },
        gateway_endpoint=None,
        gateway_capture="on",
    )
    assert missing_gateway.finding == "insufficient_information"
    assert missing_gateway.details.route_status == "missing_gateway_endpoint"
    _assert_text_and_json_parity(missing_gateway)


@pytest.mark.parametrize(
    ("core_url", "gateway_url"),
    [
        ("http://127.0.0.1:18080/gateway/v1", "http://127.0.0.1:18080/gateway/v1/"),
        ("http://127.0.0.1:18080/gateway/v1/", "http://127.0.0.1:18080/gateway/v1"),
        ("http://127.0.0.1:18080", "http://127.0.0.1:18080/"),
        ("https://gateway.example.com:443/v1/", "https://gateway.example.com/v1"),
    ],
)
def test_trailing_slash_normalization_treats_endpoints_as_equal(
    monkeypatch: pytest.MonkeyPatch,
    core_url: str,
    gateway_url: str,
) -> None:
    _clear_proxy_env(monkeypatch)
    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": core_url,
        },
        gateway_endpoint=gateway_url,
        gateway_capture="on",
    )
    assert result.finding == "potential_feedback_loop"
    assert result.details.route_status == "matches_gateway"
    _assert_text_and_json_parity(result)


def test_equivalent_nested_json_and_flat_env_produce_identical_results(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    flat_env = tmp_path / "flat.env"
    flat_env.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}/\n"
        'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'\n',
        encoding="utf-8",
    )

    nested_env = tmp_path / "nested.env"
    nested_payload = json.dumps({
        "generation_model": "openai-chat:gpt-4o-mini",
        "generation_base_url": GATEWAY_URL,
        "generation_headers": {"X-PowerContext-Turn": "Internal"},
    })
    nested_env.write_text(f"POWERCONTEXT_SERVER_INFERENCE='{nested_payload}'\n", encoding="utf-8")

    flat_result = check_gateway_capture_loop(
        env_file=flat_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    nested_result = check_gateway_capture_loop(
        env_file=nested_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )

    assert flat_result.finding == "ruled_out"
    assert flat_result == nested_result
    assert flat_result.format_json() == nested_result.format_json()
    assert flat_result.format_text() == nested_result.format_text()


def test_conflicting_values_follow_existing_core_precedence_rules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    # 1. File-authoritative default vs process-environment override mode.
    env_file = tmp_path / "precedence.env"
    env_file.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}\n",
        encoding="utf-8",
    )
    # Process environment sets a valid internal marker on the same route.
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS",
        json.dumps({"X-PowerContext-Turn": "internal"}),
    )

    file_authoritative = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=False,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert file_authoritative.finding == "potential_feedback_loop"
    assert file_authoritative.details.turn_header_status == "absent"

    process_overrides = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=True,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert process_overrides.finding == "ruled_out"
    assert process_overrides.details.turn_header_status == "valid_internal"

    # 2. Within a single env file, flat POWERCONTEXT_SERVER_INFERENCE_* overrides nested JSON.
    monkeypatch.delenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS", raising=False)
    mixed_env = tmp_path / "mixed.env"
    nested_json = json.dumps({
        "generation_model": "openai-chat:gpt-4o-mini",
        "generation_base_url": GATEWAY_URL,
        "generation_headers": {"X-PowerContext-Turn": "internal"},
    })
    mixed_env.write_text(
        f"POWERCONTEXT_SERVER_INFERENCE='{nested_json}'\n"
        'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'\n',
        encoding="utf-8",
    )
    mixed_result = check_gateway_capture_loop(
        env_file=mixed_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert mixed_result.finding == "invalid_configuration"
    assert mixed_result.details.turn_header_status == "invalid"


def test_secrets_are_redacted_in_normal_error_and_debug_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    fake_secrets = [
        "FAKE_BEARER_SECRET_999111",
        "FAKE_API_KEY_HEADER_888222",
        "FAKE_TURN_SECRET_777333",
        "FAKE_AUTH_TOKEN_666444",
        "FAKE_CURSOR_SECRET_555555_0123456789abcdef",
        "FAKE_PROXY_PASS_444666",
        "FAKE_URL_PASS_333777",
        "FAKE_QUERY_TOKEN_222888",
    ]

    # Case A: Normal output + debug output
    normal_env = tmp_path / "normal_secrets.env"
    normal_env.write_text(
        "POWERCONTEXT_SERVER_ACCESS_MODE=enforced\n"
        f"POWERCONTEXT_SERVER_AUTH_TOKEN={fake_secrets[3]}\n"
        f"POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET={fake_secrets[4]}\n"
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://user:{fake_secrets[6]}@127.0.0.1:18080/gateway/v1?api_key={fake_secrets[7]}\n"
        f'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{{"Authorization":"Bearer {fake_secrets[0]}","X-Api-Key":"{fake_secrets[1]}"}}\'\n'
        f"HTTP_PROXY=http://proxyuser:{fake_secrets[5]}@127.0.0.1:8888\n",
        encoding="utf-8",
    )

    normal_res = check_gateway_capture_loop(
        env_file=normal_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        debug=True,
    )
    assert normal_res.finding == "insufficient_information"
    combined_normal = normal_res.format_text() + "\n" + normal_res.format_json()
    for secret in fake_secrets:
        assert secret not in combined_normal
    assert "Authorization" not in combined_normal
    assert "X-Api-Key" not in combined_normal

    # Case B: Error output (invalid turn header containing a secret-like string)
    invalid_header_res = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({
                "Authorization": f"Bearer {fake_secrets[0]}",
                "X-PowerContext-Turn": fake_secrets[2],
            }),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        debug=True,
    )
    assert invalid_header_res.finding == "invalid_configuration"
    combined_invalid = invalid_header_res.format_text() + "\n" + invalid_header_res.format_json()
    for secret in fake_secrets:
        assert secret not in combined_invalid
    assert "Authorization" not in combined_invalid

    # Case C: Core configuration load error (syntax error with secret on line)
    broken_env = tmp_path / "broken_secrets.env"
    broken_env.write_text(
        f'POWERCONTEXT_SERVER_AUTH_TOKEN="{fake_secrets[3]}\n',
        encoding="utf-8",
    )
    broken_res = check_gateway_capture_loop(
        env_file=broken_env,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        debug=True,
    )
    assert broken_res.finding == "invalid_configuration"
    combined_broken = broken_res.format_text() + "\n" + broken_res.format_json()
    for secret in fake_secrets:
        assert secret not in combined_broken

    # Case D: Matching non-proxy Gateway route with userinfo credentials in generation_base_url
    matching_userinfo_res = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": f"http://user:{fake_secrets[6]}@127.0.0.1:18080/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({
                "Authorization": f"Bearer {fake_secrets[0]}"
            }),
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        debug=True,
    )
    assert matching_userinfo_res.finding == "potential_feedback_loop"
    assert matching_userinfo_res.details.generation_endpoint == GATEWAY_URL
    combined_matching = matching_userinfo_res.format_text() + "\n" + matching_userinfo_res.format_json()
    assert fake_secrets[6] not in combined_matching
    assert fake_secrets[0] not in combined_matching
    assert "Authorization" not in combined_matching


def test_file_authoritative_mode_ignores_host_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://hostproxy:secret@127.0.0.1:8888")
    env_file = tmp_path / "direct.env"
    env_file.write_text(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={UPSTREAM_URL}\n",
        encoding="utf-8",
    )

    file_only = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=False,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert file_only.finding == "ruled_out"
    assert file_only.details.proxy_detected is False

    with_process_env = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=True,
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
        direct_route_verified=True,
    )
    assert with_process_env.finding == "insufficient_information"
    assert with_process_env.details.proxy_detected is True
    assert with_process_env.details.route_status == "unresolved_proxy"


def test_valid_internal_marker_consistent_with_proxy_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    proxy_with_internal = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": UPSTREAM_URL,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": "Internal"}),
            "HTTPS_PROXY": "http://127.0.0.1:8888",
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert proxy_with_internal.finding == "ruled_out"
    assert proxy_with_internal.details.proxy_detected is True
    assert proxy_with_internal.details.turn_header_status == "valid_internal"
    _assert_text_and_json_parity(proxy_with_internal)


def test_offline_no_network_calls_made(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)

    def _forbid_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Offline check must not open network sockets")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": GATEWAY_URL,
        },
        gateway_endpoint=GATEWAY_URL,
        gateway_capture="on",
    )
    assert result.finding == "potential_feedback_loop"


def test_cli_entrypoints_and_script_keep_config_untouched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_proxy_env(monkeypatch)
    env_file = tmp_path / "demo.env"
    content = (
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}\n"
        'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'\n'
    )
    env_file.write_text(content, encoding="utf-8")
    before_bytes = env_file.read_bytes()

    # 1. Direct module main()
    code = main([
        "--env-file",
        str(env_file),
        "--gateway-endpoint",
        f"{GATEWAY_URL}/",
        "--gateway-capture",
        "on",
        "--json",
    ])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["finding"] == "ruled_out"
    assert env_file.read_bytes() == before_bytes

    # 2. `pc server check-gateway-capture` Typer command
    cli = create_cli([server_cli])
    runner = CliRunner()
    cli_res = runner.invoke(
        cli,
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(env_file),
            "--gateway-endpoint",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
            "--json",
        ],
    )
    assert cli_res.exit_code == 0
    assert json.loads(cli_res.stdout) == payload
    assert env_file.read_bytes() == before_bytes

    # 3. Standalone script invocation
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--env-file",
            str(env_file),
            "--gateway-endpoint",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == payload
    assert env_file.read_bytes() == before_bytes
