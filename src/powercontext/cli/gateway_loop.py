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

"""Offline inspection of the Topic Memory generation route through a standalone Gateway."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
from pydantic import AnyHttpUrl, ValidationError

if TYPE_CHECKING:
    from powercontext.builtin.runtime.config import InferenceConfig

_TURN = "x-powercontext-turn"
_OPENAI = {"openai", "openai-chat", "openai-responses"}


@dataclass(frozen=True)
class _Report:
    finding: Literal["capture path ruled out", "potential feedback loop", "input error", "insufficient information"]
    reason: str
    next_step: str


_CAPTURE_OFF = _Report(
    "capture path ruled out",
    "Capture is explicitly off on the supplied Gateway.",
    "Recheck this background route if Gateway capture changes.",
)


def _turn_marker(inference: InferenceConfig) -> Literal["absent", "internal", "invalid"]:
    """Inspect only the turn marker in the OpenAI client's static headers."""
    # The SDK overlays Core's explicit headers on OPENAI_CUSTOM_HEADERS, then
    # merges names case-insensitively before sending the request.
    markers: dict[str, str] = {}
    for line in os.environ.get("OPENAI_CUSTOM_HEADERS", "").split("\n"):
        name, separator, value = line.partition(":")
        if separator and name.strip().lower() == _TURN:
            markers[name.strip()] = value.strip()
    for name, secret in inference.generation_headers.items():
        if name.lower() == _TURN:
            markers[name] = secret.get_secret_value()
    if not markers:
        return "absent"
    value = next(reversed(markers.values()))
    return "internal" if value.isascii() and value.lower() == "internal" else "invalid"


def _proxy_report(background: AnyHttpUrl, capture: str | None) -> _Report | None:
    """Resolve HTTPX2's first matching proxy or bypass without opening a client."""
    import httpx2
    from httpx2._utils import URLPattern, get_environment_proxies

    try:
        target = httpx2.URL(str(background))
        # Use the SDK's own pattern priority and port matching, including NO_PROXY.
        routes = {
            URLPattern(pattern): httpx2.Proxy(proxy) if proxy is not None else None
            for pattern, proxy in get_environment_proxies().items()
        }
    except (httpx2.InvalidURL, ValueError):
        return _Report(
            "input error",
            "The background generation client cannot parse the proxy settings.",
            "Check proxy URLs and NO_PROXY entries in the Topic Memory worker environment.",
        )
    selected = next((routes[rule] for rule in sorted(routes) if rule.matches(target)), None)
    if selected is None:
        return None
    if capture == "off":
        return _CAPTURE_OFF
    return _Report(
        "insufficient information",
        "The background generation client selects a proxy even though the model base URLs match.",
        "Verify NO_PROXY for the background host and port or check whether the proxy forwards requests "
        "to this Gateway and preserves the turn marker.",
    )


def _gateway_report(inference: InferenceConfig, background: AnyHttpUrl, capture: str | None) -> _Report:
    # Core's protected client supplies its own transport, disabling environment proxy routing.
    if inference.protection.mode == "disabled":
        proxy_report = _proxy_report(background, capture)
        if proxy_report is not None:
            return proxy_report

    marker = _turn_marker(inference)
    if marker == "invalid":
        return _Report(
            "input error",
            "The Gateway rejects this background request's invalid turn marker with HTTP 400.",
            "For background generation only, use a single X-PowerContext-Turn value of internal.",
        )
    if marker == "internal":
        return _Report(
            "capture path ruled out",
            "The internal marker excludes this background request from Gateway capture.",
            "Recheck this background route if its headers or routing change.",
        )
    if capture == "off":
        return _CAPTURE_OFF
    if capture != "on":
        return _Report(
            "insufficient information",
            "The Gateway capture setting for this background route is unknown.",
            "Verify PC_GATEWAY_SEDIMENT on this Gateway and supply --capture on or --capture off.",
        )
    return _Report(
        "potential feedback loop",
        "Background Topic Memory generation targets a capture-enabled Gateway without a turn marker. "
        "This does not prove a loop occurred.",
        "Verify whether capture writes back to the originating Scope. "
        "Check X-PowerContext-Turn for a single internal value on background generation only.",
    )


def _endpoint(url: AnyHttpUrl) -> tuple[str, str | None, int | None, str, str | None]:
    # User information and fragments do not select the HTTP destination. Keep the path and query significant.
    return url.scheme, url.host, url.port, (url.path or "").rstrip("/"), url.query


def _inspect(
    inference: InferenceConfig, gateway: AnyHttpUrl | None, capture: str | None, *, verified_direct: bool
) -> _Report:
    if not inference.generation_model:
        return _Report(
            "insufficient information",
            "Core has no background generation model configured.",
            "Verify the generation model in the Core configuration used by Topic Memory workers.",
        )
    provider = inference.generation_model.partition(":")[0]
    background = inference.generation_base_url
    if background is None and provider in _OPENAI and "OPENAI_BASE_URL" in os.environ:
        background = AnyHttpUrl(os.environ["OPENAI_BASE_URL"])
    if background is None:
        return _Report(
            "insufficient information",
            "The background generation endpoint is unknown.",
            "Verify the effective generation base URL in the Topic Memory worker environment.",
        )
    if gateway is None:
        return _Report(
            "insufficient information",
            "No Gateway model endpoint was supplied for comparison.",
            "Verify the Gateway model base URL for this background route and pass it with --gateway-base-url.",
        )
    if _endpoint(background) != _endpoint(gateway):
        if verified_direct:
            return _Report(
                "capture path ruled out",
                "The operator verified that this background route bypasses the supplied Gateway.",
                "Recheck this background route if its destination or proxy changes.",
            )
        # Capture being off excludes this Gateway even if a proxy forwards the request.
        if capture == "off":
            return _CAPTURE_OFF
        return _Report(
            "insufficient information",
            "Different model base URLs do not establish whether a proxy forwards background requests to this Gateway.",
            "Verify the proxy destination. Use --verified-direct only after confirming this route bypasses the Gateway.",
        )
    if verified_direct:
        return _Report(
            "input error",
            "The background model base URL matches the supplied Gateway, contradicting --verified-direct.",
            "Verify the background destination and the Gateway model base URL before repeating the check.",
        )
    if provider not in _OPENAI:
        return _Report(
            "insufficient information",
            "The generation provider does not identify a Gateway Chat Completions or Responses route.",
            "Verify the model protocol and destination used by background generation.",
        )
    return _gateway_report(inference, background, capture)


def _check(
    env_file: Path,
    gateway_base_url: str | None,
    capture: str | None,
    *,
    verified_direct: bool,
    process_env_overrides: bool,
) -> _Report:
    from powercontext.server.configuration import ServerConfigurationError, server_settings_context

    if capture not in {None, "on", "off", "unknown"}:
        return _Report(
            "input error",
            "The supplied Gateway capture setting is invalid.",
            "Verify PC_GATEWAY_SEDIMENT for this background route and supply --capture on, off or unknown.",
        )
    try:
        gateway = AnyHttpUrl(gateway_base_url) if gateway_base_url is not None else None
    except ValidationError:
        return _Report(
            "input error",
            "The supplied Gateway model base URL is invalid.",
            "Supply the HTTP or HTTPS model base URL used by the background route.",
        )
    try:
        with server_settings_context(
            env_file=env_file, process_environment_overrides=process_env_overrides
        ) as settings:
            return _inspect(settings.inference, gateway, capture, verified_direct=verified_direct)
    except (ServerConfigurationError, OSError, RuntimeError, ValidationError):
        # Path expansion can also raise RuntimeError. Never echo configuration exceptions or private paths.
        return _Report(
            "input error",
            "Core could not load a valid background generation configuration.",
            "Check the selected environment file, Core settings, generation base URL and static headers.",
        )


def check_gateway_loop(
    env_file: Annotated[Path, typer.Option(help="Core environment file to inspect.")],
    gateway_base_url: Annotated[
        str | None, typer.Option(help="Gateway model base URL, including its API prefix.")
    ] = None,
    capture: Annotated[str | None, typer.Option(help="Effective Gateway capture setting (on, off or unknown).")] = None,
    verified_direct: Annotated[
        bool,
        typer.Option(
            "--verified-direct", help="Confirm you independently verified that generation bypasses this Gateway."
        ),
    ] = False,
    process_env_overrides: Annotated[
        bool, typer.Option("--process-env-overrides", help="Prioritize process variables as in server run.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Write the report as JSON.")] = False,
    debug: Annotated[
        bool, typer.Option("--debug", help="Show the loading mode on stderr without input values.")
    ] = False,
) -> None:
    """Check one background Topic Memory route for potential Gateway capture feedback, offline."""
    if debug:
        mode = "process overrides file" if process_env_overrides else "file authoritative"
        typer.echo(f"Offline Topic Memory route check (Core settings, {mode})", err=True)
    report = _check(
        env_file,
        gateway_base_url,
        capture,
        verified_direct=verified_direct,
        process_env_overrides=process_env_overrides,
    )
    if json_output:
        typer.echo(json.dumps(asdict(report)))
    else:
        typer.echo(f"Finding    {report.finding}\nReason     {report.reason}\nNext step  {report.next_step}")
    codes = {"capture path ruled out": 0, "potential feedback loop": 1, "input error": 2, "insufficient information": 3}
    raise typer.Exit(codes[report.finding])
