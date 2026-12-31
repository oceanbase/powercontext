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

"""Offline check of whether a Gateway can capture Core's background generation requests."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlsplit

import httpx2
from httpx2._utils import URLPattern, get_environment_proxies
from pydantic import AnyHttpUrl, BaseModel, TypeAdapter, ValidationError
from sqlalchemy.exc import ArgumentError

from powercontext.builtin.inference.privacy import PrivacyPolicy
from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.server.configuration import (
    ServerConfigurationError,
    resolve_server_environment_file,
    server_settings_context,
)
from powercontext.server.settings import ServerSettings

CHECKED_ROUTE = "inference.generation"
TURN_HEADER = "x-powercontext-turn"
_HEADERS_SETTING = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS"
_EXIT_CODES = {"ruled_out": 0, "potential_feedback_loop": 1, "input_error": 2, "insufficient_information": 3}
_NO_ACTION = "No action is needed for this generation route."
_FIX_CORE = "Fix the Core configuration and run the check again."
# The request path and the SDK variable that supplies the base URL when Core sets none.
_ROUTES = {
    "openai": ("/responses", "OPENAI_BASE_URL"),
    "openai-chat": ("/chat/completions", "OPENAI_BASE_URL"),
    "openai-responses": ("/responses", "OPENAI_BASE_URL"),
    "azure": ("/chat/completions", "AZURE_OPENAI_ENDPOINT"),
    "azure-responses": ("/responses", "AZURE_OPENAI_ENDPOINT"),
    "anthropic": ("/v1/messages", "ANTHROPIC_BASE_URL"),
    "vllm": ("/chat/completions", "VLLM_BASE_URL"),
    "ollama": ("/chat/completions", "OLLAMA_BASE_URL"),
}
_CUSTOMIZABLE = frozenset({"openai", "openai-chat", "openai-responses", "anthropic"})
# These SDKs have no default endpoint, so Core cannot open the model without the variable.
_REQUIRED_BASE_URLS = frozenset({"vllm", "ollama"})

Status = Literal["ruled_out", "potential_feedback_loop", "input_error", "insufficient_information"]


@dataclass(frozen=True, slots=True)
class Finding:
    """One conclusion about the checked route, shared by text and JSON output."""

    status: Status
    reason: str
    next_step: str

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.status]

    def as_dict(self) -> dict[str, str]:
        return {"finding": self.status, "route": CHECKED_ROUTE, "reason": self.reason, "next_step": self.next_step}

    def as_text(self) -> str:
        return f"Finding: {self.status}\nRoute: {CHECKED_ROUTE}\nReason: {self.reason}\nNext step: {self.next_step}"


def check_gateway_capture(
    env_file: Path | None,
    *,
    gateway_url: str | None,
    capture: str | None,
    direct_route: bool,
) -> Finding:
    """Load Core settings as ``server run`` does and compare its generation route with one Gateway."""

    if capture not in (None, "on", "off"):
        return Finding(
            "input_error",
            "--gateway-capture must be on or off.",
            "Pass the Gateway's PC_GATEWAY_SEDIMENT setting as --gateway-capture on or off.",
        )
    gateway = None
    if gateway_url is not None:
        gateway = _endpoint(
            gateway_url,
            "--gateway-url",
            "Pass the Gateway model endpoint that clients use, such as http://127.0.0.1:8787/gateway/v1.",
        )
        if isinstance(gateway, Finding):
            return gateway
    try:
        path = resolve_server_environment_file(env_file, discover=True)
        with server_settings_context(env_file=path, process_environment_overrides=True) as settings:
            # The file's provider and proxy variables apply only inside this context.
            return _check_generation(settings.inference, gateway, capture, direct_route=direct_route)
    except ServerConfigurationError as error:
        return _configuration_error(error.cause)
    except (ArgumentError, OSError, RuntimeError) as error:
        # Path.expanduser() raises RuntimeError for an unknown home directory, and
        # the SQLite profile validator lets ArgumentError escape for an unparseable URL.
        return _configuration_error(error)


def _check_generation(  # noqa: C901 - one ordered decision over the route, the marker and capture
    inference: InferenceConfig, gateway: str | None, capture: str | None, *, direct_route: bool
) -> Finding:
    if inference.generation_model is None:
        return Finding(
            "ruled_out", "Core has no background generation model, so it sends no generation requests.", _NO_ACTION
        )
    provider, _, model = inference.generation_model.partition(":")
    custom_endpoint = inference.generation_base_url is not None or bool(inference.generation_headers)
    if inference.generation_model == "test" and not custom_endpoint:
        return Finding("ruled_out", "The local test model sends no generation requests.", _NO_ACTION)
    customizable = provider in _CUSTOMIZABLE
    protected = inference.protection.mode != "disabled"
    if not customizable and (custom_endpoint or protected):
        return Finding(
            "input_error",
            "inference.generation_model does not support these generation settings.",
            "Use an OpenAI or Anthropic model for a custom URL, headers or inference protection.",
        )
    if not provider or not model:
        return Finding("input_error", "Invalid inference.generation_model.", "Use a provider:model identifier.")
    try:
        sdk = _provider_sdk(provider)
    except (ValueError, ImportError):
        return Finding("input_error", "Unknown inference.generation_model provider.", "Use a supported provider.")

    path, setting = _ROUTES.get(provider, ("", ""))
    base_url: AnyHttpUrl | str | None = inference.generation_base_url
    if base_url is not None:
        setting = "inference.generation_base_url"
    elif setting:
        base_url = os.getenv(setting)
        if provider in _REQUIRED_BASE_URLS and not base_url:
            return Finding("input_error", f"{provider} models require {setting} in Core's environment.", _FIX_CORE)
    base = None if base_url is None else _endpoint(base_url, setting, _FIX_CORE)
    if isinstance(base, Finding):
        return base
    if base is not None and provider in {"azure", "azure-responses"}:
        base = _azure_base(base, provider, model)
    proxied = False if protected else _proxied(base)
    if isinstance(proxied, Finding):
        return proxied
    endpoint = None if base is None else base + path
    if inference.protection.mode == "enforcing" and _withheld(inference, model, endpoint):
        return Finding(
            "ruled_out",
            "Enforcing inference protection withholds generation because no unique target matches the model and URL.",
            "Check inference.protection.targets before enabling this route.",
        )
    matches_base = gateway is not None and gateway == base and not proxied
    if matches_base and provider == "anthropic":
        return Finding(
            "ruled_out",
            "The Gateway does not serve the Anthropic Messages API.",
            "Use a Chat Completions or Responses model to send generation through this Gateway.",
        )
    reaches_gateway = matches_base
    if gateway is not None and gateway.endswith(("/chat/completions", "/responses")):
        reaches_gateway = endpoint == gateway and not proxied
    marker_value, header_setting = _generation_marker(inference, sdk)
    marker = _turn_marker(marker_value)
    if reaches_gateway and direct_route:
        return Finding(
            "input_error",
            "--direct-route was given, but Core's generation endpoint is the Gateway endpoint.",
            "Recheck the generation route. If its requests reach this Gateway, run the check without --direct-route.",
        )
    if marker == "valid":
        return Finding(
            "ruled_out",
            "Background generation requests carry X-PowerContext-Turn: internal, which the Gateway never captures.",
            _NO_ACTION,
        )
    if marker == "invalid":
        rejection = (
            f"{header_setting} sets X-PowerContext-Turn to a value other than internal. "
            "The Gateway rejects this value with HTTP 400 invalid_turn_header."
        )
        fix = f"set X-PowerContext-Turn: internal in {_HEADERS_SETTING}."
        if not customizable:
            fix = f"use an openai-chat or openai-responses model and {fix}"
        if reaches_gateway:
            return Finding("input_error", rejection, f"For background generation, {fix}")
        advice = f"If generation reaches this Gateway, {fix}"
        if capture == "off":
            return Finding("ruled_out", f"Gateway capture is disabled. {rejection}", advice)
        if not direct_route:
            reason, step = _unknown_route(endpoint, gateway, proxied=proxied)
            return Finding("insufficient_information", f"{reason} {rejection}", f"{step} {advice}")
    if capture == "off":
        return Finding("ruled_out", "Gateway capture is disabled.", "Run the check again if capture is enabled.")
    if direct_route:
        return Finding(
            "ruled_out",
            "You verified that background generation requests reach the model provider without this Gateway.",
            "Run the check again if the generation route changes.",
        )

    reasons: list[str] = []
    steps: list[str] = []
    if not reaches_gateway:
        reason, step = _unknown_route(endpoint, gateway, proxied=proxied)
        reasons.append(reason)
        steps.append(step)
    if capture is None:
        reasons.append("The Gateway capture setting was not supplied.")
        steps.append("Check PC_GATEWAY_SEDIMENT on the Gateway and pass --gateway-capture on or off.")
    if reasons:
        return Finding("insufficient_information", " ".join(reasons), " ".join(steps))
    action = "route generation directly to the provider"
    if customizable:
        action = f"add X-PowerContext-Turn: internal to {_HEADERS_SETTING} alongside existing headers or {action}"
    return Finding(
        "potential_feedback_loop",
        "Core routes unmarked background generation through this Gateway with capture enabled. Writing those turns "
        "to a Scope that Core processes can trigger more generation. This check cannot establish that a loop occurs.",
        "Verify the Scope selected by X-PowerContext-Scope-ID or PC_GATEWAY_DEFAULT_SCOPE. If Core processes it, "
        f"{action}. Leave ordinary client requests unmarked.",
    )


def _unknown_route(endpoint: str | None, gateway: str | None, *, proxied: bool) -> tuple[str, str]:
    verify = (
        "Verify the Gateway base URL or full request URL and pass it as --gateway-url. "
        "Use --direct-route only after verifying that generation bypasses this Gateway."
    )
    if endpoint is None:
        return "Core uses the model provider's default endpoint for background generation.", verify
    if gateway is None:
        return "No Gateway endpoint was supplied.", verify
    if proxied:
        return (
            "Core uses an HTTP proxy whose forwarding rules are unknown.",
            "Check where the proxy forwards generation requests. Use --direct-route if they bypass this Gateway. "
            "Otherwise verify which Scope receives the captured turns.",
        )
    return (
        "The generation endpoint differs from the Gateway endpoint, but a different URL alone does not prove "
        "a direct route.",
        verify,
    )


def _endpoint(value: AnyHttpUrl | str, setting: str, next_step: str) -> str | Finding:
    try:
        url = TypeAdapter(AnyHttpUrl).validate_python(value, strict=True)
    except ValidationError:
        return Finding("input_error", f"{setting} is not an absolute HTTP or HTTPS URL.", next_step)
    if url.query is not None:
        return Finding(
            "input_error", f"{setting} has a query string, so the check cannot compare request URLs.", next_step
        )
    # Credentials travel as authorization and a fragment is never sent, so neither changes the destination.
    path = (url.path or "").removeprefix("/")
    return str(AnyHttpUrl.build(scheme=url.scheme, host=url.host or "", port=url.port, path=path)).removesuffix("/")


def _azure_base(base: str, provider: str, model: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/v1"):
        return base
    if (urlsplit(base).hostname or "").endswith(".models.ai.azure.com"):
        return f"{base}/v1"
    # Legacy Azure routes Chat Completions through a model deployment.
    if provider == "azure" and "/deployments" not in base:
        return f"{base}/openai/deployments/{model}"
    return f"{base}/openai"


def _provider_sdk(provider: str) -> str | None:
    if provider == "anthropic":
        return "ANTHROPIC"
    if provider in _ROUTES or provider in {"qwen", "kimi", "grok"}:
        return "OPENAI"
    if provider in {"claude-cli", "gemini-cli"}:
        return None
    from pydantic_ai.models import OpenAIChatCompatibleProvider, OpenAIResponsesCompatibleProvider
    from pydantic_ai.providers import infer_provider_class

    # Resolve the provider without constructing a client or loading its credentials.
    infer_provider_class(provider)
    if provider in (
        *get_args(OpenAIChatCompatibleProvider.__value__),
        *get_args(OpenAIResponsesCompatibleProvider.__value__),
    ):
        return "OPENAI"
    return None


def _withheld(inference: InferenceConfig, model: str, endpoint: str | None) -> bool:
    if endpoint is None:
        return not inference.protection.targets
    extra = inference.generation_model_settings.get("extra_body")
    if isinstance(extra, dict) and "model" in extra:
        model = extra["model"]
    body = json.dumps({"model": model}).encode()
    return PrivacyPolicy(inference.protection).select_target(body, endpoint) is None


def _proxied(url: str | None) -> bool | Finding:
    # An httpx2 client that reads the environment rejects every invalid proxy URL or NO_PROXY entry when created.
    mounts = []
    for key, proxy in get_environment_proxies().items():
        try:
            mounts.append((URLPattern(key), proxy is not None))
            if proxy is not None:
                httpx2.Proxy(proxy)
        except (httpx2.InvalidURL, ValueError):
            setting = "NO_PROXY" if proxy is None else f"{key.removesuffix('://').upper()}_PROXY"
            return Finding(
                "input_error",
                f"{setting} in Core's environment is not valid, so Core's model client cannot be created.",
                "Fix the proxy settings in Core's environment and run the check again.",
            )
    if url is None:
        return False
    target = httpx2.URL(url)
    mounts.sort(key=lambda mount: mount[0])
    return next((enabled for pattern, enabled in mounts if pattern.matches(target)), False)


def _generation_marker(inference: InferenceConfig, sdk: str | None) -> tuple[str | None, str]:
    # Merge as the SDKs do: explicit headers replace equal names in place, then the last name in any case wins.
    headers: dict[str, tuple[str, str]] = {}
    if sdk is not None:
        setting = f"{sdk}_CUSTOM_HEADERS"
        for line in os.getenv(setting, "").split("\n"):
            name, colon, value = line.partition(":")
            if colon:
                headers[name.strip()] = (value.strip(), setting)
    for name, secret in inference.generation_headers.items():
        headers[name] = (secret.get_secret_value(), _HEADERS_SETTING)
    return next(
        (marker for name, marker in reversed(headers.items()) if name.lower() == TURN_HEADER),
        (None, _HEADERS_SETTING),
    )


def _turn_marker(value: str | None) -> Literal["absent", "valid", "invalid"]:
    if value is None:
        return "absent"
    # Match the Gateway: "internal" under ASCII case folding only.
    return "valid" if value.isascii() and value.lower() == "internal" else "invalid"


def _configuration_error(cause: Exception) -> Finding:
    # Messages from the loader can carry paths or values; report only failing field locations.
    locations = (
        sorted({path for problem in cause.errors() if (path := _field_path(problem["loc"]))})
        if isinstance(cause, ValidationError)
        else []
    )
    if locations:
        reason = f"Core settings failed validation at {', '.join(locations)}."
    elif isinstance(cause, ValidationError):
        reason = "Core settings failed validation."
    else:
        reason = "Core could not read or parse its configuration."
    return Finding("input_error", reason, _FIX_CORE)


def _field_path(location: tuple[int | str, ...]) -> str:
    # Stop at the first part that is not a settings field: dictionary keys, such as header names, are user data.
    names: list[str] = []
    model: type[BaseModel] | None = ServerSettings
    for part in location:
        if model is None or not isinstance(part, str) or (field := model.model_fields.get(part)) is None:
            break
        names.append(part)
        annotation = field.annotation
        model = annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None
    return ".".join(names)


__all__ = ["CHECKED_ROUTE", "Finding", "check_gateway_capture"]
