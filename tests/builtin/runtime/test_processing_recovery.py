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
from tests.builtin.runtime.recovery_helpers import RecoveryClock, open_recovery
from tests.builtin.runtime.recovery_helpers import model_call as _call
from tests.builtin.runtime.test_artifact_processing import BINDING, _request, _wait_until
from tests.builtin.runtime.test_processing_queue import _open_queue


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def recovery(anyio_backend):
    async with open_recovery() as controller:
        yield controller


async def _fail_across_scopes(recovery, reason="unavailable"):
    for scope in ("a", "b", "a", "c", "b"):
        async with recovery.invocation(scope):
            await _call(reason)


@pytest.mark.anyio
async def test_cooldown_uses_one_real_task_and_never_reopens_from_stale_or_missing_evidence(
    recovery, monkeypatch, caplog
):
    clock = RecoveryClock(monkeypatch)
    caplog.set_level(logging.INFO)
    await _fail_across_scopes(recovery)
    async with recovery.invocation("d"):
        with pytest.raises(ProcessingPaused):
            await _call(contract="other")
        await _call(kind="embedding")
    async with open_recovery() as independent, independent.invocation("a"):
        await _call()
    clock.advance(30)
    async with recovery.invocation("empty"):
        await _call(kind="embedding")
    async with recovery.invocation("trial"):
        await _call("unavailable")
    clock.advance(59)
    with pytest.raises(ProcessingPaused):
        async with recovery.invocation("d"):
            await _call()
    clock.advance(1)
    async with recovery.invocation("trial"):
        await _call()
    async with recovery.invocation("after"):
        await _call()
    from powercontext.server.logging import JsonFormatter, _HumanContextFilter

    events = [getattr(record, "event", "") for record in caplog.records]
    for record in caplog.records:
        if getattr(record, "event", "").startswith("artifact_processing.model."):
            entry = json.loads(JsonFormatter().format(record))
            assert entry["stage"] == "generation"
            assert entry["reason"] == "unavailable"
            _HumanContextFilter().filter(record)
            assert 'stage="generation"' in record.processing_context
    assert events.count("artifact_processing.model.paused") == 2
    assert events.count("artifact_processing.model.resumed") == 1


@pytest.mark.anyio
async def test_retry_after_and_exponential_backoff_survive_restart(tmp_path, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}")
    async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
        controller = ProcessingRecovery(profile.database)
        for i in range(5):
            async with controller.invocation(str(i)):
                await _call("rate_limit", retry_after=90 if i == 0 else None)
    async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
        peer = ProcessingRecovery(profile.database)
        for delay in (90, 60, 120, 240, 480, 960, 1800, 1800):
            clock.advance(delay - 1)
            with pytest.raises(ProcessingPaused):
                async with peer.invocation("other"):
                    await _call()
            clock.advance(1)
            async with peer.invocation("other"):
                await _call("rate_limit")


@pytest.mark.anyio
async def test_dedicated_supervisors_share_configured_model_recovery_with_the_runtime(tmp_path):
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"),
        inference=InferenceConfig(generation_model="test"),
        runtime=RuntimeConfig(artifact_processing_supervisor_mode="dedicated"),
    )
    async with open_builtin_runtime(config) as runtime:
        controllers = runtime.artifact_processing_supervisor
        assert controllers is not None
        first, second, *_ = controllers.supervisors
        for i, node in enumerate((first, second, second, first, second)):
            async with node._model_recovery.invocation(str(i)):
                await _call("invalid_output")
        async with runtime._model_recovery.invocation("c"):
            await _call(contract="other")
            with pytest.raises(ProcessingPaused):
                await _call()


@pytest.mark.anyio
async def test_runtime_applies_shared_thresholds_and_cooldowns(tmp_path, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'tuned.db'}"),
        runtime=RuntimeConfig(
            artifact_processing_recovery_window_seconds=10,
            artifact_processing_recovery_failure_threshold=2,
            artifact_processing_recovery_min_scopes=1,
            artifact_processing_recovery_initial_cooldown_seconds=4,
            artifact_processing_recovery_max_cooldown_seconds=6,
            artifact_processing_max_window_attempts=5,
            artifact_processing_max_window_requests=100,
            artifact_processing_max_window_reserved_tokens=5000,
        ),
        inference=InferenceConfig(generation_model="test"),
    )
    async with open_builtin_runtime(config) as runtime:
        controller = runtime._model_recovery
        async with controller.invocation("only"):
            await _call("unavailable")
        clock.advance(11)
        async with controller.invocation("only"):
            await _call("unavailable")
        assert not await controller.waiting("only", ("generation", ""))
        supervisors = runtime.artifact_processing_supervisor
        assert supervisors is not None
        async with supervisors.supervisors[0]._model_recovery.invocation("only"):
            await _call("unavailable")
        for delay in (4, 6):
            clock.advance(delay - 1)
            assert await controller.waiting("only", ("generation", ""))
            clock.advance(1)
            async with controller.invocation("only"):
                await _call("unavailable")


@pytest.mark.anyio
@pytest.mark.parametrize("setting", ["recovery_min_scopes", "max_window_attempts"])
async def test_policy_mismatch_defers_calls_until_the_previous_cluster_is_idle(tmp_path, monkeypatch, setting, caplog):
    clock = RecoveryClock(monkeypatch)
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'policy.db'}")
    async with (
        SQLiteProfile.open(config, tables=SHARED_TABLES) as first,
        SQLiteProfile.open(config, tables=SHARED_TABLES) as second,
    ):
        current = ProcessingRecovery(first.database)
        peer = ProcessingRecovery(second.database)
        changed = ProcessingRecovery(
            second.database, runtime=RuntimeConfig.model_validate({f"artifact_processing_{setting}": 1})
        )
        async with current.invocation("first"):
            await _call()
        async with changed.invocation("model-free"):
            pass
        with pytest.raises(ProcessingPaused):
            async with changed.invocation("blocked"):
                await _call()
        assert any(getattr(r, "event", "") == "artifact_processing.recovery.failed" for r in caplog.records)
        assert await changed.waiting("blocked", ("generation", "probe"))
        # A peer with the active policy renews it. Conflicting calls cannot extend the lease.
        clock.advance(31)
        async with peer.invocation("second"):
            await _call(kind="embedding")
        clock.advance(59)
        with pytest.raises(ProcessingPaused):
            async with changed.invocation("blocked"):
                await _call()
        clock.advance(1)
        async with changed.invocation("new-cluster"):
            await _call()
        with pytest.raises(ProcessingPaused):
            async with current.invocation("old-cluster"):
                await _call(kind="embedding")


@pytest.mark.anyio
async def test_cluster_single_trial_and_bounded_ramp(tmp_path, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'concurrent.db'}")
    async with (
        SQLiteProfile.open(config, tables=SHARED_TABLES) as first,
        SQLiteProfile.open(config, tables=SHARED_TABLES) as second,
    ):
        peers = ProcessingRecovery(first.database), ProcessingRecovery(second.database)
        for i in range(5):
            async with peers[i % 2].invocation(str(i)):
                await _call("unavailable")
        clock.advance(30)
        release = asyncio.Event()
        admitted = asyncio.Queue()

        async def race(i):
            try:
                async with peers[i % 2].invocation(str(i)):
                    await _call(contract=str(i))
                    admitted.put_nowait(True)
                    await release.wait()
            except ProcessingPaused:
                admitted.put_nowait(False)

        tasks = [asyncio.create_task(race(i)) for i in range(8)]
        try:
            async with asyncio.timeout(10):
                assert sum([await admitted.get() for _ in tasks]) == 1
        finally:
            release.set()
            await asyncio.gather(*tasks)
        for limit in (2, 4, 8):
            for i in range(limit):
                async with peers[i % 2].invocation(f"ok-{i}"):
                    await _call()
                    await _call(contract="another-stage")
            with pytest.raises(ProcessingPaused):
                async with peers[1].invocation("overflow"):
                    await _call()
            clock.advance(10)
        for i in range(12):
            async with peers[i % 2].invocation(f"normal-{i}"):
                await _call()


@pytest.mark.anyio
@pytest.mark.parametrize("result", ["success", "rate_limit"])
async def test_expired_trial_and_old_inflight_success_cannot_change_new_pause(recovery, monkeypatch, result):
    clock = RecoveryClock(monkeypatch)

    async def race():
        await _fail_across_scopes(recovery)
        clock.advance(30)
        async with recovery.invocation("trial", lease_seconds=10):
            await _call(result, retry_after=300 if result == "rate_limit" else None)
            clock.advance(71)

            async def replacement():
                async with recovery.invocation("replacement"):
                    await _call("unavailable")

            await asyncio.create_task(replacement(), context=Context())

    async with recovery.invocation("inflight"):
        await _call()
        await asyncio.create_task(race(), context=Context())
        with pytest.raises(ProcessingPaused):
            await _call()
    assert await recovery.waiting("a", ("generation", ""))
    clock.advance(59)
    assert await recovery.waiting("a", ("generation", ""))
    clock.advance(1)
    assert not await recovery.waiting("a", ("generation", ""))
    assert not await recovery.waiting("trial", ("generation", ""))


@pytest.mark.anyio
async def test_closed_scope_retry_and_deployment_isolation(monkeypatch, tmp_path):
    clock = RecoveryClock(monkeypatch)
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}")
    async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:

        def controller(url="https://one.test", account="fake-account-a"):
            return ProcessingRecovery(
                profile.database,
                InferenceConfig.model_validate({
                    "generation_model": "openai:test",
                    "generation_base_url": url,
                    "generation_headers": {"Authorization": account},
                }),
            )

        recovery = controller()
        for _ in range(8):
            async with recovery.invocation("one"):
                await _call("unavailable")
        assert not await recovery.waiting("another", ("generation", ""))
        clock.advance(61)
        for scope in ("a", "b", "c", "d"):
            async with recovery.invocation(scope):
                await _call("unavailable", contract="")
        async with recovery.invocation("e"):
            await _call("rate_limit", retry_after=50)
        async with controller().invocation("other"):
            await _call()
        assert await controller().waiting("e", ("generation", ""))
        clock.advance(50)
        async with controller().invocation("e"):
            await _call("configuration")
        assert await controller().waiting("peer", ("generation", ""))
        assert not await controller(account="fake-account-b").waiting("peer", ("generation", ""))
        assert not await controller("https://two.test").waiting("peer", ("generation", ""))


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["azure", "azure-responses"])
async def test_azure_pause_is_scoped_to_the_provider_endpoint_and_account(monkeypatch, provider):
    async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
        settings = InferenceConfig(generation_model=f"{provider}:test")

        def controller(endpoint="https://one.test", account="account-a"):
            monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", endpoint)
            monkeypatch.setenv("AZURE_OPENAI_API_KEY", account)
            return ProcessingRecovery(profile.database, settings)

        async with controller().invocation("outage"):
            await _call("configuration")
        group = ("generation", "probe")
        assert await controller(endpoint="https://one.test/").waiting("peer", group)
        assert not await controller(endpoint="https://two.test").waiting("peer", group)
        assert not await controller(account="account-b").waiting("peer", group)


@pytest.mark.anyio
async def test_anthropic_gateway_and_upstream_account_both_identify_the_deployment(monkeypatch):
    async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:

        def controller(gateway="shared", **headers):
            return ProcessingRecovery(
                profile.database,
                InferenceConfig.model_validate({
                    "generation_model": "anthropic:test",
                    "generation_base_url": "https://gateway.test",
                    "generation_headers": {"Authorization": gateway, **headers},
                }),
            )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "account-a")
        async with controller().invocation("a"):
            await _call("configuration")
        group = ("generation", "probe")
        assert await controller().waiting("b", group)
        assert not await controller(gateway="other").waiting("b", group)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "account-b")
        assert not await controller().waiting("b", group)
        assert await controller(**{"X-Api-Key": "account-a"}).waiting("b", group)
        assert not await controller(**{"x-api-key": "account-b"}).waiting("b", group)


@pytest.mark.anyio
@pytest.mark.parametrize("result", ["rate_limit", "configuration"])
async def test_stage_pause_does_not_drop_inflight_deployment_backoff(recovery, monkeypatch, result):
    from powercontext.builtin.runtime.processing_recovery import current_invocation

    clock = RecoveryClock(monkeypatch)
    async with recovery.invocation("slow"):
        invocation = current_invocation.get()
        assert invocation is not None
        await invocation.before("generation", "probe")
        await asyncio.create_task(_fail_across_scopes(recovery, "invalid_output"), context=Context())
        invocation.observe("generation", "probe", result, 120)
    assert await recovery.waiting("slow", ("generation", "profile"))
    assert await recovery.waiting("peer", ("generation", "profile")) == (result == "configuration")
    clock.advance(120)
    assert not await recovery.waiting("slow", ("generation", "profile"))


@pytest.mark.anyio
async def test_deployment_pause_does_not_drop_inflight_stage_failure(recovery, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    # A different stage pauses the deployment while the fifth invalid response is pending.
    for scope in ("a", "b", "c", "d"):
        async with recovery.invocation(scope):
            await _call("invalid_output")

    async def pause_deployment():
        async with recovery.invocation("other"):
            await _call("configuration", contract="profile")

    async with recovery.invocation("slow"):
        await _call("invalid_output")
        await asyncio.create_task(pause_deployment(), context=Context())
        clock.advance(10)
    clock.advance(20)
    assert not await recovery.waiting("peer", ("generation", "profile"))
    assert await recovery.waiting("peer", ("generation", "probe"))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["generation", "embedding"])
async def test_provider_failures_interrupt_invalid_output_streaks(recovery, kind):
    for i in range(9):
        async with recovery.invocation(str(i)):
            await _call("invalid_output" if i % 2 == 0 else "unavailable", kind=kind)
    for i in range(4):
        async with recovery.invocation(f"more-{i}"):
            await _call("invalid_output", kind=kind)
    with pytest.raises(ProcessingPaused):
        async with recovery.invocation("next"):
            await _call(kind=kind)


@pytest.mark.anyio
async def test_repeated_invalid_output_only_pauses_the_matching_contract(recovery):
    await _fail_across_scopes(recovery, "invalid_output")
    async with recovery.invocation("other"):
        await _call(contract="revised")
        await _call(kind="embedding")
        with pytest.raises(ProcessingPaused):
            await _call()
    async with recovery.invocation("other"):
        await _call("configuration", kind="embedding")
    async with recovery.invocation("new"):
        with pytest.raises(ProcessingPaused):
            await _call(kind="embedding", contract="query")
        await _call(contract="revised")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "reason"), [("generation", "invalid_output"), ("generation", "unavailable"), ("embedding", "rate_limit")]
)
@pytest.mark.parametrize("failures_after_success", [0, 2, 4])
async def test_late_report_counts_the_whole_streak_in_call_order(
    recovery, monkeypatch, kind, reason, failures_after_success
):
    clock = RecoveryClock(monkeypatch)

    async def fail(scope):
        clock.advance(1)
        async with recovery.invocation(scope):
            await _call(reason, kind=kind)

    async with recovery.invocation("slow"):
        await _call(reason, kind=kind)
        workers = ("a", "b", "c", "d")
        split = len(workers) - failures_after_success
        for scope in workers[:split]:
            await asyncio.create_task(fail(scope), context=Context())
        clock.advance(1)
        await _call(kind=kind, contract="probe" if reason == "invalid_output" else "other")
        for scope in workers[split:]:
            await asyncio.create_task(fail(scope), context=Context())
    for index in range(5 - failures_after_success):
        await fail(f"next-{index}")
    with pytest.raises(ProcessingPaused):
        async with recovery.invocation("blocked"):
            await _call(kind=kind)


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["configuration", "unavailable", "invalid_output"])
async def test_late_failures_cannot_reopen_a_recovered_group(recovery, monkeypatch, reason):
    clock = RecoveryClock(monkeypatch)

    async def peers():
        if reason == "configuration":
            async with recovery.invocation("outage"):
                await _call(reason)
        else:
            await _fail_across_scopes(recovery, reason)
        with pytest.raises(ProcessingPaused):
            async with recovery.invocation("blocked"):
                await _call()
        clock.advance(31)
        async with recovery.invocation("trial"):
            await _call()
        for i in range(3):
            async with recovery.invocation(f"ramp-{i}"):
                await _call()
            clock.advance(10)
        async with recovery.invocation("normal"):
            await _call()
        if reason != "configuration":
            for scope in ("a", "b", "c", "d"):
                async with recovery.invocation(scope):
                    await _call(reason)

    async with recovery.invocation("slow"):
        await _call(reason, retry_after=300)
        await asyncio.create_task(peers(), context=Context())
        with pytest.raises(ProcessingPaused):
            await _call()
    assert not await recovery.waiting("slow", ("generation", "probe"))
    async with recovery.invocation("new"):
        await _call(reason)
    with pytest.raises(ProcessingPaused):
        async with recovery.invocation("blocked"):
            await _call()


def _worker(assignment: ArtifactProcessingWorkAssignment):
    asyncio.run(_work(assignment))


async def _work(assignment):
    if assignment.scope_id in {"outage", "single-failure"}:
        await _call("configuration" if assignment.scope_id == "outage" else "unavailable")
        raise RuntimeError("upstream rejected the deployment")  # noqa: TRY003
    # A healthy first stage finished before the paused generation stage.
    await _call(kind="embedding")
    observer = current_provider_observer()
    collector = worker_model_usage_collector.get()
    assert observer is not None and collector is not None
    observer(ProviderObservation("http", "openai", "embedding", "success", status_code=200))
    collector.observer()(0, 10, 1, 2)
    await _call()
    raise AssertionError("a paused call reached the provider")  # noqa: TRY003


@pytest.mark.parametrize(
    ("kind", "outage"),
    [("memory", "outage"), ("database", "outage"), ("redis", "outage"), ("memory", "single-failure")],
)
def test_cluster_pause_releases_claim_preserving_request_and_report(tmp_path, kind, outage):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'pending.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile, _open_queue(kind, tmp_path) as queue:
            recovery = None
            if outage == "single-failure":
                recovery = ProcessingRecovery(
                    profile.database,
                    runtime=RuntimeConfig(
                        artifact_processing_recovery_failure_threshold=1,
                        artifact_processing_recovery_min_scopes=1,
                    ),
                )
            await _request(profile.database, outage)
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
                model_recovery=recovery,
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


@pytest.mark.anyio
async def test_only_a_matching_call_can_extend_an_expired_pause(recovery, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    async with recovery.invocation("bad-config"):
        await _call("configuration")
    clock.advance(30)
    with pytest.raises(ValueError, match="local failure"):
        async with recovery.invocation("unrelated"):
            await _call(kind="embedding")
            raise ValueError("local failure")  # noqa: TRY003
    async with recovery.invocation("trial"):
        await _call("configuration")
    clock.advance(31)
    assert await recovery.waiting("after", ("generation", ""))
    clock.advance(30)
    async with recovery.invocation("trial"):
        hooks = processing_calls.get()
        assert hooks is not None and hooks[1] is not None
        await hooks[1]("generation", "probe")
    assert await recovery.waiting("after", ("generation", ""))
    clock.advance(120)
    async with recovery.invocation("recovered"):
        await _call()


@pytest.mark.anyio
@pytest.mark.parametrize("result", ["invalid_output", "input_rejected"])
async def test_ramp_does_not_share_a_stage_rejection_or_interrupt_long_tasks(recovery, monkeypatch, result):
    clock = RecoveryClock(monkeypatch)
    await _fail_across_scopes(recovery)
    clock.advance(31)
    async with recovery.invocation("trial"):
        await _call()
    async with recovery.invocation("unrelated"):
        await _call(result, contract="experience")
    async with recovery.invocation("long"):
        await _call(contract="first")

        async def work():
            async with recovery.invocation("another"):
                await _call()

        with pytest.raises(ProcessingPaused):
            await asyncio.create_task(work(), context=Context())
        clock.advance(10)
        await asyncio.create_task(work(), context=Context())
        clock.advance(10)
        await asyncio.create_task(work(), context=Context())
        await _call(contract="second")
    async with recovery.invocation("relapse"):
        await _call("unavailable")
    assert await recovery.waiting("peer", ("generation", ""))


@pytest.mark.anyio
async def test_prepaid_dispatch_uses_one_grant_only(recovery):
    from powercontext.builtin.runtime.processing_recovery import current_invocation

    async def open_circuit():
        async with recovery.invocation("other"):
            await _call("configuration")

    async with recovery.invocation("topic"):
        invocation = current_invocation.get()
        assert invocation is not None
        await invocation.reserve("generation", "probe")
        await asyncio.create_task(open_circuit(), context=Context())
        await _call()
        with pytest.raises(ProcessingPaused):
            await _call()
    assert await recovery.waiting("another", ("generation", "probe"))


@pytest.mark.anyio
@pytest.mark.parametrize("last_success", ["generation", "embedding"])
async def test_trial_rechecks_failures_newer_than_its_last_matching_success(recovery, monkeypatch, last_success):
    from powercontext.builtin.runtime.processing_recovery import current_invocation

    clock = RecoveryClock(monkeypatch)
    dispatched = asyncio.Barrier(6)
    finish = asyncio.Event()

    async def slow_call(scope):
        async with recovery.invocation(scope):
            invocation = current_invocation.get()
            assert invocation is not None
            await invocation.before("generation", "probe")
            await dispatched.wait()
            await finish.wait()
            invocation.observe("generation", "probe", "unavailable", None)

    async with asyncio.TaskGroup() as tasks:
        inflight = [tasks.create_task(slow_call(str(i)), context=Context()) for i in range(5)]
        await dispatched.wait()
        await _fail_across_scopes(recovery)
        clock.advance(31)
        async with recovery.invocation("trial"):
            await _call()
            clock.advance(1)
            # Requests sent before the outage return 503 while the trial is still doing other work.
            finish.set()
            await asyncio.gather(*inflight)
            clock.advance(1)
            await _call(kind=last_success)

    assert await recovery.waiting("next", ("generation", "")) is (last_success == "embedding")


@pytest.mark.anyio
async def test_retry_after_blocks_a_second_stage_in_the_same_invocation(recovery, monkeypatch):
    clock = RecoveryClock(monkeypatch)
    async with recovery.invocation("atomic"):
        await _call("rate_limit", kind="embedding", contract="query", retry_after=121)
        await _call(contract="reconcile")
        clock.advance(120)
        with pytest.raises(ProcessingPaused) as blocked:
            await _call(kind="embedding", contract="document")
        assert blocked.value.group == ("embedding", "")
        assert blocked.value.requested == ("embedding", "document")
        clock.advance(1)
        await _call(kind="embedding", contract="document")
    assert not await recovery.waiting("atomic", ("embedding", "query"))


@pytest.mark.anyio
async def test_inflight_retry_after_outlasts_a_deployment_pause_without_delaying_other_scopes(recovery, monkeypatch):
    from powercontext.builtin.runtime.processing_recovery import current_invocation

    clock = RecoveryClock(monkeypatch)
    async with recovery.invocation("slow"):
        invocation = current_invocation.get()
        assert invocation is not None
        await invocation.before("generation", "experience")
        await asyncio.create_task(_fail_across_scopes(recovery), context=Context())
        invocation.observe("generation", "experience", "rate_limit", 121)
    clock.advance(30)
    async with recovery.invocation("slow"):
        with pytest.raises(ProcessingPaused):
            await _call(contract="profile")
    async with recovery.invocation("healthy"):
        await _call(contract="profile")
    clock.advance(91)
    async with recovery.invocation("slow"):
        await _call(contract="profile")


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["recovering", "closed", "reopened"])
async def test_inflight_retry_after_received_after_trial_still_blocks_its_scope(recovery, monkeypatch, phase):
    from powercontext.builtin.runtime.processing_recovery import current_invocation

    clock = RecoveryClock(monkeypatch)

    async def recover():
        await _fail_across_scopes(recovery)
        clock.advance(30)
        async with recovery.invocation("trial"):
            await _call()
        if phase == "reopened":
            async with recovery.invocation("relapse"):
                await _call("unavailable")
        elif phase == "closed":
            for i in range(3):
                async with recovery.invocation(f"ramp-{i}"):
                    await _call()
                clock.advance(10)
            async with recovery.invocation("normal"):
                await _call()

    async with recovery.invocation("slow"):
        invocation = current_invocation.get()
        assert invocation is not None
        await invocation.before("generation", "experience")
        await asyncio.create_task(recover(), context=Context())
        clock.advance(1)
        invocation.observe("generation", "experience", "rate_limit", 121)

    # The second cooldown is 60 seconds. Only the affected Scope must
    # continue waiting once other Scopes can run their next trial.
    elapsed = 60 if phase == "reopened" else 0
    clock.advance(elapsed)
    with pytest.raises(ProcessingPaused):
        async with recovery.invocation("slow"):
            await _call(contract="profile")
    async with recovery.invocation("healthy"):
        await _call(contract="profile")
    clock.advance(120 - elapsed)
    assert await recovery.waiting("slow", ("generation", "profile"))
    clock.advance(1)
    async with recovery.invocation("slow"):
        await _call(contract="profile")
