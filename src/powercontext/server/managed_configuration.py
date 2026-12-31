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

"""Configuration binding for a Server process with an admitted primary database.

The caller owns database admission, source precedence and the lifetime of the database.
This module does not create tables, register routes or start background tasks on import.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.migrations.vector_profile import read_embedding_profile
from powercontext.builtin.persistence.processing_migration import assert_processing_schema_ready
from powercontext.builtin.persistence.sqlite.profile import is_sqlite_lock_error
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_SCHEMA_TABLE
from powercontext.builtin.runtime.config import PROCESSING_ALIASES, BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from powercontext.server.config_manager import ConfigManager, ConfigSnapshot, Revisions
from powercontext.server.configuration import _EnvironmentMappingSource
from powercontext.server.configuration_changes import writable_inputs
from powercontext.server.configuration_seed import Level
from powercontext.server.configuration_store import (
    DEFAULT_CONFIG_ID,
    MIRRORS,
    WRITABLE,
    ConfigurationConflict,
    Head,
    StoredValue,
    check_software_version,
    heads,
    initialize_scope,
    parameters,
    read_heads,
    read_values,
)
from powercontext.server.configuration_values import encoded_value, parameter_value, resolve_settings
from powercontext.server.settings import ServerSettings

_PREFIX = "powercontext_server_"
_EMBEDDING = {
    "embedding_model": "model",
    "embedding_profile_id": "profile_id",
    "embedding_dimension": "dimension",
    "embedding_normalization": "normalization",
}


def _deployment_inputs(
    environment: Mapping[str, str],
    initialized: Mapping[Level, Head],
    profile: EmbeddingProfile | None,
) -> dict[str, Any]:
    # Discard old leaf assignments before the environment source tries to decode JSON.
    ignored = {item.source for item in WRITABLE.values() if item.level in initialized}
    ignored.update("runtime." + old for old, new in PROCESSING_ALIASES if "runtime." + new in ignored)
    if profile is not None and "global" in initialized:
        ignored.update("inference." + name for name in _EMBEDDING)
    skip = {_PREFIX + path.replace(".", "_") for path in ignored}
    filtered = {key: value for key, value in environment.items() if key not in skip}
    inputs = _EnvironmentMappingSource(ServerSettings, filtered)()
    if profile is not None and "global" in initialized:
        inputs.setdefault("inference", {}).update({name: getattr(profile, attr) for name, attr in _EMBEDDING.items()})
    return inputs


async def _admit(
    connection: AsyncConnection,
    settings: ServerSettings,
    profile: EmbeddingProfile | None,
    *,
    initializing: bool,
    injected: EmbeddingProfile | None,
) -> tuple[frozenset[str], dict[str, Any]]:
    from powercontext.builtin.persistence.migrations.deployment import configured_embedding_profile
    from powercontext.builtin.persistence.migrations.vector_profile import require_matching_embedding_profile
    from powercontext.builtin.runtime.composition import validate_configured_models, validate_processing_schedules

    if initializing or injected is not None:
        require_matching_embedding_profile(profile, injected or configured_embedding_profile(settings))
    config = BuiltinConfig(database=settings.database, runtime=settings.runtime, inference=settings.inference)
    expected = canonical_processing_manifest(config)
    validate_processing_schedules(config, set(expected["capabilities"]))
    if initializing:
        validate_configured_models(
            config,
            require_generation=bool(expected["capabilities"]) and config.runtime.artifact_processing_role != "api",
        )
    await assert_processing_schema_ready(connection, expected)
    capabilities = frozenset(expected["capabilities"])
    if not initializing:
        return capabilities, {}
    manifest = json.loads(
        (await connection.execute(select(ARTIFACT_PROCESSING_SCHEMA_TABLE.c.config_manifest))).scalar_one()
    )
    return capabilities, {
        "database_kind": settings.database.kind,
        "artifact_processing_supervisor_mode": manifest["mode"],
        "artifact_processing_families": manifest["capabilities"],
    }


@dataclass(frozen=True, slots=True)
class ManagedConfiguration:
    database: AsyncDatabase = field(repr=False)
    config_id: str
    settings: ServerSettings = field(repr=False)
    startup: Revisions
    manager: ConfigManager
    profile: EmbeddingProfile | None
    deployment_inputs: Mapping[str, Any] = field(repr=False)
    processing_families: frozenset[str]
    startup_summary: str


async def _bind(
    database: AsyncDatabase,
    config_id: str,
    environment: Mapping[str, str] | ServerSettings,
    software: str,
    *,
    embedding_profile: EmbeddingProfile | None,
    sqlite_writer: bool = False,
) -> ManagedConfiguration:
    async with database.transaction(consistent_snapshot=not sqlite_writer) as connection:
        if sqlite_writer:
            # A deferred SQLite snapshot cannot be upgraded after a concurrent first write.
            # Wait for the winner with the connection's normal busy timeout before re-reading.
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
        existing = await read_heads(connection, config_id)
        additions: dict[str, list[str]] = {}
        if "global" in existing:
            existing["global"] = await check_software_version(
                connection, existing["global"], software, additions=additions
            )
        # Only report names and provenance, never the original environment or values.
        initialized = [
            {"level": "server" if key else "global", "config_id": key, "default": names}
            for key, names in additions.items()
        ]
        records = await read_values(connection, config_id)
        expected = {name for name, item in WRITABLE.items() if item.level in existing}
        if "global" in existing:
            expected.update(MIRRORS)
        if expected != records.keys():
            raise ValueError("Incomplete managed configuration")  # noqa: TRY003
        profile = await connection.run_sync(read_embedding_profile)
        if isinstance(environment, ServerSettings):
            inputs = environment.model_dump(mode="python", round_trip=True, exclude_unset=True)
            if "global" in existing and profile is not None:
                inputs.setdefault("inference", {}).update({
                    name: getattr(profile, attr) for name, attr in _EMBEDDING.items()
                })
        else:
            inputs = _deployment_inputs(environment, existing, profile)
        inputs["config_id"] = config_id
        settings = resolve_settings(inputs, writable_inputs(records))
        families, mirrors = await _admit(
            connection, settings, profile, initializing="global" not in existing, injected=embedding_profile
        )
        levels: tuple[Level, ...] = ("global", "server")
        for level in levels:
            if level in existing:
                continue
            initial = {name: parameter_value(settings, item) for name, item in WRITABLE.items() if item.level == level}
            if level == "global":
                initial.update({name: StoredValue(encoded_value(value), None, None) for name, value in mirrors.items()})
            await initialize_scope(connection, level, config_id, initial, software)
            existing[level] = Head(1, software if level == "global" else None)
            records.update(initial)
            initialized.append({
                "level": level,
                "config_id": config_id if level == "server" else "",
                "default": sorted(name for name, row in initial.items() if row.explicit is False),
                "explicit": sorted(name for name, row in initial.items() if row.explicit is True),
                "readonly": sorted(name for name, row in initial.items() if row.explicit is None),
            })
        revisions = Revisions.from_heads(existing)
        initial_snapshot = ConfigSnapshot.from_records(revisions, records)
    manager = ConfigManager(database, config_id, initial_snapshot)
    summary = json.dumps({"config_id": config_id, "initialized": initialized})
    return ManagedConfiguration(database, config_id, settings, revisions, manager, profile, inputs, families, summary)


async def bind_configuration(
    database: AsyncDatabase,
    environment: Mapping[str, str] | ServerSettings,
    *,
    embedding_profile: EmbeddingProfile | None = None,
) -> ManagedConfiguration:
    """Bind after schema admission, using the selected launcher's environment only."""
    inputs: Mapping[str, str] | ServerSettings
    if isinstance(environment, ServerSettings):
        config_id = environment.config_id
        inputs = environment
    else:
        env = {key.lower(): value for key, value in environment.items() if key.lower().startswith(_PREFIX)}
        config_id = env.pop(_PREFIX + "config_id", DEFAULT_CONFIG_ID)
        inputs = env
    software = version("powercontext")
    try:
        return await _bind(database, config_id, inputs, software, embedding_profile=embedding_profile)
    except OperationalError as exc:
        if not is_sqlite_lock_error(exc):
            raise
        return await _bind(
            database, config_id, inputs, software, embedding_profile=embedding_profile, sqlite_writer=True
        )
    except (IntegrityError, ConfigurationConflict):
        # A peer may have initialized the shared scope before this transaction inserted it.
        return await _bind(database, config_id, inputs, software, embedding_profile=embedding_profile)


def _read_existing(connection, config_id):
    """Read only the two selected scopes. Older layouts go through normal migration admission."""
    if connection is None or not inspect(connection).has_table(heads.name):
        return {}, {}, None
    from powercontext.server.configuration_store import _scope

    initialized = {
        row.level: Head(row.revision, row.software_version)
        for row in connection.execute(select(heads).where(_scope(heads, config_id)))
    }
    rows = connection.execute(select(parameters.c.name, parameters.c.value).where(_scope(parameters, config_id)))
    managed = {name: json.loads(value) for name, value in rows if name in WRITABLE}
    profile = read_embedding_profile(connection) if "global" in initialized else None
    return initialized, managed, profile


def _merge_inputs(*sources: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for source in sources:
        for key, value in source.items():
            if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
                value = _merge_inputs(result[key], value)
            result[key] = value
    return result


def startup_settings(
    file_values: Mapping[str, str],
    process_values: Mapping[str, str],
    overrides: Mapping[str, Any],
    *,
    admission_snapshot: Path | None = None,
) -> ServerSettings:
    """Resolve managed settings before any full-model validation or resource construction."""
    from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections

    sources = [
        {key.lower(): value for key, value in source.items() if key.lower().startswith(_PREFIX)}
        for source in (file_values, process_values)
    ]
    bootstrap = _merge_inputs(
        *(
            _EnvironmentMappingSource(
                ServerSettings,
                {k: v for k, v in source.items() if k.startswith(_PREFIX + "database") or k == _PREFIX + "config_id"},
            )()
            for source in sources
        )
    )
    target = resolve_settings(bootstrap, {})
    database = target.database
    if admission_snapshot is not None:
        from powercontext.builtin.persistence.migrations.models import MigrationError
        from powercontext.paths import sqlite_url

        if database.kind != "sqlite" or database.is_in_memory:
            raise MigrationError("unsupported_target", "Local admission requires persistent SQLite.")
        # Read managed parameters only from the private copy. Keep the configured source
        # path in the resolved settings so the runner can still verify the original identity.
        database = database.model_copy(update={"url": sqlite_url(admission_snapshot)})
    if database.kind == "sqlite" and database.is_in_memory:
        initialized, stored, profile = {}, {}, None
    else:
        initialized, stored, profile = MaintenanceConnections(database).run(
            lambda connection, _identity, _guard: _read_existing(connection, target.config_id),
        )
    if admission_snapshot is not None:
        # Keep the proposed embedding identity visible to the existing compatibility check.
        profile = None
    inputs = _merge_inputs(*(_deployment_inputs(source, initialized, profile) for source in sources), overrides)
    return resolve_settings(inputs, stored)


@asynccontextmanager
async def open_configuration(
    settings: ServerSettings,
    *,
    embedding_profile: EmbeddingProfile | None = None,
    notice: Callable[[str], None] | None = None,
) -> AsyncIterator[ManagedConfiguration | None]:
    """Own configuration only inside the validated Server storage lifetime."""
    from powercontext.builtin.persistence.oceanbase.profile import OceanBaseProfile
    from powercontext.builtin.persistence.seekdb.profile import SeekDBProfile
    from powercontext.builtin.persistence.sqlite import SQLiteProfile

    database = settings.database
    if database.kind == "sqlite":
        if database.is_in_memory:
            yield None
            return
        owner = SQLiteProfile.open(database, tables=())
    elif database.kind == "seekdb":
        owner = SeekDBProfile.open_existing(database, tables=())
    else:
        owner = OceanBaseProfile.open_existing(database, tables=())
    async with owner as profile:
        process = await bind_configuration(profile.database, settings, embedding_profile=embedding_profile)
        if notice is not None:
            notice(process.startup_summary)
        async with process.manager.polling():
            yield process
