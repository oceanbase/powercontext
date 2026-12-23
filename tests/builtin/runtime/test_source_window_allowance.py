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

"""A synchronous flush uses the same durable allowance across runtime restarts."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferenceTimeoutError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.persistence import topic_memory_budget
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import TOPIC_MEMORY_WORK_BUDGETS_TABLE as BUDGETS
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, composition, open_builtin_runtime
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_recovery import Invocation, ProcessingPaused
from powercontext.builtin.scope import ScopeDraft


def _bind_model(monkeypatch, respond):
    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)


async def _capture(runtime, family):
    scope = (await runtime.scopes.create(ScopeDraft(title=family, summary=family, idempotency_key=family))).scope_id
    if family == "profile":
        await runtime.profiles.put_policy(scope, generation_enabled=True, expected_version=0)
    receipt = await runtime.sources.for_scope(scope).capture(
        CaptureSource(
            source_id="task",
            content="Migration succeeded after rebuilding the index.",
            metadata={"kind": "task-outcome"},
        )
    )
    return scope, receipt.sequence


async def _flush(runtime, family, scope):
    if family == "atomic-memory":
        return await runtime.atomic_memory.for_scope(scope).flush()
    if family == "experience":
        return await runtime.experience.for_scope(scope).incubate()
    return await runtime.profiles.flush(scope)


async def _budget(runtime):
    async with runtime.primary_database.transaction() as connection:
        return (await connection.execute(select(BUDGETS))).mappings().one_or_none()


@pytest.mark.parametrize(
    ("family", "policy", "delay", "stage"),
    [
        ("atomic-memory", RuntimeConfig(artifact_processing_max_window_attempts=1), 300, "window_attempt_limit"),
        ("experience", RuntimeConfig(artifact_processing_max_window_attempts=1), 300, "window_attempt_limit"),
        ("profile", RuntimeConfig(artifact_processing_max_window_attempts=1), 300, "window_attempt_limit"),
        ("profile", RuntimeConfig(artifact_processing_max_window_requests=1), 1800, "window_provider_budget_exceeded"),
    ],
)
def test_source_window_timeout_retains_charges_until_one_retry_is_due(
    tmp_path, monkeypatch, family, policy, delay, stage
):
    sent = 0

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        if sent == 1:
            raise TimeoutError
        return ModelResponse(parts=[TextPart('{"content":null}' if family == "profile" else '{"candidates":[]}')])

    _bind_model(monkeypatch, respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'allowance.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=policy,
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, sequence = await _capture(runtime, family)
            with pytest.raises(InferenceTimeoutError):
                await _flush(runtime, family, scope)
            spent = await _budget(runtime)
            assert spent is not None and spent["attempts"] == spent["requests"] == 1 and spent["tokens"] > 0
            with pytest.raises(InferenceBudgetExceededError) as failure:
                await _flush(runtime, family, scope)
            assert failure.value.decision.stage == stage and failure.value.requests_sent == 0
            assert sent == 1 and await _budget(runtime) == spent

        # A replacement Server honors the original deadline even on its first local invocation.
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            now = spent["finished_at"] + timedelta(seconds=delay - 1)

            async def clock(connection):
                return now

            monkeypatch.setattr(topic_memory_budget, "database_utc_now", clock)
            with pytest.raises(InferenceBudgetExceededError) as failure:
                await _flush(runtime, family, scope)
            assert failure.value.decision.stage == stage and failure.value.requests_sent == 0
            assert sent == 1 and await _budget(runtime) == spent

            now += timedelta(seconds=1)
            # Passing the deadline does not spend the trial while its deployment is paused.
            with Invocation(frozenset({("generation", "")})).bind(), pytest.raises(ProcessingPaused):
                await _flush(runtime, family, scope)
            assert sent == 1 and await _budget(runtime) == spent
            result = await _flush(runtime, family, scope)
            assert sent == 2 and result.previous_cursor == 0 and result.current_cursor == sequence
            assert await _budget(runtime) is None
            assert (await _flush(runtime, family, scope)).current_cursor == sequence
            assert sent == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True], ids=["commit", "interrupted"])
def test_rejected_competing_flush_preserves_the_inflight_profile_attempt(tmp_path, monkeypatch, cancel):
    started, release = asyncio.Event(), asyncio.Event()
    sent = 0

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        started.set()
        await release.wait()
        return ModelResponse(parts=[TextPart('{"content":"# Profile"}')])

    _bind_model(monkeypatch, respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'overlap.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_max_window_reserved_tokens=9_000),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, sequence = await _capture(runtime, "profile")
            async with asyncio.timeout(20):
                inflight = asyncio.create_task(_flush(runtime, "profile", scope))
                await started.wait()
                reserved = await _budget(runtime)
                assert reserved is not None
                try:
                    with pytest.raises(InferenceBudgetExceededError) as rejected:
                        await _flush(runtime, "profile", scope)
                    assert rejected.value.decision.stage == "window_provider_budget_exceeded"
                    assert rejected.value.requests_sent == 0
                    assert await _budget(runtime) == reserved
                    if cancel:
                        inflight.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await inflight
                finally:
                    release.set()
                if not cancel:
                    assert (await inflight).current_cursor == sequence
                    assert sent == 1 and await _budget(runtime) is None
                    return

        # An interrupted owner cannot mark its remaining balance insufficient.
        # The next request can still refill it after a full resource cooldown.
        now = reserved["started_at"] + timedelta(minutes=30) - timedelta(seconds=1)

        async def clock(connection):
            return now

        monkeypatch.setattr(topic_memory_budget, "database_utc_now", clock)
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            with pytest.raises(InferenceBudgetExceededError):
                await _flush(runtime, "profile", scope)
            assert sent == 1 and await _budget(runtime) == reserved
            now += timedelta(seconds=1)
            assert (await _flush(runtime, "profile", scope)).current_cursor == sequence
            assert sent == 2 and await _budget(runtime) is None

    asyncio.run(scenario())


def test_invalid_profile_markdown_starts_backoff_at_failure_across_restart(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
    sent = 0

    async def clock(connection):
        return now

    async def respond(messages, info):
        nonlocal sent, now
        sent += 1
        if sent == 1:
            now += timedelta(seconds=14)
            return ModelResponse(parts=[TextPart('{"content":" "}')])
        return ModelResponse(parts=[TextPart('{"content":"# Profile"}')])

    _bind_model(monkeypatch, respond)
    monkeypatch.setattr(topic_memory_budget, "database_utc_now", clock)

    async def scenario():
        nonlocal now
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'invalid.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_max_window_attempts=1),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, sequence = await _capture(runtime, "profile")
            with pytest.raises(InvalidInferenceOutputError):
                await _flush(runtime, "profile", scope)
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            now += timedelta(seconds=299)
            with pytest.raises(InferenceBudgetExceededError):
                await _flush(runtime, "profile", scope)
            assert sent == 1
            now += timedelta(seconds=1)
            assert (await _flush(runtime, "profile", scope)).current_cursor == sequence
            assert sent == 2

    asyncio.run(scenario())


def test_single_dispatch_above_token_limit_does_not_spend_an_attempt(tmp_path, monkeypatch):
    async def respond(messages, info):
        pytest.fail("a rejected reservation must never reach the model")

    _bind_model(monkeypatch, respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_max_window_reserved_tokens=1),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, _ = await _capture(runtime, "atomic-memory")
            with pytest.raises(InferenceBudgetExceededError) as failure:
                await _flush(runtime, "atomic-memory", scope)
            decision = failure.value.decision
            assert decision.stage == "window_provider_budget_exceeded"
            assert decision.dimension == "work_tokens" and decision.estimated_value > decision.limit_value == 1
            assert failure.value.requests_sent == 0 and await _budget(runtime) is None

    asyncio.run(scenario())


def test_experience_output_correction_must_reserve_another_window_request(tmp_path, monkeypatch):
    sent = 0

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        return ModelResponse(parts=[TextPart("invalid JSON")])

    _bind_model(monkeypatch, respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'correction.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_max_window_requests=1),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, _ = await _capture(runtime, "experience")
            with pytest.raises(InferenceBudgetExceededError) as failure:
                await _flush(runtime, "experience", scope)
            decision = failure.value.decision
            assert decision.stage == "window_provider_budget_exceeded"
            assert decision.dimension == "request_count" and decision.estimated_value == 2 and decision.limit_value == 1
            assert sent == failure.value.requests_sent == 1
            spent = await _budget(runtime)
            assert spent is not None and spent["attempts"] == spent["requests"] == 1 and spent["tokens"] > 0

    asyncio.run(scenario())


def test_late_worker_cannot_spend_or_settle_a_synchronous_replacement(tmp_path):
    from powercontext.builtin.inference.window_reservations import reserve_dispatch
    from powercontext.builtin.persistence.topic_memory_budget import record_source_window_failure
    from powercontext.builtin.records import BaseValueConflictError
    from powercontext.builtin.runtime.window_processing import WindowDispatch
    from powercontext.builtin.triggers import SOURCE_WINDOW_TRIGGER_NAME
    from tests.processing_claims import hold_claim

    async def scenario():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'replacement.db'}"))
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            scope, sequence = await _capture(runtime, "memory")
            database = runtime.primary_database
            binding = SOURCE_WINDOW_TRIGGER_NAME
            async with database.transaction() as connection:
                await hold_claim(connection, scope, binding, "worker-a")

            def dispatch(token):
                return WindowDispatch(
                    database,
                    scope_id=scope,
                    binding_name=binding,
                    source_after=0,
                    source_through=sequence,
                    cursor_generation=None,
                    claim_token=token,
                )

            worker, sync = dispatch("worker-a"), dispatch(None)
            async with worker.track():
                await reserve_dispatch(10)
                async with sync.track():
                    await reserve_dispatch(20)
                current = await _budget(runtime)
                assert current["attempts"] == 2 and current["tokens"] == 30 and current["finished_at"] is None
                with pytest.raises(BaseValueConflictError):
                    await reserve_dispatch(30)
                async with database.transaction() as connection:
                    await record_source_window_failure(connection, scope, binding, "worker_timeout")
                assert await _budget(runtime) == current
                with pytest.raises(BaseValueConflictError):
                    async with database.transaction() as connection:
                        await worker.complete(connection)
                async with database.transaction() as connection:
                    await sync.complete(connection)
                assert await _budget(runtime) is None

    asyncio.run(scenario())
