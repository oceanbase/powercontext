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


"""Account directory and stored credentials for organization onboarding."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import uuid4

from sqlalchemy import insert, or_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.models import PrincipalRef
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.server.organization.storage import ACCOUNTS


@dataclass(frozen=True, slots=True)
class OrganizationAccount:
    """Account metadata resolved by a trusted identity directory."""

    principal: PrincipalRef
    verified_email: str = ""
    name: str = ""
    avatar_url: str = ""
    invited_email: str = ""


class OrganizationDirectoryUnavailableError(RuntimeError):
    """Account ownership metadata cannot be read or is ambiguous."""

    status = 503
    code = "organization_identity_unavailable"
    message = "The account directory is unavailable."

    def __init__(self) -> None:
        super().__init__(self.message)


@runtime_checkable
class OrganizationAccountDirectory(Protocol):
    """Resolve authenticated users and their verified email addresses."""

    async def account(self, principal: PrincipalRef, /) -> OrganizationAccount | None: ...

    async def find_account(self, email: str, /) -> OrganizationAccount | None: ...


@runtime_checkable
class OrganizationAccountSnapshot(Protocol):
    async def account_snapshot(self, /) -> Mapping[str, OrganizationAccount]: ...


class AccountBearerStore(Protocol):
    async def account_id_for_token(self, digest: str, /) -> str | None: ...


class RelationalOrganizationAccounts:
    def __init__(self, database: AsyncDatabase, fallback: OrganizationAccountDirectory | None = None) -> None:
        self.database = database
        self.fallback = fallback

    @staticmethod
    def _profile(row: RowMapping) -> OrganizationAccount:
        return OrganizationAccount(
            PrincipalRef(type="user", id=row["account_id"]), name=row["name"], invited_email=row["invited_email"]
        )

    async def account(self, principal: PrincipalRef, /) -> OrganizationAccount | None:
        if principal.type != "user":
            return None
        async with self.database.transaction() as connection:
            result = await connection.execute(select(ACCOUNTS).where(ACCOUNTS.c.account_id == principal.id))
            row = result.mappings().first()
        if row is not None:
            return self._profile(row)
        return None if self.fallback is None else await self.fallback.account(principal)

    async def find_account(
        self, email: str, /, *, connection: AsyncConnection | None = None
    ) -> OrganizationAccount | None:
        async with self.database.connection(connection) as bound:
            result = await bound.execute(select(ACCOUNTS).where(ACCOUNTS.c.invited_email == email))
            row = result.mappings().first()
        if row is not None:
            return self._profile(row)
        return None if self.fallback is None else await self.fallback.find_account(email)

    async def member_profiles(self, rows: Sequence[RowMapping]) -> Mapping[str, OrganizationAccount]:
        """Use the member query's local profiles before consulting the external directory."""
        profiles = {row["account_id"]: self._profile(row) for row in rows if row["name"] is not None}
        if self.fallback is None:
            return profiles
        missing = {row["account_id"] for row in rows if row["account_id"] is not None and row["name"] is None}
        if missing and isinstance(self.fallback, OrganizationAccountSnapshot):
            snapshot = await self.fallback.account_snapshot()
            profiles.update((key, snapshot[key]) for key in missing if key in snapshot)
            missing.difference_update(profiles)
        if missing:
            accounts = await asyncio.gather(
                *(self.fallback.account(PrincipalRef(type="user", id=key)) for key in missing)
            )
            profiles.update(
                (key, account)
                for key, account in zip(missing, accounts, strict=True)
                if account is not None and account.principal.id == key
            )
        return profiles

    async def account_id_for_token(self, token_digest: str, connection: AsyncConnection | None = None) -> str | None:
        async with self.database.connection(connection) as bound:
            return await bound.scalar(select(ACCOUNTS.c.account_id).where(ACCOUNTS.c.token_digest == token_digest))

    async def create(
        self, connection: AsyncConnection, *, email: str, name: str, token_digest: str
    ) -> OrganizationAccount | None:
        existing = await connection.scalar(
            select(ACCOUNTS.c.account_id)
            .where(or_(ACCOUNTS.c.invited_email == email, ACCOUNTS.c.token_digest == token_digest))
            .limit(1)
        )
        if existing is not None:
            return None
        principal = PrincipalRef(type="user", id=uuid4().hex)
        await connection.execute(
            insert(ACCOUNTS).values(
                account_id=principal.id,
                invited_email=email,
                name=name,
                token_digest=token_digest,
                created_at=datetime.now(UTC).isoformat(),
            )
        )
        return OrganizationAccount(principal, name=name, invited_email=email)
