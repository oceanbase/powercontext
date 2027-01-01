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

"""Opt-in checks of processing nodes on one real OceanBase database.

Set POWERCONTEXT_TEST_OCEANBASE_URL to a disposable OceanBase MySQL tenant
with database create/drop rights. In one case two separate processes each run
a real Supervisor on a shared queue; their Worker is a stand-in that only
acknowledges its request. It runs on the database-table queue, and on the
Redis queue when POWERCONTEXT_TEST_REDIS_URL names a real Redis server. In the
others, several connections put and pop the queue table at once. Each case
creates and drops its own database, and the Redis case its own keys. The Redis
case disconnects only the nodes' own connections.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections import Counter
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_QUEUE_TABLE, BUILTIN_TABLES
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import QueuedScope
from tests.e2e.processing_queue_node import BINDING
from tests.processing_claims import expire_claim

# Generous on purpose: a slow machine must not turn a wait into a failure.
_TIMEOUT_SECONDS = 180


@pytest.fixture
def oceanbase_url():
    configured = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not configured:
        pytest.skip("requires a dedicated real OceanBase MySQL tenant")
    name = f"pc_nodes_{uuid4().hex}"

    async def execute(statement):
        async with (
            OceanBaseProfile.open(OceanBaseConfig(url=SecretStr(configured)), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            version = str((await connection.exec_driver_sql("SELECT VERSION()")).scalar_one())
            assert "oceanbase" in version.lower(), "requires real OceanBase, not a compatible substitute"
            await connection.exec_driver_sql(statement)

    asyncio.run(execute(f"CREATE DATABASE `{name}`"))
    try:
        yield make_url(configured).set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(execute(f"DROP DATABASE `{name}`"))


class _SharedRedis(NamedTuple):
    """The Redis server of the nodes: a client of the test's own, the queue's key, and the nodes' connection name."""

    client: Any
    key: str
    client_name: str


@pytest.fixture(params=["database", "redis"])
def shared_queue(request):
    """The node options of one shared queue, and the Redis server when the queue is on Redis."""

    if request.param == "database":
        yield [], None
        return
    url = os.environ.get("POWERCONTEXT_TEST_REDIS_URL")
    if not url:
        pytest.skip("requires a real Redis server")
    import redis

    prefix, client_name = f"powercontext-test:{uuid4().hex}:", f"powercontext-test-{uuid4().hex}"
    # Every node connection carries the name, so that the test disconnects the nodes and no other client. The client
    # takes the first client_name in a URL, so the generated name replaces any the URL already has.
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "client_name"]
    nodes_url = urlunsplit(parts._replace(query=urlencode([*query, ("client_name", client_name)])))
    client = redis.Redis.from_url(url, decode_responses=True)
    try:
        yield (
            ["--redis-url", nodes_url, "--redis-prefix", prefix],
            _SharedRedis(client, f"{prefix}{BINDING}", client_name),
        )
    finally:
        keys = list(client.scan_iter(match=f"{prefix}*"))
        if keys:
            client.delete(*keys)
        client.close()


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait(condition, describe):
    deadline = time.monotonic() + _TIMEOUT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, describe()
        time.sleep(0.2)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX signals")
def test_two_processes_share_a_queue_and_one_takes_over_an_expired_claim(oceanbase_url, shared_queue, tmp_path):  # noqa: C901
    events_path, hold_marker, pause_marker = tmp_path / "events.jsonl", tmp_path / "hold", tmp_path / "pause"
    hold_marker.touch()
    pause_marker.touch()
    node_options, redis_server = shared_queue
    intents = ArtifactProcessingIntentRepository()

    async def database(action, tables=()):
        config = OceanBaseConfig(url=SecretStr(oceanbase_url))
        async with (
            OceanBaseProfile.open(config, tables=tables) as profile,
            profile.database.transaction() as connection,
        ):
            return await action(connection)

    async def request(connection, scopes):
        for scope in scopes:
            await intents.request(connection, scope, BINDING)

    async def schedules(connection, scopes):
        return {scope: await intents.schedule(connection, scope, BINDING) for scope in scopes}

    def rows(scopes):
        return asyncio.run(database(lambda connection: schedules(connection, scopes)))

    def handled(scopes):
        return all(row.handled_generation == row.requested_generation for row in rows(scopes).values())

    def started(scope=None):
        return [e for e in _events(events_path) if e["event"] == "started" and scope in (None, e["scope"])]

    # Create the tables before either node starts.
    asyncio.run(database(lambda connection: request(connection, ()), BUILTIN_TABLES))
    logs, processes = {}, {}
    try:
        for node in ("one", "two"):
            logs[node] = (tmp_path / f"{node}.log").open("w+")
            processes[node] = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("processing_queue_node.py")),
                    "--url",
                    oceanbase_url,
                    "--node",
                    node,
                    "--events",
                    str(events_path),
                    "--hold",
                    "held",
                    str(hold_marker),
                    "--hold",
                    "paused-",
                    str(pause_marker),
                    *node_options,
                ],
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                stdin=subprocess.DEVNULL,
                stdout=logs[node],
                stderr=subprocess.STDOUT,
            )

        def output():
            return "\n".join(f"== {node}\n{(tmp_path / f'{node}.log').read_text()}" for node in logs)

        def alive(nodes):
            assert all(processes[node].poll() is None for node in nodes), output()
            return True

        _wait(
            lambda: (
                alive(processes)
                and {e["node"] for e in _events(events_path) if e["event"] == "ready"} == {"one", "two"}
            ),
            output,
        )

        # Both nodes run Scopes from the one queue, and no Scope runs twice.
        scopes = [f"scope-{index:02d}" for index in range(24)]
        asyncio.run(database(lambda connection: request(connection, scopes)))
        _wait(lambda: alive(processes) and handled(scopes), output)
        runs = Counter(event["scope"] for event in started())
        assert runs == dict.fromkeys(scopes, 1), runs
        assert {event["node"] for event in started()} == {"one", "two"}
        assert all(row.claim_token is None for row in rows(scopes).values())

        if redis_server is not None:
            # Paused Scopes fill every Worker slot, so that new work stays queued.
            paused = [f"paused-{index}" for index in range(4)]
            asyncio.run(database(lambda connection: request(connection, paused)))
            _wait(lambda: alive(processes) and {event["scope"] for event in started()} >= set(paused), output)
            again = [f"again-{index:02d}" for index in range(8)]
            asyncio.run(database(lambda connection: request(connection, again)))

            def queued():
                members = redis_server.client.zrange(redis_server.key, 0, -1)
                return {member.rpartition(":")[0] for member in members}

            _wait(lambda: alive(processes) and queued() >= set(again), output)

            # The nodes lose their Redis connections, and the queued messages are lost.
            nodes = [c["id"] for c in redis_server.client.client_list() if c["name"] == redis_server.client_name]
            assert nodes
            for client_id in nodes:
                redis_server.client.client_kill_filter(_id=client_id)
            assert redis_server.client.delete(redis_server.key) == 1
            pause_marker.unlink()

            # The master puts the lost messages again, and each Scope still runs once.
            _wait(lambda: alive(processes) and handled(paused + again), output)
            runs = Counter(event["scope"] for event in started())
            assert runs == dict.fromkeys(scopes + paused + again, 1), runs

        # A node dies while it holds a claim.
        asyncio.run(database(lambda connection: request(connection, ["held"])))
        _wait(lambda: alive(processes) and started("held"), output)
        (holder,) = (event["node"] for event in started("held"))
        survivor = "two" if holder == "one" else "one"
        token = rows(["held"])["held"].claim_token
        assert token is not None
        processes[holder].send_signal(signal.SIGKILL)
        processes[holder].wait(timeout=30)
        hold_marker.unlink()

        # The survivor keeps working, as the master node if the dead node was it, and leaves the dead
        # node's claim alone until it expires: the pending Scope is in every scan that put "after".
        asyncio.run(database(lambda connection: request(connection, ["after"])))
        _wait(lambda: alive([survivor]) and handled(["after"]), output)
        held = rows(["held"])["held"]
        assert held.claim_token == token and held.handled_generation == 0
        assert len(started("held")) == 1

        asyncio.run(database(lambda connection: expire_claim(connection, "held", BINDING)))
        _wait(lambda: alive([survivor]) and handled(["held"]), output)
        assert [event["node"] for event in started("held")] == [holder, survivor]
        assert rows(["held"])["held"].claim_token is None

        processes[survivor].send_signal(signal.SIGTERM)
        assert processes[survivor].wait(timeout=60) == 0, output()
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        for log in logs.values():
            log.close()


def test_pop_takes_the_oldest_available_messages_while_the_head_is_locked(oceanbase_url):
    async def scenario():
        config = OceanBaseConfig(url=SecretStr(oceanbase_url))
        table = ARTIFACT_PROCESSING_QUEUE_TABLE
        async with OceanBaseProfile.open(config, tables=(table,)) as profile:
            queue = DatabaseArtifactProcessingQueue(profile.database)
            start = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
            later = start + timedelta(seconds=1)
            await queue.put(BINDING, [QueuedScope("a", 1), QueuedScope("b", 2)], start)
            await queue.put(BINDING, [QueuedScope("d", 4), QueuedScope("c", 3)], later)
            await queue.put("other", [QueuedScope("b", 5)], start)

            async with profile.database.transaction() as connection:
                assert (
                    await connection.scalar(
                        select(table.c.scope_id)
                        .where(table.c.binding_name == BINDING, table.c.scope_id == "a")
                        .with_for_update()
                    )
                    == "a"
                )
                # A concurrent pop must make progress without waiting for the holder to release "a".
                async with asyncio.timeout(10):
                    assert await queue.pop(BINDING, 1) == (QueuedScope("b", 2, start),)
                    assert await queue.pop(BINDING, 2) == (QueuedScope("c", 3, later), QueuedScope("d", 4, later))
                    assert await queue.pop(BINDING, 1) == ()

            assert await queue.pop(BINDING, 2) == (QueuedScope("a", 1, start),)
            assert await queue.size(BINDING) == 0
            assert await queue.pop("other", 1) == (QueuedScope("b", 5, start),)

    asyncio.run(scenario())


async def _put_again(master, scopes, put_at):
    """Put every Scope again in shuffled pages of 100, as a master's scans of a backlog do."""

    for _ in range(5):
        shuffled = random.sample(scopes, len(scopes))
        for index in range(0, len(shuffled), 100):
            await master.put(BINDING, [QueuedScope(scope, 1) for scope in shuffled[index : index + 100]], put_at)
        put_at += timedelta(seconds=1)


async def _pop_until(node, done):
    while not done.done():
        if not await node.pop(BINDING, 8):
            await asyncio.sleep(0.01)


async def _drain(node):
    taken = []
    # Reading the same head, a node can come away with fewer than it asked for, or with nothing.
    while await node.size(BINDING):
        taken += [item.scope_id for item in await node.pop(BINDING, 8)]
    return taken


def test_nodes_pop_a_backlog_that_the_master_puts_again_and_each_message_goes_to_one_node(oceanbase_url):
    scopes = [f"scope-{index:03d}" for index in range(200)]
    start = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)

    async def scenario():
        config = OceanBaseConfig(url=SecretStr(oceanbase_url))
        async with AsyncExitStack() as stack:
            profiles = [
                await stack.enter_async_context(
                    OceanBaseProfile.open(config, tables=(ARTIFACT_PROCESSING_QUEUE_TABLE,))
                )
                for _ in range(5)
            ]
            master, *nodes = (DatabaseArtifactProcessingQueue(profile.database) for profile in profiles)
            # Older pages hold larger ids, so the nodes delete in an order unlike the key order.
            for offset, index in enumerate(range(len(scopes) - 10, -1, -10)):
                page = [QueuedScope(scope, 1) for scope in scopes[index : index + 10]]
                await master.put(BINDING, page, start + timedelta(seconds=offset))

            # Four nodes pop while the master puts every Scope again. Neither side fails.
            putting = asyncio.ensure_future(_put_again(master, scopes, start + timedelta(minutes=1)))
            await asyncio.gather(putting, *(_pop_until(node, putting) for node in nodes))

            # The nodes drain the rest, and each message goes to one node.
            left = await master.size(BINDING)
            taken = [scope for node_taken in await asyncio.gather(*map(_drain, nodes)) for scope in node_taken]
            assert len(taken) == len(set(taken)) == left

    asyncio.run(scenario())


def test_dropped_database_connections_defer_and_resume_an_unfinished_claim(oceanbase_url, tmp_path):
    """Interrupt only this Supervisor's TCP connections, including the Worker's acknowledgement."""
    from contextlib import suppress

    from powercontext.builtin.persistence.tables import (
        ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
        ARTIFACT_PROCESSING_INTENTS_TABLE,
        ARTIFACT_PROCESSING_LEASES_TABLE,
        ARTIFACT_PROCESSING_SEQUENCES_TABLE,
    )
    from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
    from tests.e2e.processing_queue_node import _Launcher

    url = make_url(oceanbase_url)

    async def scenario():
        blocked = False
        writers = set()

        async def pump(reader, writer):
            with suppress(ConnectionError):
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
            writer.close()

        async def forward(reader, writer):
            if blocked:
                writer.close()
                return
            peer, outbound = await asyncio.open_connection(url.host, url.port)
            writers.update((writer, outbound))
            try:
                await asyncio.gather(pump(reader, outbound), pump(peer, writer))
            finally:
                writers.difference_update((writer, outbound))

        marker, events = tmp_path / "hold", tmp_path / "events.jsonl"
        marker.touch()
        intents = ArtifactProcessingIntentRepository()
        async with (
            asyncio.timeout(_TIMEOUT_SECONDS),
            await asyncio.start_server(forward, "127.0.0.1", 0) as proxy,
            OceanBaseProfile.open(
                OceanBaseConfig(url=SecretStr(oceanbase_url)),
                tables=(
                    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
                    ARTIFACT_PROCESSING_INTENTS_TABLE,
                    ARTIFACT_PROCESSING_LEASES_TABLE,
                    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
                    ARTIFACT_PROCESSING_QUEUE_TABLE,
                ),
            ) as direct,
        ):
            async with direct.database.transaction() as connection:
                await intents.request(connection, "interrupted", BINDING)
            local = url.set(host="127.0.0.1", port=proxy.sockets[0].getsockname()[1])
            async with (
                OceanBaseProfile.open_existing(
                    OceanBaseConfig(url=SecretStr(local.render_as_string(hide_password=False))), tables=()
                ) as profile,
                ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=(
                        ArtifactProcessingBinding(
                            BINDING, "memory", _Launcher(profile.database, "node", events, [("", marker)])
                        ),
                    ),
                    lease_mode="oceanbase",
                    queue=DatabaseArtifactProcessingQueue(profile.database),
                    scan_interval_seconds=0.2,
                    pop_interval_seconds=0.2,
                ) as supervisor,
            ):
                while not events.exists() or not _events(events):  # noqa: ASYNC110 - observe held invocation
                    await asyncio.sleep(0.05)
                blocked = True
                for writer in list(writers):
                    writer.transport.abort()
                marker.unlink()
                while supervisor.family_status["memory"]["used_workers"]:  # noqa: ASYNC110 - observe Worker exit
                    await asyncio.sleep(0.05)
                async with direct.database.transaction() as connection:
                    held = await intents.schedule(connection, "interrupted", BINDING)
                    assert held is not None
                    assert held.claim_token and not held.handled_generation and held.report is None
                blocked = False
                while supervisor.family_status["memory"]["completed"] != 1:  # noqa: ASYNC110 - observe durable completion
                    await asyncio.sleep(0.05)
                assert supervisor.family_status["memory"]["failed"] == 0
                assert [item["event"] for item in _events(events)] == ["started", "started", "done"]
                async with direct.database.transaction() as connection:
                    row = await intents.schedule(connection, "interrupted", BINDING)
                    assert row is not None
                    assert row.handled_generation == row.requested_generation == 1
                    assert row.claim_token is None and row.report is None and row.report_generation == 1

    asyncio.run(scenario())
