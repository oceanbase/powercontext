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


"""Transactional organization onboarding and management."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, false, func, insert, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import AccessAction, AccessResourceType, AccessRole, PrincipalRef, ResourceRef
from powercontext.builtin.authz.service import (
    AccessAuditContext,
    AccessControlService,
    AuthorizedResourceFilter,
    CreateBinding,
)
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE, AsyncDatabase
from powercontext.builtin.persistence.scope_ownership import (
    MEMBERS,
    ORGANIZATIONS,
    PROJECTS,
    SCOPE_OWNERS,
    TEAMS,
    lock_scope_ownership,
)
from powercontext.builtin.scope.application import ScopeApplication
from powercontext.builtin.scope.models import ScopeDraft
from powercontext.server.organization.accounts import (
    OrganizationAccount,
    OrganizationAccountDirectory,
    OrganizationDirectoryUnavailableError,
    RelationalOrganizationAccounts,
)
from powercontext.server.organization.storage import ACCOUNTS, INVITATIONS

Row = RowMapping | dict[str, Any]
INVITATION_LIFETIME = timedelta(days=7)
MEMBER_KINDS = ("admin", "collaborator")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_TOKEN_DIGEST = re.compile(r"[0-9a-f]{64}")


class OrganizationError(Exception):
    """A membership or organization operation rejected at its domain boundary."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


async def _one(connection: AsyncConnection, table, *conditions) -> Row | None:
    return (await connection.execute(select(table).where(*conditions))).mappings().first()


def _required(value: Row | None) -> Row:
    if value is None:
        raise _not_found()
    return value


def _not_found() -> OrganizationError:
    return OrganizationError(404, "organization_record_not_found", "The organization record was not found.")


def _email(value: str) -> str:
    email = value.strip().casefold()
    if len(email) > 255 or not _EMAIL.fullmatch(email):
        raise OrganizationError(400, "invalid_invitation_email", "A valid email address is required.")
    return email


def _slug(value: str) -> str:
    if len(value) > 128 or not _SLUG.fullmatch(value):
        raise OrganizationError(
            400, "invalid_organization_slug", "A lowercase hyphenated organization slug is required."
        )
    return value


def _label(value: str) -> str:
    if not value.strip() or len(value) > 255:
        raise OrganizationError(400, "invalid_organization_name", "A non-empty name is required.")
    return value.strip()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _code_hash(code: str) -> str:
    return sha256(code.encode()).hexdigest()


def invitation_key_id(secret: bytes) -> str:
    return digest(secret, b"organization-invitation-key-id", "sha256").hex()


def _invalid_invitation() -> OrganizationError:
    return OrganizationError(403, "invalid_organization_invitation", "The organization invitation is invalid.")


def _already_initialized() -> OrganizationError:
    return OrganizationError(409, "organization_already_initialized", "An organization already exists.")


def _configuration_mismatch() -> OrganizationError:
    return OrganizationError(503, "organization_configuration_mismatch", "Organization configuration differs.")


def _validate_token_digest(token_digest: str) -> None:
    if not _TOKEN_DIGEST.fullmatch(token_digest):
        raise OrganizationError(400, "invalid_credential_digest", "A SHA-256 credential digest is required.")


class OrganizationApplication:
    def __init__(
        self,
        database: AsyncDatabase,
        scopes: ScopeApplication,
        access: AccessControlService,
        identities: OrganizationAccountDirectory | None,
        *,
        invitation_secret: bytes,
        credential_in_use: Callable[[str], bool] | None = None,
        background_principal_id: str | None = None,
    ) -> None:
        self.database = database
        self.scopes = scopes
        self.access = access
        self.identities = RelationalOrganizationAccounts(database, identities)
        self._invitation_secret = invitation_secret
        self._invitation_key_id = invitation_key_id(invitation_secret)
        self._credential_in_use = credential_in_use
        self._background_principal = (
            None if background_principal_id is None else PrincipalRef(type="service", id=background_principal_id)
        )

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[AsyncConnection]:
        async with self.database.transaction() as connection:
            await lock_scope_ownership(connection)
            yield connection

    def _require_configuration(self, org: Row | None) -> None:
        if org is not None and (
            org["deployment_id"] != self.access.deployment_id or org["invitation_key_id"] != self._invitation_key_id
        ):
            raise _configuration_mismatch()

    async def _account(self, principal: PrincipalRef) -> OrganizationAccount:
        if principal.type != "user":
            raise AccessDeniedError
        account = await self.identities.account(principal)
        if account is None or account.principal != principal:
            raise AccessDeniedError
        return account

    async def _organization(self, connection: AsyncConnection, slug: str) -> Row:
        org = _required(await _one(connection, ORGANIZATIONS, ORGANIZATIONS.c.slug == slug))
        self._require_configuration(org)
        return org

    async def _member_for(self, connection: AsyncConnection, org_id: str, principal: PrincipalRef) -> Row | None:
        if principal.type != "user":
            return None
        return await _one(connection, MEMBERS, MEMBERS.c.org_id == org_id, MEMBERS.c.account_id == principal.id)

    async def _require_membership(
        self, connection: AsyncConnection, slug: str, principal: PrincipalRef, *, admin: bool = False
    ) -> tuple[Row, Row]:
        organization, membership = ORGANIZATIONS.c, MEMBERS.c
        statement = (
            select(ORGANIZATIONS, MEMBERS)
            .outerjoin(
                MEMBERS,
                and_(membership.org_id == organization.org_id, membership.account_id == principal.id)
                if principal.type == "user"
                else false(),
            )
            .where(organization.slug == slug)
        )
        row = (await connection.execute(statement)).mappings().first()
        if row is None:
            raise _not_found()
        org = {column.key: row[column] for column in organization}
        self._require_configuration(org)
        if org["state"] != "active" or row[membership.state] != "active" or (admin and row[membership.kind] != "admin"):
            raise AccessDeniedError
        return org, {column.key: row[column] for column in membership}

    async def _member_view(
        self, org: Row, member: Row, accounts: Mapping[str, OrganizationAccount] | None = None
    ) -> dict[str, Any]:
        account_id = member["account_id"]
        account = None
        if account_id is not None:
            account = accounts.get(account_id) if accounts is not None else None
            if account is None:
                account = await self.identities.account(PrincipalRef(type="user", id=account_id))
        return {
            "id": member["member_id"],
            "account_id": account_id,
            "account_name": "" if account is None else account.name,
            "account_email": (account.verified_email or account.invited_email if account else "")
            or member["invite_email"],
            "account_avatar_url": "" if account is None else account.avatar_url,
            "org_slug": org["slug"],
            "org_name": org["name"],
            "org_state": org["state"],
            "member_kind": member["kind"],
            "state": member["state"],
            "created_at": member["created_at"],
            "updated_at": member["updated_at"],
            "team_id": member["team_id"],
        }

    async def _allocate(
        self,
        connection: AsyncConnection,
        org_id: str,
        kind: str,
        owner_id: str,
        title: str,
        principal: PrincipalRef,
        context: AccessAuditContext,
    ) -> str:
        scope = await self.scopes.create_in_transaction(
            connection,
            ScopeDraft(
                title=title,
                summary=f"Organization {kind} context",
                idempotency_key=f"organization:{org_id}:{kind}:{owner_id}",
            ),
            organization_managed=True,
        )
        await connection.execute(
            insert(SCOPE_OWNERS).values(scope_id=scope.scope_id, org_id=org_id, owner_kind=kind, owner_id=owner_id)
        )
        # A new team has no members. Its organizer manages assignments through the organization.
        if kind in {"personal", "project"}:
            roles = [
                (AccessRole.SCOPE_CONTRIBUTOR, "organization-contribute"),
                (AccessRole.SCOPE_ADMIN, "organization-admin" if kind == "personal" else "organization"),
            ]
            if kind == "personal":
                roles.append((AccessRole.SCOPE_REVIEWER, "organization"))
            for role, operation in roles:
                await self.access.grant_new_scope(
                    connection,
                    principal,
                    scope.scope_id,
                    role=role,
                    context=context,
                    operation=operation,
                    reason="Organization scope allocation",
                )
        if self._background_principal is not None:
            await self.access.grant_new_scope(
                connection,
                self._background_principal,
                scope.scope_id,
                role=AccessRole.SCOPE_CONTRIBUTOR,
                context=context,
                operation="organization-background",
                reason="Organization background processing grant",
                granted_by=principal,
            )
        return scope.scope_id

    async def _activate(
        self, connection: AsyncConnection, member: Row, account: OrganizationAccount, context: AccessAuditContext
    ) -> str:
        if member["state"] == "active":
            return member["personal_scope_id"]
        if member["state"] != "invited":
            raise _invalid_invitation()
        principal = account.principal
        scope_id = await self._allocate(
            connection,
            member["org_id"],
            "personal",
            member["member_id"],
            account.name.strip()[:255] or "Personal",
            principal,
            context,
        )
        await connection.execute(
            update(MEMBERS)
            .where(MEMBERS.c.member_id == member["member_id"])
            .values(state="active", account_id=principal.id, personal_scope_id=scope_id, updated_at=_now())
        )
        return scope_id

    async def bootstrap(
        self, principal: PrincipalRef, *, email: str, name: str, slug: str, context: AccessAuditContext
    ) -> dict[str, str]:
        email = _email(email)
        slug = _slug(slug)
        name = _label(name)
        async with self._write() as connection:
            await self._require_server_admin(connection, principal, context)
            org = await _one(connection, ORGANIZATIONS)
            self._require_configuration(org)
            if org is not None:
                raise _already_initialized()
            invitation = await _one(
                connection,
                INVITATIONS,
                _unused_invitation(None),
                INVITATIONS.c.email == email,
                INVITATIONS.c.org_name == name,
                INVITATIONS.c.org_slug == slug,
            )
            if invitation is not None and datetime.now(UTC) < _expires(invitation):
                code = self._code(invitation["invitation_id"], org_id=None)
                if not compare_digest(invitation["code"], _code_hash(code)):
                    raise _configuration_mismatch()
            else:
                if invitation is not None:
                    await self._revoke_invitation(connection, invitation["invitation_id"])
                code = await self._issue_invitation(connection, email, "admin", org_name=name, org_slug=slug)
            return {"org_slug": slug, "invitation_code": code}

    async def invitation_link_code(self, slug: str, principal: PrincipalRef, member_id: str) -> tuple[str, str]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            invitation = await _one(
                connection, INVITATIONS, _unused_invitation(org["org_id"]), INVITATIONS.c.member_id == member_id
            )
            if invitation is None or datetime.now(UTC) >= _expires(invitation):
                raise _invalid_invitation()
            await self._pending_registration_member(connection, org, invitation)
            return self._code(invitation["invitation_id"], org_id=org["org_id"]), invitation["email"]

    async def invitation_preview(self, code: str) -> dict[str, str]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            invitation, org = await self._registration_invitation(connection, code)
            if invitation["org_id"] is None or invitation["used_at"] is not None:
                raise _invalid_invitation()
            org = self._invitation_organization(org, invitation)
            member = await self._pending_registration_member(connection, org, invitation)
            return {"org_name": org["name"], "email": invitation["email"], "member_kind": member["kind"]}

    async def _registration_invitation(self, connection: AsyncConnection, code: str) -> tuple[Row, Row | None]:
        invitation = await _one(connection, INVITATIONS, INVITATIONS.c.code == _code_hash(code))
        if invitation is None or invitation["deleted_at"] is not None:
            raise _invalid_invitation()
        if invitation["org_id"] is None and not compare_digest(
            code, self._code(invitation["invitation_id"], org_id=None)
        ):
            raise _configuration_mismatch()
        org = await _one(connection, ORGANIZATIONS)
        self._require_configuration(org)
        if invitation["used_at"] is None and datetime.now(UTC) >= _expires(invitation):
            raise _invalid_invitation()
        return invitation, org

    async def _pending_registration_member(self, connection: AsyncConnection, org: Row, invitation: Row) -> Row:
        member = await self._invitation_member(connection, org, invitation)
        if member["account_id"] is not None or member["state"] != "invited":
            raise _invalid_invitation()
        return member

    async def register(
        self, code: str, token_digest: str, *, name: str | None, context: AccessAuditContext
    ) -> dict[str, str]:
        _validate_token_digest(token_digest)
        display_name = None if name is None else _label(name)
        async with self._write() as connection:
            invitation, org = await self._registration_invitation(connection, code)
            if invitation["used_at"] is not None:
                return await self._registered_session(connection, org, invitation, token_digest)
            if invitation["org_id"] is None:
                if org is not None:
                    raise _already_initialized()
                return await self._register_creator(connection, invitation, display_name, token_digest, context)
            org = self._invitation_organization(org, invitation)
            member = await self._pending_registration_member(connection, org, invitation)
            account = await self._create_account(connection, invitation["email"], display_name, token_digest)
            scope_id = await self._consume_invitation(connection, invitation, member, account, context)
            return {"org_slug": org["slug"], "personal_scope_id": scope_id}

    async def rotate_token(self, principal: PrincipalRef, current_digest: str | None, token_digest: str) -> None:
        if principal.type != "user" or current_digest is None:
            raise AccessDeniedError
        _validate_token_digest(token_digest)
        async with self._write() as connection:
            # Recheck the presented credential under the same lock used by registration and rotation.
            if await self.identities.account_id_for_token(current_digest, connection) != principal.id:
                raise AccessDeniedError
            reserved = self._credential_in_use is not None and self._credential_in_use(token_digest)
            if reserved or await self.identities.account_id_for_token(token_digest, connection) is not None:
                raise OrganizationError(409, "organization_credential_conflict", "The token is already in use.")
            await connection.execute(
                update(ACCOUNTS).where(ACCOUNTS.c.account_id == principal.id).values(token_digest=token_digest)
            )
            members = select(MEMBERS.c.member_id).where(MEMBERS.c.account_id == principal.id)
            await connection.execute(
                update(INVITATIONS)
                .where(
                    INVITATIONS.c.member_id.in_(members),
                    INVITATIONS.c.used_at.is_not(None),
                    INVITATIONS.c.deleted_at.is_(None),
                )
                .values(deleted_at=_now())
            )

    async def _create_account(
        self, connection: AsyncConnection, email: str, name: str | None, token_digest: str
    ) -> OrganizationAccount:
        fallback = self.identities.fallback
        reserved = self._credential_in_use is not None and self._credential_in_use(token_digest)
        if not reserved and (fallback is None or await fallback.find_account(email) is None):
            account = await self.identities.create(
                connection, email=email, name=name or email, token_digest=token_digest
            )
            if account is not None:
                return account
        raise OrganizationError(409, "organization_account_conflict", "The account or credential already exists.")

    async def _register_creator(
        self,
        connection: AsyncConnection,
        invitation: Row,
        name: str | None,
        token_digest: str,
        context: AccessAuditContext,
    ) -> dict[str, str]:
        email, slug = invitation["email"], invitation["org_slug"]
        account = await self._create_account(connection, email, name, token_digest)
        org_id = await self._insert_organization(connection, account.principal, slug, invitation["org_name"])
        member = await self._insert_member(connection, org_id, email, "admin", None)
        scope_id = await self._consume_invitation(connection, invitation, member, account, context)
        await connection.execute(
            update(ORGANIZATIONS).where(ORGANIZATIONS.c.org_id == org_id).values(state="active", updated_at=_now())
        )
        return {"org_slug": slug, "personal_scope_id": scope_id}

    async def _registered_session(
        self, connection: AsyncConnection, org: Row | None, invitation: Row, token_digest: str
    ) -> dict[str, str]:
        org = self._invitation_organization(org, invitation)
        member = await self._invitation_member(connection, org, invitation)
        account_id = await self.identities.account_id_for_token(token_digest, connection)
        if account_id is None or member["account_id"] != account_id or member["state"] != "active":
            raise _invalid_invitation()
        return {"org_slug": org["slug"], "personal_scope_id": member["personal_scope_id"]}

    @staticmethod
    def _invitation_organization(org: Row | None, invitation: Row) -> Row:
        if org is None or org["state"] != "active":
            raise _invalid_invitation()
        if invitation["org_id"] is not None and invitation["org_id"] != org["org_id"]:
            raise _invalid_invitation()
        return org

    async def _require_server_admin(
        self, connection: AsyncConnection, principal: PrincipalRef, context: AccessAuditContext
    ) -> None:
        access = self.access.with_connection(connection)
        await access.require(
            principal, AccessAction.SERVER_ADMIN, ResourceRef.server(access.deployment_id), context=context
        )

    async def _insert_organization(
        self, connection: AsyncConnection, principal: PrincipalRef, slug: str, name: str
    ) -> str:
        org_id = uuid4().hex
        timestamp = _now()
        await connection.execute(
            insert(ORGANIZATIONS).values(
                org_id=org_id,
                singleton=1,
                deployment_id=self.access.deployment_id,
                invitation_key_id=self._invitation_key_id,
                slug=slug,
                name=name,
                state="initializing",
                creator_id=principal.id,
                created_at=timestamp,
                updated_at=timestamp,
            )
        )
        return org_id

    async def _invitation_member(self, connection: AsyncConnection, org: Row, invitation: Row) -> Row:
        member = await _one(
            connection,
            MEMBERS,
            MEMBERS.c.org_id == org["org_id"],
            MEMBERS.c.member_id == invitation["member_id"],
        )
        if member is None:
            raise _invalid_invitation()
        return member

    async def _consume_invitation(
        self,
        connection: AsyncConnection,
        invitation: Row,
        member: Row,
        account: OrganizationAccount,
        context: AccessAuditContext,
    ) -> str:
        scope_id = await self._activate(connection, member, account, context)
        await connection.execute(
            update(INVITATIONS)
            .where(INVITATIONS.c.invitation_id == invitation["invitation_id"])
            .values(member_id=member["member_id"], used_at=_now())
        )
        return scope_id

    async def _insert_member(
        self,
        connection: AsyncConnection,
        org_id: str,
        email: str,
        kind: str,
        account_id: str | None,
    ) -> Row:
        timestamp = _now()
        member = {
            "member_id": uuid4().hex,
            "org_id": org_id,
            "account_id": account_id,
            "invite_email": email,
            "kind": kind,
            "state": "invited",
            "invited_at": timestamp,
            "created_at": timestamp,
            "updated_at": timestamp,
            "team_id": None,
            "personal_scope_id": None,
        }
        await connection.execute(insert(MEMBERS).values(member))
        return member

    async def invite(self, slug: str, principal: PrincipalRef, email: str, kind: str) -> str | None:
        email = _email(email)
        if kind not in MEMBER_KINDS:
            raise OrganizationError(400, "invalid_member_kind", "The organization role is invalid.")
        async with self._write() as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            account = await self.identities.find_account(email, connection=connection)
            if account is not None and (
                account.principal.type != "user" or (self._account_email(account) or account.invited_email) != email
            ):
                raise OrganizationDirectoryUnavailableError
            return await self._invite(connection, org["org_id"], email, kind, account)

    @staticmethod
    def _account_email(account: OrganizationAccount) -> str:
        return _email(account.verified_email) if account.verified_email else ""

    async def _invite(
        self,
        connection: AsyncConnection,
        org_id: str,
        email: str,
        kind: str,
        account: OrganizationAccount | None,
    ) -> str | None:
        account_id = None if account is None else account.principal.id
        member = None if account is None else await self._member_for(connection, org_id, account.principal)
        if member is None:
            member = await _one(
                connection,
                MEMBERS,
                MEMBERS.c.org_id == org_id,
                MEMBERS.c.invite_email == email,
                MEMBERS.c.account_id.is_(None),
            )
        if member is None:
            member = await self._insert_member(connection, org_id, email, kind, account_id)
        elif member["state"] == "active":
            raise OrganizationError(409, "organization_member_exists", "The account is already an active member.")
        else:
            await connection.execute(
                update(MEMBERS)
                .where(MEMBERS.c.member_id == member["member_id"])
                .values(
                    account_id=account_id,
                    invite_email=email,
                    kind=kind,
                    state="invited",
                    invited_at=_now(),
                    updated_at=_now(),
                )
            )
        invitation = await _one(
            connection,
            INVITATIONS,
            _unused_invitation(org_id),
            INVITATIONS.c.member_id == member["member_id"],
        )
        if invitation is not None and account_id is None and datetime.now(UTC) < _expires(invitation):
            if invitation["member_kind"] != kind:
                await connection.execute(
                    update(INVITATIONS)
                    .where(INVITATIONS.c.invitation_id == invitation["invitation_id"])
                    .values(member_kind=kind)
                )
            return self._code(invitation["invitation_id"], org_id=org_id)
        if invitation is not None:
            await self._revoke_invitation(connection, invitation["invitation_id"])
        if account_id is not None:
            return None
        return await self._issue_invitation(connection, email, kind, org_id=org_id, member_id=member["member_id"])

    async def _issue_invitation(
        self,
        connection: AsyncConnection,
        email: str,
        kind: str,
        *,
        org_id: str | None = None,
        member_id: str | None = None,
        org_name: str | None = None,
        org_slug: str | None = None,
    ) -> str:
        invitation_id = uuid4().hex
        code = self._code(invitation_id, org_id=org_id)
        await connection.execute(
            insert(INVITATIONS).values(
                invitation_id=invitation_id,
                code=_code_hash(code),
                email=email,
                org_id=org_id,
                member_id=member_id,
                org_name=org_name,
                org_slug=org_slug,
                member_kind=kind,
                expire_seconds=int(INVITATION_LIFETIME.total_seconds()),
                created_at=_now(),
            )
        )
        return code

    async def _revoke_invitation(self, connection: AsyncConnection, invitation_id: str) -> None:
        await connection.execute(
            update(INVITATIONS).where(INVITATIONS.c.invitation_id == invitation_id).values(deleted_at=_now())
        )

    def _code(self, invitation_id: str, *, org_id: str | None) -> str:
        # Before the organization exists, the code binds the issuing deployment and signing key.
        purpose = f"organization-bootstrap:{self.access.deployment_id}" if org_id is None else "organization-invitation"
        return digest(self._invitation_secret, f"{purpose}:{invitation_id}".encode(), "sha256").hex()

    async def respond(
        self,
        slug: str,
        principal: PrincipalRef,
        *,
        accept: bool,
        context: AccessAuditContext,
    ) -> None:
        account = await self._account(principal)
        async with self._write() as connection:
            org = await self._organization(connection, slug)
            if org["state"] != "active":
                raise AccessDeniedError
            member = _required(await self._member_for(connection, org["org_id"], principal))
            if accept and member["state"] == "active" and member["invited_at"] is not None:
                code = await _one(
                    connection,
                    INVITATIONS,
                    INVITATIONS.c.member_id == member["member_id"],
                    INVITATIONS.c.used_at.is_not(None),
                )
                if code is None:
                    return
            if member["state"] != "invited":
                raise _not_found()
            if accept:
                await self._activate(connection, member, account, context)
            else:
                await connection.execute(
                    update(MEMBERS)
                    .where(MEMBERS.c.member_id == member["member_id"])
                    .values(state="rejected", updated_at=_now())
                )

    async def info(self, slug: str, principal: PrincipalRef) -> dict[str, Any]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org, _ = await self._require_membership(connection, slug, principal)
            count = await connection.scalar(
                select(func.count()).select_from(MEMBERS).where(MEMBERS.c.org_id == org["org_id"])
            )
            return {**{key: org[key] for key in ("name", "state", "created_at", "updated_at")}, "member_count": count}

    async def edit(self, slug: str, principal: PrincipalRef, *, name: str | None, new_slug: str | None) -> None:
        values = {}
        if name is not None:
            values["name"] = _label(name)
        if new_slug is not None:
            values["slug"] = _slug(new_slug)
        async with self._write() as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            if values:
                await connection.execute(
                    update(ORGANIZATIONS)
                    .where(ORGANIZATIONS.c.org_id == org["org_id"])
                    .values(**values, updated_at=_now())
                )

    async def roster(self, slug: str, principal: PrincipalRef) -> list[dict[str, Any]]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            members = await connection.execute(
                select(MEMBERS)
                .where(MEMBERS.c.org_id == org["org_id"])
                .order_by(MEMBERS.c.created_at, MEMBERS.c.member_id)
            )
            rows = members.mappings().all()
            expired = await _expired_invites(connection, org["org_id"])
        accounts = await self.identities.account_snapshot()
        views = list(await asyncio.gather(*(self._member_view(org, member, accounts) for member in rows)))
        for view, member in zip(views, rows, strict=True):
            view["personal_scope_id"] = member["personal_scope_id"] if member["state"] == "active" else None
            if view["state"] == "invited" and view["account_id"] is None and view["id"] in expired:
                view.update(state="expired", updated_at=expired[view["id"]])
        return views

    async def team_names(self, slug: str, principal: PrincipalRef, team_id: str) -> list[str]:
        """Read the active roster of the caller's team without exposing account metadata."""
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org, member = await self._require_membership(connection, slug, principal)
            if member["team_id"] != team_id:
                raise AccessDeniedError
            accounts = (
                await connection.execute(
                    select(MEMBERS.c.account_id, ACCOUNTS.c.name)
                    .select_from(MEMBERS.outerjoin(ACCOUNTS, MEMBERS.c.account_id == ACCOUNTS.c.account_id))
                    .where(
                        MEMBERS.c.org_id == org["org_id"],
                        MEMBERS.c.team_id == team_id,
                        MEMBERS.c.state == "active",
                        MEMBERS.c.account_id.is_not(None),
                    )
                )
            ).all()
        names = [name for _, name in accounts if name]
        identities = await asyncio.gather(
            *(
                self.identities.account(PrincipalRef(type="user", id=account))
                for account, name in accounts
                if account is not None and name is None
            )
        )
        names.extend(identity.name for identity in identities if identity is not None and identity.name)
        return sorted(names)

    async def kinds(self, slug: str, principal: PrincipalRef) -> list[dict[str, str]]:
        async with self.database.transaction() as connection:
            await self._require_membership(connection, slug, principal)
        return [{"value": kind} for kind in MEMBER_KINDS]

    async def mine(self, principal: PrincipalRef, *, pending: bool = False) -> list[dict[str, Any]]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org = await _one(connection, ORGANIZATIONS)
            self._require_configuration(org)
            if org is None or org["state"] != "active":
                return []
            member = await self._member_for(connection, org["org_id"], principal)
        if member is None:
            return []
        if not pending:
            return [await self._member_view(org, member)]
        if member["state"] != "invited":
            return []
        return [
            {
                "org_name": org["name"],
                "org_slug": org["slug"],
                "account_id": principal.id,
                "state": member["state"],
                "created_at": member["created_at"],
                "updated_at": member["updated_at"],
            }
        ]

    async def session(self, principal: PrincipalRef) -> dict[str, str]:
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org = _required(await _one(connection, ORGANIZATIONS))
            self._require_configuration(org)
            member = _required(await self._member_for(connection, org["org_id"], principal))
            if org["state"] != "active" or member["state"] != "active":
                raise AccessDeniedError
            return {"org_slug": org["slug"], "personal_scope_id": member["personal_scope_id"]}

    async def _target(
        self,
        connection: AsyncConnection,
        org_id: str,
        member_id: str,
    ) -> Row:
        member = _required(
            await _one(connection, MEMBERS, MEMBERS.c.org_id == org_id, MEMBERS.c.member_id == member_id)
        )
        # Reject trailing-space SQL matches under PAD SPACE collations (for example MySQL/OceanBase utf8mb4_bin).
        if member["member_id"] != member_id:
            raise _not_found()
        return member

    async def edit_member(self, slug: str, principal: PrincipalRef, member_id: str, kind: str) -> None:
        if kind not in MEMBER_KINDS:
            raise OrganizationError(400, "invalid_member_kind", "The organization role is invalid.")
        async with self._write() as connection:
            org, caller = await self._require_membership(connection, slug, principal, admin=True)
            member = await self._target(connection, org["org_id"], member_id)
            target_id = member["member_id"]
            if target_id == caller["member_id"]:
                raise AccessDeniedError
            await connection.execute(
                update(MEMBERS).where(MEMBERS.c.member_id == target_id).values(kind=kind, updated_at=_now())
            )
            await connection.execute(
                update(INVITATIONS)
                .where(_unused_invitation(org["org_id"]), INVITATIONS.c.member_id == target_id)
                .values(member_kind=kind)
            )

    async def remove_member(
        self,
        slug: str,
        principal: PrincipalRef,
        member_id: str,
        *,
        context: AccessAuditContext,
        pending_only: bool = False,
    ) -> None:
        async with self._write() as connection:
            org, caller = await self._require_membership(connection, slug, principal, admin=True)
            member = await self._target(connection, org["org_id"], member_id)
            target_id = member["member_id"]
            if pending_only and member["state"] != "invited":
                raise OrganizationError(409, "invitation_not_pending", "The invitation is no longer pending.")
            if target_id == caller["member_id"]:
                raise AccessDeniedError
            if member["account_id"] is not None:
                await self.access.revoke_scope_bindings(
                    connection,
                    principal,
                    PrincipalRef(type="user", id=member["account_id"]),
                    select(SCOPE_OWNERS.c.scope_id).where(SCOPE_OWNERS.c.org_id == org["org_id"]),
                    context=context,
                    idempotency_prefix="organization-removal",
                )
            else:
                await connection.execute(
                    update(INVITATIONS)
                    .where(_unused_invitation(org["org_id"]), INVITATIONS.c.email == member["invite_email"])
                    .values(deleted_at=_now())
                )
            await connection.execute(delete(MEMBERS).where(MEMBERS.c.member_id == target_id))

    async def assign_team(
        self, slug: str, principal: PrincipalRef, member_id: str, team_id: str | None, *, context: AccessAuditContext
    ) -> None:
        async with self._write() as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            member = await self._target(connection, org["org_id"], member_id)
            target_id = member["member_id"]
            if member["state"] != "active":
                raise OrganizationError(409, "inactive_organization_member", "The member must be active.")
            if team_id is not None:
                team = _required(
                    await _one(connection, TEAMS, TEAMS.c.org_id == org["org_id"], TEAMS.c.team_id == team_id)
                )
                if team["team_id"] != team_id:
                    raise _not_found()
            if member["team_id"] == team_id:
                return
            if member["team_id"] is not None:
                await self.access.revoke_scope_bindings(
                    connection,
                    principal,
                    PrincipalRef(type="user", id=member["account_id"]),
                    select(TEAMS.c.scope_id).where(
                        TEAMS.c.org_id == org["org_id"], TEAMS.c.team_id == member["team_id"]
                    ),
                    context=context,
                    idempotency_prefix="team-departure",
                )
            await connection.execute(
                update(MEMBERS).where(MEMBERS.c.member_id == target_id).values(team_id=team_id, updated_at=_now())
            )

    async def create_entity(
        self,
        slug: str,
        principal: PrincipalRef,
        kind: str,
        name: str,
        *,
        context: AccessAuditContext,
        project_access: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        table = TEAMS if kind == "team" else PROJECTS
        name = _label(name)
        entity_id = uuid4().hex
        async with self._write() as connection:
            org, _ = await self._require_membership(connection, slug, principal, admin=True)
            scope_id = await self._allocate(connection, org["org_id"], kind, entity_id, name, principal, context)
            values = {f"{kind}_id": entity_id, "name": name, "scope_id": scope_id}
            await connection.execute(insert(table).values(org_id=org["org_id"], **values))
            if project_access:
                access = self.access.with_connection(connection)
                for account_id, role in project_access.items():
                    if kind != "project" or role not in {AccessRole.SCOPE_VIEWER, AccessRole.SCOPE_CONTRIBUTOR}:
                        raise OrganizationError(400, "invalid_project_access", "Select a project memory role.")
                    await access.create_binding(
                        principal,
                        CreateBinding(
                            subject=PrincipalRef(type="user", id=account_id),
                            resource=ResourceRef.scope(scope_id),
                            role=AccessRole(role),
                            idempotency_key=str(uuid4()),
                        ),
                        context=context,
                    )
        return values

    async def entities(
        self,
        slug: str,
        principal: PrincipalRef,
        kind: str,
        *,
        context: AccessAuditContext,
    ) -> list[dict[str, str]]:
        table = TEAMS if kind == "team" else PROJECTS
        async with self.database.transaction(consistent_snapshot=True) as connection:
            org, member = await self._require_membership(connection, slug, principal)
            if kind == "project" and member["kind"] != "admin":
                return await self._discover_projects(connection, principal, org["org_id"], context=context)
            statement = select(table).where(table.c.org_id == org["org_id"])
            if kind == "team" and member["kind"] != "admin":
                statement = statement.where(table.c.team_id == member["team_id"])
            rows = (await connection.execute(statement.order_by(table.c[f"{kind}_id"]))).mappings()
            return [{key: row[key] for key in (f"{kind}_id", "name", "scope_id")} for row in rows]

    async def _discover_projects(
        self,
        connection: AsyncConnection,
        principal: PrincipalRef,
        org_id: str,
        *,
        context: AccessAuditContext,
    ) -> list[dict[str, str]]:
        project, owner = PROJECTS.c, SCOPE_OWNERS.c
        statement = (
            select(project.project_id, project.name, project.scope_id)
            .join(SCOPE_OWNERS, owner.scope_id == project.scope_id)
            .where(
                project.org_id == org_id,
                owner.org_id == project.org_id,
                owner.owner_kind == "project",
                owner.owner_id == project.project_id,
            )
        )
        direct_reads = self.access.direct_scope_read_selection(connection, principal, context=context)
        if direct_reads is not None:
            # The caller has checked active membership in this snapshot and the join verifies ownership.
            rows = (
                await connection.execute(
                    statement.where(project.scope_id.in_(direct_reads)).order_by(project.project_id)
                )
            ).mappings()
            return [dict(row) for row in rows]

        projects: dict[ResourceRef, dict[str, str]] = {}

        async def query(authorized: AuthorizedResourceFilter) -> tuple[ResourceRef, ...]:
            scope_ids = tuple(resource.scope_id for resource in authorized.exact_resources)
            statements = (
                (statement,)
                if authorized.parent_constraints
                else (
                    statement.where(project.scope_id.in_(scope_ids[offset : offset + SELECTION_BATCH_SIZE]))
                    for offset in range(0, len(scope_ids), SELECTION_BATCH_SIZE)
                )
            )
            for query_statement in statements:
                rows = (await connection.execute(query_statement)).mappings()
                projects.update((ResourceRef.scope(row["scope_id"]), dict(row)) for row in rows)
            return tuple(projects)

        visible, _ = await self.access.for_read(connection).discover_resources(
            principal,
            action=AccessAction.SCOPE_READ,
            resource_type=AccessResourceType.SCOPE,
            context=context,
            query_resources=query,
        )
        return sorted((projects[resource] for resource in visible), key=lambda row: row["project_id"])


def _expires(invitation: Row) -> datetime:
    return datetime.fromisoformat(invitation["created_at"]) + timedelta(seconds=invitation["expire_seconds"])


def _unused_invitation(org_id: str | None) -> ColumnElement[bool]:
    return and_(INVITATIONS.c.org_id == org_id, INVITATIONS.c.used_at.is_(None), INVITATIONS.c.deleted_at.is_(None))


async def _expired_invites(connection: AsyncConnection, org_id: str) -> dict[str, str]:
    invitations = await connection.execute(
        select(INVITATIONS.c.member_id, INVITATIONS.c.created_at, INVITATIONS.c.expire_seconds).where(
            _unused_invitation(org_id)
        )
    )
    now = datetime.now(UTC)
    expired = {}
    for invitation in invitations.mappings():
        expires = _expires(invitation)
        if expires <= now:
            expired[invitation["member_id"]] = expires.isoformat()
    return expired
