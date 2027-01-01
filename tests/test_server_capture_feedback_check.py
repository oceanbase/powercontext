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

"""Behavior of ``powercontext server check-gateway-capture`` with synthetic Core configurations."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.server.cli import app

GATEWAY = "https://gateway.example/gateway/v1"
OTHER = "https://models.example/v1"
SECRET = "FAKE-SECRET-7f3c"  # noqa: S105 - a canary that output must never contain
MODEL = "openai-chat:canary-model"
PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
# Output may name settings and classifications; it must never contain these configured values.
PRIVATE = (SECRET, "Bearer", "Authorization", "gateway.example", "models.example", "canary-model", "proxy.example")
TEXT_LABELS = {
    "Checked route": "checked_route",
    "Finding": "finding",
    "Reason": "reason",
    "Next step": "next_step",
    "Route": "route",
    "Route basis": "route_basis",
    "Turn marker": "turn_marker",
    "Gateway capture": "capture",
}


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from a known proxy environment; a non-empty NO_PROXY also hides platform proxy settings."""

    for name in PROXY_NAMES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost.invalid")
    monkeypatch.setenv("no_proxy", "localhost.invalid")
    for name in ("OPENAI_BASE_URL", "OPENAI_CUSTOM_HEADERS", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the check resolves a host or opens a connection."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the check must stay offline")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


def flat(endpoint: str | None = GATEWAY, marker: str | None = None, *, model: str | None = MODEL) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {SECRET}"}
    if marker is not None:
        headers["X-PowerContext-Turn"] = marker
    values: dict[str, str] = {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps(headers)}
    if model is not None:
        values["POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL"] = model
    if endpoint is not None:
        values["POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL"] = endpoint
    return values


def nested(endpoint: str | None = GATEWAY, marker: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {SECRET}"}
    if marker is not None:
        headers["X-PowerContext-Turn"] = marker
    inference = {"generation_model": MODEL, "generation_headers": headers}
    if endpoint is not None:
        inference["generation_base_url"] = endpoint
    return {"POWERCONTEXT_SERVER_INFERENCE": json.dumps(inference)}


def write_env(path: Path, values: dict[str, str]) -> Path:
    path.write_text("".join(f"{name}='{value}'\n" for name, value in values.items()), encoding="utf-8")
    return path


def invoke(env_file: Path | None, *options: str, debug: bool = True) -> tuple[int, str, str]:
    arguments = ["server", "check-gateway-capture"]
    arguments += ["--no-env-file"] if env_file is None else ["--env-file", str(env_file)]
    result = CliRunner().invoke(create_cli([app]), [*arguments, *options, *(["--debug"] if debug else [])])
    return result.exit_code, result.stdout, result.stderr


def check(env_file: Path | None, *options: str) -> dict[str, str]:
    """Run text and JSON modes, and require agreement, unchanged input and no private values."""

    before = None if env_file is None else env_file.read_bytes()
    text_code, text, text_err = invoke(env_file, *options)
    json_code, machine, json_err = invoke(env_file, *options, "--json")
    plain_code, _, plain_err = invoke(env_file, *options, debug=False)
    if env_file is not None:
        assert env_file.read_bytes() == before
    for output in (text, text_err, machine, json_err, plain_err):
        for value in PRIVATE:
            assert value not in output
    assert plain_err == ""
    report = json.loads(machine)
    parsed = {TEXT_LABELS[label]: value for label, value in (line.split(": ", 1) for line in text.splitlines())}
    assert parsed == report
    assert (
        text_code
        == json_code
        == plain_code
        == {
            "ruled_out": 0,
            "potential_feedback_loop": 1,
            "input_error": 2,
            "insufficient_information": 3,
        }[report["finding"]]
    )
    assert report["checked_route"] == "background_generation"
    assert report["reason"] and report["next_step"]
    # Guidance never asks to mark ordinary traffic as internal.
    assert "user traffic as internal" not in report["next_step"]
    return report


@pytest.mark.parametrize(
    ("endpoint", "marker", "options", "expected"),
    [
        # Absent marker; the endpoints differ only by a trailing slash.
        (GATEWAY + "/", None, ("--gateway-capture", "on"), ("potential_feedback_loop", "gateway", "absent")),
        (GATEWAY, "internal", ("--gateway-capture", "on"), ("ruled_out", "gateway", "internal")),
        (GATEWAY, "Internal", ("--gateway-capture", "on"), ("ruled_out", "gateway", "internal")),
        (GATEWAY, "INTERNAL", (), ("ruled_out", "gateway", "internal")),
        (GATEWAY, "true", ("--gateway-capture", "on"), ("input_error", "gateway", "invalid")),
        # The Gateway rejects an invalid marker before it considers capture.
        (GATEWAY, "true", ("--gateway-capture", "off"), ("input_error", "gateway", "invalid")),
        (GATEWAY, "internal,internal", ("--gateway-capture", "on"), ("input_error", "gateway", "invalid")),
        # Values Core sends but the Gateway rejects: a space or tab inside, other control characters.
        (GATEWAY, "in ternal", ("--gateway-capture", "on"), ("input_error", "gateway", "invalid")),
        (GATEWAY, "internal\x01", ("--gateway-capture", "on"), ("input_error", "gateway", "invalid")),
        (GATEWAY, "internal\x7f", ("--gateway-capture", "on"), ("input_error", "gateway", "invalid")),
        # Values Core's HTTP client refuses to send, on any route.
        (GATEWAY, " internal", ("--gateway-capture", "on"), ("input_error", "not_evaluated", "unsendable")),
        (GATEWAY, "internal\t", ("--gateway-capture", "off"), ("input_error", "not_evaluated", "unsendable")),
        (GATEWAY, "inter\nnal", ("--gateway-capture", "on"), ("input_error", "not_evaluated", "unsendable")),
        (GATEWAY, "\u0130nternal", ("--gateway-capture", "on"), ("input_error", "not_evaluated", "unsendable")),
        (
            OTHER,
            "internal ",
            ("--gateway-capture", "on", "--verified-route", "direct"),
            ("input_error", "not_evaluated", "unsendable"),
        ),
        (GATEWAY, None, ("--gateway-capture", "off"), ("ruled_out", "gateway", "absent")),
        (GATEWAY, None, (), ("insufficient_information", "gateway", "absent")),
        (OTHER, None, ("--gateway-capture", "on", "--verified-route", "direct"), ("ruled_out", "direct", "absent")),
        (OTHER, None, ("--gateway-capture", "on"), ("insufficient_information", "unresolved", "absent")),
        (OTHER, "true", ("--gateway-capture", "on"), ("insufficient_information", "unresolved", "invalid")),
        (OTHER, "internal", ("--gateway-capture", "on"), ("ruled_out", "unresolved", "internal")),
        (
            OTHER,
            None,
            ("--gateway-capture", "on", "--verified-route", "gateway"),
            ("potential_feedback_loop", "gateway", "absent"),
        ),
    ],
)
def test_classifies_the_background_generation_route(
    tmp_path: Path, endpoint: str, marker: str | None, options: tuple[str, ...], expected: tuple[str, str, str]
) -> None:
    env_file = write_env(tmp_path / "core.env", flat(endpoint, marker))

    report = check(env_file, "--gateway-url", GATEWAY, *options)

    assert (report["finding"], report["route"], report["turn_marker"]) == expected
    if report["finding"] == "potential_feedback_loop":
        assert "Scope" in report["next_step"]
        assert "cannot establish that a loop occurred" in report["reason"]
    if report["turn_marker"] == "invalid" and report["finding"] == "input_error":
        assert "HTTP 400" in report["reason"]
    if report["turn_marker"] == "unsendable":
        assert "refuses to send" in report["reason"]
        assert "HTTP 400" not in report["reason"]


def test_accepts_a_complete_gateway_model_route(tmp_path: Path) -> None:
    env_file = write_env(tmp_path / "core.env", flat(GATEWAY))

    report = check(env_file, "--gateway-url", GATEWAY + "/chat/completions", "--gateway-capture", "on")

    assert (report["finding"], report["route_basis"]) == ("potential_feedback_loop", "endpoint_match")


@pytest.mark.parametrize("marker", [None, "Internal", "true"])
@pytest.mark.parametrize("capture", ["on", "off"])
def test_nested_json_and_flat_settings_agree(tmp_path: Path, marker: str | None, capture: str) -> None:
    flat_file = write_env(tmp_path / "flat.env", flat(GATEWAY + "/", marker))
    nested_file = write_env(tmp_path / "nested.env", nested(GATEWAY, marker))
    options = ("--gateway-url", GATEWAY, "--gateway-capture", capture)

    assert check(flat_file, *options) == check(nested_file, *options)


def test_flat_settings_override_conflicting_nested_json(tmp_path: Path) -> None:
    """Core merges flat fields over the nested object, header by header."""

    options = ("--gateway-url", GATEWAY, "--gateway-capture", "on")
    conflicting_marker = nested(GATEWAY, "internal") | {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"X-PowerContext-Turn": "true"})
    }
    conflicting_endpoint = nested(GATEWAY, None) | {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": OTHER}

    marker_report = check(write_env(tmp_path / "marker.env", conflicting_marker), *options)
    endpoint_report = check(write_env(tmp_path / "endpoint.env", conflicting_endpoint), *options)

    assert (marker_report["finding"], marker_report["turn_marker"]) == ("input_error", "invalid")
    assert (endpoint_report["finding"], endpoint_report["route_basis"]) == (
        "insufficient_information",
        "endpoint_differs",
    )


def test_process_environment_precedence_matches_server_run_and_native_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = write_env(tmp_path / "core.env", flat(GATEWAY))
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL", OTHER)
    options = ("--gateway-url", GATEWAY, "--gateway-capture", "on")

    server_run = check(env_file, *options)
    native_service = check(env_file, *options, "--no-process-env-overrides")

    assert (server_run["finding"], server_run["route_basis"]) == ("insufficient_information", "endpoint_differs")
    assert (native_service["finding"], native_service["route_basis"]) == ("potential_feedback_loop", "endpoint_match")


def test_process_environment_alone_is_a_supported_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in flat(GATEWAY, "internal").items():
        monkeypatch.setenv(name, value)

    report = check(None, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert report["finding"] == "ruled_out"


@pytest.mark.parametrize("source", ["process", "file"])
def test_outbound_proxy_leaves_the_route_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    proxy = {"HTTPS_PROXY": f"http://operator:{SECRET}@proxy.example:3128"}
    values = flat(GATEWAY) | (proxy if source == "file" else {})
    if source == "process":
        monkeypatch.setenv("HTTPS_PROXY", proxy["HTTPS_PROXY"])
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    _, _, debug = invoke(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert (report["finding"], report["route_basis"]) == ("insufficient_information", "proxy")
    assert "--verified-route" in report["next_step"]
    assert "debug: proxy=HTTPS_PROXY" in debug


@pytest.mark.parametrize("bypass", ["gateway.example", ".example", "*"])
def test_no_proxy_bypass_restores_the_endpoint_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bypass: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("no_proxy", bypass)
    env_file = write_env(tmp_path / "core.env", flat(GATEWAY))

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert report["finding"] == "potential_feedback_loop"


def test_provider_base_url_fallback_is_part_of_the_route(tmp_path: Path) -> None:
    fallback = write_env(tmp_path / "fallback.env", flat(None) | {"OPENAI_BASE_URL": GATEWAY + "/"})
    default = write_env(tmp_path / "default.env", flat(None))
    options = ("--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert check(fallback, *options)["finding"] == "potential_feedback_loop"
    report = check(default, *options)
    assert (report["finding"], report["route_basis"]) == ("insufficient_information", "core_endpoint_unknown")


LOCAL_GATEWAY = "http://127.0.0.1:8787/gateway/v1"


@pytest.mark.parametrize(
    ("endpoint", "bypass", "direct"),
    [
        (LOCAL_GATEWAY, "127.0.0.1:8787", True),
        (LOCAL_GATEWAY, "127.0.0.1:8788", False),
        (LOCAL_GATEWAY, "127.0.0.1", True),
        ("http://localhost:8787/gateway/v1", "localhost:8787", True),
        ("http://[::1]:8787/gateway/v1", "::1", True),
        ("https://a.gateway.example:8443/gateway/v1", "gateway.example:8443", True),
        ("https://gateway.example:8443/gateway/v1", "http://gateway.example:8443", False),
        # The client drops the scheme's default port from the URL but not from the entry.
        ("https://gateway.example/gateway/v1", "gateway.example:443", False),
        # An address range matches only the address it is written with.
        ("http://10.0.0.2:8787/gateway/v1", "10.0.0.1/8", False),
    ],
)
def test_no_proxy_matches_host_and_port_as_core_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str, bypass: str, direct: bool
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("no_proxy", bypass)
    options = ("--gateway-url", endpoint)

    unmarked = check(write_env(tmp_path / "unmarked.env", flat(endpoint)), *options, "--gateway-capture", "on")
    rejected = check(write_env(tmp_path / "rejected.env", flat(endpoint, "true")), *options, "--gateway-capture", "off")

    if direct:
        assert (unmarked["finding"], unmarked["route_basis"]) == ("potential_feedback_loop", "endpoint_match")
        assert rejected["finding"] == "input_error"
        assert "HTTP 400" in rejected["reason"]
    else:
        assert (unmarked["finding"], unmarked["route_basis"]) == ("insufficient_information", "proxy")
        assert (rejected["finding"], rejected["route_basis"]) == ("ruled_out", "proxy")


@pytest.mark.parametrize(
    ("ambient", "configured", "expected"),
    [
        ("X-PowerContext-Turn: Internal", None, ("ruled_out", "internal")),
        ("X-PowerContext-Turn: true", None, ("input_error", "invalid")),
        ("x-powercontext-turn: true", "internal", ("ruled_out", "internal")),
        ("X-PowerContext-Turn: internal", "true", ("input_error", "invalid")),
        ("no separator", None, ("potential_feedback_loop", "absent")),
        ("X-PowerContext-Turn: int\u00e9rnal", None, ("input_error", "unsendable")),
        (f"bad name: {SECRET}", None, ("input_error", "absent")),
    ],
)
@pytest.mark.parametrize("source", ["file", "process"])
def test_sdk_environment_headers_are_part_of_the_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ambient: str,
    configured: str | None,
    expected: tuple[str, str],
    source: str,
) -> None:
    values = flat(GATEWAY, configured)
    if source == "file":
        values["OPENAI_CUSTOM_HEADERS"] = ambient
    else:
        monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", ambient)

    report = check(write_env(tmp_path / "core.env", values), "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert (report["finding"], report["turn_marker"]) == expected


@pytest.mark.parametrize(
    "fallback",
    [
        f"http://127.0.0.1:{SECRET}/gateway/v1",
        "127.0.0.1:8787/gateway/v1",
        "ftp://gateway.example/gateway/v1",
        f" {GATEWAY}",
        "",
    ],
)
@pytest.mark.parametrize("capture", ["on", "off"])
def test_unusable_provider_fallback_is_an_input_error(tmp_path: Path, fallback: str, capture: str) -> None:
    broken = {"OPENAI_BASE_URL": fallback}
    options = ("--gateway-url", GATEWAY, "--gateway-capture", capture)

    report = check(write_env(tmp_path / "fallback.env", flat(None) | broken), *options)
    explicit = check(write_env(tmp_path / "explicit.env", flat(GATEWAY) | broken), *options)

    assert (report["finding"], report["route"]) == ("input_error", "not_evaluated")
    assert "OPENAI_BASE_URL" in report["reason"]
    # A configured generation URL takes precedence, so the fallback is never read.
    assert explicit["route_basis"] == "endpoint_match"


def test_no_proxy_entry_that_breaks_the_client_is_an_input_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_PROXY", "[::1]:8787")
    monkeypatch.setenv("no_proxy", "[::1]:8787")

    report = check(write_env(tmp_path / "core.env", flat(GATEWAY)), "--gateway-url", GATEWAY)

    assert report["finding"] == "input_error"
    assert "NO_PROXY" in report["reason"]


@pytest.mark.parametrize(
    ("values", "options", "basis"),
    [
        (flat(GATEWAY), ("--gateway-capture", "on"), "gateway_endpoint_missing"),
        (
            flat(None, model=None) | {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": "{}"},
            (),
            "generation_not_configured",
        ),
    ],
)
def test_missing_information_is_not_reported_as_an_error(
    tmp_path: Path, values: dict[str, str], options: tuple[str, ...], basis: str
) -> None:
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, *options)

    assert (report["finding"], report["route_basis"]) == ("insufficient_information", basis)


@pytest.mark.parametrize(
    ("values", "gateway_url", "options"),
    [
        # Generation headers without a generation model fail Core validation.
        (flat(GATEWAY, model=None), GATEWAY, ()),
        (
            {"POWERCONTEXT_SERVER_INFERENCE": f'{{"generation_headers": {{"Authorization": "Bearer {SECRET}"'},
            GATEWAY,
            (),
        ),
        (flat(f"https://operator:{SECRET}@gateway.example:not-a-port/v1"), GATEWAY, ()),
        (flat(GATEWAY), f"https://operator:{SECRET}@gateway.example/gateway/v1", ()),
        (flat(GATEWAY), f"https://gateway.example/gateway/v1?key={SECRET}", ()),
        (flat(GATEWAY), GATEWAY, ("--verified-route", "direct")),
    ],
)
def test_invalid_input_is_reported_without_private_values(
    tmp_path: Path, values: dict[str, str], gateway_url: str, options: tuple[str, ...]
) -> None:
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, "--gateway-url", gateway_url, "--gateway-capture", "on", *options)

    assert report["finding"] == "input_error"


def test_unreadable_environment_file_is_an_input_error(tmp_path: Path) -> None:
    code, out, err = invoke(tmp_path / "missing.env", "--json")

    assert code == 2
    assert json.loads(out)["finding"] == "input_error"
    assert err == ""


def test_check_creates_no_database_or_workspace_state(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    database = tmp_path / "data" / "core.db"
    env_file = write_env(
        tmp_path / "core.env",
        flat(GATEWAY)
        | {
            "POWERCONTEXT_SERVER_WORKSPACE": str(workspace),
            "POWERCONTEXT_SERVER_DATABASE": json.dumps({"kind": "sqlite", "url": f"sqlite+aiosqlite:///{database}"}),
        },
    )
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))

    check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before


def test_other_generation_header_values_the_client_cannot_send_are_input_errors(tmp_path: Path) -> None:
    values = flat(GATEWAY) | {
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({"Authorization": f"Bearer {SECRET} "})
    }
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert (report["finding"], report["turn_marker"]) == ("input_error", "absent")
    assert "header value" in report["reason"]


@pytest.mark.parametrize(
    ("model", "name", "value", "expected"),
    [
        # The Anthropic SDK encodes header values as UTF-8; the OpenAI SDK leaves them to httpx2's ASCII.
        ("anthropic:canary-model", "X-Team", "caf\u00e9", ("ruled_out", "direct", "absent")),
        ("anthropic:canary-model", "X-Team", "a\u00a0b", ("ruled_out", "direct", "absent")),
        ("openai:canary-model", "X-Team", "caf\u00e9", ("input_error", "not_evaluated", "absent")),
        (MODEL, "X-Team", "caf\u00e9", ("input_error", "not_evaluated", "absent")),
        # h11 still refuses these bytes, whatever the encoding.
        ("anthropic:canary-model", "X-Team", "caf\u00e9 ", ("input_error", "not_evaluated", "absent")),
        ("anthropic:canary-model", "X-Team", "caf\u00e9\nx", ("input_error", "not_evaluated", "absent")),
        # A UTF-8 marker is sent, but it is not the value the Gateway accepts.
        ("anthropic:canary-model", "X-PowerContext-Turn", "int\u00e9rnal", ("ruled_out", "direct", "invalid")),
    ],
)
def test_header_values_follow_the_provider_encoding(
    tmp_path: Path, model: str, name: str, value: str, expected: tuple[str, str, str]
) -> None:
    values = flat(OTHER, model=model) | {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": json.dumps({name: value})}
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on", "--verified-route", "direct")

    assert (report["finding"], report["route"], report["turn_marker"]) == expected
    assert value not in json.dumps(report, ensure_ascii=False)


def test_anthropic_sdk_environment_headers_follow_the_same_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = write_env(tmp_path / "core.env", flat(OTHER, model="anthropic:canary-model"))
    options = ("--gateway-url", GATEWAY, "--gateway-capture", "on", "--verified-route", "direct")

    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Team: caf\u00e9")
    assert check(env_file, *options)["finding"] == "ruled_out"
    # Bytes that are not UTF-8 reach Python as a lone surrogate, which the SDK cannot encode.
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Team: caf\udce9")
    assert check(env_file, *options)["finding"] == "input_error"
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-T\u00e9am: team")
    assert check(env_file, *options)["finding"] == "input_error"


@pytest.mark.parametrize(
    ("marker", "options", "expected"),
    [
        (None, ("--gateway-capture", "on"), ("insufficient_information", "protocol_not_captured")),
        (
            None,
            ("--gateway-capture", "on", "--verified-route", "gateway"),
            ("insufficient_information", "protocol_not_captured"),
        ),
        ("true", ("--gateway-capture", "on"), ("insufficient_information", "protocol_not_captured")),
        ("internal", ("--gateway-capture", "on"), ("ruled_out", "protocol_not_captured")),
        (None, ("--gateway-capture", "off"), ("ruled_out", "protocol_not_captured")),
    ],
)
def test_anthropic_messages_do_not_reach_a_capture_route(
    tmp_path: Path, marker: str | None, options: tuple[str, ...], expected: tuple[str, str]
) -> None:
    env_file = write_env(tmp_path / "core.env", flat(GATEWAY, marker, model="anthropic:canary-model"))

    report = check(env_file, "--gateway-url", GATEWAY, *options)

    assert (report["finding"], report["route_basis"]) == expected
    if expected[1] == "protocol_not_captured" and report["finding"] != "ruled_out":
        assert "Anthropic Messages" in report["reason"]


def test_anthropic_base_url_fallback_and_verified_direct_route(tmp_path: Path) -> None:
    fallback = write_env(
        tmp_path / "fallback.env",
        flat(None, model="anthropic:canary-model") | {"ANTHROPIC_BASE_URL": GATEWAY},
    )
    direct = write_env(tmp_path / "direct.env", flat(OTHER, model="anthropic:canary-model"))

    report = check(fallback, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (report["finding"], report["route_basis"]) == ("insufficient_information", "protocol_not_captured")
    report = check(direct, "--gateway-url", GATEWAY, "--gateway-capture", "on", "--verified-route", "direct")
    assert (report["finding"], report["route"]) == ("ruled_out", "direct")


PROTECTION = {"POWERCONTEXT_SERVER_INFERENCE_PROTECTION": json.dumps({"mode": "enforcing"})}


@pytest.mark.parametrize(
    ("values", "phrase"),
    [
        (flat(GATEWAY, model="deepseek:canary-model"), "only for openai"),
        (flat(GATEWAY, model="openrouter:canary-model"), "only for openai"),
        (flat(None, model="qwen:canary-model"), "only for openai"),
        (flat(GATEWAY, model="claude-cli:canary-model"), "claude-cli"),
        (flat(GATEWAY, model="canary-model"), "provider-prefixed"),
        (
            flat(None, model="claude-cli:canary-model") | {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": "{}"},
            "claude-cli",
        ),
        (
            flat(None, model="deepseek:canary-model")
            | {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": "{}"}
            | PROTECTION,
            "inference protection",
        ),
    ],
)
def test_configurations_core_refuses_are_input_errors(tmp_path: Path, values: dict[str, str], phrase: str) -> None:
    env_file = write_env(tmp_path / "core.env", values)

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert report["finding"] == "input_error"
    assert phrase in report["reason"]


def test_inference_protection_ignores_environment_proxies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", f"http://operator:{SECRET}@proxy.example:3128")
    env_file = write_env(tmp_path / "core.env", flat(GATEWAY) | PROTECTION)

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    _, _, debug = invoke(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert (report["finding"], report["route_basis"]) == ("potential_feedback_loop", "endpoint_match")
    assert "debug: proxy=none" in debug


@pytest.mark.parametrize(
    ("content", "phrase"),
    [
        # Pydantic quotes the discriminator value in its message.
        (
            f'POWERCONTEXT_SERVER_DATABASE=\'{{"kind":"mysql://root:{SECRET}@db/x"}}\'\n',
            "database names an unsupported kind",
        ),
        # Header names are user-controlled dictionary keys in the error location.
        (
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:x\n"
            f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{{\"Bearer-{SECRET}\": 5}}'\n",
            "inference.generation_headers must be a non-empty string",
        ),
        (
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:x\n"
            f'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{{"X-Key": "a", "x-key": "{SECRET}"}}\'\n',
            "unique ignoring case",
        ),
        # A key pasted across lines; the parser quotes the broken name.
        (f"OPENAI_API_KEY=abc\n+{SECRET}/zz=1\n", "line 2 of the environment file assigns an invalid variable name"),
        (
            f"FAKE_{SECRET.replace('-', '_')}=1\nFAKE_{SECRET.replace('-', '_')}=2\n",
            "line 2 of the environment file repeats",
        ),
        (f"OPENAI_API_KEY='{SECRET}\n", "line 1 of the environment file is not a NAME=value"),
        (f"OPENAI_API_KEY={SECRET} extra\n", "line 1 of the environment file is not a NAME=value"),
        (f'POWERCONTEXT_SERVER_INFERENCE=\'{{"generation_model": "{SECRET}"\'\n', "inference could not be parsed"),
        (f"POWERCONTEXT_SERVER_PUBLIC_URL=http://operator:{SECRET}@public.example\n", "public_url is invalid"),
    ],
)
def test_configuration_errors_use_a_closed_vocabulary(tmp_path: Path, content: str, phrase: str) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(content, encoding="utf-8")

    report = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert report["finding"] == "input_error"
    assert phrase in report["reason"]
    assert "FAKE" not in report["reason"]


def test_debug_output_does_not_echo_a_malformed_model_id(tmp_path: Path) -> None:
    env_file = tmp_path / "core.env"
    env_file.write_text(f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL='{SECRET} Bearer:x'\n", encoding="utf-8")

    check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    _, _, debug = invoke(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert "debug: generation_provider=other" in debug
