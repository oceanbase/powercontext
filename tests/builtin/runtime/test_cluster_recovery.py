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

"""Cluster observations and single-flight recovery on a real Lease table."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import event, select, update

from powercontext.builtin.dependency_outcomes import AdmissionDenial, DependencyFailureKind
from powercontext.builtin.inference import AdmissionDecision, InferenceBudgetExceededError
from powercontext.builtin.inference.recovery import (
    DependencyInterrupted,
    classify,
    fitting_window,
    model_call,
    preflight,
    processing_calls,
    topic_stage,
    topic_window,
)
from powercontext.builtin.persistence.dependency_recovery import claim_trial, clean_healthy, read_states, report
from powercontext.builtin.persistence.errors import is_database_interruption
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE as leases
from powercontext.builtin.runtime import recovery
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig
from powercontext.builtin.runtime.recovery import RecoveryController

KEY = "dep:v1:" + "a" * 52


@asynccontextmanager
async def _database(tmp_path):
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'recovery.db'}")
    async with SQLiteProfile.open(config, tables=(leases,)) as profile:
        yield profile.database


def _controller(db):
    return RecoveryController(
        db,
        BuiltinConfig(
            inference=InferenceConfig(
                generation_model="openai-chat:fixture",
                generation_base_url=AnyHttpUrl("https://shared.test/v1"),
                generation_headers={"authorization": SecretStr("credential-for-fixture")},
            )
        ),
    )


async def _expire(db, key, *, seconds=90):
    async with db.transaction() as conn:
        payload = json.loads(await conn.scalar(select(leases.c.recovery_state).where(leases.c.supervisor_group == key)))
        now = await database_utc_now(conn)
        payload["updated_at"] = (now - timedelta(seconds=seconds)).isoformat()
        await conn.execute(
            update(leases)
            .where(leases.c.supervisor_group == key)
            .values(
                lease_expires_at=now - timedelta(seconds=1) if payload["phase"] != "healthy" else None,
                recovery_state=json.dumps(payload),
            )
        )


@pytest.mark.parametrize(
    ("kind", "stored"),
    [(DependencyFailureKind.RATE_LIMIT, "429"), (DependencyFailureKind.SERVER_ERROR, "5xx")],
)
def test_observation_kind_round_trips_through_lease_json(tmp_path, kind, stored):
    async def scenario():
        async with _database(tmp_path) as db, db.transaction() as conn:
            await report(conn, KEY, identity="absent", result=kind, node="a" * 64)
            payload = json.loads(await conn.scalar(select(leases.c.recovery_state)))
            assert payload["kind"] == stored
            rows, _ = await read_states(conn, (KEY,))
            assert rows[KEY].state.kind is kind

            # A denied request cannot be evidence for a cluster observation.
            payload["kind"] = "paused"
            await conn.execute(update(leases).values(recovery_state=json.dumps(payload)))
            rows, _ = await read_states(conn, (KEY,))
            assert KEY not in rows

    asyncio.run(scenario())


def test_observation_only_accepts_independent_evidence_from_the_same_round(tmp_path):
    async def scenario():
        async with _database(tmp_path) as db:
            async with db.transaction() as conn:

                async def send(kind, node, **kwargs):
                    row, _ = await report(conn, KEY, identity="absent", result=kind, node=node * 64, **kwargs)
                    return row

                first = await send(DependencyFailureKind.SERVER_ERROR, "a")
                assert first.state.phase == "observing"
                assert first == await send(DependencyFailureKind.SERVER_ERROR, "a")
                assert first == await send(DependencyFailureKind.RATE_LIMIT, "b")
                assert first == await send("success", "c")
                confirmed = await send(DependencyFailureKind.SERVER_ERROR, "b")
                assert confirmed.state.second_node and confirmed.expires < first.expires
                assert confirmed == await send(DependencyFailureKind.SERVER_ERROR, "c")
                assert confirmed == await send("success", "c", observation="stale")
                healthy = await send("success", "c", observation=str(first.state.observation_id))
                assert healthy.state.phase == "healthy"
                assert healthy == await send(DependencyFailureKind.SERVER_ERROR, "b")
            await _expire(db, KEY, seconds=86401)
            async with db.transaction() as conn:
                await clean_healthy(conn)
                assert not (await conn.execute(select(leases))).all()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("result", "delay"),
    [
        (DependencyFailureKind.SERVER_ERROR, 3),
        (DependencyFailureKind.RATE_LIMIT, 3),
        (DependencyFailureKind.TRANSPORT, 0),
        (DependencyFailureKind.OTHER, 0),
        ("unused", 0),
    ],
)
def test_expired_trials_are_fenced_and_ordinary_failure_preserves_full_cooldown(tmp_path, result, delay):
    async def scenario():
        async with _database(tmp_path) as db:
            async with db.transaction() as conn:
                state, _ = await report(
                    conn, KEY, identity="absent", result=DependencyFailureKind.SHARED, retry_after=42
                )
            await _expire(db, KEY)

            async def compete():
                async with db.transaction() as conn:
                    return await claim_trial(conn, KEY, state.identity, 5)

            winners = [r for r, _, won in await asyncio.gather(*(compete() for _ in range(5))) if won]
            assert len(winners) == 1
            old = winners[0]
            await _expire(db, KEY)
            async with db.transaction() as conn:
                new, _, won = await claim_trial(conn, KEY, old.identity, 5)
                assert won
                assert (await report(conn, KEY, identity=old.identity, result="success"))[0] == new
                cooldown, now = await report(conn, KEY, identity=new.identity, result=result)
                assert cooldown.state.cooldown_seconds == 42
                assert cooldown.expires == now + timedelta(seconds=delay)
            await _expire(db, KEY)
            async with db.transaction() as conn:
                next_trial, _, won = await claim_trial(conn, KEY, cooldown.identity, 5)
                assert won
                cooldown, _ = await report(conn, KEY, identity=next_trial.identity, result=DependencyFailureKind.SHARED)
                assert cooldown.state.cooldown_seconds == 84

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", [None, "probe"])
@pytest.mark.parametrize(("status", "retry_after"), [(503, 0), (503, 75), (429, 75)])
def test_due_cluster_trial_does_not_stack_local_cooldowns(tmp_path, monkeypatch, stage, status, retry_after):
    exc = pytest.importorskip("pydantic_ai.exceptions")
    now = time.monotonic()
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: now))

    async def scenario():
        nonlocal now
        async with _database(tmp_path) as db:
            db.processing_recovery = control = _controller(db)
            key = control.targets["generation"].key

            async def reserve(permit):
                async with db.transaction() as conn:
                    await permit.reserve(conn)

            async def call(failure=None, hint=0):
                if stage:
                    await preflight(stage)
                async with AsyncExitStack() as stack:
                    if stage:
                        await stack.enter_async_context(topic_window())
                        await stack.enter_async_context(topic_stage(stage, reserve=reserve))
                    async with model_call("generation"):
                        if failure:
                            raise exc.ModelHTTPError(failure, "fixture", retry_after=hint)

            async def assert_paused():
                assert control.blocked("memory", capability="generation", stage=stage, local=True)
                with pytest.raises(DependencyInterrupted) as denied:
                    await call()
                assert denied.value.reason is AdmissionDenial.PAUSED

            async with processing_calls(db):
                # The fourth ordinary failure on this node starts a 60-second local cooldown.
                for elapsed in (0, 0, 0, 31):
                    now += elapsed
                    with pytest.raises(DependencyInterrupted) as failure:
                        await call(503)
                    assert failure.value.reason is DependencyFailureKind.SERVER_ERROR
                now += 31
                await assert_paused()

                # Another user of this deployment has already confirmed an outage.
                async with db.transaction() as conn:
                    rows, _ = await read_states(conn, (key,))
                    await report(conn, key, identity=rows[key].identity, result=DependencyFailureKind.SHARED)
                await _expire(db, key)
                await control.refresh()
                with pytest.raises(DependencyInterrupted) as failure:
                    await call(status, retry_after)
                assert failure.value.reason is (
                    DependencyFailureKind.SERVER_ERROR if status == 503 else DependencyFailureKind.RATE_LIMIT
                )

                # Another node can try after three seconds. This one cannot recycle the Lease.
                await _expire(db, key)
                now += 4
                await control.refresh()
                await assert_paused()
                now += 27
                await control.refresh()
                if retry_after:
                    await assert_paused()
                    now += retry_after - 30
                    await control.refresh()
                await call()
                # Local model and stage gates must both admit ordinary traffic on success.
                await call()
                async with db.transaction() as conn:
                    rows, _ = await read_states(conn, (key,))
                assert rows[key].state.phase == "healthy"

    asyncio.run(scenario())


def test_idle_synchronous_caller_waits_for_regular_refresh_and_one_trial(tmp_path, monkeypatch):
    async def scenario():
        async with _database(tmp_path) as db:
            control = _controller(db)
            db.processing_recovery = control
            key = control.targets["generation"].key
            assert key and len(key) == 59
            async with db.transaction() as conn:
                await report(conn, key, identity="absent", result=DependencyFailureKind.SHARED)
            await _expire(db, key)
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("cold read cannot award a trial")
                await control.refresh()
                async with model_call("generation"):
                    async with db.transaction() as conn:
                        rows, _ = await read_states(conn, (key,))
                        assert rows[key].state.phase == "trial"
                    with pytest.raises(DependencyInterrupted):
                        async with model_call("generation"):
                            pytest.fail("another concurrent trial")
                async with db.transaction() as conn:
                    rows, _ = await read_states(conn, (key,))
                    assert rows[key].state.phase == "healthy"
                with monkeypatch.context() as patch:
                    patch.setattr(control.targets["generation"], "active_until", 0)
                    statements = []
                    event.listen(
                        db.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2])
                    )
                    await control.refresh()
                    assert not statements

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["experience.incubate", "profile.generate"])
def test_recovery_trial_reaches_the_model_after_a_window_shrinks(tmp_path, monkeypatch, operation):
    pytest.importorskip("pydantic_ai")
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.runtime import CaptureSource, composition, open_builtin_runtime
    from powercontext.builtin.runtime.config import GenerationOperationBudgetConfig
    from powercontext.builtin.scope import ScopeDraft

    sent = 0

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        return ModelResponse(parts=[TextPart("{}")])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'prefix.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_headers={"authorization": SecretStr("credential-for-fixture")},
                generation_operation_budgets={operation: GenerationOperationBudgetConfig(input_tokens_limit=9_000)},
            ),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            assert runtime.scopes is not None and runtime.profiles is not None
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Trial", summary="Trial", idempotency_key="trial"))
            ).scope_id
            for i in range(4):
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(source_id=f"task-{i}", content="x" * 20_000, metadata={"kind": "task-outcome"})
                )
            db = runtime.primary_database
            control = db.processing_recovery
            assert control is not None
            key = control.targets["generation"].key
            assert key is not None
            async with db.transaction() as conn:
                await report(conn, key, identity="absent", result=DependencyFailureKind.SHARED)
            await _expire(db, key)
            await control.prime()
            await control.refresh()

            # Four Sources and then two exceed the input budget before any send.
            # The first fitting prefix must be able to prove recovery on its own.
            if operation == "experience.incubate":
                result = await runtime.experience.for_scope(scope).incubate()
            else:
                await runtime.profiles.put_policy(scope, generation_enabled=True, expected_version=0)
                result = await runtime.profiles.flush(scope)
            assert (result.previous_cursor, result.current_cursor, result.high_watermark) == (0, 1, 4)
            assert sent == 1
            async with db.transaction() as conn:
                rows, _ = await read_states(conn, (key,))
                assert rows[key].state.phase == "healthy"

    asyncio.run(scenario())


def test_smaller_prefix_obeys_a_local_cooldown_started_by_another_task(tmp_path):
    exc = pytest.importorskip("pydantic_ai.exceptions")
    rejection = AdmissionDecision(
        allowed=False,
        operation="experience.incubate",
        dimension="input_tokens",
        estimated_value=2,
        limit_value=1,
        estimator_id="fixture",
        estimator_version="1",
    )

    async def trip_cooldown():
        for _ in range(3):
            with pytest.raises(DependencyInterrupted) as failure:
                async with model_call("generation", operation="profile.generate"):
                    raise exc.ModelHTTPError(503, "fixture")
            assert failure.value.reason is DependencyFailureKind.SERVER_ERROR

    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = _controller(db)
            async with processing_calls(db), fitting_window(rejection.operation):
                with pytest.raises(InferenceBudgetExceededError):
                    async with model_call("generation", operation=rejection.operation):
                        raise InferenceBudgetExceededError(rejection)
                await asyncio.create_task(trip_cooldown())
                with pytest.raises(DependencyInterrupted) as blocked:
                    async with model_call("generation", operation=rejection.operation):
                        pytest.fail("the smaller prefix must not bypass the new cooldown")
                assert blocked.value.reason is AdmissionDenial.PAUSED

    asyncio.run(scenario())


def test_cached_success_and_subthreshold_failures_do_not_touch_leases(tmp_path, caplog):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = _controller(db)
            async with processing_calls(db):
                async with model_call("generation"):
                    pass
                statements = []
                event.listen(db.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

                async def fail():
                    with pytest.raises(DependencyInterrupted) as error:
                        async with model_call("generation"):
                            raise exc.ModelHTTPError(503, "fixture")
                    assert error.value.reason is DependencyFailureKind.SERVER_ERROR

                for _ in range(3):
                    await fail()
                    await fail()
                    async with model_call("generation"):
                        pass
                assert not statements
                for _ in range(3):
                    await fail()
                with pytest.raises(DependencyInterrupted) as denied:
                    async with model_call("generation"):
                        pytest.fail("fourth call must be locally paused")
                assert denied.value.reason is AdmissionDenial.PAUSED
                async with db.transaction() as conn:
                    row = (await conn.execute(select(leases))).one()
                    assert json.loads(row.recovery_state)["phase"] == "observing"
                    assert "credential-for-fixture" not in str(row)

    asyncio.run(scenario())
    from powercontext.server.logging import JsonFormatter, _HumanContextFilter

    interruptions = [r for r in caplog.records if getattr(r, "event", "") == "processing.dependency.interrupted"]
    assert len(interruptions) == 9  # Only the nine real failures, excluding the denied call.
    record = interruptions[-1]
    assert _HumanContextFilter().filter(record)
    payload = JsonFormatter().format(record)
    for rendered in (record.processing_context, payload):
        assert "generation" in rendered and "retry_delay_seconds" in rendered and "5xx" in rendered
        assert "credential-for-fixture" not in rendered and "shared.test" not in rendered and "dep:v1:" not in rendered
    assert json.loads(payload)["reason"] == "5xx"
    assert json.loads(payload)["retry_delay_seconds"] >= 30


def test_local_cooldown_rejects_before_lease_refresh_but_cannot_authorize_a_trial(tmp_path, monkeypatch):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = control = _controller(db)
            target = control.targets["generation"]
            async with processing_calls(db):
                for _ in range(3):
                    with pytest.raises(DependencyInterrupted):
                        async with model_call("generation"):
                            raise exc.ModelHTTPError(503, "fixture")
                async with db.transaction() as conn:
                    await conn.execute(update(leases).values(recovery_state='{"v":2}'))
                monkeypatch.setattr(target, "valid_until", 0)
                statements = []
                event.listen(db.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
                with pytest.raises(DependencyInterrupted) as rejected:
                    await preflight("probe")
                assert rejected.value.reason is AdmissionDenial.PAUSED
                assert (rejected.value.capability, rejected.value.stage) == ("generation", "probe")
                assert not statements

                # A failed periodic refresh must not mask an already known local interruption.
                await control.refresh()
                assert statements
                with pytest.raises(DependencyInterrupted) as paused:
                    async with model_call("generation"):
                        pytest.fail("local cooldown must prevent sends")
                assert paused.value.reason is AdmissionDenial.PAUSED
                monkeypatch.setattr(target.model, "until", 0)
                with pytest.raises(DependencyInterrupted) as unavailable:
                    async with model_call("generation"):
                        pytest.fail("expired local cooldown cannot bypass a broken Lease")
                assert unavailable.value.reason is AdmissionDenial.CONTROL_UNAVAILABLE

    asyncio.run(scenario())


def test_malformed_record_neither_allows_sends_nor_overwrites_other_rows(tmp_path):
    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = control = _controller(db)
            key = control.targets["generation"].key
            async with db.transaction() as conn:
                await report(conn, key, identity="absent", result=DependencyFailureKind.SHARED)
                await conn.execute(update(leases).values(recovery_state='{"v":2}'))
                rows, _ = await read_states(conn, (key, KEY))
                assert key not in rows and rows[KEY].state.phase == "healthy"
            async with processing_calls(db):
                statements = []
                event.listen(db.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
                for _ in range(20):
                    with pytest.raises(DependencyInterrupted):
                        async with model_call("generation"):
                            pytest.fail("corrupt state cannot admit work")
                assert sum("pc_artifact_processing_leases" in sql for sql in statements) == 1
            async with db.transaction() as conn:
                assert await conn.scalar(select(leases.c.recovery_state)) == '{"v":2}'

    asyncio.run(scenario())


def test_only_attributable_provider_failures_are_deferred():
    exc = pytest.importorskip("pydantic_ai.exceptions")
    httpx2 = pytest.importorskip("httpx2")
    assert classify(exc.ModelHTTPError(429, "fixture", retry_after=float("inf"))) == ("429", 0)
    kind, delay = classify(exc.ModelHTTPError(429, "fixture", retry_after=4000))
    assert kind is DependencyFailureKind.RATE_LIMIT and delay == 1800
    assert (
        classify(exc.ModelHTTPError(429, "fixture", body={"code": "insufficient_quota"}))[0]
        is DependencyFailureKind.HTTP
    )
    assert classify(exc.ModelHTTPError(504, "fixture"))[0] is DependencyFailureKind.HTTP
    assert (
        classify(exc.ModelHTTPError(503, "fixture", body={"code": "model_unavailable"}))[0]
        is DependencyFailureKind.SERVER_ERROR
    )
    assert (
        classify(exc.ModelHTTPError(503, "fixture", body={"code": "deployment_unavailable", "scope": "deployment"}))[0]
        is DependencyFailureKind.SHARED
    )
    assert classify(RuntimeError("503 Service Unavailable"))[0] is DependencyFailureKind.OTHER
    assert classify(TimeoutError())[0] is DependencyFailureKind.OTHER
    assert classify(httpx2.ReadTimeout("read"))[0] is DependencyFailureKind.OTHER
    assert classify(socket.gaierror(socket.EAI_AGAIN, "temporary"))[0] is DependencyFailureKind.TRANSPORT
    assert classify(httpx2.ConnectTimeout("connect"))[0] is DependencyFailureKind.TRANSPORT


def test_business_failures_with_cyclic_causes_are_not_connection_failures():
    failure = ValueError("invalid plan")
    failure.__cause__ = failure
    assert not is_database_interruption(failure)


def test_topic_needs_every_batch_to_succeed_before_clearing_a_stage(tmp_path):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = control = _controller(db)
            async with processing_calls(db):
                for _ in range(2):
                    async with topic_window():
                        with pytest.raises(DependencyInterrupted):
                            async with topic_stage("planner"), model_call("generation"):
                                raise exc.ModelHTTPError(503, "fixture")
                async with topic_window():
                    async with topic_stage("planner"), model_call("generation"):
                        pass
                    with pytest.raises(DependencyInterrupted):
                        async with model_call("generation"):
                            raise exc.ModelHTTPError(429, "fixture", retry_after=120)
                    with pytest.raises(DependencyInterrupted):
                        async with topic_stage("planner"):
                            pytest.fail("Retry-After applies from the first 429")
                assert control.targets["generation"].stages["planner"].count == 2
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("ordinary synchronous calls also observe Retry-After")

    asyncio.run(scenario())


def test_failed_trial_settlement_keeps_business_result_and_blocks_replay(tmp_path):
    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = control = _controller(db)
            key = control.targets["generation"].key
            async with db.transaction() as conn:
                await report(conn, key, identity="absent", result=DependencyFailureKind.SHARED)
            await _expire(db, key)
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("cold read must not compete")
                await control.refresh()
                async with model_call("generation"):
                    async with db.transaction() as conn:
                        await conn.exec_driver_sql(
                            "CREATE TRIGGER reject_settlement BEFORE UPDATE ON pc_artifact_processing_leases "
                            "BEGIN SELECT RAISE(ABORT, 'unavailable'); END"
                        )
                    result = "generated"
                assert result == "generated"
                await control.refresh()
                async with db.transaction() as conn:
                    rows, _ = await read_states(conn, (key,))
                    assert rows[key].state.phase == "trial"
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("failure to settle cannot authorize another send")

    asyncio.run(scenario())


def test_inflight_reservation_rechecks_the_stage_before_sending(tmp_path):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:
            db.processing_recovery = _controller(db)
            async with processing_calls(db), topic_window(), topic_stage("global"):
                for _ in range(3):
                    async with topic_window():
                        async with topic_stage("probe"), model_call("generation"):
                            pass
                        with pytest.raises(DependencyInterrupted):
                            async with topic_stage("global"), model_call("generation"):
                                raise exc.ModelHTTPError(503, "fixture")
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("the global stage closed while the reservation was in flight")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("model", "variable", "header"),
    [
        ("anthropic:fixture", "ANTHROPIC_API_KEY", "X-Api-Key"),
        ("openai-chat:fixture", "OPENAI_PROJECT_ID", "openai-project"),
        ("openai-responses:fixture", "OPENAI_ORG_ID", "OpenAI-Organization"),
    ],
)
def test_shared_cooldown_follows_the_effective_provider_account(tmp_path, monkeypatch, model, variable, header):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:

            def controller(**overrides):
                inference = InferenceConfig(
                    generation_model=model,
                    generation_base_url=AnyHttpUrl("https://shared.test"),
                    generation_headers={"Authorization": SecretStr("Bearer gateway"), **overrides},
                )
                return RecoveryController(db, BuiltinConfig(inference=inference))

            monkeypatch.setenv(variable, "account-a")
            db.processing_recovery = controller()
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted) as failed:
                    async with model_call("generation"):
                        raise exc.ModelHTTPError(
                            503, "fixture", body={"code": "deployment_unavailable", "scope": "deployment"}
                        )
                assert failed.value.reason is DependencyFailureKind.SHARED

            monkeypatch.setenv(variable, "account-b")
            db.processing_recovery = controller()
            async with processing_calls(db), model_call("generation"):
                pass

            db.processing_recovery = controller(**{header: SecretStr("account-a")})
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted) as blocked:
                    async with model_call("generation"):
                        pytest.fail("the explicitly selected account is still cooling down")
                assert blocked.value.reason is AdmissionDenial.PAUSED

    asyncio.run(scenario())


def test_shared_outage_without_an_account_still_limits_the_local_model(tmp_path, monkeypatch):
    exc = pytest.importorskip("pydantic_ai.exceptions")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def scenario():
        async with _database(tmp_path) as db:
            inference = InferenceConfig(
                generation_model="openai:fixture", generation_base_url=AnyHttpUrl("https://shared.test")
            )
            db.processing_recovery = RecoveryController(db, BuiltinConfig(inference=inference))
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        raise exc.ModelHTTPError(
                            503, "fixture", body={"code": "deployment_unavailable", "scope": "deployment"}
                        )
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("the anonymous endpoint still needs local backoff")
            async with db.transaction() as conn:
                assert not (await conn.execute(select(leases))).all()

    asyncio.run(scenario())


def test_restarting_reporter_keeps_its_wait_without_blocking_a_healthy_peer(tmp_path, monkeypatch):
    async def scenario():
        async with _database(tmp_path) as db:
            monkeypatch.setattr(socket, "gethostname", lambda: "reporter")
            original = _controller(db).targets["generation"]
            async with db.transaction() as conn:
                await report(
                    conn, original.key, identity="absent", result=DependencyFailureKind.SERVER_ERROR, node=original.node
                )
            db.processing_recovery = restarted = _controller(db)
            await restarted.prime()
            assert restarted.blocked("memory", local=True, capability="generation", stage="global")
            assert not restarted.blocked("memory", local=False, capability="generation")
            async with processing_calls(db):
                with pytest.raises(DependencyInterrupted):
                    async with model_call("generation"):
                        pytest.fail("restart must not grant another burst of requests")

            monkeypatch.setattr(socket, "gethostname", lambda: "peer")
            db.processing_recovery = peer = _controller(db)
            await peer.prime()
            async with processing_calls(db), model_call("generation"):
                pass
            async with db.transaction() as conn:
                rows, _ = await read_states(conn, (original.key,))
                assert rows[original.key].state.phase == "healthy"

    asyncio.run(scenario())


def test_only_new_admissions_can_disprove_a_cluster_observation(tmp_path, monkeypatch):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        async with _database(tmp_path) as db:

            def instance(name):
                monkeypatch.setattr(socket, "gethostname", lambda: name)
                return _controller(db)

            a, b, c = instance("a"), instance("b"), instance("c")
            key = a.targets["generation"].key

            async def phase():
                async with db.transaction() as conn:
                    rows, _ = await read_states(conn, (key,))
                    return rows[key].state

            db.processing_recovery = c
            async with processing_calls(db), model_call("generation"):
                for reporter in (a, b):
                    db.processing_recovery = reporter
                    async with processing_calls(db):
                        for _ in range(3):
                            with pytest.raises(DependencyInterrupted):
                                async with model_call("generation"):
                                    raise exc.ModelHTTPError(503, "fixture")
                await c.refresh()
                assert (await phase()).second_node
            assert (await phase()).phase == "observing"
            db.processing_recovery = c
            async with processing_calls(db), model_call("generation"):
                pass
            assert (await phase()).phase == "healthy"
            for reporter in (a, b):
                await reporter.refresh()
                assert reporter.blocked("memory", local=True, capability="generation")

    asyncio.run(scenario())
