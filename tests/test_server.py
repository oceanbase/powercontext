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

import asyncio
import gc
import logging
import os
import re
import shlex
import sqlite3
import sys
import weakref
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import httpx
import httpx2
import pymysql
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.providers.openai import OpenAIProvider
from sqlalchemy.exc import OperationalError

from powercontext.builtin.artifacts.experience import ExperienceCandidateInput
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.authz import AccessControlService
from powercontext.builtin.inference import EmbeddingResult, InferenceConfigurationError, InferenceUsage
from powercontext.builtin.inference.errors import InvalidInferenceOutputError
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyMode
from powercontext.builtin.inference.pydantic_ai import PydanticAIConfigurationError
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    attach_diagnostics,
)
from powercontext.builtin.runtime import (
    BuiltinConfigurationError,
    InferenceConfig,
    MemoryExtractionProfile,
    RuntimeConfig,
)
from powercontext.http import (
    Capabilities,
    ReadinessResponse,
    ReadinessStatus,
)
from powercontext.server.app import create_app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    McpConfig,
    ServerSettings,
)
from powercontext.sources import Source

_ACCESS_FAMILIES = "atomic-memory:enabled,experience:enabled,handoff:enabled,memory:enabled,profile:enabled,prompt:enabled,skill:enabled"


def _access_readiness_checks(
    *,
    mode: str = "disabled",
    provider: str = "disabled",
    authentication: str = "disabled",
) -> dict[str, str]:
    return {
        "access_mode": mode,
        "authentication_provider": authentication,
        "access_provider": provider,
        "access_resource_kinds": "server,scope,artifact",
        "access_artifact_families": _ACCESS_FAMILIES,
    }


class _NoopExperiencePipeline:
    async def incubate(self, _sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        return ()


class _FailingEmbeddingModel:
    profile = EmbeddingProfile(
        profile_id="readiness-test",
        model="test:embedding",
        dimension=3,
        distance="l2",
        normalization="unit",
    )

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def embed(self, _texts: tuple[str, ...], /) -> EmbeddingResult:
        raise self.error


class _SequencedEmbeddingModel:
    profile = _FailingEmbeddingModel.profile

    def __init__(self, outcomes: list[Exception | None], now: list[float]) -> None:
        self._outcomes = outcomes
        self._now = now
        self.requests: list[float] = []

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        self.requests.append(self._now[0])
        await asyncio.sleep(0)
        outcome = self._outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return EmbeddingResult(vectors=tuple((1.0, 0.0, 0.0) for _ in texts))


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_configured_assembly_total_limit_rejects_nonpositive_values(monkeypatch, limit):
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES", limit)
    with pytest.raises(ValidationError, match="context_assembly_max_entries"):
        ServerSettings()


def test_settings_load_server_environment(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_HOST", "127.0.0.2")
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_PORT", "9000")
    monkeypatch.setenv("POWERCONTEXT_SERVER_PUBLIC_URL", " https://powercontext.example.com/base/ ")
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_DATABASE_URL",
        "sqlite+aiosqlite:////var/lib/powercontext/test.db",
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_SCOPE_CACHE_SIZE", "64")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_SOURCE_WINDOW_LIMIT", "25")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES", "16")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_MEMORY_EXTRACTION_PROFILE", "conversation")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_ENABLED", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_MEMORY_RERANK_CANDIDATE_LIMIT", "40")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS", "45")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS", "30")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SOURCE_WINDOW_LIMIT", "7")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MAX_CANDIDATES", "16")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_RRF_THRESHOLD", "65")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_HISTORY_MIN_CANDIDATES", "4")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_MAX_WORKERS", "6")
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_WORKER_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("POWERCONTEXT_SERVER_CURSOR_SIGNING_SECRET", "cursor-secret-with-at-least-thirty-two-bytes")
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL", " test ")
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS",
        '{"extra_body":{"chat_template_kwargs":{"enable_thinking":false}}}',
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_MAX_REQUESTS", "4")
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_CONTEXT_WINDOW_TOKENS", "64000")
    monkeypatch.setenv("POWERCONTEXT_SERVER_MCP_ENABLED", "false")
    monkeypatch.setenv("POWERCONTEXT_SERVER_MCP_PATH", "/context/")
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_EXTERNAL_SKILLS",
        (
            '{"host_id":"workstation-1","targets":['
            '{"target_id":"codex-project","agent_kind":"codex","installation_scope":"project",'
            '"path":"/srv/project/.agents/skills","allow_managed_publish":true,"environment":{'
            '"operating_system":"linux","architecture":"x86_64","commands":{"python":"3.13.2"},'
            '"network_policy":"restricted","writable_roots":["workspace"],'
            '"dependency_install_policy":"denied","environment_names":["CI"]}},'
            '{"target_id":"claude-user","agent_kind":"claude_code","installation_scope":"user",'
            '"path":"/home/example/.claude/skills"}]}'
        ),
    )

    settings = ServerSettings()

    assert settings.http.host == "127.0.0.2"
    assert settings.http.port == 9000
    assert settings.public_url == "https://powercontext.example.com/base"
    assert isinstance(settings.database, SQLiteConfig)
    assert settings.database.url == "sqlite+aiosqlite:////var/lib/powercontext/test.db"
    assert settings.runtime.scope_cache_size == 64
    assert settings.runtime.source_window_limit == 25
    assert settings.runtime.context_assembly_max_entries == 16
    assert settings.runtime.memory_extraction_profile is MemoryExtractionProfile.CONVERSATION
    assert settings.runtime.memory_rerank_enabled is True
    assert settings.runtime.memory_rerank_candidate_limit == 40
    assert settings.runtime.experience_schedule_seconds == 45
    assert settings.runtime.topic_memory_schedule_seconds == 30
    assert settings.runtime.topic_memory_source_window_limit == 7
    assert settings.runtime.topic_memory_history_max_candidates == 16
    assert settings.runtime.topic_memory_history_rrf_threshold == 65
    assert settings.runtime.topic_memory_history_min_candidates == 4
    assert settings.runtime.artifact_processing_max_workers == 6
    assert settings.runtime.artifact_processing_worker_timeout_seconds == 90
    assert settings.cursor_signing_secret == SecretStr("cursor-secret-with-at-least-thirty-two-bytes")
    assert settings.inference.generation_model == "test"
    assert settings.inference.generation_model_settings == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
    }
    assert settings.inference.generation_timeout_seconds == 12.5
    assert settings.inference.generation_max_requests == 4
    assert settings.inference.generation_model_context_window_tokens == 64_000
    assert settings.mcp.enabled is False
    assert settings.mcp.path == "/context"
    assert settings.external_skills.host_id == "workstation-1"
    assert settings.external_skills.targets[0].target_id == "codex-project"
    assert settings.external_skills.targets[0].path.as_posix() == "/srv/project/.agents/skills"
    assert settings.external_skills.targets[0].allow_managed_publish is True
    assert settings.external_skills.targets[0].environment is not None
    assert settings.external_skills.targets[0].environment.commands == {"python": "3.13.2"}
    assert settings.external_skills.targets[0].environment.environment_names == ("CI",)
    assert settings.external_skills.targets[1].agent_kind == "claude_code"
    assert settings.external_skills.targets[1].path.as_posix() == "/home/example/.claude/skills"


def test_server_settings_configure_default_project_skill_targets(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POWERCONTEXT_SERVER_WORKSPACE", raising=False)
    monkeypatch.delenv("POWERCONTEXT_SERVER_EXTERNAL_SKILLS", raising=False)

    settings = ServerSettings()

    assert settings.workspace == tmp_path
    assert settings.external_skills.host_id == "local-workspace"
    assert [target.target_id for target in settings.external_skills.targets] == ["codex-project", "claude-project"]
    assert [target.path for target in settings.external_skills.targets] == [
        tmp_path / ".agents" / "skills",
        tmp_path / ".claude" / "skills",
    ]
    assert all(target.installation_scope == "project" for target in settings.external_skills.targets)
    assert all(target.allow_managed_publish for target in settings.external_skills.targets)


def test_server_reuses_file_backed_cursor_secret_across_restarts(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("powercontext.server.cursor_secret.secrets.token_bytes", lambda size: b"\n" * size)
    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
    settings = ServerSettings(
        database=database,
        auth=BearerAuthConfig(enabled=False),
        mcp=McpConfig(enabled=False),
    )
    first_app = create_server_app(settings=settings)
    with TestClient(first_app) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        content = {"kind": "fact", "text": "Verify cursor reuse after restart"}
        for _ in range(2):
            response = client.post(
                f"/v1/scopes/{scope_id}/artifacts",
                json={"family": "atomic-memory", "content": content},
            )
            assert response.status_code == 201
        first_page = client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory", params={"limit": 1})
        assert first_page.status_code == 200
        cursor = first_page.json()["next_cursor"]
        assert cursor is not None

    second_app = create_server_app(settings=settings)
    with TestClient(second_app) as client:
        second_page = client.get(
            f"/v1/scopes/{scope_id}/artifacts/atomic-memory",
            params={"limit": 1, "cursor": cursor},
        )

    assert second_page.status_code == 200
    assert len(second_page.json()["items"]) == 1


def test_server_info_uses_one_durable_identity_across_restarts(tmp_path) -> None:
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
        auth=BearerAuthConfig(enabled=False),
        mcp=McpConfig(enabled=False),
    )

    with TestClient(create_server_app(settings=settings)) as client:
        first = client.get("/v1/server-info")
    with TestClient(create_server_app(settings=settings)) as client:
        second = client.get("/v1/server-info")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["schema_version"] == {"major": 1, "minor": 0}
    assert first.json()["api_contract_version"] == {"major": 1, "minor": 6}


def test_server_startup_fails_when_identity_initialization_fails(tmp_path, monkeypatch) -> None:
    async def unavailable_identity(_repository):
        raise OSError("identity backend unavailable")  # noqa: TRY003

    monkeypatch.setattr("powercontext.server.identity.ServerIdentityRepository.initialize", unavailable_identity)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            auth=BearerAuthConfig(enabled=False),
            mcp=McpConfig(enabled=False),
        )
    )

    with pytest.raises(OSError, match="identity backend unavailable"), TestClient(app):
        pass


def test_servers_sharing_memory_scopes_share_identity_for_the_database_lifetime(tmp_path) -> None:
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///file:{tmp_path / 'shared'}?mode=memory&cache=shared&uri=true"),
        auth=BearerAuthConfig(enabled=False),
        mcp=McpConfig(enabled=False),
    )

    with TestClient(create_server_app(settings=settings)) as first:
        original_id = first.get("/v1/server-info").json()["server_id"]
        created = first.post(
            "/v1/scopes",
            json={"title": "Shared Scope", "summary": "Shared deployment data", "idempotency_key": "shared-scope"},
        )
        assert created.status_code == 201
        scope_id = created.json()["scope_id"]
        with TestClient(create_server_app(settings=settings)) as second:
            assert second.get(f"/v1/scopes/{scope_id}").json() == created.json()
            assert second.get("/v1/server-info").json()["server_id"] == original_id

        assert first.get("/v1/server-info").json()["server_id"] == original_id
        assert first.get(f"/v1/scopes/{scope_id}").status_code == 200

    with TestClient(create_server_app(settings=settings)) as reopened:
        assert reopened.get(f"/v1/scopes/{scope_id}").status_code == 404
        assert reopened.get("/v1/server-info").json()["server_id"] != original_id


def test_server_settings_use_configured_workspace_for_default_skill_targets(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("POWERCONTEXT_SERVER_EXTERNAL_SKILLS", raising=False)

    settings = ServerSettings()

    assert settings.workspace == tmp_path
    assert [target.path for target in settings.external_skills.targets] == [
        tmp_path / ".agents" / "skills",
        tmp_path / ".claude" / "skills",
    ]


def test_explicit_external_skill_configuration_overrides_default_targets(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_SERVER_EXTERNAL_SKILLS", '{"host_id":null,"targets":[]}')

    settings = ServerSettings()

    assert settings.external_skills.agent_targets == ()


def test_server_settings_reject_missing_workspace(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_WORKSPACE", str(tmp_path / "missing"))

    with pytest.raises(ValidationError, match="workspace"):
        ServerSettings()


@pytest.mark.parametrize(
    "public_url",
    [
        "http://powercontext.example.com",
        "ftp://powercontext.example.com",
        "https://user:secret@powercontext.example.com",
        "https://powercontext.example.com?scope=one",
        "https://powercontext.example.com#fragment",
    ],
)
def test_server_settings_reject_unsafe_public_url(monkeypatch, public_url: str) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_PUBLIC_URL", public_url)

    with pytest.raises(ValidationError, match="public URL"):
        ServerSettings()


@pytest.mark.parametrize("public_url", ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"])
def test_server_settings_allow_loopback_http_public_url(monkeypatch, public_url: str) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_PUBLIC_URL", public_url)

    assert ServerSettings().public_url == public_url


def test_server_settings_allow_explicit_remote_http_public_url(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_PUBLIC_URL", "http://11.162.218.22:8765")

    settings = ServerSettings()

    assert settings.allow_insecure_http is True
    assert settings.public_url == "http://11.162.218.22:8765"


def test_server_settings_insecure_http_switch_does_not_allow_malformed_public_url(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_PUBLIC_URL", "ftp://11.162.218.22:8765")

    with pytest.raises(ValidationError, match="public URL"):
        ServerSettings()


def test_env_example_loads_server_settings(monkeypatch) -> None:
    for name in tuple(os.environ):
        if name.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(name)

    for line in Path(".env.example").read_text(encoding="utf-8").splitlines():
        assignment = line.strip()
        if not assignment or assignment.startswith("#"):
            continue
        parsed = shlex.split(assignment, comments=True, posix=True)
        assert len(parsed) == 1
        name, value = parsed[0].split("=", maxsplit=1)
        monkeypatch.setenv(name, value)

    settings = ServerSettings()

    assert isinstance(settings.database, SQLiteConfig)
    assert settings.runtime.schedule_seconds == 60
    assert settings.runtime.topic_memory_schedule_seconds == 60
    assert settings.runtime.artifact_processing_role == "all"
    assert settings.inference.generation_model == "openai:gpt-4.1-mini"
    assert settings.inference.generation_model_context_window_tokens == 125_000
    assert settings.inference.embedding_dimension == 1536


def test_server_settings_read_both_plugin_host_process_limits(monkeypatch) -> None:
    # The per-plugin map and the total are separate variables, though "_" also nests settings.
    monkeypatch.setenv("POWERCONTEXT_SERVER_PLUGIN_HOST_PROCESSES", '{"knowledge-base": 4}')
    monkeypatch.setenv("POWERCONTEXT_SERVER_PLUGIN_TOTAL_HOST_PROCESSES", "6")

    settings = ServerSettings()

    assert settings.plugin_host_processes == {"knowledge-base": 4}
    assert settings.plugin_total_host_processes == 6


def test_server_settings_select_oceanbase(monkeypatch) -> None:
    url = "mysql+aoceanbase://root:test@127.0.0.1:2881/powercontext?charset=utf8mb4"
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "oceanbase")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_URL", url)

    settings = ServerSettings()

    assert isinstance(settings.database, OceanBaseConfig)
    assert settings.database.url.get_secret_value() == url
    assert (settings.database.pool_size, settings.database.max_overflow) == (32, 0)
    assert settings.database.pool_timeout == 30


def test_server_settings_select_embedded_seekdb(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "powercontext-data"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(data_dir))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")

    settings = ServerSettings()

    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.path == data_dir / "seekdb"
    assert settings.database.database == "powercontext"
    assert (settings.database.pool_size, settings.database.max_overflow) == (32, 0)
    assert settings.database.pool_timeout == 30
    assert not data_dir.exists()


@pytest.mark.parametrize("kind", ["oceanbase", "seekdb"])
def test_server_database_pool_limits(monkeypatch, kind) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", kind)
    if kind == "oceanbase":
        monkeypatch.setenv(
            "POWERCONTEXT_SERVER_DATABASE_URL", "mysql+aoceanbase://root@localhost:2881/db?charset=utf8mb4"
        )
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_POOL_SIZE", "5")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_MAX_OVERFLOW", "10")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_POOL_TIMEOUT", "0.25")
    database = ServerSettings().database
    assert isinstance(database, (OceanBaseConfig, SeekDBConfig))
    assert (database.pool_size, database.max_overflow) == (5, 10)
    assert database.pool_timeout == 0.25


@pytest.mark.parametrize("kind", ["oceanbase", "seekdb"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pool_size", "0"),
        ("max_overflow", "-1"),
        ("pool_timeout", "0"),
        ("pool_timeout", "inf"),
        ("pool_timeout", "nan"),
    ],
)
def test_server_rejects_unbounded_database_pools(monkeypatch, kind, field, value) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", kind)
    if kind == "oceanbase":
        monkeypatch.setenv(
            "POWERCONTEXT_SERVER_DATABASE_URL", "mysql+aoceanbase://root@localhost:2881/db?charset=utf8mb4"
        )
    monkeypatch.setenv(f"POWERCONTEXT_SERVER_DATABASE_{field.upper()}", value)
    with pytest.raises(ValidationError, match=field):
        ServerSettings()


@pytest.mark.parametrize("configured_path", ["", "   "])
def test_server_settings_default_blank_embedded_seekdb_path(configured_path, tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "powercontext-data"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(data_dir))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", configured_path)

    settings = ServerSettings()

    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.path == data_dir / "seekdb"


def test_server_settings_override_embedded_seekdb_path(tmp_path, monkeypatch) -> None:
    database_path = tmp_path / "custom-seekdb"
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(database_path))

    settings = ServerSettings()

    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.path == database_path
    assert settings.database.database == "powercontext"


def test_server_settings_accept_custom_embedded_seekdb_database(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(tmp_path / "seekdb"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_DATABASE", "custom")

    settings = ServerSettings()
    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.database == "custom"
    assert "database" in settings.database.model_fields_set


@pytest.mark.parametrize("source", ["model", "mapping", "environment"])
@pytest.mark.parametrize("name", [None, "powercontext", "test", "team_context"])
def test_server_settings_preserve_seekdb_database_choice(tmp_path, monkeypatch, source, name) -> None:
    values = {"kind": "seekdb", "path": tmp_path / "seekdb"}
    if name is not None:
        values["database"] = name
    original = SeekDBConfig.model_validate(values)
    original_fields = original.model_fields_set.copy()
    if source == "model":
        settings = ServerSettings(database=original)
    elif source == "mapping":
        settings = ServerSettings(database=values)  # ty: ignore[invalid-argument-type] Pydantic accepts nested mappings.
    else:
        for key, value in values.items():
            monkeypatch.setenv(f"POWERCONTEXT_SERVER_DATABASE_{key.upper()}", str(value))
        settings = ServerSettings()

    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.database == (name or "powercontext")
    assert ("database" in settings.database.model_fields_set) is (name is not None)
    assert settings.database.path == original.path
    assert original.model_fields_set == original_fields


@pytest.mark.parametrize("name", [None, "powercontext", "test", "team_context"])
def test_server_settings_merge_seekdb_model_with_environment(tmp_path, monkeypatch, name) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_DATABASE", "environment_context")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(tmp_path / "environment"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_ECHO", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_POOL_PRE_PING", "false")
    original = (
        SeekDBConfig(path=tmp_path / "seekdb")
        if name is None
        else SeekDBConfig(path=tmp_path / "seekdb", database=name)
    )

    settings = ServerSettings(database=original)

    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.database == (name or "environment_context")
    assert "database" in settings.database.model_fields_set
    assert settings.database.path == original.path
    assert settings.database.echo is original.echo
    assert settings.database.pool_pre_ping is original.pool_pre_ping
    assert ("database" in original.model_fields_set) is (name is not None)


def test_supervisor_uses_primary_database_without_scheduler_sidecar(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "powercontext-data"
    monkeypatch.setenv("POWERCONTEXT_HOME", str(data_dir))
    app = create_server_app(
        settings=ServerSettings(
            runtime=RuntimeConfig(experience_schedule_seconds=3_600),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        ),
    )

    with TestClient(app):
        assert (data_dir / "powercontext.db").is_file()
        assert not (data_dir / "scheduler.db").exists()


def test_a_server_without_built_in_processing_names_the_missing_redis_extra_at_startup(tmp_path, monkeypatch) -> None:
    # Only plugins would process here, and a plugin opens the first Supervisor when it is activated.
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "powercontext-data"))
    # As in an installation without powercontext[redis].
    for name in ["redis", *(name for name in sys.modules if name.startswith("redis."))]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "powercontext.builtin.runtime.processing_redis_queue", raising=False)
    app = create_server_app(
        settings=ServerSettings(
            runtime=RuntimeConfig(
                artifact_processing_families=(),
                artifact_processing_queue="redis",
                artifact_processing_queue_redis_url=SecretStr("redis://queue.test"),
            ),
            mcp=McpConfig(enabled=False),
        ),
    )

    with pytest.raises(BuiltinConfigurationError, match=r"powercontext\[redis\]"), TestClient(app):
        pass


def test_server_app_ignores_deprecated_scheduler_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "powercontext-data"))
    sidecar = tmp_path / "scheduler.db"

    with pytest.warns(DeprecationWarning, match="scheduler_path is ignored"):
        app = create_server_app(settings=ServerSettings(mcp=McpConfig(enabled=False)), scheduler_path=sidecar)
    with TestClient(app):
        pass

    assert not sidecar.exists()


def test_settings_load_bearer_authentication_without_exposing_token(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_ACCESS_MODE", "enforced")
    monkeypatch.setenv("POWERCONTEXT_SERVER_AUTH_TOKEN", "server-secret")

    settings = ServerSettings()

    assert settings.access.mode == "enforced"
    assert settings.auth.token is not None
    assert settings.auth.token.get_secret_value() == "server-secret"
    assert "server-secret" not in repr(settings)


def test_legacy_auth_token_cannot_silently_enable_access(monkeypatch) -> None:
    monkeypatch.delenv("POWERCONTEXT_SERVER_ACCESS_MODE", raising=False)
    monkeypatch.delenv("POWERCONTEXT_SERVER_AUTH_ENABLED", raising=False)
    monkeypatch.setenv("POWERCONTEXT_SERVER_AUTH_TOKEN", "orphaned-server-secret")

    with pytest.raises(ValidationError, match="AUTH_TOKEN requires ACCESS_MODE=enforced"):
        ServerSettings()


def test_legacy_static_bearer_environment_maps_to_server_admin(monkeypatch) -> None:
    monkeypatch.delenv("POWERCONTEXT_SERVER_ACCESS_MODE", raising=False)
    monkeypatch.setenv("POWERCONTEXT_SERVER_AUTH_ENABLED", "true")
    monkeypatch.setenv("POWERCONTEXT_SERVER_AUTH_TOKEN", "legacy-server-secret")

    settings = ServerSettings(database=SQLiteConfig(), mcp=McpConfig(enabled=False))

    assert settings.access.mode == "enforced"
    assert "legacy-server-secret" not in repr(settings)

    with TestClient(create_server_app(settings=settings)) as client:
        missing = client.get("/v1/capabilities")
        principal = client.get(
            "/v1/access/me",
            headers={"Authorization": "Bearer legacy-server-secret"},
        )

    assert missing.status_code == 401
    assert principal.status_code == 200
    assert principal.json()["mode"] == "enforced"
    assert principal.json()["principal"]["id"] == "server-token"


def test_enabled_bearer_authentication_requires_a_token() -> None:
    with pytest.raises(ValueError, match="Bearer token is required"):
        BearerAuthConfig(enabled=True)


def test_liveness_adds_a_server_owned_request_id() -> None:
    client = TestClient(create_app())

    response = client.get(
        "/health/live",
        headers={
            "X-PowerContext-Request-ID": "caller-request-id",
            "X-Request-ID": "legacy-request-id",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert re.fullmatch(r"[0-9a-f]{16}", response.headers["X-PowerContext-Request-ID"])
    assert response.headers["X-PowerContext-Request-ID"] != "caller-request-id"
    assert "X-Request-ID" not in response.headers


def test_scalar_reference_embeds_the_canonical_openapi_contract() -> None:
    client = TestClient(create_app())
    response = client.get("/docs")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "PowerContext API Reference" in response.text
    assert '"openapi": "3.0.3"' in response.text
    assert '"/v1/context/prepare"' in response.text
    assert "@scalar/api-reference@1.66.1" in response.text
    assert "proxyUrl" not in response.text
    assert client.get("/scalar").status_code == 404


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_gateway_independence_requires_explicitly_disabled_checks(mode: PrivacyMode) -> None:
    settings = ServerSettings(
        database=SQLiteConfig(),
        mcp=McpConfig(enabled=False),
        inference=InferenceConfig(protection=InferenceProtectionConfig(mode=mode)),
    )
    with TestClient(create_server_app(settings=settings)) as client:
        response = client.get("/v1/capabilities")
        assert response.status_code == 200
        protection = Capabilities.model_validate(response.json()).context_protection
        assert protection is not None
        assert "powercontext.context-check.v1" in protection.check_versions
        assert ("powercontext.gateway-independent.v1" in protection.check_versions) == (mode == "disabled")


def test_server_factory_optionally_requires_bearer_authentication() -> None:
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr("server-secret")),
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        missing = client.get("/v1/capabilities")
        invalid = client.get("/v1/capabilities", headers={"Authorization": "Bearer wrong"})
        accepted = client.get("/v1/capabilities", headers={"Authorization": "Bearer server-secret"})
        protected_server_info = client.get("/v1/server-info")
        accepted_server_info = client.get("/v1/server-info", headers={"Authorization": "Bearer server-secret"})
        protected_metrics = client.get("/metrics")
        accepted_metrics = client.get("/metrics", headers={"Authorization": "Bearer server-secret"})
        liveness = client.get("/health/live")
        scalar_reference = client.get("/docs")

    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert re.fullmatch(r"[0-9a-f]{16}", missing.headers["X-PowerContext-Request-ID"])
    assert missing.json() == {
        "error": {
            "code": "unauthorized",
            "message": "A valid credential is required.",
            "details": None,
        }
    }
    assert invalid.status_code == 401
    assert accepted.status_code == 200
    assert "powercontext.gateway-independent.v1" not in accepted.json()["context_protection"]["check_versions"]
    assert protected_server_info.status_code == 401
    assert accepted_server_info.status_code == 200
    assert protected_metrics.status_code == 401
    assert accepted_metrics.status_code == 200
    assert liveness.status_code == 200
    assert scalar_reference.status_code == 200


def test_enforced_mode_fails_closed_if_the_authorization_provider_disappears(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr("server-secret")),
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        ),
    )
    headers = {"Authorization": "Bearer server-secret"}

    with TestClient(app) as client:
        assert isinstance(app.state.access_control, AccessControlService)
        app.state.access_control = None
        readiness = client.get("/health/ready")
        protected = (
            client.get("/v1/capabilities", headers=headers),
            client.get("/metrics", headers=headers),
        )

    assert readiness.status_code == 503
    assert readiness.json()["checks"]["access_provider"] == "not_ready"
    assert all(response.status_code == 503 for response in protected)
    assert all(response.json()["error"]["code"] == "access_unavailable" for response in protected)


def test_server_factory_maps_static_token_to_bootstrap_principal() -> None:
    app = create_server_app(
        settings=ServerSettings(
            auth=BearerAuthConfig(token=SecretStr("server-secret")),
            access=AccessControlConfig(mode="enforced"),
            database=SQLiteConfig(),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.get("/v1/access/me", headers={"Authorization": "Bearer server-secret"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["principal"] == {
        "type": "service",
        "id": "server-token",
        "description": "PowerContext static bearer",
    }
    assert payload["mode"] == "enforced"
    assert payload["resource_kinds"] == ["server", "scope", "artifact"]
    assert payload["provider_capabilities"] == {
        "safe_resource_filtering": True,
        "multi_requirement_check": True,
        "relationship_management": True,
        "group_subjects": False,
        "multi_principal": False,
        "max_direct_resource_keys": 10000,
    }


def test_readiness_reports_unavailable_bindings() -> None:
    async def probe() -> ReadinessResponse:
        return ReadinessResponse(
            status=ReadinessStatus.NOT_READY,
            checks={"database": "unavailable"},
        )

    response = TestClient(create_app(readiness_probe=probe)).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "unavailable", **_access_readiness_checks(mode="disabled")},
    }
    assert response.headers["X-PowerContext-Request-ID"]


def test_readiness_keeps_degraded_bindings_in_traffic() -> None:
    async def probe() -> ReadinessResponse:
        return ReadinessResponse(
            status=ReadinessStatus.DEGRADED,
            checks={"inference.embedding": "unavailable"},
        )

    response = TestClient(create_app(readiness_probe=probe)).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "checks": {"inference.embedding": "unavailable", **_access_readiness_checks(mode="disabled")},
    }


def test_server_factory_reports_database_failure_as_not_ready(monkeypatch, tmp_path) -> None:
    async def fail_ping(_database: AsyncDatabase) -> None:
        raise OSError("secret database URL")  # noqa: TRY003 - verifies redaction

    monkeypatch.setattr(AsyncDatabase, "ping", fail_ping)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")
        metrics = client.get("/metrics")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {
            "runtime": "ready",
            "database": "unavailable",
            "artifact_processing_supervisor": "disabled",
            **_access_readiness_checks(),
        },
    }
    assert "powercontext_server_runtime_ready 0.0" in metrics.text
    assert "secret database URL" not in response.text


def test_server_factory_reports_database_and_configured_generation_readiness(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            inference=InferenceConfig(generation_model="test", generation_timeout_seconds=12.5),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {
            "runtime": "ready",
            "database": "ready",
            "inference.generation": "ready",
            "artifact_processing_supervisor": "leader",
            "artifact_processing.memory": "leader",
            "artifact_processing.experience": "leader",
            "artifact_processing.profile": "leader",
            "artifact_processing.topic-memory": "leader",
            **_access_readiness_checks(),
        },
    }


def test_generation_readiness_bounds_a_stalled_probe_by_the_configured_deadline(monkeypatch, tmp_path) -> None:
    # A provider can ignore its own timeout. The readiness check must still cancel it.
    cancelled = asyncio.Event()

    async def stalled_probe(_model, /, *, timeout_seconds: float, model_settings=None) -> None:
        assert timeout_seconds == 0.05
        assert model_settings is None
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=1)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr("powercontext.builtin.inference.pydantic_ai.probe_pydantic_ai_model", stalled_probe)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            inference=InferenceConfig(generation_model="test", generation_timeout_seconds=0.05),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["checks"]["inference.generation"] == "timeout"
    assert cancelled.is_set()


def test_server_factory_applies_generation_model_settings_to_readiness(monkeypatch, tmp_path) -> None:
    observed_settings: list[dict[str, object] | None] = []

    async def respond(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        observed_settings.append(None if info.model_settings is None else dict(info.model_settings))
        return ModelResponse(parts=[])

    monkeypatch.setattr("pydantic_ai.models.infer_model", lambda _name, **_kwargs: FunctionModel(respond))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            inference=InferenceConfig(
                generation_model="provider:test-model",
                generation_model_settings={
                    "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
                },
            ),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert observed_settings == [
        {
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
            "max_tokens": 16,
        }
    ]


def test_server_factory_reports_generation_failure_as_degraded(monkeypatch, tmp_path) -> None:
    async def rate_limited(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(429, "test-model", {"secret": "provider response"})

    monkeypatch.setattr("pydantic_ai.models.infer_model", lambda _name, **_kwargs: FunctionModel(rate_limited))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            inference=InferenceConfig(generation_model="provider:test-model"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "checks": {
            "runtime": "ready",
            "database": "ready",
            "inference.generation": "unavailable",
            "artifact_processing_supervisor": "leader",
            "artifact_processing.memory": "leader",
            "artifact_processing.experience": "leader",
            "artifact_processing.profile": "leader",
            **_access_readiness_checks(),
        },
    }
    assert "provider response" not in response.text


def test_server_factory_caches_and_redacts_degraded_embedding_readiness(caplog, tmp_path) -> None:
    embedding = _FailingEmbeddingModel(InferenceConfigurationError("secret provider response"))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=embedding,
    )

    with caplog.at_level(logging.INFO, logger="powercontext.server.factory"), TestClient(app) as client:
        first = client.get("/health/ready")
        second = client.get("/health/ready")
        metrics = client.get("/metrics")

    assert first.status_code == second.status_code == 200
    assert (
        first.json()
        == second.json()
        == {
            "status": "degraded",
            "checks": {
                "runtime": "ready",
                "database": "ready",
                "inference.embedding": "misconfigured",
                "artifact_processing_supervisor": "disabled",
                **_access_readiness_checks(),
            },
        }
    )
    assert "powercontext_server_runtime_ready 1.0" in metrics.text
    assert "secret provider response" not in first.text
    assert "secret provider response" not in caplog.text


def test_server_factory_reports_a_rejected_embedding_request_with_a_redacted_reason(tmp_path) -> None:
    embedding = _FailingEmbeddingModel(PydanticAIConfigurationError("provider-rejected", detail="HTTP 400"))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=embedding,
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "checks": {
            "runtime": "ready",
            "database": "ready",
            "inference.embedding": "misconfigured: provider-rejected (HTTP 400)",
            "artifact_processing_supervisor": "disabled",
            **_access_readiness_checks(),
        },
    }


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (TimeoutError("secret provider timeout"), "timeout"),
        (OSError("https://secret-provider.example/v1"), "unavailable"),
    ],
)
def test_server_factory_reports_transient_embedding_failures_as_degraded(
    error: Exception,
    expected_status: str,
    tmp_path,
) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=_FailingEmbeddingModel(error),
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "checks": {
            "runtime": "ready",
            "database": "ready",
            "inference.embedding": expected_status,
            "artifact_processing_supervisor": "disabled",
            **_access_readiness_checks(),
        },
    }
    assert "secret" not in response.text


def test_server_provider_cache_shares_refreshes_and_retries_transient_failures_sooner(
    monkeypatch,
    tmp_path,
) -> None:
    async def ready_database(_database: AsyncDatabase) -> None:
        pass

    # Provider-cache behavior is independent of the database probe's real-time deadline.
    monkeypatch.setattr(AsyncDatabase, "ping", ready_database)
    now = [0.0]
    monkeypatch.setattr("powercontext.builtin.runtime.readiness.monotonic", lambda: now[0])
    embedding = _SequencedEmbeddingModel(
        [OSError("provider unavailable"), None, None],
        now,
    )
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=embedding,
    )

    async def scenario() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client,
        ):
            now[0] = 29
            cached_transient = await client.get("/health/ready")
            now[0] = 30
            refreshed = await asyncio.gather(*(client.get("/health/ready") for _ in range(5)))
            now[0] = 329
            cached_ready = await client.get("/health/ready")
            now[0] = 330
            refreshed_ready = await client.get("/health/ready")

        assert cached_transient.json()["status"] == "degraded", cached_transient.json()
        assert all(response.json()["status"] == "ready" for response in refreshed), [
            response.json() for response in refreshed
        ]
        assert cached_ready.json()["status"] == "ready", cached_ready.json()
        assert refreshed_ready.json()["status"] == "ready", refreshed_ready.json()

    asyncio.run(scenario())

    assert embedding.requests == [0, 30, 330]


def test_server_factory_reports_missing_embedding_api_prefix_as_degraded(caplog, monkeypatch, tmp_path) -> None:
    now = [0.0]
    monkeypatch.setattr("powercontext.builtin.runtime.readiness.monotonic", lambda: now[0])
    requests: list[httpx2.Request] = []

    def reject(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            404,
            json={
                "error": {
                    "message": "secret provider response",
                    "type": "invalid_request_error",
                }
            },
            request=request,
        )

    provider = OpenAIProvider(
        base_url="https://provider.example",
        api_key="secret-api-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reject)),
    )
    monkeypatch.setattr("pydantic_ai.providers.infer_provider", lambda _name: provider)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            inference=InferenceConfig(
                embedding_model="openai:text-embedding-3-small",
                embedding_profile_id="readiness-test",
                embedding_dimension=3,
            ),
            mcp=McpConfig(enabled=False),
        )
    )

    with caplog.at_level(logging.INFO, logger="powercontext.server.factory"), TestClient(app) as client:
        first = client.get("/health/ready")
        now[0] = 299
        second = client.get("/health/ready")
        now[0] = 300
        third = client.get("/health/ready")

    assert first.status_code == second.status_code == third.status_code == 200
    assert (
        first.json()
        == second.json()
        == third.json()
        == {
            "status": "degraded",
            "checks": {
                "runtime": "ready",
                "database": "ready",
                "inference.embedding": "misconfigured: provider-rejected (HTTP 404)",
                "artifact_processing_supervisor": "disabled",
                **_access_readiness_checks(),
            },
        }
    )
    assert [request.url.path for request in requests] == ["/embeddings", "/embeddings"]
    assert "secret-api-key" not in first.text
    assert "secret provider response" not in first.text
    assert "secret-api-key" not in caplog.text
    assert "secret provider response" not in caplog.text


def test_unhandled_errors_return_the_server_request_id() -> None:
    def fail() -> Capabilities:
        raise RuntimeError("boom")

    client = TestClient(create_app(capability_provider=fail), raise_server_exceptions=False)

    response = client.get("/v1/capabilities")

    assert response.status_code == 500
    assert re.fullmatch(r"[0-9a-f]{16}", response.headers["X-PowerContext-Request-ID"])


def test_prepare_context_keeps_the_four_field_envelope_without_receipt_opt_in(tmp_path) -> None:
    """Every Host validator compares the key set exactly, so an injected response cannot grow a fifth field.

    ``include_receipt`` is opt-in. A keyword-only deployment still reports completed FTS retrieval.
    """

    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        plain = client.post("/v1/context/prepare", json={"scope_id": scope_id, "query": "alpha beta"})
        explained = client.post(
            "/v1/context/prepare",
            json={"scope_id": scope_id, "query": "alpha beta", "include_receipt": True},
        )

    assert plain.status_code == 200
    assert explained.status_code == 200
    assert set(plain.json()) == {"schema", "status", "content", "content_bytes"}
    assert set(explained.json()) == {"schema", "status", "content", "content_bytes", "receipt"}
    assert explained.json()["receipt"]["retrieval"]["rounds"][0]["retained"] is True


def test_prepare_context_rejects_memory_specific_tuning_fields(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": "project:test",
                "query": "query",
                "candidate_limit": 2,
            },
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


def test_prepare_context_rejects_unicode_surrogates_without_crashing(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    body = '{"scope_id":"project:test","query":"\\udcaa"}'.encode(
        "utf-8",
        "surrogatepass",
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/context/prepare",
            content=body,
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "input" not in error["details"]["errors"][0]


def test_prepare_context_rejects_invalid_request_without_input_field(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": "project:test",
                "query": "query",
                "candidate_limit": 2,
            },
        )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "input" not in error["details"]["errors"][0]


def test_stats_returns_inclusive_utc_periods_for_empty_scope(tmp_path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            mcp=McpConfig(enabled=False),
        )
    )

    with TestClient(app) as client:
        default_scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        responses = []
        for requested_period, expected_preset, expected_days in (
            (None, "30d", 30),
            ("today", "today", 1),
            ("7d", "7d", 7),
            ("30d", "30d", 30),
        ):
            payload: dict[str, object] = {
                "selection": {"mode": "exact", "scope_ids": [default_scope_id]},
            }
            if requested_period is not None:
                payload["period"] = requested_period
            responses.append((client.post("/v1/stats", json=payload), expected_preset, expected_days))
        invalid = client.post(
            "/v1/stats",
            json={
                "selection": {"mode": "exact", "scope_ids": [default_scope_id]},
                "period": "all",
            },
        )

    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_request"

    for response, expected_preset, expected_days in responses:
        assert response.status_code == 200
        body = response.json()
        as_of = datetime.fromisoformat(body["as_of"])
        assert as_of.utcoffset() == timedelta(0)
        end_date = as_of.date()
        start_date = end_date - timedelta(days=expected_days - 1)
        expected_period = {
            "preset": expected_preset,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "timezone": "UTC",
        }
        expected_dates = [(start_date + timedelta(days=offset)).isoformat() for offset in range(expected_days)]

        assert body["selection"] == {
            "mode": "exact",
            "scope_ids": [default_scope_id],
        }
        assert body["scope_ids"] == [default_scope_id]
        assert [item["scope_id"] for item in body["by_scope"]] == [default_scope_id]
        assert body["by_scope"][0]["inventory"] == body["inventory"]
        assert body["by_scope"][0]["usage"] == body["usage"]
        assert body["by_scope"][0]["recall"] == body["recall"]
        assert body["usage"]["period"] == expected_period
        assert body["recall"]["period"] == expected_period
        assert [day["date"] for day in body["usage"]["daily"]] == expected_dates
        assert [day["date"] for day in body["recall"]["daily"]] == expected_dates
        assert all(day["generation"]["requests"] == 0 for day in body["usage"]["daily"])
        assert all(day["embedding"]["requests"] == 0 for day in body["usage"]["daily"])
        assert all(day["preparations"] == 0 for day in body["recall"]["daily"])
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-PowerContext-Request-ID"]


def test_application_failure_log_uses_operation_context(caplog) -> None:
    def fail() -> Capabilities:
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger="powercontext.server.app"):
        response = TestClient(create_app(capability_provider=fail), raise_server_exceptions=False).get(
            "/v1/capabilities"
        )

    record = next(record for record in caplog.records if record.event == "application.operation.completed")
    assert response.status_code == 500
    assert record.operation == "get_capabilities"
    assert record.outcome == "failure"
    assert record.request_id == response.headers["X-PowerContext-Request-ID"]
    assert record.unit == "application"
    assert record.error_code == "internal_error"
    assert record.exc_info is not None


@pytest.mark.parametrize(
    ("driver_error", "status_code", "error_code"),
    [
        pytest.param(pymysql.err.OperationalError(1205, "private"), 503, "storage_lock_contention", id="lock-timeout"),
        pytest.param(pymysql.err.OperationalError(1213, "private"), 503, "storage_lock_contention", id="deadlock"),
        # The reply to a COMMIT can be lost with the connection, so a repeat could store the request twice.
        pytest.param(pymysql.err.OperationalError(2013, "private"), 500, "internal_error", id="lost-connection"),
        pytest.param(sqlite3.OperationalError("private"), 500, "internal_error", id="other"),
    ],
)
def test_only_a_lost_database_lock_is_answered_as_retryable(
    caplog, driver_error: Exception, status_code: int, error_code: str
) -> None:
    error = OperationalError("UPDATE private", {}, driver_error)

    def fail() -> Capabilities:
        raise error

    with caplog.at_level(logging.ERROR, logger="powercontext.server.app"):
        response = TestClient(create_app(capability_provider=fail), raise_server_exceptions=False).get(
            "/v1/capabilities"
        )

    assert (response.status_code, response.json()["error"]["code"]) == (status_code, error_code)
    assert response.headers.get("Retry-After") == ("1" if status_code == 503 else None)
    assert "private" not in response.text
    record = next(record for record in caplog.records if record.event == "application.operation.completed")
    assert (record.status_code, record.error_code) == (status_code, error_code)


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/v1/memory/flush", ProcessingFailureReason.SCHEMA_INVALID),
        ("/v1/memory/flush", ProcessingFailureReason.OUTPUT_TRUNCATED),
        ("/v1/handoff/prepare", None),
    ],
)
def test_invalid_inference_output_returns_redacted_503(
    caplog, path: str, reason: ProcessingFailureReason | None
) -> None:
    async def fail(*args, **kwargs) -> NoReturn:
        error = InvalidInferenceOutputError("generation", "private-inference-output")
        if reason is None:
            raise error
        error.usage = InferenceUsage(requests=1, target_model="private-inference-model")
        diagnostics = ProcessingDiagnostics(
            reason=reason,
            provider_request_id="private-inference-provider-id",
            finish_reason="private-inference-finish-reason",
        )
        raise attach_diagnostics(error, diagnostics) from RuntimeError("private-inference-cause")

    scoped = SimpleNamespace(flush=fail, prepare=fail)
    family = SimpleNamespace(for_scope=lambda _scope_id: scoped)
    app = create_app(application=SimpleNamespace(atomic_memory=family, handoff=family))
    payload: dict[str, object] = {"scope_id": "scope-a"}
    if path == "/v1/handoff/prepare":
        payload.update(
            objective="Continue the work",
            evidence=[{"kind": "source", "source_ref": {"name": "content", "source_id": "source-a"}}],
        )

    with caplog.at_level(logging.ERROR, logger="powercontext.server.app"), TestClient(app) as client:
        response = client.post(path, json=payload)

    assert response.status_code == 503
    assert response.json() == {
        "error": {"code": "invalid_model_output", "message": "Model output failed validation.", "details": None}
    }
    assert response.headers["X-PowerContext-Request-ID"]
    record = next(
        record for record in caplog.records if getattr(record, "event", None) == "application.operation.completed"
    )
    assert record.outcome == "failure"
    assert record.error_code == "invalid_model_output"
    assert record.exc_info is None
    assert "private-inference-" not in caplog.text
    assert "private-inference-" not in str(vars(record))


def test_logging_failure_does_not_change_the_response(monkeypatch) -> None:
    def fail() -> Capabilities:
        raise RuntimeError("boom")

    def fail_to_log(*args, **kwargs) -> None:
        del args, kwargs
        raise RuntimeError

    monkeypatch.setattr("powercontext.server.app.logger.log", fail_to_log)

    response = TestClient(create_app(capability_provider=fail), raise_server_exceptions=False).get("/v1/capabilities")

    assert response.status_code == 500
    assert re.fullmatch(r"[0-9a-f]{16}", response.headers["X-PowerContext-Request-ID"])


def test_server_settings_keep_explicit_legacy_seekdb_database(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "seekdb")
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_PATH", str(tmp_path / "seekdb"))
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_DATABASE", "test")
    settings = ServerSettings()
    assert isinstance(settings.database, SeekDBConfig)
    assert settings.database.database == "test"
    assert "database" in settings.database.model_fields_set


def test_server_settings_default_oceanbase_database(monkeypatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_SERVER_DATABASE_KIND", "oceanbase")
    monkeypatch.setenv(
        "POWERCONTEXT_SERVER_DATABASE_URL", "mysql+aoceanbase://user:password@localhost:2881/?charset=utf8mb4"
    )
    settings = ServerSettings()
    assert isinstance(settings.database, OceanBaseConfig)
    assert "/powercontext?charset=utf8mb4" in settings.database.url.get_secret_value()


def test_rejected_domain_requests_do_not_retain_closed_applications(tmp_path, caplog):
    def reject_request(index):
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'rejected-{index}.db'}"),
                mcp=McpConfig(enabled=False),
            )
        )
        with TestClient(app) as client:
            runtime = app.state.application
            references = (weakref.ref(app), weakref.ref(runtime), weakref.ref(runtime.primary_database))
            response = client.post(
                "/v1/scopes",
                json={
                    "title": "Rejected scope",
                    "summary": "Duplicate context references",
                    "idempotency_key": "rejected-scope",
                    "context_references": ["scope-one", "scope-one"],
                },
            )
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "invalid_request"
        return references

    # Pytest's captured exception records deliberately retain their tracebacks.
    # Exercise request ownership independently of that diagnostic retention.
    with caplog.at_level(logging.CRITICAL, logger="powercontext.server.app"):
        references = [reference for index in range(3) for reference in reject_request(index)]
    gc.collect()
    assert all(reference() is None for reference in references)
