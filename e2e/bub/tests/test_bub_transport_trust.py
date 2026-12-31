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

import asyncio
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
import yaml
from bub import configure
from powercontext_bub import plugin as plugin_module
from powercontext_bub import tools as tools_module
from powercontext_bub.plugin import STATE_KEY, PowerContextPlugin, PowerContextSettings
from pydantic import HttpUrl, ValidationError


def _plugin_with(settings: PowerContextSettings, monkeypatch, tmp_path: Path) -> PowerContextPlugin:
    monkeypatch.setattr(plugin_module, "ensure_config", lambda _: settings)
    return PowerContextPlugin(SimpleNamespace(workspace=tmp_path))


def _tool_settings(plugin: PowerContextPlugin) -> tools_module.ToolSettings:
    return plugin.load_state(message=None, session_id="session-1")[STATE_KEY]


def test_plugin_resolves_parsed_base_url(monkeypatch, tmp_path: Path) -> None:
    settings = PowerContextSettings(base_url=HttpUrl("https://SERVICE.example:443/team/"), allow_insecure_http=False)
    assert settings.resolve_transport() == ("https://service.example/team", False)
    assert _plugin_with(settings, monkeypatch, tmp_path).base_url == "https://service.example/team"


def test_plugin_refuses_a_plaintext_non_loopback_server_by_default(monkeypatch, tmp_path: Path) -> None:
    settings = PowerContextSettings(base_url="http://host-gateway:8000", scope_id="test:scope")
    plugin = _plugin_with(settings, monkeypatch, tmp_path)

    async def prepare() -> None:
        async with plugin._client():
            pass

    with pytest.raises(ValueError, match="non-loopback"):
        asyncio.run(prepare())


class RecordingClient:
    constructions: ClassVar[list[dict[str, Any]]] = []

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        trust_transport_security: bool = False,
        timeout: float | None = None,
        allow_insecure_http: bool = False,
    ) -> None:
        RecordingClient.constructions.append({
            "base_url": base_url,
            "token": token,
            "http_client": http_client,
            "trust_transport_security": trust_transport_security,
            "timeout": timeout,
            "allow_insecure_http": allow_insecure_http,
        })

    async def __aenter__(self) -> RecordingClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        del exc_info


@pytest.fixture
def constructions() -> Any:
    RecordingClient.constructions.clear()
    return RecordingClient.constructions


def test_trusting_the_transport_supplies_the_client_an_explicit_vouched_transport(
    monkeypatch,
    tmp_path: Path,
    constructions: list[dict[str, Any]],
) -> None:
    settings = PowerContextSettings(
        base_url="http://host-gateway:8000",
        scope_id="test:scope",
        trust_transport_security=True,
    )
    monkeypatch.setattr(plugin_module, "PowerContextClient", RecordingClient)
    plugin = _plugin_with(settings, monkeypatch, tmp_path)

    async def open_client() -> None:
        async with plugin._client():
            pass

    asyncio.run(open_client())

    assert len(constructions) == 1
    construction = constructions[0]
    assert construction["base_url"] == "http://host-gateway:8000"
    assert isinstance(construction["http_client"], httpx.AsyncClient)
    assert construction["trust_transport_security"] is True


def test_load_state_carries_the_transport_vouch_to_tool_settings(monkeypatch, tmp_path: Path) -> None:
    refusing = _plugin_with(
        PowerContextSettings(base_url="http://host-gateway:8000", scope_id="test:scope"),
        monkeypatch,
        tmp_path,
    )
    assert _tool_settings(refusing)["trust_transport_security"] is False

    vouched = _plugin_with(
        PowerContextSettings(
            base_url="http://host-gateway:8000",
            scope_id="test:scope",
            trust_transport_security=True,
        ),
        monkeypatch,
        tmp_path,
    )
    assert _tool_settings(vouched)["trust_transport_security"] is True


def test_tools_refuse_a_plaintext_non_loopback_server_by_default(monkeypatch, tmp_path: Path) -> None:
    settings = PowerContextSettings(base_url="http://host-gateway:8000", scope_id="test:scope")
    tool_settings = _tool_settings(_plugin_with(settings, monkeypatch, tmp_path))

    async def open_tool_client() -> None:
        async with tools_module._client(tool_settings):
            pass

    with pytest.raises(ValueError, match="non-loopback"):
        asyncio.run(open_tool_client())


def test_tools_honour_the_operator_transport_vouch(
    monkeypatch,
    tmp_path: Path,
    constructions: list[dict[str, Any]],
) -> None:
    settings = PowerContextSettings(
        base_url="http://host-gateway:8000",
        scope_id="test:scope",
        trust_transport_security=True,
    )
    tool_settings = _tool_settings(_plugin_with(settings, monkeypatch, tmp_path))
    monkeypatch.setattr(plugin_module, "PowerContextClient", RecordingClient)

    async def open_tool_client() -> None:
        async with tools_module._client(tool_settings):
            pass

    asyncio.run(open_tool_client())

    assert len(constructions) == 1
    construction = constructions[0]
    assert construction["base_url"] == "http://host-gateway:8000"
    assert isinstance(construction["http_client"], httpx.AsyncClient)
    assert construction["trust_transport_security"] is True


@pytest.mark.parametrize("trust_transport_security", [False, True])
def test_api_token_reaches_both_plugin_and_tools(
    monkeypatch,
    tmp_path: Path,
    constructions: list[dict[str, Any]],
    trust_transport_security: bool,
) -> None:
    # An authenticated Server rejects a client without the token, so both the hooks and the tools must send it.
    monkeypatch.setenv("POWERCONTEXT_BUB_API_TOKEN", "bub-server-token")
    settings = PowerContextSettings(
        base_url="https://powercontext.example",
        scope_id="test:scope",
        trust_transport_security=trust_transport_security,
    )
    monkeypatch.setattr(plugin_module, "PowerContextClient", RecordingClient)
    plugin = _plugin_with(settings, monkeypatch, tmp_path)

    async def open_clients() -> None:
        async with plugin._client():
            pass
        async with tools_module._client(_tool_settings(plugin)):
            pass

    asyncio.run(open_clients())

    assert [construction["token"] for construction in constructions] == ["bub-server-token", "bub-server-token"]
    assert "bub-server-token" not in repr(settings)


def test_invalid_settings_do_not_reveal_the_api_token() -> None:
    # Bub logs a plugin's configuration error and keeps it in the plugin status.
    with pytest.raises(ValidationError) as error:
        PowerContextSettings(
            base_url="http://127.0.0.1:8000?x=1",
            api_token="bub-server-token",  # noqa: S106 - test credential.
        )

    assert "bub-server-token" not in str(error.value)


def test_plaintext_opt_in_reaches_both_plugin_and_tools(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    settings = PowerContextSettings(base_url="http://host-gateway:8000", allow_insecure_http=True)
    plugin = _plugin_with(settings, monkeypatch, tmp_path)

    async def open_clients() -> None:
        async with plugin._client():
            pass
        async with tools_module._client(_tool_settings(plugin)):
            pass

    asyncio.run(open_clients())


def test_bub_host_false_overrides_common_plaintext_opt_in(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "http://host-gateway:8000")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setenv("POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP", "false")
    settings = PowerContextSettings()
    assert str(settings.base_url).rstrip("/") == "http://host-gateway:8000"
    assert settings.allow_insecure_http is False
    assert PowerContextSettings(allow_insecure_http=True).allow_insecure_http is True
    plugin = _plugin_with(settings, monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="non-loopback"):
        plugin._client()


def test_bub_non_transport_settings_keep_bub_environment_precedence(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_BUB_SCOPE_ID", "environment-scope")
    assert PowerContextSettings(scope_id="file-scope").scope_id == "environment-scope"


def test_bub_does_not_transfer_saved_consent_when_copying_settings(monkeypatch, tmp_path: Path) -> None:
    config = tmp_path / "clients.json"
    config.write_text(
        json.dumps({
            "version": 1,
            "hosts": {
                "bub": {
                    "server_url": "http://memory.example",
                    "allow_insecure_http": True,
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(config))
    settings = PowerContextSettings().model_copy(update={"base_url": "http://other.example"})
    plugin = _plugin_with(settings, monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="non-loopback"):
        plugin._client()


FILE_URL = "http://file.example:8000"
VARIABLE_URL = "http://variable.example:8000"


@pytest.fixture
def load_plugin(monkeypatch, tmp_path: Path) -> Iterator[Callable[..., PowerContextPlugin]]:
    """Start the plugin from a Bub configuration file, read by Bub's own loader."""
    for name in [name for name in os.environ if name.startswith("POWERCONTEXT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    config = tmp_path / "config.yml"

    def load(**section: Any) -> PowerContextPlugin:
        config.write_text(yaml.safe_dump({"powercontext": section}), encoding="utf-8")
        configure.load(config)
        return PowerContextPlugin(SimpleNamespace(workspace=tmp_path))

    yield load
    configure.load(tmp_path / "absent.yml")


async def _open(client: Any) -> None:
    async with client:
        pass


@pytest.mark.parametrize("variable", ["POWERCONTEXT_BUB_BASE_URL", "POWERCONTEXT_BUB_SERVER_URL"])
def test_bub_address_variable_overrides_the_configuration_file(monkeypatch, load_plugin, variable: str) -> None:
    monkeypatch.setenv(variable, "https://variable.example")
    plugin = load_plugin(base_url="https://file.example")
    assert plugin.base_url == "https://variable.example"
    assert _tool_settings(plugin)["base_url"] == "https://variable.example"


def test_bub_configuration_file_stays_ahead_of_shared_and_saved_addresses(
    monkeypatch, load_plugin, tmp_path: Path
) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://shared.example")
    (tmp_path / "clients.json").write_text(
        json.dumps({"version": 1, "hosts": {"bub": {"server_url": "https://saved.example"}}}), encoding="utf-8"
    )
    assert load_plugin(base_url="https://file.example").base_url == "https://file.example"
    assert load_plugin().base_url == "https://shared.example"


@pytest.mark.parametrize("allowed", [False, True])
def test_bub_consent_variable_overrides_the_configuration_file(monkeypatch, load_plugin, allowed: bool) -> None:
    monkeypatch.setenv("POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP", str(allowed).lower())
    plugin = load_plugin(base_url=FILE_URL, allow_insecure_http=not allowed)
    assert plugin.allow_insecure_http is allowed
    assert _tool_settings(plugin)["allow_insecure_http"] is allowed


@pytest.mark.parametrize("variable", ["POWERCONTEXT_BUB_BASE_URL", "POWERCONTEXT_CLIENT_SERVER_URL"])
def test_bub_file_consent_does_not_cover_an_address_from_a_variable(monkeypatch, load_plugin, variable: str) -> None:
    monkeypatch.setenv(variable, VARIABLE_URL)
    file_address = {"base_url": FILE_URL} if variable == "POWERCONTEXT_BUB_BASE_URL" else {}
    plugin = load_plugin(**file_address, allow_insecure_http=True)
    assert plugin.base_url == VARIABLE_URL
    with pytest.raises(ValueError, match="non-loopback"):
        plugin._client()
    with pytest.raises(ValueError, match="non-loopback"):
        tools_module._client(_tool_settings(plugin))

    monkeypatch.setenv("POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP", "true")
    assert load_plugin(**file_address, allow_insecure_http=True).allow_insecure_http is True


def test_bub_file_consent_covers_the_file_address(monkeypatch, load_plugin) -> None:
    assert load_plugin(base_url=FILE_URL, allow_insecure_http=True).allow_insecure_http is True
    # The same address repeated in the variable is still the one the file consents to.
    monkeypatch.setenv("POWERCONTEXT_BUB_BASE_URL", f"{FILE_URL}/")
    assert load_plugin(base_url=FILE_URL, allow_insecure_http=True).allow_insecure_http is True


def test_bub_file_refusal_applies_to_an_address_from_a_variable(monkeypatch, load_plugin) -> None:
    monkeypatch.setenv("POWERCONTEXT_BUB_BASE_URL", VARIABLE_URL)
    monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", "true")
    assert load_plugin(base_url=FILE_URL, allow_insecure_http=False).allow_insecure_http is False


@pytest.mark.parametrize("trusted", [True, 1, "t"])
@pytest.mark.parametrize("variable", ["POWERCONTEXT_BUB_BASE_URL", "POWERCONTEXT_CLIENT_SERVER_URL"])
def test_bub_file_transport_vouch_does_not_cover_an_address_from_a_variable(
    monkeypatch, load_plugin, variable: str, trusted: object
) -> None:
    monkeypatch.setenv(variable, VARIABLE_URL)
    file_address = {"base_url": FILE_URL} if variable == "POWERCONTEXT_BUB_BASE_URL" else {}
    plugin = load_plugin(**file_address, trust_transport_security=trusted)
    assert plugin.base_url == VARIABLE_URL
    with pytest.raises(ValueError, match="non-loopback"):
        asyncio.run(_open(plugin._client()))
    with pytest.raises(ValueError, match="non-loopback"):
        asyncio.run(_open(tools_module._client(_tool_settings(plugin))))

    monkeypatch.setenv("POWERCONTEXT_BUB_TRUST_TRANSPORT_SECURITY", "true")
    plugin = load_plugin(**file_address, trust_transport_security=False)
    asyncio.run(_open(plugin._client()))
    asyncio.run(_open(tools_module._client(_tool_settings(plugin))))


@pytest.mark.parametrize("variable_url", [None, f"{FILE_URL}/"])
def test_bub_file_transport_vouch_covers_the_file_address(monkeypatch, load_plugin, variable_url: str | None) -> None:
    if variable_url is not None:
        monkeypatch.setenv("POWERCONTEXT_BUB_BASE_URL", variable_url)
    plugin = load_plugin(base_url=FILE_URL, trust_transport_security=1)
    asyncio.run(_open(plugin._client()))
    asyncio.run(_open(tools_module._client(_tool_settings(plugin))))
