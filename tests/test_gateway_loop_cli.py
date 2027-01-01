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
import os
import socket
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.config import app

_GATEWAY = "https://gateway.example/gateway/v1"
_PROVIDER = "https://provider.example/v1"
_MODEL = "openai-chat:fixture-model"
_TURN = "X-PowerContext-Turn"


@pytest.fixture(autouse=True)
def _isolate_deployment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith("POWERCONTEXT_SERVER_") or name.upper() in {
            "OPENAI_BASE_URL",
            "OPENAI_CUSTOM_HEADERS",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "REQUEST_METHOD",
        }:
            monkeypatch.delenv(name)
    # Keep proxy discovery from falling back to machine-wide settings on macOS and Windows.
    monkeypatch.setenv("NO_PROXY", "unused.invalid")
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "unused-home"))

    def unexpected_io(*args: object, **kwargs: object) -> None:
        pytest.fail("The offline check attempted network or database access")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_io)
    monkeypatch.setattr(socket.socket, "connect", unexpected_io)
    monkeypatch.setattr(socket.socket, "bind", unexpected_io)
    monkeypatch.setattr(sqlite3, "connect", unexpected_io)
    monkeypatch.setattr(sqlite3.dbapi2, "connect", unexpected_io)


def _core(url: str = _GATEWAY, headers: dict[str, str] | None = None) -> str:
    return (
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL={_MODEL}\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={url}\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps(headers or {})}'\n"
    )


def _run(env_file: Path, *options: str, code: int, debug: bool = False) -> dict[str, str]:
    """Compare the entire public report and check the original file after each invocation."""
    original = env_file.read_bytes(), env_file.stat().st_mtime_ns
    command = ["check-gateway-loop", "--env-file", str(env_file), *options]
    if debug:
        command.append("--debug")
    outputs = []
    for suffix in ([], ["--json"]):
        result = CliRunner().invoke(app, [*command, *suffix])
        assert result.exit_code == code, result.output
        assert (env_file.read_bytes(), env_file.stat().st_mtime_ns) == original
        assert not (env_file.parent / "unused-home").exists()
        if debug:
            assert "Offline" in result.stderr
        else:
            assert result.stderr == ""
        output = result.stdout + result.stderr
        assert "fixture-" not in output.lower()
        for private in ("Authorization", "POWERCONTEXT_SERVER_INFERENCE", "OPENAI_API_KEY", "Bearer"):
            assert private not in output
        outputs.append(result.stdout)
    text, encoded = outputs
    report = json.loads(encoded)
    assert set(report) == {"finding", "reason", "next_step"}
    assert report["reason"] and report["next_step"]
    assert text.splitlines() == [
        f"Finding    {report['finding']}",
        f"Reason     {report['reason']}",
        f"Next step  {report['next_step']}",
    ]
    return report


@pytest.mark.parametrize(
    ("url", "headers", "capture", "flags", "code", "finding", "reason", "guidance"),
    [
        (_GATEWAY + "/", {}, "on", [], 1, "potential feedback loop", "does not prove", "originating Scope"),
        (_GATEWAY, {_TURN: "internal"}, "on", [], 0, "capture path ruled out", "internal marker", "background"),
        (_GATEWAY, {_TURN.lower(): "Internal"}, "on", [], 0, "capture path ruled out", "internal marker", "background"),
        (_GATEWAY, {_TURN: "true"}, "on", [], 2, "input error", "HTTP 400", "background generation only"),
        (_GATEWAY, {}, "off", [], 0, "capture path ruled out", "explicitly off", "background"),
        (_PROVIDER, {}, "off", [], 0, "capture path ruled out", "explicitly off", "background"),
        (_PROVIDER, {}, "on", ["--verified-direct"], 0, "capture path ruled out", "operator verified", "proxy"),
        (_PROVIDER, {}, "on", [], 3, "insufficient information", "proxy", "Verify the proxy destination"),
    ],
)
def test_background_route_report(
    tmp_path: Path,
    url: str,
    headers: dict[str, str],
    capture: str,
    flags: list[str],
    code: int,
    finding: str,
    reason: str,
    guidance: str,
) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(_core(url, headers), encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", capture, *flags, code=code)
    assert report["finding"] == finding
    assert reason in report["reason"]
    assert guidance in report["next_step"]


def test_flat_and_nested_settings_use_core_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / "core.env"
    options = ["--gateway-base-url", _GATEWAY + "/", "--capture", "on"]
    headers = {_TURN: "INTERNAL"}
    nested = {"generation_model": _MODEL, "generation_base_url": _GATEWAY, "generation_headers": headers}
    env_file.write_text(f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(nested)}'\n", encoding="utf-8")
    expected = _run(env_file, *options, code=0)
    env_file.write_text(_core(headers=headers), encoding="utf-8")
    assert _run(env_file, *options, code=0) == expected

    nested["generation_base_url"] = _PROVIDER
    env_file.write_text(
        f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(nested)}'\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={_GATEWAY}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL", _PROVIDER)
    assert _run(env_file, *options, code=0) == expected
    assert _run(env_file, *options, "--process-env-overrides", code=3)["finding"] == "insufficient information"
    assert os.environ["POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL"] == _PROVIDER


def test_only_topic_generation_route_and_headers_count(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(
        _core()
        + f"POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL={_PROVIDER}\n"
        + f"""POWERCONTEXT_SERVER_INFERENCE_RERANK_HEADERS='{{"{_TURN}":"internal"}}'\n""",
        encoding="utf-8",
    )
    assert (
        _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=1)["finding"]
        == "potential feedback loop"
    )


@pytest.mark.parametrize(
    "marker", ["true", "internal,internal", " internal", "\N{LATIN SMALL LETTER DOTLESS I}nternal"]
)
def test_invalid_marker_precedes_capture_state(tmp_path: Path, marker: str) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(_core(headers={_TURN: marker}), encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "off", code=2)
    assert report["finding"] == "input error"
    assert "HTTP 400" in report["reason"]
    assert "single X-PowerContext-Turn" in report["next_step"]


def test_verified_direct_cannot_override_gateway_match(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(_core(), encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", _GATEWAY + "/", "--verified-direct", code=2)
    assert report["finding"] == "input error"
    assert "contradicting" in report["reason"]


@pytest.mark.parametrize(
    ("document", "options", "guidance"),
    [
        ("", ["--gateway-base-url", _GATEWAY], "generation model"),
        (f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL={_MODEL}", ["--gateway-base-url", _GATEWAY], "base URL"),
        (_core(), ["--capture", "on"], "Gateway model base URL"),
        (_core() + "PC_GATEWAY_SEDIMENT=off\n", ["--gateway-base-url", _GATEWAY], "PC_GATEWAY_SEDIMENT"),
        (_core(), ["--gateway-base-url", _GATEWAY, "--capture", "unknown"], "PC_GATEWAY_SEDIMENT"),
        (_core(_PROVIDER, {_TURN: "true"}), ["--gateway-base-url", _GATEWAY], "proxy"),
        (_core().replace("openai-chat:", "anthropic:"), ["--gateway-base-url", _GATEWAY], "protocol"),
    ],
)
def test_missing_information_is_actionable(tmp_path: Path, document: str, options: list[str], guidance: str) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(document, encoding="utf-8")
    report = _run(env_file, *options, code=3)
    assert report["finding"] == "insufficient information"
    assert guidance in report["next_step"]


@pytest.mark.parametrize(
    ("document", "options"),
    [
        ("fixture-bad assignment", []),
        ("POWERCONTEXT_SERVER_INFERENCE='{\"fixture-private-key\":'", []),
        (_core("fixture-invalid-url"), []),
        (_core() + "POWERCONTEXT_SERVER_HTTP_PORT=fixture-bad-port", []),
        (_core() + "POWERCONTEXT_SERVER_WORKSPACE='~fixture-unknown-account/fixture-private'", []),
        (_core(headers={_TURN: ""}), []),
        (_core(headers={_TURN: "true"}).replace('"true"', "true"), []),
        (_core(headers={_TURN: "internal", _TURN.upper(): "internal"}), []),
        (_core(), ["--gateway-base-url", "fixture-bad-gateway"]),
        (_core(), ["--capture", "fixture-bad-capture"]),
    ],
)
def test_invalid_input_is_separate_and_redacted(tmp_path: Path, document: str, options: list[str]) -> None:
    env_file = tmp_path / "fixture-private.env"
    env_file.write_text(document, encoding="utf-8")
    assert _run(env_file, *options, code=2, debug=True)["finding"] == "input error"


@pytest.mark.parametrize("marker, code", [(None, 1), ("Internal", 0), ("fixture-invalid", 2)])
@pytest.mark.parametrize("debug", [False, True])
def test_credentials_headers_and_configuration_stay_private(
    tmp_path: Path, marker: str | None, code: int, debug: bool
) -> None:
    url = "https://fixture-user:fixture-password@fixture-host.example/fixture-path?key=fixture-query"
    headers = {"Authorization": "Bearer fixture-key", "X-Fixture-Private": "fixture-private-value"}
    if marker is not None:
        headers[_TURN] = marker
    env_file = tmp_path / "fixture-private.env"
    env_file.write_text(_core(url, headers) + "OPENAI_API_KEY=fixture-provider-key\n", encoding="utf-8")
    _run(env_file, "--gateway-base-url", url, "--capture", "on", code=code, debug=debug)


def test_openai_environment_fallback_respects_explicit_generation_settings(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    sdk = f"OPENAI_BASE_URL={_GATEWAY}\nOPENAI_CUSTOM_HEADERS='{_TURN}: Internal'\n"
    env_file.write_text(
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-responses:fixture-model\n{sdk}", encoding="utf-8"
    )
    options = ["--gateway-base-url", _GATEWAY]
    assert _run(env_file, *options, code=0)["finding"] == "capture path ruled out"
    env_file.write_text(_core(_PROVIDER) + sdk, encoding="utf-8")
    assert _run(env_file, *options, code=3)["finding"] == "insufficient information"
    env_file.write_text(_core(headers={_TURN: "true"}) + sdk, encoding="utf-8")
    assert "HTTP 400" in _run(env_file, *options, code=2)["reason"]


def test_generation_marker_overrides_sdk_header_with_different_case(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(
        _core(headers={_TURN: "Internal"}) + "OPENAI_CUSTOM_HEADERS='x-powercontext-turn: true'\n", encoding="utf-8"
    )
    assert (
        _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=0)["finding"] == "capture path ruled out"
    )


@pytest.mark.parametrize(
    "destination", [_GATEWAY + "/alias", _GATEWAY + "?channel=fixture-provider", _GATEWAY.replace("https:", "http:")]
)
def test_distinct_destinations_do_not_prove_bypass(tmp_path: Path, destination: str) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(_core(destination), encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=3)
    assert report["finding"] == "insufficient information"
    assert "proxy" in report["next_step"]


@pytest.mark.parametrize(
    ("proxy_settings", "proxied"),
    [
        ("HTTP_PROXY=http://fixture-user:fixture-private@127.0.0.1:9000\nNO_PROXY=127.0.0.1:8989", True),
        ("HTTP_PROXY=http://127.0.0.1:9000\nNO_PROXY=127.0.0.1:8787", False),
        ("HTTP_PROXY=http://127.0.0.1:9000\nNO_PROXY=127.0.0.1", False),
        ("ALL_PROXY=http://127.0.0.1:9000", True),
        ("http_proxy=http://127.0.0.1:9000\nno_proxy=*", False),
        ("HTTPS_PROXY=http://127.0.0.1:9000", False),
    ],
    ids=["wrong-port", "same-port", "full-host", "all-proxy", "wildcard", "wrong-scheme"],
)
def test_matching_gateway_depends_on_the_sdk_proxy_route(tmp_path: Path, proxy_settings: str, proxied: bool) -> None:
    gateway = "http://127.0.0.1:8787/gateway/v1"
    env_file = tmp_path / "core.env"
    env_file.write_text(_core(gateway + "/") + proxy_settings, encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", gateway, "--capture", "on", code=3 if proxied else 1, debug=True)
    if proxied:
        assert report["finding"] == "insufficient information"
        assert "proxy" in report["reason"]
        assert "NO_PROXY" in report["next_step"]
        assert "forward" in report["next_step"]
        assert "127.0.0.1" not in json.dumps(report)
    else:
        assert report["finding"] == "potential feedback loop"


def test_process_proxy_and_file_bypass_follow_core_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://fixture-private.example:9000")
    monkeypatch.setenv("NO_PROXY", "unrelated.example")
    env_file = tmp_path / "core.env"
    env_file.write_text(_core() + "NO_PROXY=other.example,.example\n", encoding="utf-8")
    options = ["--gateway-base-url", _GATEWAY, "--capture", "on"]
    assert _run(env_file, *options, code=1)["finding"] == "potential feedback loop"
    assert _run(env_file, *options, "--process-env-overrides", code=3)["finding"] == "insufficient information"
    assert os.environ["NO_PROXY"] == "unrelated.example"


def test_unresolved_proxy_cannot_establish_gateway_header_rejection(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(
        _core(headers={_TURN: "true"}) + "https_proxy=http://fixture-proxy.example:9000", encoding="utf-8"
    )
    report = _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=3)
    assert report["finding"] == "insufficient information"
    assert "HTTP 400" not in report["reason"]
    assert (
        _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "off", code=0)["finding"]
        == "capture path ruled out"
    )


def test_protected_generation_uses_its_own_transport(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(
        _core()
        + """POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{"mode":"shadow"}'\nHTTPS_PROXY=http://fixture-proxy.example:9000""",
        encoding="utf-8",
    )
    assert (
        _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=1)["finding"]
        == "potential feedback loop"
    )


@pytest.mark.parametrize(
    "proxy_settings",
    ["HTTPS_PROXY=http://fixture-private@127.0.0.1:bad", "NO_PROXY=fixture-private.example:bad"],
    ids=["invalid-proxy", "invalid-bypass"],
)
def test_bad_proxy_configuration_is_redacted(tmp_path: Path, proxy_settings: str) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(_core() + proxy_settings, encoding="utf-8")
    report = _run(env_file, "--gateway-base-url", _GATEWAY, "--capture", "on", code=2, debug=True)
    assert report["finding"] == "input error"
    assert "proxy" in report["reason"]
