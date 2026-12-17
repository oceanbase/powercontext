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

"""Observable persistence contracts for Gateway Sessions and replay blocks."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from powercontext.builtin.persistence.errors import (
    InvalidRepositoryArgumentError,
    InvalidStoredColumnError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.gateway_sessions import (
    GatewayConversationIdentity,
    GatewayReplayBlock,
    GatewaySessionRepository,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import (
    BUILTIN_TABLES,
    GATEWAY_CONVERSATIONS_TABLE,
    GATEWAY_PERSISTENCE_TABLES,
    GATEWAY_REPLAY_BLOCKS_TABLE,
    SCOPES_TABLE,
)


def _scope_values(scope_id: str) -> dict[str, object]:
    return {
        "scope_id": scope_id,
        "title": scope_id,
        "summary": "gateway test scope",
        "scope_id_search": "gateway test scope",
        "title_search": scope_id,
        "summary_search": "gateway test scope",
        "parent_scope_id": None,
        "version": 1,
    }


@asynccontextmanager
async def _open_with_scope(path: Path, scope_id: str):
    async with SQLiteProfile.open(
        SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), tables=BUILTIN_TABLES + GATEWAY_PERSISTENCE_TABLES
    ) as profile:
        async with profile.database.engine.begin() as connection:
            existing = await connection.scalar(
                select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id == scope_id)
            )
            if existing is None:
                await connection.execute(insert(SCOPES_TABLE).values(**_scope_values(scope_id)))
        yield profile


def test_gateway_replay_blocks_round_trip_idempotently_and_in_order(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "conversation-1")
    early = GatewayReplayBlock("anchor-early", 1, 10, 0, b"\x00R-one\xff", b"opaque-binding", b"meta")
    later = GatewayReplayBlock("anchor-later", 2, 20, 1, "第二条 R".encode(), b"binding-2")

    async def scenario() -> None:
        async with _open_with_scope(path, "scope-a") as profile:
            repository = GatewaySessionRepository()
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, later)
                assert await repository.put_block(connection, identity, early)
                assert not await repository.put_block(connection, identity, early)
                assert await repository.blocks(connection, identity) == (early, later)

    asyncio.run(scenario())


def test_gateway_conversation_partition_isolated_by_scope_and_principal(tmp_path: Path) -> None:
    path = tmp_path / "gateway-isolation.db"
    base = GatewayConversationIdentity("api_key", "client-a", "scope-a", "same-conversation")
    same_conversation_other_scope = GatewayConversationIdentity("api_key", "client-a", "scope-b", "same-conversation")
    same_conversation_other_principal = GatewayConversationIdentity(
        "api_key", "client-b", "scope-a", "same-conversation"
    )
    block = GatewayReplayBlock("anchor", 0, 0, 0, b"private R")

    async def scenario() -> None:
        async with _open_with_scope(path, "scope-a") as profile:
            async with profile.database.engine.begin() as connection:
                await connection.execute(insert(SCOPES_TABLE).values(**_scope_values("scope-b")))
            repository = GatewaySessionRepository()
            async with profile.database.engine.begin() as connection:
                await repository.put_block(connection, base, block)
                assert await repository.blocks(connection, same_conversation_other_scope) == ()
                assert await repository.blocks(connection, same_conversation_other_principal) == ()
                assert await repository.blocks(connection, base) == (block,)

    asyncio.run(scenario())


def test_gateway_replay_anchor_and_order_conflicts_never_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "gateway-conflict.db"
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "conversation-1")
    block = GatewayReplayBlock("anchor", 4, 4, 0, b"original")

    async def scenario() -> None:
        async with _open_with_scope(path, "scope-a") as profile:
            repository = GatewaySessionRepository()
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, block)
                with pytest.raises(StoredPayloadConflictError):
                    await repository.put_block(
                        connection,
                        identity,
                        GatewayReplayBlock("anchor", 4, 4, 0, b"changed"),
                    )
                with pytest.raises(StoredPayloadConflictError):
                    await repository.put_block(
                        connection,
                        identity,
                        GatewayReplayBlock("other-anchor", 4, 5, 0, b"other"),
                    )
                assert await repository.blocks(connection, identity) == (block,)

    asyncio.run(scenario())


def test_gateway_replay_blocks_survive_sqlite_close_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "gateway-reopen.db"
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "conversation-1")
    expected = GatewayReplayBlock("stable-anchor", 7, 3, 2, b"exact\x00bytes", b"binding\x00bytes", b"opaque")

    async def scenario() -> None:
        async with _open_with_scope(path, "scope-a") as first, first.database.engine.begin() as connection:
            await GatewaySessionRepository().put_block(connection, identity, expected)

        async with (
            SQLiteProfile.open(
                SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"),
                tables=BUILTIN_TABLES + GATEWAY_PERSISTENCE_TABLES,
            ) as reopened,
            reopened.database.engine.connect() as connection,
        ):
            assert await GatewaySessionRepository().blocks(connection, identity) == (expected,)

    asyncio.run(scenario())


def test_gateway_replay_write_rolls_back_with_caller_transaction(tmp_path: Path) -> None:
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "rolled-back")
    block = GatewayReplayBlock("anchor", 0, 0, 0, b"must not survive rollback")

    async def scenario() -> None:
        async with _open_with_scope(tmp_path / "rollback.db", "scope-a") as profile:
            repository = GatewaySessionRepository()
            async with profile.database.engine.connect() as connection:
                transaction = await connection.begin()
                await repository.put_block(connection, identity, block)
                await transaction.rollback()
            async with profile.database.engine.connect() as connection:
                assert await repository.blocks(connection, identity) == ()
                assert not await connection.scalar(
                    select(GATEWAY_CONVERSATIONS_TABLE.c.conversation_key).where(
                        GATEWAY_CONVERSATIONS_TABLE.c.conversation_id == "rolled-back"
                    )
                )

    asyncio.run(scenario())


def test_gateway_replay_pages_follow_positions_without_skipping_ties(tmp_path: Path) -> None:
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "paged")
    expected = (
        GatewayReplayBlock("first", 3, 1, 0, b"first"),
        GatewayReplayBlock("second", 1, 1, 0, b"second"),
        GatewayReplayBlock("third", 2, 1, 1, b"third"),
    )
    ordered = (expected[1], expected[0], expected[2])

    async def scenario() -> None:
        async with (
            _open_with_scope(tmp_path / "pages.db", "scope-a") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository = GatewaySessionRepository()
            for block in expected:
                await repository.put_block(connection, identity, block)
            first = await repository.blocks_page(connection, identity, limit=2)
            assert first == ordered[:2]
            last = first[-1]
            cursor = (last.message_position, last.insertion_position, last.ordinal)
            assert await repository.blocks_page(connection, identity, after=cursor, limit=2) == ordered[2:]

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["content", "core_binding", "metadata"])
def test_gateway_replay_rejects_oversized_write_without_breaking_pagination(tmp_path: Path, field: str) -> None:
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "oversized")
    first = GatewayReplayBlock("first", 0, 0, 0, b"first")
    middle = GatewayReplayBlock("middle", 1, 1, 0, b"middle")
    last = GatewayReplayBlock("last", 2, 2, 0, b"last")
    oversized = replace(middle, **{field: b"x" * (1024 * 1024 + 1)})

    async def scenario() -> None:
        async with _open_with_scope(tmp_path / "oversized.db", "scope-a") as profile:
            repository = GatewaySessionRepository()
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, first)
                with pytest.raises(InvalidRepositoryArgumentError) as error:
                    await repository.put_block(connection, identity, oversized)
                assert error.value.field == field
                assert await repository.put_block(connection, identity, last)
            async with profile.database.engine.connect() as connection:
                assert await repository.blocks_page(connection, identity, limit=1) == (first,)
                assert await repository.blocks_page(connection, identity, after=(0, 0, 0), limit=1) == (last,)

    asyncio.run(scenario())


def test_gateway_replay_page_rejects_oversized_stored_payload(tmp_path: Path) -> None:
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "oversized")

    async def scenario() -> None:
        async with (
            _open_with_scope(tmp_path / "oversized.db", "scope-a") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository = GatewaySessionRepository()
            await repository.put_block(connection, identity, GatewayReplayBlock("large", 0, 0, 0, b"original"))
            await connection.execute(
                update(GATEWAY_REPLAY_BLOCKS_TABLE)
                .where(GATEWAY_REPLAY_BLOCKS_TABLE.c.message_anchor == "large")
                .values(content=b"x" * (1024 * 1024 + 1))
            )
            with pytest.raises(InvalidStoredColumnError):
                await repository.blocks_page(connection, identity)

    asyncio.run(scenario())


def test_gateway_replay_page_byte_budget_preserves_continuation(tmp_path: Path) -> None:
    identity = GatewayConversationIdentity("api_key", "client-a", "scope-a", "byte-budget")
    payload = b"x" * (1024 * 1024)

    async def scenario() -> None:
        async with (
            _open_with_scope(tmp_path / "budget.db", "scope-a") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository = GatewaySessionRepository()
            for ordinal in range(3):
                await repository.put_block(
                    connection,
                    identity,
                    GatewayReplayBlock(str(ordinal), ordinal, ordinal, 0, payload, payload, payload),
                )
            first = await repository.blocks_page(connection, identity)
            assert len(first) == 1
            assert first[0].ordinal == 0
            second = await repository.blocks_page(connection, identity, after=(0, 0, 0))
            assert len(second) == 1
            assert second[0].ordinal == 1

    asyncio.run(scenario())
