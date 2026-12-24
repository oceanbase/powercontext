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

"""Addresses of Core, its MCP endpoint, and the Gateway, as ``pc`` reports and hands them to agents.

Core's address comes from its service registration because PowerContext Desktop can change the port. The Gateway's
address comes from ``PC_GATEWAY_LISTEN`` in ``gateway.env``. Each falls back to the components' own loopback default.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from powercontext.env_file import EnvironmentFileError, read_environment_file
from powercontext.transport import is_loopback_host

DEFAULT_CORE_ENDPOINT = "http://127.0.0.1:8000"
# Matches the Gateway's own default when PC_GATEWAY_LISTEN is unset.
DEFAULT_GATEWAY_LISTEN = "127.0.0.1:8787"
GATEWAY_LISTEN_ENV = "PC_GATEWAY_LISTEN"
GATEWAY_CORE_BASE_ENV = "PC_GATEWAY_CORE_BASE"
MCP_PATH = "/mcp/"
GATEWAY_MODEL_PATH = "/gateway/v1"
_DEFAULT_PORTS = {"http": 80, "https": 443}


class EndpointSource(StrEnum):
    REGISTRATION = "registration"
    GATEWAY_ENV = "gateway.env"
    DEFAULT = "default"


@dataclass(frozen=True)
class Endpoint:
    url: str
    source: EndpointSource


def core_endpoint(registered: str | None) -> Endpoint:
    """Prefer the registered Core endpoint over the loopback default."""

    if registered:
        return Endpoint(registered.rstrip("/"), EndpointSource.REGISTRATION)
    return Endpoint(DEFAULT_CORE_ENDPOINT, EndpointSource.DEFAULT)


def gateway_endpoint(gateway_env: Mapping[str, str]) -> Endpoint:
    """Return the Gateway endpoint from ``PC_GATEWAY_LISTEN``, or the default when unset or unusable."""

    listen = gateway_env.get(GATEWAY_LISTEN_ENV)
    if listen is not None:
        url = listen_url(listen)
        if url is not None:
            return Endpoint(url, EndpointSource.GATEWAY_ENV)
    default = listen_url(DEFAULT_GATEWAY_LISTEN)
    if default is None:  # pragma: no cover - the default is a valid literal
        raise AssertionError(DEFAULT_GATEWAY_LISTEN)
    return Endpoint(default, EndpointSource.DEFAULT)


def listen_url(listen: str) -> str | None:
    """Turn a Gateway ``IP:port`` listen address into a URL a local client can connect to.

    >>> listen_url("0.0.0.0:9000")
    'http://127.0.0.1:9000'
    >>> listen_url("[::1]:8787")
    'http://[::1]:8787'
    >>> listen_url("localhost:8787") is None
    True
    >>> listen_url("127.0.0.1:8787?") is None
    True
    """

    listen = listen.strip()
    try:
        parsed = urlsplit(f"//{listen}")
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    # The Gateway parses the value as a socket address, so even an empty query or fragment makes it refuse to start.
    if not host or port is None or parsed.username is not None or parsed.path or "?" in listen or "#" in listen:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if address.is_unspecified:
        address = ipaddress.ip_address("::1" if address.version == 6 else "127.0.0.1")
    rendered = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{rendered}:{port}"


def mcp_url(core: str) -> str:
    """Return the streamable-HTTP MCP endpoint that Core serves."""

    return f"{core.rstrip('/')}{MCP_PATH}"


def gateway_model_url(gateway: str) -> str:
    """Return the OpenAI-compatible base URL that agents use for model traffic."""

    return f"{gateway.rstrip('/')}{GATEWAY_MODEL_PATH}"


def display_url(url: str) -> str | None:
    """Reduce a configured URL to scheme, host and port so credentials or tokens in it are never shown.

    >>> display_url("http://user:secret@127.0.0.1:8000/base?token=x")
    'http://127.0.0.1:8000'
    """

    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not host:
        return None
    rendered = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{rendered}" + (f":{port}" if port is not None else "")


def same_origin(first: str, second: str) -> bool:
    """Whether two URLs reach the same listener, treating every loopback host name as one host.

    >>> same_origin("http://localhost:8000", "http://127.0.0.1:8000/")
    True
    >>> same_origin("http://[::1]:8000", "http://127.0.0.1:8001")
    False
    """

    origin = _origin(first)
    return origin is not None and origin == _origin(second)


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in _DEFAULT_PORTS or not host:
        return None
    return (
        parsed.scheme,
        "loopback" if is_loopback_host(host) else host.lower(),
        port if port is not None else _DEFAULT_PORTS[parsed.scheme],
    )


def read_gateway_env(path: Path) -> dict[str, str]:
    """Read ``gateway.env``; a missing file means the Gateway has not been configured."""

    try:
        return read_environment_file(path)
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise EnvironmentFileError(f"cannot read {path}: {error.strerror or 'unreadable'}") from error  # noqa: TRY003


__all__ = [
    "DEFAULT_CORE_ENDPOINT",
    "DEFAULT_GATEWAY_LISTEN",
    "GATEWAY_CORE_BASE_ENV",
    "GATEWAY_LISTEN_ENV",
    "Endpoint",
    "EndpointSource",
    "core_endpoint",
    "display_url",
    "gateway_endpoint",
    "gateway_model_url",
    "listen_url",
    "mcp_url",
    "read_gateway_env",
    "same_origin",
]
