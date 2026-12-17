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

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, func, insert, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.errors import (
    IdentityMismatchError,
    InvalidRepositoryArgumentError,
    InvalidStoredColumnError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.tables import GATEWAY_CONVERSATIONS_TABLE, GATEWAY_REPLAY_BLOCKS_TABLE
from powercontext.builtin.sources import validate_scope_id

_KIND = "gateway-replay-block"
_MAX_BLOCK_FIELD_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class GatewayConversationIdentity:
    """A conversation partition; Scope is one component, never the identity alone."""

    principal_type: str
    principal_id: str
    scope_id: str
    conversation_id: str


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
    """Persist session partitions and immutable, ordered Gateway replay blocks.

    Epoch association is intentionally not modeled here. The session and block
    schema remains an epoch-agnostic durable base for a later replay contract.
    """

    async def ensure_conversation(self, connection: AsyncConnection, identity: GatewayConversationIdentity, /) -> bool:
        """Create a conversation partition, or verify the exact existing identity.

        Returns True when created and False when an exact conversation already
        existed. A digest collision is detected by comparing all stored identity
        fields rather than treating the digest as authorization.
        """

        partition = _validate_identity(identity)
        key = _conversation_key(partition)
        table = GATEWAY_CONVERSATIONS_TABLE
        existing = await connection.execute(select(table).where(table.c.conversation_key == key))
        row = existing.mappings().one_or_none()
        if row is not None:
            _verify_identity(row, partition)
            return False

        now = datetime.now(UTC)
        values = {
            "conversation_key": key,
            **partition,
            "state_version": 1,
            "created_at": now,
            "updated_at": now,
        }
        try:
            await _ensure_sqlite_outer_transaction(connection)
            async with connection.begin_nested():
                await connection.execute(insert(table).values(**values))
        except IntegrityError:
            row = (
                (await connection.execute(select(table).where(table.c.conversation_key == key)))
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise
            _verify_identity(row, partition)
            return False
        return True

    async def put_block(
        self,
        connection: AsyncConnection,
        identity: GatewayConversationIdentity,
        block: GatewayReplayBlock,
        /,
    ) -> bool:
        """Persist one block; exact anchor replay is idempotent, divergence conflicts.

        Ordinals are unique per conversation, and the ordering fields are read
        back explicitly. Each binary field is limited to 1 MiB so accepted
        blocks can be read through pagination. Existing anchor data is never overwritten.
        """

        partition = _validate_identity(identity)
        _validate_block(block)
        await self.ensure_conversation(connection, identity)
        key = _conversation_key(partition)
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        values = {
            "conversation_key": key,
            "message_anchor": block.message_anchor,
            "ordinal": block.ordinal,
            "message_position": block.message_position,
            "insertion_position": block.insertion_position,
            "content": block.content,
            "core_binding": block.core_binding,
            "metadata": block.metadata,
            "format_version": block.format_version,
        }
        try:
            await _ensure_sqlite_outer_transaction(connection)
            async with connection.begin_nested():
                await connection.execute(insert(table).values(**values))
        except IntegrityError:
            row = (
                (
                    await connection.execute(
                        select(table).where(
                            table.c.conversation_key == key,
                            table.c.message_anchor == block.message_anchor,
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise StoredPayloadConflictError(_KIND, (partition, "ordinal", block.ordinal)) from None
            if not _same_block(row, block):
                raise StoredPayloadConflictError(_KIND, (partition, block.message_anchor)) from None
            return False
        return True

    async def blocks(
        self,
        connection: AsyncConnection,
        identity: GatewayConversationIdentity,
        /,
    ) -> tuple[GatewayReplayBlock, ...]:
        """Read exact block bytes in message/insertion/ordinal order."""

        partition = _validate_identity(identity)
        key = _conversation_key(partition)
        conversation = GATEWAY_CONVERSATIONS_TABLE
        row = (
            (await connection.execute(select(conversation).where(conversation.c.conversation_key == key)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return ()
        _verify_identity(row, partition)
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        rows = (
            await connection.execute(
                select(table)
                .where(table.c.conversation_key == key)
                .order_by(table.c.message_position, table.c.insertion_position, table.c.ordinal)
            )
        ).mappings()
        return tuple(_decode_block(row) for row in rows)

    async def blocks_page(
        self,
        connection: AsyncConnection,
        identity: GatewayConversationIdentity,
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
        if after is not None and (
            not isinstance(after, tuple)
            or len(after) != 3
            or any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in after)
        ):
            raise InvalidRepositoryArgumentError("after", "must be three non-negative integers")
        partition = _validate_identity(identity)
        key = _conversation_key(partition)
        conversation = GATEWAY_CONVERSATIONS_TABLE
        row = (
            (await connection.execute(select(conversation).where(conversation.c.conversation_key == key)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return ()
        _verify_identity(row, partition)
        table = GATEWAY_REPLAY_BLOCKS_TABLE
        positions = (table.c.message_position, table.c.insertion_position, table.c.ordinal)
        predicate = table.c.conversation_key == key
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
            if any(size is not None and size > _MAX_BLOCK_FIELD_BYTES for size in stored[1:]):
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
                    table.c.conversation_key == key,
                    table.c.message_anchor.in_(selected),
                )
                .order_by(*positions)
            )
        ).mappings()
        return tuple(_decode_block(row) for row in rows)


def _validate_identity(identity: GatewayConversationIdentity) -> dict[str, str]:
    if not isinstance(identity, GatewayConversationIdentity):
        raise InvalidRepositoryArgumentError("identity", "must be a GatewayConversationIdentity")
    scope_id = validate_scope_id(identity.scope_id)
    return {
        "principal_type": _identifier(identity.principal_type, "principal_type", 16),
        "principal_id": _identifier(identity.principal_id, "principal_id", 255),
        "scope_id": scope_id,
        "conversation_id": _identifier(identity.conversation_id, "conversation_id", 255),
    }


def _validate_block(block: GatewayReplayBlock) -> None:
    if not isinstance(block, GatewayReplayBlock):
        raise InvalidRepositoryArgumentError("block", "must be a GatewayReplayBlock")
    _identifier(block.message_anchor, "message_anchor", 255)
    for name, value, minimum in (
        ("ordinal", block.ordinal, 0),
        ("message_position", block.message_position, 0),
        ("insertion_position", block.insertion_position, 0),
        ("format_version", block.format_version, 1),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise InvalidRepositoryArgumentError(name, f"must be an integer >= {minimum}")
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


def _conversation_key(partition: dict[str, str]) -> bytes:
    digest = hashlib.sha256()
    for field in ("principal_type", "principal_id", "scope_id", "conversation_id"):
        encoded = partition[field].encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.digest()


def _verify_identity(row, partition: dict[str, str]) -> None:
    for field, expected in partition.items():
        if row[field] != expected:
            raise IdentityMismatchError("gateway-conversation", (field, expected), row[field])


def _same_block(row, block: GatewayReplayBlock) -> bool:
    return all(
        row[field] == expected
        for field, expected in (
            ("ordinal", block.ordinal),
            ("message_position", block.message_position),
            ("insertion_position", block.insertion_position),
            ("content", block.content),
            ("core_binding", block.core_binding),
            ("metadata", block.metadata),
            ("format_version", block.format_version),
        )
    )


def _decode_block(row) -> GatewayReplayBlock:
    content = row["content"]
    if not isinstance(content, bytes):
        raise InvalidStoredColumnError("content", "bytes")
    core_binding = row["core_binding"]
    metadata = row["metadata"]
    if core_binding is not None and not isinstance(core_binding, bytes):
        raise InvalidStoredColumnError("core_binding", "bytes or NULL")
    if metadata is not None and not isinstance(metadata, bytes):
        raise InvalidStoredColumnError("metadata", "bytes or NULL")
    return GatewayReplayBlock(
        message_anchor=row["message_anchor"],
        ordinal=row["ordinal"],
        message_position=row["message_position"],
        insertion_position=row["insertion_position"],
        content=content,
        core_binding=core_binding,
        metadata=metadata,
        format_version=row["format_version"],
    )


async def _ensure_sqlite_outer_transaction(connection: AsyncConnection) -> None:
    """Make nested inserts participate in SQLite's caller-owned transaction."""

    if connection.dialect.name != "sqlite" or not connection.in_transaction() or connection.in_nested_transaction():
        return
    raw = await connection.get_raw_connection()
    driver = getattr(raw, "driver_connection", None)
    in_transaction = getattr(driver, "in_transaction", None)
    if in_transaction is None:
        in_transaction = getattr(getattr(driver, "_conn", None), "in_transaction", None)
    if in_transaction is False:
        await connection.exec_driver_sql("BEGIN")
