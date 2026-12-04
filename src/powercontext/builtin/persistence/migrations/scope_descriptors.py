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
import runpy
from pathlib import Path

from sqlalchemy import Connection, text
from typing_extensions import override

from .bundle import sqlite_inventory
from .connections import BackendIdentity
from .maintenance import ManagedMaintenanceRunner
from .models import digest
from .mysql_schema import mysql_inventory
from .server_readiness import check_server_schema

_FROZEN_MODULE_PATH = Path(__file__).parent / "server_resources" / "scope_descriptors.py"
_FROZEN_MODULE = runpy.run_path(str(_FROZEN_MODULE_PATH))
count_invalid_scope_descriptors = _FROZEN_MODULE["count_invalid_scope_descriptors"]
repair_scope_descriptors = _FROZEN_MODULE["repair_scope_descriptors"]


class ScopeDescriptorsMigrationRunner(ManagedMaintenanceRunner):
    """Repair blank or missing Scope descriptors inside a locked maintenance transaction."""

    operation = "scope_descriptors"
    affected_objects: tuple[str, ...] = ("pc_scopes",)
    supports_vector_profile: bool = True

    def __init__(self, *args, **kwargs):
        checksum = hashlib.sha256(
            Path(__file__).read_bytes() + _FROZEN_MODULE_PATH.read_bytes()
        ).hexdigest()
        super().__init__(
            *args,
            implementation_checksum=checksum,
            **kwargs,
        )

    @override
    def _state(self, connection: Connection, identity: BackendIdentity) -> tuple[str, bool, bool]:
        check_server_schema(connection)
        required = count_invalid_scope_descriptors(connection) > 0
        snapshot = hashlib.sha256()
        rows = connection.execute(
            text(
                "SELECT scope_id, title, summary, scope_id_search, title_search, summary_search "
                "FROM pc_scopes ORDER BY scope_id"
            )
        ).tuples()
        for row in rows:
            snapshot.update(digest(tuple(row)).encode())
        fingerprint = digest({
            "schema": sqlite_inventory(connection) if identity.product == "sqlite" else mysql_inventory(connection),
            "scopes": snapshot.hexdigest(),
        })
        return fingerprint, required, not required

    @override
    def _apply_operation(self, connection: Connection, guard) -> None:
        repair_scope_descriptors(connection)
        guard()
