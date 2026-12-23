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

"""Local account credentials, independent of membership and Access grants."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_hex, token_urlsafe
from typing import Any

from sqlalchemy import insert, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from powercontext.builtin.authz import AccessAction, AccessAuditContext, PrincipalRef, ResourceRef
from powercontext.builtin.authz._pat import PROFILE_ACTIONS
from powercontext.builtin.persistence.scope_ownership import MEMBERS
from powercontext.server.account_passwords import Passwords, invalid_credentials
from powercontext.server.authentication import AuthenticationRejectedError, AuthenticationResult, CredentialContext
from powercontext.server.organization.accounts import email_key, revoke_account_credentials
from powercontext.server.organization.application import OrganizationApplication, OrganizationError
from powercontext.server.organization.storage import ACCOUNTS, PASSWORDS, RECOVERY_CODES, SESSIONS, TOKEN_SCOPES, TOKENS
from powercontext.server.settings import AccountSecurityConfig


def _digest(secret: str) -> str:
    return sha256(secret.encode()).hexdigest()


def _missing() -> OrganizationError:
    return OrganizationError(404, "credential_not_found", "The account or credential was not found.")


def _invalid_code() -> OrganizationError:
    return OrganizationError(403, "invalid_recovery_code", "The recovery code is invalid or expired.")


def _result(account_id: str, credential: CredentialContext) -> AuthenticationResult:
    return AuthenticationResult(
        PrincipalRef(type="user", id=account_id), credential_id=credential.credential_id, credential=credential
    )


def _live(now: datetime):
    return (
        SESSIONS.c.revoked_at.is_(None),
        SESSIONS.c.idle_expires_at > now.isoformat(),
        SESSIONS.c.absolute_expires_at > now.isoformat(),
        SESSIONS.c.session_epoch == ACCOUNTS.c.session_epoch,
        ACCOUNTS.c.state == "active",
    )


async def _lock_account(connection: AsyncConnection, account_id: str | ColumnElement[str]) -> RowMapping:
    # Reserve the SQLite writer before reading state used for a credential transition.
    target = ACCOUNTS.c.account_id == account_id
    if connection.dialect.name == "sqlite":
        await connection.execute(update(ACCOUNTS).where(target).values(state=ACCOUNTS.c.state))
    row = (
        (await connection.execute(select(ACCOUNTS).where(target, ACCOUNTS.c.state == "active").with_for_update()))
        .mappings()
        .first()
    )
    if row is None:
        raise invalid_credentials()
    return row


async def _create_session(connection: AsyncConnection, account_id: str, epoch: int, secret: str) -> None:
    now = datetime.now(UTC)
    stamp = now.isoformat()
    await connection.execute(
        insert(SESSIONS).values(
            session_id=token_hex(16),
            secret_digest=_digest(secret),
            account_id=account_id,
            session_epoch=epoch,
            created_at=stamp,
            authenticated_at=stamp,
            last_seen_at=stamp,
            idle_expires_at=(now + timedelta(hours=8)).isoformat(),
            absolute_expires_at=(now + timedelta(days=7)).isoformat(),
        )
    )


@dataclass(frozen=True, slots=True)
class _VerifiedPassword:
    account_id: str
    password_version: int
    session_epoch: int
    upgraded: str | None = field(repr=False)
    reservation: tuple[str, str] = field(repr=False)


class AccountAuth:
    def __init__(self, org: OrganizationApplication, key: bytes, config: AccountSecurityConfig):
        self.org = org
        self.db = org.database
        self.config = config
        self.passwords = Passwords(self.db, key, config)

    async def register(
        self, code: str, password: str, name: str | None, context: AccessAuditContext
    ) -> tuple[dict[str, str], str]:
        await self.org.invitation_info(code)
        reservation = await self.passwords.reserve("register", code)
        verifier = await self.passwords.derive(password)
        secret = "pc_sess_" + token_hex(32)

        async def enroll(connection: AsyncConnection, account_id: str) -> None:
            stamp = datetime.now(UTC).isoformat()
            await connection.execute(
                insert(PASSWORDS).values(
                    account_id=account_id,
                    password_verifier=verifier,
                    password_version=1,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            await _create_session(connection, account_id, 1, secret)
            await self.passwords.success(connection, reservation)

        session = await self.org.register_password(code, name=name, context=context, enroll=enroll)
        return session, secret

    async def _verify(self, email: str, password: str) -> _VerifiedPassword:
        email = email_key(email)
        reservation = await self.passwords.reserve("password", email)
        async with self.db.transaction() as connection:
            row = (
                (
                    await connection.execute(
                        select(PASSWORDS, ACCOUNTS.c.session_epoch)
                        .join(ACCOUNTS)
                        .where(
                            ACCOUNTS.c.invited_email == email,
                            ACCOUNTS.c.state == "active",
                            ACCOUNTS.c.auth_mode == "password",
                        )
                    )
                )
                .mappings()
                .first()
            )
        upgraded = await self.passwords.verify(password, row["password_verifier"] if row else None)
        if row is None:
            raise invalid_credentials()
        return _VerifiedPassword(
            row["account_id"], row["password_version"], row["session_epoch"], upgraded, reservation
        )

    async def _complete_verification(
        self, connection: AsyncConnection, account: RowMapping, proof: _VerifiedPassword
    ) -> None:
        # Password hashing happens outside the write transaction. Never adopt a newer
        # epoch for a password verified before a reset, even if the account still exists.
        version = await connection.scalar(
            select(PASSWORDS.c.password_version).where(PASSWORDS.c.account_id == account["account_id"])
        )
        if (
            proof.account_id != account["account_id"]
            or proof.password_version != version
            or proof.session_epoch != account["session_epoch"]
        ):
            raise invalid_credentials()
        if proof.upgraded is not None:
            await connection.execute(
                update(PASSWORDS)
                .where(PASSWORDS.c.account_id == account["account_id"])
                .values(password_verifier=proof.upgraded, updated_at=datetime.now(UTC).isoformat())
            )
        await self.passwords.success(connection, proof.reservation)

    async def login(self, email: str, password: str) -> str:
        proof = await self._verify(email, password)
        secret = "pc_sess_" + token_hex(32)
        async with self.db.transaction() as connection:
            account = await _lock_account(connection, proof.account_id)
            await self._complete_verification(connection, account, proof)
            await _create_session(connection, account["account_id"], account["session_epoch"], secret)
        return secret

    async def _session(self, connection: AsyncConnection, secret: str) -> RowMapping:
        row = (
            (
                await connection.execute(
                    select(SESSIONS, ACCOUNTS.c.invited_email, ACCOUNTS.c.name, ACCOUNTS.c.token_epoch)
                    .join(ACCOUNTS)
                    .where(SESSIONS.c.secret_digest == _digest(secret), *_live(datetime.now(UTC)))
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise invalid_credentials()
        return row

    @asynccontextmanager
    async def _authorized(
        self, secret: str, *, recent: bool = False, write: bool = True
    ) -> AsyncIterator[tuple[AsyncConnection, RowMapping]]:
        async with self.db.transaction(consistent_snapshot=not write) as connection:
            if write:
                # The account lock is always taken before the session lock. Use a
                # current read on MySQL so a waiting request cannot reuse stale state.
                target = (
                    select(SESSIONS.c.account_id).where(SESSIONS.c.secret_digest == _digest(secret)).scalar_subquery()
                )
                await _lock_account(connection, target)
            row = await self._session(connection, secret)
            if recent and datetime.fromisoformat(row["authenticated_at"]) <= datetime.now(UTC) - timedelta(minutes=10):
                raise OrganizationError(403, "reauthentication_required", "Please verify your password again.")
            yield connection, row

    async def session(self, secret: str) -> AuthenticationResult:
        if not secret.startswith("pc_sess_"):
            raise AuthenticationRejectedError
        async with self.db.transaction() as connection:
            try:
                row = await self._session(connection, secret)
            except OrganizationError:
                raise AuthenticationRejectedError from None
            now = datetime.now(UTC)
            threshold = (now - timedelta(minutes=5)).isoformat()
            if row["last_seen_at"] <= threshold:
                await connection.execute(
                    update(SESSIONS)
                    .where(
                        SESSIONS.c.session_id == row["session_id"],
                        SESSIONS.c.last_seen_at <= threshold,
                        SESSIONS.c.revoked_at.is_(None),
                        SESSIONS.c.idle_expires_at > now.isoformat(),
                        SESSIONS.c.absolute_expires_at > now.isoformat(),
                    )
                    .values(last_seen_at=now.isoformat(), idle_expires_at=(now + timedelta(hours=8)).isoformat())
                )
        return _result(
            row["account_id"],
            CredentialContext(
                "session",
                "session:" + row["session_id"],
                authenticated_at=datetime.fromisoformat(row["authenticated_at"]),
            ),
        )

    async def info(self, secret: str) -> dict[str, Any]:
        async with self._authorized(secret, write=False) as (_, row):
            return {
                "account": {"id": row["account_id"], "email": row["invited_email"], "name": row["name"]},
                "session": {
                    "id": row["session_id"],
                    **{k: row[k] for k in ("created_at", "idle_expires_at", "absolute_expires_at")},
                },
            }

    async def sessions(self, secret: str) -> list[dict[str, Any]]:
        async with self._authorized(secret, write=False) as (connection, row):
            sessions = (
                await connection.execute(
                    select(
                        SESSIONS.c.session_id,
                        SESSIONS.c.created_at,
                        SESSIONS.c.last_seen_at,
                        SESSIONS.c.idle_expires_at,
                        SESSIONS.c.absolute_expires_at,
                    )
                    .join(ACCOUNTS)
                    .where(SESSIONS.c.account_id == row["account_id"], *_live(datetime.now(UTC)))
                    .order_by(SESSIONS.c.created_at.desc())
                )
            ).mappings()
            return [dict(item, current=item["session_id"] == row["session_id"]) for item in sessions]

    async def logout(self, secret: str) -> None:
        async with self._authorized(secret) as (connection, row):
            await connection.execute(
                update(SESSIONS)
                .where(SESSIONS.c.session_id == row["session_id"])
                .values(revoked_at=datetime.now(UTC).isoformat())
            )

    async def revoke_session(self, secret: str, session_id: str) -> None:
        async with self._authorized(secret) as (connection, row):
            result = await connection.execute(
                update(SESSIONS)
                .where(
                    SESSIONS.c.session_id == session_id,
                    SESSIONS.c.account_id == row["account_id"],
                    SESSIONS.c.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC).isoformat())
            )
            if result.rowcount != 1:
                raise _missing()

    async def revoke_others(self, secret: str) -> None:
        async with self._authorized(secret, recent=True) as (connection, row):
            await connection.execute(
                update(SESSIONS)
                .where(
                    SESSIONS.c.account_id == row["account_id"],
                    SESSIONS.c.session_id != row["session_id"],
                    SESSIONS.c.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC).isoformat())
            )

    async def reauthenticate(self, secret: str, password: str) -> None:
        info = await self.info(secret)
        proof = await self._verify(info["account"]["email"], password)
        async with self._authorized(secret) as (connection, row):
            await self._complete_verification(connection, row, proof)
            await connection.execute(
                update(SESSIONS)
                .where(SESSIONS.c.session_id == row["session_id"])
                .values(authenticated_at=datetime.now(UTC).isoformat())
            )

    async def _replace_password(
        self, connection: AsyncConnection, account_id: str, version: int, verifier: str, *, revoke_tokens: bool
    ) -> None:
        now = datetime.now(UTC).isoformat()
        result = await connection.execute(
            update(PASSWORDS)
            .where(PASSWORDS.c.account_id == account_id, PASSWORDS.c.password_version == version)
            .values(password_verifier=verifier, password_version=version + 1, updated_at=now)
        )
        if result.rowcount != 1:
            raise OrganizationError(409, "password_changed", "The account password has already changed.")
        await revoke_account_credentials(
            connection, account_id, sessions=True, tokens=revoke_tokens, revoked_by=account_id
        )
        await connection.execute(
            update(RECOVERY_CODES)
            .where(
                RECOVERY_CODES.c.account_id == account_id,
                RECOVERY_CODES.c.used_at.is_(None),
                RECOVERY_CODES.c.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )

    async def change_password(
        self, secret: str, current_password: str, new_password: str, revoke_tokens: bool = False
    ) -> str:
        # Stale sessions must not spend a password attempt. Recheck under the
        # account lock after hashing in case the session changed in the meantime.
        async with self._authorized(secret, recent=True, write=False) as (_, account):
            email = account["invited_email"]
        proof = await self._verify(email, current_password)
        verifier = await self.passwords.derive(new_password)
        replacement = "pc_sess_" + token_hex(32)
        async with self._authorized(secret, recent=True) as (connection, row):
            await self._complete_verification(connection, row, proof)
            await self._replace_password(
                connection, row["account_id"], proof.password_version, verifier, revoke_tokens=revoke_tokens
            )
            await _create_session(connection, row["account_id"], row["session_epoch"] + 1, replacement)
        return replacement

    async def issue_reset(self, account_id: str, issuer: PrincipalRef) -> dict[str, Any]:
        code = token_urlsafe(32)
        recovery_id = token_hex(16)
        async with self.db.transaction() as connection:
            try:
                await _lock_account(connection, account_id)
            except OrganizationError:
                raise _missing() from None
            version = await connection.scalar(
                select(PASSWORDS.c.password_version).where(PASSWORDS.c.account_id == account_id)
            )
            if version is None:
                raise _missing()
            now = datetime.now(UTC)
            expires = (now + timedelta(minutes=30)).isoformat()
            await connection.execute(
                update(RECOVERY_CODES)
                .where(
                    RECOVERY_CODES.c.account_id == account_id,
                    RECOVERY_CODES.c.used_at.is_(None),
                    RECOVERY_CODES.c.revoked_at.is_(None),
                )
                .values(revoked_at=now.isoformat())
            )
            await connection.execute(
                insert(RECOVERY_CODES).values(
                    recovery_id=recovery_id,
                    account_id=account_id,
                    secret_digest=_digest(code),
                    password_version=version,
                    purpose="password_reset",
                    issued_by_type=issuer.type,
                    issued_by_id=issuer.id,
                    created_at=now.isoformat(),
                    expires_at=expires,
                )
            )
        return {"recovery_id": recovery_id, "code": code, "expires_at": expires}

    async def reset(self, code: str, new_password: str) -> None:
        conditions = (
            RECOVERY_CODES.c.secret_digest == _digest(code),
            RECOVERY_CODES.c.purpose == "password_reset",
            RECOVERY_CODES.c.used_at.is_(None),
            RECOVERY_CODES.c.revoked_at.is_(None),
        )
        async with self.db.transaction() as connection:
            candidate = (
                (
                    await connection.execute(
                        select(RECOVERY_CODES).where(
                            *conditions, RECOVERY_CODES.c.expires_at > datetime.now(UTC).isoformat()
                        )
                    )
                )
                .mappings()
                .first()
            )
        if candidate is None:
            raise _invalid_code()
        account_id = candidate["account_id"]
        reservation = await self.passwords.reserve("reset", account_id)
        verifier = await self.passwords.derive(new_password)
        async with self.db.transaction() as connection:
            await _lock_account(connection, account_id)
            now = datetime.now(UTC).isoformat()
            result = await connection.execute(
                update(RECOVERY_CODES).where(*conditions, RECOVERY_CODES.c.expires_at > now).values(used_at=now)
            )
            if result.rowcount != 1:
                raise _invalid_code()
            await self._replace_password(
                connection, account_id, candidate["password_version"], verifier, revoke_tokens=True
            )
            await self.passwords.success(connection, reservation)

    async def pat(self, secret: str) -> AuthenticationResult:
        if not secret.startswith("pc_pat_"):
            raise AuthenticationRejectedError
        now = datetime.now(UTC)
        t = TOKENS.c
        async with self.db.transaction() as connection:
            rows = (
                await connection.execute(
                    select(
                        t.token_id,
                        t.account_id,
                        t.permission_profile,
                        t.resource_mode,
                        t.last_used_at,
                        TOKEN_SCOPES.c.scope_id,
                    )
                    .select_from(TOKENS.join(ACCOUNTS).outerjoin(TOKEN_SCOPES))
                    .where(
                        t.secret_digest == _digest(secret),
                        t.token_kind == "pat",  # noqa: S105
                        t.token_epoch == ACCOUNTS.c.token_epoch,
                        ACCOUNTS.c.state == "active",
                        t.revoked_at.is_(None),
                        or_(t.expires_at.is_(None), t.expires_at > now.isoformat()),
                    )
                )
            ).all()
            if not rows:
                raise AuthenticationRejectedError
            first = rows[0]
            cutoff = (now - timedelta(minutes=15)).isoformat()
            if first.last_used_at is None or first.last_used_at <= cutoff:
                await connection.execute(
                    update(TOKENS)
                    .where(
                        t.token_id == first.token_id,
                        t.revoked_at.is_(None),
                        or_(t.last_used_at.is_(None), t.last_used_at <= cutoff),
                    )
                    .values(last_used_at=now.isoformat())
                )
        return _result(
            first.account_id,
            CredentialContext(
                "pat",
                "pat:" + first.token_id,
                permission_profile=first.permission_profile,
                resource_mode=first.resource_mode,
                scope_ids=frozenset(row.scope_id for row in rows if row.scope_id is not None),
            ),
        )

    async def tokens(self, secret: str) -> list[dict[str, Any]]:
        async with self._authorized(secret, write=False) as (connection, row):
            return await _metadata(connection, row["account_id"])

    async def create_token(
        self,
        secret: str,
        *,
        name: str,
        permission_profile: str,
        resource_mode: str,
        scope_ids: Sequence[str] = (),
        description: str | None = None,
        expires_in_days: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        scopes = sorted(set(scope_ids))
        if (
            not name.strip()
            or permission_profile not in PROFILE_ACTIONS
            or resource_mode not in {"selected", "all_authorized"}
            or bool(scopes) != (resource_mode == "selected")
            or any(not scope.strip() for scope in scopes)
            or (idempotency_key is not None and not idempotency_key.strip())
        ):
            raise OrganizationError(400, "invalid_token", "Invalid token settings.")
        key = _digest(idempotency_key) if idempotency_key is not None else None
        fingerprint = (
            _digest(json.dumps([name, description, permission_profile, resource_mode, scopes, expires_in_days]))
            if key
            else None
        )
        async with self._authorized(secret, recent=True) as (connection, row):
            account_id = row["account_id"]
            active = await connection.scalar(
                select(MEMBERS.c.member_id).where(MEMBERS.c.account_id == account_id, MEMBERS.c.state == "active")
            )
            if active is None:
                raise OrganizationError(403, "membership_required", "A current membership is required.")
            if key:
                prior = (
                    await connection.execute(
                        select(TOKENS.c.token_id, TOKENS.c.request_digest).where(
                            TOKENS.c.account_id == account_id, TOKENS.c.idempotency_digest == key
                        )
                    )
                ).first()
                if prior:
                    if prior.request_digest != fingerprint:
                        raise OrganizationError(409, "idempotency_conflict", "The key belongs to another request.")
                    return (await _metadata(connection, account_id, prior.token_id))[0]
            # Lifetime policy applies only to newly issued tokens. An earlier
            # successful request can still be retried after the policy changes.
            days = min(90, self.config.max_token_days) if expires_in_days is None else expires_in_days
            if not 0 <= days <= self.config.max_token_days or (days == 0 and not self.config.allow_non_expiring_tokens):
                raise OrganizationError(400, "invalid_token_lifetime", "Invalid token lifetime.")
            if scopes:
                decisions = await self.org.access.with_connection(connection).check_batch(
                    PrincipalRef(type="user", id=account_id),
                    [(AccessAction.SCOPE_READ, ResourceRef.scope(scope)) for scope in scopes],
                    context=AccessAuditContext(transport="http", operation="create_my_token"),
                )
                if len(decisions) != len(scopes) or not all(item.allowed for item in decisions):
                    raise OrganizationError(403, "scope_access_denied", "Cannot select these Scopes.")
            selector = token_hex(8)
            token_id = token_hex(16)
            token = f"pc_pat_{selector}_{token_urlsafe(32)}"
            now = datetime.now(UTC)
            await connection.execute(
                insert(TOKENS).values(
                    token_id=token_id,
                    account_id=account_id,
                    token_epoch=row["token_epoch"],
                    secret_digest=_digest(token),
                    name=name,
                    description=description,
                    permission_profile=permission_profile,
                    resource_mode=resource_mode,
                    selector=selector,
                    created_at=now.isoformat(),
                    expires_at=(now + timedelta(days=days)).isoformat() if days else None,
                    idempotency_digest=key,
                    request_digest=fingerprint,
                )
            )
            if scopes:
                await connection.execute(insert(TOKEN_SCOPES), [{"token_id": token_id, "scope_id": s} for s in scopes])
            return {**(await _metadata(connection, account_id, token_id))[0], "token": token}

    async def revoke_token(self, secret: str, token_id: str) -> None:
        async with self._authorized(secret) as (connection, row):
            result = await connection.execute(
                update(TOKENS)
                .where(
                    TOKENS.c.account_id == row["account_id"],
                    TOKENS.c.token_id == token_id,
                    TOKENS.c.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC).isoformat(), revoked_by=row["account_id"])
            )
            if result.rowcount != 1:
                raise _missing()

    async def revoke_all(self, secret: str) -> None:
        async with self._authorized(secret, recent=True) as (connection, row):
            await revoke_account_credentials(
                connection, row["account_id"], sessions=False, tokens=True, revoked_by=row["account_id"]
            )


async def _metadata(connection: AsyncConnection, account_id: str, token_id: str | None = None) -> list[dict[str, Any]]:
    t = TOKENS.c
    query = (
        select(
            t.token_id,
            t.selector,
            t.name,
            t.description,
            t.permission_profile,
            t.resource_mode,
            t.created_at,
            t.expires_at,
            t.last_used_at,
            t.revoked_at,
            TOKEN_SCOPES.c.scope_id,
        )
        .select_from(TOKENS.outerjoin(TOKEN_SCOPES))
        .where(t.account_id == account_id)
        .order_by(t.created_at.desc(), t.token_id, TOKEN_SCOPES.c.scope_id)
    )
    if token_id is not None:
        query = query.where(t.token_id == token_id)
    results: dict[str, dict[str, Any]] = {}
    for row in (await connection.execute(query)).mappings():
        if row["token_id"] not in results:
            item = dict(row)
            del item["scope_id"]
            results[row["token_id"]] = dict(item, scope_ids=[])
        if row["scope_id"] is not None:
            results[row["token_id"]]["scope_ids"].append(row["scope_id"])
    return list(results.values())
