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
import logging
import os
import socket
from pathlib import Path

import httpx2
import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.env_file import environment_context
from powercontext.server.gateway_capture_check import (
    _evaluate_environment_proxy,
    check_gateway_capture,
)

GATEWAY_URL = "http://127.0.0.1:8787/gateway/v1"
DIRECT_URL = "https://api.provider.example/v1"

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
_SDK_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_CUSTOM_HEADERS",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS",
)


@pytest.fixture(autouse=True)
def clean_proxy_and_sdk_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep each test isolated from conftest NO_PROXY defaults and ambient SDK settings."""

    for name in (*_PROXY_ENV_KEYS, *_SDK_ENV_KEYS):
        monkeypatch.delenv(name, raising=False)


def _write_env(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _invoke_cli(args: list[str]) -> tuple[int, str, str]:
    runner = CliRunner()
    result = runner.invoke(create_cli(), args)
    return result.exit_code, result.stdout, result.stderr


def _assert_text_and_json_agree(args: list[str], *, expected_code: int, expected_finding: str) -> dict[str, str]:
    text_code, text_out, text_err = _invoke_cli(args)
    json_code, json_out, json_err = _invoke_cli([*args, "--json"])
    assert text_code == expected_code, text_out + text_err
    assert json_code == expected_code, json_out + json_err
    payload = json.loads(json_out)
    assert payload["finding"] == expected_finding
    assert f"Finding: {payload['finding']}" in text_out
    assert f"Reason: {payload['reason']}" in text_out
    assert f"Next step: {payload['next_step']}" in text_out
    assert f"Scope: {payload['scope_note']}" in text_out
    return payload


def test_offline_no_network_and_read_only_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("offline check must not open network connections")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket.socket, "connect", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    env_file = _write_env(
        tmp_path / "core.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    before_bytes = env_file.read_bytes()
    before_mtime = env_file.stat().st_mtime_ns

    payload = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(env_file),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=1,
        expected_finding="potential_feedback_loop",
    )
    assert "scope" in payload["next_step"].lower()
    assert "cannot establish" in payload["reason"].lower()
    assert "never" in payload["next_step"].lower()
    assert env_file.read_bytes() == before_bytes
    assert env_file.stat().st_mtime_ns == before_mtime


def test_six_demo_scenarios_text_json_parity_and_untouched_files(tmp_path: Path) -> None:
    # 1. Absent marker -> potential_feedback_loop (exit 1)
    absent_env = _write_env(
        tmp_path / "absent.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    before = absent_env.read_bytes()
    p1 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(absent_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=1,
        expected_finding="potential_feedback_loop",
    )
    assert p1["route_status"] == "matches_gateway"
    assert p1["turn_marker"] == "absent"
    assert absent_env.read_bytes() == before

    # 2. Valid marker (including mixed-case ASCII 'Internal') -> ruled_out (exit 0)
    valid_env = _write_env(
        tmp_path / "valid.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}/",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )
    before = valid_env.read_bytes()
    p2 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(valid_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=0,
        expected_finding="ruled_out",
    )
    assert p2["route_status"] == "matches_gateway"
    assert p2["turn_marker"] == "internal"
    assert valid_env.read_bytes() == before

    # 3. Invalid marker ('true') -> input_error (exit 2)
    invalid_env = _write_env(
        tmp_path / "invalid.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
        ],
    )
    before = invalid_env.read_bytes()
    p3 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(invalid_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=2,
        expected_finding="input_error",
    )
    assert "400" in p3["reason"]
    assert p3["turn_marker"] == "invalid"
    assert invalid_env.read_bytes() == before

    # 4. Disabled capture -> ruled_out (exit 0)
    p4 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(absent_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "off",
        ],
        expected_code=0,
        expected_finding="ruled_out",
    )
    assert p4["gateway_capture"] == "off"
    assert p4["route_status"] == "matches_gateway"

    # 5. Verified direct route -> ruled_out (exit 0)
    direct_env = _write_env(
        tmp_path / "direct.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={DIRECT_URL}",
        ],
    )
    before = direct_env.read_bytes()
    p5 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(direct_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
            "--verified-direct",
        ],
        expected_code=0,
        expected_finding="ruled_out",
    )
    assert p5["route_status"] == "verified_direct"
    assert direct_env.read_bytes() == before

    # 6. Unresolved proxy route -> insufficient_information (exit 3)
    proxy_env = _write_env(
        tmp_path / "proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "HTTP_PROXY=http://127.0.0.1:3128",
        ],
    )
    before = proxy_env.read_bytes()
    p6 = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(proxy_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=3,
        expected_finding="insufficient_information",
    )
    assert p6["route_status"] == "proxy_unresolved"
    assert p6["proxy_status"] == "active"
    assert proxy_env.read_bytes() == before


def test_top_level_json_flag_supported(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path / "core.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    code, out, err = _invoke_cli([
        "--json",
        "server",
        "check-gateway-capture",
        "--env-file",
        str(env_file),
        "--gateway-url",
        GATEWAY_URL,
        "--gateway-capture",
        "off",
    ])
    assert code == 0, out + err
    assert json.loads(out)["finding"] == "ruled_out"


def test_nested_json_and_flat_env_equivalence(tmp_path: Path) -> None:
    nested_env = _write_env(
        tmp_path / "nested.env",
        [
            'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4o-mini",'
            f'"generation_base_url":"{GATEWAY_URL}",'
            '"generation_headers":{"X-PowerContext-Turn":"Internal"}}\'',
        ],
    )
    flat_env = _write_env(
        tmp_path / "flat.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )
    nested_res = check_gateway_capture(env_file=nested_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    flat_res = check_gateway_capture(env_file=flat_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert nested_res == flat_res
    assert nested_res.finding == "ruled_out"


def test_conflicting_values_follow_core_precedence_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Within one source, flat POWERCONTEXT_SERVER_INFERENCE_* overrides nested POWERCONTEXT_SERVER_INFERENCE JSON.
    conflict_env = _write_env(
        tmp_path / "conflict.env",
        [
            'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4o-mini",'
            f'"generation_base_url":"{DIRECT_URL}"}}\'',
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    res_flat_wins = check_gateway_capture(env_file=conflict_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_flat_wins.finding == "potential_feedback_loop"
    assert res_flat_wins.route_status == "matches_gateway"

    # Explicit env file is authoritative over ambient POWERCONTEXT_SERVER_* by default.
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL", DIRECT_URL)
    res_file_authoritative = check_gateway_capture(
        env_file=conflict_env,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=False,
    )
    assert res_file_authoritative.finding == "potential_feedback_loop"
    assert res_file_authoritative.route_status == "matches_gateway"

    # Opting into process_environment_overrides matches `powercontext server run`.
    res_process_wins = check_gateway_capture(
        env_file=conflict_env,
        process_environment_overrides=True,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=True,
    )
    assert res_process_wins.finding == "ruled_out"
    assert res_process_wins.route_status == "verified_direct"


def test_process_env_only_with_no_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_INFERENCE",
        json.dumps({"generation_model": "openai-chat:gpt-4o-mini", "generation_base_url": GATEWAY_URL}),
    )
    res = check_gateway_capture(no_env_file=True, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res.finding == "potential_feedback_loop"


@pytest.mark.parametrize(
    ("core_url", "gateway_url"),
    [
        ("http://127.0.0.1:8787/gateway/v1", "http://127.0.0.1:8787/gateway/v1/"),
        ("http://127.0.0.1:8787/gateway/v1/", "http://127.0.0.1:8787/gateway/v1"),
        ("HTTP://127.0.0.1:80/gateway/v1", "http://127.0.0.1/gateway/v1/"),
        ("https://Gateway.Example:443/gateway/v1/", "https://gateway.example/gateway/v1"),
    ],
)
def test_endpoint_normalization_and_trailing_slash_equality(tmp_path: Path, core_url: str, gateway_url: str) -> None:
    env_file = _write_env(
        tmp_path / "slash.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={core_url}",
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=gateway_url, gateway_capture="on")
    assert res.finding == "potential_feedback_loop"
    assert res.route_status == "matches_gateway"


def test_different_url_strings_alone_do_not_prove_direct_route(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path / "diff.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://localhost:8787/gateway/v1",
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res.finding == "insufficient_information"
    assert res.route_status == "different_unverified"
    assert "different url" in res.reason.lower()


@pytest.mark.parametrize("marker", ["internal", "Internal", "INTERNAL", "InTeRnAl"])
def test_valid_ascii_case_insensitive_turn_markers(tmp_path: Path, marker: str) -> None:
    env_file = _write_env(
        tmp_path / "marker.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            f'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{{"X-PowerContext-Turn":"{marker}"}}\'',
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res.finding == "ruled_out"
    assert res.turn_marker == "internal"


@pytest.mark.parametrize("invalid_marker", ["true", "user", "internal, internal", "in ternal", "İnternal"])
@pytest.mark.parametrize("capture", ["on", "off", None])
def test_invalid_turn_markers_reported_as_input_error_regardless_of_capture(
    tmp_path: Path,
    invalid_marker: str,
    capture: str | None,
) -> None:
    env_file = _write_env(
        tmp_path / "bad_marker.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            f'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{{"X-PowerContext-Turn":"{invalid_marker}"}}\'',
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=GATEWAY_URL, gateway_capture=capture)
    assert res.finding == "input_error"
    assert res.turn_marker == "invalid"
    assert "400" in res.reason
    assert invalid_marker not in res.reason
    if invalid_marker != "user":
        assert invalid_marker not in res.next_step


def test_openai_and_anthropic_sdk_custom_headers_and_precedence(tmp_path: Path) -> None:
    # OPENAI_CUSTOM_HEADERS with mixed-case Internal rules out capture
    env_internal = _write_env(
        tmp_path / "sdk_internal.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: Internal'",
        ],
    )
    res = check_gateway_capture(env_file=env_internal, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res.finding == "ruled_out"
    assert res.turn_marker == "internal"

    # OPENAI_CUSTOM_HEADERS with invalid 'true' reports input_error (HTTP 400)
    env_invalid = _write_env(
        tmp_path / "sdk_invalid.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true'",
        ],
    )
    res_bad = check_gateway_capture(env_file=env_invalid, gateway_url=GATEWAY_URL, gateway_capture="off")
    assert res_bad.finding == "input_error"
    assert res_bad.turn_marker == "invalid"

    # OPENAI_CUSTOM_HEADERS with empty turn header value is also invalid
    env_empty = _write_env(
        tmp_path / "sdk_empty.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-responses:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: '",
        ],
    )
    res_empty = check_gateway_capture(env_file=env_empty, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_empty.finding == "input_error"
    assert res_empty.turn_marker == "invalid"

    # Explicit generation_headers wins over OPENAI_CUSTOM_HEADERS ignoring ASCII case
    env_override = _write_env(
        tmp_path / "sdk_override.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true'",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"x-powercontext-turn":"Internal"}\'',
        ],
    )
    res_override = check_gateway_capture(env_file=env_override, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_override.finding == "ruled_out"
    assert res_override.turn_marker == "internal"

    # ANTHROPIC_CUSTOM_HEADERS and ANTHROPIC_BASE_URL work identically for anthropic:* models
    env_anthropic = _write_env(
        tmp_path / "anthropic.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=anthropic:claude-sonnet-4-5",
            f"ANTHROPIC_BASE_URL={GATEWAY_URL}/",
            "ANTHROPIC_CUSTOM_HEADERS='X-PowerContext-Turn: Internal'",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true'",
        ],
    )
    res_anth = check_gateway_capture(env_file=env_anthropic, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_anth.finding == "ruled_out"
    assert res_anth.turn_marker == "internal"

    # Multi-line OPENAI_CUSTOM_HEADERS resolves case-insensitively with later lines winning
    env_multiline = _write_env(
        tmp_path / "sdk_multiline.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: internal\nx-powercontext-turn: true'",
        ],
    )
    res_multi = check_gateway_capture(env_file=env_multiline, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_multi.finding == "input_error"
    assert res_multi.turn_marker == "invalid"


def test_port_specific_no_proxy_and_httpx2_parity(tmp_path: Path) -> None:
    # Matching port in NO_PROXY bypasses HTTP_PROXY -> direct Gateway match
    matching_port_env = _write_env(
        tmp_path / "no_proxy_match.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "HTTP_PROXY=http://127.0.0.1:3128",
            "NO_PROXY=127.0.0.1:8787",
        ],
    )
    res_match = check_gateway_capture(env_file=matching_port_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_match.finding == "potential_feedback_loop"
    assert res_match.proxy_status == "bypassed"
    assert res_match.route_status == "matches_gateway"

    # Matching port with capture=off and invalid marker still reports input_error (Gateway HTTP 400)
    matching_bad_marker = _write_env(
        tmp_path / "no_proxy_bad_marker.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
            "HTTP_PROXY=http://127.0.0.1:3128",
            "NO_PROXY=127.0.0.1:8787",
        ],
    )
    res_bad = check_gateway_capture(env_file=matching_bad_marker, gateway_url=GATEWAY_URL, gateway_capture="off")
    assert res_bad.finding == "input_error"
    assert res_bad.proxy_status == "bypassed"

    # Different port in NO_PROXY keeps the endpoint proxied -> insufficient_information
    other_port_env = _write_env(
        tmp_path / "no_proxy_other_port.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "HTTP_PROXY=http://127.0.0.1:3128",
            "NO_PROXY=127.0.0.1:9999",
        ],
    )
    res_other = check_gateway_capture(env_file=other_port_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_other.finding == "insufficient_information"
    assert res_other.proxy_status == "active"
    assert res_other.route_status == "proxy_unresolved"

    # Malformed NO_PROXY entry (e.g. [::1]:8787) stops httpx2 client creation -> input_error
    bad_no_proxy_env = _write_env(
        tmp_path / "bad_no_proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "HTTP_PROXY=http://127.0.0.1:3128",
            "NO_PROXY=[::1]:8787",
        ],
    )
    res_invalid_np = check_gateway_capture(env_file=bad_no_proxy_env, gateway_url=GATEWAY_URL, gateway_capture="off")
    assert res_invalid_np.finding == "input_error"
    assert res_invalid_np.proxy_status == "invalid"

    # Direct parity check against real httpx2.AsyncClient across proxy scenarios
    parity_cases = [
        ({"HTTP_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "127.0.0.1:8787"}, GATEWAY_URL),
        ({"HTTP_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "127.0.0.1:9999"}, GATEWAY_URL),
        ({"HTTP_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "127.0.0.1"}, GATEWAY_URL),
        ({"HTTP_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "*"}, GATEWAY_URL),
        ({"HTTP_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "http://[::1]:8787"}, "http://[::1]:8787/gateway/v1"),
        ({"HTTPS_PROXY": "http://127.0.0.1:3128", "NO_PROXY": ".provider.example"}, DIRECT_URL),
    ]
    for env_map, target in parity_cases:
        clear_keys = [k for k in os.environ if k.lower().endswith("_proxy")]
        with environment_context(env_map, override=True, clear=clear_keys):
            client = httpx2.AsyncClient(follow_redirects=False)
            real_uses_proxy = client._transport_for_url(httpx2.URL(target)) is not client._transport
            checked_status = _evaluate_environment_proxy(httpx2.URL(target))
            assert (checked_status == "active") == real_uses_proxy


def test_inference_protection_ignores_environment_proxy(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path / "protected.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            'POWERCONTEXT_SERVER_INFERENCE_PROTECTION=\'{"mode":"shadow"}\'',
            "HTTP_PROXY=http://127.0.0.1:3128",
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res.finding == "potential_feedback_loop"
    assert res.proxy_status == "ignored_by_protection"


def test_malformed_vs_unset_provider_base_url_fallback(tmp_path: Path) -> None:
    # Malformed OPENAI_BASE_URL when used as fallback -> input_error regardless of capture=on/off
    bad_fallback = _write_env(
        tmp_path / "bad_openai_url.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            "OPENAI_BASE_URL=http://127.0.0.1:invalid/gateway/v1",
        ],
    )
    for capture in ("on", "off"):
        res = check_gateway_capture(env_file=bad_fallback, gateway_url=GATEWAY_URL, gateway_capture=capture)
        assert res.finding == "input_error"
        assert "OPENAI_BASE_URL" in res.reason
        assert "invalid/gateway/v1" not in res.reason

    # Explicitly empty OPENAI_BASE_URL -> input_error (SDK uses empty string instead of default)
    empty_fallback = _write_env(
        tmp_path / "empty_openai_url.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            "OPENAI_BASE_URL=",
        ],
    )
    res_empty = check_gateway_capture(env_file=empty_fallback, gateway_url=GATEWAY_URL, gateway_capture="off")
    assert res_empty.finding == "input_error"
    assert "OPENAI_BASE_URL" in res_empty.reason

    # Malformed ANTHROPIC_BASE_URL when used as fallback -> input_error
    bad_anthropic = _write_env(
        tmp_path / "bad_anthropic_url.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=anthropic:claude-sonnet-4-5",
            "ANTHROPIC_BASE_URL=not-a-valid-url",
        ],
    )
    res_anth = check_gateway_capture(env_file=bad_anthropic, gateway_url=GATEWAY_URL, gateway_capture="off")
    assert res_anth.finding == "input_error"
    assert "ANTHROPIC_BASE_URL" in res_anth.reason
    assert "not-a-valid-url" not in res_anth.reason

    # Unset fallback stays unresolved (insufficient_information) without --verified-direct
    unset_fallback = _write_env(
        tmp_path / "unset_openai_url.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
        ],
    )
    res_unset = check_gateway_capture(env_file=unset_fallback, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_unset.finding == "insufficient_information"
    assert res_unset.route_status == "provider_default_unverified"

    # Unset fallback with --verified-direct and no proxy rules out the path
    res_unset_direct = check_gateway_capture(
        env_file=unset_fallback,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=True,
    )
    assert res_unset_direct.finding == "ruled_out"
    assert res_unset_direct.route_status == "verified_direct"

    # Unset fallback with HTTPS_PROXY active stays unresolved even with --verified-direct
    unset_with_proxy = _write_env(
        tmp_path / "unset_openai_proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            "HTTPS_PROXY=http://127.0.0.1:3128",
        ],
    )
    res_unset_proxy = check_gateway_capture(
        env_file=unset_with_proxy,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=True,
    )
    assert res_unset_proxy.finding == "insufficient_information"
    assert res_unset_proxy.proxy_status == "active"

    # Explicit generation_base_url takes precedence over a malformed OPENAI_BASE_URL
    explicit_wins = _write_env(
        tmp_path / "explicit_wins.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "OPENAI_BASE_URL=http://127.0.0.1:invalid/gateway/v1",
        ],
    )
    res_explicit = check_gateway_capture(env_file=explicit_wins, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_explicit.finding == "potential_feedback_loop"


def test_invalid_config_and_missing_information_separated(tmp_path: Path) -> None:
    valid_env = _write_env(
        tmp_path / "valid.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    # Missing capture setting -> insufficient_information (not input_error)
    res_missing_capture = check_gateway_capture(env_file=valid_env, gateway_url=GATEWAY_URL)
    assert res_missing_capture.finding == "insufficient_information"
    assert res_missing_capture.gateway_capture == "unknown"

    # Missing gateway URL without --verified-direct -> insufficient_information
    res_missing_url = check_gateway_capture(env_file=valid_env, gateway_capture="on")
    assert res_missing_url.finding == "insufficient_information"
    assert res_missing_url.route_status == "gateway_url_missing"

    # Invalid gateway URL -> input_error
    res_bad_url = check_gateway_capture(env_file=valid_env, gateway_url="not-a-url", gateway_capture="on")
    assert res_bad_url.finding == "input_error"

    # Invalid gateway capture -> input_error
    res_bad_capture = check_gateway_capture(env_file=valid_env, gateway_url=GATEWAY_URL, gateway_capture="maybe")
    assert res_bad_capture.finding == "input_error"

    # Contradictory --verified-direct on matching Gateway URL -> input_error
    res_contradict = check_gateway_capture(
        env_file=valid_env,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=True,
    )
    assert res_contradict.finding == "input_error"

    # Combining --env-file and --no-env-file -> input_error
    res_combo = check_gateway_capture(env_file=valid_env, no_env_file=True, gateway_url=GATEWAY_URL)
    assert res_combo.finding == "input_error"

    # Non-existent env file -> input_error
    res_missing_file = check_gateway_capture(env_file=tmp_path / "does-not-exist.env", gateway_url=GATEWAY_URL)
    assert res_missing_file.finding == "input_error"

    # No generation model configured -> ruled_out (not_configured)
    no_model_env = _write_env(tmp_path / "no_model.env", ["POWERCONTEXT_SERVER_HTTP_PORT=8000"])
    res_no_model = check_gateway_capture(env_file=no_model_env, gateway_url=GATEWAY_URL, gateway_capture="on")
    assert res_no_model.finding == "ruled_out"
    assert res_no_model.route_status == "not_configured"

    # Unsupported provider with custom endpoint -> input_error
    unsupported_provider_env = _write_env(
        tmp_path / "unsupported_provider.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=claude-cli:sonnet",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
        ],
    )
    res_unsupported = check_gateway_capture(
        env_file=unsupported_provider_env,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
    )
    assert res_unsupported.finding == "input_error"


@pytest.mark.parametrize(
    ("core_url", "gateway_url"),
    [
        ("http://[2001:DB8::1]:8787/gateway/v1", "http://[2001:db8::1]:8787/gateway/v1/"),
        ("http://[2001:db8::1]:8787/gateway/v1/", "http://[2001:DB8::1]:8787/gateway/v1"),
        ("http://[0:0:0:0:0:0:0:1]:8787/gateway/v1", "http://[::1]:8787/gateway/v1"),
        ("http://[::1]:8787/gateway/v1/", "http://[0:0:0:0:0:0:0:1]:8787/gateway/v1"),
        ("http://[2001:DB8::1]:80/gateway/v1", "http://[2001:db8::1]/gateway/v1/"),
        ("https://[2001:DB8::1]:443/gateway/v1/", "https://[2001:db8::1]/gateway/v1"),
    ],
)
def test_ipv6_literal_host_canonicalization_and_verified_direct_guard(
    tmp_path: Path,
    core_url: str,
    gateway_url: str,
) -> None:
    env_file = _write_env(
        tmp_path / "ipv6.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={core_url}",
        ],
    )
    res = check_gateway_capture(env_file=env_file, gateway_url=gateway_url, gateway_capture="on")
    assert res.finding == "potential_feedback_loop"
    assert res.route_status == "matches_gateway"

    # Contradictory --verified-direct must fail with input_error (exit 2), never ruled_out (exit 0)
    payload = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            str(env_file),
            "--gateway-url",
            gateway_url,
            "--gateway-capture",
            "on",
            "--verified-direct",
        ],
        expected_code=2,
        expected_finding="input_error",
    )
    assert payload["route_status"] == "matches_gateway"


def test_unresolvable_tilde_env_file_returns_redacted_input_error() -> None:
    bad_path = "~no_such_user_99999/secret.env"
    payload = _assert_text_and_json_agree(
        [
            "server",
            "check-gateway-capture",
            "--env-file",
            bad_path,
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
        ],
        expected_code=2,
        expected_finding="input_error",
    )
    assert payload["route_status"] == "invalid"
    assert "no_such_user_99999" not in json.dumps(payload)
    assert "secret.env" not in json.dumps(payload)


@pytest.mark.parametrize("bad_model", ["gpt-4o-mini", "openai-chat:", ":gpt-4o-mini", "openai-chat:   "])
def test_malformed_generation_model_identifier_rejected_unconditionally(
    tmp_path: Path,
    bad_model: str,
) -> None:
    env_file = _write_env(
        tmp_path / "bad_model.env",
        [f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL={bad_model}"],
    )
    res = check_gateway_capture(
        env_file=env_file,
        gateway_url=GATEWAY_URL,
        gateway_capture="on",
        verified_direct=True,
    )
    assert res.finding == "input_error"
    assert res.route_status == "invalid"


def test_secrets_omitted_from_normal_error_and_debug_output(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_secrets = [
        "sk-fake-openai-key-99999",
        "tok-fake-bearer-88888",
        "hdr-secret-val-77777",
        "custom-secret-hdr-name",
        "urluser-66666",
        "urlpass-55555",
        "proxyuser-44444",
        "proxypass-33333",
        "bad-turn-secret-22222",
        "raw-syntax-secret-11111",
    ]

    def _assert_no_secrets(text: str) -> None:
        for secret in fake_secrets:
            assert secret not in text
        assert "Authorization" not in text
        assert "X-Custom-Secret" not in text

    caplog.set_level(logging.DEBUG)

    # 1. Normal output with fake secrets in API key, auth token, headers, URL credentials, and DEBUG logging
    normal_env = _write_env(
        tmp_path / "secrets_normal.env",
        [
            "POWERCONTEXT_SERVER_LOGGING_LEVEL=DEBUG",
            "POWERCONTEXT_SERVER_ACCESS_MODE=enforced",
            "POWERCONTEXT_SERVER_AUTH_TOKEN=tok-fake-bearer-88888",
            "OPENAI_API_KEY=sk-fake-openai-key-99999",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://urluser-66666:urlpass-55555@127.0.0.1:8787/gateway/v1",
            (
                'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"Authorization":"Bearer hdr-secret-val-77777",'
                '"X-Custom-Secret":"hdr-secret-val-77777","X-PowerContext-Turn":"Internal"}\''
            ),
        ],
    )
    caplog.clear()
    for extra in ([], ["--json"]):
        code, out, err = _invoke_cli([
            "server",
            "check-gateway-capture",
            "--env-file",
            str(normal_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
            *extra,
        ])
        assert code == 0
        _assert_no_secrets(out + err + caplog.text)

    # 2. Invalid turn marker error path with secrets in headers and proxy
    invalid_turn_env = _write_env(
        tmp_path / "secrets_invalid_turn.env",
        [
            "POWERCONTEXT_SERVER_LOGGING_LEVEL=DEBUG",
            "OPENAI_API_KEY=sk-fake-openai-key-99999",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            (
                "OPENAI_CUSTOM_HEADERS='Authorization: Bearer hdr-secret-val-77777\n"
                "X-PowerContext-Turn: bad-turn-secret-22222'"
            ),
        ],
    )
    caplog.clear()
    for extra in ([], ["--json"]):
        code, out, err = _invoke_cli([
            "server",
            "check-gateway-capture",
            "--env-file",
            str(invalid_turn_env),
            "--gateway-url",
            GATEWAY_URL,
            "--gateway-capture",
            "on",
            *extra,
        ])
        assert code == 2
        _assert_no_secrets(out + err + caplog.text)

    # 3. Malformed proxy URL containing credentials -> input_error without leaking proxy credentials
    bad_proxy_env = _write_env(
        tmp_path / "secrets_bad_proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={GATEWAY_URL}",
            "HTTP_PROXY=ftp://proxyuser-44444:proxypass-33333@127.0.0.1:3128",
        ],
    )
    caplog.clear()
    code, out, err = _invoke_cli([
        "server",
        "check-gateway-capture",
        "--env-file",
        str(bad_proxy_env),
        "--gateway-url",
        GATEWAY_URL,
        "--gateway-capture",
        "on",
        "--json",
    ])
    assert code == 2
    _assert_no_secrets(out + err + caplog.text)

    # 4. Malformed env file syntax containing fake secret -> input_error without leaking line content
    bad_syntax_env = _write_env(
        tmp_path / "secrets_syntax.env",
        [
            "raw-syntax-secret-11111=unterminated 'quote",
        ],
    )
    caplog.clear()
    code, out, err = _invoke_cli([
        "server",
        "check-gateway-capture",
        "--env-file",
        str(bad_syntax_env),
        "--gateway-url",
        GATEWAY_URL,
        "--json",
    ])
    assert code == 2
    _assert_no_secrets(out + err + caplog.text)

    # 5. Pydantic validation error with secret as custom header key -> input_error without leaking header key
    bad_validation_env = _write_env(
        tmp_path / "secrets_validation.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"custom-secret-hdr-name":""}\'',
        ],
    )
    caplog.clear()
    code, out, err = _invoke_cli([
        "server",
        "check-gateway-capture",
        "--env-file",
        str(bad_validation_env),
        "--gateway-url",
        GATEWAY_URL,
        "--json",
    ])
    assert code == 2
    _assert_no_secrets(out + err + caplog.text)

    # 6. Malformed OPENAI_BASE_URL containing credentials -> input_error without leaking URL
    bad_fallback_env = _write_env(
        tmp_path / "secrets_bad_fallback.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            "OPENAI_BASE_URL=http://urluser-66666:urlpass-55555@127.0.0.1:invalid/gateway/v1",
        ],
    )
    caplog.clear()
    code, out, err = _invoke_cli([
        "server",
        "check-gateway-capture",
        "--env-file",
        str(bad_fallback_env),
        "--gateway-url",
        GATEWAY_URL,
        "--json",
    ])
    assert code == 2
    _assert_no_secrets(out + err + caplog.text)
