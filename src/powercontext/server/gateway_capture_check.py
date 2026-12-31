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

"""Offline, read-only check for potential Gateway capture feedback loops."""

from __future__ import annotations

import ipaddress
import logging
import os
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from powercontext.env_file import EnvironmentFileError
from powercontext.server.configuration import (
    ServerConfigurationError,
    resolve_server_environment_file,
    server_settings_context,
)
from powercontext.server.settings import ServerSettings

logger = logging.getLogger(__name__)

Finding = Literal[
    "ruled_out",
    "potential_feedback_loop",
    "input_error",
    "insufficient_information",
]
RouteStatus = Literal[
    "matches_gateway",
    "verified_direct",
    "different_unverified",
    "provider_default_unverified",
    "proxy_unresolved",
    "gateway_url_missing",
    "not_configured",
    "invalid",
]
TurnMarkerStatus = Literal[
    "internal",
    "absent",
    "invalid",
    "not_evaluated",
]
GatewayCaptureSetting = Literal[
    "on",
    "off",
    "unknown",
    "invalid",
]
ProxyStatus = Literal[
    "none",
    "bypassed",
    "active",
    "ignored_by_protection",
    "invalid",
    "not_evaluated",
]

EXIT_CODES: dict[Finding, int] = {
    "ruled_out": 0,
    "potential_feedback_loop": 1,
    "input_error": 2,
    "insufficient_information": 3,
}

_TURN_HEADER_NAME = "x-powercontext-turn"
_OPENAI_PROVIDERS = frozenset({"openai", "openai-chat", "openai-responses"})
_CUSTOM_ENDPOINT_PROVIDERS = _OPENAI_PROVIDERS | {"anthropic"}
_PROVIDER_DEFAULT_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openai-chat": "https://api.openai.com/v1",
    "openai-responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
}
_SCOPE_NOTE = (
    "Scope is limited to Core's effective background generation route compared against the supplied Gateway "
    "settings; no files were modified and no network or database connections were made."
)


class GatewayCaptureCheckResult(BaseModel):
    """Structured offline assessment of one Core background generation route."""

    model_config = ConfigDict(frozen=True)

    finding: Finding
    reason: str
    next_step: str
    scope_note: str = _SCOPE_NOTE
    route_status: RouteStatus
    turn_marker: TurnMarkerStatus
    gateway_capture: GatewayCaptureSetting
    proxy_status: ProxyStatus


def exit_code_for_finding(finding: Finding) -> int:
    """Return the CLI exit code for one check finding."""

    return EXIT_CODES[finding]


def format_gateway_capture_check_text(result: GatewayCaptureCheckResult) -> str:
    """Render the same finding, reason, next step, and scope note for terminal output."""

    return "\n".join((
        f"Finding: {result.finding}",
        f"Reason: {result.reason}",
        f"Next step: {result.next_step}",
        f"Scope: {result.scope_note}",
        (
            f"Details: route={result.route_status} "
            f"turn_marker={result.turn_marker} "
            f"gateway_capture={result.gateway_capture} "
            f"proxy={result.proxy_status}"
        ),
    ))


def _emit_debug(result: GatewayCaptureCheckResult) -> None:
    """Log only non-secret structured status fields at DEBUG level."""

    logger.debug(
        "Gateway capture check completed: finding=%s route=%s turn_marker=%s gateway_capture=%s proxy=%s",
        result.finding,
        result.route_status,
        result.turn_marker,
        result.gateway_capture,
        result.proxy_status,
    )


def _finalize(result: GatewayCaptureCheckResult) -> GatewayCaptureCheckResult:
    _emit_debug(result)
    return result


def _parse_http_url(raw: str) -> httpx2.URL | None:
    """Parse an absolute HTTP(S) URL with a non-empty host, or return None."""

    if not raw or raw != raw.strip():
        return None
    try:
        parsed = httpx2.URL(raw)
    except (httpx2.InvalidURL, ValueError):
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    return parsed


def _canonical_host(host: str) -> str:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host


def _endpoint_key(url: httpx2.URL) -> tuple[str, str, int, str, bytes, str]:
    """Normalize an endpoint for equality while treating a trailing slash as equal."""

    effective_port = url.port if url.port is not None else (80 if url.scheme == "http" else 443)
    return (
        url.scheme,
        _canonical_host(url.host),
        effective_port,
        url.path.removesuffix("/"),
        url.query,
        url.fragment,
    )


def _parse_gateway_capture(raw: str | None) -> GatewayCaptureSetting:
    if raw is None:
        return "unknown"
    normalized = raw.strip().lower()
    if normalized == "on":
        return "on"
    if normalized == "off":
        return "off"
    if normalized == "unknown":
        return "unknown"
    return "invalid"


def _is_ipv4_hostname(hostname: str) -> bool:
    try:
        ipaddress.IPv4Address(hostname.split("/", 1)[0])
    except ValueError:
        return False
    return True


def _is_ipv6_hostname(hostname: str) -> bool:
    try:
        ipaddress.IPv6Address(hostname.split("/", 1)[0])
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _ProxyMount:
    """Match URLs with the exact scheme, host, port, and priority rules used by httpx2."""

    scheme: str
    host: str
    port: int | None
    uses_proxy: bool

    @classmethod
    def parse(cls, pattern: str, *, uses_proxy: bool) -> _ProxyMount:
        url = httpx2.URL(pattern)
        scheme = "" if url.scheme == "all" else url.scheme
        host = "" if url.host == "*" else url.host
        return cls(scheme=scheme, host=host, port=url.port, uses_proxy=uses_proxy)

    @property
    def priority(self) -> tuple[int, int, int]:
        return (0 if self.port is not None else 1, -len(self.host), -len(self.scheme))

    def matches(self, target: httpx2.URL) -> bool:
        if self.scheme and self.scheme != target.scheme:
            return False
        if self.host:
            if self.host.startswith("*."):
                suffix = self.host[1:]
                if not target.host.endswith(suffix) or len(target.host) <= len(suffix):
                    return False
            elif self.host.startswith("*"):
                suffix = self.host[1:]
                if target.host != suffix and not target.host.endswith(f".{suffix}"):
                    return False
            elif target.host != self.host:
                return False
        return self.port is None or self.port == target.port


def _no_proxy_mount_key(hostname: str) -> str:
    if "://" in hostname:
        return hostname
    if _is_ipv4_hostname(hostname) or hostname.lower() == "localhost":
        return f"all://{hostname}"
    if _is_ipv6_hostname(hostname):
        if "/" in hostname:
            addr, _, subnet = hostname.partition("/")
            return f"all://[{addr}]/{subnet}"
        return f"all://[{hostname}]"
    return f"all://*{hostname}"


def _parse_proxy_mounts(raw_mounts: Mapping[str, str | None]) -> list[_ProxyMount] | None:
    mounts: list[_ProxyMount] = []
    for key, proxy_url in raw_mounts.items():
        try:
            mount = _ProxyMount.parse(key, uses_proxy=proxy_url is not None)
            if proxy_url is not None:
                httpx2.Proxy(url=proxy_url)
        except (httpx2.InvalidURL, ValueError):
            return None
        mounts.append(mount)
    mounts.sort(key=lambda item: item.priority)
    return mounts


def _evaluate_environment_proxy(target: httpx2.URL | None) -> ProxyStatus:
    """Resolve effective environment proxy routing matching httpx2.AsyncClient rules."""

    proxy_info = urllib.request.getproxies_environment()
    raw_mounts: dict[str, str | None] = {
        f"{scheme}://": value if "://" in value else f"http://{value}"
        for scheme in ("http", "https", "all")
        if (value := proxy_info.get(scheme))
    }

    has_proxy_rules = bool(raw_mounts)
    for hostname in (host.strip() for host in proxy_info.get("no", "").split(",")):
        if hostname == "*":
            return "bypassed" if has_proxy_rules else "none"
        if hostname:
            raw_mounts[_no_proxy_mount_key(hostname)] = None

    mounts = _parse_proxy_mounts(raw_mounts)
    if mounts is None:
        return "invalid"
    if not has_proxy_rules:
        return "none"
    if target is None:
        return "active"

    for mount in mounts:
        if mount.matches(target):
            return "active" if mount.uses_proxy else "bypassed"
    return "none"


def _parse_sdk_custom_headers(raw: str | None) -> dict[str, str]:
    """Parse OPENAI_CUSTOM_HEADERS / ANTHROPIC_CUSTOM_HEADERS identically to the SDKs."""

    if raw is None:
        return {}
    parsed: dict[str, str] = {}
    for line in raw.split("\n"):
        colon = line.find(":")
        if colon >= 0:
            parsed[line[:colon].strip()] = line[colon + 1 :].strip()
    return parsed


def _is_valid_internal_turn_value(value: str) -> bool:
    """Match Gateway ingress `internal_turn` + `valid_id` rules exactly."""

    return (
        1 <= len(value) <= 256
        and value.isascii()
        and all(0x21 <= ord(ch) <= 0x7E for ch in value)
        and value.lower() == "internal"
    )


def _evaluate_turn_marker(
    provider: str,
    generation_headers: Mapping[str, SecretStr],
    env: Mapping[str, str],
) -> TurnMarkerStatus:
    """Determine the effective X-PowerContext-Turn value sent on the background route."""

    effective: dict[str, str] = {}
    if provider in _OPENAI_PROVIDERS:
        sdk_headers = _parse_sdk_custom_headers(env.get("OPENAI_CUSTOM_HEADERS"))
    elif provider == "anthropic":
        sdk_headers = _parse_sdk_custom_headers(env.get("ANTHROPIC_CUSTOM_HEADERS"))
    else:
        sdk_headers = {}

    for name, value in sdk_headers.items():
        effective[name.lower()] = value
    for name, secret in generation_headers.items():
        effective[name.lower()] = secret.get_secret_value()

    turn_value = effective.get(_TURN_HEADER_NAME)
    if turn_value is None:
        return "absent"
    return "internal" if _is_valid_internal_turn_value(turn_value) else "invalid"


def _safe_validation_fields(error: ValidationError) -> tuple[str, ...]:
    """Extract only known schema field paths from a Pydantic ValidationError."""

    fields: list[str] = []
    seen: set[str] = set()
    for detail in error.errors():
        loc = detail.get("loc", ())
        if not loc or not isinstance(loc[0], str) or loc[0] not in ServerSettings.model_fields:
            continue
        top = loc[0]
        path = top
        if len(loc) >= 2 and isinstance(loc[1], str):
            annotation = ServerSettings.model_fields[top].annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseModel) and loc[1] in annotation.model_fields:
                path = f"{top}.{loc[1]}"
        if path not in seen:
            seen.add(path)
            fields.append(path)
    return tuple(fields)


def _configuration_error_reason(error: ServerConfigurationError) -> str:
    """Produce a redacted reason for a Core configuration loading failure."""

    cause = error.cause
    if isinstance(cause, FileNotFoundError):
        return "The specified Core environment file does not exist."
    if isinstance(cause, OSError):
        return "The Core environment file could not be read."
    if isinstance(cause, EnvironmentFileError):
        return "The Core environment file contains invalid syntax."
    if isinstance(cause, ValidationError):
        fields = _safe_validation_fields(cause)
        if fields:
            return f"Core configuration failed validation (affected settings: {', '.join(fields)})."
        return "Core configuration failed validation."
    return "Core configuration could not be parsed."


def check_gateway_capture(
    *,
    env_file: Path | None = None,
    no_env_file: bool = False,
    process_environment_overrides: bool = False,
    gateway_url: str | None = None,
    gateway_capture: str | None = None,
    verified_direct: bool = False,
) -> GatewayCaptureCheckResult:
    """Check offline whether Core's background generation route risks a Gateway capture loop."""

    capture = _parse_gateway_capture(gateway_capture)
    if env_file is not None and no_env_file:
        return _finalize(
            GatewayCaptureCheckResult(
                finding="input_error",
                reason="Cannot combine --env-file with --no-env-file.",
                next_step="Specify either --env-file to load a file or --no-env-file to inspect process environment variables.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="not_evaluated",
            )
        )

    if capture == "invalid":
        return _finalize(
            GatewayCaptureCheckResult(
                finding="input_error",
                reason="Invalid --gateway-capture value; expected 'on', 'off', or 'unknown'.",
                next_step="Re-run with --gateway-capture on, --gateway-capture off, or omit it when unknown.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture="invalid",
                proxy_status="not_evaluated",
            )
        )

    parsed_gateway_url: httpx2.URL | None = None
    if gateway_url is not None:
        parsed_gateway_url = _parse_http_url(gateway_url)
        if parsed_gateway_url is None:
            return _finalize(
                GatewayCaptureCheckResult(
                    finding="input_error",
                    reason="Invalid --gateway-url; expected an absolute http:// or https:// URL.",
                    next_step="Supply the Gateway model base URL (for example, http://127.0.0.1:8787/gateway/v1).",
                    route_status="invalid",
                    turn_marker="not_evaluated",
                    gateway_capture=capture,
                    proxy_status="not_evaluated",
                )
            )

    try:
        selected_env_file = resolve_server_environment_file(env_file, discover=not no_env_file)
        with server_settings_context(
            env_file=selected_env_file,
            process_environment_overrides=process_environment_overrides,
        ) as settings:
            return _finalize(
                _assess_loaded_settings(
                    settings,
                    env=os.environ,
                    parsed_gateway_url=parsed_gateway_url,
                    capture=capture,
                    verified_direct=verified_direct,
                )
            )
    except ServerConfigurationError as error:
        return _finalize(
            GatewayCaptureCheckResult(
                finding="input_error",
                reason=_configuration_error_reason(error),
                next_step="Fix the Core configuration and re-run this check.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="not_evaluated",
            )
        )
    except (RuntimeError, OSError, ValueError):
        return _finalize(
            GatewayCaptureCheckResult(
                finding="input_error",
                reason="The specified Core environment file path could not be resolved.",
                next_step="Verify the --env-file path and re-run this check.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="not_evaluated",
            )
        )


def _assess_loaded_settings(  # noqa: C901 - explicit ordered route/header checks
    settings: ServerSettings,
    *,
    env: Mapping[str, str],
    parsed_gateway_url: httpx2.URL | None,
    capture: GatewayCaptureSetting,
    verified_direct: bool,
) -> GatewayCaptureCheckResult:
    inference = settings.inference
    generation_model = inference.generation_model
    if generation_model is None:
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason=(
                "No background generation model is configured in Core; this specific background capture path is "
                "inactive for the checked route."
            ),
            next_step="Re-run this check if you configure POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL.",
            route_status="not_configured",
            turn_marker="not_evaluated",
            gateway_capture=capture,
            proxy_status="not_evaluated",
        )

    provider, has_colon, model_id = generation_model.partition(":")
    if not has_colon or not provider.strip() or not model_id.strip():
        return GatewayCaptureCheckResult(
            finding="input_error",
            reason="Core generation_model must use the 'provider:model' identifier format.",
            next_step=(
                "Set POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL to a valid 'provider:model' identifier "
                "(for example, openai-chat:gpt-4o-mini)."
            ),
            route_status="invalid",
            turn_marker="not_evaluated",
            gateway_capture=capture,
            proxy_status="not_evaluated",
        )
    custom_endpoint = inference.generation_base_url is not None or bool(inference.generation_headers)
    protected = inference.protection.mode != "disabled"
    if (custom_endpoint or protected) and provider not in _CUSTOM_ENDPOINT_PROVIDERS:
        return GatewayCaptureCheckResult(
            finding="input_error",
            reason=(
                "Core rejects custom generation endpoints, generation headers, or inference protection for this "
                "generation model provider."
            ),
            next_step="Use an OpenAI- or Anthropic-compatible generation model identifier on the background route.",
            route_status="invalid",
            turn_marker="not_evaluated",
            gateway_capture=capture,
            proxy_status="not_evaluated",
        )

    effective_url: httpx2.URL | None = None
    uses_provider_default = False
    if inference.generation_base_url is not None:
        effective_url = httpx2.URL(str(inference.generation_base_url))
    elif provider in _OPENAI_PROVIDERS and "OPENAI_BASE_URL" in env:
        effective_url = _parse_http_url(env["OPENAI_BASE_URL"])
        if effective_url is None:
            return GatewayCaptureCheckResult(
                finding="input_error",
                reason="OPENAI_BASE_URL is the effective background generation fallback but is not a valid absolute HTTP(S) URL.",
                next_step="Set OPENAI_BASE_URL to a valid http:// or https:// URL, unset it, or configure POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="not_evaluated",
            )
    elif provider == "anthropic" and "ANTHROPIC_BASE_URL" in env:
        effective_url = _parse_http_url(env["ANTHROPIC_BASE_URL"])
        if effective_url is None:
            return GatewayCaptureCheckResult(
                finding="input_error",
                reason="ANTHROPIC_BASE_URL is the effective background generation fallback but is not a valid absolute HTTP(S) URL.",
                next_step="Set ANTHROPIC_BASE_URL to a valid http:// or https:// URL, unset it, or configure POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="not_evaluated",
            )
    else:
        uses_provider_default = True

    proxy_target = effective_url
    if proxy_target is None and provider in _PROVIDER_DEFAULT_URLS:
        proxy_target = _parse_http_url(_PROVIDER_DEFAULT_URLS[provider])

    if protected:
        proxy_status: ProxyStatus = "ignored_by_protection"
    else:
        proxy_status = _evaluate_environment_proxy(proxy_target)
        if proxy_status == "invalid":
            return GatewayCaptureCheckResult(
                finding="input_error",
                reason="Environment proxy or NO_PROXY configuration is invalid and prevents HTTP client initialization.",
                next_step="Fix the invalid HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, or NO_PROXY setting and re-run this check.",
                route_status="invalid",
                turn_marker="not_evaluated",
                gateway_capture=capture,
                proxy_status="invalid",
            )

    turn_marker = _evaluate_turn_marker(provider, inference.generation_headers, env)

    if proxy_status == "active":
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason=(
                "An active environment proxy applies to Core's effective background generation endpoint, so this "
                "offline check cannot determine whether requests reach the supplied Gateway or bypass it."
            ),
            next_step=(
                "Verify where the proxy routes Core's background generation traffic, or exclude the background "
                "endpoint with an exact host/port NO_PROXY entry and re-run this check."
            ),
            route_status="proxy_unresolved",
            turn_marker=turn_marker,
            gateway_capture=capture,
            proxy_status=proxy_status,
        )

    if (
        effective_url is not None
        and parsed_gateway_url is not None
        and _endpoint_key(effective_url) == _endpoint_key(parsed_gateway_url)
    ):
        if verified_direct:
            return GatewayCaptureCheckResult(
                finding="input_error",
                reason="Cannot confirm --verified-direct when Core's effective background generation endpoint matches --gateway-url.",
                next_step="Remove --verified-direct to evaluate the Gateway route, or point Core's background generation route directly to the model provider.",
                route_status="matches_gateway",
                turn_marker=turn_marker,
                gateway_capture=capture,
                proxy_status=proxy_status,
            )
        if turn_marker == "invalid":
            return GatewayCaptureCheckResult(
                finding="input_error",
                reason=(
                    "Core's background generation route reaches the supplied Gateway with an invalid "
                    "X-PowerContext-Turn header value; the Gateway rejects it with HTTP 400."
                ),
                next_step=(
                    "Set a single X-PowerContext-Turn: internal header on Core's background generation route only "
                    "(or remove the invalid header when capture is disabled). Never mark ordinary user traffic as internal."
                ),
                route_status="matches_gateway",
                turn_marker=turn_marker,
                gateway_capture=capture,
                proxy_status=proxy_status,
            )
        if turn_marker == "internal":
            return GatewayCaptureCheckResult(
                finding="ruled_out",
                reason=(
                    "Core's background generation route reaches the supplied Gateway with a valid "
                    "X-PowerContext-Turn: internal marker, which rules out this specific capture path."
                ),
                next_step="Keep X-PowerContext-Turn: internal limited to Core's background generation route; never apply it to ordinary user traffic.",
                route_status="matches_gateway",
                turn_marker=turn_marker,
                gateway_capture=capture,
                proxy_status=proxy_status,
            )
        if capture == "off":
            return GatewayCaptureCheckResult(
                finding="ruled_out",
                reason=(
                    "Gateway capture is explicitly disabled (off), which rules out this specific capture path for "
                    "the checked background generation route."
                ),
                next_step="If you later enable Gateway capture, add X-PowerContext-Turn: internal on Core's background generation route only or use a direct route.",
                route_status="matches_gateway",
                turn_marker=turn_marker,
                gateway_capture=capture,
                proxy_status=proxy_status,
            )
        if capture == "on":
            return GatewayCaptureCheckResult(
                finding="potential_feedback_loop",
                reason=(
                    "Core's effective background generation route reaches the supplied Gateway with capture enabled "
                    "and X-PowerContext-Turn absent. A configuration check cannot establish that a loop occurred."
                ),
                next_step=(
                    "Verify whether the Gateway writes captured turns into the same Scope that Core processes in the "
                    "background. To prevent capture on this route, add X-PowerContext-Turn: internal only to Core's "
                    "background generation route (never to ordinary user traffic), disable Gateway capture, or route "
                    "background generation directly to the provider."
                ),
                route_status="matches_gateway",
                turn_marker=turn_marker,
                gateway_capture=capture,
                proxy_status=proxy_status,
            )
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason=(
                "Core's effective background generation route reaches the supplied Gateway with X-PowerContext-Turn "
                "absent, but the Gateway capture setting was not provided."
            ),
            next_step=(
                "Verify whether PC_GATEWAY_SEDIMENT=on on the Gateway and re-run with --gateway-capture on or "
                "--gateway-capture off."
            ),
            route_status="matches_gateway",
            turn_marker=turn_marker,
            gateway_capture=capture,
            proxy_status=proxy_status,
        )

    if verified_direct:
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason=(
                "Core's background generation route does not match the supplied Gateway endpoint and was verified "
                "direct with no active proxy, which rules out this specific capture path."
            ),
            next_step="Re-run this check if you change the background generation endpoint or introduce proxy routing.",
            route_status="verified_direct",
            turn_marker=turn_marker,
            gateway_capture=capture,
            proxy_status=proxy_status,
        )

    if parsed_gateway_url is None:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="No Gateway model endpoint (--gateway-url) was supplied to compare against Core's background generation route.",
            next_step=(
                "Re-run with --gateway-url set to the Gateway model base URL, or pass --verified-direct if you have "
                "verified that background generation bypasses any Gateway."
            ),
            route_status="gateway_url_missing",
            turn_marker=turn_marker,
            gateway_capture=capture,
            proxy_status=proxy_status,
        )

    if uses_provider_default:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason=(
                "Core's background generation route uses the provider's default endpoint rather than an explicit "
                "generation URL; different URL strings alone cannot prove a direct route."
            ),
            next_step=(
                "Verify that Core's background generation requests reach the provider directly without DNS overrides "
                "or reverse-proxy forwarding to the Gateway, then re-run with --verified-direct if confirmed."
            ),
            route_status="provider_default_unverified",
            turn_marker=turn_marker,
            gateway_capture=capture,
            proxy_status=proxy_status,
        )

    return GatewayCaptureCheckResult(
        finding="insufficient_information",
        reason=(
            "Core's effective background generation URL differs from --gateway-url, but different URL strings alone "
            "cannot prove a direct route."
        ),
        next_step=(
            "Verify whether DNS, host aliases, or a reverse proxy still forward the background generation endpoint to "
            "the Gateway; re-run with --verified-direct if confirmed direct, or supply the matching Gateway URL."
        ),
        route_status="different_unverified",
        turn_marker=turn_marker,
        gateway_capture=capture,
        proxy_status=proxy_status,
    )


__all__ = [
    "EXIT_CODES",
    "Finding",
    "GatewayCaptureCheckResult",
    "GatewayCaptureSetting",
    "ProxyStatus",
    "RouteStatus",
    "TurnMarkerStatus",
    "check_gateway_capture",
    "exit_code_for_finding",
    "format_gateway_capture_check_text",
]
