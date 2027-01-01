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

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Column, MetaData, String, Table, insert, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from powercontext.builtin.persistence.migrations import SQLiteMigrationRunner
from powercontext.builtin.persistence.migrations.deployment import deployment_runner, server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.seekdb import SeekDBConfig, SeekDBProfile
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.server.gateway_epochs import (
    CLEANUP_LIMIT,
    EPOCHS,
    RECOVERY_SECONDS,
    EpochConflict,
    EpochLimits,
    EpochSpec,
    EpochStore,
    Session,
)
from powercontext.server.metrics import ServerMetrics
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, HttpConfig, McpConfig, ServerSettings
from tests.builtin.persistence.test_portable_storage_migration import apply, configuration, previous_bundle
from tests.e2e.atomic_memory_migration_backend import migration_profile

SESSION = Session("deployment", "service:host", "scope", "powercontext:chat")
SPEC = EpochSpec(establishment_reference="first", expires_at=2000, compatibility="chat-v1")


@pytest.mark.parametrize("enabled", [True, False])
def test_managed_epoch_storage_requires_explicit_selection(tmp_path, enabled) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'managed.db'}")
    settings = ServerSettings(
        database=config,
        http=HttpConfig(uds=Path("/tmp/pc-gateway-epoch-managed.sock")) if enabled else HttpConfig(),  # noqa: S108
        access=AccessControlConfig(mode="enforced") if enabled else AccessControlConfig(),
        gateway_state_token=SecretStr("channel") if enabled else None,
    )
    runner = deployment_runner(settings)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    runner.verify()

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            if not enabled:
                with pytest.raises(MigrationError, match="feature tables"):
                    await store.initialize()
                return
            await store.initialize()
            assert await store.open(SESSION, SPEC) == await store.resolve(SESSION)

    asyncio.run(scenario())


def test_lease_upgrade_preserves_the_gateway_session_from_1_6_5(tmp_path) -> None:
    path = tmp_path / "gateway.db"
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}")
    settings = {**configuration(None), "gateway_state": True}
    previous = previous_bundle(tmp_path / "previous", None, through="v1_6_5", gateway_state=True)
    assert apply(SQLiteMigrationRunner(path, previous, configuration=settings)).revision == "v1_6_5"

    async def open_legacy_session():
        # The current Server correctly rejects a pre-upgrade schema during business startup.
        async with migration_profile(config) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            return await store.open(SESSION, SPEC)

    async def resolve_session():
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            return await store.resolve(SESSION)

    original = asyncio.run(open_legacy_session())
    runner = SQLiteMigrationRunner(path, server_bundle(gateway_state=True), configuration=settings)
    assert apply(runner).changed
    assert runner.verify().state == "ready"
    assert asyncio.run(resolve_session()) == original


def test_enabling_epoch_storage_rejects_database_migrated_without_it(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'managed-toggle.db'}")
    disabled = deployment_runner(ServerSettings(database=config))
    plan = disabled.plan()
    disabled.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    disabled.verify()

    enabled = deployment_runner(
        ServerSettings(
            database=config,
            http=HttpConfig(uds=Path("/tmp/pc-gateway-epoch-toggle.sock")),  # noqa: S108
            access=AccessControlConfig(mode="enforced"),
            gateway_state_token=SecretStr("channel"),
        )
    )
    with pytest.raises(MigrationError, match="missing table pc_gateway_conversations"):
        enabled.plan()


def test_private_epoch_channel_opens_and_resolves_authorized_sessions(tmp_path) -> None:
    from powercontext.builtin.runtime import RuntimeConfig
    from powercontext.server.factory import create_server_app

    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'private-epochs.db'}")
    settings = ServerSettings(
        database=config,
        workspace=tmp_path,
        http=HttpConfig(uds=Path("/tmp/pc-gateway-epoch-private.sock")),  # noqa: S108
        runtime=RuntimeConfig(artifact_processing_families=()),
        access=AccessControlConfig(mode="enforced", deployment_id="test-deployment"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr("core-token")),
        gateway_state_token=SecretStr("state-token"),
        mcp=McpConfig(enabled=False),
    )
    runner = deployment_runner(settings)
    plan = runner.plan()
    runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
    runner.verify()

    app = create_server_app(settings=settings)
    with TestClient(app) as client:
        headers = {
            "Authorization": "Bearer core-token",
            "X-PowerContext-Gateway-State": "state-token",
        }
        scope_response = client.post(
            "/v1/scopes",
            headers={"Authorization": "Bearer core-token"},
            json={"title": "Gateway epoch scope", "summary": "Test", "idempotency_key": "scope-epoch"},
        )
        assert scope_response.status_code == 201, scope_response.text
        scope_id = scope_response.json()["scope_id"]
        assert not any(
            getattr(route, "path", "").startswith("/_powercontext/private/gateway-epochs")
            and getattr(route, "include_in_schema", False)
            for route in app.routes
        )
        binding = client.post(
            "/v1/access/bindings/create",
            headers={"Authorization": "Bearer core-token"},
            json={
                "subject": {"type": "service", "id": "server-token"},
                "resource": {"type": "scope", "scope_id": scope_id},
                "role": "gateway.user",
                "idempotency_key": "epoch-gateway-invoke",
            },
        )
        assert binding.status_code == 201, binding.text
        generation_response = client.post("/_powercontext/private/gateway-epochs/process", headers=headers)
        assert generation_response.status_code == 200, generation_response.text
        generation = generation_response.json()["generation"]
        command = {
            "scope_id": scope_id,
            "conversation_id": "powercontext:host-session",
            "generation": generation,
        }
        assert (
            client.post("/_powercontext/private/gateway-epochs/resolve", headers=headers, json=command).status_code
            == 409
        )
        opened = client.post(
            "/_powercontext/private/gateway-epochs/open",
            headers=headers,
            json={
                **command,
                "establishment_reference": "establishment-1",
                "expires_at": int(time.time()) + 3600,
                "compatibility": "chat-v1",
            },
        )
        assert opened.status_code == 200, opened.text
        current = client.post("/_powercontext/private/gateway-epochs/resolve", headers=headers, json=command)
        assert current.status_code == 200
        assert current.json()["handle"] == opened.json()["handle"]

        long_conversation = f"channel:{'c' * 64}:claude-code:{'s' * 256} {'a' * 256}"
        assert len(long_conversation) == 598
        long_command = {**command, "conversation_id": long_conversation}
        long_opened = client.post(
            "/_powercontext/private/gateway-epochs/open",
            headers=headers,
            json={
                **long_command,
                "establishment_reference": "long-establishment",
                "expires_at": int(time.time()) + 3600,
                "compatibility": "chat-v1",
            },
        )
        assert long_opened.status_code == 200, long_opened.text
        long_resolved = client.post("/_powercontext/private/gateway-epochs/resolve", headers=headers, json=long_command)
        assert long_resolved.status_code == 200, long_resolved.text
        assert long_resolved.json()["handle"] == long_opened.json()["handle"]

        execution_response = client.post(
            "/_powercontext/private/gateway-epochs/acquire",
            headers=headers,
            json={
                **command,
                "handle": opened.json()["handle"],
                "version": opened.json()["version"],
                "owner": "request-1",
            },
        )
        assert execution_response.status_code == 200, execution_response.text
        execution = execution_response.json()
        for step in ("sending", "before_release", "release_authorized", "completed"):
            advanced = client.post(
                "/_powercontext/private/gateway-epochs/advance",
                headers=headers,
                json={**command, "execution": execution, "step": step},
            )
            assert advanced.status_code == 204, advanced.text
        assert (
            client.post(
                "/_powercontext/private/gateway-epochs/resolve",
                headers={"Authorization": "Bearer core-token"},
                json=command,
            ).status_code
            == 403
        )


def test_explicit_open_is_unique_and_recovery_is_partitioned(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'epochs.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            with pytest.raises(EpochConflict):
                await store.resolve(SESSION)
            results = await asyncio.gather(
                store.open(SESSION, SPEC),
                store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "other"})),
                return_exceptions=True,
            )
            assert sum(isinstance(result, EpochConflict) for result in results) == 1
            epoch = await store.resolve(SESSION)
            assert epoch in results
            assert epoch.execution_state == "idle"
            assert epoch.version == 1

        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            assert await store.resolve(SESSION, handle=epoch.handle) == epoch
            for field in ("deployment", "principal", "scope", "conversation"):
                with pytest.raises(EpochConflict):
                    await store.resolve(replace(SESSION, **{field: "other"}), handle=epoch.handle)

    asyncio.run(scenario())


def test_only_the_current_owner_can_advance_or_release_an_execution(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'owners.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC)
            results = await asyncio.gather(
                *(store.acquire(SESSION, epoch.handle, epoch.version, owner) for owner in ("one", "two")),
                return_exceptions=True,
            )
            assert sum(isinstance(result, EpochConflict) for result in results) == 1
            lease = next(result for result in results if not isinstance(result, BaseException))
            with pytest.raises(EpochConflict):
                await store.advance(SESSION, lease.model_copy(update={"owner": "stale"}), "sending")
            with pytest.raises(EpochConflict):
                await store.advance(SESSION, lease, "completed")
            await store.advance(SESSION, lease, "failed")
            with pytest.raises(EpochConflict):
                await store.acquire(SESSION, epoch.handle, epoch.version, "stale-version")
            current = await store.resolve(SESSION)
            retry = await store.acquire(SESSION, current.handle, current.version, "retry")
            with pytest.raises(EpochConflict):
                await store.advance(SESSION, lease, "failed")
            await store.advance(SESSION, retry, "sending")
            await store.advance(SESSION, retry, "unknown")
            current = await store.resolve(SESSION)
            assert current.execution_state == "unknown"
            with pytest.raises(EpochConflict):
                await store.acquire(SESSION, current.handle, current.version, "no-resend")

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["preparing", "sending", "release_authorized"])
def test_restart_fences_unfinished_executions(tmp_path, stage) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC)
            lease = await store.acquire(SESSION, epoch.handle, epoch.version, "owner")
            if stage != "preparing":
                await store.advance(SESSION, lease, "sending")
            if stage == "release_authorized":
                await store.advance(SESSION, lease, stage)

        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            recovered = await store.resolve(SESSION)
            assert recovered.execution_state == "unknown"
            assert recovered.version == lease.version + 1
            with pytest.raises(EpochConflict):
                await store.advance(SESSION, lease, "failed")

    asyncio.run(scenario())


def test_assert_execution_requires_the_current_unexpired_preparing_owner(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'execution.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            now = 1000
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            session = replace(SESSION, generation=store.generation)
            epoch = await store.open(session, SPEC)
            execution = await store.acquire(session, epoch.handle, epoch.version, "writer")
            preparing = await store.resolve(session)
            async with profile.database.transaction() as connection:
                assert await store.assert_execution(connection, session, execution) is None
            assert await store.resolve(session) == preparing

            for field in ("deployment", "principal", "scope", "conversation", "generation"):
                with pytest.raises(EpochConflict):
                    async with profile.database.transaction() as connection:
                        await store.assert_execution(connection, replace(session, **{field: "other"}), execution)
            for change in (
                {"handle": "other"},
                {"version": epoch.version},
                {"owner": "other"},
                {"process_generation": "old"},
            ):
                with pytest.raises(EpochConflict):
                    async with profile.database.transaction() as connection:
                        await store.assert_execution(connection, session, execution.model_copy(update=change))

            await store.advance(session, execution, "sending")
            with pytest.raises(EpochConflict):
                async with profile.database.transaction() as connection:
                    await store.assert_execution(connection, session, execution)
            await store.advance(session, execution, "failed")
            next_owner = await store.acquire(session, epoch.handle, execution.version, "next")
            now = SPEC.expires_at
            with pytest.raises(EpochConflict):
                async with profile.database.transaction() as connection:
                    await store.assert_execution(connection, session, next_owner)

    asyncio.run(scenario())


def test_assert_execution_holds_ownership_through_the_callers_transaction(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'execution-lock.db'}", busy_timeout_ms=0)

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC)
            execution = await store.acquire(SESSION, epoch.handle, epoch.version, "writer")
            async with profile.database.transaction() as connection:
                await store.assert_execution(connection, SESSION, execution)
                with pytest.raises(OperationalError, match="database is locked"):
                    await store.advance(SESSION, execution, "failed")
                with pytest.raises(OperationalError, match="database is locked"):
                    await store.start_generation()
            await store.advance(SESSION, execution, "failed")
            with pytest.raises(EpochConflict):
                async with profile.database.transaction() as connection:
                    await store.assert_execution(connection, SESSION, execution)

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["sqlite", "seekdb"])
def test_transition_and_history_share_rollback_and_reject_late_writes(short_tmp_path, backend) -> None:
    history = Table("history", MetaData(), Column("handle", String(64), primary_key=True), Column("value", String(64)))
    if backend == "seekdb":
        pytest.importorskip("pylibseekdb")
        storage = SeekDBProfile.open(SeekDBConfig(path=short_tmp_path / "db"), tables=(history,))
    else:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{short_tmp_path / 'history.db'}")
        storage = SQLiteProfile.open(config, tables=(history,))

    async def scenario() -> None:
        async with storage as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            writer = await store.acquire(SESSION, first.handle, first.version, "old-writer")
            async with profile.database.transaction() as connection:
                await store.assert_execution(connection, SESSION, writer)
                await connection.execute(insert(history).values(handle=first.handle, value="original"))
            await store.advance(SESSION, writer, "failed")
            predecessor = await store.resolve(SESSION)
            spec = SPEC.model_copy(update={"establishment_reference": "second"})
            command = (SESSION, first.handle, writer.version, "switch", spec)
            migrate = update(history).where(history.c.handle == first.handle)

            with pytest.raises(IntegrityError):
                async with profile.database.transaction() as connection:
                    pending, created = await store.transition_in_transaction(connection, *command)
                    assert created
                    await connection.execute(migrate.values(handle=pending.handle))
                    await connection.execute(insert(history).values(handle=pending.handle, value="duplicate"))
            assert await store.resolve(SESSION) == predecessor
            with pytest.raises(EpochConflict):
                await store.transition_result(SESSION, "switch")

            async with profile.database.transaction() as connection:
                second, created = await store.transition_in_transaction(connection, *command)
                assert created
                await connection.execute(migrate.values(handle=second.handle))
            async with profile.database.transaction() as connection:
                assert await store.transition_in_transaction(connection, *command) == (second, False)
            with pytest.raises(EpochConflict):
                async with profile.database.transaction() as connection:
                    await store.assert_execution(connection, SESSION, writer)
                    await connection.execute(update(history).values(value="late"))
            assert await store.resolve(SESSION) == second
            async with profile.database.transaction() as connection:
                assert (await connection.execute(select(history))).all() == [(second.handle, "original")]

    asyncio.run(scenario())


def test_transition_is_atomic_and_replays_the_original_result(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'transition.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            successor = SPEC.model_copy(update={"establishment_reference": "second"})

            async def transition(spec=successor):
                return await store.transition(SESSION, first.handle, first.version, "switch", spec)

            with pytest.raises(EpochConflict):
                await transition(SPEC)
            assert await store.resolve(SESSION) == first
            second, repeated = await asyncio.gather(transition(), transition())
            assert repeated == second
            assert second.handle != first.handle
            assert await store.resolve(SESSION, establishment_reference="second") == second
            with pytest.raises(EpochConflict):
                await store.resolve(SESSION, handle=first.handle)
            with pytest.raises(EpochConflict):
                await transition(successor.model_copy(update={"expires_at": 3000}))
            execution = await store.acquire(SESSION, second.handle, second.version, "new")
            with pytest.raises(EpochConflict):
                await store.transition(SESSION, second.handle, execution.version, "busy", SPEC)
            await store.advance(SESSION, execution, "sending")
            await store.advance(SESSION, execution, "release_authorized")
            await store.advance(SESSION, execution, "completed")
            assert await transition() == second
            assert await store.transition_result(SESSION, "switch") == second

    asyncio.run(scenario())


def test_acquire_rejects_a_stale_epoch_after_transition(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'stale-epoch.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            successor = await store.transition(
                SESSION,
                first.handle,
                first.version,
                "advance-session",
                SPEC.model_copy(update={"establishment_reference": "successor"}),
            )
            with pytest.raises(EpochConflict):
                await store.acquire(SESSION, first.handle, first.version, "stale")
            lease = await store.acquire(SESSION, successor.handle, successor.version, "current")
            assert lease.handle == successor.handle

    asyncio.run(scenario())


def test_authorized_delivery_can_complete_after_epoch_expiry(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'delivery-expiry.db'}")

    async def scenario() -> None:
        now = 1000
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC)
            lease = await store.acquire(SESSION, epoch.handle, epoch.version, "delivery")
            await store.advance(SESSION, lease, "sending")
            await store.advance(SESSION, lease, "release_authorized")

            now = SPEC.expires_at
            replacement = SPEC.model_copy(update={"establishment_reference": "replacement", "expires_at": now + 1000})
            with pytest.raises(EpochConflict):
                await store.open(SESSION, replacement)
            await store.advance(SESSION, lease, "completed")
            with pytest.raises(EpochConflict):
                await store.resolve(SESSION)
            with pytest.raises(EpochConflict):
                await store.acquire(SESSION, epoch.handle, lease.version, "retry")
            assert (await store.open(SESSION, replacement)).handle != epoch.handle

    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["sending", "release_authorized"])
def test_advance_rechecks_expiry_after_waiting_for_the_write_lock(tmp_path, step) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'advance-lock-{step}.db'}")

    async def scenario() -> None:
        now = 1000
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            blocker = replace(SESSION, conversation="lock-holder")
            blocker_epoch = await store.open(blocker, SPEC)
            blocker_lease = await store.acquire(blocker, blocker_epoch.handle, blocker_epoch.version, "blocker")
            target = replace(SESSION, conversation="advance-target")
            epoch = await store.open(target, SPEC)
            lease = await store.acquire(target, epoch.handle, epoch.version, "target")
            if step == "release_authorized":
                await store.advance(target, lease, "sending")
            async with profile.database.transaction() as connection:
                await store.assert_execution(connection, blocker, blocker_lease)
                pending = asyncio.create_task(store.advance(target, lease, step))
                await asyncio.sleep(0.05)
                assert not pending.done()
                now = SPEC.expires_at

            with pytest.raises(EpochConflict):
                await pending

            async with profile.database.transaction() as connection:
                row = (
                    await connection.execute(
                        select(EPOCHS.c.execution_state, EPOCHS.c.owner, EPOCHS.c.version).where(
                            EPOCHS.c.handle == epoch.handle
                        )
                    )
                ).one()
            expected_state = "sending" if step == "release_authorized" else "preparing"
            assert tuple(row) == (expected_state, "target", lease.version)

    asyncio.run(scenario())


def test_epoch_open_rejects_a_record_over_the_record_byte_budget(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'record-budget.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            limits = EpochLimits(
                max_record_bytes=2048,
                max_session_records=4,
                max_session_bytes=4096,
                max_total_records=8,
                max_total_bytes=16384,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            assert await store.open(SESSION, SPEC)
            large = SPEC.model_copy(update={"establishment_reference": "large", "compatibility": "x" * 1024})
            with pytest.raises(EpochConflict):
                await store.open(replace(SESSION, conversation="large-record"), large)

    asyncio.run(scenario())


def test_epoch_open_rejects_retained_session_records_at_capacity(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'session-records.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            limits = EpochLimits(
                max_record_bytes=4096,
                max_session_records=2,
                max_session_bytes=8192,
                max_total_records=8,
                max_total_bytes=32768,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            await store.close(SESSION, first.handle, first.version, "closed")
            second = await store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "second"}))
            with pytest.raises(EpochConflict):
                await store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "third"}))
            assert await store.resolve(SESSION) == second
            assert await store.open(replace(SESSION, conversation="other"), SPEC)

    asyncio.run(scenario())


def test_epoch_open_rejects_retained_session_bytes_at_capacity(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'session-bytes.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            limits = EpochLimits(
                max_record_bytes=2048,
                max_session_records=8,
                max_session_bytes=3000,
                max_total_records=16,
                max_total_bytes=16384,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            await store.close(SESSION, first.handle, first.version, "closed")
            with pytest.raises(EpochConflict):
                await store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "second"}))
            assert await store.open(replace(SESSION, conversation="other"), SPEC)

    asyncio.run(scenario())


def test_epoch_open_rejects_global_records_at_capacity(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'total-records.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            limits = EpochLimits(
                max_record_bytes=4096,
                max_session_records=2,
                max_session_bytes=8192,
                max_total_records=2,
                max_total_bytes=32768,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            assert await store.open(replace(SESSION, conversation="first"), SPEC)
            assert await store.open(replace(SESSION, conversation="second"), SPEC)
            with pytest.raises(EpochConflict):
                await store.open(replace(SESSION, conversation="third"), SPEC)

    asyncio.run(scenario())


def test_concurrent_seekdb_opens_share_global_capacity_from_empty(short_tmp_path) -> None:
    pytest.importorskip("pylibseekdb")
    config = SeekDBConfig(path=short_tmp_path / "db")

    async def scenario() -> None:
        async with SeekDBProfile.open(config, tables=()) as profile:
            limits = EpochLimits(max_session_records=4, max_total_records=4)
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            sessions = [replace(SESSION, conversation=f"concurrent-{index}") for index in range(8)]
            results = await asyncio.gather(*(store.open(session, SPEC) for session in sessions), return_exceptions=True)
            assert sum(isinstance(result, EpochConflict) for result in results) == 4
            for session, result in zip(sessions, results, strict=True):
                if isinstance(result, EpochConflict):
                    with pytest.raises(EpochConflict):
                        await store.resolve(session)
                else:
                    assert await store.resolve(session) == result

    asyncio.run(scenario())


def test_epoch_open_rejects_global_bytes_at_capacity(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'total-bytes.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            limits = EpochLimits(
                max_record_bytes=2048,
                max_session_records=4,
                max_session_bytes=3000,
                max_total_records=8,
                max_total_bytes=3500,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            first = await store.open(replace(SESSION, conversation="first"), SPEC)
            with pytest.raises(EpochConflict):
                await store.open(replace(SESSION, conversation="second"), SPEC)
            assert await store.resolve(replace(SESSION, conversation="first")) == first

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["sqlite", "seekdb"])
def test_rejected_transition_preserves_predecessor_and_existing_results(short_tmp_path, backend) -> None:
    if backend == "seekdb":
        pytest.importorskip("pylibseekdb")
        storage = SeekDBProfile.open(SeekDBConfig(path=short_tmp_path / "db"), tables=())
    else:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{short_tmp_path / 'transition-budget.db'}")
        storage = SQLiteProfile.open(config, tables=())

    async def scenario() -> None:
        async with storage as profile:
            limits = EpochLimits(
                max_record_bytes=4096,
                max_session_records=3,
                max_session_bytes=16384,
                max_total_records=3,
                max_total_bytes=65536,
            )
            store = EpochStore(profile.database, clock=lambda: 1000, limits=limits)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            second_spec = SPEC.model_copy(update={"establishment_reference": "second"})
            second = await store.transition(SESSION, first.handle, first.version, "t1", second_spec)
            third_spec = SPEC.model_copy(update={"establishment_reference": "third"})
            third = await store.transition(SESSION, second.handle, second.version, "t2", third_spec)

            rejected_spec = SPEC.model_copy(update={"establishment_reference": "rejected"})
            with pytest.raises(EpochConflict):
                await store.transition(SESSION, third.handle, third.version, "t3", rejected_spec)

            assert await store.resolve(SESSION) == third
            assert await store.transition_result(SESSION, "t1") == second
            assert await store.transition_result(SESSION, "t2") == third
            with pytest.raises(EpochConflict):
                await store.transition_result(SESSION, "t3")
            assert await store.transition(SESSION, second.handle, second.version, "t2", third_spec) == third

    asyncio.run(scenario())


def test_expired_unknown_epoch_requires_explicit_close_before_reopening(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'unknown-expiry.db'}")

    async def scenario() -> None:
        now = 1000
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC.model_copy(update={"expires_at": 1100}))
            lease = await store.acquire(SESSION, epoch.handle, epoch.version, "uncertain")
            await store.advance(SESSION, lease, "sending")
            await store.advance(SESSION, lease, "unknown")
            assert (await store.resolve(SESSION)).execution_state == "unknown"
            now = 1200
            await store.start_generation()
            with pytest.raises(EpochConflict):
                await store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "replacement"}))
            with pytest.raises(EpochConflict):
                await store.close(SESSION, epoch.handle, epoch.version, "closed")
            await store.close(SESSION, epoch.handle, lease.version, "closed")
            reopened = await store.open(SESSION, SPEC.model_copy(update={"establishment_reference": "replacement"}))
            assert reopened.handle != epoch.handle

    asyncio.run(scenario())


def test_expired_interrupted_send_can_be_invalidated_after_restart(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'expired-send.db'}")

    async def scenario() -> None:
        now = 1000
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            epoch = await store.open(SESSION, SPEC)
            lease = await store.acquire(SESSION, epoch.handle, epoch.version, "interrupted")
            await store.advance(SESSION, lease, "sending")
            now = SPEC.expires_at
            with pytest.raises(EpochConflict):
                await store.advance(SESSION, lease, "release_authorized")
            with pytest.raises(EpochConflict):
                await store.resolve(SESSION)

            session = replace(SESSION, generation=await store.start_generation())
            recovered = await store.resolve(session)
            assert recovered.execution_state == "unknown"
            assert recovered.version == lease.version + 1
            assert await store.resolve(session, handle=epoch.handle) == recovered
            assert await store.resolve(session, establishment_reference=SPEC.establishment_reference) == recovered
            with pytest.raises(EpochConflict):
                await store.acquire(session, recovered.handle, recovered.version, "retry")
            with pytest.raises(EpochConflict):
                await store.close(session, epoch.handle, lease.version, "invalidated")

            await store.close(session, recovered.handle, recovered.version, "invalidated")
            replacement = SPEC.model_copy(update={"establishment_reference": "replacement", "expires_at": now + 1000})
            assert (await store.open(session, replacement)).handle != epoch.handle

    asyncio.run(scenario())


def test_old_store_cannot_reacquire_after_restart(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'generation-fence.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            first = EpochStore(profile.database, clock=lambda: 1000)
            await first.initialize()
            epoch = await first.open(SESSION, SPEC)
            second = EpochStore(profile.database, clock=lambda: 1000)
            await second.initialize()
            with pytest.raises(EpochConflict):
                await first.acquire(SESSION, epoch.handle, epoch.version, "old-owner")
            lease = await second.acquire(SESSION, epoch.handle, epoch.version, "new-owner")
            assert lease.process_generation == second.generation
            stale = replace(SESSION, generation=first.generation)
            with pytest.raises(EpochConflict):
                await second.advance(stale, lease, "failed")
            with pytest.raises(EpochConflict):
                await first.advance(stale, lease, "failed")
            await second.advance(replace(SESSION, generation=second.generation), lease, "failed")

    asyncio.run(scenario())


def test_transition_id_remains_idempotent_after_successor_changes(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'transition-retention.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            store = EpochStore(profile.database, clock=lambda: 1000)
            await store.initialize()
            first = await store.open(SESSION, SPEC)
            second = await store.transition(
                SESSION,
                first.handle,
                first.version,
                "stable-transition",
                SPEC.model_copy(update={"establishment_reference": "second"}),
            )
            await store.close(SESSION, second.handle, second.version, "closed")
            third = await store.open(
                SESSION,
                SPEC.model_copy(update={"establishment_reference": "third"}),
            )
            assert await store.transition_result(SESSION, "stable-transition") == second
            with pytest.raises(EpochConflict):
                await store.transition(
                    SESSION,
                    third.handle,
                    third.version,
                    "stable-transition",
                    SPEC.model_copy(update={"establishment_reference": "different"}),
                )

    asyncio.run(scenario())


def test_periodic_cleanup_reports_storage_failure_and_recovers(tmp_path, caplog) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'reclaim.db'}", busy_timeout_ms=0)
    caplog.set_level(logging.INFO, logger="powercontext.server.gateway_epochs")
    metrics = ServerMetrics()

    async def wait_for_sample(name, labels=None):
        while True:
            value = metrics.registry.get_sample_value(name, labels)
            if value:
                return value
            await asyncio.sleep(0.01)

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            now = 1000
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            expired = await store.open(SESSION, SPEC)
            await store.close(SESSION, expired.handle, expired.version, "closed")
            now += RECOVERY_SECONDS + 1
            blocker = replace(SESSION, conversation="reclaim-blocker")
            active = await store.open(blocker, SPEC.model_copy(update={"expires_at": now + 3600}))
            lease = await store.acquire(blocker, active.handle, active.version, "reclaim-owner")
            async with store.periodic_cleanup(metrics=metrics, idle_seconds=0.01), asyncio.timeout(5):
                async with profile.database.transaction() as connection:
                    await store.assert_execution(connection, blocker, lease)
                    await wait_for_sample(
                        "powercontext_server_gateway_epoch_reclaim_sweeps_total", {"outcome": "failure"}
                    )
                assert await wait_for_sample("powercontext_server_gateway_epoch_reclaimed_total") == 1
                assert await store.resolve(blocker) == replace(
                    active, execution_state="preparing", version=lease.version
                )

    asyncio.run(scenario())
    events = [
        record for record in caplog.records if getattr(record, "event", None) == "gateway_epoch.reclaim.completed"
    ]
    assert events[0].outcome == "failure"
    assert events[0].exc_info is None
    assert events[-1].outcome == "success"
    assert events[-1].result_count == 1
    assert "reclaim-owner" not in caplog.text
    assert "database is locked" not in caplog.text


def test_periodic_cleanup_drains_backlog_and_retains_owned_and_recoverable_epochs(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'periodic-cleanup.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            now = 1000
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            for index in range(CLEANUP_LIMIT + 1):
                session = replace(SESSION, conversation=f"closed-{index}")
                epoch = await store.open(session, SPEC)
                await store.close(session, epoch.handle, epoch.version, "closed")
            owned = await store.open(SESSION, SPEC)
            lease = await store.acquire(SESSION, owned.handle, owned.version, "in-flight")
            interrupted = replace(SESSION, conversation="interrupted")
            recoverable = await store.open(interrupted, SPEC)
            sending = await store.acquire(interrupted, recoverable.handle, recoverable.version, "interrupted")
            await store.advance(interrupted, sending, "sending")
            async with store.periodic_cleanup(idle_seconds=0.01, backlog_seconds=0.01):
                now = SPEC.expires_at + RECOVERY_SECONDS + 1
                await store.advance(interrupted, sending, "unknown")
                async with asyncio.timeout(5):
                    while True:
                        async with profile.database.transaction() as connection:
                            remaining = set(await connection.scalars(select(EPOCHS.c.handle)))
                        if len(remaining) <= 2:
                            break
                        await asyncio.sleep(0.01)
                assert remaining == {owned.handle, recoverable.handle}
                assert (await store.resolve(interrupted)).execution_state == "unknown"
                await store.advance(SESSION, lease, "failed")

    asyncio.run(scenario())


def test_bounded_cleanup_retains_active_owned_and_recent_unknown(tmp_path) -> None:
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cleanup.db'}")

    async def scenario() -> None:
        async with SQLiteProfile.open(config, tables=()) as profile:
            now = 1000
            store = EpochStore(profile.database, clock=lambda: now)
            await store.initialize()
            for lifecycle in ("closed", "invalidated"):
                session = replace(SESSION, conversation=lifecycle)
                epoch = await store.open(session, SPEC)
                await store.close(session, epoch.handle, epoch.version, lifecycle)
                with pytest.raises(EpochConflict):
                    await store.resolve(session)
            await store.open(replace(SESSION, conversation="expired"), SPEC)
            await store.open(replace(SESSION, conversation="active"), SPEC.model_copy(update={"expires_at": 999999}))
            epoch = await store.open(SESSION, SPEC)
            lease = await store.acquire(SESSION, epoch.handle, epoch.version, "call")
            await store.advance(SESSION, lease, "sending")
            assert await store.cleanup() == 0
            now = 100000
            assert await store.cleanup(limit=2) == 2
            assert await store.cleanup() == 1
            await store.advance(SESSION, lease, "unknown")
            assert await store.cleanup() == 0
            now += 86401
            await store.start_generation()
            assert await store.cleanup() == 1
            assert await store.cleanup() == 0

    asyncio.run(scenario())
