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

"""Shared network transport safety policy for PowerContext surfaces.

Every surface that opens or configures an HTTP connection to a Server -- the
Python Client, the CLI, and the Agent integrations -- follows the same rule:
plaintext HTTP is accepted on loopback by default. A Client may explicitly opt
into plaintext on another address; this does not disable HTTPS certificate
verification. An unauthenticated Server must not bind to a routable address
without its separate explicit opt-in.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from pydantic_core import SchemaValidator, ValidationError, core_schema

# HttpUrl's string schema, without building the model and JSON-schema stack at Ops startup.
_HTTP_URL = SchemaValidator(core_schema.url_schema(max_length=2083, allowed_schemes=["http", "https"]))


def normalize_client_url(value: object) -> str:
    """Validate an HTTP(S) endpoint without deciding whether plaintext is allowed."""

    # Settings such as Bub's base_url can already be parsed. Keep Pydantic's
    # model layer off the ordinary string-only discovery path.
    if not isinstance(value, str):
        from pydantic import AnyUrl

        if isinstance(value, AnyUrl):
            value = str(value)
    try:
        normalized = str(_HTTP_URL.validate_python(value)).rstrip("/")
    except ValidationError as error:
        raise ValueError("PowerContext Server URL must be a valid HTTP or HTTPS URL") from error  # noqa: TRY003
    parsed = urlsplit(normalized)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("PowerContext Server URL must not contain credentials")  # noqa: TRY003
    if parsed.query or parsed.fragment:
        raise ValueError("PowerContext Server URL must not contain a query or fragment")  # noqa: TRY003
    return normalized


#: Named hosts for which unencrypted HTTP is always considered safe. IP literals
#: are additionally accepted whenever they fall inside a loopback range -- for
#: IPv4 that is the whole ``127.0.0.0/8`` block, not just ``127.0.0.1``.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def is_loopback_host(host: str | None) -> bool:
    """Return whether ``host`` names a loopback interface.

    Accepts bare hostnames (``localhost``), IPv4 literals anywhere in the
    ``127.0.0.0/8`` block (``127.0.0.1``, ``127.0.0.2``, ...), and IPv6 loopback
    literals with or without brackets (``::1`` / ``[::1]``). IPv4-mapped IPv6
    literals such as ``::ffff:127.0.0.1`` are not loopback, as in the JavaScript
    and Desktop transports, whatever the Python version's ``is_loopback`` says.
    """

    if not host:
        return False
    normalized = host.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return address.is_loopback and getattr(address, "ipv4_mapped", None) is None


def is_plaintext_non_loopback(url: str) -> bool:
    """Return whether ``url`` sends plaintext HTTP to a non-loopback host."""

    parsed = urlsplit(url)
    return parsed.scheme == "http" and not is_loopback_host(parsed.hostname)


def canonical_loopback_endpoint(url: str) -> str | None:
    """Return a comparison key for a loopback HTTP(S) service endpoint."""

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not is_loopback_host(parsed.hostname):
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    path = parsed.path.rstrip("/")
    return f"{scheme}://loopback:{port}{path}"


__all__ = [
    "LOOPBACK_HOSTS",
    "canonical_loopback_endpoint",
    "is_loopback_host",
    "is_plaintext_non_loopback",
    "normalize_client_url",
]
