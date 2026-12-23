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

"""Model failures must stop only the affected work and never acknowledge it."""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import Context
from types import SimpleNamespace

import pytest

from powercontext.builtin.inference.observability import ProviderObservation, current_provider_observer
from powercontext.builtin.inference.processing_calls import processing_calls
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime import (
    BuiltinConfig,
    InferenceConfig,
    RuntimeConfig,
    open_builtin_runtime,
    processing_recovery,
)
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    ArtifactProcessingWorkAssignment,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingModelUsageDelta
from powercontext.builtin.runtime.processing_recovery import ProcessingPaused, ProcessingRecovery
from powercontext.builtin.runtime.worker_observability import worker_model_usage_collector
from tests.builtin.runtime.test_artifact_processing import BINDING, _request, _wait_until
from tests.builtin.runtime.test_processing_queue import _open_queue


def _call(result="success", *, kind="generation", contract="probe", retry_after=None):
    hooks = processing_calls.get()
    assert hooks is not None
    observe, check = hooks
    assert check is not None
    check(kind, contract)
    observe(kind, contract, result, retry_after)


def _fail_across_scopes(recovery, reason="unavailable"):
    for scope in ("a", "b", "a", "c", "b"):
        with recovery.invocation(scope):
            _call(reason)


def test_cooldown_uses_one_real_task_and_never_reopens_from_stale_or_missing_evidence(monkeypatch, caplog):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()
    caplog.set_level(logging.INFO)
    _fail_across_scopes(recovery)
    with recovery.invocation("d"):
        with pytest.raises(ProcessingPaused):
            _call(contract="other")
        _call(kind="embedding")
    with ProcessingRecovery().invocation("a"):
        _call()
    now += 30
    with recovery.invocation("empty"):
        _call(kind="embedding")
    with recovery.invocation("trial"):
        _call("unavailable")
    now += 59
    with recovery.invocation("d"), pytest.raises(ProcessingPaused):
        _call()
    now += 1
    with recovery.invocation("trial"):
        _call()
    with recovery.invocation("after"):
        _call()
    from powercontext.server.logging import JsonFormatter, _HumanContextFilter

    events = [getattr(record, "event", "") for record in caplog.records]
    for record in caplog.records:
        if getattr(record, "event", "").startswith("artifact_processing.model."):
            entry = json.loads(JsonFormatter().format(record))
            assert entry["stage"] == "generation"
            assert entry["reason"] == "unavailable"
            _HumanContextFilter().filter(record)
            assert 'stage="generation"' in record.processing_context
    assert events.count("artifact_processing.model.paused") == events.count("artifact_processing.model.resumed") == 1


def test_single_scope_can_opt_into_short_windows_and_capped_cooldowns(monkeypatch):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery(
        RuntimeConfig(
            model_recovery_window_seconds=2.5,
            model_recovery_failure_threshold=2,
            model_recovery_min_scopes=1,
            model_recovery_initial_cooldown_seconds=1.5,
            model_recovery_max_cooldown_seconds=4,
        )
    )

    def fail():
        with recovery.invocation("only"):
            _call("unavailable")

    fail()
    now += 3
    fail()
    # The first failure has expired. The next one completes the two-call streak.
    assert not recovery.waiting("only", ("generation", ""))
    fail()
    for delay in (1.5, 3, 4, 4):
        now += delay - 0.25
        with pytest.raises(ProcessingPaused):
            fail()
        now += 0.25
        fail()
    now += 4
    with recovery.invocation("only"):
        _call()
    with recovery.invocation("other"):
        _call()


def test_retry_after_can_outlast_the_local_cooldown_cap(monkeypatch):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery(
        RuntimeConfig(
            model_recovery_failure_threshold=1,
            model_recovery_min_scopes=1,
            model_recovery_initial_cooldown_seconds=1,
            model_recovery_max_cooldown_seconds=1,
        )
    )
    with recovery.invocation("first"):
        _call("rate_limit", retry_after=8)
    now += 7
    with recovery.invocation("other"), pytest.raises(ProcessingPaused):
        _call()
    now += 1
    with recovery.invocation("other"):
        _call("rate_limit", retry_after=4)
    now += 3
    with recovery.invocation("first"), pytest.raises(ProcessingPaused):
        _call()
    now += 1
    with recovery.invocation("first"):
        _call()


def test_dedicated_supervisors_share_configured_model_recovery_with_the_runtime(tmp_path):
    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(
                artifact_processing_supervisor_mode="dedicated",
                model_recovery_failure_threshold=2,
                model_recovery_min_scopes=2,
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            controllers = runtime.artifact_processing_supervisor
            assert controllers is not None
            first, second, *_ = controllers.supervisors
            with first._model_recovery.invocation("a"):
                _call("invalid_output")
            with second._model_recovery.invocation("b"):
                _call("invalid_output")
            with runtime._model_recovery.invocation("c"):
                _call(contract="other")
                with pytest.raises(ProcessingPaused):
                    _call()

    asyncio.run(scenario())


def test_recovery_is_exclusive_across_tasks_and_does_not_cancel_inflight_successes(monkeypatch):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()

    async def scenario():
        start = asyncio.Event()
        done = asyncio.Event()

        async def slow_request():
            with recovery.invocation("inflight"):
                start.set()
                await done.wait()
                _call()

        task = asyncio.create_task(slow_request())
        await start.wait()
        _fail_across_scopes(recovery)
        done.set()
        await task
        with recovery.invocation("after"), pytest.raises(ProcessingPaused):
            _call()
        nonlocal now
        now += 30
        start.clear()
        done.clear()
        task = asyncio.create_task(slow_request())
        await start.wait()
        with recovery.invocation("other"), pytest.raises(ProcessingPaused):
            _call()
        done.set()
        await task
        with recovery.invocation("after"):
            _call()

    asyncio.run(scenario())


def test_one_scope_old_samples_and_mixed_causes_do_not_pause_other_work(monkeypatch):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()
    for _ in range(8):
        with recovery.invocation("one"):
            _call("unavailable")
    now += 61
    for scope in ("a", "b", "c", "d"):
        with recovery.invocation(scope):
            _call("unavailable", contract="")
    with recovery.invocation("e"):
        _call("rate_limit", retry_after=50)
    with recovery.invocation("other"):
        _call()
    with recovery.invocation("e"), pytest.raises(ProcessingPaused):
        _call()
    now += 50
    with recovery.invocation("e"):
        _call()


@pytest.mark.parametrize("kind", ["generation", "embedding"])
def test_provider_failures_interrupt_invalid_output_streaks(kind):
    recovery = ProcessingRecovery()
    for i in range(9):
        with recovery.invocation(str(i)):
            _call("invalid_output" if i % 2 == 0 else "unavailable", kind=kind)
    # Only the last invalid output counts towards a new run of five.
    for i in range(4):
        with recovery.invocation(f"more-{i}"):
            _call("invalid_output", kind=kind)
    with recovery.invocation("next"), pytest.raises(ProcessingPaused):
        _call(kind=kind)


def test_repeated_invalid_output_only_pauses_the_matching_contract():
    recovery = ProcessingRecovery()
    _fail_across_scopes(recovery, "invalid_output")
    with recovery.invocation("other"):
        _call(contract="revised")
        _call(kind="embedding")
        with pytest.raises(ProcessingPaused):
            _call()
    with recovery.invocation("other"):
        _call("configuration", kind="embedding")
    with recovery.invocation("new"):
        with pytest.raises(ProcessingPaused):
            _call(kind="embedding", contract="query")
        _call(contract="revised")


@pytest.mark.parametrize(
    ("kind", "reason"), [("generation", "invalid_output"), ("generation", "unavailable"), ("embedding", "rate_limit")]
)
@pytest.mark.parametrize("failures_after_success", [0, 2, 4])
def test_late_report_counts_the_whole_streak_in_call_order(monkeypatch, kind, reason, failures_after_success):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()

    def fail(scope):
        nonlocal now
        now += 1
        with recovery.invocation(scope):
            _call(reason, kind=kind)

    with recovery.invocation("slow"):
        _call(reason, kind=kind)
        # Four workers report independently before the slow worker returns both its calls.
        workers = ("a", "b", "c", "d")
        split = len(workers) - failures_after_success
        for scope in workers[:split]:
            Context().run(fail, scope)
        now += 1
        _call(kind=kind, contract="probe" if reason == "invalid_output" else "other")
        for scope in workers[split:]:
            Context().run(fail, scope)

    # Only failures completed after the success count toward the next pause.
    for index in range(5 - failures_after_success):
        fail(f"next-{index}")
    with recovery.invocation("blocked"), pytest.raises(ProcessingPaused):
        _call(kind=kind)


@pytest.mark.parametrize("reason", ["configuration", "unavailable", "invalid_output"])
def test_late_failures_cannot_reopen_a_recovered_group(monkeypatch, reason):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()

    async def scenario():
        nonlocal now
        observed = asyncio.Event()
        release = asyncio.Event()

        async def delayed_report():
            with recovery.invocation("slow"):
                _call(reason)
                observed.set()
                await release.wait()

        task = asyncio.create_task(delayed_report())
        await observed.wait()
        if reason == "configuration":
            with recovery.invocation("outage"):
                _call(reason)
        else:
            _fail_across_scopes(recovery, reason)
        with recovery.invocation("blocked"), pytest.raises(ProcessingPaused):
            _call()
        now += 31
        with recovery.invocation("trial"):
            _call()
        now += 1
        if reason != "configuration":
            for scope in ("a", "b", "c", "d"):
                with recovery.invocation(scope):
                    _call(reason)
        release.set()
        await task

        # Only a failure observed after recovery can complete the new streak.
        with recovery.invocation("new"):
            _call(reason)
        with recovery.invocation("blocked"), pytest.raises(ProcessingPaused):
            _call()

    asyncio.run(scenario())


def _worker(assignment: ArtifactProcessingWorkAssignment):
    if assignment.scope_id == "outage":
        _call("configuration")
        raise RuntimeError("upstream rejected the deployment")  # noqa: TRY003
    # A healthy first stage finished before the paused generation stage.
    _call(kind="embedding")
    observer = current_provider_observer()
    collector = worker_model_usage_collector.get()
    assert observer is not None and collector is not None
    observer(ProviderObservation("http", "openai", "embedding", "success", status_code=200))
    collector.observer()(0, 10, 1, 2)
    _call()
    raise AssertionError("a paused call reached the provider")  # noqa: TRY003


@pytest.mark.parametrize("kind", ["memory", "database", "redis"])
def test_local_pause_releases_claim_preserving_request_and_report(tmp_path, kind):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'pending.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile, _open_queue(kind, tmp_path) as queue:
            await _request(profile.database, "outage")
            usage = []
            providers = []
            binding = ArtifactProcessingBinding(
                BINDING,
                "topic-memory",
                SpawnArtifactProcessingWorkerLauncher(
                    _worker, reuse=kind == "memory", collect_model_usage=True, collect_provider_observations=True
                ),
                worker_model_usage_observer=usage.append,
                worker_provider_observer=providers.append,
                max_workers=1,
                worker_timeout_seconds=60,
            )
            deferred = asyncio.Event()

            def observe(_family, outcome, _duration):
                if outcome == "deferred":
                    deferred.set()

            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(binding,),
                lease_mode="single-process",
                queue=queue(),
                processing_observer=observe,
                retry_base_seconds=180,
            ) as supervisor:

                async def failed():
                    return supervisor.family_status["topic-memory"]["failed"] == 1

                await _wait_until(failed, timeout_seconds=60)
                await _request(profile.database, "waiting")
                supervisor.wake()
                await asyncio.wait_for(deferred.wait(), 60)
                async with profile.database.transaction() as connection:
                    schedule = await ArtifactProcessingIntentRepository().schedule(connection, "waiting", BINDING)
                    assert schedule is not None and schedule.requested_generation > schedule.handled_generation
                    assert schedule.claim_token is None and schedule.report is None
                assert supervisor.family_status["topic-memory"]["failed"] == 1
                assert supervisor.family_status["topic-memory"]["completed"] == 0
                assert usage[-1] == ArtifactProcessingModelUsageDelta(1, 2)
                assert providers[-1] is not None
                assert [(row.key.capability, row.count) for row in providers[-1].rows] == [("embedding", 1)]

    asyncio.run(scenario())


def test_only_a_matching_call_can_extend_an_expired_pause(monkeypatch):
    now = 100.0
    monkeypatch.setattr(processing_recovery, "time", SimpleNamespace(monotonic=lambda: now))
    recovery = ProcessingRecovery()
    with recovery.invocation("bad-config"):
        _call("configuration")
    now += 30
    with pytest.raises(ValueError, match="local failure"), recovery.invocation("unrelated"):
        _call(kind="embedding")
        raise ValueError("local failure")  # noqa: TRY003
    with recovery.invocation("trial"):
        _call("configuration")
    now += 31
    with recovery.invocation("after"), pytest.raises(ProcessingPaused):
        _call()
    now += 30
    with recovery.invocation("trial"):
        hooks = processing_calls.get()
        assert hooks is not None and hooks[1] is not None
        hooks[1]("generation", "probe")  # Timeout without a definitive result.
    with recovery.invocation("after"), pytest.raises(ProcessingPaused):
        _call()
    now += 120
    with recovery.invocation("recovered"):
        _call()
