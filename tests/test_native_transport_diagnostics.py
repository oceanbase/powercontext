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

"""Doctor resolves native endpoints without making network or configuration changes."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_native_settings(monkeypatch, tmp_path):
    for key in os.environ:
        if key.startswith(("POWERCONTEXT_", "CLAUDE_PLUGIN_OPTION_", "DSH_", "OPENCLAW_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    monkeypatch.setattr("powercontext.cli.antigravity.antigravity_home", lambda: tmp_path / "antigravity")
    for name in (
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "HERMES_HOME",
        "WORKBUDDY_HOME",
        "DSH_HOME",
        "OPENCLAW_STATE_DIR",
    ):
        monkeypatch.setenv(name, str(tmp_path / name))


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _resolve(host: str) -> tuple[str, bool]:
    from powercontext.cli.native_transport import resolve_host_transport

    return resolve_host_transport(host)


def _save_shared(tmp_path: Path, host: str, url: str, consent: bool) -> None:
    _write(
        tmp_path / "clients.json", {"version": 1, "hosts": {host: {"server_url": url, "allow_insecure_http": consent}}}
    )


@pytest.mark.parametrize("host", ["antigravity", "claude-code", "hermes", "openclaw"])
def test_native_http_configuration_is_not_mistaken_for_loopback(host, tmp_path, monkeypatch):
    url = "http://memory.example:8000"
    if host == "antigravity":
        _write(
            tmp_path / "antigravity/plugins/powercontext/powercontext.json",
            {"server_url": url, "allow_insecure_http": True},
        )
        prefix, url_key = "ANTIGRAVITY", "SERVER_URL"
    elif host == "claude-code":
        _write(
            tmp_path / "CLAUDE_CONFIG_DIR/settings.json",
            {
                "pluginConfigs": {
                    "powercontext@powercontext": {"options": {"server_url": url, "allow_insecure_http": True}}
                },
            },
        )
        prefix, url_key = "CLAUDE", "SERVER_URL"
    elif host == "hermes":
        _write(tmp_path / "HERMES_HOME/powercontext/config.json", {"base_url": url, "allow_insecure_http": True})
        prefix, url_key = "HERMES", "BASE_URL"
    else:
        _write(
            tmp_path / "OPENCLAW_STATE_DIR/openclaw.json",
            {
                "plugins": {
                    "entries": {"memory-powercontext": {"config": {"endpoint": url, "allowInsecureHttp": True}}}
                },
            },
        )
        prefix, url_key = "OPENCLAW", "BASE_URL"
    assert _resolve(host) == (url, True)
    monkeypatch.setenv(f"POWERCONTEXT_{prefix}_{url_key}", "http://another.example")
    assert _resolve(host) == ("http://another.example", False)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", "true")
    assert _resolve(host) == ("http://another.example", True)
    monkeypatch.setenv(f"POWERCONTEXT_{prefix}_ALLOW_INSECURE_HTTP", "false")
    assert _resolve(host) == ("http://another.example", False)


def test_claude_option_environment_overrides_native_options(tmp_path, monkeypatch):
    _write(
        tmp_path / "CLAUDE_CONFIG_DIR/settings.json",
        {
            "pluginConfigs": {"powercontext@powercontext": {"options": {"server_url": "https://old.example"}}},
        },
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_SERVER_URL", "http://memory.example/mcp/")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_ALLOW_INSECURE_HTTP", "true")
    assert _resolve("claude-code") == ("http://memory.example", True)


def test_hermes_native_url_precedes_common_url(tmp_path, monkeypatch):
    custom = _write(tmp_path / "custom-hermes.json", {"base_url": "http://memory.example", "allow_insecure_http": True})
    monkeypatch.setenv("POWERCONTEXT_HERMES_CONFIG", str(custom))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://common.example")
    assert _resolve("hermes") == ("http://memory.example", True)


def test_hermes_url_aliases_precede_native_url_without_its_consent(tmp_path, monkeypatch):
    _write(
        tmp_path / "HERMES_HOME/powercontext/config.json",
        {"base_url": "http://memory.example", "allow_insecure_http": True},
    )
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://common.example")
    monkeypatch.setenv("POWERCONTEXT_HERMES_ENDPOINT", "http://endpoint.example")
    installed = tmp_path / "HERMES_HOME/plugins/powercontext/provider.py"
    installed.parent.mkdir(parents=True)
    installed.write_text('os.environ.get("POWERCONTEXT_HERMES_BASE_URL")', encoding="utf-8")  # Like v1.6.4.
    assert _resolve("hermes") == ("http://memory.example", True)
    shutil.copy2(Path(__file__).parents[1] / "integrations/hermes/plugins/powercontext/provider.py", installed)
    assert _resolve("hermes") == ("http://endpoint.example", False)
    monkeypatch.setenv("POWERCONTEXT_HERMES_SERVER_URL", "http://server.example")
    assert _resolve("hermes") == ("http://server.example", False)
    monkeypatch.setenv("POWERCONTEXT_HERMES_BASE_URL", "http://base.example")
    assert _resolve("hermes") == ("http://base.example", False)
    monkeypatch.setenv("POWERCONTEXT_HERMES_BASE_URL", "http://memory.example/mcp")
    assert _resolve("hermes") == ("http://memory.example", True)


def test_openclaw_config_path_and_common_url_precedence(tmp_path, monkeypatch):
    custom = _write(
        tmp_path / "custom-openclaw.json",
        {
            "plugins": {"entries": {"memory-powercontext": {"config": {"endpoint": "https://native.example"}}}},
        },
    )
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(custom))
    assert _resolve("openclaw") == ("https://native.example", False)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "http://common.example")
    assert _resolve("openclaw") == ("http://common.example", False)


def test_workbuddy_native_mcp_template_matches_hook_endpoint(tmp_path, monkeypatch):
    _write(
        tmp_path / "WORKBUDDY_HOME/mcp.json",
        {
            "mcpServers": {"powercontext": {"url": "${POWERCONTEXT_WORKBUDDY_SERVER_URL:-http://memory.example}/mcp"}},
        },
    )
    _save_shared(tmp_path, "workbuddy", "http://memory.example", True)
    assert _resolve("workbuddy") == ("http://memory.example", True)
    monkeypatch.setenv("POWERCONTEXT_WORKBUDDY_SERVER_URL", "http://another.example")
    assert _resolve("workbuddy") == ("http://another.example", False)


def test_workbuddy_saved_url_precedes_common_url(tmp_path, monkeypatch):
    hooks = "integrations/workbuddy/plugins/powercontext/hooks"
    shutil.copytree(Path(__file__).parents[1] / hooks, tmp_path / "WORKBUDDY_HOME/hooks")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://common.example")
    assert _resolve("workbuddy") == ("https://common.example", False)
    _save_shared(tmp_path, "workbuddy", "https://saved.example", False)
    assert _resolve("workbuddy") == ("https://saved.example", False)


def test_workbuddy_divergent_mcp_and_hook_urls_are_reported_unknown(tmp_path):
    _write(
        tmp_path / "WORKBUDDY_HOME/mcp.json",
        {
            "mcpServers": {"powercontext": {"url": "http://native.example/mcp"}},
        },
    )
    _save_shared(tmp_path, "workbuddy", "https://hook.example", False)
    with pytest.raises(ValueError, match="determine"):
        _resolve("workbuddy")


@pytest.mark.parametrize(
    "contents", ["{secret-token: 'secret-value'}", '{"plugins": []}', '{"$include": "private.json"}']
)
def test_unsupported_native_config_is_reported_without_secret_content(tmp_path, contents):
    path = tmp_path / "OPENCLAW_STATE_DIR/openclaw.json"
    path.parent.mkdir(parents=True)
    path.write_text(contents)
    with pytest.raises(ValueError) as caught:
        _resolve("openclaw")
    assert "secret-value" not in str(caught.value)
    assert "private.json" not in str(caught.value)


@pytest.mark.parametrize("consent", ["perhaps", 2, None])
def test_openclaw_native_boolean_is_validated(tmp_path, consent):
    _write(
        tmp_path / "OPENCLAW_STATE_DIR/openclaw.json",
        {
            "plugins": {
                "entries": {
                    "memory-powercontext": {
                        "config": {"endpoint": "https://memory.example", "allowInsecureHttp": consent}
                    }
                }
            },
        },
    )
    with pytest.raises(ValueError):
        _resolve("openclaw")


def test_missing_native_config_preserves_shared_endpoint_and_consent(tmp_path):
    _save_shared(tmp_path, "pi", "http://memory.example", True)
    assert _resolve("pi") == ("http://memory.example", True)


def test_openclaw_without_an_endpoint_is_unconfigured_instead_of_loopback():
    with pytest.raises(ValueError, match="not configured"):
        _resolve("openclaw")


@pytest.mark.parametrize("private_enabled", [False, True], ids=["plugin", "private"])
@pytest.mark.parametrize(
    "host_consent,common_consent,saved_matches,expected",
    [
        (None, None, True, True),
        (None, "false", True, False),
        (None, "invalid", True, None),
        ("false", None, True, False),
        ("invalid", None, True, None),
        ("true", "false", True, True),
        ("false", "true", True, False),
        (None, None, False, False),
    ],
)
def test_minimax_consent_obeys_current_policy_without_replacing_native_endpoint(
    tmp_path, monkeypatch, private_enabled, host_consent, common_consent, saved_matches, expected
):
    profile = tmp_path / "minimax"
    endpoint = "http://native.example:8000"
    entry = {"type": "streamable-http", "url": endpoint + "/mcp"}
    _write(profile / "mcp.json", {"mcpServers": {"powercontext": {**entry, "enabled": private_enabled}}})
    _write(profile / "plugins/powercontext/powercontext.mcp.json", {"mcpServers": {"powercontext": entry}})
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(profile))
    _save_shared(tmp_path, "minimax", endpoint if saved_matches else "http://previous.example:8000", True)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://unrelated.example")
    if host_consent is not None:
        monkeypatch.setenv("POWERCONTEXT_MINIMAX_ALLOW_INSECURE_HTTP", host_consent)
    if common_consent is not None:
        monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", common_consent)
    if expected is None:
        with pytest.raises(ValueError, match="boolean"):
            _resolve("minimax")
    else:
        assert _resolve("minimax") == (endpoint, expected)
