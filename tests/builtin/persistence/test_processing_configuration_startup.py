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

"""Adopting generation models on an initialized model-free deployment is one offline switch."""

import json
import os
import re
import shlex
import struct
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from powercontext.builtin.persistence.migrations.deployment import configured_embedding_profile, deployment_runner
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.migrations.sqlite import SQLiteMigrationRunner
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.cli.app import create_cli
from powercontext.server.cli import app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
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
    lines += [
        f"POWERCONTEXT_SERVER_INFERENCE_{name.upper()}={value}"
        for name, value in inference.items()
        if value is not None
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _switch(environment: Path, *arguments: str) -> dict[str, Any]:
    """One step of the switch as an operator runs it: through the CLI, without a terminal, loading the file."""
    result = CliRunner().invoke(create_cli([app]), [*COMMAND, "--env-file", str(environment), *arguments])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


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


def _follow(environment: Path, refused: MigrationError) -> None:
    """An operator follows what the message quotes: its fragments are the steps, in order."""
    steps = [shlex.split(fragment) for fragment in re.findall(r"'([^']+)'", str(refused))]
    assert len(steps) == 3 and steps[0][:3] == ["powercontext", "server", "processing-migrate"]
    values = {"<new-id>": "add-generation-1"}
    plan = _switch(environment, *(values.get(argument, argument) for argument in steps[0][3:]))
    values["<plan_id>"] = plan["plan_id"]
    assert _switch(environment, *(values.get(argument, argument) for argument in steps[1]))["state"] == "ready"
    assert _switch(environment, *(values.get(argument, argument) for argument in steps[2]))["state"] == "ready"


def test_waiter_cannot_reuse_another_servers_processing_configuration(tmp_path):
    database = _storage(tmp_path)
    waiter = deployment_runner(ServerSettings(database=database, inference=GENERATION), startup=True)
    assert isinstance(waiter, SQLiteMigrationRunner)
    assert waiter.plan(admission_only=True).state == "uninitialized"
    prepare_server_storage(ServerSettings(database=database))
    with pytest.raises(MigrationError, match="incompatible_processing_configuration"):
        waiter.upgrade_at_startup()
    assert waiter.inspected_target is None


def test_a_first_generation_model_names_a_switch_the_managed_cli_completes(tmp_path):
    database = _storage(tmp_path)
    # The basic-memory start records a Processing declaration without capabilities, on managed storage.
    prepare_server_storage(ServerSettings(database=database))

    configured = ServerSettings(database=database, inference=GENERATION)
    with pytest.raises(MigrationError, match="incompatible_processing_configuration") as refused:
        prepare_server_storage(configured)
    _follow(_environment(tmp_path / "gen.env", database, **_settings(GENERATION)), refused.value)
    # The same data directory then starts with the models.
    prepare_server_storage(configured)


def test_a_deployment_that_stores_vectors_completes_the_switch_and_keeps_its_vectors(tmp_path):
    database = _storage(tmp_path)
    embedding_only = ServerSettings(database=database, inference=VECTORS, mcp=McpConfig(enabled=False))
    prepare_server_storage(embedding_only)
    remembered = "Vectors stored before the switch stay searchable."
    with TestClient(
        create_server_app(
            settings=embedding_only, embedding_model=ControlledEmbedding(configured_embedding_profile(embedding_only))
        )
    ) as client:
        created = client.post(
            "/v1/scopes", json={"title": "vectors", "summary": "vectors", "idempotency_key": "vectors"}
        )
        scope = created.json()["scope_id"]
        assert (
            client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": remembered}).status_code
            == 200
        )

    widened = VECTORS.model_copy(update=_generation(GENERATION))
    with pytest.raises(MigrationError, match="incompatible_processing_configuration") as refused:
        prepare_server_storage(ServerSettings(database=database, inference=widened))
    # Vector storage takes the same switch. Its steps load the Embedding settings that created the vectors too.
    _follow(_environment(tmp_path / "gen.env", database, **_settings(widened)), refused.value)

    configured = ServerSettings(database=database, inference=widened)
    # The same data directory then starts with the models, and its stored vector is still matched.
    prepare_server_storage(configured)
    with closing(connect(_file(database))) as connection:
        assert connection.execute(
            "SELECT text FROM pc_atomic_memory_current WHERE scope_id=?", (scope,)
        ).fetchall() == [(remembered,)]
        assert connection.execute(
            "SELECT text FROM pc_atomic_memory_current_vec "
            "WHERE embedding MATCH ? AND scope_id=? ORDER BY distance LIMIT 1",
            (struct.pack("<3f", 1.0, 0.0, 0.0), scope),
        ).fetchall() == [(remembered,)]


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
    assert "processing-migrate" not in str(refused.value)
    assert "differs from the migrated declaration." in str(refused.value)
