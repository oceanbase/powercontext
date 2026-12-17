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
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import timedelta

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import insert

from powercontext.builtin import processing_diagnostics
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import ArtifactProcessingLeadershipLostError
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingLeaseRepository,
)
from powercontext.builtin.persistence.tables import SHARED_TABLES, SOURCE_JOURNAL_HEADS_TABLE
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
from powercontext.builtin.runtime.processing_discovery import SourceProcessingPendingProvider
from powercontext.builtin.sources import SourceCursor
from powercontext.server.tracing import ServerTracing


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
        self.retry_times = []
        monkeypatch.setattr(processing, "asyncio", self)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_running_loop(self):
        return _SchedulerLoop(self)

    def retry_jitter(self):
        self.retry_times.append(self.now)
        return 1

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
                await ArtifactProcessingLeaseRepository().require_fence(connection, work.fence)
                intents = ArtifactProcessingIntentRepository()
                row = await intents.load(connection, work.scope_id, work.binding_name, for_update=True)
                assert row is not None
                await intents.acknowledge(
                    connection,
                    work.scope_id,
                    work.binding_name,
                    work.claimed_request_generation,
                    clean_generation=row.dirty_generation,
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

    async def scan(self, connection, binding_name, /, **kwargs):
        self.scans.append((binding_name, dict(kwargs)))
        return await super().scan(connection, binding_name, **kwargs)


class _CycleSupervisor(ArtifactProcessingSupervisor):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.cycles = 0
        self.max_resident = 0

    async def __aenter__(self):
        await self.start()
        return self

    async def _cycle(self):
        self.cycles += 1
        await super()._cycle()
        for state in self.family_status.values():
            resident = int(state["retry_wait"]) + int(state["ready"]) + int(state["used_workers"])
            self.max_resident = max(self.max_resident, resident)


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
                retry_jitter=lambda: 1,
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
                retry_base_seconds=0.1,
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


def test_retry_backoff_is_quiet_and_failure_does_not_starve_other_scopes(tmp_path, monkeypatch):
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 2)

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        retry_delay = 1
        async with _profile(tmp_path, "fair-retry") as profile:
            for scope in ("bad", "a", "b", "c", "d", "e"):
                await _request(profile.database, "memory-binding", scope)

            async def fail_bad(work):
                if work.scope_id == "bad":
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=fail_bad)
            observed = _ObservedIntents()
            async with _CycleSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                intents=observed,
                retry_base_seconds=retry_delay,
                retry_cap_seconds=retry_delay,
                retry_jitter=clock.retry_jitter,
                pending_observation_interval_seconds=30,
            ) as supervisor:
                await clock.settle_before(0.5, lambda: supervisor.family_status["memory"]["completed"] == 5)
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 1
                retry_at = clock.retry_times[0] + retry_delay
                before = supervisor.cycles
                scans = list(observed.scans)
                await clock.settle_before(retry_at - 0.1, lambda: True)
                clock.advance_to(retry_at - 0.1)
                await asyncio.sleep(0.1)
                assert supervisor.cycles - before <= 2
                assert observed.scans == scans
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 1
                assert (await _intent(profile.database, "memory-binding", "bad")).handled_generation == 0
                clock.advance_to(retry_at)
                await _wait(lambda: supervisor.family_status["memory"]["failed"] == 2)
                assert Counter(work.scope_id for work in launcher.assignments)["bad"] == 2
                assert supervisor.family_status["memory"]["completed"] == 5
                assert (await _intent(profile.database, "memory-binding", "bad")).handled_generation == 0

    asyncio.run(scenario())


def test_notification_during_requested_scan_revisits_a_scope_behind_frontier(tmp_path, monkeypatch):
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 2)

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
            ) as supervisor:
                await _wait(lambda: len(launcher.assignments) == 1)
                await _request(profile.database, "memory-binding", "first", dirty=False)
                supervisor.wake("memory-binding")
                gate.set()
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 5)
                assert (await _intent(profile.database, "memory-binding", "first")).handled_generation == 1

    asyncio.run(scenario())


def test_automatic_scan_is_bounded_and_excludes_new_registration_until_next_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 2)

    async def scenario():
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
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 5)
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
                oceanbase_tick_seconds=0.01,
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
            outcomes = asyncio.Queue()
            inject = False

            class BindingStates(ArtifactProcessingBindingStateRepository):
                async def load(self, *args, **kwargs):
                    if inject and not await outcomes.get():
                        raise DiscoveryFailure
                    return await super().load(*args, **kwargs)

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", _Launcher(profile.database)),),
                lease_mode="single-process",
                binding_states=BindingStates(),
                oceanbase_tick_seconds=0.01,
            ) as supervisor:
                assert supervisor.family_status["memory"]["status"] == "leader"
                observed = 1  # Initial discovery completed before the binding went idle.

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

                inject = True
                supervisor.wake()
                await finish_discovery(False, "leader")
                await finish_discovery(True, "leader")  # Success breaks the initial failure streak.

                supervisor.wake()  # No further notifications: failures 1 and 2 must schedule retries.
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


def test_discovery_failure_logs_bypass_rate_limit(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(processing_diagnostics, "_failure_log_times", {})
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
                assert supervisor.family_status["memory"]["status"] == "leader"
                assert supervisor.status.value == "leader"
                supervisor.wake()
                await clock.settle_before(570, lambda: True)  # Also cross idle pending-observation deadlines.
                assert supervisor.family_status["memory"]["status"] == "leader"
                assert supervisor.family_status["memory"]["completed"] == 0
                gate.set()
                await clock.settle_before(570, lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert supervisor.family_status["memory"]["status"] == "leader"
                discovery = supervisor.processing_observations["memory"].discovery_durations
                await clock.settle_before(605, lambda: True)
                assert supervisor.processing_observations["memory"].discovery_durations == discovery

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


def test_source_reconciliation_repairs_lag_without_reopening_handled_requests(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "source-reconcile") as profile:
            database = profile.database
            binding = "memory-binding"
            provider = SourceProcessingPendingProvider(database, binding, "memory")
            repository = ArtifactProcessingIntentRepository()
            async with database.transaction() as connection:
                term = await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "holder")
                await connection.execute(
                    insert(SOURCE_JOURNAL_HEADS_TABLE),
                    [{"scope_id": scope, "position": 3} for scope in ("a", "b", "c", "d")],
                )
                for scope, name, position in (("a", binding, 3), ("b", binding, 2), ("b", "other", 3)):
                    await SourceCursorRepository().save(
                        connection, scope, name, SourceCursor(sequence=position), expected_generation=None
                    )
                for scope in ("c", "d"):
                    await repository.mark_dirty(connection, scope, binding)
                    await repository.request(connection, scope, binding)
                await repository.acknowledge(connection, "d", binding, 1, clean_generation=1)
            fence = term.fence("single-process")
            for _ in range(2):
                after = await provider.reconcile(None, 3, fence=fence)
                assert after == "c"
                assert await provider.reconcile(after, 3, fence=fence) is None
                assert await _intent(database, binding, "a") is None
                for scope, dirty, clean, requested, handled in (
                    ("b", 1, 0, 0, 0),
                    ("c", 1, 0, 1, 0),
                    ("d", 2, 1, 1, 1),
                ):
                    row = await _intent(database, binding, scope)
                    assert (row.dirty_generation, row.clean_generation) == (dirty, clean)
                    assert (row.requested_generation, row.handled_generation) == (requested, handled)

    asyncio.run(scenario())


def test_disabled_schedule_clears_inherited_scan_and_keeps_explicit_requests(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "scan-disabled") as profile:
            database = profile.database
            binding = "memory-binding"
            await _request(database, binding, "dirty-only", requested=False)
            async with (
                ArtifactProcessingSupervisor(database=database, bindings=(), lease_mode="oceanbase"),
                database.transaction() as connection,
            ):
                inherited = await ArtifactProcessingBindingStateRepository().start_scan(connection, binding)
            launcher = _Launcher(database)
            async with ArtifactProcessingSupervisor(
                database=database,
                bindings=(ArtifactProcessingBinding(binding, "memory", launcher),),
                lease_mode="oceanbase",
            ) as supervisor:
                cleared = await _wait_scan_finished(database, binding)
                assert cleared.scan_generation == inherited.scan_generation
                assert cleared.last_schedule_checkpoint_at == inherited.last_schedule_checkpoint_at
                await _request(database, binding, "explicit")
                supervisor.wake(binding)
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                assert [item.scope_id for item in launcher.assignments] == ["explicit"]
                assert (await _intent(database, binding, "dirty-only")).requested_generation == 0

    asyncio.run(scenario())


def test_automatic_scan_restart_reuses_frozen_members_without_double_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 2)

    async def scenario():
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
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 5)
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
                retry_jitter=lambda: 1,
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


def test_retry_residency_budget_serves_healthy_suffix_after_large_failure_population(tmp_path, caplog):
    """Keep the inherited 1512 cache budget while requiring progress past it."""
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)
    retry_budget = 1000
    ready_budget = 100
    workers = 16

    async def scenario():
        async with _profile(tmp_path, "retry-budget") as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                for number in range(1200):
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
                retry_base_seconds=0.5,
                retry_cap_seconds=0.5,
                retry_jitter=lambda: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=60)
                assert (await _intent(profile.database, "memory-binding", "healthy-tail")).handled_generation == 1
                # Public residency counters measure the background memory
                # contract without depending on dict layout or eviction order.
                assert supervisor.max_resident <= retry_budget + ready_budget + workers

    asyncio.run(scenario())


@pytest.mark.parametrize("admission", ["requested", "automatic"])
def test_continuously_due_retries_do_not_starve_fresh_discovery(tmp_path, monkeypatch, caplog, admission):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 4)
    monkeypatch.setattr(processing, "_CHANNEL_QUEUE_LIMIT", 2)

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
                retry_base_seconds=0.001,
                retry_cap_seconds=0.001,
                retry_jitter=lambda: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=3)
                assert (await _intent(profile.database, "memory-binding", "healthy-tail")).handled_generation == 1

    asyncio.run(scenario())


def test_overflow_flush_cannot_advance_retry_and_cached_failures_cannot_extend_gate(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)
    monkeypatch.setattr(processing, "_RETRY_STATE_LIMIT", 1)
    monkeypatch.setattr(processing, "_DISCOVERY_PAGE_SIZE", 4)
    monkeypatch.setattr(processing, "_CHANNEL_QUEUE_LIMIT", 2)
    monkeypatch.setattr(processing, "_CONTROL_CONFLICT_RETRY_SECONDS", 0.2)

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        retry_delay = 0.8
        async with _profile(tmp_path, "overflow-pressure") as profile:
            await _request(profile.database, "memory-binding", "cached")
            await _request(profile.database, "memory-binding", "overflow")
            attempts = {"cached": [], "overflow": [], "healthy-tail": []}

            async def pressure(work):
                attempts[work.scope_id].append(clock.now)
                if work.scope_id == "cached":
                    return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
                if work.scope_id == "overflow":
                    raise RuntimeError

            launcher = _Launcher(profile.database, on_work=pressure)
            async with _CycleSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("memory-binding", "memory", launcher),),
                lease_mode="single-process",
                retry_base_seconds=retry_delay,
                retry_cap_seconds=retry_delay,
                retry_jitter=clock.retry_jitter,
            ) as supervisor:
                await clock.settle_before(0.1, lambda: supervisor.family_status["memory"]["failed"] == 1)
                assert supervisor.family_status["memory"]["retry_wait"] == 1
                retry_at = clock.retry_times[0] + retry_delay
                await _request(profile.database, "memory-binding", "overflow", dirty=False)
                await _request(profile.database, "memory-binding", "healthy-tail")
                # Repeated API wakes must respect the omitted key's cooldown.
                before = clock.now
                for number in range(1, 5):
                    clock.advance_to(before + number * 0.04)
                    previous_wait = clock.waiting
                    supervisor.wake("memory-binding")
                    await _wait(lambda previous=previous_wait: clock.waiting is not previous)
                    await clock.settle_before(clock.now, lambda: True)
                    await asyncio.sleep(0.04)
                assert len(attempts["overflow"]) == 1
                # Cached retries keep failing, but cannot keep shifting the
                # finite overflow cohort's gate beyond the original deadline.
                await clock.settle_before(
                    retry_at + retry_delay,
                    lambda: supervisor.family_status["memory"]["completed"] == 1,
                    timeout_seconds=1.5,
                )
                assert len(attempts["cached"]) >= 3
                await _wait(lambda: len(attempts["overflow"]) >= 2, timeout_seconds=1.5)
                assert attempts["overflow"][1] - attempts["overflow"][0] >= 0.78
                assert supervisor.max_resident <= 1 + 4 + 1
                assert (await _intent(profile.database, "memory-binding", "healthy-tail")).handled_generation == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("admission", ["requested", "automatic"])
def test_terminal_cache_overflow_does_not_launch_blocked_workers_or_starve_healthy_tail(tmp_path, caplog, admission):
    caplog.set_level(logging.CRITICAL, logger=processing.__name__)

    async def scenario():
        async with _profile(tmp_path, "terminal-overflow") as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                for number in range(1005):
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
                # Scanning 1005 durable intents performs real SQLite I/O. Keep
                # the observation window below terminal-cache expiry so expiry
                # cannot hide a failure to advance to the healthy tail.
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1, timeout_seconds=120)
                assert [a.scope_id for a in launcher.assignments] == ["healthy-tail"]
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                assert supervisor.max_resident <= 1000 + 100 + 1
                assert (await _intent(profile.database, "topic-binding", "blocked-0000")).handled_generation == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("error_type", [OSError, TimeoutError])
def test_work_admission_error_isolates_one_scope_and_preserves_transient_backoff(
    tmp_path, caplog, monkeypatch, error_type
):
    caplog.set_level(logging.ERROR, logger=processing.__name__)

    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        retry_delay = 1
        async with _profile(tmp_path, "admission-error") as profile:
            await _request(profile.database, "topic-binding", "bad")
            await _request(profile.database, "topic-binding", "healthy")

            async def check(_connection, scope, _binding):
                if scope == "bad":
                    raise error_type
                return None

            launcher = _Launcher(profile.database)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=check),),
                lease_mode="single-process",
                retry_base_seconds=retry_delay,
                retry_jitter=clock.retry_jitter,
            ) as supervisor:
                await clock.settle_before(0.5, lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                await _request(profile.database, "topic-binding", "bad", dirty=False)
                previous_wait = clock.waiting
                supervisor.wake("topic-binding")
                await _wait(lambda: clock.waiting is not previous_wait)
                retry_at = clock.retry_times[0] + retry_delay
                await clock.settle_before(retry_at - 0.1, lambda: True)
                clock.advance_to(retry_at - 0.1)
                await asyncio.sleep(0.1)
                assert [a.scope_id for a in launcher.assignments] == ["healthy"]
                assert supervisor.status is processing.ArtifactProcessingSupervisorStatus.LEADER
                records = [r for r in caplog.records if getattr(r, "stage", None) == "work_admission"]
                assert len(records) == 1 and records[0].scope == "bad"
                assert (await _intent(profile.database, "topic-binding", "bad")).handled_generation == 0
                clock.advance_to(retry_at)
                await _wait(
                    lambda: len([r for r in caplog.records if getattr(r, "stage", None) == "work_admission"]) == 2
                )
                assert [a.scope_id for a in launcher.assignments] == ["healthy"]
                assert (await _intent(profile.database, "topic-binding", "bad")).handled_generation == 0

    asyncio.run(scenario())


def test_worker_claims_the_retry_generation_seen_at_admission(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "retry-generation") as profile:
            initial = await _request(profile.database, "topic-binding", "scope")
            launcher = _Launcher(profile.database)
            retry_generation = None

            async def admit(connection, scope, binding):
                nonlocal retry_generation
                if retry_generation is None:
                    # Make the retry visible after discovery and before admitting the worker.
                    retry = await ArtifactProcessingIntentRepository().request(connection, scope, binding)
                    retry_generation = retry.requested_generation
                return None

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=admit),),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                assert retry_generation == initial.requested_generation + 1
                assert [work.claimed_request_generation for work in launcher.assignments] == [retry_generation]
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

            async def unavailable(connection, scope, binding):
                # A probe may update durable metadata before it times out.
                await ArtifactProcessingIntentRepository().request(connection, scope, binding)
                checked.append(scope)
                await asyncio.Event().wait()

            async def healthy_work(_assignment):
                checks_before_work.append(tuple(checked))

            topic = _Launcher(profile.database)
            memory = _Launcher(profile.database, on_work=healthy_work)
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("topic-binding", "topic-memory", topic, work_block=unavailable),
                    ArtifactProcessingBinding("memory-binding", "memory", memory),
                ),
                lease_mode="single-process",
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1, timeout_seconds=10)
                # A timing-out page must yield its admission budget before
                # visiting every slow Scope, allowing the peer Family to work.
                assert len(checks_before_work) == 1 and len(checks_before_work[0]) < 3
                assert not topic.assignments
                for scope in checks_before_work[0]:
                    intent = await _intent(profile.database, "topic-binding", scope)
                    assert (intent.requested_generation, intent.handled_generation) == (1, 0)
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
def test_blocked_recheck_errors_preserve_spacing_diagnostics_and_explicit_wakes(
    tmp_path, monkeypatch, caplog, failure, expected_code
):
    caplog.set_level(logging.WARNING, logger=processing.__name__)
    monkeypatch.setattr(processing, "_ADMISSION_PROBE_TIMEOUT_SECONDS", 0.3)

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
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(ArtifactProcessingBinding("topic-binding", "topic-memory", launcher, work_block=check),),
                lease_mode="single-process",
                blocked_check_seconds=60,
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda: 1,
            ) as supervisor:
                await _wait(
                    lambda: any(getattr(r, "event", None) == "artifact_processing.blocked" for r in caplog.records)
                )
                for expected_checks in (2, 3):
                    await _request(profile.database, "topic-binding", "blocked", dirty=False)
                    supervisor.wake("topic-binding")
                    await _wait(lambda expected=expected_checks: checks >= expected)
                    # An unsuccessful recheck must retain the terminal interval,
                    # even across wakes that do not represent a newer request.
                    await asyncio.sleep(0.5)
                    supervisor.wake("topic-binding")
                    await asyncio.sleep(0.05)
                    assert checks == expected_checks
                await _request(profile.database, "topic-binding", "blocked", dirty=False)
                supervisor.wake("topic-binding")
                await _wait(lambda: checks == 4)
                await asyncio.sleep(0.05)
                assert not launcher.assignments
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


def test_admission_quantum_exhaustion_does_not_charge_a_healthy_scope(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=processing.__name__)
    monkeypatch.setattr(processing, "_DISCOVERY_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(processing, "_ADMISSION_PROBE_TIMEOUT_SECONDS", 0.3)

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
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(
                    ArtifactProcessingBinding("topic-binding", "topic-memory", topic, work_block=check),
                    ArtifactProcessingBinding("memory-binding", "memory", memory),
                ),
                lease_mode="single-process",
                retry_base_seconds=60,
                retry_jitter=lambda: 1,
            ) as supervisor:
                await _wait(lambda: supervisor.family_status["memory"]["completed"] == 1)
                await _wait(lambda: supervisor.family_status["topic-memory"]["completed"] == 1)
                assert [a.scope_id for a in topic.assignments] == ["healthy"]
                assert supervisor.family_status["topic-memory"]["failed"] == 0
                assert (await _intent(profile.database, "topic-binding", "healthy")).handled_generation == 1
                assert (await _intent(profile.database, "topic-binding", "prefix")).handled_generation == 0
                assert not [r for r in caplog.records if getattr(r, "stage", None) == "work_admission"]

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
                retry_jitter=lambda: 1,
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
