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

"""Registered offline Processing configuration changes on current Server storage."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import Connection, text
from typing_extensions import override

from powercontext.builtin.persistence import processing_migration
from powercontext.builtin.persistence.processing_migration import (
    ProcessingSchemaNotReadyError,
    unregistered_families,
)
from powercontext.builtin.runtime.processing_registry import REGISTERED_PROCESSING_FAMILIES

from .bundle import MigrationBundle, sqlite_inventory
from .connections import BackendIdentity
from .maintenance import ManagedMaintenanceRunner
from .models import MigrationError, digest
from .mysql_schema import mysql_inventory
from .pinned import finish, pinned
from .server_readiness import check_server_schema
from .vector_enablement import full_text_bundle
from .vector_profile import read_embedding_profile


class ProcessingConfigurationMigrationRunner(ManagedMaintenanceRunner):
    """Publish mode changes and lease fencing in the same shared transaction."""

    operation = "processing_configuration"
    affected_objects = (
        "pc_artifact_processing_schema",
        "pc_artifact_processing_leases",
        "pc_artifact_processing_auto_wave_targets",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            implementation_checksum=digest({
                "owner": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "processing": hashlib.sha256(Path(processing_migration.__file__).read_bytes()).hexdigest(),
            }),
            **kwargs,
        )

    @override
    def _storage_bundle(self, connection: Connection, target: MigrationBundle) -> MigrationBundle:
        # Validate the actual layout and its release checksums. Only db-migrate may create vector storage.
        stored = read_embedding_profile(connection)
        configured = target.vector_profile.profile if target.vector_profile is not None else None
        if stored is None and configured is not None:
            return full_text_bundle(target)
        if stored != configured:
            raise MigrationError(
                "embedding_profile_mismatch",
                "The configured embedding profile differs from the managed database. Every step of the switch must "
                "load the Embedding settings this database stores.",
            )
        return target

    def _check_registered_families(self) -> None:
        """Refuse a Family this release registers no Worker for, before the switch writes its journal.

        The runtime refuses such a declaration only when it opens, and the switch's own validation fails after its
        journal is written. Every later start, with the settings that worked too, would then need a recovery.
        """
        unregistered = unregistered_families(self.configuration["processing_manifest"])
        if unregistered:
            raise MigrationError(
                "unsupported_upgrade_configuration",
                "The Processing configuration declares Families this release does not register: "
                + ", ".join(unregistered)
                + ". Check artifact_processing_families; this release registers "
                + ", ".join(sorted(REGISTERED_PROCESSING_FAMILIES))
                + ".",
            )

    @override
    def _state(self, connection: Connection, identity: BackendIdentity) -> tuple[str, bool, bool]:
        self._check_registered_families()
        check_server_schema(connection)
        marker = dict(
            connection
            .execute(
                text(
                    "SELECT schema_version,source_version,phase,migration_id,config_manifest "
                    "FROM pc_artifact_processing_schema WHERE singleton=1"
                )
            )
            .mappings()
            .one()
        )
        required = finish(
            processing_migration.plan_processing_migration(
                pinned(connection), config_manifest=self.configuration["processing_manifest"]
            )
        ).required
        if required and marker["migration_id"] == self.migration_id:
            raise MigrationError(
                "migration_id_reused", "A Processing configuration switch requires a new migration ID."
            )
        fingerprint = digest({
            "schema": sqlite_inventory(connection) if identity.product == "sqlite" else mysql_inventory(connection),
            "processing": marker,
        })
        return fingerprint, required, marker["migration_id"] == self.migration_id

    @override
    def _apply_operation(self, connection: Connection, guard) -> None:
        try:
            while not finish(
                processing_migration.apply_processing_migration(
                    pinned(connection),
                    config_manifest=self.configuration["processing_manifest"],
                    migration_id=self.migration_id,
                    batch_size=self.batch_size,
                )
            ).complete:
                guard()
        except ProcessingSchemaNotReadyError as error:
            raise MigrationError("incompatible_processing_configuration", str(error)) from error
