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

"""Server-owned dynamic tool receipts. Never dispatch effects from storage."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from powercontext.builtin.persistence.tables import GATEWAY_TOOL_CALLS_TABLE as TOOLS

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from powercontext.server.gateway_epochs import EpochStore, Session


class ToolConflict(Exception):
    """An existing claim cannot authorize this operation."""


def _hash(*parts: str) -> str:
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class ToolIdentity:
    call_key: str
    invocation_key: str

    @classmethod
    def bind(cls, session: Session, thread: str, turn: str, call: str, signature: str) -> ToolIdentity:
        prefix = (session.key, thread, turn)
        return cls(_hash("call", *prefix, call), _hash("invocation", *prefix, signature))


class ToolReceipts:
    """A completed result is immutable. An uncertain effect never becomes an available claim."""

    def __init__(self, epochs: EpochStore, storage_key: bytes):
        self.epochs = epochs
        self.cipher = AESGCM(storage_key)

    async def lookup(self, session: Session, handle: str, identity: ToolIdentity, *, claim: bool) -> dict[str, Any]:
        c = TOOLS.c
        try:
            async with self.epochs.database.transaction() as conn:
                await self.epochs.lock_active(conn, session, handle)
                row = (
                    (
                        await conn.execute(
                            select(TOOLS).where(
                                (c.call_key == identity.call_key) | (c.invocation_key == identity.invocation_key)
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if row is not None:
                    if row["call_key"] != identity.call_key or row["invocation_key"] != identity.invocation_key:
                        raise ToolConflict
                    if row["result"] is None:
                        return {"state": "pending", "receipt": row["claim_hash"], "created_at": row["created_at"]}
                    return {"state": "completed", "result": self._read(identity, row["claim_hash"], row["result"])}
                if not claim:
                    return {"state": "absent"}
                owner = secrets.token_hex(32)
                await conn.execute(
                    insert(TOOLS).values(
                        call_key=identity.call_key,
                        invocation_key=identity.invocation_key,
                        claim_hash=_hash(owner),
                        created_at=int(self.epochs.clock()),
                    )
                )
                return {"state": "claimed", "owner": owner}
        except IntegrityError:
            raise ToolConflict from None

    @staticmethod
    def _aad(identity: ToolIdentity, receipt: str) -> bytes:
        return b"pc-tool-v1:" + _hash(identity.call_key, identity.invocation_key, receipt).encode()

    def _read(self, identity: ToolIdentity, receipt: str, data: bytes) -> dict[str, Any]:
        return json.loads(self.cipher.decrypt(data[:12], data[12:], self._aad(identity, receipt)))

    async def complete(
        self, session: Session, handle: str, identity: ToolIdentity, owner: str, result: dict[str, Any]
    ) -> None:
        async with self.epochs.database.transaction() as conn:
            # Claim ownership survives expiry. Never grant a new execution here.
            await self.epochs.lock_active(conn, session, handle, completing_tool=True)
            await self.reconcile(conn, identity, _hash(owner), result)

    async def reconcile(
        self, conn: AsyncConnection, identity: ToolIdentity, receipt: str, result: dict[str, Any]
    ) -> None:
        """Server operators may supply an independently verified outcome after fencing the worker."""
        raw = json.dumps(result, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
        if type(result.get("success")) is not bool or len(raw) > 1024 * 1024:
            raise ToolConflict
        nonce = secrets.token_bytes(12)
        encrypted = nonce + self.cipher.encrypt(nonce, raw, self._aad(identity, receipt))
        c = TOOLS.c
        matches = (
            c.call_key == identity.call_key,
            c.invocation_key == identity.invocation_key,
            c.claim_hash == receipt,
        )
        changed = await conn.execute(
            update(TOOLS)
            .where(*matches, c.result.is_(None))
            .values(result=encrypted, expires_at=int(self.epochs.clock()) + 86400)
        )
        if changed.rowcount == 1:
            return
        previous = await conn.scalar(select(c.result).where(*matches))
        if previous is None or self.cipher.decrypt(previous[:12], previous[12:], self._aad(identity, receipt)) != raw:
            raise ToolConflict


async def cleanup_tools(connection: AsyncConnection, now: int, limit: int) -> int:
    """Bound each sweep and recheck expiry in the deleting transaction."""
    c = TOOLS.c
    expired = (c.expires_at <= now, c.result.is_not(None))
    keys = (
        await connection.scalars(select(c.call_key).where(*expired).order_by(c.expires_at, c.call_key).limit(limit))
    ).all()
    if not keys:
        return 0
    deleted = await connection.execute(delete(TOOLS).where(*expired, c.call_key.in_(keys)))
    return deleted.rowcount
