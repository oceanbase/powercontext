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

"""Supervisor recovery through the intent, database queue and spawned Worker boundaries."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from datetime import timedelta

import pytest
from sqlalchemy.exc import DisconnectionError

from powercontext.builtin.dependency_outcomes import AdmissionDenial, DependencyFailureKind
from powercontext.builtin.inference.recovery import DependencyInterrupted, preflight
from powercontext.builtin.persistence.dependency_recovery import report as report_dependency
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository, FailureReport
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import QueuedScope
from powercontext.builtin.runtime.recovery import RecoveryController
from tests.builtin.runtime.test_cluster_recovery import _controller
from tests.builtin.runtime.test_processing_consumption import BINDING, _supervisor
from tests.builtin.runtime.test_processing_queue import _redis_queue
from tests.builtin.runtime.test_processing_scheduler import (
    _Launcher,
    _ObservedIntents,
    _profile,
    _request,
    _schedule,
    _wait,
)
from tests.processing_claims import claim_intent


class _Health:
    paused = False

    def blocked(self, family, *, local, capability, stage):
        return self.paused and local and capability == "generation" and stage == "global"


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_interruption_preserves_prior_business_retry_and_pending_request(tmp_path, queue_kind):
    async def scenario():
        async with _profile(tmp_path, "dependencies") as profile:
            db = profile.database
            await _request(db, BINDING, "a")
            health = _Health()
            intents = _ObservedIntents()
            async with db.transaction() as connection:
                await claim_intent(connection, "a", BINDING, "previous")
                report = FailureReport(
                    failures=2,
                    failed_at=await database_utc_now(connection) - timedelta(days=1),
                    request_generation=1,
                    error_code="scope_error",
                    stage="worker",
                )
                await intents.release(connection, "a", BINDING, "previous", report=report)

            async def interrupted(work):
                if work.scope_id == "a" and len(launcher.assignments) == 1:
                    health.paused = True
                    raise DependencyInterrupted(
                        DependencyFailureKind.SERVER_ERROR, capability="generation", stage="global"
                    )

            launcher = _Launcher(db, on_work=interrupted)
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            async with _supervisor(
                profile, launcher, intents=intents, recovery=health, queue=queue, queue_limit=1
            ) as sup:
                # Discovery can scan while the interrupted Worker still holds the claim.
                await _wait(lambda: health.paused and not sup.family_status["memory"]["used_workers"])
                await intents.more_request_scans()
                pending = await _schedule(db, BINDING, "a")
                assert pending.claim_token is None and pending.handled_generation == 0
                assert pending.report == report and pending.report_generation == 1
                assert len(launcher.assignments) == 1 and sup.family_status["memory"]["failed"] == 0
                # An unrelated job can use the single queue slot during backoff.
                await _request(db, BINDING, "b")
                await _wait(lambda: sup.family_status["memory"]["completed"] == 1)
                health.paused = False
                await _wait(lambda: sup.family_status["memory"]["completed"] == 2)
                assert [a.scope_id for a in launcher.assignments] == ["a", "b", "a"]
                assert (await _schedule(db, BINDING, "a")).handled_generation == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_recovery_shares_one_slot_with_backlog_before_the_scan_wraps(tmp_path, queue_kind):
    async def scenario():
        async with _profile(tmp_path, "recovery-fairness") as profile:
            db = profile.database
            intents = _ObservedIntents()
            async with db.transaction() as connection:
                for i in range(40):
                    await intents.request(connection, f"{i:02}", BINDING)
            health = _Health()
            health.paused = True
            resume = asyncio.Event()
            stop = asyncio.Event()

            async def interrupted(work):
                if work.scope_id in {"00", "01", "02"} and health.paused:
                    raise DependencyInterrupted(AdmissionDenial.PAUSED, capability="generation", stage="global")

            launcher = _Launcher(db, gates={"03": resume, "12": stop}, on_work=interrupted)
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            async with _supervisor(profile, launcher, recovery=health, queue=queue, queue_limit=6) as sup:
                await _wait(lambda: (BINDING, "03") in launcher.active)
                # A peer has meanwhile failed the first deferred Scope for a business reason.
                async with db.transaction() as connection:
                    await claim_intent(connection, "00", BINDING, "peer")
                    report = FailureReport(
                        failures=1,
                        failed_at=await database_utc_now(connection),
                        request_generation=1,
                        error_code="scope_error",
                        stage="worker",
                    )
                    await intents.release(connection, "00", BINDING, "peer", report=report)
                health.paused = False
                resume.set()
                await _wait(lambda: (BINDING, "12") in launcher.active)
                starts = [a.scope_id for a in launcher.assignments]
                assert starts.count("00") == 1
                assert (await _schedule(db, BINDING, "00")).report == report
                assert starts.count("01") == starts.count("02") == 2
                assert starts.index("02", 3) > starts.index("01", 3) + 1
                assert sup.family_status["memory"]["failed"] == 0
                for scope in ("01", "02"):
                    row = await _schedule(db, BINDING, scope)
                    assert row.handled_generation == row.requested_generation == 1 and row.report is None
                stop.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_paused_and_recovered_backlogs_refill_in_batches(tmp_path, queue_kind):
    class Outage:
        paused = True

        def blocked(self, family, *, local, capability, stage):
            return self.paused and capability == "generation" and stage == "global"

    async def scenario():
        async with _profile(tmp_path, "refill") as profile:
            db = profile.database
            health = Outage()
            intents = _ObservedIntents()
            async with db.transaction() as connection:
                for i in range(48):
                    await intents.request(connection, f"{i:03}", BINDING)

            resume = asyncio.Event()
            stop = asyncio.Event()

            async def interrupt(work):
                if health.paused and int(work.scope_id) < 4:
                    raise DependencyInterrupted(AdmissionDenial.PAUSED, capability="generation", stage="global")

            launcher = _Launcher(db, on_work=interrupt, gates={"012": resume, "024": stop})
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            async with _supervisor(
                profile, launcher, queue=queue, recovery=health, intents=intents, queue_limit=8
            ) as sup:
                await _wait(lambda: (BINDING, "012") in launcher.active, timeout_seconds=20)
                paused_reads = intents.request_scans
                health.paused = False
                resume.set()
                await _wait(lambda: (BINDING, "024") in launcher.active, timeout_seconds=20)
                starts = [int(a.scope_id) for a in launcher.assignments]
                assert starts[:13] == list(range(13))
                assert [i for i in starts[13:] if i < 4] == list(range(4))
                assert [i for i in starts[13:] if i >= 4] == list(range(13, 25))
                assert sup.family_status["memory"]["failed"] == 0
                # A stocked FIFO should not need a new schedule read for each single-slot completion.
                assert paused_reads <= 6
                assert intents.request_scans - paused_reads <= 6
                stop.set()

    asyncio.run(scenario())


def test_standby_resumes_a_deferred_message_without_a_new_put(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "resume-standby") as profile:
            db = profile.database
            queue = DatabaseArtifactProcessingQueue(db)
            health = _Health()
            async with db.transaction() as connection:
                await ArtifactProcessingLeaseRepository().try_acquire(connection, "other-node", 60)
                now = await database_utc_now(connection)
            await _request(db, BINDING, "scope")
            await queue.put(BINDING, [QueuedScope("scope", 0)], now)

            async def interrupted(_work):
                if len(launcher.assignments) == 1:
                    health.paused = True
                    raise DependencyInterrupted(
                        DependencyFailureKind.SERVER_ERROR, capability="generation", stage="global"
                    )

            launcher = _Launcher(db, on_work=interrupted)
            async with _supervisor(profile, launcher, recovery=health, queue=queue, lease_mode="oceanbase") as sup:
                await _wait(lambda: health.paused and not sup.family_status["memory"]["used_workers"])
                assert await queue.size(BINDING) == 0
                health.paused = False
                await _wait(lambda: sup.family_status["memory"]["completed"] == 1)
                assert sup.family_status["memory"]["supervisor_role"] == "standby"
                assert [a.claimed_request_generation for a in launcher.assignments] == [1, 1]

    asyncio.run(scenario())


def test_redis_leader_leaves_fresh_redelivery_for_a_healthy_standby_and_processes_other_work(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "redis-peer") as profile, _redis_queue() as queue:
            db = profile.database
            health = _Health()
            await _request(db, BINDING, "a")

            async def interrupt(work):
                if work.scope_id == "a":
                    health.paused = True
                    raise DependencyInterrupted(
                        DependencyFailureKind.SERVER_ERROR, capability="generation", stage="global"
                    )

            release = asyncio.Event()
            launcher = _Launcher(db, on_work=interrupt, gates={"b": release})
            # Wake the leader explicitly. No later scan should be needed to serve either request.
            async with _supervisor(
                profile,
                launcher,
                queue=queue(),
                lease_mode="oceanbase",
                recovery=health,
                scan_interval_seconds=60,
                pop_interval_seconds=60,
            ) as leader:
                await _wait(lambda: health.paused and not leader.family_status["memory"]["used_workers"])
                await _request(db, BINDING, "b")
                leader.wake()
                # The leader has already seen the redelivery of a when it starts b.
                await _wait(lambda: (BINDING, "b") in launcher.active)
                standby = _Launcher(db)
                async with _supervisor(
                    profile, standby, lease_mode="oceanbase", queue=queue(), recovery=_Health()
                ) as peer:
                    await _wait(lambda: peer.family_status["memory"]["completed"] == 1)
                    assert peer.family_status["memory"]["supervisor_role"] == "standby"
                    assert [work.scope_id for work in standby.assignments] == ["a"]
                    assert [work.scope_id for work in launcher.assignments] == ["a", "b"]
                    row = await _schedule(db, BINDING, "a")
                    assert row.handled_generation == row.requested_generation == 1 and row.report is None
                    release.set()
                    await _wait(lambda: leader.family_status["memory"]["completed"] == 1)

    asyncio.run(scenario())


def test_database_queue_leaves_a_fresh_message_for_healthy_peers(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "grace") as profile:
            db = profile.database
            queue = DatabaseArtifactProcessingQueue(db)
            async with db.transaction() as connection:
                now = await database_utc_now(connection)
            old = now - timedelta(hours=1)
            await queue.put(BINDING, [QueuedScope("old", 0)], old)
            await queue.put(BINDING, [QueuedScope("old", 1), QueuedScope("fresh", 0)], now)
            assert await queue.pop(BINDING, 2, yield_to_peer=lambda scope, generation: True, grace_seconds=60) == (
                QueuedScope("old", 0, old),
            )
            assert await queue.pop(BINDING, 2) == (QueuedScope("fresh", 0, now),)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("local_only", "peer_first", "remaining"), [(True, False, ("c",)), (True, True, ("b", "c")), (False, False, ())]
)
def test_database_queue_preserves_extra_peer_work_but_drains_cluster_stale_messages(
    tmp_path, local_only, peer_first, remaining
):
    async def scenario():
        async with _profile(tmp_path, "peer-overread") as profile:
            db = profile.database
            queue = DatabaseArtifactProcessingQueue(db)
            async with db.transaction() as connection:
                old = await database_utc_now(connection) - timedelta(hours=1)
            await queue.put(BINDING, [QueuedScope(scope, 0) for scope in ("a", "b", "c", "ready")], old)

            peer = DatabaseArtifactProcessingQueue(db)

            async def interrupted(_connection, scopes):
                if peer_first:
                    # A peer takes the first message after this node read the head.
                    assert await peer.pop(BINDING, 1) == (QueuedScope("a", 0, old),)
                return {scope: local_only for scope in scopes if scope != "ready"}

            # The extra candidates let this node reach ready work even though
            # it cannot serve a, b or c. Only a healthy peer can make use of c.
            assert await queue.pop(BINDING, 2, held_messages=interrupted, grace_seconds=1) == (
                QueuedScope("ready", 0, old),
            )
            assert await peer.pop(BINDING, 2) == tuple(QueuedScope(scope, 0, old) for scope in remaining)

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "redis"])
def test_standby_does_not_apply_a_previous_stages_backoff_to_a_new_request(tmp_path, queue_kind):
    async def scenario():
        async with (
            _profile(tmp_path, "standby") as profile,
            _redis_queue() if queue_kind == "redis" else nullcontext() as redis,
        ):
            db = profile.database
            queue = redis() if redis else DatabaseArtifactProcessingQueue(db)
            health = _Health()
            async with db.transaction() as connection:
                await ArtifactProcessingLeaseRepository().try_acquire(connection, "other-node", 60)
                now = await database_utc_now(connection)

            async def interrupted(work):
                if work.claimed_request_generation == 1:
                    health.paused = True
                    raise DependencyInterrupted(
                        DependencyFailureKind.SERVER_ERROR, capability="generation", stage="global"
                    )

            launcher = _Launcher(db, on_work=interrupted)
            await _request(db, BINDING, "a")
            await queue.put(BINDING, [QueuedScope("a", 0)], now)
            async with _supervisor(profile, launcher, recovery=health, queue=queue, lease_mode="oceanbase") as sup:
                await _wait(lambda: health.paused and not sup.family_status["memory"]["used_workers"])
                await _request(db, BINDING, "a")
                await queue.put(BINDING, [QueuedScope("a", 0)], now)
                await _wait(lambda: sup.family_status["memory"]["completed"] == 1)
                assert sup.family_status["memory"]["supervisor_role"] == "standby"
                assert [a.claimed_request_generation for a in launcher.assignments] == [1, 2]

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_one_free_slot_scans_past_held_work_in_one_page(tmp_path, queue_kind):
    class Meter(_ObservedIntents):
        pages_before_dispatch = 0

        async def scan_schedule(self, connection, binding_name, /, **kwargs):
            rows = await super().scan_schedule(connection, binding_name, **kwargs)
            if rows:
                self.pages_before_dispatch += 1
            return rows

    async def scenario():
        async with _profile(tmp_path, "pager") as profile:
            db = profile.database
            meter = Meter()
            at_launch = []

            async def observe(_assignment):
                at_launch.append(meter.pages_before_dispatch)

            launcher = _Launcher(db, on_work=observe)
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            # The shared producer scans independently of the consumer. Let its
            # empty startup scan finish and isolate the notified pass from periodic rescans.
            async with _supervisor(
                profile,
                launcher,
                queue=queue,
                intents=meter,
                queue_limit=1,
                discovery_page_size=10,
                scan_interval_seconds=60,
            ) as sup:
                await _wait(lambda: meter.request_scans > 0)
                async with db.transaction() as connection:
                    for i in range(10):
                        await meter.request(connection, str(i), BINDING)
                        if i < 9:
                            await claim_intent(connection, str(i), BINDING, "another-node")
                sup.wake()
                await _wait(lambda: sup.family_status["memory"]["completed"] >= 1)
                assert [a.scope_id for a in launcher.assignments] == ["9"]
                assert at_launch == [1]

    asyncio.run(scenario())


class _FailedFirstPut(DatabaseArtifactProcessingQueue):
    failed = False

    async def put(self, binding_name, items, put_at):
        if not self.failed:
            self.failed = True
            raise TimeoutError
        await super().put(binding_name, items, put_at)


@pytest.mark.parametrize("queue_kind", ["database", "memory", "failed-first-put"])
def test_one_free_slot_bounds_schedule_reads_across_held_and_ready_scopes(tmp_path, queue_kind):
    class Meter(_ObservedIntents):
        rows_read = 0
        pages_read = 0
        advanced = False
        first_pass = True

        def __init__(self):
            super().__init__()
            self.covered = set()

        async def scan_schedule(self, connection, binding_name, /, **kwargs):
            rows = await super().scan_schedule(connection, binding_name, **kwargs)
            if rows and self.first_pass:
                # A failed first put retries from zero. Count that read too.
                if self.advanced and kwargs["after_sequence"] == 0:
                    self.first_pass = False
                else:
                    self.advanced = kwargs["after_sequence"] > 0
                    self.covered.update(row.scope_id for row in rows)
                    self.rows_read += len(rows)
                    self.pages_read += 1
            return rows

    async def scenario():
        async with _profile(tmp_path, "bounded") as profile:
            db = profile.database
            meter = Meter()
            launcher = _Launcher(db)
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            if queue_kind == "failed-first-put":
                queue = _FailedFirstPut(db)
            scopes = range(40)
            held = set(range(10, 30, 2))
            expected = [str(i) for i in scopes if i not in held]
            async with _supervisor(
                profile, launcher, queue=queue, intents=meter, queue_limit=1, discovery_page_size=10
            ) as sup:
                async with db.transaction() as connection:
                    for i in scopes:
                        await meter.request(connection, str(i), BINDING)
                        if i in held:
                            await claim_intent(connection, str(i), BINDING, "another-node")
                sup.wake()
                # Give each completion its own deadline while the single worker drains the queue.
                for target in range(1, len(expected) + 1):
                    await _wait(lambda target=target: sup.family_status["memory"]["completed"] >= target)
                assert [a.scope_id for a in launcher.assignments] == expected
                # Allow a query at each transition, without a round trip per held Scope.
                assert meter.pages_read <= len(expected) + 2
                assert meter.covered == {str(i) for i in scopes}
                assert len(scopes) <= meter.rows_read <= 2 * len(scopes)

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["put", "depth"])
def test_discovery_retries_only_unpublished_work_after_a_queue_error(tmp_path, fault):
    class Queue(DatabaseArtifactProcessingQueue):
        failed = False
        check_depth = False

        async def put(self, binding_name, items, put_at):
            if not self.failed and items[0].scope_id == "middle":
                if fault == "put":
                    self.failed = True
                    raise TimeoutError
                self.check_depth = True
            await super().put(binding_name, items, put_at)
            published.extend(item.scope_id for item in items)

        async def size(self, binding_name):
            if self.check_depth:
                self.check_depth = False
                self.failed = True
                raise TimeoutError
            return await super().size(binding_name)

    published = []

    async def scenario():
        async with _profile(tmp_path, "publication") as profile:
            db = profile.database
            queue = Queue(db)
            intents = ArtifactProcessingIntentRepository()
            async with db.transaction() as connection:
                for scope in ("a", "b", "waiting", "middle", "last"):
                    await intents.request(connection, scope, BINDING)
                await claim_intent(connection, "waiting", BINDING, "previous")
                report = FailureReport(
                    failures=1,
                    failed_at=await database_utc_now(connection),
                    request_generation=1,
                    error_code="scope_error",
                    stage="worker",
                )
                await intents.release(connection, "waiting", BINDING, "previous", report=report)

            # Keep the middle message in the queue so a repeated put would cost a redundant write.
            resume = asyncio.Event()
            launcher = _Launcher(db, gates={"a": resume})
            async with _supervisor(profile, launcher, queue=queue, queue_limit=8, discovery_page_size=2) as sup:
                await _wait(lambda: "last" in published and sup.family_status["memory"]["retry_wait"] > 0)
                assert queue.failed
                expected = ["a", "b", "middle", "last"]
                assert published[: published.index("last") + 1] == expected
                assert sup.family_status["memory"]["retry_wait"] == 1
                resume.set()
                await _wait(lambda: sup.family_status["memory"]["completed"] == 4)
                assert [item.scope_id for item in launcher.assignments] == expected

    asyncio.run(scenario())


def test_shared_discovery_resumes_on_database_recovery_before_the_next_poll(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "discovery-reconnect") as profile:
            db = profile.database
            await _request(db, BINDING, "pending")
            scans = []

            class InterruptedDiscovery:
                async def reconcile(self, after_scope_id, limit, *, fence):
                    scans.append((fence, db.processing_backoff.blocked))
                    if len(scans) == 1:
                        raise DisconnectionError
                    return None

            launcher = _Launcher(db)
            binding = ArtifactProcessingBinding(BINDING, "memory", launcher, pending_provider=InterruptedDiscovery())
            # Neither polling nor a new request should be needed to wake the consumer and restart discovery.
            async with _supervisor(
                profile,
                launcher,
                binding=binding,
                queue=DatabaseArtifactProcessingQueue(db),
                lease_mode="oceanbase",
                oceanbase_tick_seconds=60,
                oceanbase_lease_seconds=180,
                scan_interval_seconds=60,
                pop_interval_seconds=60,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                assert scans == [(supervisor.fence, False), (supervisor.fence, False)]
                assert [work.scope_id for work in launcher.assignments] == ["pending"]

    asyncio.run(scenario())


def test_failed_ack_read_rechecks_commit_instead_of_replaying_worker(tmp_path):
    class Intents(ArtifactProcessingIntentRepository):
        failed = False

        async def load(self, connection, scope_id, binding_name, /, **kwargs):
            if not self.failed:
                self.failed = True
                raise DisconnectionError
            return await super().load(connection, scope_id, binding_name, **kwargs)

    async def scenario():
        async with _profile(tmp_path, "ack") as profile:
            db = profile.database
            await _request(db, BINDING, "ack")
            intents = Intents()
            launcher = _Launcher(db)
            async with _supervisor(profile, launcher, intents=intents) as sup:
                await _wait(lambda: sup.family_status["memory"]["completed"] == 1)
                assert intents.failed and len(launcher.assignments) == 1
                assert sup.family_status["memory"]["failed"] == 0
                row = await _schedule(db, BINDING, "ack")
                assert row.handled_generation == 1 and row.report is None

    asyncio.run(scenario())


def _check_stage(_assignment):
    asyncio.run(preflight("global"))


@pytest.mark.parametrize(
    ("denied", "reason"),
    [
        ("paused", AdmissionDenial.PAUSED),
        ("control", AdmissionDenial.CONTROL_UNAVAILABLE),
        ("database", DependencyFailureKind.DATABASE),
    ],
)
def test_spawned_worker_uses_parent_admission_even_after_reuse(denied, reason):
    class Control(RecoveryController):
        def __init__(self):
            self.checks = 0

        async def respond(self, request):
            self.checks += 1
            assert json.loads(request)["stage"] == "global"
            if self.checks == 1:
                return b"{}"
            return json.dumps({"denied": denied, "stage": "global", "capability": "generation"}).encode()

    async def scenario():
        controller = Control()
        launcher = SpawnArtifactProcessingWorkerLauncher(_check_stage, reuse=True, recovery=controller)
        try:
            async with asyncio.timeout(90):
                for index in range(2):
                    assignment = ArtifactProcessingWorkAssignment(BINDING, str(index), "memory", 1, f"worker-{index}")
                    handle = await launcher.start(assignment)
                    try:
                        result = await handle.wait()
                    except BaseException:
                        await handle.terminate()
                        raise
                    if index == 0:
                        assert result.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
                    else:
                        assert result.outcome is ArtifactProcessingWorkerOutcome.DEFERRED
                        assert result.reason is reason
                        assert (result.capability, result.stage) == ("generation", "global")
            assert controller.checks == 2
        finally:
            await launcher.drain_idle()

    asyncio.run(scenario())


def test_reconnection_keeps_a_real_business_failure_that_could_not_be_reported(tmp_path):
    class Intents(_ObservedIntents):
        disconnected = False

        async def release(self, connection, scope_id, binding_name, claim_token, /, *, report=None):
            if not self.disconnected:
                self.disconnected = True
                raise DisconnectionError
            await super().release(connection, scope_id, binding_name, claim_token, report=report)

    async def business_error(_work):
        raise ValueError

    async def scenario():
        async with _profile(tmp_path, "business") as profile:
            db = profile.database
            await _request(db, BINDING, "a")
            intents = Intents()
            launcher = _Launcher(db, on_work=business_error)
            async with _supervisor(profile, launcher, intents=intents) as supervisor:
                await _wait(lambda: intents.disconnected)
                await intents.more_request_scans()
                row = await _schedule(db, BINDING, "a")
                assert row.report_generation == 1 and row.report.failures == 1
                assert row.handled_generation == 0 and row.claim_token is None
                assert supervisor.family_status["memory"]["failed"] == 1
                assert len(launcher.assignments) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_restarted_consumer_recovers_a_distant_interruption_even_if_the_first_retry_is_stopped(tmp_path, queue_kind):
    async def scenario():
        async with _profile(tmp_path, "restart") as profile:
            db = profile.database
            health = _Health()
            intents = _ObservedIntents()

            def supervisor(launcher):
                queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
                return _supervisor(profile, launcher, recovery=health, queue=queue, queue_limit=1)

            async with db.transaction() as connection:
                for number in range(20):
                    await intents.mark_dirty(connection, str(number), BINDING)
                await intents.request(connection, "distant", BINDING)

            async def interrupt(work):
                health.paused = True
                raise DependencyInterrupted(DependencyFailureKind.SERVER_ERROR, capability="generation", stage="global")

            async with supervisor(_Launcher(db, on_work=interrupt)) as current:
                await _wait(lambda: health.paused and not current.family_status["memory"]["used_workers"])
            async with db.transaction() as connection:
                for number in range(20):
                    await intents.request(connection, str(number), BINDING)

            # A second restart between claim and acknowledgement must not lose priority.
            health.paused = False
            retry = _Launcher(db, gates={"distant": asyncio.Event(), "6": asyncio.Event()})
            async with supervisor(retry):
                await _wait(lambda: bool(retry.active & {(BINDING, "distant"), (BINDING, "6")}))
                assert (BINDING, "distant") in retry.active
            assert (await _schedule(db, BINDING, "distant")).claim_token is None
            final = _Launcher(db, gates={"10": asyncio.Event()})
            async with supervisor(final):
                await _wait(lambda: (BINDING, "10") in final.active)
                row = await _schedule(db, BINDING, "distant")
                assert row.handled_generation == 1 and row.report is None
                assert [work.scope_id for work in final.assignments].count("distant") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("queue_kind", ["database", "memory"])
def test_restart_during_cooldown_skips_only_the_interrupted_request(tmp_path, queue_kind):
    async def scenario():
        async with _profile(tmp_path, "cold") as profile:
            db = profile.database
            for scope in ("paused", "changed", "queued"):
                await _request(db, BINDING, scope)
            health = _Health()
            health.paused = True

            async def interrupt(work):
                raise DependencyInterrupted(AdmissionDenial.PAUSED, capability="generation", stage="global")

            first = _Launcher(db, on_work=interrupt)
            async with _supervisor(profile, first, recovery=health) as current:
                await _wait(lambda: len(first.assignments) == 3 and not current.family_status["memory"]["used_workers"])

            await _request(db, BINDING, "changed")
            await _request(db, BINDING, "unrelated")
            recovery = _controller(db)
            target = recovery.targets["generation"]
            async with db.transaction() as connection:
                await report_dependency(connection, target.key, identity="absent", result=DependencyFailureKind.SHARED)
                now = await database_utc_now(connection)
            await recovery.prime()
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            if queue:
                # A node that was already scanning when the interruption
                # committed can leave ordinary copies for a cold consumer.
                await queue.put(BINDING, [QueuedScope("queued", 0), QueuedScope("changed", 0)], now)

            intents = _ObservedIntents()
            work = _Launcher(db)
            async with _supervisor(profile, work, recovery=recovery, queue=queue, intents=intents) as restarted:
                await intents.more_request_scans(5)
                await _wait(lambda: restarted.family_status["memory"]["completed"] >= 2)
                assert sorted((a.scope_id, a.claimed_request_generation) for a in work.assignments) == [
                    ("changed", 2),
                    ("unrelated", 1),
                ]
                for scope in ("paused", "queued"):
                    row = await _schedule(db, BINDING, scope)
                    assert row.handled_generation == 0 and row.claim_token is None and row.report is None

            # A healthy replacement must find the original copies even after
            # the stale messages were removed from the ordinary queue.
            last = _Launcher(db)
            async with _supervisor(profile, last, recovery=_Health()) as healthy:
                await _wait(lambda: healthy.family_status["memory"]["completed"] == 2)
                assert sorted(a.scope_id for a in last.assignments) == ["paused", "queued"]

    asyncio.run(scenario())


def test_restarted_consumer_honors_new_business_failure_and_dependency_stage(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "restart-blocked") as profile:
            db = profile.database
            intents = _ObservedIntents()
            health = _Health()
            health.paused = True
            async with db.transaction() as connection:
                for number in range(30):
                    await intents.mark_dirty(connection, str(number), BINDING)
                for scope in ("failed", "paused", "ready"):
                    await intents.request(connection, scope, BINDING)

            async def interrupt(work):
                raise DependencyInterrupted(AdmissionDenial.PAUSED, capability="generation", stage="global")

            stopped = _Launcher(db, on_work=interrupt)
            async with _supervisor(profile, stopped, recovery=health) as current:
                await _wait(
                    lambda: len(stopped.assignments) == 3 and not current.family_status["memory"]["used_workers"]
                )

            async with db.transaction() as connection:
                await claim_intent(connection, "failed", BINDING, "other-worker")
                failure = FailureReport(
                    failures=1,
                    failed_at=await database_utc_now(connection),
                    request_generation=1,
                    error_code="scope_error",
                    stage="worker",
                )
                await intents.release(connection, "failed", BINDING, "other-worker", report=failure)
                for number in range(30):
                    await intents.request(connection, str(number), BINDING)
            gate = asyncio.Event()
            restarted = _Launcher(db, gates={"3": gate, "16": asyncio.Event()})
            async with _supervisor(profile, restarted, recovery=health, queue_limit=1):
                await _wait(lambda: (BINDING, "3") in restarted.active)
                assert not {"failed", "paused", "ready"}.intersection(a.scope_id for a in restarted.assignments)
                health.paused = False
                gate.set()
                await _wait(lambda: (BINDING, "16") in restarted.active)
                assignments = [a.scope_id for a in restarted.assignments]
                assert assignments.count("paused") == assignments.count("ready") == 1
                assert "failed" not in assignments
                assert (await _schedule(db, BINDING, "failed")).report == failure

    asyncio.run(scenario())


def test_overflow_skips_repeated_cold_starts_but_allows_a_new_request(tmp_path, monkeypatch):
    from powercontext.builtin.runtime import artifact_processing

    # Exercise the overflow path with a small cache and rapid ordinary scan wraps.
    monkeypatch.setattr(artifact_processing, "_PENDING_OBSERVATION_LIMIT", 1)

    async def scenario():
        async with _profile(tmp_path, "wrap") as profile:
            db = profile.database
            health = _Health()
            health.paused = True
            intents = _ObservedIntents()
            for scope in ("first", "later", "last"):
                await _request(db, BINDING, scope)

            async def interrupt(work):
                if health.paused and work.claimed_request_generation == 1:
                    raise DependencyInterrupted(AdmissionDenial.PAUSED, capability="generation", stage="global")

            work = _Launcher(db, on_work=interrupt)
            async with _supervisor(profile, work, recovery=health, intents=intents, queue_limit=1) as sup:
                await _wait(lambda: len(work.assignments) >= 3 and not sup.family_status["memory"]["used_workers"])
                await intents.more_request_scans(5)
                assert [a.scope_id for a in work.assignments] == ["first", "later", "last"]
                await _request(db, BINDING, "later")
                sup.wake()
                await _wait(lambda: sup.family_status["memory"]["completed"] == 1)
                assert (await _schedule(db, BINDING, "later")).handled_generation == 2
                health.paused = False
                await _wait(lambda: sup.family_status["memory"]["completed"] == 3)
                assert sup.family_status["memory"]["failed"] == 0

    asyncio.run(scenario())
