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
from datetime import timedelta

import pytest
from sqlalchemy.exc import DisconnectionError

from powercontext.builtin.inference.recovery import DependencyInterrupted, preflight
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository, FailureReport
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import QueuedScope
from powercontext.builtin.runtime.recovery import RecoveryController
from tests.builtin.runtime.test_processing_consumption import BINDING, _supervisor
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
                    raise DependencyInterrupted("5xx", capability="generation", stage="global")

            launcher = _Launcher(db, on_work=interrupted)
            queue = DatabaseArtifactProcessingQueue(db) if queue_kind == "database" else None
            async with _supervisor(
                profile, launcher, intents=intents, recovery=health, queue=queue, queue_limit=1
            ) as sup:
                await _wait(lambda: health.paused)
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


def test_standby_does_not_apply_a_previous_stages_backoff_to_a_new_request(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "standby") as profile:
            db = profile.database
            queue = DatabaseArtifactProcessingQueue(db)
            health = _Health()
            async with db.transaction() as connection:
                await ArtifactProcessingLeaseRepository().try_acquire(connection, "other-node", 60)
                now = await database_utc_now(connection)

            async def interrupted(work):
                if work.claimed_request_generation == 1:
                    health.paused = True
                    raise DependencyInterrupted("5xx", capability="generation", stage="global")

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
            async with _supervisor(
                profile, launcher, queue=queue, intents=meter, queue_limit=1, discovery_page_size=10
            ) as sup:
                async with db.transaction() as connection:
                    for i in range(10):
                        await meter.request(connection, str(i), BINDING)
                        if i < 9:
                            await claim_intent(connection, str(i), BINDING, "another-node")
                meter.pages_before_dispatch = 0
                sup.wake()
                await _wait(lambda: sup.family_status["memory"]["completed"] >= 1)
                assert [a.scope_id for a in launcher.assignments] == ["9"]
                assert at_launch == [1]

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


def test_spawned_worker_uses_parent_admission_even_after_reuse():
    class Control(RecoveryController):
        def __init__(self):
            self.checks = 0

        async def respond(self, request):
            self.checks += 1
            assert json.loads(request)["stage"] == "global"
            if self.checks == 1:
                return b"{}"
            return b'{"denied":"paused","stage":"global","capability":"generation"}'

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
                        assert (result.reason, result.capability, result.stage) == ("paused", "generation", "global")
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
