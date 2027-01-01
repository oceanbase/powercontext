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

"""Offline check for a Gateway capture feedback path on Core's background generation route.

The check loads Core settings with the Server configuration loader and compares the background
generation route, as Topic Memory opens it, with a Gateway endpoint and capture setting supplied by
the operator. It never starts a service, opens a database, resolves a host name or calls a model.

Every output is built from a closed vocabulary: fixed sentences, schema field names, error kinds
and line numbers. Endpoints, header names and values, model IDs, proxy addresses, file content and
third-party error text stay out, because settings routinely hold credentials.
"""

from __future__ import annotations

import json
import os
import re
import types
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import Any, NamedTuple, Union, get_args, get_origin

import httpx2
from pydantic import AnyHttpUrl, BaseModel, SecretStr, TypeAdapter, ValidationError
from pydantic_settings import SettingsError

from powercontext.builtin.runtime.composition import (
    _OPENAI_SDK_PROVIDERS,
    BuiltinConfigurationError,
    _validate_generation_endpoint,
)
from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.env_file import EnvironmentFileError
from powercontext.server.configuration import ServerConfigurationError, server_settings_context
from powercontext.server.settings import ServerSettings

CHECKED_ROUTE = "background_generation"
TURN_HEADER = "x-powercontext-turn"
_URL = TypeAdapter(AnyHttpUrl)


class Finding(StrEnum):
    """Outcome of the check for the background generation route."""

    POTENTIAL_FEEDBACK_LOOP = "potential_feedback_loop"
    RULED_OUT = "ruled_out"
    INPUT_ERROR = "input_error"
    INSUFFICIENT_INFORMATION = "insufficient_information"


EXIT_CODES = {
    Finding.RULED_OUT: 0,
    Finding.POTENTIAL_FEEDBACK_LOOP: 1,
    Finding.INPUT_ERROR: 2,
    Finding.INSUFFICIENT_INFORMATION: 3,
}


class GatewayCapture(StrEnum):
    """Operator-supplied state of the Gateway's ``PC_GATEWAY_SEDIMENT`` setting."""

    ON = "on"
    OFF = "off"
    UNKNOWN = "unknown"


class VerifiedRoute(StrEnum):
    """Where the operator has verified that background generation requests are delivered."""

    GATEWAY = "gateway"
    DIRECT = "direct"


class Route(StrEnum):
    GATEWAY = "gateway"
    DIRECT = "direct"
    UNRESOLVED = "unresolved"
    NOT_EVALUATED = "not_evaluated"


class RouteBasis(StrEnum):
    ENDPOINT_MATCH = "endpoint_match"
    OPERATOR_VERIFIED = "operator_verified"
    ENDPOINT_DIFFERS = "endpoint_differs"
    PROXY = "proxy"
    PROTOCOL_NOT_CAPTURED = "protocol_not_captured"
    CORE_ENDPOINT_UNKNOWN = "core_endpoint_unknown"
    GATEWAY_ENDPOINT_MISSING = "gateway_endpoint_missing"
    GENERATION_NOT_CONFIGURED = "generation_not_configured"
    NOT_EVALUATED = "not_evaluated"


class TurnMarker(StrEnum):
    ABSENT = "absent"
    INTERNAL = "internal"
    # Sent by Core, rejected by the Gateway with HTTP 400.
    INVALID = "invalid"
    # Refused by Core's HTTP client before the request leaves the process.
    UNSENDABLE = "unsendable"
    NOT_EVALUATED = "not_evaluated"


@dataclass(frozen=True, slots=True)
class CaptureFeedbackReport:
    """One assessment, rendered identically as text and JSON."""

    finding: Finding
    reason: str
    next_step: str
    route: Route = Route.NOT_EVALUATED
    route_basis: RouteBasis = RouteBasis.NOT_EVALUATED
    turn_marker: TurnMarker = TurnMarker.NOT_EVALUATED
    capture: GatewayCapture = GatewayCapture.UNKNOWN
    # Non-secret details for ``--debug``: fixed labels, setting names and counts, never values.
    diagnostics: tuple[tuple[str, str], ...] = ()

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.finding]

    def as_dict(self) -> dict[str, str]:
        return {
            "checked_route": CHECKED_ROUTE,
            "finding": self.finding.value,
            "reason": self.reason,
            "next_step": self.next_step,
            "route": self.route.value,
            "route_basis": self.route_basis.value,
            "turn_marker": self.turn_marker.value,
            "capture": self.capture.value,
        }


_TEXT_LABELS = {
    "checked_route": "Checked route",
    "finding": "Finding",
    "reason": "Reason",
    "next_step": "Next step",
    "route": "Route",
    "route_basis": "Route basis",
    "turn_marker": "Turn marker",
    "capture": "Gateway capture",
}


def render_text(report: CaptureFeedbackReport) -> str:
    """Render the report as one ``Label: value`` line per JSON field, in the same order."""

    return "\n".join(f"{_TEXT_LABELS[name]}: {value}" for name, value in report.as_dict().items())


def render_json(report: CaptureFeedbackReport) -> str:
    return json.dumps(report.as_dict(), ensure_ascii=False)


def render_debug(report: CaptureFeedbackReport) -> str:
    return "\n".join(f"debug: {name}={value}" for name, value in report.diagnostics)


# Request paths Core appends to the base URL, by the provider prefix of the generation model.
_CHAT = "/chat/completions"
_RESPONSES = "/responses"
_MESSAGES = "/v1/messages"
_REQUEST_PATHS = {
    "openai-chat": _CHAT,
    "deepseek": _CHAT,
    "qwen": _CHAT,
    "kimi": _CHAT,
    "openai": _RESPONSES,
    "openai-responses": _RESPONSES,
    "grok": _RESPONSES,
    "anthropic": _MESSAGES,
}
# The Gateway captures only these model routes below its /gateway/v1 base.
_CAPTURED_PATHS = (_CHAT, _RESPONSES)
_KNOWN_PROVIDERS = frozenset({*_REQUEST_PATHS, "claude-cli", "gemini-cli", "openai-codex"})
# Providers whose client is the OpenAI SDK, including those with a fixed endpoint.
_OPENAI_CLIENT_PROVIDERS = frozenset({*_REQUEST_PATHS, "openai-codex"}) - {"anthropic"}


def _provider(model: str) -> str | None:
    return model.split(":", 1)[0] if ":" in model else None


def _provider_label(model: str) -> str:
    """Name the provider for diagnostics only when it is one Core knows; a malformed ID is not echoed."""

    provider = _provider(model)
    if provider is None:
        return "unprefixed"
    return provider if provider in _KNOWN_PROVIDERS else "other"


class _Endpoint(NamedTuple):
    """Comparable endpoint identity; user information is excluded so it never matters or leaks."""

    scheme: str
    host: str
    port: int | None
    path: str
    query: str | None


def _endpoint(url: AnyHttpUrl) -> _Endpoint:
    # Pydantic already lowercases the scheme and host and drops default ports.
    path = url.path or ""
    return _Endpoint(url.scheme, url.host or "", url.port, path.removesuffix("/"), url.query)


def _gateway_endpoint(raw: str) -> _Endpoint | None:
    """Parse the operator's Gateway model URL; ``None`` when it is not a plain HTTP(S) URL."""

    try:
        url = _URL.validate_python(raw.strip())
    except ValidationError:
        return None
    if url.username is not None or url.password is not None or url.query is not None or url.fragment is not None:
        return None
    endpoint = _endpoint(url)
    # Accept a complete model route as well as the model base URL.
    for path in _CAPTURED_PATHS:
        if endpoint.path.endswith(path):
            return endpoint._replace(path=endpoint.path.removesuffix(path))
    return endpoint


# h11, which sends Core's model requests, checks the encoded bytes: no NUL, and ASCII whitespace only
# as spaces or tabs inside the value. Anything else fails before the request leaves Core.
_SENDABLE_VALUE = re.compile(rb"(?:[^\x00\s]+(?:[ \t]+[^\x00\s]+)*)?")


def _header_encoding(model: str | None) -> str:
    """Name the encoding of header values: the Anthropic SDK uses UTF-8, httpx2 defaults to ASCII."""

    return "utf-8" if model is not None and _provider(model) == "anthropic" else "ascii"


def _sendable(value: str, encoding: str) -> bool:
    try:
        encoded = value.encode(encoding)
    except UnicodeEncodeError:
        return False
    return _SENDABLE_VALUE.fullmatch(encoded) is not None


def _unsendable_values(encoding: str) -> str:
    text = "invalid Unicode" if encoding == "utf-8" else "a non-ASCII character"
    return f"leading or trailing whitespace, a line break, NUL or {text}"


_HEADER_NAME = re.compile(r"[-!#$%&'*+.^_`|~0-9A-Za-z]+")


def _sdk_headers(model: str) -> tuple[dict[str, str], str]:
    """Read the headers the provider SDK adds from its own variable, and name that variable.

    The SDKs parse ``Name: value`` lines, ignore lines without a colon and let a later line win.
    """

    provider = _provider(model)
    if provider in _OPENAI_CLIENT_PROVIDERS:
        variable = "OPENAI_CUSTOM_HEADERS"
    elif provider == "anthropic":
        variable = "ANTHROPIC_CUSTOM_HEADERS"
    else:
        return {}, ""
    lines = (line.partition(":") for line in os.environ.get(variable, "").split("\n"))
    return {name.strip().lower(): value.strip() for name, colon, value in lines if colon}, variable


def _effective_headers(configured: Mapping[str, SecretStr], sdk: Mapping[str, str]) -> dict[str, str]:
    """Merge as the SDKs do: names ignore case and a configured generation header wins."""

    return {**sdk, **{name.lower(): value.get_secret_value() for name, value in configured.items()}}


def _turn_marker(headers: Mapping[str, str], encoding: str) -> TurnMarker:
    """Classify the marker as Core's client and then the Gateway's ``internal_turn`` rule treat it."""

    value = headers.get(TURN_HEADER)
    if value is None:
        return TurnMarker.ABSENT
    if not _sendable(value, encoding):
        return TurnMarker.UNSENDABLE
    return TurnMarker.INTERNAL if value.lower() == "internal" else TurnMarker.INVALID


def _refused_provider(model: str, inference: InferenceConfig) -> str | None:
    """Explain why Core refuses to open this route, following ``_open_pydantic_ai_model``.

    Topic Memory opens generation with provider retries disabled. With a custom base URL, custom
    headers or inference protection, only the OpenAI SDK providers and Anthropic build a client.
    """

    try:
        _validate_generation_endpoint(
            model,
            inference.generation_base_url,
            inference.generation_headers,
            inference.protection,
            disable_provider_retries=True,
        )
    except BuiltinConfigurationError:
        if model.startswith("claude-cli:"):
            return "Core does not run background generation through the claude-cli provider."
        return "Core requires a provider-prefixed generation model when a base URL or headers are configured."
    provider = _provider(model)
    if provider in _OPENAI_SDK_PROVIDERS or provider == "anthropic":
        return None
    if inference.protection.mode != "disabled":
        return "With inference protection enabled, Core runs background generation only through OpenAI or Anthropic providers."
    if inference.generation_base_url is not None or inference.generation_headers:
        return "Core accepts a generation base URL or headers only for openai, openai-chat, openai-responses and anthropic models."
    return None


class _UnusableSettingError(ValueError):
    """An environment setting outside the Server schema that Core's model client cannot use."""

    def __init__(self, setting: str, problem: str) -> None:
        super().__init__(f"{setting} {problem}")


def _generation_endpoint(model: str, base_url: AnyHttpUrl | None) -> tuple[AnyHttpUrl | None, str]:
    """Resolve the endpoint Core's provider clients use and name its source.

    Read inside the loader's context so provider fallbacks see the same environment as Core.
    Provider defaults are left unresolved: a well-known URL proves nothing about the network path.
    """

    if base_url is not None:
        return base_url, "inference.generation_base_url"
    provider = _provider(model)
    variable = (
        "OPENAI_BASE_URL"
        if provider in _OPENAI_SDK_PROVIDERS
        else "ANTHROPIC_BASE_URL"
        if provider == "anthropic"
        else None
    )
    value = None if variable is None else os.environ.get(variable)
    if value is None or variable is None:
        return None, "provider_default"
    # The SDKs pass the value to httpx2 unchanged: an empty value is not replaced by the default,
    # and surrounding whitespace, which Pydantic would drop, makes the URL relative.
    try:
        parsed = httpx2.URL(value)
        if parsed.scheme in {"http", "https"} and parsed.host:
            return _URL.validate_python(value), variable
    except (httpx2.InvalidURL, ValidationError):
        pass
    raise _UnusableSettingError(variable, "is set but is not an absolute HTTP(S) URL")


def _no_proxy_pattern(entry: str) -> httpx2.URL:
    """Read one ``NO_PROXY`` entry as httpx2 does; a leading ``*`` in the host also matches subdomains."""

    if "://" in entry:
        return httpx2.URL(entry)
    address = entry.split("/")[0]
    if _is_address(address, IPv6Address):
        return httpx2.URL(f"all://[{address}]")
    exact = _is_address(address, IPv4Address) or entry.lower() == "localhost"
    return httpx2.URL(f"all://{entry}" if exact else f"all://*{entry}")


def _is_address(value: str, kind: type[IPv4Address] | type[IPv6Address]) -> bool:
    try:
        kind(value)
    except ValueError:
        return False
    return True


def _bypasses_proxy(url: httpx2.URL, patterns: Iterable[httpx2.URL]) -> bool:
    """Match scheme, host and port. Both sides omit the default port of their own scheme."""

    for pattern in patterns:
        if pattern.scheme not in {"all", url.scheme} or pattern.port not in {None, url.port}:
            continue
        host = pattern.host
        if host.startswith("*."):
            matched = url.host.endswith(host[1:])
        elif host.startswith("*"):
            matched = url.host == host[1:] or url.host.endswith(f".{host[1:]}")
        else:
            matched = url.host == host
        if matched:
            return True
    return False


def _proxy_source(url: AnyHttpUrl | None, inference: InferenceConfig) -> str | None:
    """Name the proxy source that applies to ``url``, or ``None`` when requests go to it directly."""

    if inference.protection.mode != "disabled":
        # Protection injects its own transport, and httpx2 then ignores environment proxies.
        return None
    # The same lookup the HTTP clients use, including platform proxy settings; it reads local state only.
    proxies = urllib.request.getproxies()
    entries = [entry for item in proxies.get("no", "").split(",") if (entry := item.strip())]
    if "*" in entries:
        return None
    try:
        # A client reads every entry when it is created, whether or not a proxy is set.
        patterns = [_no_proxy_pattern(entry) for entry in entries]
    except httpx2.InvalidURL:
        raise _UnusableSettingError("NO_PROXY", "has an entry the HTTP client cannot parse") from None
    if url is None or not (proxies.get(url.scheme) or proxies.get("all")):
        return None
    if _bypasses_proxy(httpx2.URL(str(url)), patterns):
        return None
    names = [
        name
        for name in (f"{url.scheme.upper()}_PROXY", "ALL_PROXY")
        for candidate in (name, name.lower())
        if os.environ.get(candidate, "").strip()
    ]
    return ",".join(dict.fromkeys(names)) or "system proxy settings"


def _route(
    endpoint: AnyHttpUrl | None,
    proxy: str | None,
    gateway: _Endpoint | None,
    verified_route: VerifiedRoute | None,
    request_path: str | None,
) -> tuple[Route, RouteBasis]:
    """Only an operator's verification or an exact endpoint match without a proxy settles the route."""

    if verified_route is VerifiedRoute.DIRECT:
        return Route.DIRECT, RouteBasis.OPERATOR_VERIFIED
    if request_path is not None and request_path not in _CAPTURED_PATHS:
        # The request cannot land on a capture route of any Gateway, whatever the host.
        return Route.UNRESOLVED, RouteBasis.PROTOCOL_NOT_CAPTURED
    if verified_route is VerifiedRoute.GATEWAY:
        return Route.GATEWAY, RouteBasis.OPERATOR_VERIFIED
    if gateway is None:
        return Route.UNRESOLVED, RouteBasis.GATEWAY_ENDPOINT_MISSING
    if endpoint is None:
        return Route.UNRESOLVED, RouteBasis.CORE_ENDPOINT_UNKNOWN
    if proxy is not None:
        return Route.UNRESOLVED, RouteBasis.PROXY
    if _endpoint(endpoint) == gateway:
        return Route.GATEWAY, RouteBasis.ENDPOINT_MATCH
    return Route.UNRESOLVED, RouteBasis.ENDPOINT_DIFFERS


def _precedence(env_file: Path | None, process_environment_overrides: bool) -> str:
    if env_file is None:
        return "process environment only"
    return "process environment overrides file" if process_environment_overrides else "file is authoritative"


_VERIFY_ROUTE = (
    "Verify where Core delivers background generation requests, including any load balancer, proxy or DNS alias. "
    "Re-run with --verified-route gateway if they reach this Gateway, or --verified-route direct if they bypass it."
)
_UNRESOLVED: dict[RouteBasis, tuple[str, str]] = {
    RouteBasis.ENDPOINT_DIFFERS: (
        "The background generation endpoint differs from the supplied Gateway endpoint, "
        "but different URLs do not prove that requests bypass this Gateway.",
        _VERIFY_ROUTE,
    ),
    RouteBasis.PROXY: (
        "An outbound proxy applies to the background generation endpoint, so its destination cannot be "
        "determined offline.",
        _VERIFY_ROUTE,
    ),
    RouteBasis.PROTOCOL_NOT_CAPTURED: (
        "Background generation uses the Anthropic Messages protocol (/v1/messages below the base URL), and the "
        "Gateway captures only /gateway/v1/chat/completions and /gateway/v1/responses.",
        "Check whether a proxy between Core and this Gateway translates these requests to a Gateway Chat "
        "Completions or Responses route. If none does, this capture path does not apply; if one does, add "
        "X-PowerContext-Turn: internal to the background generation headers.",
    ),
    RouteBasis.CORE_ENDPOINT_UNKNOWN: (
        "Background generation uses the model provider's default endpoint, which this check does not resolve.",
        _VERIFY_ROUTE,
    ),
    RouteBasis.GATEWAY_ENDPOINT_MISSING: (
        "No Gateway model endpoint was supplied, so the background generation route cannot be compared with it.",
        "Re-run with --gateway-url set to the Gateway's model base URL, for example http://127.0.0.1:8787/gateway/v1.",
    ),
    RouteBasis.GENERATION_NOT_CONFIGURED: (
        "The loaded configuration does not define a background generation model.",
        "Confirm that this is the configuration the Core deployment runs with; background generation is "
        "configured by POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL.",
    ),
}


def _assess(route: Route, basis: RouteBasis, marker: TurnMarker, capture: GatewayCapture) -> tuple[Finding, str, str]:
    """Decide the finding for the background generation route only."""

    if route is Route.DIRECT:
        return (
            Finding.RULED_OUT,
            "The operator verified that background generation requests bypass this Gateway, "
            "so this Gateway cannot capture them.",
            "Re-run this check when the background generation endpoint, proxy settings or Gateway address change.",
        )
    # The Gateway validates the marker before anything else, whether or not capture is enabled.
    if route is Route.GATEWAY and marker is TurnMarker.INVALID:
        return (
            Finding.INPUT_ERROR,
            "Background generation requests reach this Gateway with an X-PowerContext-Turn value other than a "
            "single internal; the Gateway rejects them with HTTP 400.",
            "Set X-PowerContext-Turn to internal in the background generation headers "
            "(POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS) and keep their existing authentication headers.",
        )
    if capture is GatewayCapture.OFF:
        return (
            Finding.RULED_OUT,
            "Capture is disabled on this Gateway, so it does not store background generation requests as Sources.",
            "Re-run this check before enabling PC_GATEWAY_SEDIMENT on this Gateway.",
        )
    if marker is TurnMarker.INTERNAL:
        return (
            Finding.RULED_OUT,
            "Background generation requests carry X-PowerContext-Turn: internal, so the Gateway does not capture them.",
            "Keep the marker on the background generation headers only. If a proxy sits between Core and this "
            "Gateway, confirm that it forwards the header unchanged.",
        )
    if route is Route.UNRESOLVED:
        reason, next_step = _UNRESOLVED[basis]
        if marker is TurnMarker.INVALID:
            reason += " Its X-PowerContext-Turn value is also not a single internal."
            next_step += " A Gateway that receives these requests rejects them with HTTP 400."
        return Finding.INSUFFICIENT_INFORMATION, reason, next_step
    if capture is GatewayCapture.UNKNOWN:
        return (
            Finding.INSUFFICIENT_INFORMATION,
            "Background generation requests reach this Gateway without X-PowerContext-Turn: internal, "
            "but the Gateway capture setting was not supplied.",
            "Check PC_GATEWAY_SEDIMENT on this Gateway and re-run with --gateway-capture on or off.",
        )
    return (
        Finding.POTENTIAL_FEEDBACK_LOOP,
        "Background generation requests reach this Gateway without X-PowerContext-Turn: internal while capture is "
        "enabled, so the Gateway can store them as Sources. A configuration check cannot establish that a loop "
        "occurred.",
        "Verify the Scope this Gateway captures into (PC_GATEWAY_DEFAULT_SCOPE or X-PowerContext-Scope-ID). "
        "If Core processes that Scope, add X-PowerContext-Turn: internal to the background generation headers "
        "only, or route background generation directly to the model provider. Leave ordinary client requests "
        "unmarked.",
    )


# Configuration errors -------------------------------------------------------------------------------
#
# Validator messages, Pydantic messages, dictionary keys and parser messages can all contain input:
# Pydantic embeds union tags in ``msg`` even with inputs hidden, header names appear in ``loc`` and
# the environment parser quotes variable names. Only the pieces below reach the output.

_ERROR_KINDS: tuple[tuple[str, str], ...] = (
    ("missing", "is required"),
    ("extra_forbidden", "is not a supported setting"),
    ("union_tag", "names an unsupported kind"),
    ("url", "must be an absolute HTTP(S) URL"),
    ("json", "must be valid JSON"),
    ("int", "must be an integer"),
    ("float", "must be a number"),
    ("bool", "must be true or false"),
    ("string", "must be a non-empty string of the expected form"),
    ("literal_error", "must be one of the supported values"),
    ("enum", "must be one of the supported values"),
    ("dict", "must be a JSON object"),
    ("model", "must be a JSON object"),
    ("list", "must be a JSON array"),
    ("tuple", "must be a JSON array"),
    ("greater_than", "is out of range"),
    ("less_than", "is out of range"),
    ("too_short", "has too few items"),
    ("too_long", "has too many items"),
)
# Fixed validator messages that help fix the generation route; any other validator text is withheld.
_KNOWN_VALUE_ERRORS = frozenset({
    "inference header names must be non-empty HTTP field names",
    "inference header names must be unique ignoring case",
    "inference header values must not be empty",
    "generation overrides require generation_model",
    "generation_model_settings requires generation_model",
    "configure credentials and static headers through the dedicated headers field",
    "Server workspace must be an existing directory",
})
_ENVIRONMENT_FILE_ERRORS = (
    ("invalid NUL character", "contains a NUL character"),
    ("invalid assignment", "is not a NAME=value assignment with balanced quotes"),
    ("invalid environment name", "assigns an invalid variable name"),
    ("duplicate environment name", "repeats a variable assigned on an earlier line"),
)


def _model_type(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if get_origin(annotation) in (Union, types.UnionType):
        models = [model for argument in get_args(annotation) if (model := _model_type(argument)) is not None]
        return models[0] if len(models) == 1 else None
    return None


def _schema_location(location: Sequence[int | str]) -> str:
    """Keep the leading schema field names and stop before the first user-controlled key or tag."""

    parts: list[str] = []
    model: type[BaseModel] | None = ServerSettings
    for part in location:
        if model is None or not isinstance(part, str) or part not in model.model_fields:
            break
        parts.append(part)
        model = _model_type(model.model_fields[part].annotation)
    return ".".join(parts) or "Server settings"


def _validation_problem(problem: Mapping[str, Any]) -> str:
    location = _schema_location(problem["loc"])
    kind = str(problem["type"])
    if kind in {"value_error", "assertion_error"}:
        message = str(problem.get("msg", "")).removeprefix("Value error, ").removeprefix("Assertion failed, ")
        return f"{location}: {message}" if message in _KNOWN_VALUE_ERRORS else f"{location} is invalid"
    description = next((text for prefix, text in _ERROR_KINDS if kind.startswith(prefix)), "is invalid")
    return f"{location} {description}"


def _environment_file_problem(error: EnvironmentFileError, env_file: Path | None) -> str:
    message = str(error)
    if message.startswith("invalid UTF-8 environment file"):
        return "the environment file is not valid UTF-8"
    for prefix, description in _ENVIRONMENT_FILE_ERRORS:
        lead = f"{prefix} at {env_file}:"
        if env_file is not None and message.startswith(lead):
            line = re.match(r"\d+", message.removeprefix(lead))
            if line is not None:
                return f"line {line.group()} of the environment file {description}"
    return "the environment file could not be parsed"


def _configuration_problem(error: ServerConfigurationError, env_file: Path | None) -> str:
    cause = error.cause
    if isinstance(cause, ValidationError):
        problems = dict.fromkeys(_validation_problem(problem) for problem in cause.errors())
        return "; ".join(problems) or "Server settings are invalid"
    if isinstance(cause, SettingsError):
        field = re.search(r'field "(\w+)"', str(cause))
        name = field.group(1) if field is not None and field.group(1) in ServerSettings.model_fields else None
        return f"{name or 'a Server setting'} could not be parsed; check JSON syntax and value types"
    if isinstance(cause, EnvironmentFileError):
        return _environment_file_problem(cause, env_file)
    if isinstance(cause, OSError):
        return "the environment file cannot be read"
    return "Server settings are invalid"


def check_capture_feedback(  # noqa: C901 - one ordered decision over loaded settings
    *,
    env_file: Path | None,
    process_environment_overrides: bool,
    gateway_url: str | None,
    capture: GatewayCapture,
    verified_route: VerifiedRoute | None,
) -> CaptureFeedbackReport:
    """Assess whether Core's background generation route can be captured by the supplied Gateway.

    ``env_file`` and ``process_environment_overrides`` follow ``server_settings_context``: with the
    override enabled, process variables win as in ``powercontext server run``; otherwise the file is
    authoritative as for native services. Nothing is written and no connection is opened.
    """

    def input_error(
        reason: str, next_step: str, marker: TurnMarker = TurnMarker.NOT_EVALUATED
    ) -> CaptureFeedbackReport:
        return CaptureFeedbackReport(Finding.INPUT_ERROR, reason, next_step, turn_marker=marker, capture=capture)

    gateway = None
    if gateway_url is not None:
        gateway = _gateway_endpoint(gateway_url)
        if gateway is None:
            return input_error(
                "The supplied Gateway endpoint is not an absolute HTTP(S) URL without credentials, query or fragment.",
                "Supply the Gateway's model base URL, for example http://127.0.0.1:8787/gateway/v1.",
            )
    endpoint: AnyHttpUrl | None = None
    endpoint_source = "none"
    proxy: str | None = None
    sdk_headers: dict[str, str] = {}
    sdk_header_source = ""
    unusable: _UnusableSettingError | None = None
    try:
        with server_settings_context(
            env_file=env_file, process_environment_overrides=process_environment_overrides
        ) as settings:
            # Resolve provider fallbacks, SDK headers and proxies while the loader's environment is applied.
            inference = settings.inference
            model = inference.generation_model
            if model is not None:
                sdk_headers, sdk_header_source = _sdk_headers(model)
                try:
                    endpoint, endpoint_source = _generation_endpoint(model, inference.generation_base_url)
                    proxy = _proxy_source(endpoint, inference)
                except _UnusableSettingError as error:
                    unusable = error
    except ServerConfigurationError as error:
        return input_error(
            f"The Core configuration could not be loaded: {_configuration_problem(error, env_file)}.",
            "Fix the reported problem in the Core configuration and re-run this check.",
        )

    diagnostics = [
        ("configuration", "process environment" if env_file is None else "environment file"),
        ("precedence", _precedence(env_file, process_environment_overrides)),
        ("inference_protection", "disabled" if inference.protection.mode == "disabled" else "enabled"),
        ("generation_header_count", str(len(inference.generation_headers))),
    ]
    headers = _effective_headers(inference.generation_headers, sdk_headers)
    encoding = _header_encoding(model)
    marker = _turn_marker(headers, encoding)
    if model is None:
        route, basis = Route.UNRESOLVED, RouteBasis.GENERATION_NOT_CONFIGURED
    else:
        diagnostics += [
            ("generation_provider", _provider_label(model)),
            ("endpoint_source", endpoint_source),
            ("proxy", proxy or "none"),
            ("sdk_header_count", str(len(sdk_headers))),
        ]
        refusal = _refused_provider(model, inference)
        if refusal is not None:
            return input_error(
                f"{refusal} Background generation fails before any request is sent.",
                "Choose a supported provider for this endpoint configuration, or remove the base URL, headers or "
                "protection setting it cannot use, and re-run this check.",
                marker,
            )
        if unusable is not None:
            return input_error(
                f"{unusable}. Background generation fails before any request is sent.",
                "Correct or unset that variable in the environment Core runs with and re-run this check.",
                marker,
            )
        if marker is TurnMarker.UNSENDABLE:
            return input_error(
                "Core's HTTP client refuses to send the configured X-PowerContext-Turn value "
                f"({_unsendable_values(encoding)}), so background generation requests fail before they leave Core.",
                "Set X-PowerContext-Turn to exactly internal in the background generation headers.",
                marker,
            )
        if not all(_HEADER_NAME.fullmatch(name) and _sendable(value, encoding) for name, value in headers.items()):
            sources = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS"
            if sdk_headers:
                sources += f" and {sdk_header_source}"
            return input_error(
                "Core's HTTP client refuses to send a configured background generation header value "
                f"({_unsendable_values(encoding)}) or an invalid header name, so background generation requests "
                "fail before they leave Core.",
                f"Correct the headers in {sources} and re-run this check.",
                marker,
            )
        exact_route = _route(endpoint, proxy, gateway, None, None)[0]
        if verified_route is VerifiedRoute.DIRECT and exact_route is Route.GATEWAY:
            return input_error(
                "--verified-route direct contradicts the configuration: the background generation endpoint equals "
                "the supplied Gateway endpoint and no proxy applies.",
                "Recheck the Gateway endpoint and the background generation endpoint, then re-run without "
                "--verified-route direct.",
                marker,
            )
        provider = _provider(model)
        request_path = None if provider is None else _REQUEST_PATHS.get(provider)
        route, basis = _route(endpoint, proxy, gateway, verified_route, request_path)
    finding, reason, next_step = _assess(route, basis, marker, capture)
    return CaptureFeedbackReport(
        finding,
        reason,
        next_step,
        route=route,
        route_basis=basis,
        turn_marker=marker,
        capture=capture,
        diagnostics=tuple(diagnostics),
    )


__all__ = [
    "EXIT_CODES",
    "CaptureFeedbackReport",
    "Finding",
    "GatewayCapture",
    "VerifiedRoute",
    "check_capture_feedback",
    "render_debug",
    "render_json",
    "render_text",
]
