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

"""Processing observations reflect durable outcomes without doing work on reads."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from powercontext.builtin.artifacts.memory.canonical import canonical_json
from powercontext.builtin.persistence.processing_intents import (
    ArtifactProcessingIntentRepository,
    BlockedReport,
    FailureReport,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    ArtifactProcessingSupervisors,
)
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_observation import observe_processing, schedule_observation
from powercontext.builtin.statistics.models import ProcessingObservation


@pytest.mark.parametrize("outcome", ["success", "noop", "hold", "failure", "blocked", "cancelled"])
def test_attempt_observations_preserve_durable_outcomes(tmp_path, outcome):  # noqa: C901 - outcome matrix
    async def scenario():  # noqa: C901 - outcome matrix
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'observations.db'}"), tables=SHARED_TABLES
        ) as profile:
            intents = ArtifactProcessingIntentRepository()
            started = asyncio.Event()

            class Handle:
                async def wait(self):
                    if outcome == "cancelled":
                        started.set()
                        await asyncio.Event().wait()
                    if outcome == "blocked":
                        raise ArtifactProcessingBlockedError(
                            ArtifactProcessingBlock("private-key", "stage", "private-code")
                        )
                    return ArtifactProcessingWorkerCompletion(noop=outcome == "noop", held_count=int(outcome == "hold"))

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    if outcome in {"success", "noop", "hold"}:
                        async with profile.database.transaction() as connection:
                            await intents.acknowledge(
                                connection, "private-scope", "binding", assignment.claimed_request_generation
                            )
                    return Handle()

            async with profile.database.transaction() as connection:
                await intents.request(connection, "private-scope", "binding")
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[ArtifactProcessingBinding("binding", "memory", Launcher())],
                lease_mode="single-process",
            )
            try:
                await supervisor.start()
                if outcome == "cancelled":
                    await asyncio.wait_for(started.wait(), 3)
                    await supervisor.close()
                else:
                    async with asyncio.timeout(3):
                        while not supervisor.processing_observations["memory"].attempt_durations:  # noqa: ASYNC110
                            await asyncio.sleep(0.01)
                        if outcome in {"success", "noop", "hold"}:
                            while supervisor.family_status["memory"]["completed"] == 0:  # noqa: ASYNC110
                                await asyncio.sleep(0.01)
                observation = supervisor.processing_observations["memory"]
                assert len(observation.attempt_durations) == 1
                duration = observation.attempt_durations[0]
                assert duration.outcome == outcome
                assert duration.count == 1
                assert duration.buckets[-1][1] == 1
                assert duration.total_seconds >= 0
                status = supervisor.family_status["memory"]
                assert float(status["requested_snapshot_timestamp_seconds"]) > 0
                assert (float(status["last_acknowledgement_timestamp_seconds"]) > 0) == (
                    outcome in {"success", "noop", "hold"}
                )
                assert "private" not in repr(observation)
                # Repeated snapshot reads do not increment observations or dispatch work.
                assert supervisor.processing_observations == supervisor.processing_observations
            finally:
                await supervisor.close()

    asyncio.run(scenario())


def test_pending_age_tracks_only_observed_pending_work(tmp_path, monkeypatch):
    now = 100.0
    # Control only the supervisor's local observation clock, leaving asyncio's
    # real scheduling clock and operation-duration measurements unchanged.
    monkeypatch.setattr(
        "powercontext.builtin.runtime.artifact_processing.time",
        SimpleNamespace(monotonic=lambda: now, perf_counter=time.perf_counter, time=time.time, sleep=time.sleep),
    )

    async def scenario():
        nonlocal now
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'pending.db'}"), tables=SHARED_TABLES
        ) as profile:

            class Handle:
                async def wait(self):
                    await asyncio.Event().wait()

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    return Handle()

            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[ArtifactProcessingBinding("binding", "memory", Launcher(), max_workers=2)],
                pending_observation_interval_seconds=0.1,
                lease_mode="single-process",
            )
            assert supervisor.family_status["memory"]["requested_snapshot_timestamp_seconds"] == 0
            async with profile.database.transaction() as connection:
                await ArtifactProcessingIntentRepository().request(connection, "scope", "binding")
            await supervisor.start()
            try:
                now = 150.0
                first = supervisor.family_status["memory"]
                assert first["observed_pending_scopes"] == 1
                assert first["oldest_observed_pending_age_seconds"] == 50
                now = 160.0
                second = supervisor.family_status["memory"]
                assert float(second["oldest_observed_pending_age_seconds"]) > float(
                    first["oldest_observed_pending_age_seconds"]
                )
                assert float(second["requested_snapshot_timestamp_seconds"]) >= float(
                    first["requested_snapshot_timestamp_seconds"]
                )
                # A fresh cohort must not inherit an acknowledged predecessor's age,
                # even while the old worker has not yet returned to the supervisor.
                async with profile.database.transaction() as connection:
                    intents = ArtifactProcessingIntentRepository()
                    await intents.acknowledge(connection, "scope", "binding", 1)
                    await intents.request(connection, "scope", "binding")
                now = 200.0
                supervisor.wake()
                async with asyncio.timeout(3):
                    while (  # noqa: ASYNC110 - poll the externally visible discovery observation
                        supervisor.family_status["memory"]["oldest_observed_pending_age_seconds"] != 0
                    ):
                        await asyncio.sleep(0.001)
                renewed = supervisor.family_status["memory"]
                assert renewed["unacknowledged_requests"] == 1
                assert renewed["observed_pending_scopes"] == 1
                assert renewed["oldest_observed_pending_age_seconds"] == 0

            finally:
                await supervisor.close()
            assert supervisor.family_status["memory"]["observed_pending_scopes"] == 0
            assert supervisor.family_status["memory"]["oldest_observed_pending_age_seconds"] == 0
            assert supervisor.family_status["memory"]["supervisor_running"] is False

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "conflict", [ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT, ArtifactProcessingWorkerOutcome.HEAD_CONFLICT]
)
def test_retry_reason_describes_current_event_after_failure(tmp_path, conflict):
    async def scenario():
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'retries.db'}"), tables=SHARED_TABLES
        ) as profile:
            attempts = 0

            class Handle:
                async def wait(self):
                    if attempts == 1:
                        raise RuntimeError("private error")  # noqa: TRY003 - sensitive failure fixture
                    if attempts == 2:
                        return ArtifactProcessingWorkerCompletion(conflict)
                    await asyncio.Event().wait()

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    nonlocal attempts
                    attempts += 1
                    return Handle()

            async with profile.database.transaction() as connection:
                await ArtifactProcessingIntentRepository().request(connection, "scope", "binding")
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[ArtifactProcessingBinding("binding", "memory", Launcher())],
                lease_mode="single-process",
                retry_base_seconds=0.001,
                retry_jitter=lambda *_: 1,
            )
            try:
                await supervisor.start()
                async with asyncio.timeout(3):
                    while attempts < 3:  # noqa: ASYNC110 - public scheduler observation
                        await asyncio.sleep(0.01)
                assert dict(supervisor.processing_observations["memory"].retry_counts) == {"failure": 1, "conflict": 1}
            finally:
                await supervisor.close()

    asyncio.run(scenario())


def test_durable_pending_observation_refreshes_while_worker_capacity_is_full(tmp_path):
    async def scenario():
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'durable-pending.db'}"), tables=SHARED_TABLES
        ) as profile:
            intents = ArtifactProcessingIntentRepository()
            started = asyncio.Event()

            class Handle:
                async def wait(self):
                    started.set()
                    await asyncio.Event().wait()

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    return Handle()

            async with profile.database.transaction() as connection:
                await intents.request(connection, "oldest", "binding")
            for _ in range(2):
                supervisor = ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=[ArtifactProcessingBinding("binding", "memory", Launcher())],
                    lease_mode="single-process",
                    pending_observation_interval_seconds=0.02,
                )
                try:
                    await supervisor.start()
                    await asyncio.wait_for(started.wait(), 3)
                    before = supervisor.family_status["memory"]
                    assert before["used_workers"] == 1
                    assert int(before["unacknowledged_requests"]) >= 1
                    assert float(before["requested_snapshot_timestamp_seconds"]) > 0
                    assert float(before["oldest_observed_pending_age_seconds"]) >= 0
                    assert not {
                        "oldest_pending_timestamp_seconds",
                        "oldest_pending_age_seconds",
                        "pending_age_unknown_scopes",
                    }.intersection(before)
                    # Discovery cannot admit more work while the only worker is
                    # stalled, but the global pending snapshot must still advance.
                    async with profile.database.transaction() as connection:
                        await intents.request(connection, "newer", "binding")
                    async with asyncio.timeout(3):
                        while supervisor.family_status["memory"]["unacknowledged_requests"] != 2:  # noqa: ASYNC110
                            await asyncio.sleep(0.01)
                    assert supervisor.family_status["memory"]["last_acknowledgement_timestamp_seconds"] == 0
                finally:
                    await supervisor.close()
                # Durable backlog survives restart, but the bounded local age resets.
                assert supervisor.family_status["memory"]["oldest_observed_pending_age_seconds"] == 0
                assert supervisor.family_status["memory"]["observed_pending_scopes"] == 0
                started.clear()

    asyncio.run(scenario())


def test_local_pending_history_resets_after_lease_loss_and_reacquisition(tmp_path):
    async def scenario():
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'lease-reset.db'}"), tables=SHARED_TABLES
        ) as profile:
            started = asyncio.Event()

            class Handle:
                async def wait(self):
                    await asyncio.Event().wait()

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    started.set()
                    return Handle()

            async with profile.database.transaction() as connection:
                await ArtifactProcessingIntentRepository().request(connection, "pending-scope", "binding")
            # A node that loses the term does not cancel its Workers. The one started under the first term
            # never exits here, so it keeps its slot, and this node does not start the Scope again meanwhile.
            binding = ArtifactProcessingBinding("binding", "memory", Launcher(), max_workers=2)
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[binding],
                lease_mode="oceanbase",
                oceanbase_lease_seconds=0.6,
                scan_interval_seconds=0.01,
                pending_observation_interval_seconds=0.01,
            )
            try:
                await supervisor.start()
                await asyncio.wait_for(started.wait(), 3)
                initial = supervisor.family_status["memory"]
                assert initial["observed_pending_scopes"] == 1
                assert float(initial["oldest_observed_pending_age_seconds"]) > 0
                # A new embedded term replaces the persisted lease. The original
                # supervisor detects the lost fence through its actual renewal loop.
                async with ArtifactProcessingSupervisor(
                    database=profile.database, bindings=[binding], lease_mode="single-process"
                ):
                    async with asyncio.timeout(3):
                        while (  # noqa: ASYNC110 - wait for public cleanup observations
                            supervisor.family_status["memory"]["supervisor_role"] != "standby"
                            or supervisor.family_status["memory"]["observed_pending_scopes"] != 0
                        ):
                            await asyncio.sleep(0.001)
                    standby = supervisor.family_status["memory"]
                    assert standby["supervisor_running"] is True
                    assert standby["observed_pending_scopes"] == 0
                    assert standby["oldest_observed_pending_age_seconds"] == 0
                    assert standby["unacknowledged_requests"] == 1
                    assert standby["last_acknowledgement_timestamp_seconds"] == 0
                # Closing the replacement revokes its term; the same original
                # supervisor reacquires and repopulates its local observation.
                async with asyncio.timeout(3):
                    while (  # noqa: ASYNC110 - wait for public observations of the new term
                        supervisor.family_status["memory"]["supervisor_role"] != "leader"
                        or supervisor.family_status["memory"]["observed_pending_scopes"] != 1
                    ):
                        await asyncio.sleep(0.001)
                reacquired = supervisor.family_status["memory"]
                assert reacquired["supervisor_role"] == "leader"
                assert reacquired["observed_pending_scopes"] == 1
                assert reacquired["unacknowledged_requests"] == 1
                assert reacquired["last_acknowledgement_timestamp_seconds"] == 0
                assert float(reacquired["requested_snapshot_timestamp_seconds"]) > float(
                    initial["requested_snapshot_timestamp_seconds"]
                )
            finally:
                await supervisor.close()

    asyncio.run(scenario())


_NOW = datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None)


def _row(**columns):
    return {
        "binding_name": "binding",
        "scope_id": "scope",
        "pending_sequence": 1,
        "requested_generation": 0,
        "handled_generation": 0,
        "dirty_generation": 0,
        "clean_generation": 0,
        "claim_token": None,
        "claim_expires_at": None,
        "last_report": None,
        "report_generation": 0,
        **columns,
    }


def _report(category, seconds_ago, **fields):
    at = _NOW - timedelta(seconds=seconds_ago)
    report = FailureReport(
        failures=2,
        failed_at=at,
        request_generation=1,
        error_code="worker_timeout",
        stage="worker",
        worker_id="failed-worker",
        **fields,
    )
    if category == "blocked":
        # The block was found an hour after the failure it replaced.
        report = BlockedReport(
            blocked_at=at,
            request_generation=1,
            block_code="window_attempt_limit",
            stage="topic_memory",
            failure=report.model_copy(update={"failed_at": at - timedelta(hours=1)}),
        )
    return canonical_json(report.model_dump(mode="json"))


_PENDING = {"requested_generation": 1, "dirty_generation": 1}
_HELD = {"claim_token": "worker", "claim_expires_at": _NOW + timedelta(seconds=1)}
_EXPIRED = {"claim_token": "worker", "claim_expires_at": _NOW - timedelta(seconds=1)}


@pytest.mark.parametrize(
    ("columns", "state", "reason"),
    [
        # The first matching row state decides; an expired claim counts as no claim.
        ({**_PENDING, **_HELD, "last_report": _report("failure", 0)}, "running", "executing"),
        ({**_PENDING, **_EXPIRED, "last_report": _report("failure", 0)}, "retry_wait", "retry_backoff"),
        ({**_PENDING, "last_report": _report("failure", 86400)}, "queued", "waiting_dispatch"),
        ({**_PENDING, "last_report": _report("blocked", 0)}, "blocked", "policy_block"),
        ({**_PENDING, **_EXPIRED}, "queued", "waiting_dispatch"),
        (_PENDING, "queued", "waiting_dispatch"),
        ({"dirty_generation": 1}, "dirty", "idle"),
        (
            {"requested_generation": 1, "handled_generation": 1, "dirty_generation": 1, "clean_generation": 1},
            "idle",
            "idle",
        ),
        ({}, "idle", "idle"),
    ],
)
def test_scheduling_state_of_a_scope_is_decided_by_its_intent_row(columns, state, reason):
    observation = schedule_observation(_row(**columns), "memory", _NOW, _NOW.replace(tzinfo=UTC))

    assert (observation.state, observation.reason) == (state, reason)
    assert observation.scheduler_observed
    assert observation.worker_id == ("worker" if state == "running" else None)
    # Only the node that runs the Worker knows for how long, and only the scanning node when it first saw the request.
    assert observation.running_seconds is None and observation.pending_since is None
    assert (observation.next_check_seconds is not None) == (state in {"retry_wait", "blocked"})


def test_scheduling_state_carries_the_stored_failure_or_block_and_local_timing():
    failed = schedule_observation(
        _row(**_PENDING, last_report=_report("failure", 10, trace_id="0" * 31 + "1")),
        None,
        _NOW,
        _NOW.replace(tzinfo=UTC),
    )
    assert (failed.retry_failures, failed.last_error_code, failed.last_error_stage) == (2, "worker_timeout", "worker")
    assert failed.last_error_at == (_NOW - timedelta(seconds=10)).replace(tzinfo=UTC)
    assert (failed.last_error_worker_id, failed.last_error_trace_id) == ("failed-worker", "0" * 31 + "1")
    assert failed.block_code is None and failed.next_check_seconds is not None
    assert 0 < failed.next_check_seconds <= 30 * 2 * 1.2

    blocked = schedule_observation(
        _row(**_PENDING, last_report=_report("blocked", 10)), None, _NOW, _NOW.replace(tzinfo=UTC)
    )
    assert (blocked.block_code, blocked.retry_failures) == ("window_attempt_limit", 2)
    assert blocked.next_check_seconds == 290
    # The failure that the block replaced stays visible while the Scope is blocked.
    assert (blocked.last_error_code, blocked.last_error_stage) == ("worker_timeout", "worker")
    assert blocked.last_error_at == (_NOW - timedelta(seconds=3610)).replace(tzinfo=UTC)
    assert blocked.last_error_worker_id == "failed-worker"
    unfailed = BlockedReport(blocked_at=_NOW, request_generation=1, block_code="window_attempt_limit", stage="x")
    never_failed = schedule_observation(
        _row(**_PENDING, last_report=canonical_json(unfailed.model_dump(mode="json"))),
        None,
        _NOW,
        _NOW.replace(tzinfo=UTC),
    )
    assert (never_failed.state, never_failed.retry_failures, never_failed.last_error_code) == ("blocked", 0, None)

    first_seen = _NOW.replace(tzinfo=UTC) - timedelta(minutes=5)
    samples = [
        ProcessingObservation(
            binding="binding",
            state="running",
            observed_at=_NOW.replace(tzinfo=UTC),
            worker_id=worker,
            running_seconds=seconds,
            attempt_generation=1,
            pending_since=first_seen,
        )
        for worker, seconds in (("worker", 7.0), ("another-worker", 99.0))
    ]
    own = schedule_observation(_row(**_PENDING, **_HELD), None, _NOW, _NOW.replace(tzinfo=UTC), samples)
    assert (own.running_seconds, own.attempt_generation, own.pending_since) == (7.0, 1, first_seen)
    # A local Worker whose claim was replaced does not describe the attempt that holds the row now.
    other = schedule_observation(
        _row(**_PENDING, **{**_HELD, "claim_token": "successor"}), None, _NOW, _NOW.replace(tzinfo=UTC), samples[:1]
    )
    assert (other.state, other.worker_id, other.running_seconds) == ("running", "successor", None)


def test_plugin_binding_observation_carries_its_registered_family(tmp_path):
    async def scenario():
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'plugin-family.db'}"), tables=SHARED_TABLES
        ) as profile:
            started = asyncio.Event()

            class Handle:
                async def wait(self):
                    started.set()
                    await asyncio.Event().wait()

                async def terminate(self):
                    pass

            class Launcher:
                async def start(self, assignment):
                    return Handle()

            async with profile.database.transaction() as connection:
                await ArtifactProcessingIntentRepository().request(connection, "scope", "plugin:notes")
            supervisor = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[ArtifactProcessingBinding("plugin:notes", "notes", Launcher())],
                lease_mode="single-process",
            )
            # A node that registers the binding but runs nothing for the Scope.
            other_node = ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=[ArtifactProcessingBinding("plugin:notes", "notes", Launcher())],
                lease_mode="single-process",
            )
            try:
                await supervisor.start()
                await asyncio.wait_for(started.wait(), 3)
                running = await observe_processing(
                    profile.database, ("scope",), ArtifactProcessingSupervisors((supervisor,))
                )
                elsewhere = await observe_processing(
                    profile.database, ("scope",), ArtifactProcessingSupervisors((other_node,))
                )
            finally:
                await supervisor.close()
            # The Family of a plugin binding comes from its registration, not from a built-in table.
            assert [(item.binding, item.family, item.state) for item in running["scope"]] == [
                ("plugin:notes", "notes", "running")
            ]
            assert [(item.binding, item.family, item.state) for item in elsewhere["scope"]] == [
                ("plugin:notes", "notes", "running")
            ]

    asyncio.run(scenario())
