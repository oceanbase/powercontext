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

"""Select maintenance adapters without initializing the business runtime."""

from __future__ import annotations

import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import Connection, select
from sqlalchemy.engine import make_url

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest

from .atomic_projection import AtomicProjectionMigrationRunner
from .bundle import MigrationBundle
from .connections import MaintenanceConnections, migration_database_config
from .models import MigrationError
from .mysql import MySQLMigrationRunner
from .processing_configuration import ProcessingConfigurationMigrationRunner
from .sqlite import SQLiteMigrationRunner
from .topic_memory_recovery import TopicMemoryRecoveryMigrationRunner

if TYPE_CHECKING:
    from powercontext.server.settings import ServerSettings


def server_bundle(
    *,
    embedding_profile: EmbeddingProfile | None = None,
    source_release: Literal["1.4.0"] | None = None,
    gateway_state: bool = False,
) -> MigrationBundle:
    """The shared Server chain, optionally reached through a frozen source bridge."""
    root = Path(__file__).parent
    return MigrationBundle(
        root / "server_resources",
        embedding_profile=embedding_profile,
        gateway_state=gateway_state,
        source_directory=root / "server_sources" / source_release if source_release else None,
    )


def production_bundle() -> MigrationBundle:
    """Load installed resources; readiness is scoped to this acceptance bundle."""
    return MigrationBundle(Path(__file__).parent / "resources")


MigrationRunner = (
    SQLiteMigrationRunner
    | MySQLMigrationRunner
    | TopicMemoryRecoveryMigrationRunner
    | ProcessingConfigurationMigrationRunner
    | AtomicProjectionMigrationRunner
)


def _managed_processing_manifest(config: BuiltinConfig, connection: Connection) -> dict[str, Any]:
    from powercontext.server.configuration_store import heads, parameters

    # Use the maintenance snapshot for capability inference only. A saved JSON
    # null still wins over a proposed model and endpoint in the operator's file.
    stored = connection.scalar(
        select(parameters.c.value)
        .join(heads, (heads.c.level == parameters.c.level) & (heads.c.config_id == parameters.c.config_id))
        .where(parameters.c.level == "global", parameters.c.config_id == "", parameters.c.name == "generation_model")
    )
    if stored is not None:
        inference = config.inference.model_copy(update={"generation_model": json.loads(stored)})
        config = config.model_copy(update={"inference": inference})
    return canonical_processing_manifest(config)


def configured_embedding_profile(settings: ServerSettings) -> EmbeddingProfile | None:
    inference = settings.inference
    if inference.embedding_model is None:
        return None
    if inference.embedding_profile_id is None or inference.embedding_dimension is None:
        raise MigrationError(
            "embedding_profile_mismatch", "Embedding configuration needs its exact profile and dimension."
        )
    return EmbeddingProfile(
        profile_id=inference.embedding_profile_id,
        model=inference.embedding_model,
        dimension=inference.embedding_dimension,
        normalization=inference.embedding_normalization,
    )


def _historical_embedding_factory(settings: ServerSettings):
    inference = settings.inference.model_copy(deep=True)

    @asynccontextmanager
    async def opened():
        from powercontext.builtin.runtime.composition import _embedding_models

        async with AsyncExitStack() as resources:
            model, _readiness = await _embedding_models(inference, resources, None)
            yield model

    return opened


def deployment_runner(  # noqa: C901 -- Ordered backend admission checks.
    settings: ServerSettings,
    *,
    evidence_dir: Path | None = None,
    lock_coordination: Literal["single-host"] | None = None,
    acknowledge_previous_run: str | None = None,
    bundle: Literal["server", "artifacts", "topic-memory-recovery", "processing", "atomic-projection"] = "server",
    migration_id: str = "rfc1515",
    batch_size: int = 100,
    embedding_profile: EmbeddingProfile | None = None,
) -> MigrationRunner:
    """Use the real configured identity without opening a business profile."""
    database = settings.database
    config = BuiltinConfig(
        code=settings.code,
        runtime=settings.runtime,
        database=database,
        handoff_report=settings.handoff_report,
        inference=settings.inference,
        external_skills=settings.external_skills,
    )
    configuration: dict[str, Any] = {
        "database": migration_database_config(database),
        "processing_manifest": canonical_processing_manifest(config),
    }
    resolve_processing = (
        partial(_managed_processing_manifest, config)
        if bundle == "server" and config.runtime.artifact_processing_families is None
        else None
    )
    profile = embedding_profile or configured_embedding_profile(settings)
    gateway_state = settings.gateway_state_token is not None
    if bundle in {"server", "processing", "atomic-projection"}:
        if profile is not None and bundle == "atomic-projection":
            raise MigrationError(
                "unsupported_upgrade_configuration",
                "This partial maintenance bundle has no registered vector configuration path.",
            )
        configuration["embedding_enabled"] = profile is not None
        if gateway_state:
            configuration["gateway_state"] = True
        if profile is not None:
            configuration["embedding_profile"] = profile.model_dump(mode="json")
        if settings.code.enabled and isinstance(database, SeekDBConfig):
            configuration["embedded_code_enabled"] = True
    selected = (
        server_bundle(embedding_profile=profile, gateway_state=gateway_state)
        if bundle in {"server", "processing", "atomic-projection"}
        else production_bundle()
    )
    sources = (
        (server_bundle(embedding_profile=profile, source_release="1.4.0", gateway_state=gateway_state),)
        if bundle in {"server", "processing", "atomic-projection"}
        else ()
    )
    maintenance_runner = (
        AtomicProjectionMigrationRunner
        if bundle == "atomic-projection"
        else partial(ProcessingConfigurationMigrationRunner, settings=settings)
    )
    if bundle == "topic-memory-recovery":
        if not isinstance(database, (SQLiteConfig, SeekDBConfig, OceanBaseConfig)):
            raise MigrationError("unsupported_backend", "The database has no Topic recovery migration adapter.")
        return TopicMemoryRecoveryMigrationRunner(
            database,
            evidence_directory=evidence_dir,
            lock_coordination=lock_coordination,
            acknowledge_previous_run=acknowledge_previous_run,
        )
    if acknowledge_previous_run is not None and not isinstance(database, OceanBaseConfig):
        raise MigrationError("unsupported_option", "--acknowledge-previous-run is supported only for OceanBase.")
    if isinstance(database, (SeekDBConfig, OceanBaseConfig)):
        if evidence_dir is None:
            if isinstance(database, OceanBaseConfig):
                raise MigrationError(
                    "evidence_required",
                    "OceanBase maintenance requires --evidence-dir on one fixed host, shared by all migration Jobs.",
                )
            target = database.path.expanduser().resolve()
            evidence_dir = target.with_name(target.name + ".pc-migration-state")
        if isinstance(database, OceanBaseConfig) and lock_coordination != "single-host":
            raise MigrationError(
                "coordination_required",
                "OceanBase requires --lock-coordination single-host; run all migrators on one fixed host and evidence directory.",
            )
        connections = MaintenanceConnections(
            database,
            evidence_directory=evidence_dir,
            lock_coordination=lock_coordination,
            acknowledge_previous_run=acknowledge_previous_run,
        )
        if bundle in {"processing", "atomic-projection"}:
            return maintenance_runner(
                connections,
                selected,
                source_bundles=sources,
                configuration=configuration,
                evidence_directory=evidence_dir,
                migration_id=migration_id,
                batch_size=batch_size,
            )
        return MySQLMigrationRunner(
            connections,
            selected,
            resolve_processing=resolve_processing,
            source_bundles=sources,
            evidence_directory=evidence_dir,
            configuration=configuration,
            embedding_factory=_historical_embedding_factory(settings) if profile is not None else None,
        )
    if not isinstance(database, SQLiteConfig):
        raise MigrationError("unsupported_backend", "The database has no registered migration adapter.")
    url = make_url(database.url)
    if url.query or not url.database or url.username or url.password or url.host or url.port or database.is_in_memory:
        raise MigrationError(
            "unsupported_target", "Use a regular SQLite file URL without credentials, host, port or URI options."
        )
    # Match SQLite's URL normalization before the runner expands standalone Path inputs.
    target = Path(os.path.abspath(url.database))
    if bundle in {"processing", "atomic-projection"}:
        directory = evidence_dir or target.with_name(target.name + ".pc-migration-state")
        return maintenance_runner(
            MaintenanceConnections(database),
            selected,
            source_bundles=sources,
            configuration=configuration,
            evidence_directory=directory,
            migration_id=migration_id,
            batch_size=batch_size,
        )
    return SQLiteMigrationRunner(
        target,
        selected,
        resolve_processing=resolve_processing,
        source_bundles=sources,
        configuration=configuration,
        evidence_directory=evidence_dir,
        embedding_factory=_historical_embedding_factory(settings) if profile is not None else None,
    )
