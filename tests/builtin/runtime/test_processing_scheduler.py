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
import logging
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import timedelta

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from powercontext.builtin.persistence.errors import ArtifactProcessingLeadershipLostError
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingLeaseRepository,
)
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    allow_processing_failure_log,
    attach_diagnostics,
)
from powercontext.builtin.runtime import artifact_processing as processing
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.server.tracing import ServerTracing
from tests.processing_claims import age_report


async def _wait(predicate, timeout_seconds=5):
    async with asyncio.timeout(timeout_seconds):
        while not predicate():  # noqa: ASYNC110 - bounded observation of worker events
            await asyncio.sleep(0.005)


async def _wait_scan_finished(database, binding):
    # Workers can finish before discovery commits its final empty page.
    async with asyncio.timeout(5):
        while True:
            async with database.transaction() as connection:
                state = await ArtifactProcessingBindingStateRepository().load(connection, binding)
            if state is not None and not state.scan_in_progress:
                return state
            await asyncio.sleep(0.005)


async def _request(database, binding, scope, *, dirty=True, requested=True):
    intents = ArtifactProcessingIntentRepository()
    async with database.transaction() as connection:
        if dirty:
            await intents.mark_dirty(connection, scope, binding)
        if requested:
            return await intents.request(connection, scope, binding)
        return await intents.load(connection, scope, binding)


async def _intent(database, binding, scope):
    async with database.transaction() as connection:
        return await ArtifactProcessingIntentRepository().load(connection, scope, binding)


async def _schedule(database, binding, scope):
    async with database.transaction() as connection:
        return await ArtifactProcessingIntentRepository().schedule(connection, scope, binding)


async def _elapse(database, binding, scope, seconds):
    """Make ``seconds`` pass for the report stored on one intent row."""
    async with database.transaction() as connection:
        await age_report(connection, scope, binding, seconds)


class _SchedulerLoop:
    def __init__(self, clock):
        self.clock = clock

    def time(self):
        return self.clock.now

    def __getattr__(self, name):
        return getattr(asyncio.get_running_loop(), name)


class _SchedulerClock:
    """Control scheduler deadlines and idle waits without changing the database's event loop."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        self.waiting = None
        monkeypatch.setattr(processing, "asyncio", self)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_running_loop(self):
        return _SchedulerLoop(self)

    async def wait_for(self, awaitable, timeout):  # noqa: ASYNC109 - asyncio-compatible test clock boundary
        wake = asyncio.ensure_future(awaitable)
        expired = asyncio.get_running_loop().create_future()
        waiting = (self.now + timeout, expired)
        self.waiting = waiting
        try:
            await asyncio.wait((wake, expired), return_when=asyncio.FIRST_COMPLETED)
            if wake.done():
                return wake.result()
            raise TimeoutError
        finally:
            if self.waiting is waiting:
                self.waiting = None
            expired.cancel()
            wake.cancel()
            await asyncio.gather(wake, return_exceptions=True)

    def advance_to(self, deadline):
        assert deadline >= self.now
        self.now = deadline
        if self.waiting is not None:
            due, expired = self.waiting
            if due <= self.now and not expired.done():
                expired.set_result(None)

    async def settle_before(self, deadline, predicate, timeout_seconds=5):
        # Allow bounded discovery pages to finish, but never cross the retry boundary.
        async with asyncio.timeout(timeout_seconds):
            while True:
                if self.waiting is not None:
                    due, expired = self.waiting
                    if not expired.done():
                        if due <= deadline:
                            self.advance_to(due)
                        elif predicate():
                            return
                await asyncio.sleep(0.005)


class _Launcher:
    def __init__(self, database, *, on_work=None, gates=None):
        self.database = database
        self.on_work = on_work
        self.gates = {} if gates is None else gates
        self.assignments = []
        self.active = set()
        self.maximum_active = 0
        self.terminated = []

    async def start(self, assignment):
        key = (assignment.binding_name, assignment.scope_id)
        assert key not in self.active
        self.assignments.append(assignment)
        self.active.add(key)
        self.maximum_active = max(self.maximum_active, len(self.active))
        return _Handle(self, assignment)


class _Handle:
    def __init__(self, launcher, assignment):
        self.launcher = launcher
        self.assignment = assignment

    async def wait(self):
        work = self.assignment
        try:
            gate = self.launcher.gates.get(work.scope_id)
            if gate is not None:
                await gate.wait()
            if self.launcher.on_work is not None:
                completion = await self.launcher.on_work(work)
                if completion is not None:
                    return completion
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
            return ArtifactProcessingWorkerCompletion()
        finally:
            self.launcher.active.discard((work.binding_name, work.scope_id))

    async def terminate(self):
        self.launcher.terminated.append(self.assignment.scope_id)
        self.launcher.active.discard((self.assignment.binding_name, self.assignment.scope_id))


class _ObservedIntents(ArtifactProcessingIntentRepository):
    def __init__(self):
        self.scans = []
        self.request_scans = 0

    async def scan(self, connection, binding_name, /, **kwargs):
        self.scans.append((binding_name, dict(kwargs)))
        return await super().scan(connection, binding_name, **kwargs)

    async def scan_schedule(self, connection, binding_name, /, **kwargs):
        rows = await super().scan_schedule(connection, binding_name, **kwargs)
        self.request_scans += 1
        return rows

    async def more_request_scans(self, count=3):
        """Wait until the request scan has read the pending Scopes ``count`` more times.

        A Scope that must not run yet is asserted after these scans: each of
        them saw its row and had the chance to put it.
        """
        target = self.request_scans + count
        await _wait(lambda: self.request_scans >= target)


class _CycleSupervisor(ArtifactProcessingSupervisor):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.cycles = 0
        self.max_queued = 0

    async def __aenter__(self):
        await self.start()
        return self

    async def _cycle(self):
        self.cycles += 1
        await super()._cycle()
        for state in self.family_status.values():
            self.max_queued = max(self.max_queued, int(state["ready"]))


def _profile(tmp_path, name):
    return SQLiteProfile.open(
        SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / (name + '.db')}"), tables=SHARED_TABLES
    )


def test_each_family_has_independent_capacity_and_a_scope_is_single_flight(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "family-capacity") as profile:
            blocked = asyncio.Event()
            memory = _Launcher(profile.database, gates={"a": blocked, "b": blocked, "c": blocked})
            topic = _Launcher(profile.database)
            for scope in ("a", "b", "c"):
                await _request(profile.database, "memory-binding", scope)
            await _request(profile.database, "topic-binding", "peer")
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("memory-binding", "memory", memory, max_workers=2),
                    ArtifactProcessingBinding("topic-binding", "topic-memory", topic, max_workers=1),
                ),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                assert len(memory.assignments) == 2 and memory.maximum_active == 2
                assert supervisor.family_status["memory"]["used_workers"] == 2
                assert (await _intent(profile.database, "topic-binding", "peer")).handled_generation == 1
                # A second accepted request coalesces behind the active Scope.
                await _request(profile.database, "memory-binding", "a", dirty=False)
                supervisor.wake("memory-binding")
                await asyncio.sleep(0.03)
                assert [work.scope_id for work in memory.assignments].count("a") == 1
                blocked.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 4)
                assert memory.maximum_active == 2
                assert (await _intent(profile.database, "memory-binding", "a")).handled_generation == 2

    asyncio.run(scenario())


def test_success_without_durable_acknowledgement_is_a_failure_and_retries(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "no-ack") as profile:
            await _request(profile.database, "memory-binding", "scope")
            attempts = 0
            allow_retry_acknowledgement = asyncio.Event()

            async def forget_once(_work):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    return ArtifactProcessingWorkerCompletion()
                # Keep the failed attempt observable even after its retry starts.
                await allow_retry_acknowledgement.wait()

            launcher = _Launcher(profile.database, on_work=forget_once)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                retry_base_seconds=0.15,
                retry_cap_seconds=0.15,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                await _wait(lambda: attempts == 2)
                assert supervisor.family_status["memory"]["completed"] == 0
                assert (await _intent(profile.database, "memory-binding", "scope")).handled_generation == 0
                allow_retry_acknowledgement.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert attempts == 2
                assert (await _intent(profile.database, "memory-binding", "scope")).handled_generation == 1

    asyncio.run(scenario())


def test_unreadable_worker_error_code_does_not_prevent_cleanup_or_retry(tmp_path, caplog):
    class WorkerError(Exception):
        @property
        def error_code(self):
            raise ValueError

    async def scenario():
        async with _profile(tmp_path, "worker-error-code") as profile:
            await _request(profile.database, "memory-binding", "scope")

            async def fail_once(_work):
                if len(launcher.assignments) == 1:
                    raise WorkerError

            launcher = _Launcher(profile.database, on_work=fail_once)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                scan_interval_seconds=0.01,
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert launcher.terminated == ["scope"]
                assert supervisor.family_status["memory"]["last_error"] == "processing_failed"
                assert any(getattr(record, "exception_type", None) == "WorkerError" for record in caplog.records)

    asyncio.run(scenario())


def test_acknowledgement_lock_conflict_has_matching_spans_and_metric(tmp_path):
    path = tmp_path / "locked-ack.db"
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}", journal_mode="DELETE", busy_timeout_ms=0)
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing = ServerTracing(provider)

    async def scenario():
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            await _request(profile.database, "memory-binding", "scope")
            with closing(sqlite3.connect(path)) as locker:

                async def lock_before_worker_returns(_work):
                    locker.execute("BEGIN EXCLUSIVE")
                    return ArtifactProcessingWorkerCompletion()

                launcher = _Launcher(profile.database, on_work=lock_before_worker_returns)
                async with ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                    lease_mode="single-process",
                    tracing=tracing,
                    retry_base_seconds=60,
                    retry_cap_seconds=60,
                ) as supervisor:
                    try:
                        await _wait(
                            lambda: any(s.name == "artifact_processing.worker" for s in exporter.get_finished_spans())
                        )
                    finally:
                        locker.rollback()
                    await _wait(lambda: supervisor.family_status["memory"]["last_error"] == "storage_lock_contention")
                    counts = dict(supervisor.processing_observations["memory"].error_counts)
                    assert counts.get("conflict", 0) >= 1
                    observed = {
                        span.name: (
                            (span.attributes or {})["powercontext.operation.outcome"],
                            (span.attributes or {})["powercontext.error.category"],
                        )
                        for span in exporter.get_finished_spans()
                        if span.name in {"artifact_processing.worker", "artifact_processing.worker.acknowledge"}
                    }
                    assert observed == {
                        "artifact_processing.worker": ("failure", "conflict"),
                        "artifact_processing.worker.acknowledge": ("failure", "conflict"),
                    }

    try:
        asyncio.run(scenario())
    finally:
        tracing.shutdown()


def test_failed_scope_waits_for_its_backoff_and_does_not_starve_other_scopes(tmp_path):
    async def scenario():
        retry_delay = 3600
        async with _profile(tmp_path, "fair-retry") as profile:
            for scope in ("bad", "a", "b", "c", "d", "e"):
                await _request(profile.database, "memory-binding", scope)

            async def fail_bad(work):
                if work.scope_id == "bad":
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=fail_bad)
            observed = _ObservedIntents()
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                intents=observed,
                scan_interval_seconds=0.01,
                retry_base_seconds=retry_delay,
                retry_cap_seconds=retry_delay,
                retry_jitter=lambda *_: 1,
                discovery_page_size=2,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 5)
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                # Neither later scans nor a newer request shorten the backoff of a real failure.
                await _request(profile.database, "memory-binding", "bad", dirty=False)
                supervisor.wake("memory-binding")
                await observed.more_request_scans()
                status = supervisor.family_status["memory"]
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 1
                assert status["retry_wait"] == 1 and status["used_workers"] == 0 and status["ready"] == 0
                assert (await _intent(profile.database, "memory-binding", "bad")).handled_generation == 0
                await _elapse(profile.database, "memory-binding", "bad", retry_delay - 60)
                await observed.more_request_scans()
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 1
                await _elapse(profile.database, "memory-binding", "bad", 60)
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 2)
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 2
                assert supervisor.family_status["memory"]["completed"] == 5
                assert (await _intent(profile.database, "memory-binding", "bad")).handled_generation == 0

    asyncio.run(scenario())


def test_notification_during_requested_scan_revisits_a_scope_behind_frontier(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "notification") as profile:
            await _request(profile.database, "memory-binding", "first", requested=False)
            for scope in ("b", "c", "d", "e"):
                await _request(profile.database, "memory-binding", scope)
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"b": gate})
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                discovery_page_size=2,
            ) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                await _request(profile.database, "memory-binding", "first", dirty=False)
                supervisor.wake("memory-binding")
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 5)
                assert (await _intent(profile.database, "memory-binding", "first")).handled_generation == 1

    asyncio.run(scenario())


def test_automatic_scan_is_bounded_and_excludes_new_registration_until_next_schedule(tmp_path, monkeypatch):
    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with _profile(tmp_path, "automatic") as profile:
            for scope in ("a", "b", "c", "d", "e"):
                await _request(profile.database, "memory-binding", scope, requested=False)
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"a": gate})
            observed = _ObservedIntents()
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding", "memory", launcher, automatic_processing_interval=timedelta(hours=1)
                    ),
                ),
                lease_mode="single-process",
                intents=observed,
                discovery_page_size=2,
            ) as supervisor:
                await _wait(lambda: bool(launcher.assignments))
                async with profile.database.transaction() as connection:
                    state = await ArtifactProcessingBindingStateRepository().load(connection, "memory-binding")
                assert state is not None
                initial_checkpoint = state.last_schedule_checkpoint_at
                assert state.scan_in_progress
                await _request(profile.database, "memory-binding", "late", requested=False)
                supervisor.wake("memory-binding")
                gate.set()
                await clock.settle_before(1.0, lambda: supervisor.family_status["memory"]["completed"] == 5)
                state = await _wait_scan_finished(profile.database, "memory-binding")
                assert state is not None
                assert not state.scan_in_progress and state.last_schedule_checkpoint_at == initial_checkpoint
                assert {work.scope_id for work in launcher.assignments} == {"a", "b", "c", "d", "e"}
                assert (await _intent(profile.database, "memory-binding", "late")).requested_generation == 0
                assert all(options["limit"] <= 2 for _, options in observed.scans)

    asyncio.run(scenario())


def test_worker_timeout_reclaims_slot_and_preserves_durable_intent(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "timeout") as profile:
            await _request(profile.database, "memory-binding", "hang")
            launcher = _Launcher(profile.database, gates={"hang": asyncio.Event()})
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("memory-binding", "memory", launcher, worker_timeout_seconds=0.05),
                ),
                lease_mode="single-process",
                retry_base_seconds=10,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["timeouts"] == 1)
                assert launcher.terminated == ["hang"]
                assert supervisor.family_status["memory"]["used_workers"] == 0
                assert (await _intent(profile.database, "memory-binding", "hang")).handled_generation == 0

    asyncio.run(scenario())


def test_restart_uses_durable_requests_and_close_revokes_the_previous_fence(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "restart") as profile:
            await _request(profile.database, "memory-binding", "scope")
            blocked = _Launcher(profile.database, gates={"scope": asyncio.Event()})
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", blocked),),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: bool(blocked.assignments))
                old_fence = supervisor.fence
                assert old_fence is not None
            assert blocked.terminated == ["scope"]
            async with profile.database.transaction() as connection:
                with pytest.raises(ArtifactProcessingLeadershipLostError):
                    await ArtifactProcessingLeaseRepository().require_fence(connection, old_fence)
            replacement = _Launcher(profile.database)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", replacement),),
                lease_mode="single-process",
            ) as successor:
                await _wait(lambda: successor.family_status["memory"]["completed"] == 1)
                assert successor.fence is not None
                assert successor.fence.supervisor_generation > old_fence.supervisor_generation
                assert (await _intent(profile.database, "memory-binding", "scope")).handled_generation == 1

    asyncio.run(scenario())


def test_domain_control_conflict_retries_without_counting_a_provider_failure(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "conflict") as profile:
            await _request(profile.database, "memory-binding", "scope")
            attempts = 0

            async def conflict_once(_work):
                nonlocal attempts
                attempts += 1
                return (
                    ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
                    if attempts == 1
                    else None
                )

            launcher = _Launcher(profile.database, on_work=conflict_once)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert attempts == 2 and supervisor.family_status["memory"]["failed"] == 0

    asyncio.run(scenario())


def test_discovery_failure_is_confined_to_its_family(tmp_path):
    class BrokenDiscovery:
        async def reconcile(self, after_scope_id, limit, *, fence):
            raise RuntimeError

    async def scenario():
        async with _profile(tmp_path, "discovery-failure") as profile:
            await _request(profile.database, "topic-binding", "healthy")
            memory = _Launcher(profile.database)
            topic = _Launcher(profile.database)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("memory-binding", "memory", memory, pending_provider=BrokenDiscovery()),
                    ArtifactProcessingBinding("topic-binding", "topic-memory", topic),
                ),
                lease_mode="single-process",
                scan_interval_seconds=0.01,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                await _wait(lambda: supervisor.family_status["memory"]["status"] == "degraded")
                assert supervisor.family_status["topic-memory"]["status"] == "leader"
                assert (await _intent(profile.database, "topic-binding", "healthy")).handled_generation == 1

    asyncio.run(scenario())


def test_idle_discovery_retries_and_requires_consecutive_outcomes(tmp_path, caplog):
    class DiscoveryFailure(RuntimeError):
        pass

    async def scenario():
        async with _profile(tmp_path, "discovery-hysteresis") as profile:
            # Every discovery pass waits here for the outcome the test assigns to it.
            outcomes = asyncio.Queue()
            outcomes.put_nowait(True)

            class Intents(ArtifactProcessingIntentRepository):
                async def scan_schedule(self, *args, **kwargs):
                    if not await outcomes.get():
                        raise DiscoveryFailure
                    return await super().scan_schedule(*args, **kwargs)

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", _Launcher(profile.database)),),
                lease_mode="single-process",
                intents=Intents(),
                scan_interval_seconds=0.01,
            ) as supervisor:
                assert supervisor.family_status["memory"]["status"] == "leader"
                observed = 1  # The first pass completed before the Supervisor reported it had started.

                async def finish_discovery(success, status):
                    nonlocal observed
                    outcomes.put_nowait(success)
                    observed += 1
                    await _wait(
                        lambda: (
                            sum(item.count for item in supervisor.processing_observations["memory"].discovery_durations)
                            == observed
                        )
                    )
                    assert supervisor.family_status["memory"]["status"] == status
                    assert supervisor.status.value == status

                await finish_discovery(False, "leader")
                await finish_discovery(True, "leader")  # Success breaks the initial failure streak.

                # An idle binding is scanned again every interval, without a notification.
                await finish_discovery(False, "leader")
                await finish_discovery(False, "leader")
                await finish_discovery(False, "degraded")
                await finish_discovery(True, "degraded")
                await finish_discovery(False, "degraded")  # A failure interrupts recovery.
                await finish_discovery(True, "degraded")
                await finish_discovery(True, "leader")
                assert dict(supervisor.processing_observations["memory"].error_counts) == {"internal": 5}
                assert sum(getattr(record, "stage", None) == "scope_discovery" for record in caplog.records) == 5

    asyncio.run(scenario())


def test_idle_discovery_recovery_waits_one_tick_before_second_pass(tmp_path, monkeypatch):
    class Reconcile:
        failures = 3

        async def reconcile(self, after_scope_id, limit, *, fence):
            if self.failures:
                self.failures -= 1
                raise RuntimeError
            return None

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with (
            _profile(tmp_path, "discovery-recovery-tick") as profile,
            ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding", "memory", _Launcher(profile.database), pending_provider=Reconcile()
                    ),
                ),
                lease_mode="single-process",
                oceanbase_tick_seconds=1,
            ) as supervisor,
        ):
            await clock.settle_before(2.5, lambda: supervisor.family_status["memory"]["status"] == "degraded")
            assert sum(item.count for item in supervisor.processing_observations["memory"].discovery_durations) == 3
            await clock.settle_before(3.5, lambda: True)
            assert supervisor.family_status["memory"]["status"] == "degraded"
            assert sum(item.count for item in supervisor.processing_observations["memory"].discovery_durations) == 4
            await clock.settle_before(4.5, lambda: supervisor.family_status["memory"]["status"] == "leader")
            assert sum(item.count for item in supervisor.processing_observations["memory"].discovery_durations) == 5

    asyncio.run(scenario())


def test_discovery_failure_logs_bypass_rate_limit(tmp_path, caplog):
    for _ in range(32):
        if not allow_processing_failure_log("", "artifact_processing.failed", "processing_failed", None):
            break
    else:
        pytest.fail("expected processing failure log limiter to saturate")
    assert not allow_processing_failure_log("", "artifact_processing.failed", "processing_failed", None)

    class FailingReconcile:
        async def reconcile(self, after_scope_id, limit, *, fence):
            raise RuntimeError

    async def scenario():
        async with _profile(tmp_path, "discovery-log-limit") as profile:
            with caplog.at_level(logging.ERROR, logger="powercontext.builtin.runtime.artifact_processing"):
                async with ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=(
                        ArtifactProcessingBinding(
                            "memory-binding", "memory", _Launcher(profile.database), pending_provider=FailingReconcile()
                        ),
                    ),
                    lease_mode="single-process",
                    oceanbase_tick_seconds=1,
                ) as supervisor:
                    await _wait(
                        lambda: dict(supervisor.processing_observations["memory"].error_counts).get("internal", 0) >= 1
                    )
                    assert any(
                        getattr(record, "event", None) == "artifact_processing.failed"
                        and getattr(record, "stage", None) == "scope_discovery"
                        for record in caplog.records
                    )

    asyncio.run(scenario())


def test_saturated_discovery_completes_recovery_without_waiting_for_worker(tmp_path, monkeypatch):
    class Reconcile:
        failures = 3

        async def reconcile(self, after_scope_id, limit, *, fence):
            if self.failures:
                self.failures -= 1
                raise RuntimeError
            return None

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with _profile(tmp_path, "saturated-discovery") as profile:
            await _request(profile.database, "memory-binding", "scope")
            gate = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"scope": gate})
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("memory-binding", "memory", launcher, pending_provider=Reconcile()),
                ),
                lease_mode="single-process",
                oceanbase_tick_seconds=1,
            ) as supervisor:
                await clock.settle_before(3.5, lambda: bool(launcher.assignments))
                assert supervisor.family_status["memory"]["status"] == "degraded"
                # The second success comes with the next scan interval, while the only Worker slot is taken.
                await clock.settle_before(4.5, lambda: supervisor.family_status["memory"]["status"] == "leader")
                assert supervisor.status.value == "leader"
                assert supervisor.family_status["memory"]["used_workers"] == 1
                supervisor.wake()
                await clock.settle_before(65, lambda: True)  # Also cross idle pending-observation deadlines.
                assert supervisor.family_status["memory"]["status"] == "leader"
                assert supervisor.family_status["memory"]["completed"] == 0
                gate.set()
                await clock.settle_before(65, lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert supervisor.family_status["memory"]["status"] == "leader"

    asyncio.run(scenario())


@pytest.mark.parametrize("failures_before_loss", [2, 3])
def test_discovery_streak_does_not_cross_leadership_terms(tmp_path, monkeypatch, failures_before_loss):
    class Reconcile:
        def __init__(self):
            self.failures_until_loss = failures_before_loss

        async def reconcile(self, after_scope_id, limit, *, fence):
            if self.failures_until_loss == 0:
                self.failures_until_loss = -1
                raise ArtifactProcessingLeadershipLostError(fence.supervisor_group, fence.holder_id, 0)
            self.failures_until_loss -= 1
            raise RuntimeError

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with (
            _profile(tmp_path, "discovery-new-term") as profile,
            ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding", "memory", _Launcher(profile.database), pending_provider=Reconcile()
                    ),
                ),
                lease_mode="single-process",
                oceanbase_tick_seconds=1,
            ) as supervisor,
        ):
            old_fence = supervisor.fence
            await clock.settle_before(failures_before_loss + 2, lambda: supervisor.fence != old_fence)
            assert supervisor.fence is not None
            assert supervisor.family_status["memory"]["status"] == "leader"
            await clock.settle_before(
                failures_before_loss + 3, lambda: supervisor.family_status["memory"]["status"] == "degraded"
            )

    asyncio.run(scenario())


def test_automatic_scan_restart_reuses_frozen_members_without_double_admission(tmp_path, monkeypatch):
    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with _profile(tmp_path, "scan-restart") as profile:
            for scope in ("a", "b", "c", "d", "e"):
                await _request(profile.database, "memory-binding", scope, requested=False)
            blocked = _Launcher(profile.database, gates={"a": asyncio.Event()})
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding", "memory", blocked, automatic_processing_interval=timedelta(hours=1)
                    ),
                ),
                lease_mode="single-process",
                discovery_page_size=2,
            ):
                await _wait(lambda: bool(blocked.assignments))
            async with profile.database.transaction() as connection:
                before = await ArtifactProcessingBindingStateRepository().load(connection, "memory-binding")
            assert before is not None
            assert before.scan_in_progress
            await _request(profile.database, "memory-binding", "late", requested=False)
            recovered = _Launcher(profile.database)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding", "memory", recovered, automatic_processing_interval=timedelta(hours=1)
                    ),
                ),
                lease_mode="single-process",
                discovery_page_size=2,
            ) as supervisor:
                await clock.settle_before(1.0, lambda: supervisor.family_status["memory"]["completed"] == 5)
                after = await _wait_scan_finished(profile.database, "memory-binding")
                assert after is not None
                assert after.scan_generation == before.scan_generation and not after.scan_in_progress
                assert after.last_schedule_checkpoint_at == before.last_schedule_checkpoint_at
                for scope in ("a", "b", "c", "d", "e"):
                    row = await _intent(profile.database, "memory-binding", scope)
                    assert row.requested_generation == row.handled_generation == 1
                assert (await _intent(profile.database, "memory-binding", "late")).requested_generation == 0

    asyncio.run(scenario())


def test_new_requests_preserve_failure_count_until_success(tmp_path, caplog):
    async def scenario():
        async with _profile(tmp_path, "retry-generations") as profile:
            await _request(profile.database, "memory-binding", "scope")
            attempts = 0

            async def intermittent_failure(_work):
                nonlocal attempts
                attempts += 1
                if attempts in (1, 2, 4):
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=intermittent_failure)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                retry_base_seconds=0.1,
                retry_cap_seconds=0.2,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                await _request(profile.database, "memory-binding", "scope", dirty=False)
                supervisor.wake("memory-binding")
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                await _request(profile.database, "memory-binding", "scope", dirty=False)
                supervisor.wake("memory-binding")
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 2)
            retry_counts = [
                record.retry_count
                for record in caplog.records
                if getattr(record, "scope", None) == "scope" and getattr(record, "stage", None) == "worker"
            ]
            assert retry_counts == [1, 2, 1]

    asyncio.run(scenario())


def test_large_failure_population_stays_within_the_queue_limit_and_reaches_the_healthy_suffix(tmp_path, caplog):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)
    queue_limit = 100
    workers = 16

    async def scenario():
        async with _profile(tmp_path, "retry-budget") as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                # Several times the queue limit, all of them due again shortly after they fail.
                for number in range(4 * queue_limit):
                    await intents.request(connection, f"failed-{number:04}", "memory-binding")
                await intents.request(connection, "healthy-tail", "memory-binding")

            async def permanent_failure(work):
                if work.scope_id != "healthy-tail":
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=permanent_failure)
            async with _CycleSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher, max_workers=workers),),
                lease_mode="single-process",
                queue_limit=queue_limit,
                retry_base_seconds=0.5,
                retry_cap_seconds=0.5,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=120)
                assert (await _intent(profile.database, "memory-binding", "healthy-tail")).handled_generation == 1
                # Failures live on their intent rows. What this process holds is bounded by the queue.
                assert supervisor.max_queued <= queue_limit

    asyncio.run(scenario())


@pytest.mark.parametrize("admission", ["requested", "automatic"])
def test_continuously_due_retries_do_not_starve_fresh_discovery(tmp_path, caplog, admission):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "continuously-due") as profile:
            for number in range(12):
                await _request(profile.database, "memory-binding", f"bad-{number:02}")
            await _request(profile.database, "memory-binding", "healthy-tail", requested=admission == "requested")

            async def always_bad(work):
                if work.scope_id != "healthy-tail":
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=always_bad)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding",
                        "memory",
                        launcher,
                        max_workers=2,
                        automatic_processing_interval=timedelta(hours=1) if admission == "automatic" else None,
                    ),
                ),
                lease_mode="single-process",
                queue_limit=2,
                retry_base_seconds=0.001,
                retry_cap_seconds=0.001,
                retry_jitter=lambda *_: 1,
                discovery_page_size=4,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=30)
                assert (await _intent(profile.database, "memory-binding", "healthy-tail")).handled_generation == 1

    asyncio.run(scenario())


def test_control_conflict_ends_the_claim_and_keeps_the_failure_history(tmp_path, caplog):
    async def scenario():
        retry_delay = 3600
        async with _profile(tmp_path, "conflict-history") as profile:
            await _request(profile.database, "memory-binding", "scope")
            attempts = 0

            async def fail_conflict_fail(_work):
                nonlocal attempts
                attempts += 1
                if attempts == 2:
                    return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
                raise RuntimeError

            launcher = _Launcher(profile.database, on_work=fail_conflict_fail)
            observed = _ObservedIntents()
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                intents=observed,
                scan_interval_seconds=0.01,
                retry_base_seconds=retry_delay,
                retry_cap_seconds=retry_delay,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 1)
                first = await _schedule(profile.database, "memory-binding", "scope")
                await _elapse(profile.database, "memory-binding", "scope", retry_delay)
                # The conflict is not a recovery: the stored report stays, so the Scope is due at once
                # and its next failure continues the count.
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 2)
                assert attempts == 3
                await observed.more_request_scans()
                assert attempts == 3
                row = await _schedule(profile.database, "memory-binding", "scope")
                assert row.claim_token is None and row.report.failures == 2
                # Only the two failures wrote a report.
                assert row.report_generation == first.report_generation + 1
            retry_counts = [
                record.retry_count
                for record in caplog.records
                if getattr(record, "scope", None) == "scope" and getattr(record, "stage", None) == "worker"
            ]
            assert retry_counts == [1, 2]
            assert dict(supervisor.processing_observations["memory"].retry_counts) == {"conflict": 1, "failure": 2}

    asyncio.run(scenario())


@pytest.mark.parametrize("admission", ["requested", "automatic"])
def test_large_blocked_population_does_not_launch_workers_or_starve_healthy_tail(tmp_path, caplog, admission):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "terminal-overflow") as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                # Several times the default queue limit of 100.
                for number in range(400):
                    scope = f"blocked-{number:04}"
                    await intents.mark_dirty(connection, scope, "topic-binding")
                    if admission == "requested":
                        await intents.request(connection, scope, "topic-binding")
                await intents.mark_dirty(connection, "healthy-tail", "topic-binding")
                if admission == "requested":
                    await intents.request(connection, "healthy-tail", "topic-binding")

            async def check(_connection, scope, _binding):
                return None if scope == "healthy-tail" else ArtifactProcessingBlock("frontier", "domain", "terminal")

            launcher = _Launcher(profile.database)
            async with _CycleSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "topic-binding",
                        "topic-memory",
                        launcher,
                        work_block=check,
                        automatic_processing_interval=timedelta(hours=1) if admission == "automatic" else None,
                    ),
                ),
                lease_mode="single-process",
                blocked_check_seconds=600,
            ) as supervisor:
                # Checking 400 durable intents performs real SQLite I/O. The recheck interval is
                # longer than the observation window, so a recheck cannot hide a failure to
                # advance to the healthy tail.
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1, timeout_seconds=120)
                assert [a.scope_id for a in launcher.assignments] == ["healthy-tail"]
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                assert supervisor.max_queued <= 100
                assert (await _intent(profile.database, "topic-binding", "blocked-0000")).handled_generation == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("error_type", [OSError, TimeoutError])
def test_work_admission_error_isolates_one_scope_and_preserves_transient_backoff(tmp_path, caplog, error_type):
    caplog.set_level(logging.ERROR, logger=processing.__name__)

    def admission_failures():
        return [r for r in caplog.records if getattr(r, "stage", None) == "work_admission"]

    async def scenario():
        retry_delay = 3600
        async with _profile(tmp_path, "admission-error") as profile:
            await _request(profile.database, "topic-binding", "bad")
            await _request(profile.database, "topic-binding", "healthy")

            async def check(_connection, scope, _binding):
                if scope == "bad":
                    raise error_type
                return None

            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=check),),
                lease_mode="single-process",
                intents=observed,
                scan_interval_seconds=0.01,
                retry_base_seconds=retry_delay,
                retry_cap_seconds=retry_delay,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                await _wait(lambda: len(admission_failures()) == 1)
                await _request(profile.database, "topic-binding", "bad", dirty=False)
                supervisor.wake("topic-binding")
                await observed.more_request_scans()
                assert [a.scope_id for a in launcher.assignments] == ["healthy"]
                assert supervisor.status is processing.ArtifactProcessingSupervisorStatus.LEADER
                records = admission_failures()
                assert len(records) == 1 and records[0].scope == "bad"
                row = await _schedule(profile.database, "topic-binding", "bad")
                assert row.claim_token is None and row.handled_generation == 0
                assert (row.report.category, row.report.failures, row.report.stage) == ("failure", 1, "work_admission")
                await _elapse(profile.database, "topic-binding", "bad", retry_delay)
                await _wait(lambda: len(admission_failures()) == 2)
                assert [a.scope_id for a in launcher.assignments] == ["healthy"]
                assert (await _intent(profile.database, "topic-binding", "bad")).handled_generation == 0

    asyncio.run(scenario())


def test_a_request_made_during_admission_runs_in_a_later_invocation(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "retry-generation") as profile:
            initial = await _request(profile.database, "topic-binding", "scope")
            launcher = _Launcher(profile.database)
            retry_generation = None

            async def admit(connection, scope, binding):
                nonlocal retry_generation
                if retry_generation is None:
                    # A retry or an independent flush lands after the claim and before the Worker starts.
                    retry = await ArtifactProcessingIntentRepository().request(connection, scope, binding)
                    retry_generation = retry.requested_generation
                return None

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=admit),),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 2)
                assert retry_generation == initial.requested_generation + 1
                # The first invocation acknowledges only what it claimed; the later request is not folded into it.
                assert [work.claimed_request_generation for work in launcher.assignments] == [
                    initial.requested_generation,
                    retry_generation,
                ]
                assert (
                    await _intent(profile.database, "topic-binding", "scope")
                ).handled_generation == retry_generation

    asyncio.run(scenario())


def test_slow_admission_page_does_not_monopolize_other_families(tmp_path, caplog):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "slow-admission") as profile:
            for number in range(3):
                await _request(profile.database, "topic-binding", f"slow-{number}")
            await _request(profile.database, "memory-binding", "healthy")
            checked = []
            checks_before_work = []

            async def unavailable(_connection, scope, _binding):
                checked.append(scope)
                await asyncio.Event().wait()

            async def healthy_work(_assignment):
                checks_before_work.append(tuple(checked))

            topic = _Launcher(profile.database)
            memory = _Launcher(profile.database, on_work=healthy_work)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "topic-binding", "topic-memory", topic, max_workers=3, work_block=unavailable
                    ),
                    ArtifactProcessingBinding("memory-binding", "memory", memory),
                ),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                # A timing-out page must yield its admission budget before
                # visiting every slow Scope, allowing the peer Family to work.
                assert len(checks_before_work) == 1 and len(checks_before_work[0]) < 3
                assert not topic.assignments
                assert (await _intent(profile.database, "memory-binding", "healthy")).handled_generation == 1
                assert supervisor.status is processing.ArtifactProcessingSupervisorStatus.LEADER

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (OSError("private-probe-sentinel"), "OSError"),
        (TimeoutError("private-probe-sentinel"), "TimeoutError"),
        (None, "TimeoutError"),
        (MigrationError("storage_lock_contention", "private-probe-sentinel"), "storage_lock_contention"),
    ],
    ids=["io", "timeout", "deadline", "storage-lock"],
)
def test_blocked_recheck_errors_preserve_spacing_and_diagnostics_across_requests_and_wakes(
    tmp_path, caplog, failure, expected_code
):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "blocked-recheck") as profile:
            await _request(profile.database, "topic-binding", "blocked")
            checks = 0
            block = ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit")

            async def check(_connection, _scope, _binding):
                nonlocal checks
                checks += 1
                if checks in (2, 3):
                    if failure is not None:
                        raise failure
                    await asyncio.Event().wait()
                return block

            launcher = _Launcher(profile.database)
            observed = _ObservedIntents()
            # Long enough for an immediate check and its report write on a slow machine.
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=check),),
                lease_mode="single-process",
                intents=observed,
                scan_interval_seconds=0.01,
                blocked_check_seconds=60,
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda *_: 1,
                admission_probe_timeout_seconds=1.0,
            ) as supervisor:
                await _wait(
                    lambda: any(getattr(r, "event", None) == "artifact_processing.blocked" for r in caplog.records)
                )
                for expected_checks in (2, 3):
                    # A new request does not shorten the interval.
                    await _request(profile.database, "topic-binding", "blocked", dirty=False)
                    supervisor.wake("topic-binding")
                    await observed.more_request_scans()
                    assert checks == expected_checks - 1
                    await _elapse(profile.database, "topic-binding", "blocked", 60)
                    await _wait(lambda expected=expected_checks: checks >= expected)
                    # An unsuccessful recheck must retain the terminal interval across wakes and scans.
                    supervisor.wake("topic-binding")
                    await observed.more_request_scans()
                    assert checks == expected_checks
                await _request(profile.database, "topic-binding", "blocked", dirty=False)
                await _elapse(profile.database, "topic-binding", "blocked", 60)
                await _wait(lambda: checks == 4)
                await observed.more_request_scans()
                assert checks == 4 and not launcher.assignments
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                intent = await _intent(profile.database, "topic-binding", "blocked")
                assert intent.requested_generation == 4 and intent.handled_generation == 0
                blocked_logs = [r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"]
                assert len(blocked_logs) == 1
                assert blocked_logs[0].processing_stage == "generation"
                assert blocked_logs[0].failure_reason == "usage_limit"
                assert blocked_logs[0].failure_location == "window_attempt_limit"
                assert not [r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.failed"]
                recheck_logs = [
                    r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.block_recheck_failed"
                ]
                assert [record.error_code for record in recheck_logs] == [expected_code]
                assert "private-probe-sentinel" not in caplog.text

    asyncio.run(scenario())


def test_admission_quantum_exhaustion_does_not_charge_a_healthy_scope(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "admission-quantum") as profile:
            await _request(profile.database, "topic-binding", "prefix")
            await _request(profile.database, "topic-binding", "healthy")
            await _request(profile.database, "memory-binding", "peer")

            async def check(_connection, scope, _binding):
                await asyncio.sleep(0.22 if scope == "prefix" else 0.18)
                return (
                    ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit") if scope == "prefix" else None
                )

            topic = _Launcher(profile.database)
            memory = _Launcher(profile.database)
            # Both checks run in one pass and together exceed the shared allowance, while each stays
            # far inside its own timeout.
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("topic-binding", "topic-memory", topic, max_workers=2, work_block=check),
                    ArtifactProcessingBinding("memory-binding", "memory", memory),
                ),
                lease_mode="single-process",
                retry_base_seconds=60,
                retry_jitter=lambda *_: 1,
                discovery_timeout_seconds=0.3,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                assert [a.scope_id for a in topic.assignments] == ["healthy"]
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                assert (await _intent(profile.database, "topic-binding", "healthy")).handled_generation == 1
                assert (await _intent(profile.database, "topic-binding", "prefix")).handled_generation == 0
                assert not [r for r in caplog.records if getattr(r, "stage", None) == "work_admission"]

    asyncio.run(scenario())


def test_scope_behind_repeatedly_requested_slow_checks_gets_its_turn(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "admission-tail") as profile:
            for scope in ("slow-a", "slow-b", "healthy"):
                await _request(profile.database, "topic-binding", scope)
            checked: list[str] = []

            async def check(connection, scope, binding):
                checked.append(scope)
                if scope == "healthy":
                    return None
                # Each slow Scope is requested again while its check runs. The request does not bring a blocked
                # Scope back before its recheck time, so it cannot stay ahead of the healthy one.
                await ArtifactProcessingIntentRepository().request(connection, scope, binding)
                await asyncio.sleep(0.2)
                return ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit")

            launcher = _Launcher(profile.database)
            # The two checks before the healthy Scope use up the shared allowance of every pass.
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "topic-binding", "topic-memory", launcher, max_workers=3, work_block=check
                    ),
                ),
                lease_mode="single-process",
                scan_interval_seconds=0.01,
                blocked_check_seconds=60,
                discovery_timeout_seconds=0.3,
                retry_jitter=lambda *_: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                assert [a.scope_id for a in launcher.assignments] == ["healthy"]
                assert (await _intent(profile.database, "topic-binding", "healthy")).handled_generation == 1
                # The healthy Scope ran after the first pass that could not reach it.
                assert checked[:3] == ["slow-a", "slow-b", "healthy"]

    asyncio.run(scenario())


def test_explicit_request_runs_while_automatic_discovery_keeps_failing(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "automatic-failure") as profile:
            await _request(profile.database, "memory-binding", "dirty", requested=False)
            await _request(profile.database, "memory-binding", "requested", dirty=False)
            filtered = 0

            async def failing_filter(_connection, _scopes):
                nonlocal filtered
                filtered += 1
                raise RuntimeError

            launcher = _Launcher(profile.database)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding(
                        "memory-binding",
                        "memory",
                        launcher,
                        automatic_processing_interval=timedelta(days=30),
                        automatic_scope_filter=failing_filter,
                    ),
                ),
                lease_mode="single-process",
                scan_interval_seconds=0.01,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert filtered >= 1
                assert [a.scope_id for a in launcher.assignments] == ["requested"]
                assert (await _intent(profile.database, "memory-binding", "dirty")).requested_generation == 0

    asyncio.run(scenario())


def test_worker_blocked_log_carries_diagnostics(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "blocked-diagnostics") as profile:
            await _request(profile.database, "topic-binding", "blocked")

            async def blocked(_assignment):
                error = ArtifactProcessingBlockedError(
                    ArtifactProcessingBlock("0", "topic_memory", "window_attempt_limit", (("attempts", 3),))
                )
                attach_diagnostics(
                    error,
                    ProcessingDiagnostics(
                        stage=ProcessingStage.GENERATION,
                        reason=ProcessingFailureReason.USAGE_LIMIT,
                        failure_location="window_attempt_limit",
                    ),
                )
                raise error

            launcher = _Launcher(profile.database, on_work=blocked)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher),),
                lease_mode="single-process",
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda *_: 1,
                blocked_check_seconds=60,
            ) as supervisor:
                await _wait(
                    lambda: any(getattr(r, "event", None) == "artifact_processing.blocked" for r in caplog.records)
                )
                logs = [r for r in caplog.records if getattr(r, "event", None) == "artifact_processing.blocked"]
                assert len(logs) == 1
                record = logs[0]
                assert record.stage == "topic_memory" and record.error_code == "window_attempt_limit"
                assert record.attempts == 3
                assert record.processing_stage == "generation"
                assert record.failure_reason == "usage_limit"
                assert record.failure_location == "window_attempt_limit"
                assert supervisor.family_status["topic-memory"]["failed"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"discovery_page_delay_seconds": -0.01}, "discovery page delay"),
        ({"discovery_page_delay_seconds": math.nan}, "discovery page delay"),
        ({"discovery_page_delay_seconds": math.inf}, "discovery page delay"),
        ({"discovery_page_delay_seconds": -math.inf}, "discovery page delay"),
        ({"discovery_timeout_seconds": 0.0}, "discovery timeout"),
        ({"discovery_timeout_seconds": math.nan}, "discovery timeout"),
        ({"discovery_timeout_seconds": math.inf}, "discovery timeout"),
        ({"admission_probe_timeout_seconds": 0.0}, "admission probe timeout"),
        ({"admission_probe_timeout_seconds": math.nan}, "admission probe timeout"),
        ({"admission_probe_timeout_seconds": math.inf}, "admission probe timeout"),
    ],
)
def test_supervisor_rejects_non_finite_or_out_of_range_discovery_budgets(tmp_path, kwargs, match):
    async def scenario():
        async with _profile(tmp_path, "invalid-discovery-budgets") as profile:
            launcher = _Launcher(profile.database)
            binding = ArtifactProcessingBinding("memory-binding", "memory", launcher)
            with pytest.raises(ValueError, match=match):
                ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=(binding,),
                    lease_mode="single-process",
                    **kwargs,
                )

    asyncio.run(scenario())


def test_supervisor_accepts_zero_discovery_page_delay(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "zero-discovery-delay") as profile:
            await _request(profile.database, "memory-binding", "scope-a")
            await _request(profile.database, "memory-binding", "scope-b")
            launcher = _Launcher(profile.database)
            binding = ArtifactProcessingBinding("memory-binding", "memory", launcher)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(binding,),
                lease_mode="single-process",
                scan_interval_seconds=0.05,
                discovery_page_size=1,
                discovery_page_delay_seconds=0.0,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 2)
                assert {a.scope_id for a in launcher.assignments} == {"scope-a", "scope-b"}

    asyncio.run(scenario())


def test_rule_refresh_keeps_running_workers_and_queued_requests(tmp_path):
    from powercontext.server.config_manager import ConfigSnapshot
    from powercontext.server.configuration_values import resolve_settings

    async def scenario():
        async with _profile(tmp_path, "refresh-rules") as profile:
            blocked = asyncio.Event()
            memory = _Launcher(profile.database, gates={"a": blocked, "b": blocked})
            for scope in ("a", "b", "c"):
                await _request(profile.database, "memory-binding", scope)
            snapshot = ConfigSnapshot.fixed(resolve_settings({}, {"memory_max_workers": 2}))
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", memory, managed_schedule=True),),
                lease_mode="single-process",
                configuration=lambda: snapshot.values,
            ) as supervisor:
                await _wait(lambda: len(memory.assignments) == 2)
                original = supervisor.fence
                snapshot = ConfigSnapshot.fixed(
                    resolve_settings({}, {"memory_max_workers": 1, "memory_schedule_seconds": 60})
                )
                supervisor.wake()
                await _wait(lambda: supervisor.family_status["memory"]["automatic_processing_enabled"])
                assert supervisor.family_status["memory"]["max_workers"] == 1
                assert supervisor.family_status["memory"]["used_workers"] == 2
                assert not memory.terminated
                snapshot = ConfigSnapshot.fixed(resolve_settings({}, {"memory_schedule_seconds": None}))
                supervisor.wake()
                await _wait(lambda: not supervisor.family_status["memory"]["automatic_processing_enabled"])
                blocked.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 3)
                assert supervisor.fence == original
                assert (await _intent(profile.database, "memory-binding", "c")).handled_generation == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("family", ["memory", "topic-memory", "experience", "profile", "handoff", "prompt", "skill"])
def test_each_family_updates_dispatch_quota_and_deadline(tmp_path, family):
    from powercontext.server.config_manager import ConfigSnapshot
    from powercontext.server.configuration_values import resolve_settings

    async def scenario():
        async with _profile(tmp_path, "dispatch") as profile:
            first = asyncio.Event()
            launcher = _Launcher(profile.database, gates={"a": first, "b": asyncio.Event()})
            binding = f"{family}-binding"
            prefix = family.replace("-", "_")
            snapshot = ConfigSnapshot.fixed(resolve_settings({}, {f"{prefix}_max_workers": 1}))
            await _request(profile.database, binding, "a")
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding(binding, family, launcher, managed_schedule=True),),
                configuration=lambda: snapshot.values,
                lease_mode="single-process",
                retry_base_seconds=10,
            ) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                await _request(profile.database, binding, "b")
                snapshot = ConfigSnapshot.fixed(
                    resolve_settings({}, {f"{prefix}_max_workers": 2, f"{prefix}_worker_timeout_seconds": 0.1})
                )
                supervisor.wake()
                await _wait(lambda: supervisor.family_status[family]["timeouts"] == 1)
                assert launcher.terminated == ["b"]
                assert supervisor.family_status[family]["used_workers"] == 1
                first.set()
                await _wait(lambda: supervisor.family_status[family]["completed"] == 1)
                assert (await _intent(profile.database, binding, "b")).handled_generation == 0

    asyncio.run(scenario())
