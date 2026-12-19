# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Authentication Provider SPI kept outside Runtime domain models."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from secrets import compare_digest
from typing import Protocol

from powercontext.builtin.authz import GroupRef, PrincipalRef

_MAX_AUTHENTICATED_GROUPS = 100


@dataclass(frozen=True, slots=True)
class AuthenticationRequest:
    """Transport credential carrier supplied only to an Authentication Provider."""

    transport: str
    headers: Mapping[str, str]
    client_host: str | None


@dataclass(frozen=True, slots=True)
class AuthenticationResult:
    """Immutable trusted identity facts for one request."""

    subject: PrincipalRef
    actor: PrincipalRef | None = None
    subject_groups: tuple[GroupRef, ...] = ()
    credential_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.subject, PrincipalRef) or (
            self.actor is not None and not isinstance(self.actor, PrincipalRef)
        ):
            raise ValueError("Authentication Provider returned an invalid Principal")  # noqa: TRY003
        if not isinstance(self.subject_groups, tuple) or len(self.subject_groups) > _MAX_AUTHENTICATED_GROUPS:
            raise ValueError("Authentication Provider returned invalid groups")  # noqa: TRY003
        group_ids = [group.id for group in self.subject_groups if isinstance(group, GroupRef)]
        if (
            len(group_ids) != len(self.subject_groups)
            or len(group_ids) != len(set(group_ids))
            or self.subject.id in group_ids
            or (self.actor is not None and self.actor.id in group_ids)
        ):
            raise ValueError("Authentication Provider returned invalid groups")  # noqa: TRY003
        if self.credential_id is not None and (
            not self.credential_id.strip()
            or self.credential_id != self.credential_id.strip()
            or len(self.credential_id) > 255
        ):
            raise ValueError("Authentication Provider returned an invalid credential ID")  # noqa: TRY003


@dataclass(frozen=True, slots=True)
class ProviderReadiness:
    """Low-sensitivity readiness result for a required authentication dependency."""

    ready: bool
    reason: str | None = None


class AuthenticationRejectedError(PermissionError):
    """The request did not carry a valid credential."""


class AuthenticationUnavailableError(RuntimeError):
    """The configured Authentication Provider cannot currently decide."""


class AuthenticationProvider(Protocol):
    """Authenticate transport credentials into canonical deployment identities."""

    async def authenticate(self, request: AuthenticationRequest, /) -> AuthenticationResult: ...

    async def readiness(self) -> ProviderReadiness: ...


class StaticBearerAuthenticationProvider:
    """Map one constant-time validated bearer token to one fixed service Principal."""

    def __init__(self, token: str, principal: PrincipalRef) -> None:
        if not token:
            raise ValueError("Bearer token must not be empty")  # noqa: TRY003
        self._token = token.encode()
        self._principal = principal

    async def authenticate(self, request: AuthenticationRequest, /) -> AuthenticationResult:
        authorization = request.headers.get("authorization")
        if authorization is None:
            raise AuthenticationRejectedError
        scheme, separator, credential = authorization.partition(" ")
        if (
            not separator
            or scheme.casefold() != "bearer"
            or not credential
            or not compare_digest(credential.encode(), self._token)
        ):
            raise AuthenticationRejectedError
        return AuthenticationResult(subject=self._principal, credential_id="static-bearer")

    async def readiness(self) -> ProviderReadiness:
        return ProviderReadiness(ready=True)


__all__ = (
    "AuthenticationProvider",
    "AuthenticationRejectedError",
    "AuthenticationRequest",
    "AuthenticationResult",
    "AuthenticationUnavailableError",
    "ProviderReadiness",
    "StaticBearerAuthenticationProvider",
)


_IdentityRows = tuple[tuple[str, PrincipalRef, str], ...]


class MultiBearerAuthenticationProvider:
    """Reload a protected static identity map; no identity receives an implicit role.

    The JSON file contains ``identities`` with ``credential_id``, ``token_digest``
    (SHA-256), and ``subject`` (a Principal object). Rotation takes effect on the
    next request, including every management-channel heartbeat.
    """

    def __init__(self, path) -> None:
        from pathlib import Path

        self.path = Path(path)
        self._readiness_read: asyncio.Future[ProviderReadiness] | None = None
        self._validated: tuple[bytes, _IdentityRows] | None = None
        self._identities()

    def _identities(self) -> _IdentityRows:
        import json
        import os

        if self.path.is_symlink() or not self.path.is_file():
            raise ValueError("Identity configuration must be a regular protected file")  # noqa: TRY003
        if os.name == "posix" and self.path.stat().st_mode & 0o077:
            raise ValueError("Identity configuration must have mode 600")  # noqa: TRY003
        # Rotation must be visible on the next request. Always read the file
        # and check permissions, even when its size and mtime have not changed.
        text = self.path.read_text(encoding="utf-8")
        fingerprint = sha256(text.encode("utf-8")).digest()
        prior = self._validated
        if prior is not None and prior[0] == fingerprint:
            return prior[1]
        identities = json.loads(text)["identities"]
        if not isinstance(identities, list) or not identities or len(identities) > 1000:
            raise ValueError("Invalid identity configuration")  # noqa: TRY003
        keys = set()
        digests = set()
        rows = []
        for value in identities:
            subject = PrincipalRef(**value["subject"])
            digest = value["token_digest"]
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("Identity token digests must be SHA-256")  # noqa: TRY003
            if value["credential_id"] in keys or digest in digests:
                raise ValueError("Identity credentials must be distinct")  # noqa: TRY003
            keys.add(value["credential_id"])
            digests.add(digest)
            rows.append((digest, subject, value["credential_id"]))
        # Readiness can run on a separate thread. Publish only a complete
        # configuration, and use this read's snapshot for the current request.
        snapshot = tuple(rows)
        self._validated = (fingerprint, snapshot)
        return snapshot

    def principals(self) -> tuple[PrincipalRef, ...]:
        return tuple(subject for _, subject, _ in self._identities())

    async def authenticate(self, request: AuthenticationRequest, /) -> AuthenticationResult:
        authorization = request.headers.get("authorization", "")
        scheme, separator, credential = authorization.partition(" ")
        if not separator or scheme.casefold() != "bearer" or not credential:
            raise AuthenticationRejectedError
        try:
            identities = self._identities()
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise AuthenticationUnavailableError from error
        digest = sha256(credential.encode()).hexdigest()
        matched = None
        for expected, subject, credential_id in identities:
            if compare_digest(digest, expected):
                matched = AuthenticationResult(subject=subject, credential_id=credential_id)
        if matched is None:
            raise AuthenticationRejectedError
        return matched

    async def readiness(self) -> ProviderReadiness:
        # A timed-out waiter cannot stop a filesystem read already running in a thread.
        if self._readiness_read is None or self._readiness_read.done():
            self._readiness_read = asyncio.get_running_loop().run_in_executor(None, self._check_identity_file)
        return await asyncio.shield(self._readiness_read)

    def _check_identity_file(self) -> ProviderReadiness:
        try:
            self._identities()
        except (OSError, ValueError, KeyError, TypeError):
            return ProviderReadiness(ready=False, reason="identity_configuration_unavailable")
        return ProviderReadiness(ready=True)
