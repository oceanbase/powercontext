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

"""Behavior tests for scripts/check_gateway_capture_loop.py."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import check_gateway_capture_loop as checker
import pytest

_FAKE_API_KEY = "sk-fake-super-sentinel-token-0001"
_FAKE_HEADER_VALUE = "Bearer fake-header-sentinel-value-0002"
_FAKE_URL_VALUE = "fake-url-sentinel-0003"
_FAKE_QUERY_VALUE = "fake-query-sentinel-0004"
_FAKE_PROXY_VALUE = "fake-proxy-sentinel-0005"
_FAKE_SECRETS = (_FAKE_API_KEY, _FAKE_HEADER_VALUE, _FAKE_URL_VALUE, _FAKE_QUERY_VALUE, _FAKE_PROXY_VALUE)


@pytest.fixture(autouse=True)
def _clear_ambient_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(name)


def _write_env_file(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_text_fields(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        key, _, value = line.partition(": ")
        parsed[key] = value
    return parsed


def _assert_text_and_json_agree(
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    *,
    expected_finding: str,
    expected_exit: int,
) -> tuple[str, dict[str, Any]]:
    text_code = checker.main([*args, "--format", "text"])
    text_out = capsys.readouterr().out
    json_code = checker.main([*args, "--format", "json"])
    json_out = capsys.readouterr().out
    assert text_code == json_code == expected_exit
    payload = json.loads(json_out)
    text_fields = _parse_text_fields(text_out)
    assert payload["finding"] == expected_finding
    assert text_fields["Finding"] == payload["finding"]
    assert text_fields["Reason"] == payload["reason"]
    assert text_fields["Next step"] == payload["next_step"]
    assert text_fields["Scope"] == payload["scope"]
    assert (
        "ordinary user traffic" in payload["next_step"]
        or "direct" in payload["reason"]
        or expected_finding
        in {
            "invalid_configuration",
            "invalid_input",
            "insufficient_information",
            "ruled_out",
        }
    )
    return text_out, payload


def _assert_no_secrets(output: str) -> None:
    for secret in _FAKE_SECRETS:
        assert secret not in output


def test_nested_json_and_flat_env_produce_identical_reports() -> None:
    nested = {
        "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
            "generation_model": "openai:gpt-4o-mini",
            "generation_base_url": "https://gateway.example/v1/",
            "generation_headers": {"X-PowerContext-Turn": "internal"},
        })
    }
    flat = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1/",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": "internal"}),
    }
    nested_report = checker.evaluate_gateway_capture_loop(
        environment=nested,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
    )
    flat_report = checker.evaluate_gateway_capture_loop(
        environment=flat,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
    )
    assert nested_report.to_dict() == flat_report.to_dict()
    assert nested_report.finding == "ruled_out"
    assert nested_report.checks.turn_header_status == "valid_internal"


def test_conflicting_nested_and_flat_env_follows_core_precedence() -> None:
    env = {
        "POWERCONTEXT_SERVER_INFERENCE": json.dumps({
            "generation_model": "openai:gpt-4o-mini",
            "generation_base_url": "https://direct.example/v1",
            "generation_headers": {"Authorization": _FAKE_HEADER_VALUE},
        }),
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1",
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=env,
        gateway_url="https://gateway.example/v1/",
        gateway_capture="enabled",
    )
    assert report.finding == "potential_feedback_loop"
    assert report.checks.effective_endpoint == "https://gateway.example/v1"
    assert report.checks.route_status == "matches_gateway"
    _assert_no_secrets(json.dumps(report.to_dict()))


def test_env_file_authority_vs_process_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = _write_env_file(
        tmp_path / "core.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://gateway.example/v1",
        ],
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL", "https://other.example/v1")

    authoritative = checker.evaluate_gateway_capture_loop(
        env_file=env_file,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
    )
    assert authoritative.finding == "potential_feedback_loop"
    assert authoritative.checks.precedence == "env_file_authoritative"

    overridden = checker.evaluate_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=True,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
    )
    assert overridden.finding == "insufficient_information"
    assert overridden.checks.precedence == "process_env_overrides"
    assert overridden.checks.route_status == "differs_unverified"


def test_trailing_slash_equality_and_absent_marker(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = _write_env_file(
        tmp_path / "absent.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://gateway.example/v1/",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps({'Authorization': _FAKE_HEADER_VALUE})}'",
        ],
    )
    before = _sha256(env_file)
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "https://GATEWAY.example:443/v1",
            "--gateway-capture",
            "enabled",
        ],
        expected_finding="potential_feedback_loop",
        expected_exit=1,
    )
    assert _sha256(env_file) == before
    assert "cannot establish that a loop occurred" in str(payload["reason"])
    assert "verify the target scope" in str(payload["next_step"]).lower()
    assert "never on ordinary user traffic" in str(payload["next_step"]).lower()
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))


@pytest.mark.parametrize("marker", ["internal", "Internal", "INTERNAL"])
def test_valid_internal_marker_case_insensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], marker: str
) -> None:
    env_file = _write_env_file(
        tmp_path / f"valid-{marker}.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://gateway.example/v1",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps({'X-PowerContext-Turn': marker})}'",
        ],
    )
    before = _sha256(env_file)
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        ["--env-file", str(env_file), "--gateway-url", "https://gateway.example/v1/", "--gateway-capture", "enabled"],
        expected_finding="ruled_out",
        expected_exit=0,
    )
    assert _sha256(env_file) == before
    assert payload["checks"]["turn_header_status"] == "valid_internal"
    _assert_no_secrets(text_out)


@pytest.mark.parametrize(
    "bad_marker",
    ["true", "user", "in ternal", "internal ", "internal,user", "intérnal", "x" * 257],
)
def test_invalid_turn_header_on_gateway_route_is_input_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_marker: str
) -> None:
    env_file = _write_env_file(
        tmp_path / "bad-marker.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://gateway.example/v1",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps({'X-PowerContext-Turn': bad_marker})}'",
        ],
    )
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        ["--env-file", str(env_file), "--gateway-url", "https://gateway.example/v1", "--gateway-capture", "enabled"],
        expected_finding="invalid_input",
        expected_exit=2,
    )
    assert payload["checks"]["gateway_http_status"] == 400
    assert "HTTP 400" in str(payload["reason"])
    if bad_marker not in {"true", "user"}:
        assert bad_marker not in text_out
        assert bad_marker not in json.dumps(payload)


def test_disabled_capture_rules_out_checked_route(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = _write_env_file(
        tmp_path / "disabled.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://gateway.example/v1",
        ],
    )
    before = _sha256(env_file)
    _, payload = _assert_text_and_json_agree(
        capsys,
        ["--env-file", str(env_file), "--gateway-url", "https://gateway.example/v1", "--gateway-capture", "disabled"],
        expected_finding="ruled_out",
        expected_exit=0,
    )
    assert _sha256(env_file) == before
    assert "checked route" in str(payload["reason"])


def test_differing_url_requires_verification_for_direct_route(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = _write_env_file(
        tmp_path / "direct.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://provider.example/v1",
        ],
    )
    _, unverified = _assert_text_and_json_agree(
        capsys,
        ["--env-file", str(env_file), "--gateway-url", "https://gateway.example/v1", "--gateway-capture", "enabled"],
        expected_finding="insufficient_information",
        expected_exit=3,
    )
    assert unverified["checks"]["route_status"] == "differs_unverified"

    _, verified = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "https://gateway.example/v1",
            "--gateway-capture",
            "enabled",
            "--verified-direct",
        ],
        expected_finding="ruled_out",
        expected_exit=0,
    )
    assert verified["checks"]["route_status"] == "verified_direct"


def test_verified_direct_contradicting_matching_url_is_input_error() -> None:
    env = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1",
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=env,
        gateway_url="https://gateway.example/v1/",
        gateway_capture="enabled",
        verified_direct=True,
    )
    assert report.finding == "invalid_input"


def test_proxy_env_and_proxy_flag_report_insufficient_information(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = _write_env_file(
        tmp_path / "proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://provider.example/v1",
            f"HTTPS_PROXY=http://proxy-user:{_FAKE_PROXY_VALUE}@proxy.internal:8080",
        ],
    )
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "https://gateway.example/v1",
            "--gateway-capture",
            "enabled",
            "--debug",
        ],
        expected_finding="insufficient_information",
        expected_exit=3,
    )
    assert payload["checks"]["route_status"] == "proxy_unresolved"
    assert payload["checks"]["proxy_env_vars_present"] == ["HTTPS_PROXY"]
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))

    flag_report = checker.evaluate_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1",
        },
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
        proxy_configured=True,
    )
    assert flag_report.finding == "insufficient_information"
    assert flag_report.checks.route_status == "proxy_unresolved"


@pytest.mark.parametrize(
    ("upper", "lower", "finding", "exit_code"),
    [
        ("127.0.0.1", "unrelated.example", "insufficient_information", 3),
        ("unrelated.example", "127.0.0.1", "potential_feedback_loop", 1),
        ("127.0.0.1", "", "insufficient_information", 3),
    ],
)
def test_lowercase_no_proxy_takes_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    upper: str,
    lower: str,
    finding: str,
    exit_code: int,
) -> None:
    endpoint = "http://127.0.0.1:8787/v1"
    env_file = _write_env_file(
        tmp_path / "proxy.env",
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={endpoint}",
            "HTTP_PROXY=http://127.0.0.1:8080",
        ],
    )
    monkeypatch.setenv("NO_PROXY", upper)
    monkeypatch.setenv("no_proxy", lower)
    _assert_text_and_json_agree(
        capsys,
        ["--env-file", str(env_file), "--gateway-url", endpoint, "--gateway-capture", "enabled"],
        expected_finding=finding,
        expected_exit=exit_code,
    )


@pytest.mark.parametrize(
    ("scheme", "proxies", "expected"),
    [
        ("http", {"HTTP_PROXY": True, "http_proxy": False}, None),
        ("http", {"HTTP_PROXY": True, "http_proxy": True}, "http_proxy"),
        ("https", {"HTTPS_PROXY": True, "https_proxy": False}, None),
        ("https", {"HTTPS_PROXY": True, "ALL_PROXY": True}, "HTTPS_PROXY"),
        ("http", {"HTTP_PROXY": True, "http_proxy": False, "ALL_PROXY": True}, "ALL_PROXY"),
        ("http", {"ALL_PROXY": True, "all_proxy": False}, None),
        ("https", {"ALL_PROXY": True, "all_proxy": True}, "all_proxy"),
    ],
)
def test_only_effective_proxy_affects_gateway_route(
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
    proxies: dict[str, bool],
    expected: str | None,
) -> None:
    endpoint = f"{scheme}://127.0.0.1:8787/v1"
    for name, enabled in proxies.items():
        monkeypatch.setenv(name, "http://127.0.0.1:8080" if enabled else "")
    report = checker.evaluate_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": endpoint,
        },
        gateway_url=endpoint,
        gateway_capture="enabled",
    )
    if expected is None:
        assert report.finding == "potential_feedback_loop"
        assert report.checks.proxy_env_vars_present == ()
    else:
        assert report.finding == "insufficient_information"
        expected_name = expected.upper() if os.name == "nt" else expected
        assert report.checks.proxy_env_vars_present == (expected_name,)


def test_no_proxy_bypasses_matching_host() -> None:
    env = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1",
        "HTTPS_PROXY": f"http://user:{_FAKE_PROXY_VALUE}@proxy.internal:8080",
        "NO_PROXY": ".example",
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=env,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
    )
    assert report.finding == "potential_feedback_loop"
    assert report.checks.proxy_env_vars_present == ()


@pytest.mark.parametrize(
    ("entry", "host", "uses_proxy"),
    [
        (".localhost", "localhost", True),
        (".localhost", "sub.localhost", False),
        ("localhost", "localhost", False),
        ("localhost", "sub.localhost", True),
        (".example.org", "example.org", True),
        ("example.org", "example.org", False),
        (".example.org", "gateway.example.org", False),
        (".example.org", "notexample.org", True),
    ],
)
def test_no_proxy_domain_boundaries(entry: str, host: str, uses_proxy: bool) -> None:
    endpoint = f"https://{host}/v1"
    report = checker.evaluate_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": endpoint,
            "HTTPS_PROXY": f"http://user:{_FAKE_PROXY_VALUE}@proxy.internal:8080",
            "NO_PROXY": entry,
        },
        gateway_url=endpoint,
        gateway_capture="enabled",
    )
    if uses_proxy:
        assert report.finding == "insufficient_information"
        assert report.checks.route_status == "proxy_unresolved"
        assert report.checks.proxy_env_vars_present == ("HTTPS_PROXY",)
    else:
        assert report.finding == "potential_feedback_loop"
        assert report.checks.proxy_env_vars_present == ()


def test_sdk_base_url_env_fallback_detects_gateway() -> None:
    env = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
        "OPENAI_BASE_URL": "https://gateway.example/v1/",
        "OPENAI_API_KEY": _FAKE_API_KEY,
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=env,
        gateway_url="https://gateway.example/v1",
        gateway_capture="enabled",
        debug=True,
    )
    assert report.finding == "potential_feedback_loop"
    assert report.checks.generation_endpoint_source == "openai_base_url_env"
    _assert_no_secrets(json.dumps(report.to_dict()))


def test_invalid_core_config_is_separate_from_missing_info_and_redacts_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = _write_env_file(
        tmp_path / "invalid.env",
        [
            f"OPENAI_API_KEY={_FAKE_API_KEY}",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://user:{_FAKE_URL_VALUE}@gateway.example/v1?key={_FAKE_QUERY_VALUE}",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps({'Authorization': _FAKE_HEADER_VALUE})}'",
        ],
    )
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "https://gateway.example/v1",
            "--gateway-capture",
            "enabled",
            "--debug",
        ],
        expected_finding="invalid_configuration",
        expected_exit=2,
    )
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))

    missing_gateway = checker.evaluate_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4o-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://gateway.example/v1",
        },
        gateway_capture="enabled",
    )
    assert missing_gateway.finding == "insufficient_information"


def test_redacts_secrets_in_normal_error_and_debug_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = _write_env_file(
        tmp_path / "secrets.env",
        [
            f"OPENAI_API_KEY={_FAKE_API_KEY}",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:gpt-4o-mini",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://user:{_FAKE_URL_VALUE}@gateway.example/v1?api_key={_FAKE_QUERY_VALUE}",
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps({'Authorization': _FAKE_HEADER_VALUE, 'X-PowerContext-Turn': 'true'})}'",
        ],
    )
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            f"https://user:{_FAKE_URL_VALUE}@gateway.example/v1?api_key={_FAKE_QUERY_VALUE}",
            "--gateway-capture",
            "enabled",
            "--debug",
        ],
        expected_finding="invalid_input",
        expected_exit=2,
    )
    assert payload["checks"]["effective_endpoint"] == "https://gateway.example/v1"
    assert payload["checks"]["effective_endpoint_had_sensitive_parts"] is True
    assert "Authorization" not in text_out
    assert "Authorization" not in json.dumps(payload)
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))


@pytest.mark.parametrize(
    ("model", "url_var", "headers_var"),
    [
        ("openai-chat:gpt-4o-mini", "OPENAI_BASE_URL", "OPENAI_CUSTOM_HEADERS"),
        ("anthropic:tiny-generator", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS"),
    ],
)
def test_invalid_sdk_fallback_url_is_configuration_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    model: str,
    url_var: str,
    headers_var: str,
) -> None:
    env_file = _write_env_file(
        tmp_path / "invalid-fallback.env",
        [
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL={model}",
            f"{url_var}=http://user:{_FAKE_URL_VALUE}@127.0.0.1:invalid/gateway/v1?q={_FAKE_QUERY_VALUE}",
            f"{headers_var}='Authorization: {_FAKE_HEADER_VALUE}'",
        ],
    )
    before = _sha256(env_file)
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "http://127.0.0.1:9000/gateway/v1",
            "--gateway-capture",
            "enabled",
            "--verified-direct",
            "--debug",
        ],
        expected_finding="invalid_configuration",
        expected_exit=2,
    )
    assert payload["checks"]["error_fields"] == [url_var]
    assert payload["checks"]["generation_endpoint_source"] == url_var.lower() + "_env"
    assert payload["checks"]["effective_endpoint"] is None
    assert payload["checks"]["route_status"] == "unknown"
    assert _sha256(env_file) == before
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))

    report = checker.evaluate_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": model,
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:9000/gateway/v1",
            url_var: "http://127.0.0.1:invalid",
        },
        gateway_url="http://127.0.0.1:9000/gateway/v1",
        gateway_capture="enabled",
    )
    assert report.finding == "potential_feedback_loop"
    assert report.checks.generation_endpoint_source == "generation_base_url"


@pytest.mark.parametrize(
    ("model", "headers_var"),
    [
        ("openai-chat:gpt-4o-mini", "OPENAI_CUSTOM_HEADERS"),
        ("anthropic:tiny-generator", "ANTHROPIC_CUSTOM_HEADERS"),
    ],
)
def test_sdk_ambient_header_cli_uses_effective_environment(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    model: str,
    headers_var: str,
) -> None:
    env_file = _write_env_file(
        tmp_path / "sdk-headers.env",
        [
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL={model}",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:9000/gateway/v1",
            f"{headers_var}='X-PowerContext-Turn: Internal'",
            f"OPENAI_API_KEY={_FAKE_API_KEY}",
        ],
    )
    before = _sha256(env_file)
    text_out, payload = _assert_text_and_json_agree(
        capsys,
        [
            "--env-file",
            str(env_file),
            "--gateway-url",
            "http://127.0.0.1:9000/gateway/v1",
            "--gateway-capture",
            "enabled",
            "--debug",
        ],
        expected_finding="ruled_out",
        expected_exit=0,
    )
    assert payload["checks"]["turn_header_status"] == "valid_internal"
    assert _sha256(env_file) == before
    _assert_no_secrets(text_out)
    _assert_no_secrets(json.dumps(payload))


@pytest.mark.parametrize(
    ("model", "headers_var"),
    [
        ("openai-chat:gpt-4o-mini", "OPENAI_CUSTOM_HEADERS"),
        ("anthropic:tiny-generator", "ANTHROPIC_CUSTOM_HEADERS"),
    ],
)
@pytest.mark.parametrize(
    ("ambient", "core", "expected"),
    [
        ("X-PowerContext-Turn: Internal", {}, "Internal"),
        ("X-PowerContext-Turn: user", {"X-PowerContext-Turn": "internal"}, "internal"),
        ("X-PowerContext-Turn: user", {"x-powercontext-turn": "internal"}, "internal"),
        ("X-PowerContext-Turn: internal", {"X-POWERCONTEXT-TURN": "user"}, "user"),
        ("X-PowerContext-Turn: internal\nx-powercontext-turn: user", {"X-PowerContext-Turn": "internal"}, "user"),
        ("ignored line\n x-powercontext-turn : Internal \nAuthorization: fake-credential", {}, "Internal"),
    ],
)
def test_sdk_marker_matches_actual_loopback_request(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    headers_var: str,
    ambient: str,
    core: dict[str, str],
    expected: str,
) -> None:
    """Compare the pure offline check with the SDK's actual HTTP header folding."""
    import asyncio
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx2
    from anthropic import AsyncAnthropic
    from openai import AsyncOpenAI

    observed: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            observed.append(self.headers.get_all("X-PowerContext-Turn") or [])
            payload = b'{"object":"list","data":[],"has_more":false}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    # Ensure only fixture credentials and the loopback listener are used.
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", ambient if headers_var == "OPENAI_CUSTOM_HEADERS" else "")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", ambient if headers_var == "ANTHROPIC_CUSTOM_HEADERS" else "")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    env = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": model,
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": url,
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps(core),
        headers_var: ambient,
    }
    report = checker.evaluate_gateway_capture_loop(environment=env, gateway_url=url, gateway_capture="enabled")

    async def request() -> None:
        # Explicit synthetic API key and proxy-free transport, no model calls.
        async with httpx2.AsyncClient(trust_env=False) as transport:
            if headers_var == "OPENAI_CUSTOM_HEADERS":
                async with AsyncOpenAI(
                    base_url=url, api_key="fixture", default_headers=core, http_client=transport
                ) as sdk:
                    await sdk.models.list()
            else:
                async with AsyncAnthropic(
                    base_url=url, api_key="fixture", default_headers=core, http_client=transport
                ) as sdk:
                    await sdk.models.list()

    try:
        asyncio.run(request())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert observed == [[expected]]
    assert report.checks.turn_header_status == ("valid_internal" if expected.lower() == "internal" else "invalid")
    assert report.finding == ("ruled_out" if expected.lower() == "internal" else "invalid_input")
    assert "fake-credential" not in json.dumps(report.to_dict())


def test_no_proxy_matches_httpx_scheme_and_default_port_rules() -> None:
    """Scheme-qualified NO_PROXY follows HTTPX, including implicit default ports."""
    assert checker._matches_no_proxy_entry(
        "127.0.0.1", None, "http://127.0.0.1:80", scheme="http"
    ) is True
    assert checker._matches_no_proxy_entry(
        "127.0.0.1", None, "http://127.0.0.1", scheme="http"
    ) is True
    assert checker._matches_no_proxy_entry(
        "127.0.0.1", 8787, "http://127.0.0.1:8787", scheme="http"
    ) is True
    assert checker._matches_no_proxy_entry(
        "127.0.0.1", 8787, "https://127.0.0.1:8787", scheme="http"
    ) is False
    assert checker._matches_no_proxy_entry(
        "127.0.0.1", 8787, "127.0.0.1", scheme="http"
    ) is True
    assert checker._matches_no_proxy_entry(
        "gateway.example.org", None, "https://example.org", scheme="https"
    ) is False
    assert checker._matches_no_proxy_entry(
        "gateway.example.org", None, "https://gateway.example.org:443", scheme="https"
    ) is True


def test_azure_endpoint_and_openai_custom_header_are_resolved() -> None:
    environment = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4o-mini",
        "AZURE_OPENAI_ENDPOINT": "http://127.0.0.1:8787/gateway/v1",
        "OPENAI_BASE_URL": "https://unrelated.example/v1",
        "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=environment,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="enabled",
    )
    assert report.finding == "ruled_out"
    assert report.checks.generation_endpoint_source == "azure_openai_endpoint_env"
    assert report.checks.turn_header_status == "valid_internal"


def test_lowercase_no_proxy_precedence_reports_unresolved_route() -> None:
    environment = {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4o-mini",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        "HTTP_PROXY": "http://proxy.invalid:8080",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "unrelated.example",
    }
    report = checker.evaluate_gateway_capture_loop(
        environment=environment,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="enabled",
    )
    assert report.finding == "insufficient_information"
    assert report.checks.route_status == "proxy_unresolved"
