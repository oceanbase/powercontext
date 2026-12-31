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
import socket
import urllib.request
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path

import httpx2._utils
import pytest
from typer.testing import CliRunner, Result

import powercontext.cli.config as config_cli

GATEWAY = "http://127.0.0.1:8787/gateway/v1"
MODEL = "openai-chat:fake-model"
SECRET = "sk-fake-credential-7f3a9c"  # noqa: S105
PREFIX = "POWERCONTEXT_SERVER_INFERENCE"


@pytest.fixture(autouse=True)
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "OPENAI_BASE_URL",
        "OPENAI_CUSTOM_HEADERS",
        "AZURE_OPENAI_ENDPOINT",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "VLLM_BASE_URL",
        "OLLAMA_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    # Keep macOS and Windows system proxy settings out of the fixtures.
    monkeypatch.setattr(httpx2._utils, "getproxies", urllib.request.getproxies_environment)
    home = tmp_path / "home"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(home))
    monkeypatch.chdir(tmp_path)

    def refuse(*_args: object) -> None:
        raise AssertionError  # the check must not open network connections

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return home


def write_flat(
    path: Path,
    *,
    model: str = MODEL,
    base_url: str | None = f"{GATEWAY}/",
    headers: Mapping[str, str | None] | None = None,
) -> Path:
    lines = [f"{PREFIX}_GENERATION_MODEL={model}"]
    if base_url is not None:
        lines.append(f"{PREFIX}_GENERATION_BASE_URL={base_url}")
    lines.append(
        f"{PREFIX}_GENERATION_HEADERS='{json.dumps({'Authorization': f'Bearer {SECRET}', **(headers or {})})}'"
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_nested(path: Path, *, base_url: str = f"{GATEWAY}/", headers: dict[str, str] | None = None) -> Path:
    inference = {
        "generation_model": MODEL,
        "generation_base_url": base_url,
        "generation_headers": {"Authorization": f"Bearer {SECRET}", **(headers or {})},
    }
    path.write_text(f"{PREFIX}='{json.dumps(inference)}'\n", encoding="utf-8")
    return path


def check(env_file: Path, *arguments: str) -> tuple[int, dict[str, str]]:
    """Run text and JSON output, assert they agree, and return the exit code and finding."""

    options = ["check-gateway-capture", "--env-file", str(env_file), *arguments]
    before = sha256(env_file.read_bytes()).digest()

    def run(*extra: str) -> Result:
        result = CliRunner().invoke(config_cli.app, [*options, *extra])
        assert sha256(env_file.read_bytes()).digest() == before
        assert SECRET not in result.output
        assert "Authorization" not in result.output
        assert "Bearer" not in result.output
        return result

    text = run()
    data = run("--json")
    assert text.exit_code == data.exit_code
    finding = json.loads(data.stdout)
    labels = {"Finding": "finding", "Route": "route", "Reason": "reason", "Next step": "next_step"}
    assert dict(line.split(": ", 1) for line in text.stdout.splitlines()) == {
        label: finding[key] for label, key in labels.items()
    }
    assert finding["route"] == "inference.generation"
    return data.exit_code, finding


def test_absent_marker_on_a_capturing_gateway_is_a_potential_loop(tmp_path: Path) -> None:
    code, finding = check(write_flat(tmp_path / ".env"), "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert code == 1
    assert finding["finding"] == "potential_feedback_loop"
    assert "cannot establish that a loop occurs" in finding["reason"]
    assert "Verify the Scope" in finding["next_step"]
    assert "Leave ordinary client requests unmarked" in finding["next_step"]


@pytest.mark.parametrize(
    ("model", "path"),
    [(MODEL, "chat/completions"), ("openai:demo", "responses"), ("openai-responses:demo", "responses")],
)
def test_full_gateway_url_matches_the_generation_request(tmp_path: Path, model: str, path: str) -> None:
    arguments = ("--gateway-url", f"{GATEWAY}/{path}", "--gateway-capture", "on")
    env_file = write_flat(tmp_path / ".env", model=model)
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (1, "potential_feedback_loop")

    write_flat(env_file, model=model, headers={"X-PowerContext-Turn": "true"})
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (2, "input_error")


def test_gateway_does_not_serve_anthropic_messages(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env", model="anthropic:demo")
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (0, "ruled_out")
    assert "Anthropic Messages" in finding["reason"]


@pytest.mark.parametrize(
    ("model", "overrides"),
    [
        ("deepseek:deepseek-chat", f"{PREFIX}_GENERATION_BASE_URL={GATEWAY}"),
        ("azure:demo", f"{PREFIX}_GENERATION_BASE_URL={GATEWAY}"),
        ("test", f"{PREFIX}_GENERATION_BASE_URL={GATEWAY}"),
        ("missing-provider:model", ""),
        ("openai-chat", ""),
    ],
)
def test_invalid_generation_endpoint_is_an_input_error(tmp_path: Path, model: str, overrides: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{PREFIX}_GENERATION_MODEL={model}\n{overrides}\n", encoding="utf-8")
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "generation_model" in finding["reason"]


@pytest.mark.parametrize("headers", [{}, {"X-PowerContext-Turn": "internal"}, {"X-PowerContext-Turn": "true"}])
def test_nested_json_and_flat_settings_give_the_same_finding(tmp_path: Path, headers: dict[str, str]) -> None:
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert check(write_flat(tmp_path / "flat.env", headers=headers), *arguments) == check(
        write_nested(tmp_path / "nested.env", headers=headers), *arguments
    )


def test_conflicting_settings_follow_core_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = write_nested(tmp_path / ".env")
    # A flat assignment overrides the same field in the nested JSON object.
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f"{PREFIX}_GENERATION_BASE_URL=https://provider.example/v1\n")
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")

    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert "differs from the Gateway endpoint" in finding["reason"]

    # As in `server run`, the process environment overrides the file.
    monkeypatch.setenv(f"{PREFIX}_GENERATION_BASE_URL", GATEWAY)
    assert check(env_file, *arguments)[1]["finding"] == "potential_feedback_loop"
    # Header objects merge by name, so the marker joins the file's Authorization header.
    monkeypatch.setenv(f"{PREFIX}_GENERATION_HEADERS", '{"X-PowerContext-Turn": "internal"}')
    assert check(env_file, *arguments)[1]["finding"] == "ruled_out"


@pytest.mark.parametrize("value", ["internal", "Internal", "INTERNAL"])
def test_internal_marker_rules_out_capture_in_any_ascii_case(tmp_path: Path, value: str) -> None:
    env_file = write_flat(tmp_path / ".env", headers={"x-powercontext-turn": value})

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert (code, finding["finding"]) == (0, "ruled_out")
    assert "X-PowerContext-Turn: internal" in finding["reason"]


@pytest.mark.parametrize("value", ["true", "internal, internal", "İnternal"])
def test_invalid_marker_on_a_gateway_route_is_an_input_error(tmp_path: Path, value: str) -> None:
    env_file = write_flat(tmp_path / ".env", headers={"X-PowerContext-Turn": value})

    for capture in ("on", "off"):
        code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", capture)
        assert (code, finding["finding"]) == (2, "input_error")
        assert "HTTP 400" in finding["reason"]


def test_invalid_marker_on_an_unknown_route_is_not_ruled_out(tmp_path: Path) -> None:
    env_file = write_flat(
        tmp_path / ".env", base_url="http://localhost:8787/gateway/v1", headers={"X-PowerContext-Turn": "true"}
    )

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert "HTTP 400" in finding["reason"]
    assert "X-PowerContext-Turn: internal" in finding["next_step"]

    # Disabled capture rules out this capture path, and the finding still names the rejected marker.
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "off")
    assert (code, finding["finding"]) == (0, "ruled_out")
    assert "HTTP 400" in finding["reason"]
    assert "X-PowerContext-Turn: internal" in finding["next_step"]


def test_provider_sdk_environment_headers_count_toward_the_marker(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env")
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")
    content = env_file.read_text(encoding="utf-8")

    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="X-PowerContext-Turn: Internal"\n', encoding="utf-8")
    assert check(env_file, *arguments)[1]["finding"] == "ruled_out"

    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="x-powercontext-turn: true"\n', encoding="utf-8")
    for options, expected in (
        (arguments, (2, "input_error")),
        (("--gateway-capture", "off"), (0, "ruled_out")),
        (("--gateway-capture", "on"), (3, "insufficient_information")),
    ):
        code, finding = check(env_file, *options)
        assert (code, finding["finding"]) == expected
        assert "OPENAI_CUSTOM_HEADERS" in finding["reason"]
        assert "OPENAI_CUSTOM_HEADERS" not in finding["next_step"]
        assert "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS" in finding["next_step"]


def test_deepseek_uses_openai_headers_but_ignores_openai_base_url(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    content = (
        f"{PREFIX}_GENERATION_MODEL=deepseek:deepseek-chat\nDEEPSEEK_API_KEY={SECRET}\nOPENAI_BASE_URL={GATEWAY}\n"
    )
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")
    env_file.write_text(content, encoding="utf-8")
    assert check(env_file, *arguments)[0] == 3

    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="X-PowerContext-Turn: Internal"\n', encoding="utf-8")
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (0, "ruled_out")

    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="X-PowerContext-Turn: true"\n', encoding="utf-8")
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert "openai-chat" in finding["next_step"]
    assert "OPENAI_CUSTOM_HEADERS" not in finding["next_step"]


@pytest.mark.parametrize(("provider", "path"), [("azure", "chat/completions"), ("azure-responses", "responses")])
def test_azure_v1_uses_its_own_endpoint_and_openai_headers(tmp_path: Path, provider: str, path: str) -> None:
    env_file = tmp_path / ".env"
    content = (
        f"{PREFIX}_GENERATION_MODEL={provider}:demo\nAZURE_OPENAI_API_KEY={SECRET}\n"
        f"AZURE_OPENAI_ENDPOINT={GATEWAY}/\nOPENAI_BASE_URL=https://provider.example/v1\n"
    )
    env_file.write_text(content, encoding="utf-8")
    for url in (GATEWAY, f"{GATEWAY}/{path}"):
        code, finding = check(env_file, "--gateway-url", url, "--gateway-capture", "on")
        assert (code, finding["finding"]) == (1, "potential_feedback_loop")
        assert "Verify the Scope" in finding["next_step"]
        assert "GENERATION_HEADERS" not in finding["next_step"]

    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="X-PowerContext-Turn: true"\n', encoding="utf-8")
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "HTTP 400" in finding["reason"]
    assert "OPENAI_CUSTOM_HEADERS" in finding["reason"]
    assert "openai-chat" in finding["next_step"]


@pytest.mark.parametrize(("provider", "setting"), [("vllm", "VLLM_BASE_URL"), ("ollama", "OLLAMA_BASE_URL")])
def test_vllm_and_ollama_use_their_own_endpoint_and_openai_headers(tmp_path: Path, provider: str, setting: str) -> None:
    env_file = tmp_path / ".env"
    content = f"{PREFIX}_GENERATION_MODEL={provider}:demo\nOPENAI_BASE_URL=https://provider.example/v1\n"
    arguments = ("--gateway-url", f"{GATEWAY}/chat/completions", "--gateway-capture", "on")

    env_file.write_text(content, encoding="utf-8")
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (2, "input_error")
    assert setting in finding["reason"]

    env_file.write_text(f"{content}{setting}=http:/127.0.0.1\n", encoding="utf-8")
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (2, "input_error")
    assert setting in finding["reason"]

    content = f"{content}{setting}={GATEWAY}/\n"
    for headers, expected in (
        ("", (1, "potential_feedback_loop")),
        ("X-PowerContext-Turn: internal", (0, "ruled_out")),
        ("X-PowerContext-Turn: true", (2, "input_error")),
    ):
        env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="{headers}"\n', encoding="utf-8")
        code, finding = check(env_file, *arguments)
        assert (code, finding["finding"]) == expected


def test_azure_resource_url_is_not_the_chat_endpoint(tmp_path: Path) -> None:
    resource = "https://demo.openai.azure.com"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"{PREFIX}_GENERATION_MODEL=azure:demo\nAZURE_OPENAI_API_KEY={SECRET}\n"
        f"AZURE_OPENAI_ENDPOINT={resource}\nOPENAI_API_VERSION=2024-10-21\n",
        encoding="utf-8",
    )
    code, finding = check(env_file, "--gateway-url", resource, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (3, "insufficient_information")


@pytest.mark.parametrize("model", ["openai-chat:fake-model", "openai-responses:fake-model"])
def test_generation_headers_override_provider_sdk_headers_in_any_case(tmp_path: Path, model: str) -> None:
    env_file = write_flat(tmp_path / ".env", model=model, headers={"X-PowerContext-Turn": "Internal"})
    content = env_file.read_text(encoding="utf-8")
    env_file.write_text(f'{content}OPENAI_CUSTOM_HEADERS="x-powercontext-turn: true"\n', encoding="utf-8")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (0, "ruled_out")


@pytest.mark.parametrize("sdk", ["OPENAI", "ANTHROPIC"])
def test_lowercase_duplicate_in_sdk_headers_outlasts_a_generation_marker_of_another_case(
    tmp_path: Path, sdk: str
) -> None:
    model = "anthropic:demo" if sdk == "ANTHROPIC" else MODEL
    env_file = write_flat(
        tmp_path / ".env", model=model, base_url="http://localhost:8787", headers={"X-PowerContext-Turn": "internal"}
    )
    content = env_file.read_text(encoding="utf-8")
    # The SDKs keep the first line's position for the explicit header, so the later lowercase line is sent.
    sdk_headers = "X-PowerContext-Turn: true\nx-powercontext-turn: true"
    env_file.write_text(f'{content}{sdk}_CUSTOM_HEADERS="{sdk_headers}"\n', encoding="utf-8")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert f"{sdk}_CUSTOM_HEADERS" in finding["reason"]
    assert "HTTP 400" in finding["reason"]


def test_invalid_generation_marker_guidance_names_only_the_generation_headers(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env", headers={"X-PowerContext-Turn": "true"})
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write('OPENAI_CUSTOM_HEADERS="X-Request-Source: core"\n')

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS" in finding["next_step"]
    assert "OPENAI_CUSTOM_HEADERS" not in json.dumps(finding)


def test_disabled_capture_rules_out_capture(tmp_path: Path) -> None:
    code, finding = check(write_flat(tmp_path / ".env"), "--gateway-url", GATEWAY, "--gateway-capture", "off")

    assert (code, finding["finding"]) == (0, "ruled_out")
    assert finding["reason"] == "Gateway capture is disabled."


def test_verified_direct_route_rules_out_capture(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env", base_url="https://provider.example/v1")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on", "--direct-route")
    assert (code, finding["finding"]) == (0, "ruled_out")

    contradicted = check(write_flat(tmp_path / "gateway.env"), "--gateway-url", GATEWAY, "--direct-route")
    assert (contradicted[0], contradicted[1]["finding"]) == (2, "input_error")


@pytest.mark.parametrize(
    ("base_url", "arguments", "reason"),
    [
        ("https://provider.example/v1", ("--gateway-url", GATEWAY), "a different URL alone does not prove"),
        ("http://localhost:8787/gateway/v1", ("--gateway-url", GATEWAY), "a different URL alone does not prove"),
        (f"{GATEWAY}//", ("--gateway-url", GATEWAY), "a different URL alone does not prove"),
        (GATEWAY, ("--gateway-url", f"{GATEWAY}/responses"), "a different URL alone does not prove"),
        (None, ("--gateway-url", GATEWAY), "model provider's default endpoint"),
        ("https://provider.example/v1", (), "No Gateway endpoint was supplied."),
    ],
)
def test_unknown_route_needs_more_information(
    tmp_path: Path, base_url: str | None, arguments: tuple[str, ...], reason: str
) -> None:
    env_file = write_flat(tmp_path / ".env", base_url=base_url)

    code, finding = check(env_file, *arguments, "--gateway-capture", "on")

    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert reason in finding["reason"]
    assert "--direct-route" in finding["next_step"]


@pytest.mark.parametrize(
    ("base_url", "no_proxy"),
    [("https://provider.example/v1", "provider.example"), (GATEWAY, "127.0.0.1:8787")],
)
def test_proxy_from_core_environment_prevents_a_route_conclusion(tmp_path: Path, base_url: str, no_proxy: str) -> None:
    env_file = write_flat(tmp_path / ".env", base_url=base_url)
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write("HTTPS_PROXY=http://proxy-user:proxy-password@proxy.example:3128\n")
        stream.write("HTTP_PROXY=http://proxy-user:proxy-password@proxy.example:3128\n")

    # Even a matching URL may be forwarded elsewhere by the proxy.
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert "HTTP proxy" in finding["reason"]
    assert "proxy" in finding["next_step"]
    assert "proxy-password" not in json.dumps(finding)

    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f"NO_PROXY={no_proxy}\n")
    assert "HTTP proxy" not in check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")[1]["reason"]


def test_no_proxy_subdomain_entry_does_not_bypass_the_domain_itself(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env", base_url="http://gateway.example:8787/v1")
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write("HTTP_PROXY=http://proxy.example:3128\nNO_PROXY=.gateway.example\n")

    finding = check(env_file, "--gateway-url", "http://gateway.example:8787/v1", "--gateway-capture", "on")[1]
    assert "HTTP proxy" in finding["reason"]


@pytest.mark.parametrize(
    ("line", "setting"),
    [(f"NO_PROXY=localhost:{SECRET}", "NO_PROXY"), (f"HTTP_PROXY=http://proxy.example:{SECRET}", "HTTP_PROXY")],
)
def test_malformed_proxy_setting_is_an_input_error(tmp_path: Path, line: str, setting: str) -> None:
    env_file = write_flat(tmp_path / ".env")
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f"{line}\n")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert finding["reason"].startswith(f"{setting} in Core's environment is not valid")
    assert SECRET not in json.dumps(finding)


def test_protected_generation_ignores_environment_proxies(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env")
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write("HTTP_PROXY=http://proxy.example:3128\n")
        # Shadow mode sends requests to targets it has no profile for.
        stream.write(f'{PREFIX}_PROTECTION=\'{{"mode": "shadow"}}\'\n')

    assert check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")[1]["finding"] == (
        "potential_feedback_loop"
    )


@pytest.mark.parametrize(("model", "expected"), [(None, 0), ("other-model", 0), ("fake-model", 1)])
def test_enforcing_protection_requires_a_matching_generation_target(
    tmp_path: Path, model: str | None, expected: int
) -> None:
    env_file = write_flat(tmp_path / ".env")
    target = {"endpoint": f"{GATEWAY}/chat/completions", "model": model, "protocol": "openai-chat"}
    protection = json.dumps({"mode": "enforcing", "targets": {} if model is None else {"gateway": target}})
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f"{PREFIX}_PROTECTION='{protection}'\n")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert code == expected
    if expected == 0:
        assert "protection" in finding["reason"]


def test_provider_base_url_is_the_route_when_core_sets_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = write_flat(tmp_path / ".env", base_url=None)
    with env_file.open("a", encoding="utf-8") as stream:
        stream.write(f"OPENAI_BASE_URL={GATEWAY}/\n")
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")

    assert check(env_file, *arguments)[1]["finding"] == "potential_feedback_loop"
    assert check(env_file, *arguments, "--direct-route")[1]["finding"] == "input_error"

    # The generation base URL takes precedence over the provider variable.
    monkeypatch.setenv(f"{PREFIX}_GENERATION_BASE_URL", "https://provider.example/v1")
    assert "differs from the Gateway endpoint" in check(env_file, *arguments)[1]["reason"]


@pytest.mark.parametrize(
    "base_url", [f"http://user:{SECRET}@127.0.0.1:8787/gateway/v1", f"{GATEWAY}#fragment", f"{GATEWAY}/#fragment"]
)
def test_credentials_and_fragment_do_not_change_the_generation_endpoint(tmp_path: Path, base_url: str) -> None:
    env_file = write_flat(tmp_path / ".env", base_url=base_url)

    code, finding = check(env_file, "--gateway-url", f"{GATEWAY}/chat/completions", "--gateway-capture", "on")
    assert (code, finding["finding"]) == (1, "potential_feedback_loop")
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on", "--direct-route")
    assert (code, finding["finding"]) == (2, "input_error")

    write_flat(env_file, base_url=base_url, headers={"X-PowerContext-Turn": "true"})
    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "HTTP 400" in finding["reason"]

    code, finding = check(write_flat(env_file), "--gateway-url", base_url, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (1, "potential_feedback_loop")


def test_url_with_a_query_string_is_an_input_error(tmp_path: Path) -> None:
    query = f"?api-key={SECRET}"
    code, finding = check(write_flat(tmp_path / ".env", base_url=GATEWAY + query), "--gateway-url", GATEWAY)
    assert (code, finding["finding"]) == (2, "input_error")
    assert "inference.generation_base_url has a query string" in finding["reason"]

    code, finding = check(write_flat(tmp_path / ".env"), "--gateway-url", GATEWAY + query)
    assert (code, finding["finding"]) == (2, "input_error")
    assert "--gateway-url has a query string" in finding["reason"]


def test_missing_capture_setting_needs_more_information(tmp_path: Path) -> None:
    code, finding = check(write_flat(tmp_path / ".env"), "--gateway-url", GATEWAY)

    assert (code, finding["finding"]) == (3, "insufficient_information")
    assert "PC_GATEWAY_SEDIMENT" in finding["next_step"]


@pytest.mark.parametrize("value", ["", "http:/127.0.0.1:8787/gateway/v1"])
def test_invalid_sdk_base_url_when_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", value)
    env_file = write_flat(tmp_path / ".env", base_url=None)
    arguments = ("--gateway-url", GATEWAY, "--gateway-capture", "on")
    code, finding = check(env_file, *arguments)
    assert (code, finding["finding"]) == (2, "input_error")
    assert "OPENAI_BASE_URL" in finding["reason"]
    assert check(write_flat(env_file), *arguments)[0] == 1


def test_invalid_configuration_is_reported_separately_from_missing_information(tmp_path: Path) -> None:
    env_file = write_flat(tmp_path / ".env", base_url=f"not-a-url-{SECRET}")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "inference.generation_base_url" in finding["reason"]

    # A header name is user data, so the location stops at the field.
    write_flat(tmp_path / "header.env", headers={f"Bearer {SECRET}": None})
    code, finding = check(tmp_path / "header.env", "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert finding["reason"] == "Core settings failed validation at inference.generation_headers."

    for url in ("gateway", "http:/127.0.0.1:8787/gateway/v1"):
        code, finding = check(write_flat(tmp_path / "other.env"), "--gateway-url", url, "--gateway-capture", "on")
        assert (code, finding["finding"]) == (2, "input_error")
        assert "--gateway-url" in finding["reason"]

    code, finding = check(tmp_path / "other.env", "--gateway-url", GATEWAY, "--gateway-capture", "yes")
    assert (code, finding["finding"]) == (2, "input_error")
    assert "--gateway-capture" in finding["reason"]

    database = tmp_path / "database.env"
    database.write_text(f"POWERCONTEXT_SERVER_DATABASE_URL=not-a-url-{SECRET}\n", encoding="utf-8")
    code, finding = check(database, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["reason"]) == (2, "Core could not read or parse its configuration.")


def test_no_generation_model_means_no_background_route(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    assert check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")[1]["finding"] == "ruled_out"


@pytest.mark.parametrize("mode", ["shadow", "enforcing"])
def test_local_test_model_sends_no_requests_with_protection(tmp_path: Path, mode: str) -> None:
    env_file = tmp_path / ".env"
    protection = json.dumps({"mode": mode})
    env_file.write_text(f"{PREFIX}_GENERATION_MODEL=test\n{PREFIX}_PROTECTION='{protection}'\n", encoding="utf-8")

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert (code, finding["finding"]) == (0, "ruled_out")
    assert "test model" in finding["reason"]


@pytest.mark.parametrize(
    ("content", "expected_code"),
    [
        (
            f"POWERCONTEXT_SERVER_ACCESS_MODE=enforced\nPOWERCONTEXT_SERVER_AUTH_TOKEN={SECRET}\n"
            f"{PREFIX}_GENERATION_MODEL={MODEL}\n{PREFIX}_GENERATION_BASE_URL={GATEWAY}\n"
            f'{PREFIX}_GENERATION_HEADERS=\'{{"Authorization": "Bearer {SECRET}", "X-PowerContext-Turn": "internal"}}\'\n',
            0,
        ),
        (
            f"{PREFIX}_GENERATION_MODEL={MODEL}\n{PREFIX}_GENERATION_BASE_URL={GATEWAY}\n"
            f'{PREFIX}_GENERATION_HEADERS=\'{{"Authorization": "Bearer {SECRET}", "X-PowerContext-Turn": "true"}}\'\n',
            2,
        ),
        (f"{PREFIX}_GENERATION_MODEL={MODEL}\n{PREFIX}_GENERATION_TIMEOUT_SECONDS={SECRET}\n", 2),
        (f'{PREFIX}=\'{{"generation_headers": {{"Authorization": "{SECRET}"\'\n', 2),
        (
            f"{PREFIX}_GENERATION_MODEL={MODEL}\n"
            f"{PREFIX}_GENERATION_HEADERS='{{\"Authorization: Bearer {SECRET}\": null}}'\n",
            2,
        ),
        (f"POWERCONTEXT_SERVER_WORKSPACE='~missing-user/{SECRET}'\n", 2),
    ],
)
def test_output_omits_credentials_headers_and_raw_configuration(
    tmp_path: Path, offline: Path, caplog: pytest.LogCaptureFixture, content: str, expected_code: int
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(content, encoding="utf-8")
    before = env_file.read_bytes(), env_file.stat().st_mtime_ns
    caplog.set_level(logging.DEBUG)

    code, finding = check(env_file, "--gateway-url", GATEWAY, "--gateway-capture", "on")
    assert code == expected_code
    assert finding["finding"] == ("ruled_out" if code == 0 else "input_error")
    assert SECRET not in caplog.text
    assert "Bearer" not in caplog.text
    assert "Authorization" not in caplog.text
    assert (env_file.read_bytes(), env_file.stat().st_mtime_ns) == before
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env"]
    assert not offline.exists()
