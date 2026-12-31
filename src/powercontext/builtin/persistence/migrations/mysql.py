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

"""Offline seekdb/OceanBase migrations with explicit nontransactional DDL recovery."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from alembic.util.exc import CommandError
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Connection

from powercontext.builtin.persistence.seekdb import SeekDBConfig

from .backup import BackupContext, BackupProvider, BackupRef, ForkBackupProvider
from .bundle import ALEMBIC_CONTEXT_LOCK, MigrationBundle
from .connections import BackendIdentity, MaintenanceConnections
from .models import MigrationError, MigrationPlan, MigrationResult, digest
from .mysql_native import Table, fresh_operations, seed, sql_document, upgrade_operations
from .mysql_schema import MySQLSchema, _quote, execute_registered_ddl, mysql_inventory, read_revision
from .server_baselines import recognize_mysql_server_baseline
from .sources import MigrationSources
from .sqlite import verify_release_checksums
from .vector_enablement import EmbeddingEnablement

BackupPolicy = Literal["auto", "manual", "skip"]
BackupFactory = Callable[[Connection, BackendIdentity, Path], BackupProvider]


class _ExternalDDLRequested(Exception):
    """Exit Alembic before version advancement while retaining the durable intent."""


def write_ddl(path: Path, statements: tuple[str, ...]) -> None:
    try:
        with path.open("x", encoding="utf-8") as output:
            os.chmod(path, 0o600)
            output.write(sql_document(statements))
    except OSError as error:
        raise MigrationError("ddl_output_failed", "Choose a new writable path for the DDL file.") from error


class _NativeProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str
    initializing: bool
    tables: dict[str, str]
    operations: tuple[str, ...]
    external: bool = False
    completed: int = 0
    pending: dict[str, str] | None = None

    def reconcile(self, observed: dict[str, str]) -> None:
        if self.pending is not None and all(observed.get(table) == after for table, after in self.pending.items()):
            self.tables.update(self.pending)
            self.completed += 1
            self.pending = None
        if observed != self.tables or not 0 <= self.completed <= len(self.operations):
            raise MigrationError("recovery_required", "The schema differs from the recorded native DDL intent.")


class _Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["preparing", "active", "complete"]
    database_id: str
    source_revision: str | None
    source_fingerprint: str
    bundle_checksum: str
    configuration_digest: str
    last_revision: str | None
    pending_revision: str | None = None
    adopting: bool = False
    logical_references: bool = False
    native: _NativeProgress | None = None
    native_history: dict[str, _NativeProgress] = {}
    maintenance_window_id: str
    backup_policy: BackupPolicy
    backup_state: Literal["pending", "completed", "user_confirmed", "skipped", "not_required"]
    backup: BackupRef | None = None
    manual_ref: str | None = None
    backup_history: list[dict[str, Any]] = []
    release_checksums: dict[str, str] = {}
    embedding_enablement: EmbeddingEnablement | None = None
    compatibility_steps: tuple[str, ...] = ()
    compatibility_checksum: str | None = None
    compatibility_fingerprint: str | None = None
    compatibility_pending: dict[str, Any] | None = None
    compatibility_rebuild: dict[str, Any] | None = None
    compatibility_processing_counter: bool = False
    compatibility_processing_markers: tuple[str, ...] = ()
    compatibility_complete: bool = True

    @model_validator(mode="after")
    def validate_backup(self) -> _Evidence:  # noqa: C901 -- Validate the complete durable maintenance record.
        if not self.compatibility_complete and not (
            self.compatibility_steps and self.compatibility_checksum and self.compatibility_fingerprint
        ):
            raise ValueError("Historical conversion requires its original definitions and checkpoint")  # noqa: TRY003
        if self.compatibility_processing_counter and self.compatibility_complete:
            raise ValueError("The temporary Processing counter must be removed before adoption")  # noqa: TRY003
        if self.compatibility_processing_markers and self.compatibility_complete:
            raise ValueError("The temporary Processing markers must be removed before adoption")  # noqa: TRY003
        if self.compatibility_pending is not None:
            pending = self.compatibility_pending
            if (
                self.compatibility_complete
                or set(pending) != {"changes", "operation"}
                or not isinstance(pending["operation"], str)
                or not isinstance(pending["changes"], dict)
                or not pending["changes"]
                or any(
                    not isinstance(name, str)
                    or not isinstance(change, dict)
                    or set(change) != {"before", "after"}
                    or any(value is not None and not isinstance(value, dict) for value in change.values())
                    for name, change in pending["changes"].items()
                )
            ):
                raise ValueError("Historical DDL intent is incomplete or inconsistent")  # noqa: TRY003
        if self.compatibility_rebuild is not None:
            rebuild = self.compatibility_rebuild
            if (
                self.compatibility_complete
                or set(rebuild) != {"table", "temporary", "original", "ddl", "source", "checks", "rows"}
                or any(not isinstance(rebuild[key], str) for key in ("table", "temporary", "original", "ddl"))
                or not isinstance(rebuild["source"], dict)
                or not isinstance(rebuild["checks"], dict)
                or not isinstance(rebuild["rows"], int)
                or rebuild["rows"] < 0
            ):
                raise ValueError("Historical table rebuild intent is incomplete or inconsistent")  # noqa: TRY003
        if self.backup_state == "not_required":
            if self.source_revision is not None or self.backup is not None:
                raise ValueError("Only an empty source needs no recovery point")  # noqa: TRY003
        elif self.backup_state == "pending":
            if self.state != "preparing" or self.backup is not None:
                raise ValueError("Pending backup is only valid before migration")  # noqa: TRY003
        elif (
            self.backup_state
            != {"auto": "completed", "manual": "user_confirmed", "skip": "skipped"}[self.backup_policy]
        ):
            raise ValueError("Backup declaration and policy disagree")  # noqa: TRY003
        if self.backup_state == "completed":
            ref = self.backup
            if ref is None or (
                ref.database_id != self.database_id
                or ref.source_revision != self.source_revision
                or ref.bundle_checksum != self.bundle_checksum
                or ref.maintenance_window_id != self.maintenance_window_id
            ):
                raise ValueError("Recovery point belongs to another maintenance context")  # noqa: TRY003
        elif self.backup is not None:
            raise ValueError("Unexpected automatic recovery point")  # noqa: TRY003
        return self


class _Journal:
    def __init__(self, directory: Path, identity: BackendIdentity) -> None:
        self.database_id = identity.database_id
        self.path = directory / identity.database_id / "maintenance.json"

    def read(self) -> _Evidence | None:
        if not self.path.exists():
            return None
        try:
            evidence = _Evidence.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise MigrationError(
                "recovery_required", "The external maintenance evidence cannot be read safely."
            ) from error
        if evidence.database_id != self.database_id:
            raise MigrationError("recovery_required", "The maintenance evidence belongs to another database.")
        return evidence

    def write(self, evidence: _Evidence) -> None:
        # Revalidate mutations before replacing the durable recovery record.
        value = _Evidence.model_validate(evidence.model_dump())
        directory = self.path.parent
        temporary = directory / f".{uuid4().hex}.json"
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with temporary.open("x", encoding="utf-8") as output:
                os.chmod(temporary, 0o600)
                output.write(value.model_dump_json())
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
            if os.name != "nt":
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except OSError as error:
            raise MigrationError(
                "recovery_required", "Cannot persist maintenance evidence; migration is blocked."
            ) from error


def require_completed_domain_maintenance(
    directory: Path, identity: BackendIdentity, *, excluding: str | None = None
) -> None:
    """Block admission until recorded domain work completes; its own runner may resume it."""
    for operation in ("processing_configuration", "atomic_projection"):
        if operation == excluding:
            continue
        evidence = _Journal(directory / operation, identity).read()
        if evidence is not None and evidence.state != "complete":
            raise MigrationError(
                "recovery_required", f"Resume the recorded {operation} maintenance before full Server admission."
            )


class MySQLMigrationRunner:
    """Use one version table, a pinned backend lock, and persistent external intent.

    The supported historical layouts are intentionally finite. A partial DDL
    state is resumable only when both the original intent and its exact declared
    schema prefix agree. Each Alembic upgrade callback verifies the full target
    before Alembic advances its standard version_num row.
    """

    def __init__(
        self,
        connections: MaintenanceConnections,
        bundle: MigrationBundle,
        *,
        evidence_directory: Path,
        configuration: Mapping[str, Any] | None = None,
        backup_factory: BackupFactory | None = None,
        source_bundles: tuple[MigrationBundle, ...] = (),
        embedding_factory=None,
    ) -> None:
        self.connections = connections
        self.bundle = bundle
        self.sources = MigrationSources(bundle, source_bundles)
        self.embedding_factory = embedding_factory
        self.review_sql: tuple[str, ...] = ()
        self.reviewed_sql: str | None = None
        self.external_ddl: Path | None = None
        self._vector_target: MigrationBundle | None = None
        self._switch_references = False
        self._compatibility_objects: tuple[str, ...] = ()
        self.evidence_directory = evidence_directory.expanduser().resolve()
        self.configuration = json.loads(json.dumps(configuration or {}))
        embedded_code = self.configuration.get("embedded_code_enabled", False)
        if embedded_code and connections.config.kind != "seekdb":
            raise MigrationError("unsupported_upgrade_configuration", "Embedded Code storage requires seekDB.")
        if connections.config.foreign_keys == "logical":
            # Bind the mode even for direct callers without a ServerSettings snapshot.
            self.configuration["logical_references"] = True
        self.configuration_digest = digest(self.configuration)
        if connections.config.kind == "oceanbase":
            if (
                connections.lock_coordination != "single-host"
                or connections.evidence_directory != self.evidence_directory
            ):
                raise MigrationError(
                    "coordination_required",
                    "Use single-host coordination and the same evidence directory for this runner.",
                )
            self.configuration_digest = digest({
                "configuration": self.configuration,
                "coordination": "single-host",
                "host": socket.gethostname(),
                "evidence_directory": str(self.evidence_directory),
            })
        self.backup_factory = backup_factory or _fork_provider
        self._load_bundle(bundle)

    @property
    def _domain_configuration(self):
        if self._vector_target is None:
            return self.configuration
        from .vector_enablement import source_configuration

        return source_configuration(self.configuration)

    def _release_checksums_for(self, bundle):
        hashes = self._history_hashes
        return {
            revision: digest({
                "revision": checksum,
                "env": hashes["env.py"],
                "wrapper": {
                    name: value
                    for name, value in hashes.items()
                    if name.startswith(f"versions/{revision}_") or name == f"versions/{revision}.py"
                },
            })
            for revision, checksum in bundle.checksums.items()
        }

    def _load_bundle(self, bundle: MigrationBundle) -> None:
        self.bundle = bundle
        self.schema = MySQLSchema(
            bundle,
            embedded_code=self.configuration.get("embedded_code_enabled", False),
            logical_references=self.connections.config.foreign_keys == "logical",
        )
        self._history_directory = (
            bundle.snapshot_directory / "mysql"
            if bundle.readiness_scope == "server"
            else Path(__file__).parent / "mysql_resources"
        )
        resources = {
            path.relative_to(self._history_directory).as_posix(): path.read_bytes()
            for path in sorted(self._history_directory.rglob("*.py"))
        }
        self._history_bytes = resources.copy()
        for revision, resource in bundle.mysql_wrappers.items():
            if any(name.startswith(f"versions/{revision}_") for name in resources):
                raise MigrationError("invalid_bundle", "A registered MySQL wrapper overrides historical execution.")
            # Prefix the filename with its revision to keep the existing
            # per-revision checksum contract, including contributed wrappers.
            resources[f"versions/{revision}_registered.py"] = (bundle.snapshot_directory / resource).read_bytes()
        self._snapshot = TemporaryDirectory(prefix="pc-mysql-migrations-")
        for name, content in resources.items():
            target = Path(self._snapshot.name) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        self._validate_history()
        hashes = {name: hashlib.sha256(content).hexdigest() for name, content in resources.items()}
        self._history_hashes = hashes
        self.checksum = digest({"bundle": bundle.checksum, "mysql_history": hashes})
        self.checksums = {
            revision: digest({
                "revision": checksum,
                "env": hashes["env.py"],
                "wrapper": {
                    name: value
                    for name, value in hashes.items()
                    if name.startswith(f"versions/{revision}_") or name == f"versions/{revision}.py"
                },
            })
            for revision, checksum in bundle.checksums.items()
        }

    def _validate_history(self) -> None:
        try:
            history = list(reversed(list(ScriptDirectory(self._snapshot.name).walk_revisions())))
        except (CommandError, RevisionError, KeyError) as error:
            raise MigrationError("invalid_bundle", "MySQL execution history is incomplete or ambiguous.") from error
        previous = None
        if tuple(item.revision for item in history) != self.bundle.revisions:
            raise MigrationError("invalid_bundle", "MySQL execution history does not cover the registered chain.")
        for item in history:
            if item.down_revision != previous or item.dependencies:
                raise MigrationError("invalid_bundle", "MySQL execution history differs from the registered chain.")
            previous = item.revision

    def _assert_unchanged(self) -> None:
        self.bundle.assert_unchanged()
        resources = {
            path.relative_to(self._history_directory).as_posix(): path.read_bytes()
            for path in sorted(self._history_directory.rglob("*.py"))
        }
        if resources != self._history_bytes:
            raise MigrationError("plan_changed", "MySQL migration resources changed after planning.")

    def plan(
        self,
        *,
        backup_policy: BackupPolicy = "auto",
        service: dict[str, Any] | None = None,
        shared_database: bool = False,
        require_existing_database: bool = False,
    ) -> MigrationPlan:
        self._assert_unchanged()

        def inspect(
            connection: Connection | None, identity: BackendIdentity, _guard: Callable[[], None]
        ) -> MigrationPlan:
            return self._inspect(
                connection,
                identity,
                backup_policy=backup_policy,
                service=service,
                shared_database=shared_database,
            )

        if isinstance(self.connections.config, SeekDBConfig) and not require_existing_database:
            return self.connections.run(inspect, allow_missing_database=True)
        return self.connections.run(inspect)

    def verify(self) -> MigrationResult:
        def verify(
            connection: Connection | None, identity: BackendIdentity, _guard: Callable[[], None]
        ) -> MigrationResult:
            evidence = _Journal(self.evidence_directory, identity).read()
            policy = evidence.backup_policy if evidence and evidence.state != "complete" else "auto"
            plan = self._inspect(connection, identity, backup_policy=policy)
            if plan.state != "ready":
                raise MigrationError(
                    plan.state, "Inspect and explicitly apply the registered bundle before verification."
                )
            return MigrationResult(
                revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope
            )

        self._assert_unchanged()
        return self.connections.run(verify)

    def apply(
        self,
        *,
        plan_id: str | None = None,
        maintenance_confirmed: bool = False,
        accepted: bool = False,
        backup_policy: BackupPolicy = "auto",
        backup_confirmed: bool = False,
        accept_no_backup: bool = False,
        backup_ref: str | None = None,
        service: dict[str, Any] | None = None,
        shared_database: bool = False,
    ) -> MigrationResult:
        options: dict[str, Any] = {
            "backup_policy": backup_policy,
            "service": service,
            "shared_database": shared_database,
        }
        initial = self.plan(**options)
        previous_run = (initial.coordination or {}).get("pending_run_id")
        acknowledgement = self.connections.acknowledge_previous_run
        if previous_run is not None and acknowledgement != previous_run:
            raise MigrationError(
                "recovery_required",
                "Confirm that the previous remote operation has ended, then acknowledge its exact pending run ID.",
            )
        if previous_run is None and acknowledgement is not None:
            raise MigrationError("stale_ack", "There is no pending run matching this acknowledgement.")
        if initial.state == "ready":
            return MigrationResult(
                revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope
            )
        self._check_consent(
            initial,
            plan_id=plan_id,
            accepted=accepted,
            maintenance_confirmed=maintenance_confirmed,
            backup_confirmed=backup_confirmed,
            accept_no_backup=accept_no_backup,
        )
        if self.external_ddl is not None and (initial.native_ddl_digest is None or service):
            raise MigrationError("invalid_review", "External DDL requires a standalone, planned native transition.")

        def migrate(connection, identity, guard):
            try:
                return self._apply_locked(connection, identity, guard, initial=initial, manual_ref=backup_ref)
            except _ExternalDDLRequested:
                return MigrationResult(
                    state="awaiting_ddl",
                    revision=self.bundle.head,
                    changed=False,
                    readiness_scope=self.bundle.readiness_scope,
                )

        return self.connections.run(migrate, writable=True)

    @staticmethod
    def _check_consent(
        initial: MigrationPlan,
        *,
        plan_id: str | None,
        accepted: bool,
        maintenance_confirmed: bool,
        backup_confirmed: bool,
        accept_no_backup: bool,
    ) -> None:
        if not accepted or plan_id is None:
            raise MigrationError("confirmation_required", "Accept the displayed plan ID explicitly.")
        if initial.plan_id != plan_id:
            raise MigrationError(
                "plan_changed", "The reviewed target, schema, resources or maintenance choices changed."
            )
        if not maintenance_confirmed:
            raise MigrationError("maintenance_required", "Stop every writer and coordinate all shared-database nodes.")
        if initial.state != "uninitialized":
            if initial.backup_policy == "manual" and not backup_confirmed:
                raise MigrationError(
                    "backup_confirmation_required", "Declare your manual backup; PC does not verify it."
                )
            if initial.backup_policy == "skip" and not accept_no_backup:
                raise MigrationError("backup_confirmation_required", "Accept that original data may be unrecoverable.")
        if initial.backup_policy == "auto" and not initial.backup_available:
            raise MigrationError("backup_unsupported", "; ".join(initial.backup_reason))

    def _apply_locked(  # noqa: C901 -- Keep backup, adoption and revision advancement in order.
        self,
        connection: Connection | None,
        identity: BackendIdentity,
        guard: Callable[[], None],
        *,
        initial: MigrationPlan,
        manual_ref: str | None,
    ) -> MigrationResult:
        if connection is None:
            raise MigrationError("target_unavailable", "The maintenance connection is unavailable.")
        guard()
        self._assert_unchanged()
        if (
            self._inspect(
                connection,
                identity,
                backup_policy=initial.backup_policy,
                service=initial.service,
                shared_database=initial.shared_database,
            )
            != initial
        ):
            raise MigrationError("plan_changed", "The database changed before the maintenance lock was acquired.")
        journal = _Journal(self.evidence_directory, identity)
        previous = journal.read()
        if (
            not initial.revisions
            and not initial.adopt_baseline
            and not self._switch_references
            and self._vector_target is None
            and (previous is None or previous.state == "complete")
        ):
            # A completed migration can retain its run receipt after an
            # interrupted connection close. Acknowledgement still requires
            # the lock and full schema/data reinspection, but no new backup.
            guard()
            return MigrationResult(
                revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope
            )
        provider = self.backup_factory(connection, identity, journal.path.parent / "backups")
        evidence = self._prepare_evidence(initial, journal, provider, manual_ref=manual_ref)
        guard()
        self._assert_unchanged()
        definitions = {}
        inventory = mysql_inventory(connection, definitions=definitions)
        if initial.native_ddl_digest is not None:
            observed, operations = self._operations(
                connection, definitions, inventory, initial.source_revision, evidence
            )
            if self._ddl_digest(observed, operations) != initial.native_ddl_digest:
                raise MigrationError("plan_changed", "The reviewed DDL changed during backup.")
        if self.schema.fingerprint(inventory) != initial.schema_fingerprint:
            raise MigrationError("plan_changed", "The source schema changed during backup.")
        if initial.compatibility_steps:
            from . import historical, mysql_compatibility

            if historical.checksum() != initial.compatibility_checksum:
                raise MigrationError("plan_changed", "The historical conversion definitions changed.")
            mysql_compatibility.apply(
                connection,
                self.schema,
                self.configuration,
                journal,
                evidence,
                guard,
                embedding_factory=self.embedding_factory,
            )
            evidence.compatibility_complete = True
            evidence.compatibility_pending = None
            journal.write(evidence)
        if not self._initializing(initial.source_revision, evidence):
            self.bundle.domains.preflight(
                connection, initial.source_revision, backend=identity.product, configuration=self._domain_configuration
            )
        config = self._config(connection)
        if initial.adopt_baseline:
            self._adopt(connection, config, journal, evidence, initial.source_revision, guard)
        current = initial.source_revision
        if current is None and self.bundle.head in self.schema.native_resources:
            self._initialize(connection, config, journal, evidence, guard)
            current = self.bundle.head
        for target in self.bundle.pending(current):
            # An interrupted prior run can have committed Alembic's version row
            # before saving the journal. Normalize that observed head first.
            evidence.last_revision = current
            if evidence.native and evidence.native.revision != target:
                evidence.native_history[evidence.native.revision] = evidence.native
                evidence.native = None
            evidence.pending_revision = target
            if target not in self.schema.native_resources:
                journal.write(evidence)
            self._upgrade(connection, config, current, target, guard, journal, evidence)
            evidence.last_revision = target
            evidence.pending_revision = None
            evidence.release_checksums[target] = self.checksums[target]
            journal.write(evidence)
            current = target
        if self._switch_references:
            # The revision is already current. Use the same ordered operations and
            # per-statement journal as an upgrade, without touching the version row.
            self._execute_native(connection, current, self.bundle.head, journal, evidence, guard)
        if self._vector_target is not None:
            from .vector_enablement import NativeVectorEnablement

            transition = evidence.embedding_enablement
            if transition is None:
                raise MigrationError("recovery_required", "Vector enablement has no recorded intent.")
            transition["source_release_checksums"] = dict(evidence.release_checksums)
            transition["ddl_started"] = True
            journal.write(evidence)
            target = self._vector_target
            NativeVectorEnablement(
                target,
                embedded_code=self.configuration.get("embedded_code_enabled", False),
                logical_references=self.schema.logical_references,
            ).apply(connection, guard)
            self._vector_target = None
            self._load_bundle(target)
        self.schema.verify(mysql_inventory(connection), self.bundle.head)
        self.schema.validate_data(connection, self.bundle.head)
        self.bundle.domains.validate(
            connection, self.bundle.head, backend=identity.product, configuration=self._domain_configuration
        )
        guard()
        evidence.state = "complete"
        evidence.last_revision = self.bundle.head
        evidence.pending_revision = None
        evidence.adopting = False
        evidence.release_checksums = self.checksums.copy()
        if evidence.embedding_enablement is not None:
            evidence.embedding_enablement["completed"] = True
        journal.write(evidence)
        if evidence.backup_state == "pending":
            raise MigrationError("backup_required", "The backup decision has not completed.")
        return MigrationResult(
            revision=self.bundle.head,
            changed=True,
            readiness_scope=self.bundle.readiness_scope,
            backup_state=evidence.backup_state,
            backup_ref=evidence.backup.location if evidence.backup else evidence.manual_ref,
        )

    def _adopt(
        self,
        connection: Connection,
        config: Config,
        journal: _Journal,
        evidence: _Evidence,
        revision: str | None,
        guard: Callable[[], None],
    ) -> None:
        if revision is None:
            raise MigrationError("unknown_baseline", "Cannot stamp an unidentified baseline.")
        self.schema.verify(mysql_inventory(connection), revision)
        evidence.adopting = True
        journal.write(evidence)
        connection.commit()
        guard()
        connection.exec_driver_sql("START TRANSACTION")
        with ALEMBIC_CONTEXT_LOCK:
            command.stamp(config, revision)
        connection.commit()
        guard()
        evidence.adopting = False
        journal.write(evidence)

    def _ddl_digest(self, observed, operations):
        return digest([observed, [op.checksum for op in operations], self.reviewed_sql])

    def _operations(self, connection, definitions, inventory, current, evidence):
        observed = {}
        database = connection.exec_driver_sql("SELECT DATABASE()").scalar_one() if connection is not None else ""
        progress = evidence.native if evidence is not None and evidence.state == "active" else None
        for name, ddl in definitions.items():
            observed[name] = Table.reflect(ddl, database).fingerprint()
        if progress is not None:
            progress.reconcile(observed)
            if (
                not self._switch_references
                and progress.revision == current
                and progress.completed == len(progress.operations)
            ):
                progress = None
        offset = progress.completed if progress is not None else 0
        if current is None:
            if inventory["views"] or inventory["triggers"]:
                raise MigrationError("recovery_required", "Unexpected views or triggers during initialization.")
            operations = fresh_operations(self.schema, self.reviewed_sql)[offset:]
        elif self._switch_references or self.bundle.pending(current):
            if self._switch_references:
                revision = self.bundle.head
                start = self.schema.logical_position(inventory)
            else:
                recovery = self.schema.recovery(inventory, current)
                revision = recovery.revision
                start = len(self.schema.statements(revision)) - len(recovery.pending_statements)
            reviewed = None
            if self.reviewed_sql is not None:
                reviewed = self.reviewed_sql.rstrip().removesuffix(";").split(";\n\n")
                reviewed = reviewed[offset:]
            operations = upgrade_operations(
                self.schema,
                revision,
                definitions,
                database,
                start,
                reviewed=reviewed,
            )
        else:
            operations = []
        if (
            progress is not None
            and tuple(op.checksum for op in operations) != progress.operations[progress.completed :]
        ):
            raise MigrationError("recovery_required", "Remaining DDL does not match the original maintenance intent.")
        return observed, operations

    def _execute_native(self, connection, source, target, journal, evidence, guard):
        definitions = {}
        inventory = mysql_inventory(connection, definitions=definitions)
        observed, operations = self._operations(connection, definitions, inventory, source, evidence)
        if evidence.native is None:
            evidence.native = _NativeProgress(
                revision=target,
                initializing=source is None,
                tables=observed,
                operations=tuple(op.checksum for op in operations),
                external=self.external_ddl is not None,
            )
        progress = evidence.native
        if progress.external != (self.external_ddl is not None):
            raise MigrationError("recovery_required", "Use the original DDL execution mode.")
        journal.write(evidence)
        database = connection.exec_driver_sql("SELECT DATABASE()").scalar_one()
        for operation in operations:
            guard()
            if progress.tables.get(operation.table) != operation.before:
                raise MigrationError("recovery_required", "The native DDL precondition changed.")
            progress.pending = {operation.table: operation.after}
            journal.write(evidence)
            guard()
            if self.external_ddl is not None:
                write_ddl(self.external_ddl, (operation.sql,))
                raise _ExternalDDLRequested
            execute_registered_ddl(connection, operation.sql)
            guard()
            ddl = connection.exec_driver_sql("SHOW CREATE TABLE " + _quote(operation.table)).one()[1]
            actual = Table.reflect(ddl, database).fingerprint()
            if actual != operation.after:
                raise MigrationError("recovery_required", f"Unexpected native DDL result for {operation.table}.")
            progress.tables[operation.table] = actual
            progress.completed += 1
            progress.pending = None
            journal.write(evidence)
        definitions = {}
        self.schema.verify(mysql_inventory(connection, definitions=definitions), target)
        progress.reconcile({name: Table.reflect(ddl, database).fingerprint() for name, ddl in definitions.items()})

    def _initialize(self, connection, config, journal, evidence, guard):
        target = self.bundle.head
        evidence.pending_revision = target
        self._execute_native(connection, None, target, journal, evidence, guard)
        connection.commit()
        guard()
        connection.exec_driver_sql("START TRANSACTION")
        try:
            seed(connection, self.schema, self.configuration)
            self.schema.validate_data(connection, target)
            self.bundle.domains.validate(
                connection, target, backend=self.connections.config.kind, configuration=self.configuration
            )
            guard()
            with ALEMBIC_CONTEXT_LOCK:
                command.stamp(config, target)
            guard()
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        guard()

    def _upgrade(
        self,
        connection: Connection,
        config: Config,
        source: str | None,
        target: str,
        guard: Callable[[], None],
        journal: _Journal,
        evidence: _Evidence,
    ) -> None:
        def upgrade(revision: str) -> None:
            if revision != target:
                raise MigrationError("invalid_bundle", "Alembic selected an unexpected migration revision.")
            guard()
            recovery = self.schema.recovery(mysql_inventory(connection), source)
            if recovery.revision != revision:
                raise MigrationError("recovery_required", "The stored intent does not match the schema transition.")
            if revision in self.schema.native_resources:
                self._execute_native(connection, source, revision, journal, evidence, guard)
            for statement in () if revision in self.schema.native_resources else recovery.pending_statements:
                guard()
                self.schema.execute(connection, statement, self._domain_configuration, revision=revision)
                # DDL may already have committed; rollback cannot undo it.
                guard()
                self.schema.recovery(mysql_inventory(connection), source)
            self.schema.verify(mysql_inventory(connection), revision)
            self.bundle.domains.apply(
                connection,
                revision,
                backend=self.connections.config.kind,
                configuration=self._domain_configuration,
                guard=guard,
            )
            self.schema.validate_data(connection, revision)
            self.bundle.domains.validate(
                connection, revision, backend=self.connections.config.kind, configuration=self._domain_configuration
            )
            guard()

        config.attributes["execute_revision"] = upgrade
        connection.commit()
        guard()
        connection.exec_driver_sql("START TRANSACTION")
        with ALEMBIC_CONTEXT_LOCK:
            command.upgrade(config, target)
        connection.commit()
        guard()
        self.schema.verify(mysql_inventory(connection), target)

    def _config(self, connection: Connection) -> Config:
        config = Config()
        config.set_main_option("script_location", self._snapshot.name.replace("%", "%%"))
        config.attributes["connection"] = connection
        return config

    def _inspect(  # noqa: C901 -- Keep ordered admission checks with their operation.
        self,
        connection: Connection | None,
        identity: BackendIdentity,
        *,
        backup_policy: BackupPolicy,
        service: dict[str, Any] | None = None,
        shared_database: bool = False,
    ) -> MigrationPlan:
        if backup_policy not in {"auto", "manual", "skip"}:
            raise MigrationError("invalid_backup_policy", "Choose auto, manual or skip.")
        if self.bundle.readiness_scope == "server":
            require_completed_domain_maintenance(self.evidence_directory, identity)
        journal = _Journal(self.evidence_directory, identity)
        evidence = journal.read()
        compatibility_steps: tuple[str, ...] = ()
        self._compatibility_objects = ()
        self.review_sql = ()
        definitions: dict[str, str] = {}
        inventory = (
            mysql_inventory(connection, definitions=definitions)
            if connection is not None
            else {"tables": {}, "views": [], "triggers": []}
        )
        initialized, current = (
            read_revision(connection, inventory, revisions=self.sources.revisions)
            if connection is not None
            else (False, None)
        )
        selected = self.sources.select(
            evidence=evidence.model_dump() if evidence is not None else None,
            revision=current,
            initialized=initialized,
            inventory=inventory,
            embedded_code=self.configuration.get("embedded_code_enabled", False),
        )
        selected.assert_unchanged()
        self._vector_target = None
        self._switch_references = False
        enablement_ddl = bool(
            evidence
            and evidence.embedding_enablement
            and evidence.embedding_enablement.get("ddl_started")
            and not evidence.embedding_enablement["completed"]
        )
        # An active revision can have committed the profile table's DDL without
        # its declaration row. Resume that registered revision unless the journal
        # records a separate enablement transition.
        if (
            initialized
            and connection is not None
            and selected.readiness_scope == "server"
            and (evidence is None or evidence.state == "complete" or evidence.embedding_enablement is not None)
        ):
            from .vector_enablement import full_text_bundle
            from .vector_profile import read_embedding_profile, require_matching_embedding_profile

            configured = None if selected.vector_profile is None else selected.vector_profile.profile
            stored = None
            declaration = "pc_server_storage_profile" in inventory["tables"]
            if declaration and not (
                enablement_ddl
                and not connection.exec_driver_sql("SELECT 1 FROM pc_server_storage_profile LIMIT 1").first()
            ):
                stored = read_embedding_profile(connection)
            if configured is not None and (stored is None or enablement_ddl):
                if stored is not None:
                    require_matching_embedding_profile(stored, configured)
                self._vector_target = selected
                selected = full_text_bundle(selected)
            else:
                require_matching_embedding_profile(stored, configured)
        if selected is not self.bundle:
            self._load_bundle(selected)
        if (
            connection is not None
            and evidence is not None
            and evidence.state == "complete"
            and self.bundle.vector_profile is not None
        ):
            # Revision checksums bind the embedding space as well as resources.
            # Diagnose configuration drift first, but leave partial DDL/domain
            # recovery to its original evidence: its declaration may be unseeded.
            self.bundle.vector_profile.verify_declaration(connection, required=False)
        self._validate_evidence(evidence)
        backend = identity.product
        if (
            self.bundle.readiness_scope != "server"
            and not initialized
            and (backend == "seekdb" or backend == "oceanbase")
        ):
            source = recognize_mysql_server_baseline(inventory, backend=backend)
            if source is not None:
                raise MigrationError(
                    "server_migration_unavailable",
                    f"The complete {source.release} Server schema is recognized, but its full upgrade is unavailable.",
                )
        if enablement_ddl:
            from .vector_enablement import NativeVectorEnablement

            if self._vector_target is None or current != self.bundle.head:
                raise MigrationError(
                    "recovery_required", "Enablement DDL requires its original target and current schema."
                )
            NativeVectorEnablement(
                self._vector_target,
                embedded_code=self.configuration.get("embedded_code_enabled", False),
                logical_references=self.schema.logical_references,
            ).position(inventory)
            adopt = False
        elif initialized and current == self.bundle.head and self.schema.logical_start is not None:
            self._switch_references = self._reference_switch_required(inventory, evidence)
            adopt = False
        elif evidence is not None and not evidence.compatibility_complete:
            from .mysql_compatibility import validate_resume

            validate_resume(inventory, evidence, self.schema)
            if initialized:
                raise MigrationError("recovery_required", "Historical conversion must finish before revision adoption.")
            current, adopt = evidence.source_revision, True
            compatibility_steps = evidence.compatibility_steps
        else:
            try:
                current, adopt = self._recognize_source(inventory, initialized, current, evidence)
            except MigrationError as error:
                if (
                    error.code != "unknown_baseline"
                    or initialized
                    or connection is None
                    or self.bundle.readiness_scope != "server"
                ):
                    raise
                from .mysql_compatibility import select_source

                selected = select_source(
                    connection,
                    (self.sources.default, *self.sources.sources),
                    embedded_code=self.configuration.get("embedded_code_enabled", False),
                )
                if selected is None:
                    raise
                bundle, current = selected
                if bundle is not self.bundle:
                    self._load_bundle(bundle)
                adopt = True
            if adopt and connection is not None and self.bundle.readiness_scope == "server":
                from .mysql_compatibility import steps

                compatibility_steps = steps(connection, self.schema)
        if compatibility_steps:
            self._compatibility_objects = tuple(sorted(inventory["tables"]))
        if initialized and (self.bundle.pending(current) or self._vector_target is not None) and evidence is None:
            raise MigrationError("recovery_required", "The original external maintenance evidence is missing.")
        self._validate_position(evidence, current)
        native_digest = None
        pending = self.bundle.pending(current)
        if not compatibility_steps and current and pending and not (evidence and evidence.pending_revision):
            self.schema.preflight_extensions(inventory, current)
        if self._vector_target is not None and (self.reviewed_sql is not None or self.external_ddl is not None):
            raise MigrationError(
                "invalid_review", "First-time vector enablement requires a separate managed operation."
            )
        if (
            not compatibility_steps
            and not enablement_ddl
            and (
                self._switch_references
                or (current is None and self.bundle.head in self.schema.native_resources)
                or (pending and pending[0] in self.schema.native_resources)
                or (evidence and evidence.state == "active" and evidence.native and not pending)
            )
        ):
            observed, operations = self._operations(connection, definitions, inventory, current, evidence)
            # First-time enablement issues additional DDL after the revision.
            # Never offer an incomplete SQL document for review.
            if self._vector_target is None:
                self.review_sql = tuple(op.sql for op in operations)
            native_digest = self._ddl_digest(observed, operations)
        if self.reviewed_sql is not None and current is not None and pending and native_digest is None:
            raise MigrationError("invalid_review", "Existing tables must be extended separately before planning.")
        if connection is not None and current is not None and not compatibility_steps and not enablement_ddl:
            self.schema.validate_data(connection, current)
            if evidence is None or evidence.pending_revision is None:
                self.bundle.domains.validate(
                    connection, current, backend=identity.product, configuration=self._domain_configuration
                )
        domain_steps = self.bundle.domains.pending(current, identity.product)
        # A recognized first-revision DDL prefix may not contain its seed data
        # yet. The revision executor checks each domain step after its registered
        # schema completes, before domain work or that revision's advancement.
        if (
            connection is not None
            and not compatibility_steps
            and not enablement_ddl
            and not self._initializing(current, evidence)
        ):
            self.bundle.domains.preflight(
                connection, current, backend=identity.product, configuration=self._domain_configuration
            )
        fingerprint = self.schema.fingerprint(inventory)
        state = (
            "migration_required"
            if pending or adopt or self._vector_target is not None or self._switch_references
            else "ready"
        )
        if not initialized and current is None:
            state = "uninitialized"
        if evidence and evidence.state != "complete":
            state = "recovery_required"
            if (
                evidence.backup_policy != backup_policy
                and backup_policy == "auto"
                and not (
                    evidence.state == "preparing"
                    and evidence.backup_state == "pending"
                    and evidence.source_fingerprint == fingerprint
                )
            ):
                raise MigrationError(
                    "recovery_required", "Do not create an automatic backup of partially migrated state."
                )
        available, reasons = self._backup_availability(
            connection, identity, journal, evidence, current, backup_policy=backup_policy, ready=state == "ready"
        )
        coordination = self.connections.coordination(identity)
        if coordination.get("pending_run_id"):
            state = "recovery_required"
        fields = {
            "database_id": identity.database_id,
            "source_revision": current,
            "target_revision": self.bundle.head,
            "readiness_scope": self.bundle.readiness_scope,
            "schema_fingerprint": fingerprint,
            "bundle_checksum": self.checksum,
            "configuration_digest": self.configuration_digest,
            "state": state,
            "revisions": self.bundle.pending(current),
            "domain_steps": tuple(step.id for step in domain_steps)
            + (("embedding_enablement",) if self._vector_target is not None else ())
            + (("logical_references",) if self._switch_references else ()),
            "domain_validators": self.bundle.domains.readiness.get(self.bundle.head, ()),
            "adopt_baseline": adopt,
            "backup_policy": backup_policy,
            "backup_available": available,
            "backup_reason": reasons,
            "affected_objects": self.schema.affected_objects,
            "retained_objects": self.bundle.retained_objects,
            "service": service,
            "shared_database": shared_database,
            "coordination": coordination,
        }
        if native_digest is not None:
            fields["native_ddl_digest"] = native_digest
            if current is None:
                fields["revisions"] = (self.bundle.head,)
                fields["domain_steps"] = ("initialize_server",)
        if compatibility_steps:
            from .historical import checksum

            fields["compatibility_steps"] = compatibility_steps
            fields["compatibility_checksum"] = checksum()
            fields["affected_objects"] = tuple(
                sorted(set(self.bundle.affected_objects) | set(self._compatibility_objects))
            )
        return MigrationPlan.model_validate({"plan_id": digest(fields), **fields})

    def _reference_switch_required(self, inventory, evidence: _Evidence | None) -> bool:
        """Admit a complete native layout or a journaled prefix of the one-way conversion."""
        head = self.bundle.head
        position = self.schema.logical_position(inventory)
        if position == len(self.schema.statements(head)):
            # A committed last DROP can be ahead of its journal. Reconcile it
            # before marking this maintenance window complete.
            if evidence and evidence.state == "complete" and not evidence.logical_references:
                raise MigrationError("recovery_required", "Logical storage differs from the completed native layout.")
            return bool(
                evidence and evidence.state == "active" and evidence.source_revision == head and evidence.native
            )
        if self._vector_target is not None:
            raise MigrationError(
                "unsupported_upgrade_configuration",
                "Switch foreign keys before enabling vector storage in a separate operation.",
            )
        if evidence is None:
            raise MigrationError("recovery_required", "Switching foreign keys needs the original maintenance evidence.")
        if evidence.state == "complete":
            if evidence.logical_references or position != self.schema.logical_start:
                raise MigrationError("recovery_required", "Partial foreign key changes require their original intent.")
        elif (
            evidence.source_revision != head
            or not evidence.logical_references
            or (position != self.schema.logical_start and evidence.native is None)
        ):
            raise MigrationError("recovery_required", "Resume the original foreign key migration.")
        return True

    def _initializing(self, current: str | None, evidence: _Evidence | None) -> bool:
        return (
            current is None
            and evidence is not None
            and evidence.state == "active"
            and (
                evidence.pending_revision == self.bundle.revisions[0]
                or (evidence.native is not None and evidence.native.initializing)
            )
        )

    def verify_completed_evidence(self, evidence: _Evidence, revision: str) -> None:
        """Check shared maintenance history without requiring domain readiness.

        A registered partial operation may repair its own domain, but cannot
        replace full migration evidence or bypass released execution checksums.
        """
        self._assert_unchanged()
        if evidence.state != "complete":
            raise MigrationError("recovery_required", "Complete the original full Server maintenance first.")
        self._validate_evidence(evidence)
        self._validate_position(evidence, revision)

    def _validate_release_history(self, evidence: _Evidence) -> None:
        if evidence.embedding_enablement is not None:
            from .vector_enablement import full_text_bundle

            transition = evidence.embedding_enablement
            target = self._vector_target or self.bundle
            if target.vector_profile is None or transition[
                "target_profile"
            ] != target.vector_profile.profile.model_dump(mode="json"):
                raise MigrationError("embedding_profile_mismatch", "The enablement target differs from configuration.")
            source_checksums = self._release_checksums_for(full_text_bundle(target))
            verify_release_checksums(transition["source_release_checksums"], source_checksums)
            verify_release_checksums(
                evidence.release_checksums, self.checksums if transition["completed"] else source_checksums
            )
        else:
            verify_release_checksums(evidence.release_checksums, self.checksums)

    def _validate_evidence(self, evidence: _Evidence | None) -> None:
        if evidence is None:
            return
        if not evidence.compatibility_complete:
            from .historical import checksum

            if not evidence.compatibility_steps or evidence.compatibility_checksum != checksum():
                raise MigrationError("recovery_required", "Keep the original historical conversion definitions.")
        self._validate_release_history(evidence)
        if evidence.state == "complete" and evidence.logical_references and not self.schema.logical_references:
            raise MigrationError(
                "incompatible_schema", "Automatic restoration of physical foreign keys is unsupported."
            )
        if evidence.state != "complete" and (
            evidence.bundle_checksum != self.checksum or evidence.configuration_digest != self.configuration_digest
        ):
            raise MigrationError("recovery_required", "Keep the original migration resources and configuration.")
        for revision in (evidence.source_revision, evidence.last_revision, evidence.pending_revision):
            if revision is not None and revision not in self.checksums:
                raise MigrationError("recovery_required", "The maintenance evidence contains an unknown revision.")
        if (
            evidence.pending_revision is not None
            and (self.bundle.pending(evidence.last_revision)[:1] != (evidence.pending_revision,))
            and not (
                evidence.native
                and evidence.native.initializing
                and evidence.source_revision is None
                and evidence.pending_revision == evidence.native.revision == self.bundle.head
            )
        ):
            raise MigrationError("recovery_required", "The pending revision is not the next registered migration.")
        if evidence.state == "complete" and (evidence.pending_revision is not None or evidence.adopting):
            raise MigrationError("recovery_required", "Completed maintenance evidence still records unfinished work.")

    def _validate_position(self, evidence: _Evidence | None, current: str | None) -> None:
        if evidence is None:
            return
        if evidence.state == "complete":
            if current != evidence.last_revision:
                raise MigrationError("recovery_required", "The database differs from its completed maintenance record.")
        elif current not in {evidence.last_revision, evidence.pending_revision}:
            raise MigrationError("recovery_required", "The database head is outside the stored migration intent.")

    def _recognize_source(  # noqa: C901 -- Distinguish a registered baseline from an interrupted initialization.
        self,
        inventory: dict[str, Any],
        initialized: bool,
        current: str | None,
        evidence: _Evidence | None,
    ) -> tuple[str | None, bool]:
        if current is None and self.bundle.head in self.schema.native_resources:
            if evidence and evidence.state == "active" and evidence.native and evidence.native.initializing:
                return None, False
            if initialized and not (evidence and evidence.adopting):
                raise MigrationError(
                    "recovery_required", "An unversioned control table requires initialization evidence."
                )
        if not initialized:
            try:
                current = self.schema.identify(inventory)
            except MigrationError as error:
                raise MigrationError(
                    "unknown_baseline", "Schema is not a registered baseline; no changes were made."
                ) from error
            if current is not None and current not in set(self.bundle.baselines.values()):
                raise MigrationError(
                    "unknown_baseline", "This unversioned layout is not a registered adoption baseline."
                )
            return current, current is not None
        if evidence and evidence.adopting and current is None:
            current = evidence.source_revision
            if current is None:
                raise MigrationError("recovery_required", "The adoption intent has no source revision.")
            self.schema.verify(inventory, current)
            return current, True
        try:
            self.schema.verify(inventory, current)
        except MigrationError:
            if not evidence or evidence.state != "active" or evidence.pending_revision is None:
                self.schema.check_local_extensions(inventory, current)
                raise MigrationError("recovery_required", "Partial DDL requires the original durable intent.") from None
            recovery = self.schema.recovery(inventory, current)
            if recovery.revision != evidence.pending_revision:
                raise MigrationError(
                    "recovery_required", "Partial DDL does not match the stored migration intent."
                ) from None
        return current, False

    def _backup_availability(
        self,
        connection: Connection | None,
        identity: BackendIdentity,
        journal: _Journal,
        evidence: _Evidence | None,
        current: str | None,
        *,
        backup_policy: BackupPolicy,
        ready: bool,
    ) -> tuple[bool, tuple[str, ...]]:
        if backup_policy != "auto" or ready or connection is None or current is None:
            return True, ()
        active = evidence if evidence and evidence.state != "complete" else None
        if active and active.backup_state == "not_required":
            return True, ()
        provider = self.backup_factory(connection, identity, journal.path.parent / "backups")
        if active and active.backup:
            available = provider.inspect_backup(active.backup).state == "completed"
            return available, () if available else ("The original automatic recovery point is unavailable.",)
        capability = provider.capabilities(self._backup_context(identity.database_id, current, "preview"))
        if capability.available and capability.method == "fork_table":
            return False, (
                "This executor has no accepted inventory and recovery workflow for same-database Fork tables.",
            )
        return capability.available, capability.reasons

    def _backup_context(self, database_id: str, revision: str | None, window: str) -> BackupContext:
        return BackupContext(
            database_id=database_id,
            source_revision=revision,
            bundle_checksum=self.checksum,
            maintenance_window_id=window,
            objects=self._compatibility_objects or self.schema.affected_objects,
            writers_stopped=True,
        )

    def _prepare_evidence(
        self, plan: MigrationPlan, journal: _Journal, provider: BackupProvider, *, manual_ref: str | None
    ) -> _Evidence:
        previous = journal.read()
        if previous and previous.state != "complete":
            if self._reuse_evidence(previous, plan, journal, provider, manual_ref=manual_ref):
                return previous
            if previous.source_fingerprint != plan.schema_fingerprint:
                raise MigrationError("backup_required", "Do not replace the original backup after schema changes.")
            evidence = previous
        else:
            evidence = _Evidence(
                state="preparing",
                database_id=plan.database_id,
                source_revision=plan.source_revision,
                logical_references=self.schema.logical_references,
                source_fingerprint=plan.schema_fingerprint,
                bundle_checksum=self.checksum,
                configuration_digest=self.configuration_digest,
                last_revision=plan.source_revision,
                maintenance_window_id=uuid4().hex,
                backup_policy=plan.backup_policy,
                backup_state="pending",
                release_checksums=previous.release_checksums.copy() if previous else {},
                embedding_enablement=previous.embedding_enablement if previous else None,
                compatibility_steps=plan.compatibility_steps,
                compatibility_checksum=plan.compatibility_checksum,
                compatibility_fingerprint=plan.schema_fingerprint if plan.compatibility_steps else None,
                compatibility_complete=not bool(plan.compatibility_steps),
            )
        if self._vector_target is not None and evidence.embedding_enablement is None:
            evidence.embedding_enablement = {
                "target_profile": self.configuration["embedding_profile"],
                "source_release_checksums": dict(evidence.release_checksums),
                "completed": False,
                "ddl_started": False,
            }
        journal.write(evidence)
        if evidence.source_revision is None:
            evidence.backup_state = "not_required"
        elif plan.backup_policy == "auto":
            ref = provider.create_backup(
                self._backup_context(plan.database_id, evidence.source_revision, evidence.maintenance_window_id)
            )
            if provider.inspect_backup(ref).state != "completed":
                raise MigrationError("backup_failed", "The native recovery point did not pass provider inspection.")
            evidence.backup = ref
            evidence.backup_state = "completed"
        elif plan.backup_policy == "manual":
            evidence.backup_state = "user_confirmed"
            evidence.manual_ref = manual_ref
        else:
            evidence.backup_state = "skipped"
        evidence.state = "active"
        journal.write(evidence)
        return evidence

    @staticmethod
    def _reuse_evidence(
        previous: _Evidence,
        plan: MigrationPlan,
        journal: _Journal,
        provider: BackupProvider,
        *,
        manual_ref: str | None,
    ) -> bool:
        if previous.backup_policy != plan.backup_policy:
            previous.backup_history.append({
                key: previous.model_dump(mode="json")[key]
                for key in ("backup_policy", "backup_state", "backup", "manual_ref")
            })
            previous.backup_policy = plan.backup_policy
            previous.backup = None
            previous.manual_ref = manual_ref if plan.backup_policy == "manual" else None
            if plan.backup_policy == "auto":
                return False
            previous.backup_state = "user_confirmed" if plan.backup_policy == "manual" else "skipped"
            previous.state = "active"
            journal.write(previous)
            return True
        if previous.backup_state == "completed":
            if previous.backup is None or provider.inspect_backup(previous.backup).state != "completed":
                raise MigrationError("backup_required", "The original automatic recovery point is unavailable.")
            return True
        return previous.backup_state in {"user_confirmed", "skipped", "not_required"}


def _fork_provider(connection: Connection, identity: BackendIdentity, directory: Path) -> BackupProvider:
    # Engine feature versions are insufficient to claim a verified restoration
    # workflow. An adapter without release acceptance reports unavailable.
    return ForkBackupProvider(
        connection,
        database_name=identity.database_name,
        expected_product="seekdb" if identity.product == "seekdb" else "oceanbase_ai",
        directory=directory,
    )
