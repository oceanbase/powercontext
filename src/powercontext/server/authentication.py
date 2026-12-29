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
import json
import os
import stat
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from secrets import compare_digest
from typing import Protocol

from powercontext.builtin.authz import GroupRef, PrincipalRef
from powercontext.server.organization.accounts import (
    AccountBearerStore,
    OrganizationAccount,
    OrganizationDirectoryUnavailableError,
)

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

    @property
    def bearer_digest(self) -> str:
        return sha256(self._token).hexdigest()

    def uses_bearer_digest(self, token_digest: str) -> bool:
        return compare_digest(self.bearer_digest, token_digest)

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


@dataclass(frozen=True, slots=True)
class _BearerIdentities:
    profiles: tuple[tuple[PrincipalRef, object], ...]
    by_digest: dict[str, AuthenticationResult | None]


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
        self._lock = threading.Lock()
        self._version: tuple[int, ...] | None = None
        self._cached = _BearerIdentities((), {})
        self._identities()

    def _file_version(self) -> tuple[int, ...]:
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Identity configuration must be a regular protected file")  # noqa: TRY003
        if os.name == "posix" and info.st_mode & 0o077:
            raise ValueError("Identity configuration must have mode 600")  # noqa: TRY003
        return info.st_mtime_ns, info.st_ino, info.st_size, info.st_dev, info.st_ctime_ns

    def _identities(self, *, refresh: bool = False) -> _BearerIdentities:
        # Serialize rotations, including concurrent readiness probes. Never serve a stale table on read failure.
        with self._lock:
            version = self._file_version()
            if refresh or version != self._version:
                self._version = None
                table = self._load_identities()
                if version != self._file_version():
                    raise ValueError("Identity configuration changed during reload")  # noqa: TRY003
                self._cached = table
                self._version = version
            return self._cached

    def _load_identities(self) -> _BearerIdentities:
        identities = json.loads(self.path.read_text(encoding="utf-8"))["identities"]
        if not isinstance(identities, list) or not identities or len(identities) > 1000:
            raise ValueError("Invalid identity configuration")  # noqa: TRY003
        keys = set()
        profiles = []
        table: dict[str, AuthenticationResult | None] = {}
        for value in identities:
            subject = PrincipalRef(**value["subject"])
            digest = value["token_digest"]
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("Identity token digests must be SHA-256")  # noqa: TRY003
            credential_id = value["credential_id"]
            if credential_id in keys or digest in table:
                raise ValueError("Identity credentials must be distinct")  # noqa: TRY003
            keys.add(credential_id)
            # Directory metadata is validated only when an organization needs it.
            profiles.append((subject, value.get("verified_email", "")))
            # Credential metadata was historically validated only for the matched token.
            if credential_id is not None and not isinstance(credential_id, str):
                table[digest] = None
                continue
            try:
                table[digest] = AuthenticationResult(subject=subject, credential_id=credential_id)
            except ValueError:
                table[digest] = None
        return _BearerIdentities(tuple(profiles), table)

    def principals(self) -> tuple[PrincipalRef, ...]:
        return tuple(subject for subject, _ in self._identities().profiles)

    def uses_bearer_digest(self, token_digest: str) -> bool:
        try:
            return token_digest in self._identities().by_digest
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise OrganizationDirectoryUnavailableError from error

    async def account(self, principal: PrincipalRef, /) -> OrganizationAccount | None:
        if principal.type != "user":
            return None
        return self._accounts().get(principal.id)

    async def find_account(self, email: str, /) -> OrganizationAccount | None:
        return next((account for account in self._accounts().values() if account.verified_email == email), None)

    async def account_snapshot(self, /) -> Mapping[str, OrganizationAccount]:
        return self._accounts()

    def _accounts(self) -> dict[str, OrganizationAccount]:
        try:
            identities = self._identities()
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise OrganizationDirectoryUnavailableError from error
        accounts: dict[str, OrganizationAccount] = {}
        email_owners: dict[str, str] = {}
        for principal, email in identities.profiles:
            if principal.type != "user":
                continue
            if not isinstance(email, str):
                raise OrganizationDirectoryUnavailableError
            email = email.strip().casefold()
            profile = OrganizationAccount(principal, email, name=principal.description or principal.id)
            if not email:
                accounts.setdefault(principal.id, profile)
                continue
            owner = email_owners.setdefault(email, principal.id)
            previous = accounts.get(principal.id)
            if owner != principal.id or (previous is not None and previous.verified_email not in {"", email}):
                raise OrganizationDirectoryUnavailableError
            accounts[principal.id] = profile
        return accounts

    async def authenticate(self, request: AuthenticationRequest, /) -> AuthenticationResult:
        digest = bearer_token_digest(request.headers)
        if digest is None:
            raise AuthenticationRejectedError
        try:
            identities = await asyncio.to_thread(self._identities)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise AuthenticationUnavailableError from error
        try:
            matched = identities.by_digest[digest]
        except KeyError:
            raise AuthenticationRejectedError from None
        if matched is None:
            raise AuthenticationUnavailableError
        return matched

    async def readiness(self) -> ProviderReadiness:
        # A timed-out waiter cannot stop a filesystem read already running in a thread.
        if self._readiness_read is None or self._readiness_read.done():
            self._readiness_read = asyncio.get_running_loop().run_in_executor(None, self._check_identity_file)
        return await asyncio.shield(self._readiness_read)

    def _check_identity_file(self) -> ProviderReadiness:
        try:
            self._identities(refresh=True)
        except (OSError, ValueError, KeyError, TypeError):
            return ProviderReadiness(ready=False, reason="identity_configuration_unavailable")
        return ProviderReadiness(ready=True)


def bearer_token_digest(headers: Mapping[str, str]) -> str | None:
    """Return the digest of the Bearer credential carried by an HTTP request."""
    scheme, separator, credential = headers.get("authorization", "").partition(" ")
    if not separator or scheme.casefold() != "bearer" or not credential:
        return None
    return sha256(credential.encode()).hexdigest()


class OrganizationBearerAuthenticationProvider:
    """Authenticate shared-database accounts through the existing Bearer boundary."""

    def __init__(self, accounts: Callable[[], AccountBearerStore | None], fallback: AuthenticationProvider) -> None:
        self._accounts = accounts
        self._fallback = fallback

    async def authenticate(self, request: AuthenticationRequest, /) -> AuthenticationResult:
        try:
            return await self._fallback.authenticate(request)
        except AuthenticationRejectedError:
            accounts = self._accounts()
            digest = bearer_token_digest(request.headers)
            if accounts is None or digest is None:
                raise
            account_id = await accounts.account_id_for_token(digest)
            if account_id is None:
                raise
        return AuthenticationResult(PrincipalRef(type="user", id=account_id), credential_id=account_id)

    async def readiness(self) -> ProviderReadiness:
        return await self._fallback.readiness()
