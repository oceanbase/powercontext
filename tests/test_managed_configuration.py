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

"""Exercise the configuration boundary without enabling it in Server or changing managed schemas."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, select

from powercontext.builtin.dynamic import pin_configuration
from powercontext.builtin.persistence.processing_migration import bootstrap_processing_schema
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_contracts import WorkerParameters
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.http._generated.models import GetConfigRequest, UpdateConfigRequest
from powercontext.server.config_manager import Revisions
from powercontext.server.configuration_management import list_configuration, write_configuration
from powercontext.server.configuration_store import heads, parameters, read_heads, read_retention_days, read_values
from powercontext.server.managed_configuration import bind_configuration


async def _read(process):
    result = await list_configuration(process, GetConfigRequest(), observe=True, admin=True)
    return {item.name: item.value for item in result.items if item.config_id in {None, process.config_id}}


async def _update(process, values, *, config_id=None):
    request = UpdateConfigRequest.model_validate({
        "items": [{"name": k, "value": v, "config_id": config_id} for k, v in values.items()]
    })
    return await write_configuration(process, request, "test-admin")


@asynccontextmanager
async def _open(path):
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}")
    async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
        db = profile.database
        async with db.transaction() as connection:
            await bootstrap_processing_schema(connection, canonical_processing_manifest(BuiltinConfig(database=config)))
            await connection.run_sync(heads.metadata.create_all)
        yield db, {"POWERCONTEXT_SERVER_DATABASE_URL": config.url}


@contextmanager
def _configuration_reads(database):
    """Measure the extra database reads on the business path, excluding refreshes."""
    reads = []

    def record(connection, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "pc_config_" in statement:
            reads.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_dream_admission_uses_one_snapshot_and_replays_the_accepted_budget(tmp_path):
    from tests.e2e.test_artifact_dreaming import (
        CreateDreamRunRequest,
        DreamError,
        Generator,
        MemoryPipeline,
        atomic_memory_pipeline,
        config,
        open_builtin_runtime,
        seed,
    )

    async def scenario():
        db = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'dream.db'}")
        async with open_builtin_runtime(
            config(db),
            candidate_pipeline=atomic_memory_pipeline(MemoryPipeline()),
            dream_generator=Generator(),
            read_retention_days=read_retention_days,
            dispatch_processing=False,
        ) as runtime:
            scope, _, citation = await seed(runtime)
            database = runtime.profiles.database
            async with database.transaction() as connection:
                await connection.run_sync(heads.metadata.create_all)
            process = await bind_configuration(database, {"POWERCONTEXT_SERVER_DATABASE_URL": db.url})
            service = runtime.dream.for_scope(scope)

            def draft(key):
                return CreateDreamRunRequest(operation="refine_experience", artifacts=(citation,), idempotency_key=key)

            await _update(process, {"dream_budget": {"max_items": 8}, "dream_max_pending_per_scope": 1})
            await process.manager.refresh()
            with pin_configuration(process.manager.current.values):
                await _update(process, {"dream_budget": {"max_items": 9}, "dream_max_pending_per_scope": 2})
                await process.manager.refresh()
                with _configuration_reads(database) as reads:
                    first = await service.create(draft("first"))
                    assert first.budget.max_items == 8
                    with pytest.raises(DreamError, match="capacity_exceeded"):
                        await service.create(draft("second"))
                assert not reads
            with pin_configuration(process.manager.current.values), _configuration_reads(database) as reads:
                assert (await service.create(draft("second"))).budget.max_items == 9
                assert await service.create(draft("first")) == first
            assert not reads

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("snapshot_days", "stored_days", "expected_reads", "remaining"),
    [
        (None, 1, 0, ("older", "old", "new")),
        (90, 1, 0, ("older", "old", "new")),
        (2, None, 1, ("older", "old", "new")),
        (2, "missing", 1, ("older", "old", "new")),
        (2, 30, 1, ("old", "new")),
        (30, 2, 1, ("new",)),
    ],
)
def test_pruning_checks_current_policy_only_for_expired_records(
    tmp_path, snapshot_days, stored_days, expected_reads, remaining
):
    from datetime import UTC, datetime, timedelta

    from powercontext.builtin.persistence.decision_observations import DecisionObservationRepository
    from powercontext.builtin.persistence.tables import DECISION_OBSERVATIONS_TABLE
    from powercontext.builtin.runtime.decision_observation_ledger import RelationalDecisionObservationSink
    from tests.builtin.persistence.test_decision_observation_repository import SCOPE, _observation

    async def scenario():
        async with _open(tmp_path / "observations.db") as (database, env):
            process = await bind_configuration(database, env)
            repo = DecisionObservationRepository(read_retention_days=read_retention_days)
            now = datetime.now(UTC)
            async with database.transaction() as connection:
                await connection.run_sync(DECISION_OBSERVATIONS_TABLE.create, checkfirst=True)
                for name, age in (("older", 40), ("old", 10)):
                    await repo.append(
                        connection, _observation(observation_id=name, created_at=now - timedelta(days=age))
                    )
                other = _observation(observation_id="other", created_at=now - timedelta(days=100))
                await repo.append(connection, other.model_copy(update={"scope_id": "other-scope"}))
            key = "decision_observation_retention_days"
            if stored_days == "missing":
                async with database.transaction() as connection:
                    await connection.execute(delete(parameters).where(parameters.c.name == key))
            else:
                await _update(process, {key: stored_days})
            sink = RelationalDecisionObservationSink(database, repo, retention_days=1)
            with pin_configuration({key: snapshot_days}), _configuration_reads(database) as reads:
                await sink.record(_observation(observation_id="new", created_at=now))
            assert len(reads) == expected_reads
            async with database.transaction() as connection:
                records = await repo.observations(connection, SCOPE)
                assert tuple(record.observation_id for record in records) == remaining
                assert len(await repo.observations(connection, "other-scope")) == 1

    asyncio.run(scenario())


def test_independent_instances_reload_and_restart(tmp_path):
    async def scenario():
        async with _open(tmp_path / "server.db") as (database, env):
            a = await bind_configuration(
                database,
                {
                    **env,
                    "POWERCONTEXT_SERVER_RUNTIME_RECALL_FTS_WEIGHT": "1.5",
                    "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_MAX_WORKERS": "7",
                    "POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET": "private-value-for-test-only-12345678",
                },
            )
            initialized = json.loads(a.startup_summary)["initialized"]
            assert "recall_fts_weight" in initialized[0]["explicit"]
            assert "recall_vector_weight" in initialized[0]["default"]
            assert "topic_memory_max_workers" in initialized[1]["explicit"]
            assert "private-value" not in a.startup_summary
            b_env = {
                **env,
                "POWERCONTEXT_SERVER_CONFIG_ID": "B",
                "POWERCONTEXT_SERVER_RUNTIME_RECALL_FTS_WEIGHT": "-1",
                "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_MAX_WORKERS": "9",
            }
            b = await bind_configuration(database, b_env)
            assert [entry["level"] for entry in json.loads(b.startup_summary)["initialized"]] == ["server"]
            repeated = await bind_configuration(database, b_env)
            assert json.loads(repeated.startup_summary) == {"config_id": "B", "initialized": []}
            assert b.settings.runtime.topic_memory_max_workers == 9
            assert b.settings.runtime.recall_fts_weight == 1.5
            assert a.settings.runtime.topic_memory_max_workers == 7
            async with database.transaction() as connection:
                rows = (await connection.execute(select(parameters.c.value))).scalars().all()
                assert len(rows) == 79 + 2 * 41
                assert "private-value" not in str(rows)
                assert len((await connection.execute(select(heads))).all()) == 3
            public = await _read(a)
            assert len(public) == 123
            assert public["database_kind"] == "sqlite"
            assert public["config_id"] == "default"
            assert "private-value" not in repr(public)
            old = a.manager.current
            await _update(a, {"recall_vector_weight": 2, "topic_memory_max_workers": 3, "logging_level": "debug"})
            assert (await _read(a))["logging_level"] == "DEBUG"
            assert a.manager.current is old
            assert await a.manager.refresh()
            assert not await a.manager.refresh()
            assert await b.manager.refresh()
            assert a.manager.current.revisions == Revisions(2, 2)
            assert b.manager.current.revisions == Revisions(2, 1)
            assert a.manager.current.values["topic_memory_max_workers"] == 3
            assert b.manager.current.values["topic_memory_max_workers"] == 9
            assert old.values["recall_vector_weight"] == 1
            assert WorkerParameters.from_values(b.manager.current.values).recall_vector_weight == 2
            assert "logging_level" not in a.manager.current.values
            assert a.settings.logging.level == "INFO"
            # Even malformed assignments are ignored once their scope has been initialized.
            after = await bind_configuration(
                database,
                {
                    **env,
                    "POWERCONTEXT_SERVER_LOGGING_LEVEL": "bad",
                    "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_MAX_WORKERS": "0",
                    "POWERCONTEXT_SERVER_INFERENCE_GENERATION_REQUEST_BUDGET": "not-json",
                },
            )
            assert after.settings.logging.level == "DEBUG"
            assert after.settings.runtime.topic_memory_max_workers == 3
            assert after.startup == Revisions(2, 2)
            await _update(a, {"memory_max_workers": 2}, config_id="B")
            assert not await a.manager.refresh()
            assert await b.manager.refresh()
            assert b.manager.current.revisions == Revisions(2, 2)

    asyncio.run(scenario())


def test_no_partial_changes_or_fallback_on_failure(tmp_path):
    async def scenario():
        async with _open(tmp_path / "failure.db") as (database, env):
            with pytest.raises(ValidationError):
                await bind_configuration(database, {**env, "POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS": "0"})
            async with database.transaction() as connection:
                assert not await read_heads(connection, "default")
            a = await bind_configuration(database, env)
            with pytest.raises(ValueError, match="read-only"):
                await _update(a, {"database_kind": "oceanbase"})
            with pytest.raises(ValidationError):
                await _update(a, {"recall_fts_weight": 0, "recall_vector_weight": 0, "memory_max_workers": 7})
            assert not await a.manager.refresh()
            await _update(a, {"memory_worker_timeout_seconds": 600.0})
            await _update(a, {"memory_worker_timeout_seconds": 600})
            async with database.transaction() as connection:
                assert (await read_heads(connection, "default"))["server"].revision == 2
                records = await read_values(connection, "default")
                assert records["memory_max_workers"].encoded == "1"
                assert records["memory_worker_timeout_seconds"].value_revision == 1
                assert records["memory_worker_timeout_seconds"].explicit
                await connection.execute(delete(parameters).where(parameters.c.name == "memory_max_workers"))
            old = a.manager.current
            with pytest.raises(ValueError, match="Missing dynamic"):
                await a.manager.refresh()
            assert a.manager.current is old
            with pytest.raises(ValueError, match="Incomplete"):
                await bind_configuration(database, env)

    asyncio.run(scenario())


def test_concurrent_first_launch_preserves_the_winning_configuration(tmp_path):
    async def scenario():
        async with _open(tmp_path / "race.db") as (database, env):
            a, b = await asyncio.gather(
                *(
                    bind_configuration(
                        database,
                        {
                            **env,
                            "POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS": str(workers),
                            "POWERCONTEXT_SERVER_RUNTIME_RECALL_FTS_WEIGHT": str(workers),
                        },
                    )
                    for workers in (2, 8)
                )
            )
            assert a.startup == b.startup == Revisions(1, 1)
            assert a.settings.runtime.memory_max_workers == b.settings.runtime.memory_max_workers
            assert a.settings.runtime.recall_fts_weight == b.settings.runtime.recall_fts_weight
            assert a.settings.runtime.memory_max_workers == a.settings.runtime.recall_fts_weight

    asyncio.run(scenario())


def test_release_without_definition_changes_preserves_values_and_revisions(tmp_path):
    async def scenario():
        async with _open(tmp_path / "release.db") as (db, env):
            first = await bind_configuration(db, env)
            await bind_configuration(db, {**env, "POWERCONTEXT_SERVER_CONFIG_ID": "second"})
            await _update(first, {"memory_max_workers": 4}, config_id="second")
            async with db.transaction() as connection:
                before = await read_heads(connection, "second")
                await connection.execute(
                    heads.update().where(heads.c.level == "global").values(software_version="0.1.0")
                )
            newer = await bind_configuration(db, env)
            assert newer.startup == first.startup
            async with db.transaction() as connection:
                assert await read_heads(connection, "second") == before
                assert (await read_values(connection, "second"))["memory_max_workers"].encoded == "4"

    asyncio.run(scenario())


def test_manager_drives_request_and_task_inputs_from_one_generation(tmp_path):
    from httpx import ASGITransport, AsyncClient
    from starlette.responses import JSONResponse

    from powercontext.server.http_limits import HttpAdmissionMiddleware

    async def scenario():
        async with _open(tmp_path / "both.db") as (database, env):
            process = await bind_configuration(database, env)
            dispatched = WorkerParameters.from_values(process.manager.current.values)

            async def respond(scope, receive, send):
                current = scope["state"]["config_snapshot"]
                await JSONResponse(current.values["recall_vector_weight"])(scope, receive, send)

            handler = HttpAdmissionMiddleware(
                respond, max_concurrent_requests=1, snapshot=lambda: process.manager.current
            )
            async with AsyncClient(transport=ASGITransport(app=handler), base_url="http://test") as client:
                await _update(process, {"recall_vector_weight": 1.75, "topic_memory_generation_concurrency": 3})
                assert (await client.get("/")).json() == dispatched.recall_vector_weight == 1.0
                await process.manager.refresh()
                current = WorkerParameters.from_values(process.manager.current.values)
                assert (await client.get("/")).json() == current.recall_vector_weight == 1.75
                assert current.topic_memory_generation_concurrency == 3
                assert dispatched.topic_memory_generation_concurrency == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("flag", "model"),
    [("memory_rerank_enabled", "rerank_model"), ("decision_assistance_enabled", "decision_model")],
)
def test_model_dependencies_checked_before_initialization_and_save(tmp_path, flag, model):
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError

    async def scenario():
        async with _open(tmp_path / "models.db") as (database, env):
            with pytest.raises(BuiltinConfigurationError):
                await bind_configuration(database, {**env, f"POWERCONTEXT_SERVER_RUNTIME_{flag.upper()}": "true"})
            async with database.transaction() as connection:
                assert not await read_heads(connection, "default")

            process = await bind_configuration(database, env)
            with pytest.raises(ValueError):
                await _update(process, {flag: True})
            assert (await _read(process))[flag] is False
            await _update(process, {flag: True, model: "openai:gpt-4.1-mini"})
            with pytest.raises(ValueError):
                await _update(process, {model: None})
            assert (await _read(process))[model] == "openai:gpt-4.1-mini"

    asyncio.run(scenario())


def test_unavailable_schedules_cannot_poison_startup_or_later_restarts(tmp_path):
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError

    async def scenario():
        async with _open(tmp_path / "schedules.db") as (database, env):
            with pytest.raises(BuiltinConfigurationError):
                await bind_configuration(database, {**env, "POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS": "15"})
            async with database.transaction() as connection:
                assert not await read_heads(connection, "default")
            process = await bind_configuration(database, env)
            for name, value in (
                ("memory_schedule_seconds", 15),
                ("topic_memory_schedule_seconds", 30),
                ("experience_schedule_seconds", 45),
                ("profile_schedule_enabled", True),
                ("generation_model", "test:new"),
            ):
                with pytest.raises(ValueError):
                    await _update(process, {name: value, "memory_max_workers": 3})
            restarted = await bind_configuration(database, env)
            assert restarted.startup == process.startup
            assert restarted.settings.runtime.memory_max_workers == 1

    asyncio.run(scenario())
