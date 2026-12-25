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

"""Reviewable migration plans and payload-free operator errors."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError

from powercontext.builtin.persistence.database import storage_error_code


def digest(value: Any) -> str:
    """Hash a canonical JSON value without including it in diagnostics."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class MigrationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


def migration_storage_error(error: Exception) -> MigrationError | None:
    if not isinstance(error, DBAPIError) or (code := storage_error_code(error)) is None:
        return None
    messages = {
        "storage_lock_contention": "The database reported a lock conflict.",
        "storage_connection_unavailable": "The database connection could not be established or was lost.",
        "database_access_denied": "The database denied access to the requested operation.",
    }
    return MigrationError(code, messages[code])


PendingOperation = Literal["processing_configuration", "embedding_enablement"]
BackupState = Literal["completed", "user_confirmed", "skipped", "not_required"]


class MigrationPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str
    database_id: str
    source_revision: str | None
    target_revision: str
    schema_fingerprint: str
    bundle_checksum: str
    configuration_digest: str
    state: Literal["uninitialized", "migration_required", "ready", "recovery_required"]
    revisions: tuple[str, ...]
    domain_steps: tuple[str, ...] = ()
    domain_validators: tuple[str, ...] = ()
    compatibility_steps: tuple[str, ...] = ()
    compatibility_checksum: str | None = None
    adopt_baseline: bool = False
    backup_policy: Literal["auto", "manual", "skip"] = "auto"
    backup_available: bool = True
    backup_reason: tuple[str, ...] = ()
    affected_objects: tuple[str, ...] = ()
    retained_objects: tuple[str, ...] = ()
    shared_database: bool = False
    coordination: dict[str, str] | None = None
    service: dict[str, Any] | None = None
    execution_mode: Literal["offline"] = "offline"
    readiness_scope: Literal["registered_bundle", "server"] = "registered_bundle"
    pending_operation: PendingOperation | None = Field(default=None, exclude_if=lambda value: value is None)

    def result(
        self, *, changed: bool, backup_state: BackupState = "not_required", backup_ref: str | None = None
    ) -> MigrationResult:
        """Carry the inspected scope through writes, verification and read-only retries."""
        return MigrationResult(
            revision=self.target_revision,
            changed=changed,
            backup_state=backup_state,
            backup_ref=backup_ref,
            readiness_scope=self.readiness_scope,
            pending_operation=self.pending_operation,
        )


class MigrationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: Literal["ready"] = "ready"
    revision: str
    changed: bool
    backup_ref: str | None = None
    backup_state: BackupState = "not_required"
    readiness_scope: Literal["registered_bundle", "server"] = "registered_bundle"
    pending_operation: PendingOperation | None = Field(default=None, exclude_if=lambda value: value is None)
