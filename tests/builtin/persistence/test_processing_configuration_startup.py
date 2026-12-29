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

"""The one process of a database adopts a capability widening at its next start; other changes stay offline."""

import asyncio
import hashlib
import json
import os
import sqlite3
import struct
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from powercontext.builtin.authz import AccessControlService
from powercontext.builtin.authz.repository import ACCESS_TABLES, RelationalAccessRepository
from powercontext.builtin.authz.service import BuiltinAuthorizationProvider
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.persistence.migrations import backup
from powercontext.builtin.persistence.migrations.backup import BackupRef, SQLiteBackupProvider
from powercontext.builtin.persistence.migrations.deployment import (
    configured_embedding_profile,
    deployment_runner,
)
from powercontext.builtin.persistence.migrations.maintenance import ManagedMaintenanceRunner
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.mysql import _Journal
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.runtime.composition import BuiltinConfigurationError
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.cli.app import create_cli
from powercontext.server.cli import app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings
from tests.builtin.persistence.test_server_vector_migrations import ControlledEmbedding, connect

GENERATION = InferenceConfig(
    generation_model="openai-chat:test-model", generation_base_url=AnyHttpUrl("http://127.0.0.1:9/v1")
)
# A deployment that stores vectors. Its Embedding model adds no Processing capability of its own.
VECTORS = InferenceConfig(embedding_model="openai:fixture", embedding_profile_id="fixture", embedding_dimension=3)
COMMAND = ["server", "processing-migrate"]


@pytest.fixture(autouse=True)
def clean_server_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)


def _storage(tmp_path: Path) -> SQLiteConfig:
    return SQLiteConfig(url=f"sqlite+aiosqlite:///{(tmp_path / 'server.db').as_posix()}")


def _file(database: SQLiteConfig) -> Path:
    path = make_url(database.url).database
    assert path is not None
    return Path(path)


def _environment(path: Path, database: SQLiteConfig, **inference: object) -> Path:
    """The new configuration as an environment file, which every step of the switch loads."""
    lines = ["POWERCONTEXT_SERVER_DATABASE_KIND=sqlite", f"POWERCONTEXT_SERVER_DATABASE_URL={database.url}"]
    path.write_text("\n".join([*lines, *_inference_lines(**inference)]) + "\n", encoding="utf-8")
    return path


def _inference_lines(**inference: object) -> list[str]:
    return [
        f"POWERCONTEXT_SERVER_INFERENCE_{name.upper()}={value}"
        for name, value in inference.items()
        if value is not None
    ]


def _switch(environment: Path, *arguments: str) -> dict[str, Any]:
    """One step of the switch as an operator runs it: through the CLI, without a terminal, loading the file."""
    result = CliRunner().invoke(create_cli([app]), [*COMMAND, "--env-file", str(environment), *arguments])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _switch_offline(environment: Path, migration_id: str) -> None:
    """The offline switch as its guide spells it out: plan, apply and verify under one new migration ID."""
    plan = _switch(environment, "--action", "plan", "--migration-id", migration_id, "--backup", "auto")
    applied = _switch(
        environment,
        "--action",
        "apply",
        "--migration-id",
        migration_id,
        "--plan-id",
        plan["plan_id"],
        "--backup",
        "auto",
        "--maintenance-confirmed",
        "--yes",
    )
    assert applied["state"] == "ready"
    assert _switch(environment, "--action", "verify", "--migration-id", migration_id)["state"] == "ready"


def _generation(inference: InferenceConfig) -> dict[str, Any]:
    return {"generation_model": inference.generation_model, "generation_base_url": inference.generation_base_url}


def _embedding(inference: InferenceConfig) -> dict[str, Any]:
    return {
        "embedding_model": inference.embedding_model,
        "embedding_profile_id": inference.embedding_profile_id,
        "embedding_dimension": inference.embedding_dimension,
    }


def _settings(inference: InferenceConfig) -> dict[str, Any]:
    """Every model setting; one left out keeps its default."""
    return {**_generation(inference), **_embedding(inference)}


def _declaration(database: SQLiteConfig) -> tuple[str, list[str]]:
    """The migration ID and the capabilities a database declares."""
    with closing(sqlite3.connect(_file(database))) as connection:
        migration_id, manifest = connection.execute(
            "SELECT migration_id,config_manifest FROM pc_artifact_processing_schema WHERE singleton=1"
        ).fetchone()
        return migration_id, json.loads(manifest)["capabilities"]


def _lease(database: SQLiteConfig) -> tuple[str, int]:
    with closing(sqlite3.connect(_file(database))) as connection:
        return connection.execute(
            "SELECT holder_id,supervisor_generation FROM pc_artifact_processing_leases WHERE supervisor_group='global'"
        ).fetchone()


def _journal(database: SQLiteConfig) -> tuple[Path, dict[str, Any]]:
    """The evidence the registered Processing switch recorded, and where."""
    (path,) = _file(database).parent.glob("*.pc-migration-state/processing_configuration/*/maintenance.json")
    return path, json.loads(path.read_text())


def _journal_files(database: SQLiteConfig) -> dict[Path, bytes]:
    """Every evidence file of the registered Processing switch, as it is stored."""
    return {
        path: path.read_bytes()
        for path in _file(database).parent.glob("*.pc-migration-state/processing_configuration/*/maintenance.json")
    }


def _recovery_points(database: SQLiteConfig) -> dict[Path, bytes]:
    """Every file in the directory the recovery points of a database are kept in."""
    return {path: path.read_bytes() for path in _file(database).parent.glob("*.pc-migration-backups/*")}


def _recovery_point_state(database: SQLiteConfig, evidence: dict[str, Any]) -> str:
    return SQLiteBackupProvider(_file(database)).inspect_backup(BackupRef.model_validate(evidence["backup"])).state


def _identities(path: Path, token: str) -> Path:
    """The identity file of an enforced deployment that has no static Bearer token: one service identity."""

    path.write_text(
        json.dumps({
            "identities": [
                {
                    "credential_id": "admin",
                    "token_digest": hashlib.sha256(token.encode()).hexdigest(),
                    "subject": {"type": "service", "id": "admin"},
                }
            ]
        })
    )
    path.chmod(0o600)
    return path


def _assert_refusal_records_nothing(
    model_free: ServerSettings,
    changed: ServerSettings,
    error: type[BaseException],
    refusal: str,
    *,
    injected: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    """The changed start is refused and records nothing; the configuration that worked starts again."""
    injected = injected or {}
    database = model_free.database
    assert isinstance(database, SQLiteConfig)
    with TestClient(create_server_app(settings=model_free, **injected)) as first:
        assert first.get("/health/ready", headers=headers).status_code == 200
    before = (_declaration(database), _journal_files(database))

    with pytest.raises(error, match=refusal), TestClient(create_server_app(settings=changed, **injected)):
        pass

    assert (_declaration(database), _journal_files(database)) == before
    with TestClient(create_server_app(settings=model_free, **injected)) as again:
        assert again.get("/health/ready", headers=headers).status_code == 200


@contextmanager
def _switch_interrupted_after_backup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stop the next switch once its recovery point exists, the way a terminated process would."""
    original = SQLiteBackupProvider.create_backup

    def interrupt(provider, context):
        original(provider, context)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteBackupProvider, "create_backup", interrupt)
        yield


@contextmanager
def _switch_interrupted_during_backup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the next switch after its copy and before the manifest that completes it, as a full disk would."""

    def interrupt(path):
        raise sqlite3.OperationalError("database or disk is full")  # noqa: TRY003 - the error SQLite reports

    with monkeypatch.context() as patch:
        patch.setattr(backup, "_fsync_file", interrupt)
        yield


@contextmanager
def _switch_interrupted_before_evidence(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stop the next switch after its transaction committed, before its evidence records that."""
    original = _Journal.write

    def interrupt(journal, evidence):
        if evidence.state == "complete":
            raise KeyboardInterrupt
        return original(journal, evidence)

    with monkeypatch.context() as patch:
        patch.setattr(_Journal, "write", interrupt)
        yield


def _store_a_vector(settings: ServerSettings, text: str) -> str:
    """Remember one fact through the Server, and return the Scope it belongs to."""
    with TestClient(
        create_server_app(
            settings=settings, embedding_model=ControlledEmbedding(configured_embedding_profile(settings))
        )
    ) as client:
        created = client.post(
            "/v1/scopes", json={"title": "vectors", "summary": "vectors", "idempotency_key": "vectors"}
        )
        scope = created.json()["scope_id"]
        assert (
            client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text}).status_code
            == 200
        )
    return scope


def _matched(database: SQLiteConfig, scope: str) -> list[tuple[str]]:
    """The text of the stored vector, found again by a nearest-neighbour search."""
    with closing(connect(_file(database))) as connection:
        return connection.execute(
            "SELECT text FROM pc_atomic_memory_current_vec "
            "WHERE embedding MATCH ? AND scope_id=? ORDER BY distance LIMIT 1",
            (struct.pack("<3f", 1.0, 0.0, 0.0), scope),
        ).fetchall()


def test_a_first_generation_model_is_adopted_by_the_next_start(tmp_path):
    database = _storage(tmp_path)
    # The basic-memory start records a Processing declaration without capabilities, on managed storage.
    prepare_server_storage(ServerSettings(database=database))
    with closing(sqlite3.connect(_file(database))) as connection, connection:
        connection.execute(
            "INSERT INTO pc_artifact_processing_leases "
            "(supervisor_group,holder_id,supervisor_generation,lease_expires_at) VALUES ('global','old-worker',7,NULL)"
        )

    prepare_server_storage(ServerSettings(database=database, inference=GENERATION))

    migration_id, capabilities = _declaration(database)
    assert migration_id.startswith("startup-") and {"experience", "memory", "profile"} <= set(capabilities)
    # The registered switch ran as it does for an operator: it fences the Lease an earlier process left behind,
    # and records its evidence and its recovery point.
    assert _lease(database) == ("migration-" + hashlib.sha256(migration_id.encode()).hexdigest()[:24], 8)
    journal, evidence = _journal(database)
    assert (evidence["state"], evidence["backup_state"]) == ("complete", "completed")
    # The next start finds the declaration already adopted and records nothing new.
    prepare_server_storage(ServerSettings(database=database, inference=GENERATION))
    assert _declaration(database) == (migration_id, capabilities)
    assert json.loads(journal.read_text()) == evidence


def test_the_server_starts_with_the_generation_model_added_to_a_model_free_deployment(tmp_path):
    database = _storage(tmp_path)
    model_free = ServerSettings(database=database, mcp=McpConfig(enabled=False))
    # The report behind this case: a deployment that started without models, then configured Generation.
    with TestClient(create_server_app(settings=model_free)) as first:
        created = first.post("/v1/scopes", json={"title": "Kept", "summary": "Kept", "idempotency_key": "kept"})
        assert created.status_code == 201, created.text
        scope = created.json()["scope_id"]

    configured = ServerSettings(database=database, inference=GENERATION, mcp=McpConfig(enabled=False))
    with TestClient(create_server_app(settings=configured)) as second:
        kept = second.get(f"/v1/scopes/{scope}")

    assert kept.status_code == 200 and kept.json()["title"] == "Kept"
    assert _declaration(database)[0].startswith("startup-")


def test_a_generation_model_the_runtime_cannot_open_is_not_adopted(tmp_path):
    database = _storage(tmp_path)
    model_free = ServerSettings(database=database, mcp=McpConfig(enabled=False))
    with TestClient(create_server_app(settings=model_free)) as first:
        assert first.get("/health/ready").status_code == 200
        created = first.post("/v1/scopes", json={"title": "Kept", "summary": "Kept", "idempotency_key": "kept"})
        assert created.status_code == 201, created.text
        scope = created.json()["scope_id"]

    # Settings accept any provider prefix. The runtime is what rejects an unknown one, and a start that had
    # adopted the model first would leave the model-free configuration a narrowing.
    unsupported = ServerSettings(
        database=database,
        inference=InferenceConfig(generation_model="nosuchprovider:test-model"),
        mcp=McpConfig(enabled=False),
    )
    with (
        pytest.raises(ValueError, match="Unknown provider: nosuchprovider"),
        TestClient(create_server_app(settings=unsupported)),
    ):
        pass
    assert _declaration(database) == ("fresh", [])
    assert list(_file(database).parent.glob("*.pc-migration-state/processing_configuration")) == []

    # The health check of the configuration that worked answers again, without any maintenance in between.
    with TestClient(create_server_app(settings=model_free)) as again:
        ready = again.get("/health/ready")
        kept = again.get(f"/v1/scopes/{scope}")

    assert ready.status_code == 200 and kept.status_code == 200 and kept.json()["title"] == "Kept"


@pytest.mark.parametrize(
    ("changed", "error", "refusal"),
    [
        pytest.param(
            {"inference": GENERATION, "runtime": RuntimeConfig(artifact_processing_families=("topic_memory",))},
            MigrationError,
            "Families this release does not register",
            id="unknown-family",
        ),
        pytest.param(
            {"runtime": RuntimeConfig(artifact_processing_families=("memory",))},
            BuiltinConfigurationError,
            "Declared background families",
            id="family-without-a-generation-model",
        ),
        pytest.param(
            {
                "inference": InferenceConfig(
                    generation_model=GENERATION.generation_model,
                    generation_base_url=GENERATION.generation_base_url,
                    generation_model_settings={"extra_body": {"unsupported": True}},
                ),
                "runtime": RuntimeConfig(topic_memory_schedule_seconds=300),
            },
            BuiltinConfigurationError,
            "Topic Memory workers require supported providers",
            id="topic-memory-schedule-with-unsupported-model-settings",
        ),
        pytest.param(
            {
                "inference": GENERATION,
                "runtime": RuntimeConfig(artifact_processing_families=("memory",), experience_schedule_seconds=900),
            },
            BuiltinConfigurationError,
            "scheduled Experience incubation",
            id="experience-schedule-without-the-family",
        ),
    ],
)
def test_a_processing_configuration_the_runtime_refuses_is_not_adopted(tmp_path, changed, error, refusal):
    model_free = ServerSettings(database=_storage(tmp_path), mcp=McpConfig(enabled=False))
    widened = ServerSettings(database=model_free.database, mcp=McpConfig(enabled=False), **changed)

    # The runtime refuses each of these when it opens. A start that recorded the declaration first would leave the
    # configuration that worked a narrowing, which only the offline switch can run.
    _assert_refusal_records_nothing(model_free, widened, error, refusal)


def test_the_switch_refuses_an_unknown_family_before_it_has_a_journal(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    mistyped = _environment(tmp_path / "mistyped.env", database, **_generation(GENERATION))
    mistyped.write_text(
        mistyped.read_text() + "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES='[\"topic_memory\"]'\n"
    )

    # The runtime registers no such Family. A switch that went ahead would fail its own validation after writing
    # its journal, and every later start, with the settings that worked too, would then need a recovery.
    for arguments in (
        ("--action", "plan", "--migration-id", "add-topic-memory", "--backup", "auto"),
        (
            "--action",
            "apply",
            "--migration-id",
            "add-topic-memory",
            "--plan-id",
            "unreviewed",
            "--backup",
            "auto",
            "--maintenance-confirmed",
            "--yes",
        ),
        ("--action", "verify", "--migration-id", "add-topic-memory"),
    ):
        result = CliRunner().invoke(create_cli([app]), [*COMMAND, "--env-file", str(mistyped), *arguments])
        assert result.exit_code == 1, result.output
        refused = json.loads(result.output)
        assert refused["error"] == "unsupported_upgrade_configuration"
        assert "topic_memory" in refused["message"] and "topic-memory" in refused["message"]
    assert _journal_files(database) == {}
    prepare_server_storage(ServerSettings(database=database))

    # Inspecting does not promise a start that would be refused.
    result = CliRunner().invoke(create_cli([app]), ["server", "db-migrate", "status", "--env-file", str(mistyped)])
    assert result.exit_code == 1, result.output
    assert "next server start" not in json.loads(result.output)["message"]

    # With the Family spelled as it is registered, the same switch runs.
    corrected = _environment(tmp_path / "corrected.env", database, **_generation(GENERATION))
    corrected.write_text(
        corrected.read_text() + "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES='[\"topic-memory\"]'\n"
    )
    _switch_offline(corrected, "add-topic-memory")
    assert _declaration(database) == ("add-topic-memory", ["topic-memory"])


def test_config_validate_refuses_what_a_start_would_refuse(tmp_path):
    database = _storage(tmp_path)
    valid = _environment(tmp_path / "valid.env", database, **_generation(GENERATION))
    for name, family in (("memory-without-model", "memory"), ("mistyped-family", "topic_memory")):
        path = _environment(tmp_path / f"{name}.env", database)
        path.write_text(
            path.read_text() + f"POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES='[\"{family}\"]'\n"
        )

        # Settings accept any Family name, so the runtime is what refuses it; a Server start refuses it too.
        result = CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(path)])
        assert result.exit_code != 0, result.output
        assert "built-in runtime cannot be configured" in result.output

    # Scheduled processing needs a background identity. Settings accept enforced mode without one, and a Server
    # start with a Generation model refuses it. A model-free one schedules nothing and needs none.
    enforced = (
        "POWERCONTEXT_SERVER_ACCESS_MODE=enforced\n"
        f"POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE={_identities(tmp_path / 'identities.json', 'config-validate')}\n"
    )
    without_principal = _environment(tmp_path / "without-a-principal.env", database, **_generation(GENERATION))
    without_principal.write_text(without_principal.read_text() + enforced)
    result = CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(without_principal)])
    assert result.exit_code != 0, result.output
    assert "ACCESS_BACKGROUND_PRINCIPAL_ID" in result.output
    model_free = _environment(tmp_path / "model-free.env", database)
    model_free.write_text(model_free.read_text() + enforced)

    for path in (model_free, valid):
        assert CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(path)]).exit_code == 0


def _oceanbase(path: Path, role: str, *lines: str) -> Path:
    """The configuration of one process of an OceanBase deployment, which is the only one that splits its roles."""

    path.write_text(
        "POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase\n"
        "POWERCONTEXT_SERVER_DATABASE_URL=mysql+aoceanbase://root@localhost:2881/test?charset=utf8mb4\n"
        f"POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_ROLE={role}\n" + "".join(f"{line}\n" for line in lines),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("role", ["api", "background"])
def test_config_validate_accepts_the_roles_of_an_oceanbase_deployment(tmp_path, role):
    # The Worker identity of a start was composed with the default SQLite database, whose role rule refuses
    # both of these before any Worker could be disabled. The same check runs in a Server start.
    for name, lines in (("model-free", ()), ("generation", _inference_lines(**_generation(GENERATION)))):
        path = _oceanbase(tmp_path / f"{role}-{name}.env", role, *lines)

        result = CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(path)])

        assert result.exit_code == 0, result.output


def test_an_oceanbase_api_role_needs_no_background_identity_and_the_background_role_does(tmp_path):
    enforced = (
        "POWERCONTEXT_SERVER_ACCESS_MODE=enforced",
        f"POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE={_identities(tmp_path / 'identities.json', 'split-roles')}",
    )
    generation = _inference_lines(**_generation(GENERATION))
    # The api process schedules nothing, so it needs no Worker identity. The background process declares the
    # Families of the Generation model, and refuses these settings until it has one.
    api = _oceanbase(tmp_path / "api.env", "api", *enforced, *generation)
    background = _oceanbase(tmp_path / "background.env", "background", *enforced, *generation)

    assert CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(api)]).exit_code == 0
    result = CliRunner().invoke(create_cli(), ["config", "validate", "--env-file", str(background)])
    assert result.exit_code != 0 and "ACCESS_BACKGROUND_PRINCIPAL_ID" in result.output


def test_a_missing_background_identity_is_refused_before_a_widening_is_adopted(tmp_path):
    database = _storage(tmp_path)
    token = "start-without-a-background-principal"  # noqa: S105 - test credential.
    model_free = ServerSettings(
        database=database,
        mcp=McpConfig(enabled=False),
        access=AccessControlConfig(mode="enforced"),
        auth=BearerAuthConfig(
            identities_file=_identities(tmp_path / "identities.json", token), administrators=("service:admin",)
        ),
    )

    # Scheduled processing needs a background identity. A model-free Server schedules none and starts; the first
    # Generation model declares seven capabilities, and only their Worker identity refused this configuration.
    _assert_refusal_records_nothing(
        model_free,
        model_free.model_copy(update={"inference": GENERATION}),
        ValueError,
        "ACCESS_BACKGROUND_PRINCIPAL_ID",
        headers={"Authorization": f"Bearer {token}"},
    )


def test_an_injected_generator_is_checked_before_a_widening_is_adopted(tmp_path):
    class PassiveGenerator:
        """The Profile generator an application supplies; no scheduled generation runs during these starts."""

        async def generate(self, value):
            pytest.fail("no Profile generation runs during a start")

    model_free = ServerSettings(database=_storage(tmp_path), mcp=McpConfig(enabled=False))

    # A Family with an injected generator runs in-process and gets no spawned Worker, so the runtime refuses to
    # declare it. The first Generation model would declare memory, experience and profile that way.
    _assert_refusal_records_nothing(
        model_free,
        model_free.model_copy(update={"inference": GENERATION}),
        BuiltinConfigurationError,
        "child-reconstructible",
        injected={"profile_generator": PassiveGenerator()},
    )


def test_an_injected_access_service_is_checked_before_a_widening_is_adopted(tmp_path):
    async def scenario():
        database = _storage(tmp_path)
        model_free = ServerSettings(
            database=database,
            mcp=McpConfig(enabled=False),
            auth=BearerAuthConfig(token=SecretStr("injected-access-token")),
            access=AccessControlConfig(mode="enforced", background_principal_id="worker"),
        )
        prepare_server_storage(model_free)
        async with SQLiteProfile.open(database, tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            injected: dict[str, Any] = {
                "access_control": AccessControlService(
                    BuiltinAuthorizationProvider(repository), relationships=repository, audit=repository
                )
            }

            async def start(settings: ServerSettings) -> int:
                app = create_server_app(settings=settings, **injected)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
                ):
                    response = await client.get(
                        "/health/ready", headers={"Authorization": "Bearer injected-access-token"}
                    )
                return response.status_code

            # Workers reconstruct their identity from the Server's own Access storage. An application's Access
            # service cannot give them one, so a start that declares capabilities refuses it.
            assert await start(model_free) == 200
            before = (_declaration(database), _journal_files(database))
            with pytest.raises(BuiltinConfigurationError, match="reconstructible Authorization Provider"):
                await start(model_free.model_copy(update={"inference": GENERATION}))
            assert (_declaration(database), _journal_files(database)) == before
            assert await start(model_free) == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("resource", ["skill_generator", "experience_generator", "handoff_pipeline"])
def test_an_injected_provider_under_enforcing_protection_is_refused_before_a_widening_is_adopted(tmp_path, resource):
    class Injected:
        """A generator or pipeline an application supplies; no generation runs during these starts."""

        async def generate(self, *arguments):
            pytest.fail("no generation runs during a start")

    model_free = ServerSettings(database=_storage(tmp_path), mcp=McpConfig(enabled=False))

    # Enforcing inference protection must see every model call, so the runtime refuses what an application injects.
    # Only the open refused it, after the start had recorded the first Generation model.
    _assert_refusal_records_nothing(
        model_free,
        ServerSettings(
            database=model_free.database,
            mcp=McpConfig(enabled=False),
            inference=GENERATION.model_copy(update={"protection": InferenceProtectionConfig(mode="enforcing")}),
        ),
        BuiltinConfigurationError,
        "enforcing inference protection requires owned provider transports",
        injected={resource: Injected()},
    )


def test_a_queue_without_its_extra_is_refused_before_a_widening_is_adopted(tmp_path, monkeypatch):
    # As in an installation without powercontext[redis].
    for name in ["redis", *(name for name in sys.modules if name.startswith("redis."))]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "powercontext.builtin.runtime.processing_redis_queue", raising=False)
    model_free = ServerSettings(database=_storage(tmp_path), mcp=McpConfig(enabled=False))

    # The queue opens when scheduled processing starts, so a model-free Server never learns that the extra is
    # missing. Together with the first Generation model, that setting was recorded before the open refused it.
    _assert_refusal_records_nothing(
        model_free,
        ServerSettings(
            database=model_free.database,
            mcp=McpConfig(enabled=False),
            inference=GENERATION,
            runtime=RuntimeConfig(
                artifact_processing_queue="redis", artifact_processing_queue_redis_url=SecretStr("redis://queue.test")
            ),
        ),
        BuiltinConfigurationError,
        r"powercontext\[redis\]",
    )


@pytest.mark.parametrize(
    ("url", "refusal"),
    [
        pytest.param("http://queue.test", "Redis URL must specify one of the following schemes", id="scheme"),
        pytest.param("redis://queue.test:port", "Port could not be cast to integer value", id="port"),
    ],
)
def test_a_queue_with_a_refused_url_is_refused_before_a_widening_is_adopted(tmp_path, url, refusal):
    model_free = ServerSettings(database=_storage(tmp_path), mcp=McpConfig(enabled=False))

    # A Redis queue parses its URL when a Supervisor opens it, which is when scheduled processing starts. Together
    # with the first Generation model, the URL was recorded before the open refused it. The check reads the runtime
    # configuration alone, so it holds for embedded seekDB in the same way.
    _assert_refusal_records_nothing(
        model_free,
        ServerSettings(
            database=model_free.database,
            mcp=McpConfig(enabled=False),
            inference=GENERATION,
            runtime=RuntimeConfig(
                artifact_processing_queue="redis", artifact_processing_queue_redis_url=SecretStr(url)
            ),
        ),
        ValueError,
        refusal,
    )


def test_inspecting_a_widening_names_the_start_that_records_it(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    widened = _environment(tmp_path / "widened.env", database, **_generation(GENERATION))

    # The database does not store the declaration yet, so inspecting refuses it and says what records it.
    for action in ("status", "plan", "verify"):
        result = CliRunner().invoke(create_cli([app]), ["server", "db-migrate", action, "--env-file", str(widened)])
        assert result.exit_code == 1, result.output
        refused = json.loads(result.output)
        assert (refused["state"], refused["error"]) == ("blocked", "incompatible_processing_configuration")
        assert refused["message"].endswith("The next server start records a change that only adds capabilities.")
    assert _declaration(database) == ("fresh", [])

    # A change that withdraws a capability is an operator's, and its refusal names no start.
    prepare_server_storage(ServerSettings(database=database, inference=GENERATION))
    narrowed = _environment(tmp_path / "narrowed.env", database)
    result = CliRunner().invoke(create_cli([app]), ["server", "db-migrate", "status", "--env-file", str(narrowed)])
    assert result.exit_code == 1, result.output
    assert "next server start" not in json.loads(result.output)["message"]


def test_inspecting_names_no_start_that_refuses_the_configuration(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    without_model = _environment(tmp_path / "without-a-model.env", database)
    without_model.write_text(
        without_model.read_text() + "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES='[\"memory\"]'\n"
    )
    without_principal = _environment(tmp_path / "without-a-principal.env", database, **_generation(GENERATION))
    without_principal.write_text(
        without_principal.read_text()
        + "POWERCONTEXT_SERVER_ACCESS_MODE=enforced\n"
        + f"POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE={_identities(tmp_path / 'identities.json', 'db-migrate')}\n"
    )

    # Both only add capabilities, and a start refuses both before it records one. Inspecting does not promise it,
    # and says why.
    for environment, refusal in (
        (without_model, "Declared background families"),
        (without_principal, "ACCESS_BACKGROUND_PRINCIPAL_ID"),
    ):
        for action in ("status", "plan", "verify"):
            result = CliRunner().invoke(
                create_cli([app]), ["server", "db-migrate", action, "--env-file", str(environment)]
            )
            assert result.exit_code == 1, result.output
            refused = json.loads(result.output)
            assert (refused["state"], refused["error"]) == ("blocked", "incompatible_processing_configuration")
            assert "The next server start records" not in refused["message"]
            named, _, reason = refused["message"].partition("A server start with these settings is refused: ")
            assert named and refusal in reason
    assert _declaration(database) == ("fresh", [])


def test_enabling_dream_is_adopted_like_a_first_generation_model(tmp_path):
    database = _storage(tmp_path)
    without_dream = ServerSettings(database=database, inference=GENERATION, runtime=RuntimeConfig(dream_enabled=False))
    prepare_server_storage(without_dream)
    assert "skill" not in _declaration(database)[1]

    prepare_server_storage(ServerSettings(database=database, inference=GENERATION))

    migration_id, capabilities = _declaration(database)
    assert migration_id.startswith("startup-") and {"handoff", "prompt", "skill"} <= set(capabilities)


def test_an_interrupted_adoption_resumes_under_the_same_migration_id(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    configured = ServerSettings(database=database, inference=GENERATION)
    with _switch_interrupted_after_backup(monkeypatch), pytest.raises(KeyboardInterrupt):
        prepare_server_storage(configured)
    # Nothing reached the declaration. The switch is recorded as unfinished, under an ID the next start regenerates.
    assert _declaration(database) == ("fresh", [])
    _, interrupted = _journal(database)
    assert interrupted["state"] != "complete"

    prepare_server_storage(configured)

    assert _declaration(database)[0].startswith("startup-")
    resumed = _journal(database)[1]
    assert (resumed["state"], resumed["maintenance_window_id"]) == ("complete", interrupted["maintenance_window_id"])


def test_an_adoption_whose_recovery_point_failed_leaves_the_previous_configuration_startable(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    model_free = ServerSettings(database=database, mcp=McpConfig(enabled=False))
    prepare_server_storage(model_free)
    configured = ServerSettings(database=database, inference=GENERATION)

    # The disk fills after the copy and before the manifest that completes the recovery point.
    with _switch_interrupted_during_backup(monkeypatch), pytest.raises(MigrationError, match="recovery point"):
        prepare_server_storage(configured)
    assert _declaration(database) == ("fresh", [])
    # Nothing reached the write transaction, so the start cleared what it left: no journal waits for a
    # configuration that was interrupted, and the copy is not left behind as a recovery point it never became.
    assert _journal_files(database) == {}
    assert _recovery_points(database) == {}

    # The configuration that worked needs no recovery...
    prepare_server_storage(model_free)
    # ...and the change is adopted once the disk has room again.
    prepare_server_storage(configured)

    assert _declaration(database)[0].startswith("startup-")
    evidence = _journal(database)[1]
    assert (evidence["state"], evidence["backup_state"]) == ("complete", "completed")
    assert _recovery_point_state(database, evidence) == "completed"


def test_an_adoption_resumes_from_a_recovery_point_copy_that_never_completed(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    configured = ServerSettings(database=database, inference=GENERATION)
    # A process that is killed during the copy clears nothing: its journal stays, with the file of the copy.
    with (
        monkeypatch.context() as killed,
        _switch_interrupted_during_backup(monkeypatch),
        pytest.raises(MigrationError, match="recovery point"),
    ):
        killed.setattr(ManagedMaintenanceRunner, "abandon_uncommitted", lambda self: False)
        prepare_server_storage(configured)
    _, interrupted = _journal(database)
    assert interrupted["state"] == "preparing"
    ((copy, _),) = _recovery_points(database).items()
    assert copy.suffix == ".sqlite3"

    # The next start with that configuration finishes the switch; the copy is made again.
    prepare_server_storage(configured)

    assert _declaration(database)[0].startswith("startup-")
    evidence = _journal(database)[1]
    assert (evidence["state"], evidence["maintenance_window_id"]) == (
        "complete",
        interrupted["maintenance_window_id"],
    )
    assert _recovery_point_state(database, evidence) == "completed"


def test_an_offline_switch_interrupted_during_its_recovery_point_is_left_to_its_operator(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    model_free = ServerSettings(database=database)
    prepare_server_storage(model_free)
    configured = ServerSettings(database=database, inference=GENERATION)
    operator = deployment_runner(configured, bundle="processing", migration_id="operator-switch")
    plan = operator.plan()
    with _switch_interrupted_during_backup(monkeypatch), pytest.raises(MigrationError, match="recovery point"):
        operator.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)

    # No start interrupted it, so no start clears it: the widening and the configuration that worked both wait.
    for settings in (configured, model_free):
        with pytest.raises(MigrationError, match="recovery_required"):
            prepare_server_storage(settings)
    assert _declaration(database) == ("fresh", [])

    # The operator's retry makes the copy again and completes the switch, under the operator's own ID.
    resumed = operator.plan()
    assert operator.apply(plan_id=resumed.plan_id, accepted=True, maintenance_confirmed=True).state == "ready"
    prepare_server_storage(configured)
    assert _declaration(database)[0] == "operator-switch"


def test_an_adoption_interrupted_after_its_commit_is_finished_by_the_next_start(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    configured = ServerSettings(database=database, inference=GENERATION)
    with _switch_interrupted_before_evidence(monkeypatch), pytest.raises(KeyboardInterrupt):
        prepare_server_storage(configured)
    # The declaration already changed. Only the evidence of the switch still says it is unfinished.
    adopted = _declaration(database)
    assert adopted[0].startswith("startup-")
    _, interrupted = _journal(database)
    assert interrupted["state"] != "complete"

    # A configuration other than the one that was adopted does not take the unfinished switch over.
    with pytest.raises(MigrationError, match="recovery_required"):
        prepare_server_storage(ServerSettings(database=database))

    prepare_server_storage(configured)

    assert _declaration(database) == adopted
    finished = _journal(database)[1]
    assert (finished["state"], finished["maintenance_window_id"]) == ("complete", interrupted["maintenance_window_id"])


def test_an_unfinished_offline_switch_is_left_to_its_operator(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    configured = ServerSettings(database=database, inference=GENERATION)
    operator = deployment_runner(configured, bundle="processing", migration_id="operator-switch")
    plan = operator.plan()
    with _switch_interrupted_after_backup(monkeypatch), pytest.raises(KeyboardInterrupt):
        operator.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)

    # The same widening waits for the operator's own ID. Startup does not take the switch over.
    with pytest.raises(MigrationError, match="recovery_required"):
        prepare_server_storage(configured)
    assert _declaration(database) == ("fresh", [])
    resumed = operator.plan()
    assert operator.apply(plan_id=resumed.plan_id, accepted=True, maintenance_confirmed=True).state == "ready"
    prepare_server_storage(configured)
    assert _declaration(database)[0] == "operator-switch"


def test_narrowing_keeps_the_offline_switch(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))
    prepare_server_storage(ServerSettings(database=database, inference=GENERATION))
    adopted = _declaration(database)

    # Removing the model withdraws a capability, so startup leaves the declaration to an operator.
    with pytest.raises(MigrationError, match="incompatible_processing_configuration") as refused:
        prepare_server_storage(ServerSettings(database=database))
    assert "differs from the migrated declaration." in str(refused.value)
    assert _declaration(database) == adopted

    _switch_offline(_environment(tmp_path / "narrow.env", database), "narrow-1")

    prepare_server_storage(ServerSettings(database=database))
    assert _declaration(database) == ("narrow-1", [])


def test_a_vector_deployment_adopts_at_startup_narrows_offline_and_keeps_its_vectors(tmp_path, monkeypatch):
    database = _storage(tmp_path)
    # A start composes the configured Embedding model before it adopts, so the deployment has its provider's key.
    monkeypatch.setenv("OPENAI_API_KEY", "embedding-fixture-credential")
    embedding_only = ServerSettings(database=database, inference=VECTORS, mcp=McpConfig(enabled=False))
    prepare_server_storage(embedding_only)
    remembered = "Vectors stored before the adoption stay searchable."
    scope = _store_a_vector(embedding_only, remembered)

    # A first generation model is a widening on vector storage too.
    prepare_server_storage(
        ServerSettings(database=database, inference=VECTORS.model_copy(update=_generation(GENERATION)))
    )
    assert _declaration(database)[0].startswith("startup-")
    assert _matched(database, scope) == [(remembered,)]
    with pytest.raises(MigrationError, match="incompatible_processing_configuration"):
        prepare_server_storage(embedding_only)

    # The offline switch on vector storage loads the Embedding settings that created the vectors.
    _switch_offline(_environment(tmp_path / "narrow.env", database, **_settings(VECTORS)), "narrow-1")

    prepare_server_storage(embedding_only)
    assert _declaration(database) == ("narrow-1", [])
    assert _matched(database, scope) == [(remembered,)]


def test_the_switch_on_vector_storage_refuses_another_or_missing_profile(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database, inference=VECTORS))
    before = _file(database).read_bytes()
    another_profile = VECTORS.model_copy(update={**_generation(GENERATION), "embedding_dimension": 4})
    # The Embedding settings left out of the switch, then a profile other than the one that stored the vectors.
    for inference in (GENERATION, another_profile):
        environment = _environment(tmp_path / "switch.env", database, **_settings(inference))
        refused = json.loads(
            CliRunner().invoke(create_cli([app]), [*COMMAND, "--env-file", str(environment), "--action", "plan"]).output
        )
        assert refused["error"] == "embedding_profile_mismatch"
        # The refusal names the settings to load, not only that a profile differs.
        assert "load the Embedding settings this database stores" in refused["message"]
    assert _file(database).read_bytes() == before


def test_a_configuration_that_reshapes_ownership_keeps_the_plain_refusal(tmp_path):
    database = _storage(tmp_path)
    prepare_server_storage(ServerSettings(database=database))

    reshaped = ServerSettings(
        database=database,
        runtime=RuntimeConfig(artifact_processing_supervisor_mode="dedicated"),
        inference=GENERATION,
    )
    with pytest.raises(MigrationError, match="incompatible_processing_configuration") as refused:
        prepare_server_storage(reshaped)
    assert "differs from the migrated declaration." in str(refused.value)
    assert _declaration(database) == ("fresh", [])
