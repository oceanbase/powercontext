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

"""Read-only, offline check for potential Gateway capture feedback loops."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import ValidationError
from pydantic_settings import SettingsError

from powercontext.env_file import EnvironmentFileError
from powercontext.server.configuration import ServerConfigurationError, server_settings_context
from powercontext.server.settings import ServerSettings

Finding = Literal[
    "potential_feedback_loop",
    "ruled_out",
    "insufficient_information",
    "invalid_configuration",
    "invalid_input",
]
CaptureSetting = Literal["enabled", "disabled", "unknown"]
EndpointSource = Literal[
    "generation_base_url",
    "openai_base_url_env",
    "anthropic_base_url_env",
    "azure_openai_endpoint_env",
    "cli_provider",
    "sdk_default",
    "none",
]
RouteStatus = Literal["matches_gateway", "differs_unverified", "verified_direct", "proxy_unresolved", "unknown"]
TurnHeaderStatus = Literal["absent", "valid_internal", "invalid", "not_applicable"]
ConfigSource = Literal["env_file", "process_env", "mapping"]
PrecedenceMode = Literal["env_file_authoritative", "process_env_overrides", "process_env", "mapping_authoritative"]

EXIT_CODES: dict[Finding, int] = {
    "ruled_out": 0,
    "potential_feedback_loop": 1,
    "invalid_configuration": 2,
    "invalid_input": 2,
    "insufficient_information": 3,
}

TURN_HEADER_NAME = "X-PowerContext-Turn"
_TURN_HEADER_KEY = "x-powercontext-turn"
_MAX_HEADER_ID_BYTES = 256
_OPENAI_PROVIDERS = frozenset({"openai", "openai-chat", "openai-responses"})
_AZURE_PROVIDERS = frozenset({"azure", "azure-responses"})
_CUSTOM_HEADER_PROVIDERS = _OPENAI_PROVIDERS | _AZURE_PROVIDERS
_CLI_PROVIDERS = frozenset({"claude-cli", "gemini-cli", "grok", "openai-codex", "qwen", "kimi"})


@dataclass(frozen=True)
class NormalizedEndpoint:
    """Canonicalized HTTP endpoint without credentials, query string, or fragment."""

    scheme: str
    hostname: str
    port: int
    path: str
    query: str
    redacted_url: str
    had_sensitive_parts: bool

    def matches(self, other: NormalizedEndpoint) -> bool:
        """Compare endpoints ignoring trailing slashes and default ports."""
        return (
            self.scheme == other.scheme
            and self.hostname == other.hostname
            and self.port == other.port
            and self.path == other.path
            and self.query == other.query
        )


@dataclass(frozen=True)
class CheckDetails:
    """Redacted diagnostic fields shared identically by text and JSON outputs."""

    config_source: ConfigSource
    precedence: PrecedenceMode
    generation_model_configured: bool
    generation_endpoint_source: EndpointSource
    effective_endpoint: str | None
    effective_endpoint_had_sensitive_parts: bool
    gateway_endpoint: str | None
    gateway_endpoint_had_sensitive_parts: bool
    route_status: RouteStatus
    gateway_capture: CaptureSetting
    turn_header_status: TurnHeaderStatus
    gateway_http_status: int | None
    proxy_env_vars_present: tuple[str, ...]
    error_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckReport:
    """Single source of truth rendered as both terminal text and JSON."""

    schema_version: str
    scope: str
    finding: Finding
    reason: str
    next_step: str
    checks: CheckDetails
    debug: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope,
            "finding": self.finding,
            "reason": self.reason,
            "next_step": self.next_step,
            "checks": asdict(self.checks),
        }
        payload["checks"]["proxy_env_vars_present"] = list(self.checks.proxy_env_vars_present)
        payload["checks"]["error_fields"] = list(self.checks.error_fields)
        if self.debug is not None:
            payload["debug"] = self.debug
        return payload


@dataclass(frozen=True)
class _LoadedConfig:
    settings: ServerSettings
    effective_env: dict[str, str]


@dataclass(frozen=True)
class _EndpointResolution:
    source: EndpointSource
    endpoint: NormalizedEndpoint | None
    error_report: CheckReport | None = None


@dataclass(frozen=True)
class _TurnHeaderEvaluation:
    status: TurnHeaderStatus
    problem_code: str | None


def _parse_endpoint(raw_url: str) -> NormalizedEndpoint | None:
    """Parse and normalize an HTTP(S) URL while discarding userinfo, query, and fragment from display."""
    stripped = raw_url.strip()
    if not stripped:
        return None
    try:
        parts = urlsplit(stripped)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return None
    hostname = parts.hostname.lower()
    default_port = 80 if scheme == "http" else 443
    effective_port = default_port if port is None else port
    path = parts.path.rstrip("/")
    had_sensitive_parts = bool(
        parts.username is not None or parts.password is not None or parts.query or parts.fragment
    )
    host_display = _format_host(hostname)
    port_suffix = "" if effective_port == default_port else f":{effective_port}"
    redacted_url = f"{scheme}://{host_display}{port_suffix}{path}"
    return NormalizedEndpoint(
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        path=path,
        query=parts.query,
        redacted_url=redacted_url,
        had_sensitive_parts=had_sensitive_parts,
    )


def _format_host(hostname: str) -> str:
    try:
        parsed_ip = ip_address(hostname)
    except ValueError:
        return hostname
    return f"[{parsed_ip}]" if parsed_ip.version == 6 else str(parsed_ip)


def _evaluate_turn_header(headers: Mapping[str, Any]) -> _TurnHeaderEvaluation:
    """Match Gateway ``internal_turn`` header validation without exposing header values."""
    matches = [value for name, value in headers.items() if name.casefold() == _TURN_HEADER_KEY]
    if not matches:
        return _TurnHeaderEvaluation(status="absent", problem_code=None)
    if len(matches) > 1:
        return _TurnHeaderEvaluation(status="invalid", problem_code="multiple_values")
    secret = matches[0]
    raw_value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
    if not raw_value:
        return _TurnHeaderEvaluation(status="invalid", problem_code="empty")
    try:
        raw_bytes = raw_value.encode("ascii")
    except UnicodeEncodeError:
        return _TurnHeaderEvaluation(status="invalid", problem_code="non_ascii")
    if len(raw_bytes) > _MAX_HEADER_ID_BYTES:
        return _TurnHeaderEvaluation(status="invalid", problem_code="too_long")
    if not all(0x21 <= byte <= 0x7E for byte in raw_bytes):
        return _TurnHeaderEvaluation(status="invalid", problem_code="non_graphic_ascii")
    if raw_bytes.lower() == b"internal":
        return _TurnHeaderEvaluation(status="valid_internal", problem_code=None)
    return _TurnHeaderEvaluation(status="invalid", problem_code="unexpected_value")


def _effective_turn_headers(loaded: _LoadedConfig) -> Mapping[str, Any]:
    """Resolve the marker as the configured SDK will, without constructing a client.

    The OpenAI and Anthropic SDKs parse ambient custom headers, spread the
    explicit Core defaults over that case-sensitive mapping, then fold names
    case-insensitively while building the request. Preserve that order (including
    repeated differently-cased ambient names); never return unrelated headers.
    """
    inference = loaded.settings.inference
    provider = _provider_name(inference.generation_model)
    if provider in _CUSTOM_HEADER_PROVIDERS:
        variable = "OPENAI_CUSTOM_HEADERS"
    elif provider == "anthropic":
        variable = "ANTHROPIC_CUSTOM_HEADERS"
    else:
        return inference.generation_headers
    merged: dict[str, Any] = {}
    for line in loaded.effective_env.get(variable, "").split("\n"):
        name, separator, value = line.partition(":")
        if separator and name.strip().casefold() == _TURN_HEADER_KEY:
            merged[name.strip()] = value.strip()
    merged.update({
        name: value for name, value in inference.generation_headers.items() if name.casefold() == _TURN_HEADER_KEY
    })
    # Like the SDK request builders, a later spelling of the same HTTP header
    # replaces an earlier spelling; it is not a second on-wire header value.
    return {name.casefold(): value for name, value in merged.items()}


def _provider_name(generation_model: str | None) -> str | None:
    if not generation_model or ":" not in generation_model:
        return None
    return generation_model.split(":", maxsplit=1)[0].strip().lower()


def _matches_no_proxy_entry(hostname: str, port: int | None, entry: str, *, scheme: str) -> bool:
    """Mirror HTTPX URLPattern matching for one NO_PROXY entry.

    HTTPX treats a scheme-qualified entry (for example
    http://127.0.0.1:8080) as scheme- and port-specific. An unqualified
    host matches either scheme, while a default HTTP(S) port is represented as
    None by HTTPX, so :80/:443 do not match an implicit default port.
    """
    candidate = entry.strip().lower()
    if not candidate:
        return False
    if candidate == "*":
        return True
    entry_scheme: str | None = None
    if "://" in candidate:
        try:
            parsed = urlsplit(candidate)
            entry_scheme = parsed.scheme.lower()
            if entry_scheme == "all":
                entry_scheme = None
            elif entry_scheme not in {"http", "https"}:
                return False
            entry_host = (parsed.hostname or "").lower()
            entry_port = parsed.port
        except ValueError:
            return False
        if not entry_host:
            return False
    else:
        entry_host, entry_port = _split_no_proxy_entry(candidate)
    if entry_scheme is not None and entry_scheme != scheme:
        return False
    if entry_port is not None:
        default_port = 80 if (entry_scheme or scheme) == "http" else 443 if (entry_scheme or scheme) == "https" else None
        normalized_entry_port = None if default_port is not None and entry_port == default_port else entry_port
        if normalized_entry_port != port:
            return False
    if entry_scheme is not None:
        return hostname == entry_host
    if entry_host.startswith("."):
        return hostname.endswith(entry_host) and len(hostname) > len(entry_host)
    if entry_host == "localhost":
        return hostname == entry_host
    return hostname == entry_host or hostname.endswith(f".{entry_host}")


def _split_no_proxy_entry(entry: str) -> tuple[str, int | None]:
    if entry.startswith("[") and "]" in entry:
        closing = entry.index("]")
        host = entry[1:closing]
        rest = entry[closing + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    if entry.count(":") == 1:
        host, maybe_port = entry.rsplit(":", maxsplit=1)
        if maybe_port.isdigit():
            return host, int(maybe_port)
    return entry, None


def _effective_proxy_name(env: Mapping[str, str], scheme: str) -> str | None:
    # An empty lowercase value clears its uppercase counterpart, but leaves ALL_PROXY available.
    for lower in (f"{scheme}_proxy", "all_proxy"):
        name = lower if lower in env else lower.upper()
        if env.get(name, "").strip():
            return name
    return None


def _active_proxy_var_names(env: Mapping[str, str], endpoint: NormalizedEndpoint | None) -> tuple[str, ...]:
    """Return names (never values) of proxy environment variables that may affect the target."""
    if endpoint is None:
        active = {_effective_proxy_name(env, scheme) for scheme in ("http", "https")}
        return tuple(sorted(name for name in active if name is not None))
    proxy_port = None if (
        (endpoint.scheme == "http" and endpoint.port == 80)
        or (endpoint.scheme == "https" and endpoint.port == 443)
    ) else endpoint.port
    no_proxy = env.get("no_proxy", env.get("NO_PROXY", ""))
    if no_proxy and any(
        _matches_no_proxy_entry(endpoint.hostname, proxy_port, item, scheme=endpoint.scheme)
        for item in no_proxy.split(",")
    ):
        return ()
    proxy = _effective_proxy_name(env, endpoint.scheme)
    return (proxy,) if proxy else ()


def _safe_error_fields(cause: Exception) -> tuple[str, ...]:
    if isinstance(cause, ValidationError):
        paths: list[str] = []
        for problem in cause.errors():
            loc = ".".join(str(part) for part in problem.get("loc", ()))
            if loc and loc not in paths:
                paths.append(loc)
        return tuple(paths)
    return ()


def _safe_config_error_reason(cause: Exception) -> str:
    if isinstance(cause, EnvironmentFileError):
        return "Core configuration environment file could not be parsed safely; check file syntax, encoding, and duplicate keys."
    if isinstance(cause, OSError):
        return "Core configuration environment file could not be read."
    if isinstance(cause, ValidationError):
        fields = _safe_error_fields(cause)
        if fields:
            return f"Core configuration failed validation for field(s): {', '.join(fields)}."
        return "Core configuration failed validation."
    if isinstance(cause, SettingsError):
        return "Core configuration could not be parsed from environment settings."
    return "Core configuration is invalid."


def _load_core_config(
    *,
    env_file: Path | None,
    environment: Mapping[str, str] | None,
    process_environment_overrides: bool,
) -> tuple[_LoadedConfig | None, CheckReport | None, ConfigSource, PrecedenceMode]:
    if env_file is not None:
        source: ConfigSource = "env_file"
        precedence: PrecedenceMode = (
            "process_env_overrides" if process_environment_overrides else "env_file_authoritative"
        )
    elif environment is not None:
        source = "mapping"
        precedence = "mapping_authoritative"
    else:
        source = "process_env"
        precedence = "process_env"

    try:
        with server_settings_context(
            env_file=env_file,
            environment=environment,
            process_environment_overrides=process_environment_overrides,
        ) as settings:
            effective_env = {str(key): str(value) for key, value in os.environ.items()}
    except ServerConfigurationError as error:
        cause = error.cause
        fields = _safe_error_fields(cause)
        report = _make_report(
            finding="invalid_configuration",
            reason=_safe_config_error_reason(cause),
            next_step="Fix the reported Core configuration settings without weakening credentials or headers, then re-run this check.",
            config_source=source,
            precedence=precedence,
            generation_model_configured=False,
            generation_endpoint_source="none",
            effective_endpoint=None,
            effective_endpoint_had_sensitive_parts=False,
            gateway_endpoint=None,
            gateway_endpoint_had_sensitive_parts=False,
            route_status="unknown",
            gateway_capture="unknown",
            turn_header_status="not_applicable",
            gateway_http_status=None,
            proxy_env_vars_present=(),
            error_fields=fields,
            debug={"error_type": type(cause).__name__, "error_fields": list(fields)},
        )
        return None, report, source, precedence
    return _LoadedConfig(settings=settings, effective_env=effective_env), None, source, precedence


def _make_report(
    *,
    finding: Finding,
    reason: str,
    next_step: str,
    config_source: ConfigSource,
    precedence: PrecedenceMode,
    generation_model_configured: bool,
    generation_endpoint_source: EndpointSource,
    effective_endpoint: NormalizedEndpoint | None,
    effective_endpoint_had_sensitive_parts: bool,
    gateway_endpoint: NormalizedEndpoint | None,
    gateway_endpoint_had_sensitive_parts: bool,
    route_status: RouteStatus,
    gateway_capture: CaptureSetting,
    turn_header_status: TurnHeaderStatus,
    gateway_http_status: int | None,
    proxy_env_vars_present: tuple[str, ...],
    error_fields: tuple[str, ...] = (),
    debug: dict[str, Any] | None = None,
) -> CheckReport:
    details = CheckDetails(
        config_source=config_source,
        precedence=precedence,
        generation_model_configured=generation_model_configured,
        generation_endpoint_source=generation_endpoint_source,
        effective_endpoint=None if effective_endpoint is None else effective_endpoint.redacted_url,
        effective_endpoint_had_sensitive_parts=effective_endpoint_had_sensitive_parts,
        gateway_endpoint=None if gateway_endpoint is None else gateway_endpoint.redacted_url,
        gateway_endpoint_had_sensitive_parts=gateway_endpoint_had_sensitive_parts,
        route_status=route_status,
        gateway_capture=gateway_capture,
        turn_header_status=turn_header_status,
        gateway_http_status=gateway_http_status,
        proxy_env_vars_present=proxy_env_vars_present,
        error_fields=error_fields,
    )
    return CheckReport(
        schema_version="1",
        scope="background_generation_route",
        finding=finding,
        reason=reason,
        next_step=next_step,
        checks=details,
        debug=debug,
    )


def _resolve_effective_endpoint(
    loaded: _LoadedConfig,
    *,
    source: ConfigSource,
    precedence: PrecedenceMode,
    gateway_endpoint: NormalizedEndpoint | None,
    gateway_capture: CaptureSetting,
    turn_header_status: TurnHeaderStatus,
) -> _EndpointResolution:
    inference = loaded.settings.inference
    if inference.generation_model is None:
        return _EndpointResolution(source="none", endpoint=None)
    if inference.generation_base_url is not None:
        resolution = _EndpointResolution(
            source="generation_base_url", endpoint=_parse_endpoint(str(inference.generation_base_url))
        )
    else:
        resolution = _resolve_fallback_endpoint(loaded)
    fields = {
        "generation_base_url": "inference.generation_base_url",
        "openai_base_url_env": "OPENAI_BASE_URL",
        "azure_openai_endpoint_env": "AZURE_OPENAI_ENDPOINT",
        "anthropic_base_url_env": "ANTHROPIC_BASE_URL",
    }
    field = fields.get(resolution.source)
    if resolution.endpoint is not None or field is None:
        return resolution
    # A supplied but invalid endpoint is a configuration error, not an unknown
    # route. Report only the owning field name; SDK exception text can contain URLs.
    report = _make_report(
        finding="invalid_configuration",
        reason=f"Core configuration field {field} is not a valid HTTP(S) URL.",
        next_step=f"Correct {field} for the background generation route, then re-run this check.",
        config_source=source,
        precedence=precedence,
        generation_model_configured=True,
        generation_endpoint_source=resolution.source,
        effective_endpoint=None,
        effective_endpoint_had_sensitive_parts=False,
        gateway_endpoint=gateway_endpoint,
        gateway_endpoint_had_sensitive_parts=False
        if gateway_endpoint is None
        else gateway_endpoint.had_sensitive_parts,
        route_status="unknown",
        gateway_capture=gateway_capture,
        turn_header_status=turn_header_status,
        gateway_http_status=None,
        proxy_env_vars_present=(),
        error_fields=(field,),
        debug={"error_type": "InvalidEndpointUrl", "error_fields": [field]},
    )
    return _EndpointResolution(source=resolution.source, endpoint=None, error_report=report)


def _resolve_fallback_endpoint(loaded: _LoadedConfig) -> _EndpointResolution:
    provider = _provider_name(loaded.settings.inference.generation_model)
    if provider in _OPENAI_PROVIDERS and "OPENAI_BASE_URL" in loaded.effective_env:
        return _EndpointResolution(
            source="openai_base_url_env", endpoint=_parse_endpoint(loaded.effective_env["OPENAI_BASE_URL"])
        )
    if provider in _AZURE_PROVIDERS and "AZURE_OPENAI_ENDPOINT" in loaded.effective_env:
        return _EndpointResolution(
            source="azure_openai_endpoint_env",
            endpoint=_parse_endpoint(loaded.effective_env["AZURE_OPENAI_ENDPOINT"]),
        )
    if provider in {"anthropic", "claude-cli"} and "ANTHROPIC_BASE_URL" in loaded.effective_env:
        return _EndpointResolution(
            source="anthropic_base_url_env", endpoint=_parse_endpoint(loaded.effective_env["ANTHROPIC_BASE_URL"])
        )
    if provider in _CLI_PROVIDERS:
        return _EndpointResolution(source="cli_provider", endpoint=None)
    return _EndpointResolution(source="sdk_default", endpoint=None)


def _classify_route(
    *,
    endpoint_source: EndpointSource,
    effective: NormalizedEndpoint | None,
    gateway: NormalizedEndpoint | None,
    verified_direct: bool,
    proxy_configured: bool,
    proxy_vars: tuple[str, ...],
) -> tuple[RouteStatus, Finding | None, str, str]:
    if gateway is None:
        return (
            "unknown",
            "insufficient_information",
            "Gateway model endpoint was not supplied, so the background generation route cannot be compared against it.",
            "Supply --gateway-url with the Gateway model endpoint and re-run this check.",
        )
    if proxy_configured or proxy_vars:
        return (
            "proxy_unresolved",
            "insufficient_information",
            "Proxy routing prevents confirming whether the background generation route reaches the supplied Gateway.",
            "Verify where the active proxy forwards background generation requests (and whether it lands on the Gateway), then re-run this check without proxy ambiguity.",
        )
    if endpoint_source == "none":
        return (
            "unknown",
            "insufficient_information",
            "No inference.generation_model is configured in the loaded Core configuration.",
            "Verify whether another configuration file or runtime profile enables background Topic Memory generation, then re-run this check against that configuration.",
        )
    if endpoint_source == "cli_provider" and effective is None:
        return (
            "unknown",
            "insufficient_information",
            "Background generation uses a CLI provider whose effective endpoint cannot be determined offline from Core configuration alone.",
            "Verify the CLI provider's effective model endpoint and whether it bypasses the Gateway before relying on this check.",
        )
    if effective is None:
        if verified_direct:
            return (
                "verified_direct",
                "ruled_out",
                "The checked background generation route is verified to bypass the supplied Gateway endpoint, which rules out this specific capture path.",
                "No change is required for this capture path on the checked route. Re-run this check if the background generation endpoint, DNS, or proxy routing changes.",
            )
        return (
            "unknown",
            "insufficient_information",
            "The effective background generation endpoint is implicit or invalid, so it cannot be compared with the supplied Gateway.",
            "Set or verify the effective background generation endpoint (or confirm it bypasses the Gateway and pass --verified-direct).",
        )
    if effective.matches(gateway):
        if verified_direct:
            return (
                "matches_gateway",
                "invalid_input",
                "The --verified-direct flag contradicts the effective background generation route matching the supplied Gateway endpoint.",
                "Remove --verified-direct or verify which endpoint the background generation route actually uses, then re-run this check.",
            )
        return ("matches_gateway", None, "", "")
    if verified_direct:
        return (
            "verified_direct",
            "ruled_out",
            "The checked background generation route is verified to bypass the supplied Gateway endpoint, which rules out this specific capture path.",
            "No change is required for this capture path on the checked route. Re-run this check if the background generation endpoint, DNS, or proxy routing changes.",
        )
    return (
        "differs_unverified",
        "insufficient_information",
        "The effective background generation URL differs from the supplied Gateway URL, but different URL strings alone cannot prove a direct route.",
        "Verify DNS, reverse proxies, container hostnames, and port forwards for the background generation route, and pass --verified-direct only after confirming it bypasses the Gateway.",
    )


def _evaluate_gateway_route_policy(
    *,
    capture: CaptureSetting,
    turn_header: _TurnHeaderEvaluation,
) -> tuple[Finding, str, str, int | None]:
    if turn_header.status == "invalid":
        return (
            "invalid_input",
            "The background generation route matches the supplied Gateway endpoint, and X-PowerContext-Turn is invalid; the Gateway rejects it with HTTP 400.",
            f"Set {TURN_HEADER_NAME} to a single ASCII 'internal' value (case-insensitive) only on the background generation route, or remove it if you do not intend to mark that request as internal.",
            400,
        )
    if turn_header.status == "valid_internal":
        return (
            "ruled_out",
            "The background generation route carries a valid X-PowerContext-Turn: internal marker (ASCII case-insensitive), which rules out this specific Gateway capture path on the checked route.",
            f"No change is required for this capture path on the checked route. Keep {TURN_HEADER_NAME}: internal limited to the background generation route and never mark ordinary user traffic as internal.",
            None,
        )
    if capture == "disabled":
        return (
            "ruled_out",
            "Gateway capture is explicitly disabled, which rules out this specific capture path on the checked route.",
            f"No change is required for this capture path while capture remains disabled on the checked route. Re-run this check before enabling capture, and keep any {TURN_HEADER_NAME}: internal marker limited to the background generation route.",
            None,
        )
    if capture == "enabled":
        return (
            "potential_feedback_loop",
            "The background generation route matches the supplied Gateway endpoint, capture is enabled, and X-PowerContext-Turn is absent; a configuration check cannot establish that a loop occurred.",
            f"Verify the target Scope that the Gateway captures into on this background generation route. If it targets a captured Scope, add {TURN_HEADER_NAME}: internal only on the background generation route (never on ordinary user traffic) or route background generation directly to the model provider.",
            None,
        )
    return (
        "insufficient_information",
        "The background generation route matches the supplied Gateway endpoint and X-PowerContext-Turn is absent, but Gateway capture state is unknown.",
        "Check whether capture is enabled on the Gateway and re-run with --gateway-capture enabled or --gateway-capture disabled.",
        None,
    )


def evaluate_gateway_capture_loop(
    *,
    env_file: Path | None = None,
    environment: Mapping[str, str] | None = None,
    process_environment_overrides: bool = False,
    gateway_url: str | None = None,
    gateway_capture: CaptureSetting = "unknown",
    verified_direct: bool = False,
    proxy_configured: bool = False,
    debug: bool = False,
) -> CheckReport:
    """Evaluate offline whether Core's background generation route risks Gateway capture."""
    parsed_gateway: NormalizedEndpoint | None = None
    if gateway_url is not None:
        parsed_gateway = _parse_endpoint(gateway_url)
        if parsed_gateway is None:
            source: ConfigSource = (
                "env_file" if env_file is not None else "mapping" if environment is not None else "process_env"
            )
            precedence: PrecedenceMode = (
                ("process_env_overrides" if process_environment_overrides else "env_file_authoritative")
                if env_file is not None
                else ("mapping_authoritative" if environment is not None else "process_env")
            )
            return _make_report(
                finding="invalid_input",
                reason="The supplied --gateway-url is not a valid HTTP(S) endpoint URL.",
                next_step="Provide an absolute http:// or https:// Gateway model endpoint URL via --gateway-url and re-run this check.",
                config_source=source,
                precedence=precedence,
                generation_model_configured=False,
                generation_endpoint_source="none",
                effective_endpoint=None,
                effective_endpoint_had_sensitive_parts=False,
                gateway_endpoint=None,
                gateway_endpoint_had_sensitive_parts=False,
                route_status="unknown",
                gateway_capture=gateway_capture,
                turn_header_status="not_applicable",
                gateway_http_status=None,
                proxy_env_vars_present=(),
                debug={"error_type": "InvalidGatewayUrl"} if debug else None,
            )

    loaded, config_error, source, precedence = _load_core_config(
        env_file=env_file,
        environment=environment,
        process_environment_overrides=process_environment_overrides,
    )
    if config_error is not None or loaded is None:
        assert config_error is not None  # noqa: S101
        if not debug:
            return CheckReport(
                schema_version=config_error.schema_version,
                scope=config_error.scope,
                finding=config_error.finding,
                reason=config_error.reason,
                next_step=config_error.next_step,
                checks=config_error.checks,
                debug=None,
            )
        return config_error

    turn_header = _evaluate_turn_header(_effective_turn_headers(loaded))
    endpoint_resolution = _resolve_effective_endpoint(
        loaded,
        source=source,
        precedence=precedence,
        gateway_endpoint=parsed_gateway,
        gateway_capture=gateway_capture,
        turn_header_status=turn_header.status,
    )
    if endpoint_resolution.error_report is not None:
        report = endpoint_resolution.error_report
        if not debug:
            return CheckReport(
                schema_version=report.schema_version,
                scope=report.scope,
                finding=report.finding,
                reason=report.reason,
                next_step=report.next_step,
                checks=report.checks,
                debug=None,
            )
        return report

    proxy_vars = _active_proxy_var_names(loaded.effective_env, endpoint_resolution.endpoint)
    route_status, early_finding, early_reason, early_next_step = _classify_route(
        endpoint_source=endpoint_resolution.source,
        effective=endpoint_resolution.endpoint,
        gateway=parsed_gateway,
        verified_direct=verified_direct,
        proxy_configured=proxy_configured,
        proxy_vars=proxy_vars,
    )
    gateway_http_status: int | None = None
    if early_finding is not None:
        finding, reason, next_step = early_finding, early_reason, early_next_step
    else:
        finding, reason, next_step, gateway_http_status = _evaluate_gateway_route_policy(
            capture=gateway_capture,
            turn_header=turn_header,
        )

    debug_info: dict[str, Any] | None = None
    if debug:
        debug_info = {
            "endpoint_source": endpoint_resolution.source,
            "endpoints_equal": (
                endpoint_resolution.endpoint.matches(parsed_gateway)
                if endpoint_resolution.endpoint is not None and parsed_gateway is not None
                else None
            ),
            "turn_header_problem_code": turn_header.problem_code,
            "proxy_configured_flag": proxy_configured,
            "proxy_env_vars_present": list(proxy_vars),
            "verified_direct_flag": verified_direct,
        }

    return _make_report(
        finding=finding,
        reason=reason,
        next_step=next_step,
        config_source=source,
        precedence=precedence,
        generation_model_configured=loaded.settings.inference.generation_model is not None,
        generation_endpoint_source=endpoint_resolution.source,
        effective_endpoint=endpoint_resolution.endpoint,
        effective_endpoint_had_sensitive_parts=False
        if endpoint_resolution.endpoint is None
        else endpoint_resolution.endpoint.had_sensitive_parts,
        gateway_endpoint=parsed_gateway,
        gateway_endpoint_had_sensitive_parts=False if parsed_gateway is None else parsed_gateway.had_sensitive_parts,
        route_status=route_status,
        gateway_capture=gateway_capture,
        turn_header_status=turn_header.status,
        gateway_http_status=gateway_http_status,
        proxy_env_vars_present=proxy_vars,
        debug=debug_info,
    )


def format_text_report(report: CheckReport) -> str:
    """Render the exact same finding, reason, and next step as the JSON output."""
    lines = [
        f"Scope: {report.scope}",
        f"Finding: {report.finding}",
        f"Reason: {report.reason}",
        f"Next step: {report.next_step}",
        f"Route status: {report.checks.route_status}",
        f"Endpoint source: {report.checks.generation_endpoint_source}",
        f"Effective endpoint: {report.checks.effective_endpoint or 'unknown'}",
        f"Gateway endpoint: {report.checks.gateway_endpoint or 'not provided'}",
        f"Gateway capture: {report.checks.gateway_capture}",
        f"Turn header status: {report.checks.turn_header_status}",
    ]
    if report.checks.gateway_http_status is not None:
        lines.append(f"Gateway HTTP status: {report.checks.gateway_http_status}")
    if report.checks.proxy_env_vars_present:
        lines.append(f"Proxy env vars present: {', '.join(report.checks.proxy_env_vars_present)}")
    if report.checks.error_fields:
        lines.append(f"Error fields: {', '.join(report.checks.error_fields)}")
    if report.debug is not None:
        lines.append(f"Debug: {json.dumps(report.debug, sort_keys=True)}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only offline check for potential Gateway capture feedback loops on Core's background generation route."
    )
    parser.add_argument("--env-file", type=Path, help="Core environment configuration file to load offline.")
    parser.add_argument(
        "--process-env-overrides",
        action="store_true",
        help="Let process POWERCONTEXT_SERVER_* variables override --env-file (matches 'server run').",
    )
    parser.add_argument("--gateway-url", help="Operator-supplied Gateway model endpoint URL.")
    parser.add_argument(
        "--gateway-capture",
        choices=("enabled", "disabled", "unknown"),
        default="unknown",
        help="Operator-supplied Gateway capture/sediment setting (default: unknown).",
    )
    parser.add_argument(
        "--verified-direct",
        action="store_true",
        help="Assert that the checked background generation route has been verified to bypass the Gateway.",
    )
    parser.add_argument(
        "--proxy-configured",
        action="store_true",
        help="Indicate that an external or transparent proxy obscures the background generation route.",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format (default: text).")
    parser.add_argument("--debug", action="store_true", help="Include redacted diagnostic metadata.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = evaluate_gateway_capture_loop(
        env_file=args.env_file,
        process_environment_overrides=args.process_env_overrides,
        gateway_url=args.gateway_url,
        gateway_capture=args.gateway_capture,
        verified_direct=args.verified_direct,
        proxy_configured=args.proxy_configured,
        debug=args.debug,
    )
    if args.format == "json":
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_text_report(report))
    return EXIT_CODES[report.finding]


if __name__ == "__main__":
    raise SystemExit(main())
