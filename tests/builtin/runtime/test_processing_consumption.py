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

"""Queue consumption and intent-row claims of the processing Supervisor.

Waiting periods are never slept through: a retry or a recheck is made due by
ageing the stored report, and a Scope that must not run is asserted after
further scans have read its row.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any, cast

import fakeredis
import pytest
from redis.asyncio import Redis
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import (
    ArtifactProcessingClaimLostError,
    ArtifactProcessingLeadershipLostError,
)
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository, FailureReport
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.runtime import artifact_processing as processing
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import InMemoryArtifactProcessingQueue, QueuedScope
from powercontext.builtin.runtime.processing_redis_queue import RedisArtifactProcessingQueue
from powercontext.builtin.sources import SourceCursor
from tests.builtin.runtime.test_processing_scheduler import (
    _elapse,
    _Handle,
    _intent,
    _Launcher,
    _ObservedIntents,
    _profile,
    _request,
    _schedule,
    _wait,
    _wait_scan_finished,
)
from tests.processing_claims import claim_intent, expire_claim

BINDING = "memory-binding"
RETRY_SECONDS = 3600
OTHER_WORKER = "worker-of-another-node"
SUCCESSOR = "worker-of-the-successor"
# Long enough for a healthy Worker to commit on a loaded machine; only a stuck Worker reaches it.
STUCK_TIMEOUT_SECONDS = 1


class _SharedQueue(InMemoryArtifactProcessingQueue):
    """Stands for a queue that several nodes pop: the Supervisors of one test hold the same object."""

    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.largest = 0

    async def put(self, binding_name, items, put_at):
        await super().put(binding_name, items, put_at)
        self.largest = max(self.largest, await self.size(binding_name))


def _supervisor(profile, launcher, **options):
    binding = options.pop("binding", None) or ArtifactProcessingBinding(BINDING, "memory", launcher)
    options.setdefault("lease_mode", "single-process")
    return ArtifactProcessingSupervisor(
        database=profile.database,
        bindings=(binding,),
        scan_interval_seconds=0.01,
        pop_interval_seconds=0.01,
        retry_base_seconds=RETRY_SECONDS,
        retry_cap_seconds=RETRY_SECONDS,
        retry_jitter=lambda *_: 1,
        **options,
    )


async def _expire(database, scope):
    async with database.transaction() as connection:
        await expire_claim(connection, scope, BINDING)


async def _fail(_work):
    raise RuntimeError


def test_node_without_the_term_runs_what_a_shared_queue_holds(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "shared-queue") as profile:
            for scope in ("a", "b"):
                await _request(profile.database, BINDING, scope)
            queue = _SharedQueue()
            hold = asyncio.Event()
            master_launcher = _Launcher(profile.database, gates={"a": hold, "b": hold})
            worker_launcher = _Launcher(profile.database)
            worker_intents = _ObservedIntents()
            async with _supervisor(profile, master_launcher, lease_mode="oceanbase", queue=queue) as master:
                # The master node's only slot is taken; the other Scope waits in the queue.
                await _wait(lambda: len(master_launcher.assignments) == 1)
                async with _supervisor(
                    profile, worker_launcher, lease_mode="oceanbase", queue=queue, intents=worker_intents
                ) as worker:
                    await _wait(lambda: worker.family_status["memory"]["completed"] == 1)
                    assert worker.family_status["memory"]["supervisor_role"] == "standby"
                    assert master.family_status["memory"]["supervisor_role"] == "leader"
                    # It consumed without scanning or putting anything itself.
                    assert worker_intents.request_scans == 0
                    taken = master_launcher.assignments[0].scope_id
                    assert [work.scope_id for work in worker_launcher.assignments] == [
                        scope for scope in ("a", "b") if scope != taken
                    ]
                    hold.set()
                    await _wait(lambda: master.family_status["memory"]["completed"] == 1)
                    assert len(master_launcher.assignments) == 1
            for scope in ("a", "b"):
                row = await _schedule(profile.database, BINDING, scope)
                assert row.handled_generation == 1 and row.claim_token is None

    asyncio.run(scenario())


@pytest.mark.parametrize("shared", [True, False])
def test_removing_a_binding_leaves_a_shared_queue_to_the_other_nodes(tmp_path, shared):
    async def scenario():
        async with _profile(tmp_path, f"remove-shared-{shared}") as profile:
            await _request(profile.database, BINDING, "a")
            queue = _SharedQueue() if shared else InMemoryArtifactProcessingQueue()
            launcher = _Launcher(profile.database, gates={"a": asyncio.Event()})
            async with _supervisor(profile, launcher, queue=queue) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                # The node's only slot is taken, so it cannot pop what another node would.
                await queue.put(BINDING, [QueuedScope("b", 0), QueuedScope("c", 0)], datetime.now(UTC))
                await supervisor.replace_binding(BINDING, None)
                assert await queue.size(BINDING) == (2 if shared else 0)

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["database", "redis"])
def test_nodes_sharing_a_queue_each_run_different_scopes(tmp_path, monkeypatch, kind):
    # Each node has its own client of one fake Redis server.
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        Redis, "from_url", lambda *_, **__: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    )

    async def scenario():
        async with _profile(tmp_path, f"{kind}-queue") as profile:
            scopes = [f"scope-{index}" for index in range(6)]
            for scope in scopes:
                await _request(profile.database, BINDING, scope)
            hold = asyncio.Event()
            launchers = [_Launcher(profile.database, gates=dict.fromkeys(scopes, hold)) for _ in range(2)]

            def node(launcher):
                return _supervisor(
                    profile,
                    launcher,
                    lease_mode="oceanbase",
                    queue=(
                        DatabaseArtifactProcessingQueue(profile.database)
                        if kind == "database"
                        else RedisArtifactProcessingQueue("redis://queue.test")
                    ),
                    binding=ArtifactProcessingBinding(BINDING, "memory", launcher, max_workers=3),
                )

            async with node(launchers[0]) as master, node(launchers[1]) as worker:
                # Each node fills its own Worker slots from the one queue.
                await _wait(lambda: all(len(launcher.assignments) == 3 for launcher in launchers))
                assert master.family_status["memory"]["supervisor_role"] == "leader"
                assert worker.family_status["memory"]["supervisor_role"] == "standby"
                hold.set()
                await _wait(
                    lambda: (
                        master.family_status["memory"]["completed"] + worker.family_status["memory"]["completed"] == 6
                    )
                )
                assert sorted(work.scope_id for launcher in launchers for work in launcher.assignments) == scopes
            for scope in scopes:
                row = await _schedule(profile.database, BINDING, scope)
                assert row.handled_generation == 1 and row.claim_token is None

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["database", "redis"])
def test_leader_catches_up_when_only_a_peer_finishes_a_window(tmp_path, monkeypatch, kind):
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        Redis, "from_url", lambda *_, **__: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    )

    async def scenario():
        async with _profile(tmp_path, f"peer-catchup-{kind}") as profile:
            hold = asyncio.Event()
            leader = _Launcher(profile.database, gates={"busy": hold})

            async def leave_input(work):
                if work.claimed_request_generation == 1:
                    async with profile.database.transaction() as connection:
                        await ArtifactProcessingIntentRepository().acknowledge(
                            connection, work.scope_id, BINDING, 1, claim_token=work.worker_id
                        )
                    return ArtifactProcessingWorkerCompletion()
                return None

            peer = _Launcher(profile.database, on_work=leave_input)

            def node(launcher):
                return _supervisor(
                    profile,
                    launcher,
                    lease_mode="oceanbase",
                    queue=DatabaseArtifactProcessingQueue(profile.database)
                    if kind == "database"
                    else RedisArtifactProcessingQueue("redis://queue.test"),
                    binding=ArtifactProcessingBinding(
                        BINDING,
                        "memory",
                        launcher,
                        automatic_processing_interval=timedelta(hours=1),
                        catchup_interval=timedelta(milliseconds=100),
                    ),
                )

            await _request(profile.database, BINDING, "busy")
            async with node(leader) as master:
                await _wait(lambda: bool(leader.assignments))
                await _request(profile.database, BINDING, "partial")
                async with node(peer) as standby:
                    await _wait(lambda: standby.family_status["memory"]["completed"] == 2)
                    assert master.family_status["memory"]["completed"] == 0
                    assert standby.family_status["memory"]["supervisor_role"] == "standby"
                    assert [(work.scope_id, work.claimed_request_generation) for work in peer.assignments] == [
                        ("partial", 1),
                        ("partial", 2),
                    ]
                    hold.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["database", "redis"])
def test_leader_stops_the_catch_up_when_a_peer_returns_without_progress(tmp_path, monkeypatch, kind):
    """A peer that finds nothing to do must not be re-scheduled at the catch-up rate.

    The leader reads a Scope that leaves the pending round as work a peer handled, and it
    re-admits the Scope so the peer can finish it. A peer whose run found nothing to do leaves
    the Scope dirty, so the leader keeps re-admitting it and the peer runs again. Without an end
    to that catch-up, the peer is re-scheduled at the discovery rate instead of the normal
    interval, and every run starts a Worker that has nothing to do.
    """
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        Redis, "from_url", lambda *_, **__: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    )

    async def scenario():
        async with _profile(tmp_path, f"peer-no-progress-{kind}") as profile:
            hold = asyncio.Event()
            leader = _Launcher(profile.database, gates={"busy": hold})

            async def without_progress(work):
                # The run found nothing to do: the request is acknowledged, the Scope stays dirty.
                async with profile.database.transaction() as connection:
                    await ArtifactProcessingIntentRepository().acknowledge(
                        connection,
                        work.scope_id,
                        BINDING,
                        work.claimed_request_generation,
                        claim_token=work.worker_id,
                    )
                return ArtifactProcessingWorkerCompletion(noop=True)

            peer = _Launcher(profile.database, on_work=without_progress)

            def node(launcher):
                return _supervisor(
                    profile,
                    launcher,
                    lease_mode="oceanbase",
                    queue=DatabaseArtifactProcessingQueue(profile.database)
                    if kind == "database"
                    else RedisArtifactProcessingQueue("redis://queue.test"),
                    binding=ArtifactProcessingBinding(
                        BINDING,
                        "memory",
                        launcher,
                        automatic_processing_interval=timedelta(milliseconds=500),
                        catchup_interval=timedelta(milliseconds=20),
                    ),
                )

            await _request(profile.database, BINDING, "busy")
            await _request(profile.database, BINDING, "stuck")
            async with node(leader):
                # The leader's only Worker slot is taken, so the peer runs the Scope.
                await _wait(lambda: bool(leader.assignments))
                async with node(peer):
                    await _wait(lambda: len(peer.assignments) >= 1)
                    before = len(peer.assignments)
                    await asyncio.sleep(1.5)
                    after = len(peer.assignments)
                    # The normal interval admits the Scope about twice in that window. The catch-up
                    # would admit it on every discovery pass, tens of times.
                    assert after - before <= 15
                    # The Scope is still re-admitted, so its work is not abandoned.
                    assert after - before >= 1
                    hold.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["database", "redis"])
def test_leader_keeps_the_catch_up_after_a_peer_makes_partial_progress(tmp_path, monkeypatch, kind):
    """A peer that consumed part of the work must keep the catch-up enabled.

    A successful partial window reports remaining work, so the clean generation stays behind, but
    the source cursor moved. The leader must read that cursor movement as progress, or the later
    windows of the backlog wait for the full normal interval.
    """
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        Redis, "from_url", lambda *_, **__: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    )

    async def scenario():
        async with _profile(tmp_path, f"peer-partial-progress-{kind}") as profile:
            hold = asyncio.Event()
            leader = _Launcher(profile.database, gates={"busy": hold})
            cursors = SourceCursorRepository()
            generation = 0
            sequence = 0

            async def with_progress(work):
                # The run consumed one window and reports remaining work: the cursor moves while
                # the clean generation stays behind, like a partial Atomic Memory backlog.
                nonlocal generation, sequence
                sequence += 1
                async with profile.database.transaction() as connection:
                    saved = await cursors.save(
                        connection,
                        work.scope_id,
                        BINDING,
                        SourceCursor(sequence=sequence),
                        expected_generation=generation or None,
                    )
                    generation = saved.generation
                    await ArtifactProcessingIntentRepository().acknowledge(
                        connection,
                        work.scope_id,
                        BINDING,
                        work.claimed_request_generation,
                        claim_token=work.worker_id,
                    )
                return ArtifactProcessingWorkerCompletion()

            peer = _Launcher(profile.database, on_work=with_progress)

            def node(launcher):
                return _supervisor(
                    profile,
                    launcher,
                    lease_mode="oceanbase",
                    queue=DatabaseArtifactProcessingQueue(profile.database)
                    if kind == "database"
                    else RedisArtifactProcessingQueue("redis://queue.test"),
                    binding=ArtifactProcessingBinding(
                        BINDING,
                        "memory",
                        launcher,
                        automatic_processing_interval=timedelta(seconds=2),
                        catchup_interval=timedelta(milliseconds=20),
                    ),
                )

            await _request(profile.database, BINDING, "busy")
            await _request(profile.database, BINDING, "partial")
            async with node(leader):
                # The leader's only Worker slot is taken, so the peer runs the Scope.
                await _wait(lambda: bool(leader.assignments))
                async with node(peer):
                    await _wait(lambda: len(peer.assignments) >= 1)
                    before = len(peer.assignments)
                    await asyncio.sleep(1.5)
                    after = len(peer.assignments)
                    # The catch-up admits the Scope on every discovery pass while the backlog is
                    # consumed. The normal interval would admit it once in that window.
                    assert after - before >= 8
                    hold.set()

    asyncio.run(scenario())


class _ClosableQueue(InMemoryArtifactProcessingQueue):
    def __init__(self) -> None:
        super().__init__()
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def test_supervisor_closes_its_queue_when_it_stops(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "queue-close") as profile:
            queue = _ClosableQueue()
            async with _supervisor(profile, _Launcher(profile.database), queue=queue):
                await asyncio.sleep(0.05)
                assert not queue.closed
            assert queue.closed

    asyncio.run(scenario())


def test_term_change_leaves_work_claimed_through_the_database_queue_running(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "database-queue-term") as profile:
            await _request(profile.database, BINDING, "scope")
            gate = asyncio.Event()
            first_launcher = _Launcher(profile.database, gates={"scope": gate})
            first = _supervisor(
                profile,
                first_launcher,
                lease_mode="oceanbase",
                oceanbase_lease_seconds=0.6,
                queue=DatabaseArtifactProcessingQueue(profile.database),
            )
            try:
                await first.start()
                await _wait(lambda: len(first_launcher.assignments) == 1)
                second_launcher = _Launcher(profile.database)
                second_intents = _ObservedIntents()
                # Another process takes the term. The queue is shared, so the claim may belong to a Worker
                # that is still running elsewhere: the new term keeps it.
                async with _supervisor(
                    profile,
                    second_launcher,
                    queue=DatabaseArtifactProcessingQueue(profile.database),
                    intents=second_intents,
                ):
                    await _wait(lambda: first.family_status["memory"]["supervisor_role"] == "standby")
                    await second_intents.more_request_scans()
                    assert not second_launcher.assignments
                    gate.set()
                    await _wait(lambda: first.family_status["memory"]["completed"] == 1)
                    row = await _schedule(profile.database, BINDING, "scope")
                    assert row.handled_generation == 1 and row.report is None and row.claim_token is None
                    assert not second_launcher.assignments and first_launcher.terminated == []
            finally:
                await first.close()

    asyncio.run(scenario())


def test_claim_of_another_node_is_respected_until_it_expires(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "foreign-claim") as profile:
            await _request(profile.database, BINDING, "scope")
            async with profile.database.transaction() as connection:
                await claim_intent(connection, "scope", BINDING, OTHER_WORKER)
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"scope": gate})
            observed = _ObservedIntents()
            # A shared queue: the new term must not assume that earlier claims have no Worker.
            async with _supervisor(profile, launcher, queue=_SharedQueue(), intents=observed) as supervisor:
                await observed.more_request_scans()
                assert not launcher.assignments
                assert supervisor.family_status["memory"]["ready"] == 0
                assert (await _schedule(profile.database, BINDING, "scope")).claim_token == OTHER_WORKER

                await _expire(profile.database, "scope")
                await _wait(lambda: len(launcher.assignments) == 1)
                successor = launcher.assignments[0].worker_id
                assert (await _schedule(profile.database, BINDING, "scope")).claim_token == successor
                # The replaced holder can no longer commit, although it never learned that it was replaced.
                async with profile.database.transaction() as connection:
                    with pytest.raises(ArtifactProcessingClaimLostError):
                        await ArtifactProcessingIntentRepository().require_claim(
                            connection, "scope", BINDING, OTHER_WORKER
                        )
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)

    asyncio.run(scenario())


def test_message_put_before_the_report_changed_is_dropped(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "stale-message") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database)
            supervisor = _supervisor(profile, launcher)
            await supervisor._acquire()
            state = supervisor._families[BINDING]
            intents = ArtifactProcessingIntentRepository()
            try:
                await supervisor._produce(state)
                assert state.queue_size == 1
                # While the message waits, another invocation of the Scope fails and reports.
                async with profile.database.transaction() as connection:
                    await claim_intent(connection, "scope", BINDING, "other-worker")
                async with profile.database.transaction() as connection:
                    await intents.release(
                        connection,
                        "scope",
                        BINDING,
                        "other-worker",
                        report=FailureReport(
                            failures=1,
                            failed_at=await database_utc_now(connection),
                            request_generation=1,
                            error_code="RuntimeError",
                            stage="worker",
                        ),
                    )
                await supervisor._consume(state)
                assert not launcher.assignments and not state.running
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token is None and row.report.failures == 1
                # The next scan decides from the new report: the Scope is in backoff and is not put.
                await supervisor._produce(state)
                await supervisor._consume(state)
                assert not launcher.assignments
            finally:
                await supervisor._lose_leadership()

    asyncio.run(scenario())


def test_produce_keeps_the_queue_within_its_limit(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "queue-limit") as profile:
            scopes = tuple(f"scope-{number}" for number in range(7))
            for scope in scopes:
                await _request(profile.database, BINDING, scope)
            queue = _SharedQueue()
            launcher = _Launcher(profile.database)
            async with _supervisor(profile, launcher, queue=queue, queue_limit=2) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == len(scopes))
            assert queue.largest <= 2
            assert sorted(work.scope_id for work in launcher.assignments) == list(scopes)

    asyncio.run(scenario())


def test_idle_master_node_scans_without_writing(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "idle-scan") as profile:
            await _request(profile.database, BINDING, "scope", requested=False)
            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            binding = ArtifactProcessingBinding(
                BINDING, "memory", launcher, automatic_processing_interval=timedelta(hours=1)
            )
            async with _supervisor(profile, launcher, binding=binding, intents=observed) as supervisor:
                # The first automatic scan admits the Scope; after it nothing is pending or due.
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                await _wait_scan_finished(profile.database, BINDING)
                await observed.more_request_scans()
                statements = []

                def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
                    statements.append(statement.upper())

                engine = profile.database.engine.sync_engine
                event.listen(engine, "before_cursor_execute", capture)
                try:
                    await observed.more_request_scans(5)
                finally:
                    event.remove(engine, "before_cursor_execute", capture)
            assert statements
            assert not [
                sql for sql in statements if any(word in sql for word in ("INSERT", "UPDATE", "DELETE", "REPLACE"))
            ]

    asyncio.run(scenario())


def test_memory_queue_term_clears_the_claims_of_earlier_terms(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "term-clears") as profile:
            await _request(profile.database, BINDING, "scope")
            # Left by a process that is gone: with a queue only it could pop, nothing can be running under it.
            async with profile.database.transaction() as connection:
                await claim_intent(connection, "scope", BINDING, "worker-of-an-earlier-term")
            launcher = _Launcher(profile.database)
            async with _supervisor(profile, launcher) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
            assert (await _intent(profile.database, BINDING, "scope")).handled_generation == 1

    asyncio.run(scenario())


def test_memory_queue_keeps_claims_when_the_same_process_takes_the_term_again(tmp_path):
    class Intents(_ObservedIntents):
        lose_term = False

        async def scan_schedule(self, connection, binding_name, /, **kwargs):
            if self.lose_term:
                self.lose_term = False
                raise ArtifactProcessingLeadershipLostError("global", "holder", 0)
            return await super().scan_schedule(connection, binding_name, **kwargs)

    async def scenario():
        async with _profile(tmp_path, "term-continues") as profile:
            await _request(profile.database, BINDING, "scope")
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"scope": gate})
            intents = Intents()
            async with _supervisor(profile, launcher, intents=intents) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                first_term = supervisor.fence
                intents.lose_term = True
                await _wait(lambda: supervisor.fence is not None and supervisor.fence != first_term)
                await intents.more_request_scans()
                # The Worker of the earlier term is still this process's own: it keeps its claim and its slot.
                assert len(launcher.assignments) == 1 and launcher.terminated == []
                assert supervisor.family_status["memory"]["used_workers"] == 1
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token == launcher.assignments[0].worker_id
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert (await _intent(profile.database, BINDING, "scope")).handled_generation == 1
                assert len(launcher.assignments) == 1

    asyncio.run(scenario())


def test_worker_of_a_replaced_term_is_not_cancelled_and_cannot_commit(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "term-replaced") as profile:
            await _request(profile.database, BINDING, "scope")
            gate = asyncio.Event()
            first_launcher = _Launcher(profile.database, gates={"scope": gate})
            first = _supervisor(profile, first_launcher, lease_mode="oceanbase", oceanbase_lease_seconds=0.6)
            try:
                await first.start()
                await _wait(lambda: len(first_launcher.assignments) == 1)
                second_launcher = _Launcher(profile.database)
                # Another process takes the term. Its memory queue cannot reach the first node's Worker,
                # so it clears the claim and runs the Scope itself.
                async with _supervisor(profile, second_launcher) as second:
                    await _wait(lambda: second.family_status["memory"]["completed"] == 1)
                    await _wait(lambda: first.family_status["memory"]["supervisor_role"] == "standby")
                    assert first_launcher.terminated == []
                    assert first.family_status["memory"]["used_workers"] == 1
                    # The first node's Worker reaches its commit only now, and the claim is no longer its own.
                    gate.set()
                    await _wait(lambda: first.family_status["memory"]["used_workers"] == 0)
                    status = first.family_status["memory"]
                    assert status["completed"] == 0 and status["failed"] == 0
                    # A lost claim is classified as lost leadership, not as an internal error.
                    assert first.processing_observations["memory"].error_counts == ()
                    row = await _schedule(profile.database, BINDING, "scope")
                    assert row.handled_generation == 1 and row.report is None and row.claim_token is None
                    assert len(second_launcher.assignments) == 1
            finally:
                await first.close()

    asyncio.run(scenario())


def test_failure_backoff_survives_a_restart(tmp_path, caplog):
    async def scenario():
        async with _profile(tmp_path, "durable-backoff") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database, on_work=_fail)
            async with _supervisor(profile, launcher) as first:
                await _wait(lambda: first.family_status["memory"]["failed"] == 1)
            observed = _ObservedIntents()
            async with _supervisor(profile, launcher, intents=observed) as second:
                await observed.more_request_scans()
                assert len(launcher.assignments) == 1
                assert second.family_status["memory"]["retry_wait"] == 1
                await _elapse(profile.database, BINDING, "scope", RETRY_SECONDS)
                await _wait(lambda: second.family_status["memory"]["failed"] == 1)
                assert len(launcher.assignments) == 2
            retry_counts = [
                record.retry_count
                for record in caplog.records
                if getattr(record, "scope", None) == "scope" and getattr(record, "stage", None) == "worker"
            ]
            # The new process continues the count that the stopped one stored.
            assert retry_counts == [1, 2]

    asyncio.run(scenario())


def test_block_is_checked_again_only_after_the_interval_or_a_manual_disposition(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "block-recheck") as profile:
            await _request(profile.database, BINDING, "scope")
            checks = 0

            async def check(_connection, _scope, _binding):
                nonlocal checks
                checks += 1
                return ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit")

            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, work_block=check)
            async with _supervisor(
                profile, launcher, binding=binding, intents=observed, blocked_check_seconds=300
            ) as supervisor:
                await _wait(lambda: checks == 1)
                await observed.more_request_scans()
                assert checks == 1 and supervisor.family_status["memory"]["blocked"] == 1
                await _elapse(profile.database, BINDING, "scope", 240)
                await observed.more_request_scans()
                assert checks == 1
                await _elapse(profile.database, BINDING, "scope", 60)
                await _wait(lambda: checks == 2)
                await observed.more_request_scans()
                assert checks == 2

                # A new request does not shorten the interval.
                await _request(profile.database, BINDING, "scope", dirty=False)
                await observed.more_request_scans()
                assert checks == 2
                await _elapse(profile.database, BINDING, "scope", 300)
                await _wait(lambda: checks == 3)
                await observed.more_request_scans()
                assert checks == 3

                # A manual disposition clears the block, and the next scan puts the Scope at once.
                async with profile.database.transaction() as connection:
                    await ArtifactProcessingIntentRepository().lift_block(connection, "scope", BINDING)
                await _wait(lambda: checks == 4)
                await observed.more_request_scans()
                assert checks == 4

                assert not launcher.assignments
                assert supervisor.family_status["memory"]["failed"] == 0
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token is None and row.handled_generation == 0
                assert (row.report.category, row.report.failures, row.report.request_generation) == ("blocked", 0, 2)
            blocked = [r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"]
            # Rechecks of the stored block stay quiet; the block found again after the disposition is reported anew.
            assert len(blocked) == 2

    asyncio.run(scenario())


def test_claim_stays_until_it_expires_when_the_failure_report_cannot_be_written(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    class Intents(_ObservedIntents):
        async def release(self, *args, **kwargs):
            raise OSError

    async def scenario():
        async with _profile(tmp_path, "release-failure") as profile:
            await _request(profile.database, BINDING, "scope")
            launcher = _Launcher(profile.database, on_work=_fail)
            observed = Intents()
            async with _supervisor(profile, launcher, intents=observed) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                await observed.more_request_scans()
                # Ending the claim without the report would let the failed Scope skip its backoff.
                assert len(launcher.assignments) == 1
                assert supervisor.family_status["memory"]["used_workers"] == 0
                row = await _schedule(profile.database, BINDING, "scope")
                assert row.claim_token == launcher.assignments[0].worker_id and row.report is None
                events = [
                    r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.claim_release_failed"
                ]
                assert len(events) == 1 and events[0].scope == "scope"

                await _expire(profile.database, "scope")
                await _wait(lambda: len(launcher.assignments) == 2)

    asyncio.run(scenario())


def test_failure_callback_is_kept_only_while_the_claim_is_held(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "failure-callback") as profile:
            for scope in ("kept", "lost"):
                await _request(profile.database, BINDING, scope)
            intents = ArtifactProcessingIntentRepository()

            async def record_failure(connection, scope, binding, _code):
                # A domain write of the claim holder, made before the intent row is locked.
                await intents.mark_dirty(connection, f"{scope}-evidence", binding)

            gate = asyncio.Event()
            launcher = _Launcher(profile.database, on_work=_fail, gates={"kept": gate, "lost": gate})
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, max_workers=2, work_failure=record_failure)
            async with _supervisor(profile, launcher, binding=binding, queue=_SharedQueue()) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 2)
                # Another node takes one Scope over while its first Worker is still running.
                await _expire(profile.database, "lost")
                async with profile.database.transaction() as connection:
                    await claim_intent(connection, "lost", BINDING, SUCCESSOR)
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["used_workers"] == 0)

                assert await _intent(profile.database, BINDING, "kept-evidence") is not None
                kept = await _schedule(profile.database, BINDING, "kept")
                assert kept.claim_token is None and kept.report.failures == 1
                # The late failure must not touch what the successor's attempt now owns.
                assert await _intent(profile.database, BINDING, "lost-evidence") is None
                lost = await _schedule(profile.database, BINDING, "lost")
                assert lost.claim_token == SUCCESSOR and lost.report is None

    asyncio.run(scenario())


@pytest.mark.parametrize("old_commit", ["before_registration", "after_registration"])
def test_new_term_ends_the_claims_of_plugin_bindings_registered_later(tmp_path, old_commit):
    plugin = "plugin:notes"
    intents = ArtifactProcessingIntentRepository()

    async def commit_as(database, worker_id):
        async with database.transaction() as connection:
            await intents.acknowledge(connection, "scope", plugin, 1, claim_token=worker_id)

    async def scenario():
        async with _profile(tmp_path, "plugin-term") as profile:
            database = profile.database
            await _request(database, plugin, "scope")
            await _request(database, "binding-of-another-group", "scope")
            async with database.transaction() as connection:
                # Left by the previous term, whose Worker may still be running.
                await claim_intent(connection, "scope", plugin, "worker-of-an-earlier-term")
                await claim_intent(connection, "scope", "binding-of-another-group", OTHER_WORKER)
            # The plugin host starts the global Supervisor first and registers the plugin's binding once it loads.
            async with ArtifactProcessingSupervisor(
                database=database, bindings=(), lease_mode="single-process", scan_interval_seconds=0.01
            ) as supervisor:
                await _wait(lambda: supervisor.fence is not None)
                gate = asyncio.Event()
                launcher = _Launcher(database, gates={"scope": gate})
                if old_commit == "after_registration":
                    await supervisor.replace_binding(plugin, ArtifactProcessingBinding(plugin, "notes", launcher))
                    await _wait(lambda: len(launcher.assignments) == 1)
                with pytest.raises(ArtifactProcessingClaimLostError):
                    await commit_as(database, "worker-of-an-earlier-term")
                if old_commit == "before_registration":
                    await supervisor.replace_binding(plugin, ArtifactProcessingBinding(plugin, "notes", launcher))
                gate.set()
                await _wait(lambda: supervisor.family_status["notes"]["completed"] == 1)
                assert len(launcher.assignments) == 1
            assert (await _intent(database, plugin, "scope")).handled_generation == 1
            # A binding of another group keeps its claim.
            assert (await _schedule(database, "binding-of-another-group", "scope")).claim_token == OTHER_WORKER

    asyncio.run(scenario())


class _LingeringLauncher:
    """Each Worker acknowledges its request, then stays alive until released, as one still flushing usage."""

    def __init__(self, database):
        self.database = database
        self.assignments = []
        self.alive = set()
        self.maximum_alive = 0
        self.terminated = []
        self.release = asyncio.Event()

    async def start(self, assignment):
        self.assignments.append(assignment)
        self.alive.add(assignment.worker_id)
        self.maximum_alive = max(self.maximum_alive, len(self.alive))
        return _LingeringHandle(self, assignment)


class _LingeringHandle:
    def __init__(self, launcher, assignment):
        self.launcher = launcher
        self.assignment = assignment

    async def wait(self):
        work = self.assignment
        try:
            async with self.launcher.database.transaction() as connection:
                intents = ArtifactProcessingIntentRepository()
                row = await intents.require_claim(connection, work.scope_id, work.binding_name, work.worker_id)
                await intents.acknowledge(
                    connection,
                    work.scope_id,
                    work.binding_name,
                    work.claimed_request_generation,
                    clean_generation=row.dirty_generation,
                    claim_token=work.worker_id,
                )
            await self.launcher.release.wait()
            return ArtifactProcessingWorkerCompletion()
        finally:
            self.launcher.alive.discard(work.worker_id)

    async def terminate(self):
        self.launcher.terminated.append(self.assignment.worker_id)
        self.launcher.alive.discard(self.assignment.worker_id)


async def _wait_for_replacement_to_drain(supervisor, queue):
    # Discovery may have read the pending row before the replacement claimed it.
    # Let the consumer discard that overlapping hint after acknowledgement.
    await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
    async with asyncio.timeout(5):
        while await queue.size(BINDING) != 0:  # noqa: ASYNC110 - observe the shared queue
            await asyncio.sleep(0.005)


async def _wait_handled(database, scope, generation):
    for _ in range(500):
        if (await _intent(database, BINDING, scope)).handled_generation >= generation:
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"{scope} was not handled up to {generation}")


@pytest.mark.parametrize("end", ["exit", "shutdown"])
def test_worker_that_ended_its_claim_keeps_its_slot_until_it_exits(tmp_path, end):
    async def scenario():
        async with _profile(tmp_path, f"lingering-{end}") as profile:
            database = profile.database
            await _request(database, BINDING, "scope")
            launcher = _LingeringLauncher(database)
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, max_workers=2)
            intents = _ObservedIntents()
            supervisor = _supervisor(profile, launcher, binding=binding, intents=intents)
            await supervisor.start()
            try:
                await _wait(lambda: len(launcher.assignments) == 1)
                await _wait_handled(database, "scope", 1)
                # The Worker acknowledged, which ended its claim, but it has not exited. Newer requests wait for it.
                for _ in range(2):
                    await _request(database, BINDING, "scope")
                    await intents.more_request_scans()
                assert len(launcher.assignments) == 1 and len(launcher.alive) == 1
                assert supervisor.family_status["memory"]["used_workers"] == 1
                if end == "exit":
                    launcher.release.set()
                    # Its exit wakes the scan, and one Worker takes the newer requests.
                    await _wait(lambda: len(launcher.assignments) == 2)
                    await _wait_handled(database, "scope", 3)
                    await _wait(lambda: supervisor.family_status["memory"]["used_workers"] == 0)
                    assert launcher.maximum_alive == 1
            finally:
                await supervisor.close()
            if end == "shutdown":
                assert launcher.terminated == [launcher.assignments[0].worker_id]
            assert launcher.alive == set()

    asyncio.run(scenario())


def test_shared_queue_refills_a_slot_freed_during_discovery(tmp_path):
    async def scenario():
        scanning = asyncio.Event()
        resume = asyncio.Event()

        class SlowDiscovery:
            async def reconcile(self, after_scope_id, limit, *, fence):
                if after_scope_id is None:
                    return "first-page"
                scanning.set()
                await resume.wait()
                return None

        async with _profile(tmp_path, "refill-during-discovery") as profile:
            for scope in ("first", "queued"):
                await _request(profile.database, BINDING, scope)
            queue = _SharedQueue()
            launcher = _LingeringLauncher(profile.database)
            binding = ArtifactProcessingBinding(
                BINDING,
                "memory",
                launcher,
                max_workers=1,
                pending_provider=SlowDiscovery(),
            )
            async with _supervisor(
                profile, launcher, binding=binding, queue=queue, lease_mode="oceanbase"
            ) as supervisor:
                try:
                    await _wait(scanning.is_set)
                    await _wait_handled(profile.database, "first", 1)
                    # Its claim has ended but the Worker still owns the only slot.
                    assert supervisor.family_status["memory"]["used_workers"] == 1
                    assert await queue.size(BINDING) == 1
                    launcher.release.set()
                    # Both Workers must exit before the blocked scan resumes or reaches its timeout.
                    await _wait(lambda: supervisor.family_status["memory"]["completed"] == 2, timeout_seconds=1)
                    assert await queue.size(BINDING) == 0
                    await _wait_handled(profile.database, "queued", 1)
                    assert launcher.maximum_alive == 1
                finally:
                    resume.set()

    asyncio.run(scenario())


def test_leader_keeps_queueing_while_its_local_pop_is_blocked(tmp_path):
    async def scenario():
        blocked = asyncio.Event()
        resume = asyncio.Event()
        queued = asyncio.Event()

        class SlowPop(DatabaseArtifactProcessingQueue):
            stall = False

            async def put(self, binding_name, items, put_at):
                await super().put(binding_name, items, put_at)
                queued.set()

            async def pop(self, binding_name, limit):
                if self.stall:
                    blocked.set()
                    await resume.wait()
                return await super().pop(binding_name, limit)

        async with _profile(tmp_path, "discover-during-pop") as profile:
            queue = SlowPop(profile.database)
            launcher = _Launcher(profile.database)
            async with _supervisor(profile, launcher, queue=queue, lease_mode="oceanbase") as supervisor:
                try:
                    queue.stall = True
                    supervisor.wake(BINDING)
                    await _wait(blocked.is_set)
                    await _request(profile.database, BINDING, "next")
                    supervisor.wake(BINDING)
                    # A different node must be able to claim new work while this consumer is stuck.
                    await _wait(queued.is_set, timeout_seconds=1)
                    assert await queue.size(BINDING) == 1
                    assert not launcher.assignments
                finally:
                    resume.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("drop_first", [False, True])
def test_shared_queue_does_not_reoffer_a_scope_between_local_pop_and_claim(tmp_path, drop_first):
    async def scenario():
        checking = asyncio.Event()
        resume = asyncio.Event()

        async def admit(_connection, scopes):
            if not checking.is_set():
                checking.set()
                await resume.wait()
                if drop_first:
                    return ()
            return scopes

        async with _profile(tmp_path, "claim-in-flight") as profile:
            launcher = _Launcher(profile.database)
            intents = _ObservedIntents()
            queue = _SharedQueue()
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, invocation_scope_filter=admit)
            await _request(profile.database, BINDING, "pending")
            async with _supervisor(profile, launcher, binding=binding, queue=queue, intents=intents) as supervisor:
                try:
                    await _wait(checking.is_set)
                    await _request(profile.database, BINDING, "pending")
                    await intents.more_request_scans()
                    # The pop has already removed the hint. A second hint would compete with the local claim.
                    assert await queue.size(BINDING) == 0
                finally:
                    resume.set()
                # A dropped claim must not pin this Scope, and either way the newer request must survive.
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert [work.claimed_request_generation for work in launcher.assignments] == [2]

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["lease_loss", "replacement", "shutdown"])
def test_shared_queue_stops_inflight_discovery_before_handing_off(tmp_path, end):
    async def scenario():
        scanning = asyncio.Event()
        stopped = asyncio.Event()

        class BlockedDiscovery:
            async def reconcile(self, after_scope_id, limit, *, fence):
                scanning.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

        async with _profile(tmp_path, f"stop-discovery-{end}") as profile:
            launcher = _Launcher(profile.database)
            successor = _Launcher(profile.database)
            await _request(profile.database, BINDING, "pending")
            queue = DatabaseArtifactProcessingQueue(profile.database)
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, pending_provider=BlockedDiscovery())
            supervisor = _supervisor(
                profile, launcher, binding=binding, queue=queue, lease_mode="oceanbase", oceanbase_lease_seconds=0.6
            )
            try:
                await supervisor.start()
                await _wait(scanning.is_set)
                assert not stopped.is_set()
                # The old scan must unwind before its own two-second timeout.
                async with asyncio.timeout(1):
                    if end == "lease_loss":
                        async with profile.database.transaction() as connection:
                            await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "successor")
                        await _wait(lambda: supervisor.fence is None)
                    elif end == "replacement":
                        await supervisor.replace_binding(
                            BINDING, ArtifactProcessingBinding(BINDING, "memory", successor)
                        )
                    else:
                        await supervisor.close()
                    assert stopped.is_set()
                if end == "replacement":
                    await _wait_for_replacement_to_drain(supervisor, queue)
                    assert [work.scope_id for work in successor.assignments] == ["pending"]
                assert not launcher.assignments
                assert await queue.size(BINDING) == 0
            finally:
                await supervisor.close()

    asyncio.run(scenario())


def test_failed_scope_is_retried_while_new_scopes_keep_arriving(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "steady-arrivals") as profile:
            database = profile.database
            for scope in ("failed", *(f"pending-{index:03d}" for index in range(105))):
                await _request(database, BINDING, scope)
            completed = 0
            arriving = True
            retried_while_arriving = None
            attempts = 0

            async def work(assignment):
                nonlocal completed, arriving, retried_while_arriving, attempts
                if assignment.scope_id == "failed":
                    attempts += 1
                    if attempts == 1:
                        raise RuntimeError
                    retried_while_arriving = arriving
                    return None
                # Every completion brings one new Scope, so the queue stays full and each scan page is short of
                # room for more than one: the scan cursor keeps moving forward as long as Scopes keep arriving.
                completed += 1
                if completed >= 250:
                    arriving = False
                if arriving:
                    await _request(database, BINDING, f"new-{completed:03d}")
                return None

            launcher = _Launcher(database, on_work=work)
            async with ArtifactProcessingSupervisor(
                database=database,
                bindings=(ArtifactProcessingBinding(BINDING, "memory", launcher),),
                lease_mode="single-process",
                scan_interval_seconds=0.01,
                pop_interval_seconds=0.01,
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda *_: 1,
            ):
                await _wait(lambda: attempts == 2, timeout_seconds=60)
            assert retried_while_arriving is True

    asyncio.run(scenario())


class _StuckLauncher(_Launcher):
    """Workers of ``stuck`` never finish. Terminating them fails ``failures`` times (``None``: always), or with
    ``allow``, until it is set."""

    def __init__(self, database, failures=None, *, allow=None):
        super().__init__(database, gates={"stuck": asyncio.Event()})
        self.failures = failures
        self.allow = allow
        self.terminations = 0

    async def start(self, assignment):
        await super().start(assignment)
        return _StuckHandle(self, assignment)


class _StuckHandle(_Handle):
    async def terminate(self):
        launcher = self.launcher
        launcher.terminations += 1
        if (
            not launcher.allow.is_set()
            if launcher.allow is not None
            else launcher.failures is None or launcher.terminations <= launcher.failures
        ):
            # The process did not stop.
            raise RuntimeError
        await super().terminate()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
def test_slot_is_freed_once_a_later_termination_confirms_the_exit(tmp_path, persistent, shared):
    async def scenario():
        async with _profile(tmp_path, f"termination-{persistent}") as profile:
            database = profile.database
            for scope in ("stuck", "healthy"):
                await _request(database, BINDING, scope)
            launcher = _StuckLauncher(database, None if persistent else 1)
            binding = ArtifactProcessingBinding(
                BINDING, "memory", launcher, worker_timeout_seconds=STUCK_TIMEOUT_SECONDS
            )
            intents = _ObservedIntents()
            queue = _SharedQueue() if shared else InMemoryArtifactProcessingQueue()
            supervisor = _supervisor(profile, launcher, binding=binding, queue=queue, intents=intents)
            await supervisor.start()
            try:
                if persistent:
                    await _wait(lambda: launcher.terminations >= 3)
                    await intents.more_request_scans()
                    # The process may still be running: it keeps its slot and its claim, and nothing is settled.
                    assert [work.scope_id for work in launcher.assignments] == ["stuck"]
                    row = await _schedule(database, BINDING, "stuck")
                    assert row.claim_token == launcher.assignments[0].worker_id and row.report is None
                    assert supervisor.family_status["memory"]["used_workers"] == 1
                else:
                    await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                    # The second termination confirmed the exit. The timeout is settled once, and the slot is free.
                    assert launcher.terminations == 2
                    assert [work.scope_id for work in launcher.assignments] == ["stuck", "healthy"]
                    row = await _schedule(database, BINDING, "stuck")
                    assert row.claim_token is None and row.report.failures == 1
                    assert supervisor.family_status["memory"]["failed"] == 1
            finally:
                if persistent:
                    with pytest.raises(processing._WorkerTerminationError):
                        await supervisor.close()
                else:
                    await supervisor.close()

    asyncio.run(scenario())


def test_shutdown_ends_the_claim_once_a_retried_termination_confirms_the_exit(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "shutdown-termination") as profile:
            database = profile.database
            await _request(database, BINDING, "stuck")
            launcher = _StuckLauncher(database, 1)
            supervisor = _supervisor(profile, launcher)
            await supervisor.start()
            try:
                await _wait(lambda: len(launcher.assignments) == 1)
            finally:
                await supervisor.close()
            assert launcher.terminations == 2
            # Another node may take the Scope at once. The attempt was stopped, so nothing is reported.
            row = await _schedule(database, BINDING, "stuck")
            assert row.claim_token is None and row.report is None
            assert row.handled_generation == 0

    asyncio.run(scenario())


def test_scan_bookkeeping_stays_bounded_with_a_large_backlog(tmp_path):
    backlog = processing._PENDING_OBSERVATION_LIMIT + 200

    async def scenario():
        async with _profile(tmp_path, "large-backlog") as profile:
            database = profile.database
            intents = _ObservedIntents()
            await _backing_off(database, [f"backing-off-{index:04d}" for index in range(backlog)])
            launcher = _Launcher(database)
            async with _supervisor(profile, launcher, intents=intents) as supervisor:
                state = supervisor._families[BINDING]
                # Several full passes over every backing-off Scope.
                await _wait(lambda: state.scan_round >= 3, timeout_seconds=30)
                assert launcher.assignments == []
                assert supervisor.family_status["memory"]["retry_wait"] == backlog
                assert len(state.pending_round) <= processing._PENDING_OBSERVATION_LIMIT
                assert len(state.pending_observed) <= processing._PENDING_OBSERVATION_LIMIT
                assert len(state.pending_since) <= processing._PENDING_OBSERVATION_LIMIT

    asyncio.run(scenario())


@pytest.mark.parametrize("revocation", ["committed", "failed"])
def test_unbinding_revokes_a_worker_whose_exit_is_unconfirmed(tmp_path, revocation):
    class Intents(ArtifactProcessingIntentRepository):
        async def release(self, connection, scope_id, binding_name, claim_token, /, **kwargs):
            if revocation == "failed":
                # The database is unavailable.
                raise RuntimeError
            return await super().release(connection, scope_id, binding_name, claim_token, **kwargs)

    async def scenario():
        async with _profile(tmp_path, f"unbind-{revocation}") as profile:
            database = profile.database
            await _request(database, BINDING, "stuck")
            launcher = _StuckLauncher(database, None)
            supervisor = _supervisor(profile, launcher, intents=Intents())
            await supervisor.start()
            try:
                await _wait(lambda: len(launcher.assignments) == 1)
                worker = launcher.assignments[0].worker_id
                if revocation == "failed":
                    # The Worker could still commit, so the removal must not be reported as done.
                    with pytest.raises(RuntimeError, match="incomplete"):
                        await supervisor.replace_binding(BINDING, None)
                    assert (await _schedule(database, BINDING, "stuck")).claim_token == worker
                    return
                await supervisor.replace_binding(BINDING, None)
                # The process may still be running, but its claim is gone: it can no longer commit.
                assert (await _schedule(database, BINDING, "stuck")).claim_token is None
                with pytest.raises(ArtifactProcessingClaimLostError):
                    async with database.transaction() as connection:
                        await ArtifactProcessingIntentRepository().acknowledge(
                            connection, "stuck", BINDING, 1, claim_token=worker
                        )
            finally:
                # The child is still on the list of processes to reap.
                with pytest.raises(processing._WorkerTerminationError):
                    await supervisor.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("ordering", ["exit_first", "removal_first", "successor"])
def test_claim_that_unbinding_could_not_end_is_ended_later(tmp_path, ordering):
    class Intents(ArtifactProcessingIntentRepository):
        available = False

        async def release(self, connection, scope_id, binding_name, claim_token, /, **kwargs):
            if not self.available:
                # The database is unavailable.
                raise RuntimeError
            return await super().release(connection, scope_id, binding_name, claim_token, **kwargs)

    async def scenario():
        async with _profile(tmp_path, f"unreleased-{ordering}") as profile:
            database = profile.database
            await _request(database, BINDING, "stuck")
            allow = asyncio.Event()
            launcher = _StuckLauncher(database, allow=allow)
            intents = Intents()
            supervisor = _supervisor(profile, launcher, intents=intents)
            await supervisor.start()
            try:
                await _wait(lambda: len(launcher.assignments) == 1)
                with pytest.raises(RuntimeError, match="incomplete"):
                    await supervisor.replace_binding(BINDING, None)
                if ordering == "removal_first":
                    intents.available = True
                    await supervisor.replace_binding(BINDING, None)
                    allow.set()
                else:
                    # The Worker exits before the binding is removed again.
                    allow.set()
                    await _wait(lambda: supervisor.family_status["memory"]["used_workers"] == 0)
                    if ordering == "successor":
                        # Another node took the Scope over once the claim expired.
                        async with database.transaction() as connection:
                            await expire_claim(connection, "stuck", BINDING)
                            await claim_intent(connection, "stuck", BINDING, SUCCESSOR)
                    intents.available = True
                    await supervisor.replace_binding(BINDING, None)
                if ordering == "successor":
                    assert (await _schedule(database, BINDING, "stuck")).claim_token == SUCCESSOR
                    return
                assert (await _schedule(database, BINDING, "stuck")).claim_token is None
                # Registered again, the binding runs the Scope at once, not after the old claim expires.
                successor = _Launcher(database)
                await supervisor.replace_binding(BINDING, ArtifactProcessingBinding(BINDING, "memory", successor))
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert [work.scope_id for work in successor.assignments] == ["stuck"]
            finally:
                await supervisor.close()

    asyncio.run(scenario())


def test_repeated_control_conflict_is_retried_after_a_short_delay(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "conflict-delay") as profile:
            database = profile.database
            for scope in ("conflicting", "other"):
                await _request(database, BINDING, scope)

            async def work(assignment):
                if assignment.scope_id == "conflicting":
                    return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
                return None

            launcher = _Launcher(database, on_work=work)
            async with _supervisor(profile, launcher) as supervisor:
                await _wait(lambda: any(work.scope_id == "conflicting" for work in launcher.assignments))
                started = asyncio.get_running_loop().time()
                await asyncio.sleep(1)
                elapsed = asyncio.get_running_loop().time() - started
                attempts = sum(work.scope_id == "conflicting" for work in launcher.assignments)
                # At most one attempt per delay, and the conflict did not keep the other Scope from running.
                assert 2 <= attempts <= elapsed / processing._CONTROL_CONFLICT_RETRY_SECONDS + 2
                assert supervisor.family_status["memory"]["completed"] == 1
                row = await _schedule(database, BINDING, "conflicting")
                assert row.report is None and row.handled_generation == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("overlap", ["binding_removal", "reacquisition"])
def test_recovered_worker_is_finalized_once_when_cleanup_overlaps(tmp_path, overlap):
    class Intents(_ObservedIntents):
        lose_term = False

        async def scan_schedule(self, connection, binding_name, /, **kwargs):
            if self.lose_term:
                self.lose_term = False
                raise ArtifactProcessingLeadershipLostError("global", "holder", 0)
            return await super().scan_schedule(connection, binding_name, **kwargs)

    async def scenario():
        async with _profile(tmp_path, f"finalized-once-{overlap}") as profile:
            database = profile.database
            for scope in ("stuck", "healthy"):
                await _request(database, BINDING, scope)
            allow = asyncio.Event()
            launcher = _StuckLauncher(database, allow=allow)
            intents = Intents()
            supervisor = ArtifactProcessingSupervisor(
                database=database,
                bindings=(
                    ArtifactProcessingBinding(
                        BINDING, "memory", launcher, worker_timeout_seconds=STUCK_TIMEOUT_SECONDS
                    ),
                    ArtifactProcessingBinding("idle-binding", "profile", _Launcher(database)),
                ),
                lease_mode="single-process",
                intents=intents,
                scan_interval_seconds=0.01,
                pop_interval_seconds=0.01,
                retry_base_seconds=RETRY_SECONDS,
                retry_cap_seconds=RETRY_SECONDS,
                retry_jitter=lambda *_: 1,
            )
            await supervisor.start()
            try:
                # The timed-out Worker's exit is still unconfirmed when the next termination succeeds, while
                # another binding is removed or the term is lost and taken again.
                await _wait(lambda: launcher.terminations >= 2)
                allow.set()
                if overlap == "binding_removal":
                    await supervisor.replace_binding("idle-binding", None)
                else:
                    intents.lose_term = True
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                status = supervisor.family_status["memory"]
                assert (status["failed"], status["timeouts"], status["used_workers"]) == (1, 1, 0)
                row = await _schedule(database, BINDING, "stuck")
                assert row.claim_token is None and row.report.failures == 1
            finally:
                await supervisor.close()

    asyncio.run(scenario())


def test_orphaned_worker_keeps_counting_after_its_binding_is_registered_again(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "orphan-counts") as profile:
            database = profile.database
            await _request(database, BINDING, "stuck")
            allow = asyncio.Event()
            launcher = _StuckLauncher(database, allow=allow)
            intents = _ObservedIntents()
            binding = ArtifactProcessingBinding(
                BINDING, "memory", launcher, worker_timeout_seconds=STUCK_TIMEOUT_SECONDS
            )
            supervisor = _supervisor(profile, launcher, binding=binding, intents=intents)
            await supervisor.start()
            try:
                await _wait(lambda: launcher.terminations >= 2)
                # A plugin reload: the binding is removed and registered again before the old Worker exits.
                await supervisor.replace_binding(BINDING, None)
                successor = _Launcher(database)
                await supervisor.replace_binding(BINDING, ArtifactProcessingBinding(BINDING, "memory", successor))
                await intents.more_request_scans()
                assert successor.assignments == []
                assert supervisor.family_status["memory"]["used_workers"] == 1
                # Once its exit is confirmed, the pending request runs once.
                allow.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert len(successor.assignments) == 1
                assert supervisor.family_status["memory"]["used_workers"] == 0
            finally:
                await supervisor.close()

    asyncio.run(scenario())


async def _backing_off(database, scopes):
    """Requested Scopes whose last attempt failed and that wait for a retry an hour away."""

    intents = ArtifactProcessingIntentRepository()
    async with database.transaction() as connection:
        now = await database_utc_now(connection)
        for scope in scopes:
            await intents.request(connection, scope, BINDING)
            await claim_intent(connection, scope, BINDING, "failed-worker")
            report = FailureReport(
                failures=1, failed_at=now, request_generation=1, error_code="worker_failed", stage="worker"
            )
            await intents.release(connection, scope, BINDING, "failed-worker", report=report)


def _default_intervals(profile, launcher, **options):
    binding = options.pop("binding", None) or ArtifactProcessingBinding(BINDING, "memory", launcher)
    return ArtifactProcessingSupervisor(
        database=profile.database,
        bindings=(binding,),
        lease_mode="single-process",
        retry_base_seconds=RETRY_SECONDS,
        retry_cap_seconds=RETRY_SECONDS,
        retry_jitter=lambda *_: 1,
        **options,
    )


def test_scan_pages_follow_their_short_delay_with_default_intervals(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "page-delay") as profile:
            await _backing_off(profile.database, [f"waiting-{index:03d}" for index in range(500)])
            await _request(profile.database, BINDING, "ready")
            launcher = _Launcher(profile.database)
            started = asyncio.get_running_loop().time()
            async with _default_intervals(profile, launcher) as supervisor:
                # Six pages without an external notification: each follows the previous one after its delay,
                # not after the one-second scan interval.
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                assert asyncio.get_running_loop().time() - started < 2

    asyncio.run(scenario())


def test_conflict_retry_follows_its_short_delay_with_default_intervals(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "conflict-default-intervals") as profile:
            await _request(profile.database, BINDING, "conflicting")

            async def conflict(_work):
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)

            launcher = _Launcher(profile.database, on_work=conflict)
            async with _default_intervals(profile, launcher):
                await _wait(lambda: len(launcher.assignments) == 1)
                started = asyncio.get_running_loop().time()
                await asyncio.sleep(1.5)
                elapsed = asyncio.get_running_loop().time() - started
                attempts = len(launcher.assignments) - 1
                # About one attempt per conflict delay, not one per scan interval, and no tight loop.
                assert 5 <= attempts <= elapsed / processing._CONTROL_CONFLICT_RETRY_SECONDS + 2

    asyncio.run(scenario())


class _TimedQueue(InMemoryArtifactProcessingQueue):
    def __init__(self) -> None:
        super().__init__()
        self.pops: list[float] = []

    async def pop(self, binding_name, limit):
        self.pops.append(asyncio.get_running_loop().time())
        return await super().pop(binding_name, limit)


def test_pops_follow_their_interval_when_scans_wake_the_node_in_between(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "pop-interval") as profile:
            queue = _TimedQueue()
            launcher = _Launcher(profile.database)
            # Each scan wakes the node shortly before its next pop is due.
            async with _default_intervals(
                profile, launcher, queue=queue, scan_interval_seconds=0.45, pop_interval_seconds=0.5
            ):
                await _wait(lambda: len(queue.pops) >= 4, timeout_seconds=10)
            gaps = [later - earlier for earlier, later in pairwise(queue.pops[:4])]
            # A pop waiting for the wake after the scan would follow the previous one after 0.9 seconds.
            assert max(gaps) < 0.7

    asyncio.run(scenario())


@pytest.mark.parametrize("shared", [False, True])
def test_scan_follows_its_short_delay_once_the_queue_is_popped(tmp_path, shared):
    async def scenario():
        async with _profile(tmp_path, "popped-queue") as profile:
            for index in range(5):
                await _request(profile.database, BINDING, f"blocked-{index}")
            await _request(profile.database, BINDING, "ready")

            async def block(_connection, scope, _binding):
                if scope.startswith("blocked"):
                    return ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit")
                return None

            launcher = _Launcher(profile.database)
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, work_block=block)
            started = asyncio.get_running_loop().time()
            queue = DatabaseArtifactProcessingQueue(profile.database) if shared else None
            # Longer than a scheduling cycle, so the loop waits for the delay instead of finding it already passed.
            async with _default_intervals(
                profile, launcher, binding=binding, queue_limit=1, queue=queue, discovery_page_delay_seconds=0.2
            ) as supervisor:
                # Each message is popped and found blocked. The queue then has room again, so the next page
                # follows its short delay instead of the one-second intervals.
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                assert asyncio.get_running_loop().time() - started < 3
                assert [work.scope_id for work in launcher.assignments] == ["ready"]

    asyncio.run(scenario())


def test_conflict_retry_keeps_its_short_delay_through_an_earlier_scan(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "conflict-earlier-scan") as profile:
            for scope in ("conflicting", "other"):
                await _request(profile.database, BINDING, scope)
            other = asyncio.Event()
            attempts = []

            async def work(assignment):
                if assignment.scope_id != "conflicting":
                    return None
                loop = asyncio.get_running_loop()
                attempts.append(loop.time())
                if len(attempts) > 1:
                    return None
                # The other Scope completes right after, and its completion starts a scan while the claim is held.
                loop.call_later(0.02, other.set)
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)

            launcher = _Launcher(profile.database, on_work=work, gates={"other": other})
            async with _default_intervals(profile, launcher) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 2)
                assert attempts[1] - attempts[0] < 0.5

    asyncio.run(scenario())


def test_conflict_retry_after_a_scan_that_outlasts_its_delay_does_not_wait_for_the_scan_interval(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "conflict-long-scan") as profile:
            await _request(profile.database, BINDING, "conflicting")
            await _backing_off(profile.database, [f"waiting-{index:03d}" for index in range(450)])
            attempts = []

            async def work(assignment):
                attempts.append(asyncio.get_running_loop().time())
                if len(attempts) > 1:
                    return None
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)

            launcher = _Launcher(profile.database, on_work=work)
            # Five pages take longer than the conflict delay, so the delay ends while the scan is on a later page.
            async with _default_intervals(profile, launcher, discovery_page_delay_seconds=0.05) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                # The scan comes back to the Scope once it wraps, not one scan interval after that.
                assert attempts[1] - attempts[0] < 0.8

    asyncio.run(scenario())


def test_failing_scan_on_a_later_page_is_retried_at_its_interval_after_a_conflict_hold_ends(tmp_path, monkeypatch):
    failing = asyncio.Event()
    failed_scans = []
    scan_schedule = ArtifactProcessingIntentRepository.scan_schedule

    async def scan_or_fail(self, connection, binding_name, **options):
        # Only the pages after the first fail, so the scan stays on a later page while the conflict hold ends.
        if failing.is_set() and options["after_sequence"] > 0:
            failed_scans.append(asyncio.get_running_loop().time())
            raise RuntimeError
        return await scan_schedule(self, connection, binding_name, **options)

    monkeypatch.setattr(ArtifactProcessingIntentRepository, "scan_schedule", scan_or_fail)

    async def scenario():
        async with _profile(tmp_path, "conflict-failing-scan") as profile:
            await _request(profile.database, BINDING, "conflicting")
            await _backing_off(profile.database, [f"waiting-{index:03d}" for index in range(450)])

            async def work(_assignment):
                failing.set()
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)

            launcher = _Launcher(profile.database, on_work=work)
            async with _default_intervals(profile, launcher, discovery_page_delay_seconds=0.05):
                await _wait(lambda: failed_scans)
                await asyncio.sleep(1)
                # A failed pass is retried at the scan interval, also once the conflict hold has ended.
                assert len(failed_scans) <= 4

    asyncio.run(scenario())


def test_full_queue_does_not_spin_the_scheduling_loop(tmp_path):
    class Counting(ArtifactProcessingSupervisor):
        cycles = 0

        async def _cycle(self):
            Counting.cycles += 1
            await super()._cycle()

    async def scenario():
        async with _profile(tmp_path, "full-queue") as profile:
            for index in range(3):
                await _request(profile.database, BINDING, f"scope-{index}")
            launcher = _Launcher(profile.database, gates={f"scope-{index}": asyncio.Event() for index in range(3)})
            async with Counting(
                database=profile.database,
                bindings=(ArtifactProcessingBinding(BINDING, "memory", launcher),),
                lease_mode="single-process",
                queue_limit=1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["ready"] == 1 and launcher.assignments)
                Counting.cycles = 0
                await asyncio.sleep(1)
                # The only Worker is busy and the queue is full: the loop waits for its intervals.
                assert Counting.cycles <= 5

    asyncio.run(scenario())


def test_ready_counts_each_queued_scope_once_across_scans(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "ready-count") as profile:
            scopes = [f"scope-{number}" for number in range(5)]
            for scope in scopes:
                await _request(profile.database, BINDING, scope)
            launcher = _Launcher(profile.database, gates={scope: asyncio.Event() for scope in scopes})
            async with _supervisor(profile, launcher, queue_limit=16) as supervisor:
                # One Scope runs on the only Worker; every scan offers the other four again.
                await _wait(lambda: len(launcher.assignments) == 1 and supervisor.family_status["memory"]["ready"] == 4)
                samples = []
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    samples.append(supervisor.family_status["memory"]["ready"])
                assert set(samples) == {4}
                for gate in launcher.gates.values():
                    gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == len(scopes))

    asyncio.run(scenario())


def test_replace_binding_completes_when_discovery_times_out_in_cleanup(tmp_path):
    async def scenario():
        in_cleanup = asyncio.Event()
        release_cleanup = asyncio.Event()
        rescanned = asyncio.Event()

        class SlowProvider:
            async def reconcile(self, after_scope_id, limit, *, fence):
                assert fence is not None and limit > 0 and after_scope_id is None
                if in_cleanup.is_set():
                    rescanned.set()
                    return None
                try:
                    await asyncio.Event().wait()
                finally:
                    in_cleanup.set()
                    await release_cleanup.wait()

        async with _profile(tmp_path, "replace-during-timeout-cleanup") as profile:
            original = _Launcher(profile.database)
            replacement = _Launcher(profile.database)
            queue = DatabaseArtifactProcessingQueue(profile.database)
            binding = ArtifactProcessingBinding(BINDING, "memory", original, pending_provider=SlowProvider())
            supervisor = _supervisor(
                profile,
                original,
                binding=binding,
                queue=queue,
                lease_mode="oceanbase",
                oceanbase_lease_seconds=1.2,
                discovery_timeout_seconds=0.05,
            )
            await _request(profile.database, BINDING, "pending")
            try:
                starter = asyncio.create_task(supervisor.start())
                await asyncio.wait_for(in_cleanup.wait(), timeout=2.0)
                replacing = asyncio.create_task(
                    supervisor.replace_binding(BINDING, ArtifactProcessingBinding(BINDING, "memory", replacement))
                )
                await asyncio.sleep(0.02)
                release_cleanup.set()
                await asyncio.wait_for(starter, timeout=2.0)
                await asyncio.wait_for(replacing, timeout=2.0)
                await _wait_for_replacement_to_drain(supervisor, queue)
                assert [work.scope_id for work in replacement.assignments] == ["pending"]
                assert not rescanned.is_set()
                assert not original.assignments
                assert await queue.size(BINDING) == 0
            finally:
                release_cleanup.set()
                await asyncio.wait_for(supervisor.close(), timeout=4.0)

    asyncio.run(scenario())


class _FakeQueueResult:
    def __init__(self, rows=(), rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount

    def all(self):
        return list(self._rows)


class _ScriptedQueueConnection:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[tuple[str, str]] = []
        self.dialect = type("_Dialect", (), {"name": "mysql"})()

    async def execute(self, statement):
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.calls.append(("execute", sql))
        action = self.steps.pop(0)
        if isinstance(action, BaseException):
            raise action
        return action

    async def scalar(self, statement):
        sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.calls.append(("scalar", sql))
        action = self.steps.pop(0)
        if isinstance(action, BaseException):
            raise action
        return action


class _ScriptedQueueDatabase:
    def __init__(self, connections):
        self._connections = list(connections)
        self.engine = type("_Engine", (), {"dialect": type("_Dialect", (), {"name": "mysql"})()})()

    def transaction(self):
        conn = self._connections.pop(0)

        class _Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *_):
                return False

        return _Tx()


def test_skip_locked_pop_avoids_widening_on_short_queues():
    now = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)

    async def scenario():
        empty_conn = _ScriptedQueueConnection([_FakeQueueResult(()), None])
        partial_conn = _ScriptedQueueConnection([_FakeQueueResult([("a", 1, now)]), None, _FakeQueueResult(rowcount=1)])
        full_conn = _ScriptedQueueConnection([
            _FakeQueueResult([("a", 1, now), ("b", 2, now)]),
            _FakeQueueResult(rowcount=2),
        ])
        widened_conn = _ScriptedQueueConnection([
            _FakeQueueResult(()),
            1,
            _FakeQueueResult([("c", 3, now)]),
            None,
            _FakeQueueResult(rowcount=1),
        ])
        db = cast(Any, _ScriptedQueueDatabase([empty_conn, partial_conn, full_conn, widened_conn]))
        queue = DatabaseArtifactProcessingQueue(db)

        assert await queue.pop(BINDING, 2) == ()
        assert [kind for kind, _ in empty_conn.calls] == ["execute", "scalar"]

        assert await queue.pop(BINDING, 2) == (QueuedScope("a", 1, now),)
        assert [kind for kind, _ in partial_conn.calls] == ["execute", "scalar", "execute"]

        assert await queue.pop(BINDING, 2) == (QueuedScope("a", 1, now), QueuedScope("b", 2, now))
        assert [kind for kind, _ in full_conn.calls] == ["execute", "execute"]

        assert await queue.pop(BINDING, 2) == (QueuedScope("c", 3, now),)
        assert [kind for kind, _ in widened_conn.calls] == ["execute", "scalar", "execute", "scalar", "execute"]

    asyncio.run(scenario())


def test_skip_locked_pop_falls_back_on_unsupported_mysql_and_propagates_other_errors(tmp_path):
    now = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)

    async def scenario():
        async with _profile(tmp_path, "skip-locked-fallback") as profile:
            fallback_queue = DatabaseArtifactProcessingQueue(profile.database)
            fallback_queue._skip_locked = True
            await fallback_queue.put(BINDING, [QueuedScope("s1", 1)], now)

            unsupported = DBAPIError(
                "SELECT ... SKIP LOCKED", {}, Exception(1235, "This version does not support SKIP LOCKED")
            )
            orig_execute = profile.database.transaction
            calls = 0

            class _InjectingDb:
                engine = fallback_queue._database.engine

                def transaction(self):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        conn = _ScriptedQueueConnection([unsupported])
                        return _ScriptedQueueDatabase([conn]).transaction()
                    return orig_execute()

            fallback_queue._database = cast(Any, _InjectingDb())
            popped = await fallback_queue.pop(BINDING, 1)
            assert len(popped) == 1 and popped[0].scope_id == "s1"
            assert not fallback_queue._skip_locked

        lock_timeout = DBAPIError("SELECT", {}, Exception(1205, "Lock wait timeout exceeded"))
        failing_db = cast(Any, _ScriptedQueueDatabase([_ScriptedQueueConnection([lock_timeout])]))
        with pytest.raises(DBAPIError):
            await DatabaseArtifactProcessingQueue(failing_db).pop(BINDING, 1)

        invalidated = DBAPIError("SELECT", {}, Exception(1064, "syntax"), connection_invalidated=True)
        inv_db = cast(Any, _ScriptedQueueDatabase([_ScriptedQueueConnection([invalidated])]))
        with pytest.raises(DBAPIError):
            await DatabaseArtifactProcessingQueue(inv_db).pop(BINDING, 1)

    asyncio.run(scenario())
