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

import argparse
import ipaddress
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from powercontext.env_file import EnvironmentFileError, read_environment_file
from powercontext.server.configuration import ServerConfigurationError, server_settings_context

Finding = Literal[
    "potential_feedback_loop",
    "ruled_out",
    "invalid_configuration",
    "insufficient_information",
]
RouteStatus = Literal[
    "matches_gateway",
    "verified_direct",
    "unresolved_different_endpoint",
    "unresolved_proxy",
    "missing_generation_model",
    "missing_generation_endpoint",
    "missing_gateway_endpoint",
    "invalid",
]
CaptureSetting = Literal["on", "off", "unknown"]
TurnHeaderStatus = Literal["valid_internal", "absent", "invalid", "not_evaluated"]

CHECKED_ROUTE = "background_topic_memory_generation"
TURN_HEADER_NAME = "x-powercontext-turn"
_MAX_HEADER_ID_LENGTH = 256

EXIT_CODES: dict[Finding, int] = {
    "ruled_out": 0,
    "potential_feedback_loop": 1,
    "invalid_configuration": 2,
    "insufficient_information": 3,
}

_CAPTURE_TRUE_VALUES = frozenset({"on", "enabled", "true"})
_CAPTURE_FALSE_VALUES = frozenset({"off", "disabled", "false"})
_CAPTURE_UNKNOWN_VALUES = frozenset({"unknown"})
_OPENAI_SDK_PROVIDERS = frozenset({"openai", "openai-chat", "openai-responses"})


@dataclass(frozen=True, slots=True)
class GatewayCaptureCheckDetails:
    """Non-secret diagnostic fields describing the evaluated background route."""

    route_status: RouteStatus
    gateway_capture: CaptureSetting
    turn_header_status: TurnHeaderStatus
    generation_endpoint: str | None
    gateway_endpoint: str | None
    proxy_detected: bool
    config_read_only: bool = True


@dataclass(frozen=True, slots=True)
class GatewayCaptureCheckResult:
    """Structured result shared identically by terminal text and JSON output."""

    finding: Finding
    reason: str
    next_step: str
    details: GatewayCaptureCheckDetails
    checked_route: str = CHECKED_ROUTE
    debug_info: dict[str, object] | None = None

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.finding]

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "checked_route": self.checked_route,
            "finding": self.finding,
            "reason": self.reason,
            "next_step": self.next_step,
            "details": asdict(self.details),
        }
        if self.debug_info is not None:
            payload["debug"] = self.debug_info
        return payload

    def format_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False)

    def format_text(self) -> str:
        lines = [
            f"Finding: {self.finding}",
            f"Checked route: {self.checked_route}",
            f"Reason: {self.reason}",
            f"Next step: {self.next_step}",
            "Details:",
            f"  route_status: {self.details.route_status}",
            f"  gateway_capture: {self.details.gateway_capture}",
            f"  turn_header_status: {self.details.turn_header_status}",
            f"  generation_endpoint: {self.details.generation_endpoint or 'none'}",
            f"  gateway_endpoint: {self.details.gateway_endpoint or 'none'}",
            f"  proxy_detected: {'true' if self.details.proxy_detected else 'false'}",
            f"  config_read_only: {'true' if self.details.config_read_only else 'false'}",
        ]
        if self.debug_info is not None:
            lines.append("Debug:")
            for key, value in self.debug_info.items():
                lines.append(f"  {key}: {value}")
        return "\n".join(lines)


def _parse_capture_setting(value: str | None) -> tuple[CaptureSetting | None, str | None]:
    if value is None:
        return "unknown", None
    normalized = value.strip().lower()
    if not normalized:
        return "unknown", None
    if normalized in _CAPTURE_TRUE_VALUES:
        return "on", None
    if normalized in _CAPTURE_FALSE_VALUES:
        return "off", None
    if normalized in _CAPTURE_UNKNOWN_VALUES:
        return "unknown", None
    return None, "Invalid --gateway-capture value; expected one of: on, off, enabled, disabled, true, false, unknown."


def _parse_and_normalize_url(raw: str) -> tuple[str | None, str | None]:
    """Return ``(comparison_key, sanitized_display_url)`` or ``(None, None)`` if invalid.

    Trailing slashes on the path are stripped so endpoints differing only by a
    trailing slash compare equal. Userinfo, query strings, and fragments are
    omitted from the sanitized display URL so credentials in URLs never leak.
    """

    stripped = raw.strip()
    if not stripped:
        return None, None
    try:
        parsed = urlsplit(stripped)
        port = parsed.port
    except ValueError:
        return None, None
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname
    if scheme not in {"http", "https"} or not hostname:
        return None, None
    host_lower = hostname.lower()
    host_formatted = f"[{host_lower}]" if ":" in host_lower and not host_lower.startswith("[") else host_lower
    default_port = 80 if scheme == "http" else 443
    netloc = host_formatted if port is None or port == default_port else f"{host_formatted}:{port}"
    path = parsed.path.rstrip("/")
    sanitized = f"{scheme}://{netloc}{path}"
    comparison = sanitized
    if parsed.query:
        comparison = f"{comparison}?{parsed.query}"
    if parsed.fragment:
        comparison = f"{comparison}#{parsed.fragment}"
    return comparison, sanitized


def _is_valid_gateway_header_id(value: str) -> bool:
    """Match Gateway's ``valid_id`` rule: 1..=256 visible ASCII bytes (0x21..=0x7E)."""

    if not value or len(value) > _MAX_HEADER_ID_LENGTH:
        return False
    return all(0x21 <= ord(ch) <= 0x7E for ch in value)


def _model_provider_prefix(model_name: str) -> str:
    return model_name.split(":", 1)[0].lower() if ":" in model_name else ""


def _parse_openai_custom_headers(raw_value: str) -> dict[str, SecretStr]:
    """Parse ``OPENAI_CUSTOM_HEADERS`` using the pinned OpenAI SDK rules.

    Matches ``openai.lib._client_auth`` line splitting and ``_merge_headers``
    case-insensitive last-write-wins semantics while wrapping values in
    ``SecretStr`` so raw header contents never leak into diagnostics.
    """

    merged: dict[str, tuple[str, SecretStr]] = {}
    for line in raw_value.split("\n"):
        colon = line.find(":")
        if colon < 0:
            continue
        name = line[:colon].strip()
        if not name:
            continue
        value = line[colon + 1 :].strip()
        merged[name.lower()] = (name, SecretStr(value))
    return dict(merged.values())


def _evaluate_turn_header(headers: Mapping[str, SecretStr]) -> TurnHeaderStatus:
    """Match Gateway's ``internal_turn`` validation without exposing header values."""

    matched: list[SecretStr] = [
        secret for name, secret in headers.items() if name.isascii() and name.lower() == TURN_HEADER_NAME
    ]
    if not matched:
        return "absent"
    if len(matched) > 1:
        return "invalid"
    raw_value = matched[0].get_secret_value()
    if not _is_valid_gateway_header_id(raw_value):
        return "invalid"
    if raw_value.lower() == "internal":
        return "valid_internal"
    return "invalid"


def _evaluate_effective_turn_header(
    generation_model: str | None,
    explicit_headers: Mapping[str, SecretStr],
    effective_env: Mapping[str, str],
) -> TurnHeaderStatus:
    """Evaluate the effective turn marker, respecting explicit header precedence."""

    explicit_status = _evaluate_turn_header(explicit_headers)
    if explicit_status != "absent":
        return explicit_status
    if generation_model is not None and _model_provider_prefix(generation_model) in _OPENAI_SDK_PROVIDERS:
        raw_custom_headers = effective_env.get("OPENAI_CUSTOM_HEADERS")
        if raw_custom_headers is not None:
            return _evaluate_turn_header(_parse_openai_custom_headers(raw_custom_headers))
    return "absent"


def _parse_no_proxy_port(raw_port: str) -> int | None:
    if not raw_port.isascii() or not raw_port.isdigit():
        return None
    port = int(raw_port)
    if 1 <= port <= 65535:
        return port
    return None


def _extract_bracketed_no_proxy_rule(entry: str) -> tuple[str | None, str, int | None] | None:
    bracket_end = entry.find("]")
    if bracket_end == -1:
        return None
    host = entry[1:bracket_end]
    rest = entry[bracket_end + 1 :]
    if not rest:
        return None, host, None
    if rest.startswith(":"):
        port = _parse_no_proxy_port(rest[1:])
        return (None, host, port) if port is not None else None
    if rest.startswith("/"):
        return None, f"{host}{rest}", None
    return None


def _normalize_url_port(scheme: str | None, port: int | None) -> int | None:
    """Match HTTPX2 URL port normalization (strip default 80/443 for http/https)."""

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return None
    return port


def _extract_no_proxy_rule(entry: str) -> tuple[str | None, str, int | None] | None:
    """Return ``(scheme, host_or_cidr, port)`` for a NO_PROXY entry, or ``None`` if invalid."""

    if "://" in entry:
        try:
            parsed = urlsplit(entry)
            raw_port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if not host:
            return None
        port = _normalize_url_port(scheme, raw_port)
        return (None if scheme == "all" else scheme), host.lower(), port

    if entry.startswith("["):
        return _extract_bracketed_no_proxy_rule(entry)

    if entry.count(":") == 1 and "/" not in entry:
        host, raw_port = entry.split(":", 1)
        if not host:
            return None
        port = _parse_no_proxy_port(raw_port)
        return (None, host, port) if port is not None else None

    return None, entry, None


def _matches_cidr(host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None, entry_host: str) -> bool:
    if host_ip is None or "/" not in entry_host:
        return False
    try:
        return host_ip in ipaddress.ip_network(entry_host, strict=False)
    except ValueError:
        return False


def _host_matches_no_proxy(
    hostname: str,
    no_proxy_value: str,
    *,
    scheme: str | None = None,
    port: int | None = None,
) -> bool:
    """Purely offline NO_PROXY check without DNS lookups."""

    host_lower = hostname.lower().rstrip(".")
    try:
        host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host_lower)
    except ValueError:
        host_ip = None

    for raw_entry in no_proxy_value.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        rule = _extract_no_proxy_rule(entry)
        if rule is None:
            continue
        entry_scheme, entry_host, entry_port = rule
        if entry_scheme is not None and entry_scheme != scheme:
            continue
        if entry_port is not None and entry_port != port:
            continue
        if _matches_cidr(host_ip, entry_host):
            return True
        entry_clean = entry_host.lstrip(".").rstrip(".")
        if entry_clean and (host_lower == entry_clean or host_lower.endswith(f".{entry_clean}")):
            return True
    return False


def _detect_proxy_env_vars(
    env: Mapping[str, str],
    target_url: str | None,
) -> tuple[bool, tuple[str, ...]]:
    """Return ``(proxy_applies, present_proxy_var_names)`` without ever returning values."""

    scheme: str | None = None
    hostname: str | None = None
    port: int | None = None
    if target_url is not None:
        parsed = urlsplit(target_url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = _normalize_url_port(scheme, parsed.port)

    if scheme == "http":
        candidate_names = ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    elif scheme == "https":
        candidate_names = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    else:
        candidate_names = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")

    present = tuple(name for name in candidate_names if env.get(name, "").strip())
    if not present:
        return False, ()

    no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    if hostname and no_proxy and _host_matches_no_proxy(hostname, no_proxy, scheme=scheme, port=port):
        return False, present
    return True, present


def _provider_fallback_base_url(model_name: str, env: Mapping[str, str]) -> str | None:
    prefix = _model_provider_prefix(model_name)
    if prefix in _OPENAI_SDK_PROVIDERS:
        value = env.get("OPENAI_BASE_URL", "").strip()
        return value or None
    if prefix == "anthropic":
        value = env.get("ANTHROPIC_BASE_URL", "").strip()
        return value or None
    return None


def _summarize_configuration_error(error: ServerConfigurationError) -> str:
    """Return a redacted summary of a Core configuration loading failure."""

    cause = error.cause
    if isinstance(cause, FileNotFoundError):
        return "The specified Core configuration file was not found."
    if isinstance(cause, PermissionError):
        return "The specified Core configuration file could not be read due to permissions."
    if isinstance(cause, OSError):
        return "The specified Core configuration file could not be read."
    if isinstance(cause, EnvironmentFileError):
        return "The specified Core environment file contains invalid syntax."
    if isinstance(cause, ValidationError):
        locations: list[str] = []
        for problem in cause.errors():
            loc = ".".join(str(part) for part in problem.get("loc", ()))
            if loc and loc not in locations:
                locations.append(loc)
        if locations:
            field_list = ", ".join(locations[:5])
            return f"Core configuration validation failed for field(s): {field_list}."
        return "Core configuration validation failed."
    return "Core configuration could not be loaded."


def _build_debug_info(
    *,
    enabled: bool,
    source_mode: str,
    process_environment_overrides: bool,
    proxy_var_names: tuple[str, ...],
    proxy_routing_flag: bool,
    generation_endpoint_source: str,
) -> dict[str, object] | None:
    if not enabled:
        return None
    return {
        "source_mode": source_mode,
        "process_environment_overrides": process_environment_overrides,
        "generation_endpoint_source": generation_endpoint_source,
        "proxy_env_vars_present": list(proxy_var_names),
        "proxy_routing_flag": proxy_routing_flag,
    }


def _evaluate_matching_gateway_route(
    *,
    capture_setting: CaptureSetting,
    turn_header_status: TurnHeaderStatus,
    generation_display: str | None,
    gateway_display: str | None,
    direct_route_verified: bool,
    proxy_detected: bool,
    debug_info: dict[str, object] | None,
) -> GatewayCaptureCheckResult:
    route_status: RouteStatus = "unresolved_proxy" if proxy_detected else "matches_gateway"
    details = GatewayCaptureCheckDetails(
        route_status=route_status,
        gateway_capture=capture_setting,
        turn_header_status=turn_header_status,
        generation_endpoint=generation_display,
        gateway_endpoint=gateway_display,
        proxy_detected=proxy_detected,
    )
    if direct_route_verified:
        return GatewayCaptureCheckResult(
            finding="invalid_configuration",
            reason="Conflicting inputs: --direct-route-verified was set, but the background Topic Memory generation endpoint matches the supplied Gateway endpoint.",
            next_step="Remove --direct-route-verified or verify the configured background generation base URL and Gateway endpoint.",
            details=details,
            debug_info=debug_info,
        )
    if not proxy_detected and turn_header_status == "invalid":
        return GatewayCaptureCheckResult(
            finding="invalid_configuration",
            reason="The background Topic Memory generation route reaches the supplied Gateway with an invalid X-PowerContext-Turn header value; the Gateway rejects invalid values with HTTP 400.",
            next_step="Set X-PowerContext-Turn to the single value 'internal' in Core's background generation headers (or remove it if not routing through the Gateway); never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    if turn_header_status == "valid_internal":
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason="For the checked background Topic Memory generation route, a valid X-PowerContext-Turn: internal marker is configured, ruling out this Gateway capture path.",
            next_step="No change is required for the checked background generation route. Keep X-PowerContext-Turn: internal limited to Core's background generation route and never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    if capture_setting == "off":
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason="For the checked background Topic Memory generation route, Gateway capture is explicitly disabled, ruling out this capture feedback path.",
            next_step="No change is required while Gateway capture stays disabled. If you enable capture later, add X-PowerContext-Turn: internal only to Core's background generation headers.",
            details=details,
            debug_info=debug_info,
        )
    if proxy_detected:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="The background Topic Memory generation endpoint matches the supplied Gateway endpoint, but proxy routing applies to this target, so this offline check cannot determine whether requests are forwarded to the Gateway or intercepted elsewhere.",
            next_step="Verify the proxy forwarding rules and NO_PROXY settings (including port) for the background generation endpoint. If traffic can reach the Gateway, add X-PowerContext-Turn: internal only to Core's background generation headers; never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    if capture_setting == "on":
        return GatewayCaptureCheckResult(
            finding="potential_feedback_loop",
            reason="The background Topic Memory generation route reaches the supplied Gateway with capture enabled and no X-PowerContext-Turn: internal header. A configuration check cannot establish that a loop occurred, but this route can feed generated content back if captured into the same Scope.",
            next_step="Verify the Gateway's target Scope against the Scope processed by Core. To rule out this capture path on the checked background generation route, add X-PowerContext-Turn: internal only to Core's background generation headers or route background generation directly to the model endpoint; never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    return GatewayCaptureCheckResult(
        finding="insufficient_information",
        reason="The background Topic Memory generation route reaches the supplied Gateway without X-PowerContext-Turn: internal, but the Gateway capture setting is unknown.",
        next_step="Verify whether Gateway capture (for example, PC_GATEWAY_SEDIMENT) is enabled on the supplied Gateway and re-run with --gateway-capture on or --gateway-capture off.",
        details=details,
        debug_info=debug_info,
    )


def _non_matching_route_status(
    *,
    direct_route_verified: bool,
    proxy_detected: bool,
    gateway_cmp: str | None,
    generation_cmp: str | None,
) -> RouteStatus:
    if direct_route_verified and not proxy_detected:
        return "verified_direct"
    if proxy_detected:
        return "unresolved_proxy"
    if gateway_cmp is None:
        return "missing_gateway_endpoint"
    if generation_cmp is None:
        return "missing_generation_endpoint"
    return "unresolved_different_endpoint"


def _evaluate_non_matching_route(
    *,
    capture_setting: CaptureSetting,
    turn_header_status: TurnHeaderStatus,
    generation_cmp: str | None,
    generation_display: str | None,
    gateway_cmp: str | None,
    gateway_display: str | None,
    direct_route_verified: bool,
    proxy_detected: bool,
    debug_info: dict[str, object] | None,
) -> GatewayCaptureCheckResult:
    route_status = _non_matching_route_status(
        direct_route_verified=direct_route_verified,
        proxy_detected=proxy_detected,
        gateway_cmp=gateway_cmp,
        generation_cmp=generation_cmp,
    )
    details = GatewayCaptureCheckDetails(
        route_status=route_status,
        gateway_capture=capture_setting,
        turn_header_status=turn_header_status,
        generation_endpoint=generation_display,
        gateway_endpoint=gateway_display,
        proxy_detected=proxy_detected,
    )
    if capture_setting == "off":
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason="For the checked background Topic Memory generation route, Gateway capture is explicitly disabled on the supplied Gateway, ruling out this capture feedback path.",
            next_step="No change is required while Gateway capture stays disabled. If you enable capture later, verify the background generation route or add X-PowerContext-Turn: internal only to Core's background generation headers.",
            details=details,
            debug_info=debug_info,
        )
    if turn_header_status == "valid_internal":
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason="For the checked background Topic Memory generation route, a valid X-PowerContext-Turn: internal marker is configured, ruling out this Gateway capture path even if the route reaches the Gateway.",
            next_step="No change is required for the checked background generation route. Keep X-PowerContext-Turn: internal limited to Core's background generation route and never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    if proxy_detected:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="Proxy routing is configured for the background Topic Memory generation route, so this offline check cannot determine whether requests reach the supplied Gateway.",
            next_step="Verify the proxy routing rules and NO_PROXY settings for the background generation endpoint. If traffic can reach the Gateway, add X-PowerContext-Turn: internal only to Core's background generation headers; never mark ordinary user traffic as internal.",
            details=details,
            debug_info=debug_info,
        )
    if direct_route_verified:
        return GatewayCaptureCheckResult(
            finding="ruled_out",
            reason="For the checked background Topic Memory generation route, the operator verified a direct route that bypasses the supplied Gateway, ruling out this capture path.",
            next_step="No change is required for the checked background generation route as long as DNS, reverse proxies, and network routing continue to bypass the Gateway.",
            details=details,
            debug_info=debug_info,
        )
    if gateway_cmp is None:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="No Gateway model endpoint was provided, so this offline check cannot compare Core's background Topic Memory generation route against the Gateway.",
            next_step="Verify the Gateway model endpoint URL and capture setting, then re-run with --gateway-endpoint and --gateway-capture on|off.",
            details=details,
            debug_info=debug_info,
        )
    if generation_cmp is None:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="Core uses a provider default endpoint (no explicit generation_base_url is configured), so this offline check cannot confirm whether background Topic Memory generation bypasses the supplied Gateway.",
            next_step="Verify the provider's effective endpoint and network routing for Core's background generation route; if confirmed direct, re-run with --direct-route-verified.",
            details=details,
            debug_info=debug_info,
        )
    return GatewayCaptureCheckResult(
        finding="insufficient_information",
        reason="The background Topic Memory generation endpoint differs from the supplied Gateway endpoint, but different URL strings alone cannot prove a direct route because DNS aliases or reverse proxies may still reach the Gateway.",
        next_step="Verify DNS, reverse proxies, and network routing for the background generation endpoint. If confirmed to bypass the supplied Gateway, re-run with --direct-route-verified; otherwise add X-PowerContext-Turn: internal only to Core's background generation headers.",
        details=details,
        debug_info=debug_info,
    )


def _resolve_generation_url(
    generation_model: str,
    generation_base_url: object | None,
    effective_env: Mapping[str, str],
) -> tuple[str | None, str]:
    if generation_base_url is not None:
        return str(generation_base_url), "inference.generation_base_url"
    fallback_url = _provider_fallback_base_url(generation_model, effective_env)
    if fallback_url is not None:
        return fallback_url, "provider_env_base_url"
    return None, "none"


def _effective_provider_env(
    *,
    environment: Mapping[str, str] | None,
) -> Mapping[str, str]:
    """Return the provider/SDK environment active inside ``server_settings_context``.

    ``server_settings_context`` clears ``POWERCONTEXT_SERVER_*`` in file mode
    while preserving non-server process variables (such as ``OPENAI_BASE_URL``,
    ``ANTHROPIC_BASE_URL``, and ``OPENAI_CUSTOM_HEADERS``) absent from the env
    file. Capturing ``os.environ`` inside the context matches SDK resolution.
    """

    if environment is not None:
        return environment
    return dict(os.environ)


def _effective_proxy_env(
    *,
    env_file: Path | None,
    environment: Mapping[str, str] | None,
    process_environment_overrides: bool,
) -> Mapping[str, str]:
    if environment is not None:
        return environment
    if env_file is not None and not process_environment_overrides:
        return read_environment_file(env_file)
    return dict(os.environ)


def check_gateway_capture_loop(
    *,
    env_file: Path | None = None,
    environment: Mapping[str, str] | None = None,
    process_environment_overrides: bool = False,
    gateway_endpoint: str | None = None,
    gateway_capture: str | None = None,
    direct_route_verified: bool = False,
    proxy_routing: bool = False,
    debug: bool = False,
) -> GatewayCaptureCheckResult:
    """Run an offline, read-only check for potential Gateway capture feedback loops."""

    source_mode = (
        "env_file" if env_file is not None else "environment_mapping" if environment is not None else "process_env"
    )

    capture_setting, capture_error = _parse_capture_setting(gateway_capture)
    if capture_error is not None or capture_setting is None:
        return GatewayCaptureCheckResult(
            finding="invalid_configuration",
            reason=capture_error or "Invalid --gateway-capture value.",
            next_step="Re-run with --gateway-capture set to on or off (or omit it if unknown).",
            details=GatewayCaptureCheckDetails(
                route_status="invalid",
                gateway_capture="unknown",
                turn_header_status="not_evaluated",
                generation_endpoint=None,
                gateway_endpoint=None,
                proxy_detected=proxy_routing,
            ),
            debug_info=_build_debug_info(
                enabled=debug,
                source_mode=source_mode,
                process_environment_overrides=process_environment_overrides,
                proxy_var_names=(),
                proxy_routing_flag=proxy_routing,
                generation_endpoint_source="not_evaluated",
            ),
        )

    gateway_cmp: str | None = None
    gateway_display: str | None = None
    if gateway_endpoint is not None and gateway_endpoint.strip():
        gateway_cmp, gateway_display = _parse_and_normalize_url(gateway_endpoint)
        if gateway_cmp is None:
            return GatewayCaptureCheckResult(
                finding="invalid_configuration",
                reason="The supplied --gateway-endpoint is not a valid absolute HTTP or HTTPS URL.",
                next_step="Provide a valid Gateway model endpoint URL (for example, http://127.0.0.1:18080/gateway/v1).",
                details=GatewayCaptureCheckDetails(
                    route_status="invalid",
                    gateway_capture=capture_setting,
                    turn_header_status="not_evaluated",
                    generation_endpoint=None,
                    gateway_endpoint=None,
                    proxy_detected=proxy_routing,
                ),
                debug_info=_build_debug_info(
                    enabled=debug,
                    source_mode=source_mode,
                    process_environment_overrides=process_environment_overrides,
                    proxy_var_names=(),
                    proxy_routing_flag=proxy_routing,
                    generation_endpoint_source="not_evaluated",
                ),
            )

    try:
        with server_settings_context(
            env_file=env_file,
            environment=environment,
            process_environment_overrides=process_environment_overrides,
        ) as settings:
            provider_env = _effective_provider_env(environment=environment)
            proxy_env = _effective_proxy_env(
                env_file=env_file,
                environment=environment,
                process_environment_overrides=process_environment_overrides,
            )
            generation_model = settings.inference.generation_model
            generation_base_url = settings.inference.generation_base_url
            turn_header_status = _evaluate_effective_turn_header(
                generation_model,
                settings.inference.generation_headers,
                provider_env,
            )
    except ServerConfigurationError as error:
        return GatewayCaptureCheckResult(
            finding="invalid_configuration",
            reason=_summarize_configuration_error(error),
            next_step="Fix the Core configuration file or environment variables and re-run this check.",
            details=GatewayCaptureCheckDetails(
                route_status="invalid",
                gateway_capture=capture_setting,
                turn_header_status="not_evaluated",
                generation_endpoint=None,
                gateway_endpoint=gateway_display,
                proxy_detected=proxy_routing,
            ),
            debug_info=_build_debug_info(
                enabled=debug,
                source_mode=source_mode,
                process_environment_overrides=process_environment_overrides,
                proxy_var_names=(),
                proxy_routing_flag=proxy_routing,
                generation_endpoint_source="load_failed",
            ),
        )

    if generation_model is None:
        return GatewayCaptureCheckResult(
            finding="insufficient_information",
            reason="Background Topic Memory generation is not configured (generation_model is unset) in the loaded Core configuration.",
            next_step="Verify that you loaded the intended Core configuration; if background Topic Memory generation runs with another config, check that config instead.",
            details=GatewayCaptureCheckDetails(
                route_status="missing_generation_model",
                gateway_capture=capture_setting,
                turn_header_status="not_evaluated",
                generation_endpoint=None,
                gateway_endpoint=gateway_display,
                proxy_detected=proxy_routing,
            ),
            debug_info=_build_debug_info(
                enabled=debug,
                source_mode=source_mode,
                process_environment_overrides=process_environment_overrides,
                proxy_var_names=(),
                proxy_routing_flag=proxy_routing,
                generation_endpoint_source="none",
            ),
        )

    raw_generation_url, generation_endpoint_source = _resolve_generation_url(
        generation_model, generation_base_url, provider_env
    )
    generation_cmp: str | None = None
    generation_display: str | None = None
    if raw_generation_url is not None:
        generation_cmp, generation_display = _parse_and_normalize_url(raw_generation_url)
        if generation_cmp is None:
            return GatewayCaptureCheckResult(
                finding="invalid_configuration",
                reason="The effective background generation base URL is not a valid absolute HTTP or HTTPS URL.",
                next_step="Fix the background generation base URL in Core configuration and re-run this check.",
                details=GatewayCaptureCheckDetails(
                    route_status="invalid",
                    gateway_capture=capture_setting,
                    turn_header_status=turn_header_status,
                    generation_endpoint=None,
                    gateway_endpoint=gateway_display,
                    proxy_detected=proxy_routing,
                ),
                debug_info=_build_debug_info(
                    enabled=debug,
                    source_mode=source_mode,
                    process_environment_overrides=process_environment_overrides,
                    proxy_var_names=(),
                    proxy_routing_flag=proxy_routing,
                    generation_endpoint_source=generation_endpoint_source,
                ),
            )

    proxy_env_applies, proxy_var_names = _detect_proxy_env_vars(proxy_env, generation_display)
    proxy_detected = proxy_routing or proxy_env_applies
    debug_info = _build_debug_info(
        enabled=debug,
        source_mode=source_mode,
        process_environment_overrides=process_environment_overrides,
        proxy_var_names=proxy_var_names,
        proxy_routing_flag=proxy_routing,
        generation_endpoint_source=generation_endpoint_source,
    )

    if gateway_cmp is not None and generation_cmp is not None and generation_cmp == gateway_cmp:
        return _evaluate_matching_gateway_route(
            capture_setting=capture_setting,
            turn_header_status=turn_header_status,
            generation_display=generation_display,
            gateway_display=gateway_display,
            direct_route_verified=direct_route_verified,
            proxy_detected=proxy_detected,
            debug_info=debug_info,
        )
    return _evaluate_non_matching_route(
        capture_setting=capture_setting,
        turn_header_status=turn_header_status,
        generation_cmp=generation_cmp,
        generation_display=generation_display,
        gateway_cmp=gateway_cmp,
        gateway_display=gateway_display,
        direct_route_verified=direct_route_verified,
        proxy_detected=proxy_detected,
        debug_info=debug_info,
    )


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only, offline check for potential Gateway capture feedback loops on "
            "Core's background Topic Memory generation route."
        )
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Path to the Core environment file to inspect (read-only).",
    )
    parser.add_argument(
        "--process-environment-overrides",
        action="store_true",
        help="Match `pc server run` precedence where process environment overrides --env-file.",
    )
    parser.add_argument(
        "--gateway-endpoint",
        default=None,
        help="Operator-supplied Gateway model endpoint URL (for example, http://127.0.0.1:18080/gateway/v1).",
    )
    parser.add_argument(
        "--gateway-capture",
        default=None,
        help="Operator-supplied Gateway capture setting: on, off, or unknown.",
    )
    parser.add_argument(
        "--direct-route-verified",
        action="store_true",
        help="Confirm that the operator verified the background generation endpoint bypasses the supplied Gateway.",
    )
    parser.add_argument(
        "--proxy-routing",
        action="store_true",
        help="Indicate that proxy routing is present on the background generation path.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print the check result as JSON instead of terminal summary text.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Include redacted diagnostic metadata without secrets, full headers, or raw configuration.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    result = check_gateway_capture_loop(
        env_file=args.env_file,
        process_environment_overrides=args.process_environment_overrides,
        gateway_endpoint=args.gateway_endpoint,
        gateway_capture=args.gateway_capture,
        direct_route_verified=args.direct_route_verified,
        proxy_routing=args.proxy_routing,
        debug=args.debug,
    )
    output = result.format_json() if args.json_output else result.format_text()
    print(output, file=sys.stdout)
    return result.exit_code


__all__ = [
    "CHECKED_ROUTE",
    "EXIT_CODES",
    "TURN_HEADER_NAME",
    "CaptureSetting",
    "Finding",
    "GatewayCaptureCheckDetails",
    "GatewayCaptureCheckResult",
    "RouteStatus",
    "TurnHeaderStatus",
    "build_argument_parser",
    "check_gateway_capture_loop",
    "main",
]
