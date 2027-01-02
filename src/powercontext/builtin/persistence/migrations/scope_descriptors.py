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

"""Registered Scope descriptor repair without changing managed schema."""

from __future__ import annotations

import hashlib
import json
import runpy
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, text
from typing_extensions import override

from .bundle import sqlite_inventory
from .connections import BackendIdentity
from .maintenance import ManagedMaintenanceRunner
from .models import MigrationError, digest
from .mysql_schema import mysql_inventory
from .server_readiness import check_server_schema
from .vector_profile import read_embedding_profile


def _registered_module_path(resources_dir: Path | None = None) -> Path:
    base = resources_dir or (Path(__file__).parent / "server_resources")
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    for step in manifest.get("domain_steps", ()):
        if step.get("id") == "scope_descriptors":
            return base / str(step["module"])
    raise MigrationError("invalid_bundle", "Missing scope_descriptors domain registration.")


def _load_frozen_module(resources_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
    module_path = _registered_module_path(resources_dir)
    return module_path, runpy.run_path(str(module_path))


_FROZEN_MODULE_PATH, _FROZEN_MODULE = _load_frozen_module()
count_invalid_scope_descriptors = _FROZEN_MODULE["count_invalid_scope_descriptors"]
repair_scope_descriptors = _FROZEN_MODULE["repair_scope_descriptors"]


class ScopeDescriptorsMigrationRunner(ManagedMaintenanceRunner):
    """Repair blank or missing Scope descriptors inside a locked maintenance transaction."""

    operation = "scope_descriptors"
    affected_objects: tuple[str, ...] = ("pc_scopes",)
    supports_vector_profile: bool = True

    def __init__(self, connections, bundle, *args, **kwargs):
        module_path, module = _load_frozen_module(bundle.directory)
        self._module = module
        checksum = hashlib.sha256(Path(__file__).read_bytes() + module_path.read_bytes()).hexdigest()
        super().__init__(
            connections,
            bundle,
            *args,
            implementation_checksum=checksum,
            **kwargs,
        )

    @override
    def _check_vector_profile(self, connection: Connection) -> None:
        expected_profile = self.bundle.vector_profile.profile if self.bundle.vector_profile is not None else None
        if read_embedding_profile(connection) != expected_profile:
            raise MigrationError("embedding_profile_mismatch", "Configuration differs from managed storage.")

    @override
    def _state(self, connection: Connection, identity: BackendIdentity) -> tuple[str, bool, bool]:
        check_server_schema(connection, allow_missing_scopes=True)
        self.bundle.domains.validate(
            connection, self.bundle.head, backend=identity.product, configuration=self.configuration
        )
        required = self._module["count_invalid_scope_descriptors"](connection) > 0
        snapshot = hashlib.sha256()
        rows = connection.execute(
            text(
                "SELECT scope_id, title, summary, scope_id_search, title_search, summary_search "
                "FROM pc_scopes ORDER BY scope_id"
            )
        ).tuples()
        for row in rows:
            snapshot.update(digest(tuple(row)).encode())
        missing_scopes = sorted(self._module["_missing_scope_ids"](connection))
        fingerprint = digest({
            "schema": sqlite_inventory(connection) if identity.product == "sqlite" else mysql_inventory(connection),
            "scopes": snapshot.hexdigest(),
            "missing_scopes": missing_scopes,
        })
        return fingerprint, required, not required

    @override
    def _apply_operation(self, connection: Connection, guard) -> None:
        self._module["repair_scope_descriptors"](connection)
        guard()
