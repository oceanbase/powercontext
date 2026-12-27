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
from sqlalchemy import select, update

from powercontext.builtin.persistence.errors import (
    InvalidRepositoryArgumentError,
    InvalidStoredColumnError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.gateway_sessions import (
    GatewayReplayBlock,
    GatewaySessionRepository,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import (
    GATEWAY_CONVERSATIONS_TABLE,
    GATEWAY_PERSISTENCE_TABLES,
    GATEWAY_REPLAY_BLOCKS_TABLE,
)
from powercontext.server.gateway_epochs import EpochConflict, EpochSpec, EpochStore, Session


@asynccontextmanager
async def _open(path: Path):
    async with SQLiteProfile.open(
        SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"), tables=GATEWAY_PERSISTENCE_TABLES
    ) as profile:
        yield profile


async def _acquire(profile, identity):
    store = EpochStore(profile.database, clock=lambda: 1000)
    epoch = await store.open(
        identity, EpochSpec(establishment_reference="first", expires_at=2000, compatibility="chat")
    )
    execution = await store.acquire(identity, epoch.handle, epoch.version, "writer")
    return GatewaySessionRepository(store, storage_key=b"k" * 32), execution


def test_gateway_replay_blocks_round_trip_idempotently_and_in_order(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    identity = Session("deployment", "api_key:client-a", "scope-a", "conversation-1")
    early = GatewayReplayBlock("anchor-early", 1, 10, 0, b"\x00R-one\xff", b"opaque-binding", b"meta")
    later = GatewayReplayBlock("anchor-later", 2, 20, 1, "第二条 R".encode(), b"binding-2")

    async def scenario() -> None:
        async with _open(path) as profile:
            repository, execution = await _acquire(profile, identity)
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, execution, later)
                assert await repository.put_block(connection, identity, execution, early)
                assert not await repository.put_block(connection, identity, execution, early)
                assert await repository.blocks(connection, identity, execution.handle) == (early, later)

    asyncio.run(scenario())


def test_gateway_conversation_partition_isolated_by_scope_and_principal(tmp_path: Path) -> None:
    path = tmp_path / "gateway-isolation.db"
    base = Session("deployment", "api_key:client-a", "scope-a", "same-conversation")
    others = [
        replace(base, scope="scope-b"),
        replace(base, principal="api_key:client-b"),
        replace(base, deployment="other"),
        replace(base, conversation="other"),
    ]
    block = GatewayReplayBlock("anchor", 0, 0, 0, b"private R")

    async def scenario() -> None:
        async with _open(path) as profile:
            repository, execution = await _acquire(profile, base)
            async with profile.database.engine.begin() as connection:
                await repository.put_block(connection, base, execution, block)
                for other in others:
                    with pytest.raises(EpochConflict):
                        await repository.blocks(connection, other, execution.handle)
                    with pytest.raises(EpochConflict):
                        await repository.put_block(connection, other, execution, block)
                assert await repository.blocks(connection, base, execution.handle) == (block,)

    asyncio.run(scenario())


def test_gateway_replay_anchor_and_order_conflicts_never_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "gateway-conflict.db"
    identity = Session("deployment", "api_key:client-a", "scope-a", "conversation-1")
    block = GatewayReplayBlock("anchor", 4, 4, 0, b"original")

    async def scenario() -> None:
        async with _open(path) as profile:
            repository, execution = await _acquire(profile, identity)
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, execution, block)
                with pytest.raises(StoredPayloadConflictError):
                    await repository.put_block(
                        connection,
                        identity,
                        execution,
                        GatewayReplayBlock("anchor", 4, 4, 0, b"changed"),
                    )
                with pytest.raises(StoredPayloadConflictError):
                    await repository.put_block(
                        connection,
                        identity,
                        execution,
                        GatewayReplayBlock("other-anchor", 4, 5, 0, b"other"),
                    )
                assert await repository.blocks(connection, identity, execution.handle) == (block,)

    asyncio.run(scenario())


def test_gateway_replay_blocks_survive_sqlite_close_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "gateway-reopen.db"
    identity = Session("deployment", "api_key:client-a", "scope-a", "conversation-1")
    expected = GatewayReplayBlock("stable-anchor", 7, 3, 2, b"exact\x00bytes", b"binding\x00bytes", b"opaque")

    async def scenario() -> None:
        async with _open(path) as first, first.database.engine.begin() as connection:
            repository, execution = await _acquire(first, identity)
            await repository.put_block(connection, identity, execution, expected)

        async with (
            SQLiteProfile.open(
                SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"),
                tables=GATEWAY_PERSISTENCE_TABLES,
            ) as reopened,
            reopened.database.engine.connect() as connection,
        ):
            restarted = EpochStore(reopened.database, clock=lambda: 1000)
            await restarted.initialize()
            assert await GatewaySessionRepository(restarted, storage_key=b"k" * 32).blocks(
                connection, identity, execution.handle
            ) == (expected,)

    asyncio.run(scenario())


def test_gateway_replay_write_rolls_back_with_caller_transaction(tmp_path: Path) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "rolled-back")
    block = GatewayReplayBlock("anchor", 0, 0, 0, b"must not survive rollback")

    async def scenario() -> None:
        async with _open(tmp_path / "rollback.db") as profile:
            repository, execution = await _acquire(profile, identity)
            async with profile.database.engine.connect() as connection:
                transaction = await connection.begin()
                await repository.put_block(connection, identity, execution, block)
                await transaction.rollback()
            async with profile.database.engine.connect() as connection:
                assert await repository.blocks(connection, identity, execution.handle) == ()
                assert (
                    await connection.scalar(
                        select(GATEWAY_CONVERSATIONS_TABLE.c.snapshot_revision).where(
                            GATEWAY_CONVERSATIONS_TABLE.c.handle == execution.handle
                        )
                    )
                    == 0
                )

    asyncio.run(scenario())


def test_replay_repository_rejects_unpageable_positions(tmp_path: Path) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "cursor")
    edge = GatewayReplayBlock("edge", 0, 0, 2**31 - 1, b"edge")
    following = GatewayReplayBlock("next", 1, 1, 0, b"next")

    async def scenario() -> None:
        async with _open(tmp_path / "cursor.db") as profile:
            repository, execution = await _acquire(profile, identity)
            async with profile.database.transaction() as conn:
                for field, overflow in (("insertion_position", 2**31), ("message_position", 2**63), ("ordinal", 2**63)):
                    with pytest.raises(InvalidRepositoryArgumentError):
                        await repository.put_block(conn, identity, execution, replace(edge, **{field: overflow}))
                assert await repository.put_block(conn, identity, execution, edge)
                assert await repository.put_block(conn, identity, execution, following)
                (first,) = await repository.blocks_page(conn, identity, execution.handle, limit=1)
                assert first == edge
                cursor = (first.message_position, first.insertion_position, first.ordinal)
                assert await repository.blocks_page(conn, identity, execution.handle, after=cursor) == (following,)
                with pytest.raises(InvalidRepositoryArgumentError):
                    await repository.blocks_page(conn, identity, execution.handle, after=(0, 2**31, 0))

    asyncio.run(scenario())


def test_gateway_replay_pages_follow_positions_without_skipping_ties(tmp_path: Path) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "paged")
    expected = (
        GatewayReplayBlock("first", 3, 1, 0, b"first"),
        GatewayReplayBlock("second", 1, 1, 0, b"second"),
        GatewayReplayBlock("third", 2, 1, 1, b"third"),
    )
    ordered = (expected[1], expected[0], expected[2])

    async def scenario() -> None:
        async with (
            _open(tmp_path / "pages.db") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository, execution = await _acquire(profile, identity)
            for block in expected:
                await repository.put_block(connection, identity, execution, block)
            first = await repository.blocks_page(connection, identity, execution.handle, limit=2)
            assert first == ordered[:2]
            last = first[-1]
            cursor = (last.message_position, last.insertion_position, last.ordinal)
            assert (
                await repository.blocks_page(connection, identity, execution.handle, after=cursor, limit=2)
                == ordered[2:]
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["content", "core_binding", "metadata"])
def test_gateway_replay_rejects_oversized_write_without_breaking_pagination(tmp_path: Path, field: str) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "oversized")
    first = GatewayReplayBlock("first", 0, 0, 0, b"first")
    middle = GatewayReplayBlock("middle", 1, 1, 0, b"middle")
    last = GatewayReplayBlock("last", 2, 2, 0, b"last")
    oversized = replace(middle, **{field: b"x" * (1024 * 1024 + 1)})

    async def scenario() -> None:
        async with _open(tmp_path / "oversized.db") as profile:
            repository, execution = await _acquire(profile, identity)
            async with profile.database.engine.begin() as connection:
                assert await repository.put_block(connection, identity, execution, first)
                with pytest.raises(InvalidRepositoryArgumentError) as error:
                    await repository.put_block(connection, identity, execution, oversized)
                assert error.value.field == field
                assert await repository.put_block(connection, identity, execution, last)
            async with profile.database.engine.connect() as connection:
                assert await repository.blocks_page(connection, identity, execution.handle, limit=1) == (first,)
                assert await repository.blocks_page(
                    connection, identity, execution.handle, after=(0, 0, 0), limit=1
                ) == (last,)

    asyncio.run(scenario())


def test_gateway_replay_page_rejects_oversized_stored_payload(tmp_path: Path) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "oversized")

    async def scenario() -> None:
        async with (
            _open(tmp_path / "oversized.db") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository, execution = await _acquire(profile, identity)
            await repository.put_block(
                connection, identity, execution, GatewayReplayBlock("large", 0, 0, 0, b"original")
            )
            await connection.execute(
                update(GATEWAY_REPLAY_BLOCKS_TABLE)
                .where(GATEWAY_REPLAY_BLOCKS_TABLE.c.message_anchor == "large")
                .values(content=b"x" * (1024 * 1024 + 1))
            )
            with pytest.raises(InvalidStoredColumnError):
                await repository.blocks_page(connection, identity, execution.handle)

    asyncio.run(scenario())


def test_gateway_replay_page_byte_budget_preserves_continuation(tmp_path: Path) -> None:
    identity = Session("deployment", "api_key:client-a", "scope-a", "byte-budget")
    payload = b"x" * (1024 * 1024)

    async def scenario() -> None:
        async with (
            _open(tmp_path / "budget.db") as profile,
            profile.database.engine.begin() as connection,
        ):
            repository, execution = await _acquire(profile, identity)
            for ordinal in range(3):
                await repository.put_block(
                    connection,
                    identity,
                    execution,
                    GatewayReplayBlock(str(ordinal), ordinal, ordinal, 0, payload, payload, payload),
                )
            first = await repository.blocks_page(connection, identity, execution.handle)
            assert len(first) == 1
            assert first[0].ordinal == 0
            second = await repository.blocks_page(connection, identity, execution.handle, after=(0, 0, 0))
            assert len(second) == 1
            assert second[0].ordinal == 1

    asyncio.run(scenario())


def test_epoch_transition_fences_late_replay_and_allows_anchor_reuse(tmp_path):
    async def scenario():
        async with _open(tmp_path / "transition.db") as profile:
            session = Session("deployment", "api_key:client", "scope", "a" * 600)
            repo, first = await _acquire(profile, session)
            store = repo.epochs
            block = GatewayReplayBlock("same", 0, 0, 0, b"first")
            async with profile.database.transaction() as conn:
                assert await repo.put_block(conn, session, first, block)
                assert not await repo.put_block(conn, session, first, block)
                assert await conn.scalar(select(GATEWAY_CONVERSATIONS_TABLE.c.snapshot_revision)) == 1
            await store.advance(session, first, "failed")
            second = await store.transition(
                session,
                first.handle,
                first.version,
                "change",
                EpochSpec(establishment_reference="second", expires_at=2000, compatibility="chat"),
            )
            current = await store.acquire(session, second.handle, second.version, "new")
            async with profile.database.transaction() as conn:
                with pytest.raises(EpochConflict):
                    await repo.put_block(conn, session, first, replace(block, message_anchor="late", ordinal=1))
                with pytest.raises(EpochConflict):
                    await repo.blocks_page(conn, session, first.handle)
                assert await repo.blocks(conn, session, current.handle) == ()
                assert await repo.put_block(conn, session, current, replace(block, content=b"second"))
            columns = GATEWAY_CONVERSATIONS_TABLE.c
            snapshot = select(columns.version, columns.snapshot_revision).where(columns.handle == current.handle)
            async with profile.database.transaction() as conn:
                history = await repo.blocks(conn, session, current.handle)
                assert history == (replace(block, content=b"second"),)
                before = (await conn.execute(snapshot)).one()
                assert before == (current.version, 1)

            # A delayed E1 write must leave the committed E2 history and both counters intact.
            async with profile.database.transaction() as conn:
                with pytest.raises(EpochConflict):
                    await repo.put_block(conn, session, first, replace(block, message_anchor="late", ordinal=1))
            async with profile.database.transaction() as conn:
                assert await repo.blocks(conn, session, current.handle) == history
                assert (await conn.execute(snapshot)).one() == before

            await store.advance(session, current, "sending")
            async with profile.database.transaction() as conn:
                with pytest.raises(EpochConflict):
                    await repo.put_block(conn, session, current, replace(block, message_anchor="late", ordinal=2))
                assert await repo.blocks(conn, session, current.handle) == (replace(block, content=b"second"),)

    asyncio.run(scenario())


def test_reacquired_epoch_rejects_old_execution_and_cleans_up_blocks(tmp_path):
    async def scenario():
        async with _open(tmp_path / "reacquire.db") as profile:
            now = 1000
            store = EpochStore(profile.database, clock=lambda: now)
            session = Session("deployment", "api_key:client", "scope", "conversation")
            repo = GatewaySessionRepository(store, storage_key=b"k" * 32)
            epoch = await store.open(
                session, EpochSpec(establishment_reference="first", expires_at=2000, compatibility="chat")
            )
            first = await store.acquire(session, epoch.handle, epoch.version, "writer")
            await store.advance(session, first, "failed")
            current = await store.acquire(session, epoch.handle, first.version, "writer")
            block = GatewayReplayBlock("anchor", 0, 0, 0, b"current")
            async with profile.database.transaction() as conn:
                with pytest.raises(EpochConflict):
                    await repo.put_block(conn, session, first, replace(block, content=b"stale"))
                assert await repo.put_block(conn, session, current, block)
                assert await conn.scalar(select(GATEWAY_CONVERSATIONS_TABLE.c.snapshot_revision)) == 1
            await store.advance(session, current, "failed")
            now = 2000 + 86400
            assert await store.cleanup() == 1
            async with profile.database.transaction() as conn:
                assert await conn.scalar(select(GATEWAY_REPLAY_BLOCKS_TABLE.c.epoch_handle)) is None

    asyncio.run(scenario())


def test_encrypted_replay_authenticates_payload_and_position(tmp_path):
    async def scenario():
        identity = Session("deployment", "api_key:client-a", "scope-a", "protected")
        block = GatewayReplayBlock("anchor", 0, 2, 1, b"private recalled text", b"private binding", b"expiry metadata")
        async with _open(tmp_path / "protected.db") as profile:
            repo, execution = await _acquire(profile, identity)
            table = GATEWAY_REPLAY_BLOCKS_TABLE
            async with profile.database.engine.begin() as connection:
                await repo.put_block(connection, identity, execution, block)
                row = (await connection.execute(select(table))).mappings().one()
                for secret in (block.content, block.core_binding, block.metadata):
                    assert secret not in row["content"]
                assert row["core_binding"] is None and row["metadata"] is None
                wrong = GatewaySessionRepository(repo.epochs, storage_key=b"w" * 32)
                with pytest.raises(InvalidStoredColumnError):
                    await wrong.blocks(connection, identity, execution.handle)
                with pytest.raises(InvalidStoredColumnError):
                    await wrong.put_block(connection, identity, execution, block)
                assert await repo.blocks_page(connection, identity, execution.handle) == (block,)
                sealed = row["content"]
                for payload, position in (
                    (sealed, 3),
                    (sealed[:-1] + bytes([sealed[-1] ^ 1]), 2),
                    (block.content, 2),
                ):
                    await connection.execute(update(table).values(content=payload, message_position=position))
                    with pytest.raises(InvalidStoredColumnError):
                        await repo.blocks_page(connection, identity, execution.handle)

    asyncio.run(scenario())


def test_caller_owned_transition_rolls_back_then_replays_without_replacing_successor(tmp_path):
    async def scenario():
        async with _open(tmp_path / "handoff.db") as profile:
            session = Session("deployment", "api_key:client", "scope", "conversation")
            repo, first = await _acquire(profile, session)
            store = repo.epochs
            block = GatewayReplayBlock("anchor", 0, 0, 0, b"old")
            async with profile.database.transaction() as conn:
                await repo.put_block(conn, session, first, block)
            await store.advance(session, first, "failed")
            spec = EpochSpec(establishment_reference="second", expires_at=2000, compatibility="chat")
            args = (session, first.handle, first.version, "handoff", spec)
            with pytest.raises(RuntimeError, match="handoff aborted"):
                async with profile.database.transaction() as conn:
                    successor, created = await store.transition_in_transaction(conn, *args)
                    assert created and await repo.blocks(conn, session, successor.handle) == ()
                    raise RuntimeError("handoff aborted")  # noqa: TRY003
            async with profile.database.transaction() as conn:
                assert await repo.blocks(conn, session, first.handle) == (block,)
                successor, created = await store.transition_in_transaction(conn, *args)
                assert created
            current = await store.acquire(session, successor.handle, successor.version, "next")
            new_block = replace(block, content=b"new")
            async with profile.database.transaction() as conn:
                assert await repo.put_block(conn, session, current, new_block)
            async with profile.database.transaction() as conn:
                recovered, created = await store.transition_in_transaction(conn, *args)
                assert not created and recovered.handle == successor.handle
                assert await repo.blocks(conn, session, recovered.handle) == (new_block,)

    asyncio.run(scenario())


def test_tool_claim_race_reconciliation_and_bounded_expiry(tmp_path: Path) -> None:
    from powercontext.builtin.persistence.gateway_tools import ToolConflict, ToolIdentity, ToolReceipts
    from powercontext.builtin.persistence.tables import GATEWAY_TOOL_CALLS_TABLE as tools

    async def scenario() -> None:
        path = tmp_path / "claims.db"
        now = 1000
        session = Session("deployment", "service:host", "scope", "conversation")
        async with _open(path) as first, _open(path) as second:
            store = EpochStore(first.database, clock=lambda: now)
            peer = EpochStore(second.database, clock=lambda: now)
            peer.generation = store.generation
            epoch = await store.open(
                session, EpochSpec(establishment_reference="start", expires_at=100000, compatibility="chat")
            )
            journals = [ToolReceipts(server, b"k" * 32) for server in (store, peer)]
            keys = [ToolIdentity.bind(session, "thread", str(i), "call", "a" * 64) for i in range(3)]
            claims = await asyncio.gather(*(j.lookup(session, epoch.handle, keys[0], claim=True) for j in journals))
            assert sorted(c["state"] for c in claims) == ["claimed", "pending"]
            owner = next(c["owner"] for c in claims if c["state"] == "claimed")
            receipt = next(c["receipt"] for c in claims if c["state"] == "pending")
            result = {"success": True, "text": "verified-effect"}
            journal = journals[0]
            async with first.database.transaction() as conn:
                await journal.reconcile(conn, keys[0], receipt, result)
                assert b"verified-effect" not in await conn.scalar(select(tools.c.result))
            with pytest.raises(ToolConflict):
                await journal.complete(session, epoch.handle, keys[0], owner, {"success": False})
            assert (await journals[1].lookup(session, epoch.handle, keys[0], claim=True))["result"] == result
            await journal.lookup(session, epoch.handle, keys[1], claim=True)
            claim = await journal.lookup(session, epoch.handle, keys[2], claim=True)
            await journal.complete(session, epoch.handle, keys[2], claim["owner"], result)
            assert await store.cleanup() == 0
            now += 86400
            assert await store.cleanup(limit=1) == 1
            assert await store.cleanup(limit=1) == 1
            assert await store.cleanup() == 0
            assert (await journal.lookup(session, epoch.handle, keys[0], claim=False))["state"] == "absent"
            assert (await journal.lookup(session, epoch.handle, keys[1], claim=True))["state"] == "pending"
            with pytest.raises(ToolConflict):
                await journal.complete(session, epoch.handle, keys[0], owner, result)

    asyncio.run(scenario())


def test_expired_epoch_accepts_only_owned_tool_completion(tmp_path: Path) -> None:
    from powercontext.builtin.persistence.gateway_tools import ToolConflict, ToolIdentity, ToolReceipts

    async def scenario():
        now = 1000
        session = Session("deployment", "service:host", "scope", "conversation")
        async with _open(tmp_path / "expiry.db") as profile:
            store = EpochStore(profile.database, clock=lambda: now)
            journal = ToolReceipts(store, b"k" * 32)
            epoch = await store.open(
                session, EpochSpec(establishment_reference="first", expires_at=1001, compatibility="chat")
            )
            key = ToolIdentity.bind(session, "thread", "turn", "call", "a" * 64)
            owner = (await journal.lookup(session, epoch.handle, key, claim=True))["owner"]
            now = 1001
            with pytest.raises(EpochConflict):
                await journal.lookup(session, epoch.handle, key, claim=True)
            with pytest.raises(ToolConflict):
                await journal.complete(session, epoch.handle, key, "wrong", {"success": True})
            await journal.complete(session, epoch.handle, key, owner, {"success": True})
            successor = await store.open(
                session, EpochSpec(establishment_reference="next", expires_at=2000, compatibility="chat")
            )
            assert (await journal.lookup(session, successor.handle, key, claim=True))["result"] == {"success": True}

    asyncio.run(scenario())


def test_compaction_ticket_expires_while_waiting_for_writer(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256
    from types import SimpleNamespace

    from sqlalchemy import event

    from powercontext.builtin.runtime.context_bindings import BindingCodec, ContextBindingError
    from powercontext.server import gateway_compaction as compaction

    now = datetime.now(UTC)
    monkeypatch.setattr(
        compaction, "datetime", SimpleNamespace(now=lambda tz: now, fromtimestamp=datetime.fromtimestamp)
    )

    async def scenario():
        nonlocal now
        path = tmp_path / "ticket.db"
        async with _open(path) as first, _open(path) as other:
            store = EpochStore(first.database, clock=lambda: now.timestamp())
            session = Session("deployment", "service:host", "scope", "conversation", store.generation)
            spec = EpochSpec(
                establishment_reference="first", expires_at=int(now.timestamp()) + 3600, compatibility="chat"
            )
            epoch = await store.open(session, spec)
            runtime = SimpleNamespace(context_binding_codec=BindingCodec(), primary_database=first.database)
            state = SimpleNamespace(application=runtime, gateway_epoch_store=store)
            request = SimpleNamespace(app=SimpleNamespace(state=state))
            command = compaction._Snapshot(
                scope_id="scope",
                conversation_id="conversation",
                generation=store.generation,
                handle=epoch.handle,
                history_digest="a" * 64,
            )

            async def prepare():
                snapshot = await compaction._operate(request, session, command, b"k" * 32)
                return compaction._Adopt(
                    **command.model_dump(),
                    ticket=snapshot["ticket"],
                    summary_digest=sha256(b"summary").hexdigest(),
                    adopted_history=[{"role": "assistant", "content": "summary"}],
                )

            async def adopt(body):
                return await compaction._operate(request, session, body, b"k" * 32)

            body = await prepare()
            waiting = asyncio.Event()

            @event.listens_for(first.database.engine.sync_engine, "before_cursor_execute")
            def observe(conn, cursor, statement, parameters, context, executemany):
                if statement.startswith("UPDATE pc_gateway_conversations"):
                    waiting.set()

            async with other.database.transaction() as connection:
                await connection.exec_driver_sql("BEGIN IMMEDIATE")
                pending = asyncio.create_task(adopt(body))
                await asyncio.wait_for(waiting.wait(), 3)
                now += timedelta(minutes=6)
            with pytest.raises(ContextBindingError, match="expired"):
                await pending
            assert (await store.resolve(session, handle=epoch.handle)).handle == epoch.handle
            valid = await prepare()
            successor = await adopt(valid)
            now += timedelta(minutes=6)
            assert await adopt(valid) == successor

    asyncio.run(scenario())
