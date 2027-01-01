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

import asyncio
import hashlib
import json
import logging
import os
import socket
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, Literal
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from alembic.util.exc import CommandError
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.util import await_only

from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.seekdb import SeekDBConfig
from powercontext.builtin.persistence.vector_backfill_admission import (
    ensure_vector_backfill,
    needs_vector_backfill_state,
)

from .backup import BackupContext, BackupProvider, BackupRef, ForkBackupProvider
from .bundle import ALEMBIC_CONTEXT_LOCK, MigrationBundle
from .connections import BackendIdentity, MaintenanceConnections
from .domains import intent_flags_incomplete as _intent_flags_incomplete
from .models import MigrationError, MigrationPlan, MigrationResult, digest
from .mysql_schema import INDEX_WAIT_SECONDS as _INDEX_WAIT_SECONDS
from .mysql_schema import MySQLRecovery, MySQLSchema, addition_target, mysql_inventory, read_revision
from .mysql_schema import index_status as _index_status
from .server_baselines import recognize_mysql_server_baseline
from .sources import MigrationSources
from .sqlite import verify_release_checksums
from .vector_enablement import EmbeddingEnablement, NativeVectorEnablement, publish_profile

BackupPolicy = Literal["auto", "manual", "skip"]
BackupFactory = Callable[[Connection, BackendIdentity, Path], BackupProvider]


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


def _reviewed_additions(schema: MySQLSchema, revision: str) -> bool:
    # These frozen additions survive subsequent revisions. Identify the
    # unpublished changes by their objects, never authorize every draft.
    if revision in {"v1_4_1_005", "v1_6_0", "v1_6_3", "v1_6_4"}:
        return True
    reviewed = (
        "CREATE INDEX ix_pc_dream_operation_list ON pc_dream_runs ",
        "CREATE INDEX ix_pc_access_relationships_subject_resource ON pc_access_relationships ",
        "CREATE INDEX ix_pc_access_relationships_scope_binding ON pc_access_relationships ",
        "CREATE TABLE pc_vector_backfill_state ",
        "CREATE TABLE pc_gateway_epoch_admission ",
        "CREATE TABLE pc_gateway_conversations ",
    )
    statements = schema.statements(revision)
    return bool(statements) and all(sql.startswith(reviewed) for sql in statements)


class MySQLMigrationRunner:
    """Use one version table and a guard independent of the DDL connection.

    Startup recognizes the committed head and registered transition. Legacy
    offline jobs additionally require their external intent. In both paths,
    each callback verifies its target before Alembic advances version_num.
    """

    def __init__(
        self,
        connections: MaintenanceConnections,
        bundle: MigrationBundle,
        *,
        evidence_directory: Path | None,
        startup: bool = False,
        configuration: Mapping[str, Any] | None = None,
        backup_factory: BackupFactory | None = None,
        source_bundles: tuple[MigrationBundle, ...] = (),
        embedding_factory=None,
    ) -> None:
        self.connections = connections
        self.bundle = bundle
        self.sources = MigrationSources(bundle, source_bundles)
        self.embedding_factory = embedding_factory
        self._vector_target: MigrationBundle | None = None
        self._compatibility_objects: tuple[str, ...] = ()
        self.startup = startup
        self._inspected_identity: BackendIdentity | None = None
        self.inspected_target: tuple[object, ...] | None = None
        if evidence_directory is None and not startup:
            raise MigrationError("evidence_required", "Legacy maintenance requires an evidence directory.")
        self.evidence_directory = evidence_directory.expanduser().resolve() if evidence_directory is not None else None
        self.configuration = json.loads(json.dumps(configuration or {}))
        embedded_code = self.configuration.get("embedded_code_enabled", False)
        if embedded_code and connections.config.kind != "seekdb":
            raise MigrationError("unsupported_upgrade_configuration", "Embedded Code storage requires seekDB.")
        self.configuration_digest = digest(self.configuration)
        if connections.config.kind == "oceanbase" and not startup:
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
        self.schema = MySQLSchema(bundle, embedded_code=self.configuration.get("embedded_code_enabled", False))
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
        admission_only: bool = False,
    ) -> MigrationPlan:
        self._assert_unchanged()
        self._inspected_identity = None
        self.inspected_target = None

        def inspect(
            connection: Connection | None, identity: BackendIdentity, _guard: Callable[[], None]
        ) -> MigrationPlan:
            plan = self._inspect(
                connection,
                identity,
                backup_policy="skip" if self.startup else backup_policy,
                service=service,
                shared_database=shared_database,
                admission_only=admission_only,
            )
            self._inspected_identity = identity
            if self.startup and plan.state == "ready" and connection is not None:
                from .server_readiness import _connection_target

                self.inspected_target = _connection_target(connection, identity)
            return plan

        if isinstance(self.connections.config, SeekDBConfig) and not require_existing_database:
            return self.connections.run(inspect, allow_missing_database=True)
        if self.startup and admission_only:
            return self.connections.run(inspect, preflight=True)
        return self.connections.run(inspect)

    def verify(self) -> MigrationResult:
        def verify(
            connection: Connection | None, identity: BackendIdentity, _guard: Callable[[], None]
        ) -> MigrationResult:
            evidence = _Journal(self.evidence_directory, identity).read() if self.evidence_directory else None
            policy = evidence.backup_policy if evidence and evidence.state != "complete" else "auto"
            plan = self._inspect(connection, identity, backup_policy="skip" if self.startup else policy)
            if self.startup:
                plan.require_startup_profile()
            if plan.state != "ready":
                raise MigrationError(plan.state, "Check the target and run Server startup before verification.")
            return MigrationResult(
                revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope
            )

        self._assert_unchanged()
        return self.connections.run(verify)

    def upgrade_at_startup(self) -> None:
        """Recheck under one guard and commit each verified revision independently."""
        if not self.startup or self.bundle.readiness_scope != "server" or self._inspected_identity is None:
            raise MigrationError("unsupported_option", "Inspect the full Server target before startup migration.")
        from powercontext.service.startup_progress import report_startup

        from .server_readiness import _connection_target

        def upgrade(connection, identity, guard):
            self._startup_locked(connection, identity, guard)
            return _connection_target(connection, identity)

        report_startup("waiting_for_lock")
        self.inspected_target = self.connections.run_startup(upgrade, expected_identity=self._inspected_identity)

    def prepare_vectors(self) -> None:
        """Enable a configured profile explicitly on a current full-text Server database."""
        target = self.sources.default
        if not self.startup or target.readiness_scope != "server" or target.vector_profile is None:
            raise MigrationError("embedding_profile_mismatch", "Configure a Server embedding profile first.")

        def inspect(connection, identity, _guard):
            plan = self._inspect(connection, identity, backup_policy="skip", prepare_vectors=True)
            self._inspected_identity = identity
            return plan.state != "ready"

        self._assert_unchanged()
        if self.connections.run(inspect, preflight=True):
            self.connections.run_startup(
                partial(self._startup_locked, prepare_vectors=True), expected_identity=self._inspected_identity
            )

    def _startup_locked(
        self,
        connection: Connection | None,
        identity: BackendIdentity,
        guard: Callable[[], None],
        *,
        prepare_vectors: bool = False,
    ) -> None:
        from powercontext.service.startup_progress import report_startup

        report_startup("checking")
        if connection is None or identity != self._inspected_identity:
            raise MigrationError("target_identity_unavailable", "The inspected startup target changed.")
        guard()
        self._assert_unchanged()
        journal = _Journal(self.evidence_directory, identity) if self.evidence_directory is not None else None
        evidence = journal.read() if journal else None
        plan = self._inspect(connection, identity, backup_policy="skip", prepare_vectors=prepare_vectors)
        if plan.state == "ready":
            return
        if plan.state == "recovery_required" or plan.compatibility_steps:
            raise MigrationError(
                "recovery_required", "Complete the legacy conversion with its original release before startup."
            )
        if self._vector_target is not None and not prepare_vectors:
            raise MigrationError("embedding_profile_mismatch", "Check the registered embedding configuration.")
        current = plan.source_revision
        config = self._config(connection)
        if plan.adopt_baseline:
            if current is None:
                raise MigrationError("unknown_baseline", "Cannot adopt an unidentified baseline.")
            self._verify_revision(connection, mysql_inventory(connection), current, guard)
            connection.commit()
            guard()
            connection.exec_driver_sql("START TRANSACTION")
            with ALEMBIC_CONTEXT_LOCK:
                command.stamp(config, current)
            guard()
            connection.commit()
        for revision in plan.revisions:
            report_startup("applying", revision=current, applying=revision)
            logging.getLogger(__name__).info("Applying Server revision %s", revision)
            # Only a predecessor committed under this same guard rules out
            # an invisible first request from a previous owner.
            self._upgrade(connection, config, current, revision, guard, advanced_here=current != plan.source_revision)
            report_startup("committed", revision=revision)
            current = revision
        self._prepare_vector_state(connection, guard, plan, journal, evidence)
        guard()
        inventory = mysql_inventory(connection)
        if read_revision(connection, inventory, revisions=self.sources.revisions) != (True, self.bundle.head):
            raise MigrationError("verification_failed", "The committed Server revision is not the target.")
        self.schema.verify(inventory, self.bundle.head)
        guard()
        if journal and evidence and evidence.state == "active":
            self._complete_evidence(journal, evidence)

    def _prepare_vector_state(self, connection, guard, plan, journal, evidence):
        """Publish the profile and missing work together, after any nontransactional DDL."""
        target = self._vector_target
        profile = (target or self.bundle).backfill_profile
        # A revision upgrade registers its tasks in the version transaction.
        if profile is None or plan.revisions:
            return
        if target is not None:
            if evidence is not None and evidence.embedding_enablement is None:
                if journal.read() != evidence:
                    raise MigrationError("recovery_required", "The maintenance record changed during preparation.")
                evidence.state = "active"
                evidence.embedding_enablement = {
                    "target_profile": profile.model_dump(mode="json"),
                    "source_release_checksums": evidence.release_checksums.copy(),
                    "ddl_started": True,
                    "completed": False,
                }
                journal.write(evidence)
            NativeVectorEnablement(
                target, embedded_code=self.configuration.get("embedded_code_enabled", False)
            ).prepare_layout(connection, guard)
            self._vector_target = None
            self._load_bundle(target)
        connection.commit()
        guard()
        connection.exec_driver_sql("START TRANSACTION")
        self._lock_write(connection, self.bundle.head, guard)
        if (
            target is not None
            and not connection.exec_driver_sql("SELECT 1 FROM pc_server_storage_profile LIMIT 1").first()
        ):
            publish_profile(connection, profile)
        ensure_vector_backfill(connection, profile)
        if target is not None:
            self.schema.validate_data(connection, self.bundle.head)
            self.bundle.domains.validate(
                connection,
                self.bundle.head,
                backend=self.connections.config.kind,
                configuration=self._domain_configuration,
            )
        guard()
        connection.commit()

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
        return self.connections.run(
            lambda connection, identity, guard: self._apply_locked(
                connection, identity, guard, initial=initial, manual_ref=backup_ref
            ),
            writable=True,
        )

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
        if self.startup or self.evidence_directory is None:
            raise MigrationError("unsupported_option", "Startup cannot invoke offline maintenance.")
        journal = _Journal(self.evidence_directory, identity)
        previous = journal.read()
        if (
            not initial.revisions
            and not initial.adopt_baseline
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
        if self.schema.fingerprint(mysql_inventory(connection)) != initial.schema_fingerprint:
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
        for target in self.bundle.pending(current):
            # An interrupted prior run can have committed Alembic's version row
            # before saving the journal. Normalize that observed head first.
            evidence.last_revision = current
            evidence.pending_revision = target
            journal.write(evidence)
            self._upgrade(connection, config, current, target, guard)
            evidence.last_revision = target
            evidence.pending_revision = None
            evidence.release_checksums[target] = self.checksums[target]
            journal.write(evidence)
            current = target
        if self._vector_target is not None:
            transition = evidence.embedding_enablement
            if transition is None:
                raise MigrationError("recovery_required", "Vector enablement has no recorded intent.")
            transition["source_release_checksums"] = dict(evidence.release_checksums)
            transition["ddl_started"] = True
            journal.write(evidence)
            target = self._vector_target
            NativeVectorEnablement(target, embedded_code=self.configuration.get("embedded_code_enabled", False)).apply(
                connection, guard
            )
            self._vector_target = None
            self._load_bundle(target)
        inventory = mysql_inventory(connection)
        self.schema.verify(inventory, self.bundle.head)
        self.schema.validate_data(connection, self.bundle.head, inventory=inventory)
        self.bundle.domains.validate(
            connection, self.bundle.head, backend=identity.product, configuration=self._domain_configuration
        )
        guard()
        self._complete_evidence(journal, evidence)
        if evidence.backup_state == "pending":
            raise MigrationError("backup_required", "The backup decision has not completed.")
        return MigrationResult(
            revision=self.bundle.head,
            changed=True,
            readiness_scope=self.bundle.readiness_scope,
            backup_state=evidence.backup_state,
            backup_ref=evidence.backup.location if evidence.backup else evidence.manual_ref,
        )

    def _complete_evidence(self, journal: _Journal, evidence: _Evidence) -> None:
        if self.startup and journal.read() != evidence:
            raise MigrationError("recovery_required", "The maintenance record changed during startup.")
        evidence.state = "complete"
        evidence.last_revision = self.bundle.head
        evidence.pending_revision = None
        evidence.adopting = False
        evidence.release_checksums = self.checksums.copy()
        if evidence.embedding_enablement is not None:
            evidence.embedding_enablement["completed"] = True
        journal.write(evidence)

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

    def _verify_revision(
        self,
        connection: Connection,
        inventory: dict[str, Any],
        revision: str,
        guard: Callable[[], None],
        *,
        previous: str | None = None,
    ) -> None:
        self.schema.verify(inventory, revision)
        if self.startup:
            self.schema.verify_indexes(connection, revision, previous=previous, guard=guard)

    def _lock_write(self, connection, source, guard) -> None:
        if self.startup and self.connections.config.kind == "oceanbase":
            from .startup_guard import lock_revision

            lock_revision(connection, source)
            guard()

    def _upgrade(
        self,
        connection: Connection,
        config: Config,
        source: str | None,
        target: str,
        guard: Callable[[], None],
        *,
        advanced_here: bool = False,
    ) -> None:
        lock_write = partial(self._lock_write, connection, source, guard)

        def upgrade(revision: str) -> None:
            if revision != target:
                raise MigrationError("invalid_bundle", "Alembic selected an unexpected migration revision.")
            guard()
            inventory = mysql_inventory(connection)
            recovery = (
                self._startup_recovery(inventory, source, locked=True, advanced_here=advanced_here)
                if self.startup
                else self.schema.recovery(inventory, source)
            )
            if recovery.revision != revision:
                raise MigrationError("recovery_required", "The stored intent does not match the schema transition.")
            session = connection.connection

            def refresh(statement: str) -> dict[str, Any]:
                nonlocal inventory
                # External DDL is excluded by the maintenance window. The
                # verified guard and session must outlive every reused definition.
                if connection.invalidated or connection.connection is not session:
                    raise MigrationError("migration_lock_lost", "The migration session changed. Retry startup.")
                reuse = self.schema.reusable_tables(inventory, revision, statement) if self.startup else None
                inventory = mysql_inventory(connection, reuse=reuse)
                return inventory

            self._execute_statements(connection, source, recovery, guard, lock_write, refresh)
            final = mysql_inventory(connection)
            self._verify_revision(connection, final, revision, guard, previous=source)
            lock_write()
            if revision == self.bundle.head and self.bundle.backfill_profile is not None:
                ensure_vector_backfill(connection, self.bundle.backfill_profile)
            self.bundle.domains.apply(
                connection,
                revision,
                backend=self.connections.config.kind,
                configuration=self._domain_configuration,
                guard=guard,
            )
            # A domain operation can execute opaque Python and invalidate the layout.
            domain_work = any(step.revision == revision for step in self.bundle.domains.steps)
            self.schema.validate_data(connection, revision, inventory=None if domain_work else final)
            self.bundle.domains.validate(
                connection, revision, backend=self.connections.config.kind, configuration=self._domain_configuration
            )
            guard()
            lock_write()

        config.attributes["execute_revision"] = upgrade
        connection.commit()
        guard()
        connection.exec_driver_sql("START TRANSACTION")
        with ALEMBIC_CONTEXT_LOCK:
            command.upgrade(config, target)
        if self.startup:
            guard()
        connection.commit()
        guard()
        # Startup reads the committed head and verifies its layout together
        # in _startup_locked. Avoid a second SHOW CREATE for every table.
        if not self.startup or target != self.bundle.head:
            self.schema.verify(mysql_inventory(connection), target)

    def _execute_statements(
        self,
        connection: Connection,
        source: str | None,
        recovery: MySQLRecovery,
        guard: Callable[[], None],
        lock_write: Callable[[], None],
        refresh: Callable[[str], dict[str, Any]],
    ) -> None:
        revision = recovery.revision
        pending = recovery.pending_statements
        check_flags = self.startup and revision == "v1_6_3"
        # Indexes can survive an interruption. Their presence does not
        # certify the backfill. Replay only the frozen conditional update.
        if check_flags and self.schema.data_statements.isdisjoint(pending) and _intent_flags_incomplete(connection):
            (backfill,) = self.schema.data_statements.intersection(self.schema.statements(revision))
            pending = (backfill, *pending)
        shared = (
            self.startup and self.connections.config.kind == "oceanbase" and _reviewed_additions(self.schema, revision)
        )
        if shared:
            # A reflected index may still be building or being removed.
            pending = tuple(
                sql for sql in self.schema.statements(revision) if sql in pending or sql.startswith("CREATE INDEX ")
            )
        writing_data = False
        for statement in pending:
            guard()
            data = self.startup and statement in self.schema.data_statements
            if data and not writing_data:
                lock_write()
            elif writing_data and not data:
                # End the predecessor transaction before independent DDL.
                # Trailing DML stays atomic with Alembic's version update.
                connection.commit()
                guard()
            writing_data = data
            if shared and not data:
                self._ensure_addition(connection, source, recovery, statement, guard, lock_write, refresh)
                continue
            self.schema.execute(connection, statement, self._domain_configuration, revision=revision)
            if check_flags and data and _intent_flags_incomplete(connection):
                raise MigrationError("data_integrity_error", "Processing intent flags are inconsistent.")
            # DDL may already have committed; rollback cannot undo it.
            guard()
            if not data:
                self.schema.recovery(refresh(statement), source)

    def _ensure_addition(
        self,
        connection: Connection,
        source: str | None,
        recovery: MySQLRecovery,
        statement: str,
        guard: Callable[[], None],
        lock_write: Callable[[], None],
        refresh: Callable[[str], dict[str, Any]],
    ) -> None:
        """Recheck existing indexes and settle duplicates before advancing the revision."""
        table, kind, name = addition_target(statement)
        duplicate = {"tables": 1050, "columns": 1060, "indexes": 1061}[kind]
        # One normal dispatch, plus at most one replay for a column or ordinary
        # index. A previously observed index can only need the replacement.
        planned = statement in recovery.pending_statements
        replay = kind != "tables"
        deadline = monotonic() + _INDEX_WAIT_SECONDS
        while True:
            guard()
            lock_write()
            connection.commit()
            status = _index_status(connection, table, name) if kind == "indexes" else None
            if status in {None, "available"}:
                actual = self._startup_recovery(refresh(statement), source, locked=True)
                connection.rollback()  # end the inspection snapshot before independent DDL
                missing = statement in actual.pending_statements
                if not missing and (kind != "indexes" or status == "available"):
                    return
                if missing and status is None:
                    if not (planned or replay) or monotonic() >= deadline:
                        raise MigrationError("recovery_required", "The required database change is still missing.")
                    if planned:
                        planned = False
                    else:
                        replay = False
                    guard()
                    try:
                        self.schema.execute(
                            connection, statement, self._domain_configuration, revision=recovery.revision
                        )
                    except DBAPIError as error:
                        if error.connection_invalidated or mysql_error_code(error) != duplicate:
                            raise
                        connection.rollback()
                    continue
            # A build may disappear after cleanup. Never hold a transaction
            # during the wait or treat an unavailable index as successful.
            planned = False
            connection.rollback()
            if monotonic() >= deadline:
                raise MigrationError("recovery_required", "Index construction or cleanup is unresolved. Retry startup.")
            await_only(asyncio.sleep(0.25))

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
        prepare_vectors: bool = False,
        admission_only: bool = False,
    ) -> MigrationPlan:
        if backup_policy not in {"auto", "manual", "skip"}:
            raise MigrationError("invalid_backup_policy", "Choose auto, manual or skip.")
        if self.bundle.readiness_scope == "server" and self.evidence_directory is not None:
            require_completed_domain_maintenance(self.evidence_directory, identity)
        journal = _Journal(self.evidence_directory, identity) if self.evidence_directory is not None else None
        evidence = journal.read() if journal else None
        compatibility_steps: tuple[str, ...] = ()
        self._compatibility_objects = ()
        inventory = (
            mysql_inventory(connection) if connection is not None else {"tables": {}, "views": [], "triggers": []}
        )
        initialized, current = (
            read_revision(connection, inventory, revisions=self.sources.revisions)
            if connection is not None
            else (False, None)
        )
        enablement_ddl = bool(
            evidence
            and evidence.embedding_enablement
            and evidence.embedding_enablement.get("ddl_started")
            and not evidence.embedding_enablement["completed"]
        )
        if prepare_vectors:
            if connection is None or not initialized or current != self.sources.default.head:
                raise MigrationError(
                    "migration_required", "Upgrade the original Server configuration before enabling vectors."
                )
            # Standalone seekDB shares the embedded product name but uses the remote backfill guard.
            if self.connections.config.kind == "oceanbase":
                from powercontext.builtin.persistence.oceanbase.profile import supports_online_vector_backfill

                if not supports_online_vector_backfill(connection.exec_driver_sql("SELECT VERSION()").scalar_one()):
                    raise MigrationError(
                        "vector_backfill_unsupported", "This backend does not support online vector backfill."
                    )
        if (
            self.startup
            and evidence
            and evidence.state != "complete"
            and (
                evidence.state != "active"
                or current is None
                or not evidence.compatibility_complete
                or evidence.adopting
                or (prepare_vectors and (not enablement_ddl or evidence.pending_revision is not None))
                or (
                    not prepare_vectors
                    and evidence.embedding_enablement is not None
                    and not evidence.embedding_enablement["completed"]
                )
            )
        ):
            raise MigrationError(
                "recovery_required", "Check the original maintenance task and table mappings before startup."
            )
        embedded_code = self.configuration.get("embedded_code_enabled", False)
        if (
            self.startup
            and self.bundle.readiness_scope == "server"
            and initialized
            and current is None
            and evidence is None
            and connection is not None
        ):
            # Alembic can commit CREATE TABLE before the first stamp. Only a complete,
            # seeded baseline may re-enter adoption. Fresh DDL can precede the seed.
            baseline = self.sources.match_baseline(inventory, embedded_code=embedded_code)
            selected = baseline or self.sources.default
            if (
                baseline is not None
                and connection.exec_driver_sql(
                    "SELECT 1 FROM pc_artifact_processing_schema WHERE singleton=1 AND phase='complete'"
                ).first()
            ):
                initialized = False
            elif baseline is not None and baseline is not self.sources.default:
                raise MigrationError("recovery_required", "The historical source lacks its Processing declaration.")
        else:
            selected = self.sources.select(
                evidence=evidence.model_dump() if evidence is not None else None,
                revision=current,
                initialized=initialized,
                inventory=inventory,
                embedded_code=embedded_code,
            )
        selected.assert_unchanged()
        self._vector_target = None
        stored = None
        # An active revision can have committed the profile table's DDL without
        # its declaration row. Resume that registered revision unless the journal
        # records a separate enablement transition.
        if (
            initialized
            and connection is not None
            and selected.readiness_scope == "server"
            and (
                self.startup
                or evidence is None
                or evidence.state == "complete"
                or evidence.embedding_enablement is not None
            )
        ):
            from .vector_enablement import full_text_bundle
            from .vector_profile import read_embedding_profile, require_matching_embedding_profile

            configured = None if selected.vector_profile is None else selected.vector_profile.profile
            declaration = "pc_server_storage_profile" in inventory["tables"]
            # The vector baseline commits before the next revision seeds its
            # profile. _recognize_source validates the full DDL prefix below.
            vector_baseline = (
                self.startup
                and selected.vector_profile is not None
                and current == selected.vector_profile.source_revision
                and selected.vector_profile.mysql_tables().keys() <= inventory["tables"].keys()
            )
            if declaration and not (
                (enablement_ddl or vector_baseline or prepare_vectors)
                and not connection.exec_driver_sql("SELECT 1 FROM pc_server_storage_profile LIMIT 1").first()
            ):
                stored = read_embedding_profile(connection)
            if self.startup and (current is None or vector_baseline) and stored is None:
                pass
            elif configured is not None and (stored is None or enablement_ddl):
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
        if enablement_ddl or (prepare_vectors and self._vector_target is not None):
            if self._vector_target is None or current != self.bundle.head:
                raise MigrationError(
                    "recovery_required", "Enablement DDL requires its original target and current schema."
                )
            layout = NativeVectorEnablement(
                self._vector_target, embedded_code=self.configuration.get("embedded_code_enabled", False)
            )
            layout.position(inventory)
            if prepare_vectors and connection is not None and stored is None:
                layout.require_unpopulated(connection, inventory)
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
        if (
            not self.startup
            and initialized
            and (self.bundle.pending(current) or self._vector_target is not None)
            and evidence is None
        ):
            raise MigrationError("recovery_required", "The original external maintenance evidence is missing.")
        if not self.startup:
            self._validate_position(evidence, current)
        elif evidence and {evidence.source_revision, evidence.last_revision}.intersection(self.bundle.pending(current)):
            raise MigrationError("recovery_required", "The database predates its recorded migration.")
        if (
            admission_only
            and connection is not None
            and not compatibility_steps
            and not enablement_ddl
            and self.startup
            and initialized
            and current == self.bundle.head
            and self._vector_target is None
            and (not evidence or evidence.state == "complete")
        ):
            from .server_readiness import check_current_admission

            vector = self.bundle.vector_profile
            check_current_admission(connection, vector.profile if vector else None, self.configuration)
            self.schema.verify_fulltext_indexes(connection)
        elif connection is not None and current is not None and not compatibility_steps and not enablement_ddl:
            self.schema.validate_data(connection, current, inventory=inventory)
            if self.startup or evidence is None or evidence.pending_revision is None:
                self.bundle.domains.validate(
                    connection, current, backend=identity.product, configuration=self._domain_configuration
                )
            # Full verification and the locked recheck both see a head committed by a previous owner.
            if self.startup and current == self.bundle.head:
                self.schema.verify_indexes(connection, current)
        missing_tasks = (
            self.startup
            and initialized
            and current == self.bundle.head
            and self.bundle.backfill_profile is not None
            and needs_vector_backfill_state(connection, self.bundle.backfill_profile)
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
            if self.bundle.pending(current) or adopt or self._vector_target is not None or missing_tasks
            else "ready"
        )
        if not initialized and current is None:
            state = "uninitialized"
        if evidence and evidence.state != "complete":
            state = "migration_required" if self.startup else "recovery_required"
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
        available, reasons = (
            (True, ())
            if journal is None
            else self._backup_availability(
                connection, identity, journal, evidence, current, backup_policy=backup_policy, ready=state == "ready"
            )
        )
        coordination = (
            {"mode": "database-row"}
            if self.startup and identity.product == "oceanbase"
            else self.connections.coordination(identity)
        )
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
            + (("embedding_enablement",) if self._vector_target is not None else ()),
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
        if compatibility_steps:
            from .historical import checksum

            fields["compatibility_steps"] = compatibility_steps
            fields["compatibility_checksum"] = checksum()
            fields["affected_objects"] = tuple(
                sorted(set(self.bundle.affected_objects) | set(self._compatibility_objects))
            )
        return MigrationPlan.model_validate({"plan_id": digest(fields), **fields})

    def _initializing(self, current: str | None, evidence: _Evidence | None) -> bool:
        if self.startup:
            # Domain readers can see the startup lock table before any business tables exist.
            return current is None
        return (
            current is None
            and evidence is not None
            and evidence.state == "active"
            and evidence.pending_revision == self.bundle.revisions[0]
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
        # Startup leaves completed journals untouched. Domain maintenance checks
        # the live head separately and may accept a complete frozen prefix.
        last = evidence.last_revision
        if revision == self.bundle.head and last is not None and last != revision:
            prefix = set(self.bundle.revisions[: self.bundle.revisions.index(last) + 1])
            if evidence.release_checksums.keys() == prefix and (
                evidence.source_revision is None or evidence.source_revision in prefix
            ):
                return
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
        if (
            not self.startup
            and evidence.state != "complete"
            and (
                evidence.bundle_checksum != self.checksum or evidence.configuration_digest != self.configuration_digest
            )
        ):
            raise MigrationError("recovery_required", "Keep the original migration resources and configuration.")
        for revision in (evidence.source_revision, evidence.last_revision, evidence.pending_revision):
            if revision is not None and revision not in self.checksums:
                raise MigrationError("recovery_required", "The maintenance evidence contains an unknown revision.")
        if evidence.pending_revision is not None and (
            self.bundle.pending(evidence.last_revision)[:1] != (evidence.pending_revision,)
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

    def _startup_recovery(
        self, inventory: dict[str, Any], current: str | None, *, locked: bool, advanced_here: bool = False
    ) -> MySQLRecovery:
        # A new nullable column or ordinary index can be compatible with the
        # preceding revision. Always check the prefix, even if verify() passes.
        recovery = self.schema.recovery(inventory, current)
        statements = self.schema.statements(recovery.revision)
        at_start = recovery.pending_statements == statements
        if (
            current is None
            and at_start
            and (set(inventory["tables"]) - {"pc_schema_revision"} or inventory["views"] or inventory["triggers"])
        ):
            raise MigrationError("unknown_baseline", "An empty revision row cannot authorize a nonempty database.")
        if locked and self.connections.config.kind == "oceanbase" and recovery.pending_statements:
            if at_start and not advanced_here and (name := self.schema.transient_first_addition(recovery.revision)):
                raise MigrationError(
                    "recovery_required",
                    f"An earlier {recovery.revision} request may still create {name} after removal. "
                    "Keep writers stopped, isolate the previous writer and check for in-flight DDL. "
                    "If the revision remains incomplete, retrying startup will not resolve it. "
                    "Preserve the database and logs for DBA review. Do not replay DDL or edit the revision.",
                )
            if _reviewed_additions(self.schema, recovery.revision):
                # Extension tolerance must not hide conflicting or out-of-order
                # columns, indexes or tables owned by the pending revision.
                tables = inventory["tables"]
                for sql in recovery.pending_statements:
                    if sql in self.schema.data_statements:
                        continue
                    table, kind, name = addition_target(sql)
                    objects = tables if kind == "tables" else tables.get(table, {}).get(kind, {})
                    if name in objects:
                        target = name if kind == "tables" else f"{table}.{name}"
                        raise MigrationError(
                            "recovery_required",
                            f"{recovery.revision}: {target} conflicts with the registered DDL order. "
                            "Keep writers stopped and reconcile its definition before retrying startup.",
                        )
            elif not at_start:
                position = len(statements) - len(recovery.pending_statements)
                affected = self.schema.step_tables(recovery.revision, position - 1) | self.schema.step_tables(
                    recovery.revision, position
                )
                detail = f" Check {', '.join(sorted(affected))}." if affected else ""
                raise MigrationError(
                    "recovery_required",
                    f"Incomplete remote DDL for {recovery.revision} before step {position + 1} of {len(statements)}."
                    f"{detail} Keep writers stopped, isolate the previous writer and check in-flight DDL. "
                    "Reconcile the registered layout before retrying startup.",
                )
        return recovery

    def _recognize_source(
        self,
        inventory: dict[str, Any],
        initialized: bool,
        current: str | None,
        evidence: _Evidence | None,
    ) -> tuple[str | None, bool]:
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
        if self.startup and self.bundle.pending(current):
            # The shared guard may be busy. Classify a recognizable prefix on
            # the read-only pass, then decide whether to write under the guard.
            self._startup_recovery(inventory, current, locked=False)
            return current, False
        try:
            self.schema.verify(inventory, current)
        except MigrationError:
            if not evidence or evidence.state != "active" or evidence.pending_revision is None:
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
