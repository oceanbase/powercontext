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

"""Durable Gateway conversation identities and exact replay blocks."""

from __future__ import annotations

import json
import secrets
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.errors import (
    InvalidRepositoryArgumentError,
    InvalidStoredColumnError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.tables import GATEWAY_CONVERSATIONS_TABLE, GATEWAY_REPLAY_BLOCKS_TABLE

if TYPE_CHECKING:
    from powercontext.server.gateway_epochs import EpochStore, Execution, Session

_KIND = "gateway-replay-block"
_MAX_BLOCK_FIELD_BYTES = 1024 * 1024
_ENVELOPE = b"PCGR\x01"
_LENGTHS = struct.Struct(">Iii")  # -1 distinguishes SQL NULL from an empty optional field.
_NONCE_SIZE = 12
_MAX_STORED_BYTES = len(_ENVELOPE) + _NONCE_SIZE + 16 + _LENGTHS.size + 3 * _MAX_BLOCK_FIELD_BYTES


@dataclass(frozen=True, slots=True)
class GatewayReplayBlock:
    """One immutable prepared block at a stable message anchor and replay position."""

    message_anchor: str
    ordinal: int
    message_position: int
    insertion_position: int
    content: bytes
    core_binding: bytes | None = None
    metadata: bytes | None = None
    format_version: int = 1


class GatewaySessionRepository:
    """Store prepared blocks in the active Epoch on the caller's connection."""

    def __init__(self, epochs: EpochStore, *, storage_key: bytes) -> None:
        if not isinstance(storage_key, bytes) or len(storage_key) != 32:
            raise InvalidRepositoryArgumentError("storage_key", "requires 32 bytes")
        self.epochs = epochs
        self._cipher = AESGCM(storage_key)

    def _seal(self, session: Session, values: dict[str, object], block: GatewayReplayBlock) -> bytes:
        binding, metadata = block.core_binding, block.metadata
        sizes = _LENGTHS.pack(
            len(block.content), -1 if binding is None else len(binding), -1 if metadata is None else len(metadata)
        )
        payload = sizes + block.content + (binding or b"") + (metadata or b"")
        nonce = secrets.token_bytes(_NONCE_SIZE)
        return _ENVELOPE + nonce + self._cipher.encrypt(nonce, payload, _associated_data(session, values))

    def _open(self, session: Session, row) -> GatewayReplayBlock:
        stored = row["content"]
        if (
            not isinstance(stored, bytes)
            or not stored.startswith(_ENVELOPE)
            or len(stored) > _MAX_STORED_BYTES
            or row["core_binding"] is not None
            or row["metadata"] is not None
        ):
            raise InvalidStoredColumnError("payload", "encrypted replay block")
        start = len(_ENVELOPE)
        end = start + _NONCE_SIZE
        try:
            raw = self._cipher.decrypt(stored[start:end], stored[end:], _associated_data(session, row))
            n, b, m = _LENGTHS.unpack_from(raw)
        except (InvalidTag, ValueError, TypeError, struct.error):
            raise InvalidStoredColumnError("payload", "authenticated replay block") from None
        data = raw[_LENGTHS.size :]
        split = n + max(0, b)
        if min(b, m) < -1 or max(n, b, m) > _MAX_BLOCK_FIELD_BYTES or len(data) != split + max(0, m):
            raise InvalidStoredColumnError("payload", "bounded replay fields")
        return GatewayReplayBlock(
            message_anchor=row["message_anchor"],
            ordinal=row["ordinal"],
            message_position=row["message_position"],
            insertion_position=row["insertion_position"],
            content=data[:n],
            core_binding=None if b < 0 else data[n:split],
            metadata=None if m < 0 else data[split:],
            format_version=row["format_version"],
        )

    async def put_block(
        self,
        connection: AsyncConnection,
        session: Session,
        execution: Execution,
        block: GatewayReplayBlock,
        /,
    ) -> bool:
        """Persist one block; exact anchor replay is idempotent, divergence conflicts.

        Ordinals are unique per epoch, and the ordering fields are read
        back explicitly. Each binary field is limited to 1 MiB so accepted
        blocks can be read through pagination. Existing anchor data is never overwritten.
        """

        _validate_block(block)
        await self.epochs.assert_execution(connection, session, execution)
        key = execution.handle
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        values: dict[str, object] = {
            "epoch_handle": key,
            "message_anchor": block.message_anchor,
            "ordinal": block.ordinal,
            "message_position": block.message_position,
            "insertion_position": block.insertion_position,
            "core_binding": None,
            "metadata": None,
            "format_version": block.format_version,
        }
        values["content"] = self._seal(session, values, block)
        try:
            async with connection.begin_nested():
                await connection.execute(insert(table).values(**values))
                epochs = GATEWAY_CONVERSATIONS_TABLE
                await connection.execute(
                    update(epochs)
                    .where(epochs.c.handle == key)
                    .values(snapshot_revision=epochs.c.snapshot_revision + 1)
                )
        except IntegrityError:
            row = (
                (
                    await connection.execute(
                        select(table).where(
                            table.c.epoch_handle == key,
                            table.c.message_anchor == block.message_anchor,
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise StoredPayloadConflictError(_KIND, (key, "ordinal", block.ordinal)) from None
            if self._open(session, row) != block:
                raise StoredPayloadConflictError(_KIND, (key, block.message_anchor)) from None
            return False
        return True

    async def blocks(
        self,
        connection: AsyncConnection,
        session: Session,
        handle: str,
        /,
    ) -> tuple[GatewayReplayBlock, ...]:
        """Read exact block bytes in message/insertion/ordinal order."""

        await self.epochs.assert_active(connection, session, handle)
        key = handle
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        rows = (
            await connection.execute(
                select(table)
                .where(table.c.epoch_handle == key)
                .order_by(table.c.message_position, table.c.insertion_position, table.c.ordinal)
            )
        ).mappings()
        return tuple(self._open(session, row) for row in rows)

    async def blocks_page(
        self,
        connection: AsyncConnection,
        session: Session,
        handle: str,
        /,
        *,
        after: tuple[int, int, int] | None = None,
        limit: int = 100,
    ) -> tuple[GatewayReplayBlock, ...]:
        """Read at most 100 blocks and 4 MiB after an exclusive positional cursor.

        Probe stored byte lengths before loading payloads. Oversized stored
        blocks fail explicitly rather than being skipped or silently truncated.
        Blocks are immutable, so the payload read cannot observe a larger update.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidRepositoryArgumentError("limit", "must be an integer between 1 and 100")
        if after is not None:
            if not isinstance(after, tuple) or len(after) != 3:
                raise InvalidRepositoryArgumentError("after", "must be a three-part replay cursor")
            _validate_position(*after)
        await self.epochs.assert_active(connection, session, handle)
        key = handle
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        positions = (table.c.message_position, table.c.insertion_position, table.c.ordinal)
        predicate = table.c.epoch_handle == key
        if after is not None:
            predicate = and_(
                predicate,
                or_(*(and_(*(positions[j] == after[j] for j in range(i)), positions[i] > after[i]) for i in range(3))),
            )
        sizes = (
            await connection.execute(
                select(
                    table.c.message_anchor,
                    *(func.length(table.c[name]) for name in ("content", "core_binding", "metadata")),
                )
                .where(predicate)
                .order_by(*positions)
                .limit(limit)
            )
        ).all()
        selected = []
        total_bytes = 0
        for stored in sizes:
            if stored[1] > _MAX_STORED_BYTES or stored[2] is not None or stored[3] is not None:
                raise InvalidStoredColumnError("payload", "bounded bytes")
            row_bytes = sum(size or 0 for size in stored[1:])
            if total_bytes + row_bytes > 4 * 1024 * 1024:
                break
            selected.append(stored[0])
            total_bytes += row_bytes
        if not selected:
            return ()
        rows = (
            await connection.execute(
                select(table)
                .where(
                    table.c.epoch_handle == key,
                    table.c.message_anchor.in_(selected),
                )
                .order_by(*positions)
            )
        ).mappings()
        return tuple(self._open(session, row) for row in rows)


def _validate_position(message_position: int, insertion_position: int, ordinal: int) -> None:
    # SQLite accepts wider INTEGER values than the MySQL column and the v1 cursor.
    for name, value, maximum in (
        ("message_position", message_position, 2**63 - 1),
        ("insertion_position", insertion_position, 2**31 - 1),
        ("ordinal", ordinal, 2**63 - 1),
    ):
        if type(value) is not int or not 0 <= value <= maximum:
            raise InvalidRepositoryArgumentError(name, f"must be an integer between 0 and {maximum}")


def _validate_block(block: GatewayReplayBlock) -> None:
    if not isinstance(block, GatewayReplayBlock):
        raise InvalidRepositoryArgumentError("block", "must be a GatewayReplayBlock")
    _identifier(block.message_anchor, "message_anchor", 255)
    _validate_position(block.message_position, block.insertion_position, block.ordinal)
    if type(block.format_version) is not int or not 1 <= block.format_version < 2**31:
        raise InvalidRepositoryArgumentError("format_version", "must be a positive signed 32-bit integer")
    for name, value in (("content", block.content), ("core_binding", block.core_binding), ("metadata", block.metadata)):
        if value is None:
            continue
        if not isinstance(value, bytes):
            raise InvalidRepositoryArgumentError(name, "must be bytes or None")
        if len(value) > _MAX_BLOCK_FIELD_BYTES:
            raise InvalidRepositoryArgumentError(name, "must be at most 1 MiB")
    if block.content is None:
        raise InvalidRepositoryArgumentError("content", "must be bytes")


def _identifier(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > maximum:
        raise InvalidRepositoryArgumentError(
            field, f"must be a non-empty trimmed string of at most {maximum} characters"
        )
    return value


def _associated_data(session: Session, row) -> bytes:
    # A Gateway process generation changes on restart. The Session identity does not.
    return (
        _ENVELOPE
        + json.dumps(
            [
                session.key,
                row["epoch_handle"],
                row["message_anchor"],
                row["ordinal"],
                row["message_position"],
                row["insertion_position"],
                row["format_version"],
            ],
            separators=(",", ":"),
        ).encode()
    )
