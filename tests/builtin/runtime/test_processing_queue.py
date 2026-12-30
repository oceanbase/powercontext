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

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import fakeredis
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.processing_intents import BlockedReport, FailureReport
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import (
    ArtifactProcessingQueue,
    InMemoryArtifactProcessingQueue,
    QueuedScope,
)
from powercontext.builtin.runtime.processing_redis_queue import RedisArtifactProcessingQueue
from powercontext.builtin.runtime.processing_schedule import next_attempt_at, retry_delay_seconds, retry_jitter

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None)


@asynccontextmanager
async def _open_queue(kind: str, tmp_path: Path) -> AsyncIterator[Callable[[], ArtifactProcessingQueue]]:
    """Yield a factory of handles on one queue. Handles of a shared queue stand for different nodes."""

    if kind == "memory":
        queue = InMemoryArtifactProcessingQueue()
        yield lambda: queue
        return
    if kind == "redis":
        async with _redis_queue() as handle:
            yield handle
        return
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
    async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
        yield lambda: DatabaseArtifactProcessingQueue(profile.database)


@asynccontextmanager
async def _redis_queue() -> AsyncIterator[Callable[[], ArtifactProcessingQueue]]:
    """Handles on one Redis queue: a real server when POWERCONTEXT_TEST_REDIS_URL names one, otherwise fakeredis."""

    url = os.environ.get("POWERCONTEXT_TEST_REDIS_URL")
    prefix = f"powercontext-test:{uuid4().hex}:"
    handles: list[RedisArtifactProcessingQueue] = []

    def handle() -> ArtifactProcessingQueue:
        handles.append(RedisArtifactProcessingQueue(url or "redis://fake", key_prefix=prefix))
        return handles[-1]

    if url is None:
        server = fakeredis.FakeServer()
        with patch.object(
            Redis, "from_url", lambda *_, **__: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        ):
            try:
                yield handle
            finally:
                for queue in handles:
                    await queue.close()
        return
    client = Redis.from_url(url)
    try:
        yield handle
    finally:
        for queue in handles:
            await queue.close()
        keys = [key async for key in client.scan_iter(match=f"{prefix}*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.mark.parametrize("kind", ["memory", "database"])
def test_queue_pops_oldest_first_and_keeps_the_first_put_of_a_scope(tmp_path, kind) -> None:
    async def scenario() -> None:
        async with _open_queue(kind, tmp_path) as handle:
            queue = handle()
            later = NOW + timedelta(seconds=5)
            await queue.put("memory", [QueuedScope("a", 1), QueuedScope("b", 0)], NOW)
            # A Scope that is already queued keeps its position, time and generation.
            await queue.put("memory", [QueuedScope("a", 2), QueuedScope("c", 0)], later)
            await queue.put("profile", [QueuedScope("a", 7)], later)
            await queue.put("profile", [], later)
            assert await queue.size("memory") == 3

            assert await queue.pop("memory", 2) == (QueuedScope("a", 1, NOW), QueuedScope("b", 0, NOW))
            assert await queue.pop("memory", 5) == (QueuedScope("c", 0, later),)
            assert await queue.pop("memory", 5) == ()
            assert await queue.size("memory") == 0
            # Bindings do not share a queue, and a popped Scope can be put again.
            assert await queue.pop("profile", 1) == (QueuedScope("a", 7, later),)
            await queue.put("memory", [QueuedScope("a", 3)], later)
            assert await queue.pop("memory", 0) == ()
            assert await queue.pop("memory", 1) == (QueuedScope("a", 3, later),)

    asyncio.run(scenario())


def test_redis_queue_pops_oldest_first_and_keeps_one_message_per_generation_of_a_scope(tmp_path) -> None:
    async def scenario() -> None:
        async with _open_queue("redis", tmp_path) as handle:
            queue = handle()
            later = NOW + timedelta(seconds=5)
            await queue.put("memory", [QueuedScope("a", 1), QueuedScope("b", 0)], NOW)
            # The same generation keeps its message, time and position. Another generation is another message,
            # which the claim drops if it is the older one.
            await queue.put("memory", [QueuedScope("a", 1), QueuedScope("a", 2), QueuedScope("c", 0)], later)
            await queue.put("profile", [QueuedScope("a", 7)], later)
            await queue.put("profile", [], later)
            assert await queue.size("memory") == 4

            assert await queue.pop("memory", 2) == (QueuedScope("a", 1, NOW), QueuedScope("b", 0, NOW))
            assert await queue.pop("memory", 5) == (QueuedScope("a", 2, later), QueuedScope("c", 0, later))
            assert await queue.pop("memory", 5) == ()
            assert await queue.size("memory") == 0
            # Bindings do not share a queue, and a popped Scope can be put again. A Scope ID may contain the colon
            # that separates the generation.
            assert await queue.pop("profile", 1) == (QueuedScope("a", 7, later),)
            await queue.put("memory", [QueuedScope("a", 3), QueuedScope("a:b", 3)], later)
            assert await queue.pop("memory", 0) == ()
            assert await queue.pop("memory", 2) == (QueuedScope("a", 3, later), QueuedScope("a:b", 3, later))

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["database", "redis"])
def test_nodes_popping_a_shared_queue_at_once_each_get_different_messages(tmp_path, kind) -> None:
    async def scenario() -> None:
        async with _open_queue(kind, tmp_path) as handle:
            scopes = [f"scope-{index:03d}" for index in range(60)]
            await handle().put("memory", [QueuedScope(scope, 1) for scope in scopes], NOW)

            async def node() -> list[str]:
                queue, taken = handle(), []
                # A node can come away with fewer than it asked for, or with nothing.
                while await queue.size("memory"):
                    taken += [item.scope_id for item in await queue.pop("memory", 4)]
                return taken

            taken = await asyncio.gather(*(node() for _ in range(4)))
            delivered = [scope for node_taken in taken for scope in node_taken]
            assert sorted(delivered) == scopes
            assert await handle().size("memory") == 0

    asyncio.run(scenario())


def test_redis_pause_preserves_a_new_delivery_of_the_same_generation() -> None:
    async def scenario() -> None:
        async with _redis_queue() as handle:
            queue, peer = handle(), handle()
            item = QueuedScope("scope:1", 2)
            later = NOW + timedelta(seconds=1)
            await queue.put("memory", [item], NOW)

            async def check(scopes):
                assert await peer.pop("memory", 1) == (QueuedScope("scope:1", 2, NOW),)
                await peer.put("memory", [item], later)
                return {scopes[0]: True}, NOW

            assert await queue.pop_during_pause("memory", 1, check) == ()
            assert await peer.pop("memory", 1) == (QueuedScope("scope:1", 2, later),)

    asyncio.run(scenario())


def test_redis_pause_bounds_local_cleanup_and_drains_cluster_holds_despite_new_arrivals() -> None:
    async def scenario() -> None:
        async with _redis_queue() as handle:
            queue, peer = handle(), handle()
            later = NOW + timedelta(seconds=1)
            await queue.put("memory", [QueuedScope(scope, 1) for scope in ("a", "b", "c")], NOW)
            await queue.put("memory", [QueuedScope("cluster", 1)], later)

            async def check(scopes):
                await peer.put("memory", [QueuedScope("tail", 1)], later)
                return {scope: scope != "cluster" for scope in scopes}, NOW

            assert await queue.pop_during_pause("memory", 2, check) == ()
            # Only two aged local holds were removed. The cluster hold could not serve a peer.
            assert await peer.pop("memory", 4) == (QueuedScope("c", 1, NOW), QueuedScope("tail", 1, later))

    asyncio.run(scenario())


@pytest.mark.parametrize("held", [False, True], ids=["local-hint", "durable-hold"])
def test_skip_locked_consumer_leaves_fresh_held_work_for_a_healthy_peer(tmp_path, held) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            queue = DatabaseArtifactProcessingQueue(profile.database)
            peer = DatabaseArtifactProcessingQueue(profile.database)
            # Exercise MySQL's pop selection. SQLite does not implement row locks.
            queue._skip_locked = True
            async with profile.database.transaction() as connection:
                now = await database_utc_now(connection)
            await queue.put("memory", [QueuedScope("a", 1), QueuedScope("b", 2)], now)

            async def holds(_connection, scopes):
                return {scope: True for scope in scopes if scope == "a"}

            taken = await queue.pop(
                "memory",
                1,
                held_messages=holds if held else None,
                yield_to_peer=None if held else lambda scope, _generation: scope == "a",
                grace_seconds=60,
            )
            assert taken == (QueuedScope("b", 2, now),)
            assert await peer.pop("memory", 1) == (QueuedScope("a", 1, now),)

    asyncio.run(scenario())


class _OutpacedDatabase(AsyncDatabase):
    """The database of a node that other nodes outpace: they act after each of its transactions."""

    def __init__(self, database: AsyncDatabase, others: Callable[[], Awaitable[None]]) -> None:
        super().__init__(database.engine, owns_engine=False)
        self.others = others

    @asynccontextmanager
    async def transaction(self, *, consistent_snapshot: bool = False) -> AsyncIterator[AsyncConnection]:
        async with super().transaction(consistent_snapshot=consistent_snapshot) as connection:
            yield connection
        await self.others()


def test_a_database_queue_pop_returns_while_faster_nodes_take_every_message_it_reads(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            master, faster = (DatabaseArtifactProcessingQueue(profile.database) for _ in range(2))
            scans = 0

            async def outpace() -> None:
                # A faster node takes every queued message, and the master's next scan fills the queue again.
                nonlocal scans
                await faster.pop("memory", 100)
                scans += 1
                put_at = NOW + timedelta(seconds=scans)
                await master.put("memory", [QueuedScope(f"scope-{scans}-{index}", 1) for index in range(8)], put_at)

            async def idle() -> None:
                pass

            await outpace()
            database = _OutpacedDatabase(profile.database, outpace)
            node = DatabaseArtifactProcessingQueue(database)
            # The node comes away with nothing while messages remain, instead of chasing the faster node.
            async with asyncio.timeout(10):
                assert await node.pop("memory", 4) == ()
            assert await master.size("memory") == 8
            # Once no node outpaces it, its next pop takes the oldest messages.
            database.others = idle
            popped = await node.pop("memory", 4)
            assert [item.scope_id for item in popped] == [f"scope-{scans}-{index}" for index in range(4)]

    asyncio.run(scenario())


def _failure(failures: int) -> FailureReport:
    return FailureReport(
        failures=failures, failed_at=NOW, request_generation=1, error_code="worker_timeout", stage="worker"
    )


def test_failure_backoff_doubles_to_a_cap_with_jitter_fixed_by_scope_and_count() -> None:
    assert all(0.8 <= retry_jitter(f"scope-{index}", count) < 1.2 for index in range(200) for count in (1, 2, 9))
    assert len({retry_jitter(f"scope-{index}", 1) for index in range(200)}) > 150
    assert retry_jitter("scope-a", 3) == retry_jitter("scope-a", 3)

    for failures, nominal in ((1, 30), (2, 60), (3, 120), (6, 960)):
        delay = retry_delay_seconds("scope-a", failures)
        assert nominal * 0.8 <= delay < nominal * 1.2
        assert next_attempt_at(_failure(failures), "scope-a") == NOW + timedelta(seconds=delay)
    assert retry_delay_seconds("scope-a", 7) == retry_delay_seconds("scope-a", 500) == 1800


def test_a_block_is_checked_again_after_the_interval() -> None:
    blocked = BlockedReport(
        blocked_at=NOW,
        request_generation=4,
        block_code="window_attempt_limit",
        stage="topic_memory",
        failure=_failure(2),
    )
    assert next_attempt_at(blocked, "scope-a") == NOW + timedelta(seconds=300)
    assert next_attempt_at(blocked, "scope-a", blocked_check_seconds=10) == NOW + timedelta(seconds=10)
