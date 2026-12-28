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

"""Password verification outside database transactions and shared attempt reservations."""

from __future__ import annotations

import hmac
import math
import re
from datetime import UTC, datetime, timedelta
from secrets import token_bytes, token_hex, token_urlsafe

from anyio import CapacityLimiter
from anyio.to_thread import run_sync
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.server.organization.application import OrganizationError
from powercontext.server.organization.storage import RATE_LIMITS, SESSIONS
from powercontext.server.settings import AccountSecurityConfig


class AuthenticationRateLimit(OrganizationError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(429, "authentication_rate_limit", "Too many authentication attempts.")
        self.retry_after = retry_after


def invalid_credentials() -> OrganizationError:
    return OrganizationError(401, "invalid_credentials", "The credentials are invalid.")


def _encoded(password: str) -> bytes:
    raw = password.encode("utf-8")
    if not 15 <= len(password) <= 256 or len(raw) > 1024:
        raise OrganizationError(400, "invalid_password", "Passwords must contain 15 to 256 Unicode characters.")
    return raw


class Passwords:
    def __init__(self, database: AsyncDatabase, secret: bytes, config: AccountSecurityConfig):
        self.database = database
        self.key = hmac.digest(secret, b"powercontext.auth.rate-limit.v1", "sha256")
        self.memory = config.password_memory_mib * 1024
        self.iterations = config.password_iterations
        slots = config.password_memory_budget_mib // config.password_memory_mib
        if not slots:
            raise ValueError("The password hashing budget must fit at least one Argon2id operation.")  # noqa: TRY003
        self.limiter = CapacityLimiter(slots)
        self.dummy: str
        self._next_cleanup = datetime.min.replace(tzinfo=UTC)

    async def initialize(self) -> None:
        # Exercise the installed provider before accepting any login requests.
        self.dummy = await self.derive(token_urlsafe(32))

    def _hash(self, raw: bytes) -> str:
        return Argon2id(
            salt=token_bytes(16), length=32, iterations=self.iterations, lanes=1, memory_cost=self.memory
        ).derive_phc_encoded(raw)

    async def derive(self, password: str) -> str:
        return await run_sync(self._hash, _encoded(password), limiter=self.limiter)

    async def verify(self, password: str, verifier: str | None) -> str | None:
        """Return an upgraded verifier only after successful verification."""
        encoded = verifier or self.dummy
        params = re.match(r"^\$argon2id\$v=19\$m=(\d+),t=(\d+),p=1\$", encoded)
        if not params or int(params[1]) > self.memory:
            raise OrganizationError(503, "password_configuration", "The stored password parameters are unsupported.")
        try:
            await run_sync(Argon2id.verify_phc_encoded, password.encode(), encoded, limiter=self.limiter)
        except InvalidKey:
            raise invalid_credentials() from None
        if verifier is None:
            raise invalid_credentials()
        if int(params[2]) < self.iterations or (int(params[1]) < self.memory and int(params[2]) == self.iterations):
            return await self.derive(password)
        return None

    async def _prune_expired(self, connection: AsyncConnection, now: datetime) -> None:
        # Piggyback on a writer once per minute. Both scans start at an expiry
        # index and recheck the cutoff on delete in case another replica renewed a row.
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + timedelta(minutes=1)
        for table, key, expiry, cutoff in (
            (RATE_LIMITS, RATE_LIMITS.c.bucket_key, RATE_LIMITS.c.updated_at, now - timedelta(minutes=15)),
            (SESSIONS, SESSIONS.c.session_id, SESSIONS.c.idle_expires_at, now),
        ):
            expired = expiry <= cutoff.isoformat()
            ids = (await connection.scalars(select(key).where(expired).order_by(expiry).limit(256))).all()
            if ids:
                await connection.execute(delete(table).where(key.in_(ids), expired))
            if len(ids) == 256:
                self._next_cleanup = now

    async def reserve(self, purpose: str, identifier: str) -> tuple[str, str]:
        """Count in-flight attempts before hashing. A stale success cannot clear a newer window."""
        key = hmac.digest(self.key, f"{purpose}:{identifier}".encode(), "sha256").hex()
        async with self.database.transaction() as connection:
            initial_stamp = datetime.now(UTC).isoformat()
            table = RATE_LIMITS
            values = {
                "bucket_key": key,
                "generation": token_hex(16),
                "window_started_at": initial_stamp,
                "updated_at": initial_stamp,
                "attempt_count": 0,
            }
            if connection.dialect.name == "sqlite":
                statement = sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=["bucket_key"])
            else:
                statement = mysql_insert(table).values(**values).on_duplicate_key_update(bucket_key=key)
            await connection.execute(statement)
            row = (await connection.execute(select(table).where(table.c.bucket_key == key).with_for_update())).one()
            # Another replica can reserve a later timestamp while this request
            # waits for the row. Measure the remaining delay only after locking.
            now = datetime.now(UTC)
            stamp = now.isoformat()
            if row.blocked_until and row.blocked_until > stamp:
                raise AuthenticationRateLimit(
                    math.ceil((datetime.fromisoformat(row.blocked_until) - now).total_seconds())
                )
            expired = row.window_started_at <= (now - timedelta(minutes=15)).isoformat()
            generation = token_hex(16) if expired else row.generation
            attempts = 1 if expired else row.attempt_count + 1
            delay = min(300, 2 ** min(9, attempts - 5)) if attempts >= 5 else 0
            await connection.execute(
                update(table)
                .where(table.c.bucket_key == key)
                .values(
                    generation=generation,
                    window_started_at=stamp if expired else row.window_started_at,
                    attempt_count=attempts,
                    blocked_until=(now + timedelta(seconds=delay)).isoformat() if delay else None,
                    updated_at=stamp,
                )
            )
            await self._prune_expired(connection, now)
            return key, generation

    @staticmethod
    async def success(connection: AsyncConnection, reservation: tuple[str, str]) -> None:
        await connection.execute(
            delete(RATE_LIMITS).where(
                RATE_LIMITS.c.bucket_key == reservation[0], RATE_LIMITS.c.generation == reservation[1]
            )
        )
