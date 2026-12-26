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

"""Validated process configuration for the PowerContext Codex plugin."""

from __future__ import annotations

import ipaddress
import json
import os
import stat
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from powercontext_lifecycle.client_config import parse_boolean, resolve_allow_insecure_http
from powercontext_lifecycle.scope_binding import ScopeBindingSettings
from powercontext_lifecycle.user_prompt_submit import PromptSettings
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from typing_extensions import override

_MCP_CONFIGURATION_PATH = Path(__file__).with_name(".mcp.json")
# Kept in lockstep with powercontext.transport.LOOPBACK_HOSTS; the plugin ships
# isolated and cannot import powercontext, so tests pin the two copies together.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_AUTHORIZATION_ENVIRONMENT = {"Authorization": "POWERCONTEXT_CODEX_AUTHORIZATION"}


def _is_loopback_host(host: str) -> bool:
    """Mirror ``powercontext.transport.is_loopback_host`` for the isolated plugin."""

    normalized = host.strip().lower()
    if normalized in _LOOPBACK_HOSTS:
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return address.is_loopback and getattr(address, "ipv4_mapped", None) is None


class _McpEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    type: Literal["http"]
    url: str
    required: bool
    env_http_headers: dict[str, str]
    http_headers_helper: str | None = None

    @model_validator(mode="after")
    def validate_url(self) -> _McpEndpoint:
        _http_base_url(self.url, allow_insecure_http=True)
        if self.env_http_headers != _AUTHORIZATION_ENVIRONMENT:
            raise ValueError("MCP authorization must use the PowerContext Codex environment")  # noqa: TRY003
        return self


class _McpConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    mcp_servers: dict[str, _McpEndpoint] = Field(alias="mcpServers")

    @model_validator(mode="after")
    def validate_server_set(self) -> _McpConfiguration:
        if set(self.mcp_servers) != {"powercontext"}:
            raise ValueError("MCP configuration must define only the PowerContext server")  # noqa: TRY003
        return self


class BootstrapHandoff(BaseModel):
    """One explicitly selected exact committed Handoff."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    family: Literal["handoff"] = "handoff"
    artifact_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)

    @field_validator("artifact_id")
    @classmethod
    def validate_artifact_id(cls, value: str) -> str:
        if value != value.strip() or not value.isascii() or not value.isprintable():
            raise ValueError("bootstrap Handoff identity must be printable ASCII")  # noqa: TRY003
        return value


class _McpEndpointSettingsSource(PydanticBaseSettingsSource):
    """Follow Codex's user MCP override, even when multiple Codex homes share clients.json."""

    @override
    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        if field_name == "server_url":
            return self()["server_url"], field_name, False
        return None, field_name, False

    @override
    def __call__(self) -> dict[str, Any]:
        try:
            with (_codex_home() / "config.toml").open("rb") as stream:
                servers = tomllib.load(stream).get("mcp_servers", {})
        except FileNotFoundError:
            servers = {}
        if isinstance(servers, dict):
            if "powercontext" not in servers:
                return {"server_url": _server_url_from_mcp_configuration(), "managed_mcp": False}
            entry = servers["powercontext"]
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                grants = entry.get("http_headers_helper_env_vars", [])
                return {
                    "server_url": _http_base_url(entry["url"], allow_insecure_http=True),
                    "managed_mcp": isinstance(grants, list) and "POWERCONTEXT_MCP_BINDING" in grants,
                }
        raise ValueError("Invalid Codex PowerContext MCP configuration")  # noqa: TRY003


class _StoredAuthorizationSettingsSource(PydanticBaseSettingsSource):
    """Load setup-managed authorization below explicit and environment settings."""

    @override
    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        if field_name == "authorization":
            return self().get("authorization"), field_name, False
        return None, field_name, False

    @override
    def __call__(self) -> dict[str, Any]:
        authorization = _stored_authorization(self.current_state["server_url"])
        return {"authorization": authorization} if authorization else {}


class CodexPluginSettings(BaseSettings):
    """Validated configuration loaded once by a plugin entry point."""

    model_config = SettingsConfigDict(
        env_prefix="POWERCONTEXT_CODEX_",
        extra="ignore",
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    server_url: str = Field(default="", repr=False)
    managed_mcp: bool = Field(default=False, exclude=True, repr=False)
    allow_insecure_http: bool | None = None
    authorization: SecretStr | None = Field(default=None, repr=False)
    scope_id: str | None = None
    context_assembly: dict[str, Any] | None = None
    bootstrap_context: bool = False
    bootstrap_max_bytes: int = Field(default=4096, ge=512, le=8192)
    bootstrap_handoff: BootstrapHandoff | None = None
    include_code: bool = False
    prompt_recall: bool = True
    capture_prompts: bool = True
    flush_on_capture: bool = False
    request_timeout_seconds: float = Field(default=3.0, gt=0)
    http_budget_seconds: float = Field(default=6.0, gt=0)
    flush_max_calls: int = Field(default=4, ge=1, le=16)

    @field_validator("allow_insecure_http", mode="before")
    @classmethod
    def validate_http_consent(cls, value: object) -> bool | None:
        return None if value is None else parse_boolean(value)

    @model_validator(mode="after")
    def validate_transport(self) -> CodexPluginSettings:
        self.allow_insecure_http = resolve_allow_insecure_http(
            self.server_url,
            host="codex",
            host_environment="POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP",
            explicit=self.allow_insecure_http,
            saved=_home_transport(self.server_url) if self.managed_mcp else None,
        )
        _http_base_url(f"{self.server_url}/mcp", allow_insecure_http=self.allow_insecure_http)
        return self

    @field_validator("server_url")
    @classmethod
    def require_mcp_endpoint_source(cls, value: str) -> str:
        if not value:
            raise ValueError("PowerContext Server URL must come from MCP configuration")  # noqa: TRY003
        return value

    @field_validator("authorization")
    @classmethod
    def validate_authorization(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value().strip():
            return None
        authorization = value.get_secret_value()
        scheme, separator, credential = authorization.partition(" ")
        if (
            not separator
            or scheme.casefold() != "bearer"
            or not credential
            or not credential.isascii()
            or not credential.isprintable()
            or any(character.isspace() for character in credential)
        ):
            raise ValueError("Codex authorization must be a valid Bearer header")  # noqa: TRY003
        return value

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            _McpEndpointSettingsSource(settings_cls),
            init_settings,
            env_settings,
            dotenv_settings,
            _StoredAuthorizationSettingsSource(settings_cls),
            file_secret_settings,
        )

    @field_validator("scope_id")
    @classmethod
    def normalize_scope_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    def scope_binding_settings(self) -> ScopeBindingSettings:
        """Return the values that the Scope client uses, with the authorization unwrapped."""

        return ScopeBindingSettings(
            server_url=self.server_url,
            authorization=None if self.authorization is None else self.authorization.get_secret_value(),
            scope_id=self.scope_id,
            request_timeout_seconds=self.request_timeout_seconds,
        )

    def prompt_settings(self) -> PromptSettings:
        """Return the values that the prompt flow uses."""

        return PromptSettings(
            scope_binding=self.scope_binding_settings(),
            include_code=self.include_code,
            context_assembly=self.context_assembly,
            prompt_recall=self.prompt_recall,
            capture_prompts=self.capture_prompts,
            flush_on_capture=self.flush_on_capture,
            flush_max_calls=self.flush_max_calls,
        )


# The PreToolUse and Stop hooks run under a 10-second host deadline (hooks.json). Keep their HTTP budget below it so
# uv/Python start-up and the hook's output fit inside the limit; a hook killed at the deadline returns no decision.
_HOOK_HOST_TIMEOUT_SECONDS = 10.0
_HOOK_STARTUP_AND_OUTPUT_MARGIN_SECONDS = 2.0


def host_bounded_http_budget(configured_seconds: float) -> float:
    """Bound a deadline-gated hook's HTTP budget below the host process deadline."""

    return min(configured_seconds, _HOOK_HOST_TIMEOUT_SECONDS - _HOOK_STARTUP_AND_OUTPUT_MARGIN_SECONDS)


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def _home_transport(server_url: str) -> dict[str, Any]:
    """A shared clients.json may have been written from a different Codex home."""
    parsed = urlsplit(server_url)
    if parsed.scheme != "http" or _is_loopback_host(parsed.hostname or ""):
        return {}
    path = _codex_home() / "powercontext" / "transport.json"
    try:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return {}
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (
        not isinstance(saved, dict)
        or saved.get("managed_by") != "powercontext setup codex"
        or type(saved.get("version")) is not int
        or saved["version"] != 1
    ):
        return {}
    return saved if saved.get("server_url") == server_url else {}


def _server_url_from_mcp_configuration() -> str:
    configuration = _McpConfiguration.model_validate_json(_MCP_CONFIGURATION_PATH.read_text())
    return _http_base_url(configuration.mcp_servers["powercontext"].url, allow_insecure_http=True)


def _stored_authorization(server_url: str, *, credential_file: Path | None = None) -> str | None:
    path = credential_file or _codex_home() / "powercontext" / "credentials.json"
    try:
        if path.is_symlink() or not path.is_file() or (os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return None
        stored_url, authorization = payload.get("server_url"), payload.get("authorization")
        if not isinstance(stored_url, str) or not isinstance(authorization, str):
            return None
        effective_mcp_url = (
            server_url if urlsplit(server_url).path.rstrip("/").endswith("/mcp") else f"{server_url.rstrip('/')}/mcp"
        )
        if _http_base_url(f"{stored_url.rstrip('/')}/mcp", allow_insecure_http=True) != _http_base_url(
            effective_mcp_url, allow_insecure_http=True
        ):
            return None
        scheme, separator, credential = authorization.partition(" ")
        if (
            scheme.casefold() != "bearer"
            or not separator
            or not credential
            or not credential.isascii()
            or not credential.isprintable()
            or any(character.isspace() for character in credential)
        ):
            return None
        else:
            return authorization
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _http_base_url(mcp_url: str, *, allow_insecure_http: bool = False) -> str:
    normalized = mcp_url.rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("PowerContext MCP URL must not contain credentials")  # noqa: TRY003
    if parsed.hostname is None or parsed.scheme not in {"http", "https"}:
        raise ValueError("PowerContext MCP URL must use HTTP or HTTPS")  # noqa: TRY003
    if parsed.query or parsed.fragment:
        raise ValueError("PowerContext MCP URL must not contain a query or fragment")  # noqa: TRY003
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname) and not allow_insecure_http:
        raise ValueError("unencrypted PowerContext MCP URLs must be loopback addresses")  # noqa: TRY003
    mcp_path = parsed.path.rstrip("/")
    if not mcp_path.endswith("/mcp"):
        raise ValueError("PowerContext MCP URL path must end with /mcp")  # noqa: TRY003
    base_path = mcp_path.removesuffix("/mcp")
    return urlunsplit((parsed.scheme, parsed.netloc, base_path, "", "")).rstrip("/")


__all__ = ["BootstrapHandoff", "CodexPluginSettings"]
