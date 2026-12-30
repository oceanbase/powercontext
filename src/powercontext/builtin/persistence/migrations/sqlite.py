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

"""Explicit SQLite maintenance with Alembic's single standard version table.

External evidence preserves the original recovery point. Retry inspects the
actual revision and schema; there is no generic run ID or task checkpoint.
Readiness applies only to the registered bundle, not the entire Server runtime.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Self
from uuid import uuid4

from alembic import command
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import DatabaseError, OperationalError

from ..vector_backfill_admission import ensure_vector_backfill, needs_vector_backfill_state
from .backup import BackupContext, BackupProvider, BackupRef, SQLiteBackupProvider
from .bundle import ALEMBIC_CONTEXT_LOCK, MigrationBundle, sqlite_inventory
from .locking import local_migration_lock
from .models import MigrationError, MigrationPlan, MigrationResult, digest, migration_storage_error
from .server_baselines import recognize_sqlite_server_baseline
from .sources import MigrationSources
from .vector_enablement import EmbeddingEnablement

_VERSION_DDL = (
    "CREATE TABLE pc_schema_revision (version_num VARCHAR(32) NOT NULL, "
    "CONSTRAINT pc_schema_revision_pkc PRIMARY KEY (version_num))"
)
_CONTROL_NAMES = frozenset({"pc_schema_revision"})
BackupPolicy = Literal["auto", "manual", "skip"]


class _MaintenanceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["preparing", "active", "complete"]
    database_id: str
    source_revision: str | None
    source_fingerprint: str
    bundle_checksum: str
    configuration_digest: str
    backup_policy: BackupPolicy
    maintenance_window_id: str
    backup_state: Literal["pending", "completed", "user_confirmed", "skipped", "not_required"]
    backup: BackupRef | None
    manual_ref: str | None = None
    release_checksums: dict[str, str]
    retained_objects: tuple[str, ...] = ()
    backup_history: list[dict[str, Any]] = []
    compatibility_checksum: str | None = None
    embedding_enablement: EmbeddingEnablement | None = None

    @model_validator(mode="after")
    def consistent_recovery_point(self) -> Self:
        if self.backup_state == "not_required":
            if self.source_revision is not None or self.backup is not None:
                raise ValueError("Only an originally empty database needs no recovery point")  # noqa: TRY003
            return self
        expected = {"auto": "completed", "manual": "user_confirmed", "skip": "skipped"}[self.backup_policy]
        if self.backup_state != expected and not (self.state == "preparing" and self.backup_state == "pending"):
            raise ValueError("The backup policy and recorded maintenance state disagree")  # noqa: TRY003
        if self.backup_state == "completed":
            ref = self.backup
            if ref is None or (
                ref.database_id != self.database_id
                or ref.source_revision != self.source_revision
                or ref.bundle_checksum != self.bundle_checksum
                or ref.maintenance_window_id != self.maintenance_window_id
            ):
                raise ValueError("The original backup reference belongs to another maintenance context")  # noqa: TRY003
        elif self.backup is not None:
            raise ValueError("An automatic recovery point is inconsistent with the declared backup state")  # noqa: TRY003
        return self


def read_maintenance_evidence(path: Path, database_id: str) -> dict[str, Any] | None:
    """Read the original journal and require its recorded database identity."""
    if not path.exists():
        return None
    try:
        value = _MaintenanceEvidence.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise MigrationError("recovery_required", "The external maintenance evidence cannot be read safely.") from error
    if value.database_id != database_id:
        raise MigrationError("recovery_required", "The external maintenance evidence belongs to another target.")
    return value.model_dump(mode="json")


def verify_release_checksums(recorded: Mapping[str, str], checksums: Mapping[str, str]) -> None:
    """Require every recorded revision to retain its released resources."""
    for revision, checksum in recorded.items():
        if checksums.get(revision) != checksum:
            raise MigrationError("checksum_conflict", "A recorded released migration resource changed.")


def verify_retained_objects(
    inventory: list[list[Any]],
    revision: str | None,
    *,
    bundle: MigrationBundle,
    evidence: Mapping[str, Any] | None,
) -> None:
    """Check historical retention without requiring unrelated domain readiness."""
    for name in bundle.retained_objects:
        objects = [row for row in inventory if row[1] == name or row[2] == name]
        if objects and bundle.retained_revisions[name] in bundle.pending(revision):
            raise MigrationError("recovery_required", "A retained object exists before its introducing revision.")
        if objects and digest(objects) not in bundle.retained_fingerprints.get(name, []):
            raise MigrationError("incompatible_schema", "A retained historical object has an unregistered shape.")
    required = set(evidence["retained_objects"]) if evidence else set()
    if evidence:
        # A revision can commit before its retained inventory is recorded.
        # Adoption at the current revision did not execute that revision.
        committed = set(bundle.pending(evidence["source_revision"])) - set(bundle.pending(revision))
        required.update(name for name, introduced in bundle.retained_revisions.items() if introduced in committed)
    if any(not any(row[1] == name for row in inventory) for name in required):
        raise MigrationError("recovery_required", "A required retained table was removed without a cleanup revision.")


class SQLiteMigrationRunner:
    """Keep business writers stopped throughout this synchronous executor.

    The OS lock serializes cooperating migrators. BEGIN IMMEDIATE detects a
    present writer, but cannot prove that idle old processes will remain stopped.
    """

    def __init__(
        self,
        database: Path,
        bundle: MigrationBundle,
        *,
        configuration: Mapping[str, Any] | None = None,
        backup_provider: BackupProvider | None = None,
        evidence_directory: Path | None = None,
        source_bundles: tuple[MigrationBundle, ...] = (),
        embedding_factory=None,
        startup: bool = False,
    ) -> None:
        self.startup = startup
        self.database = database.expanduser().resolve()
        self.bundle = bundle
        self.sources = MigrationSources(bundle, source_bundles)
        self.configuration = json.loads(json.dumps(configuration or {}))
        self.configuration_digest = digest(self.configuration)
        self.backup_provider = backup_provider or SQLiteBackupProvider(self.database)
        directory = evidence_directory or self.database.with_name(self.database.name + ".pc-migration-state")
        self.evidence_path = directory.expanduser().resolve() / "maintenance.json"
        self._compatibility_steps: tuple[str, ...] = ()
        self.embedding_factory = embedding_factory
        self.inspected_target: tuple[object, ...] | None = None
        self._vector_target: MigrationBundle | None = None

    @property
    def _domain_configuration(self):
        if self._vector_target is None:
            return self.configuration
        from .vector_enablement import source_configuration

        return source_configuration(self.configuration)

    def _check_domain_maintenance(self) -> None:
        if self.bundle.readiness_scope == "server":
            from .connections import BackendIdentity
            from .mysql import require_completed_domain_maintenance

            require_completed_domain_maintenance(
                self.evidence_path.parent, BackendIdentity("sqlite", self._database_id(), self.database.name)
            )

    def plan(
        self,
        *,
        backup_policy: BackupPolicy = "auto",
        service: dict[str, Any] | None = None,
        shared_database: bool = False,
        admission_only: bool = False,
    ) -> MigrationPlan:
        """Inspect read-only. Only Server admission may let SQLite roll back a hot journal."""
        self.inspected_target = None
        self.bundle.assert_unchanged()
        self._check_domain_maintenance()
        if self.startup:
            backup_policy = "skip"
        if backup_policy not in {"auto", "manual", "skip"}:
            raise MigrationError("invalid_backup_policy", "Choose auto, manual or skip.")
        inode = self.check_database_file()
        if inode is None:
            return self._plan(
                None,
                digest([]),
                initialized=False,
                backup_policy=backup_policy,
                service=service,
                shared_database=shared_database,
            )

        def inspect_file(mode: Literal["ro", "rw"]) -> MigrationPlan:
            with self._connect(mode=mode) as connection:
                opened = self._check_file()
                if mode == "rw" and opened != inode:
                    raise MigrationError("migration_lock_lost", "The SQLite database was replaced during startup.")
                plan = self._inspect(
                    connection,
                    backup_policy=backup_policy,
                    service=service,
                    shared_database=shared_database,
                    admission_only=admission_only,
                )
                if plan.state == "ready" and inode == opened == self._check_file():
                    self.inspected_target = ("sqlite", inode)
                return plan

        try:
            return inspect_file("ro")
        except MigrationError as error:
            cause = error.__cause__
            if not (
                self.startup
                and admission_only
                and self.bundle.readiness_scope == "server"
                and isinstance(cause, DatabaseError)
                and getattr(cause.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK
            ):
                raise
        # SQLite needs a writable handle for crash recovery on the first read.
        # Keep SQL query-only and never create a missing target on this retry.
        with local_migration_lock(self.database):
            self._check_domain_maintenance()
            self._evidence()
            if self._check_file() != inode:
                raise MigrationError("migration_lock_lost", "The SQLite database was replaced during startup.")
            return inspect_file("rw")

    def verify(self) -> MigrationResult:
        evidence = self._evidence()
        policy = evidence["backup_policy"] if evidence and evidence["state"] != "complete" else "auto"
        plan = self.plan(backup_policy=policy)
        if self.startup:
            plan.require_startup_profile()
        if plan.state != "ready":
            raise MigrationError(plan.state, "Check the target and run Server startup before verification.")
        return MigrationResult(revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope)

    def admit_snapshot(self, snapshot: Path) -> MigrationPlan:
        """Check a private SQLite snapshot using this target's original recovery identity.

        The caller must copy a stable main file and WAL, exclude SHM, and keep
        source identities stable throughout this check. Only the snapshot is
        opened by SQLite. This entry cannot initialize, migrate or recover data.
        """
        from .connections import BackendIdentity
        from .locking import assert_no_local_migration
        from .mysql import require_completed_domain_maintenance
        from .vector_profile import read_embedding_profile, require_matching_embedding_profile

        if self.bundle.readiness_scope != "server":
            raise MigrationError("unsupported_target", "Admission requires the complete Server bundle.")
        self.bundle.assert_unchanged()
        assert_no_local_migration(self.database)
        evidence = self._evidence()
        if evidence is not None and evidence["state"] != "complete":
            raise MigrationError("recovery_required", "Complete recorded Server maintenance before startup.")
        require_completed_domain_maintenance(
            self.evidence_path.parent, BackendIdentity("sqlite", self._database_id(), self.database.name)
        )
        with self._connect(mode="ro", snapshot=snapshot) as connection:
            profile = self.bundle.vector_profile.profile if self.bundle.vector_profile is not None else None
            stored = read_embedding_profile(connection)
            require_matching_embedding_profile(stored, profile)
            plan = self._inspect(connection, backup_policy="skip", service=None, shared_database=False)
            if plan.state != "ready":
                raise MigrationError("migration_required", "Explicit full Server maintenance is required.")
        assert_no_local_migration(self.database)
        return plan

    def _prepare_version_table(self, connection: Connection, initial: MigrationPlan) -> None:
        self.bundle.assert_unchanged()
        if initial.compatibility_steps:
            from . import historical

            if historical.checksum() != initial.compatibility_checksum:
                raise MigrationError("plan_changed", "The historical conversion definitions changed.")
            historical.apply(connection, self.bundle, self.configuration, embedding_factory=self.embedding_factory)
        self.bundle.domains.preflight(
            connection, initial.source_revision, backend="sqlite", configuration=self._domain_configuration
        )
        version_exists = (
            connection.exec_driver_sql("SELECT name FROM sqlite_schema WHERE name='pc_schema_revision'").first()
            is not None
        )
        if not version_exists:
            connection.exec_driver_sql(_VERSION_DDL)
            if initial.adopt_baseline and initial.source_revision is not None:
                with ALEMBIC_CONTEXT_LOCK:
                    command.stamp(self._config(connection), initial.source_revision)

    def upgrade_at_startup(self) -> None:
        """Replan under the file lock. Each revision and its validated head commit together."""
        self._startup_write(prepare_vectors=False)

    def prepare_vectors(self) -> None:
        """Explicit first enablement only. Never create a missing database or change models."""
        if self.sources.default.vector_profile is None:
            raise MigrationError("embedding_profile_mismatch", "Configure the embedding model, profile and dimension.")
        if self.check_database_file() is None:
            raise MigrationError("uninitialized", "Start the Server to initialize storage first.")
        self._startup_write(prepare_vectors=True)

    def _startup_write(self, *, prepare_vectors: bool) -> None:
        if not self.startup or self.bundle.readiness_scope != "server":
            raise MigrationError("unsupported_option", "Startup requires the Server migration runner.")
        from powercontext.service.startup_progress import report_startup

        self.inspected_target = None
        report_startup("waiting_for_lock")
        with local_migration_lock(self.database):
            report_startup("checking")
            self._check_domain_maintenance()
            # A file can be populated or replaced while the first reader waits.
            inode = self._check_file() if prepare_vectors else self.check_database_file()
            with self._connect(mode="rwc") as connection:
                opened = self._check_file()
                if inode is not None and inode != opened:
                    raise MigrationError("migration_lock_lost", "The SQLite database was replaced during startup.")
                connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
                connection.commit()
                self._begin(connection)
                evidence = self._evidence()
                plan = self._inspect(
                    connection,
                    backup_policy="skip",
                    service=None,
                    shared_database=False,
                    preparing_vectors=prepare_vectors,
                )
                if plan.state == "ready":
                    if self._check_file() == opened:
                        self.inspected_target = ("sqlite", opened)
                    return
                data_version = connection.exec_driver_sql("PRAGMA data_version").scalar_one()
                if prepare_vectors:
                    self._enable_vectors(connection, plan)
                else:
                    if self._vector_target is not None:
                        raise MigrationError(
                            "embedding_profile_mismatch",
                            "Ordinary startup cannot enable a different storage profile. Check the configured model.",
                        )
                    self._prepare_version_table(connection, plan)
                    connection.commit()
                    self._upgrade(connection, opened=opened)
                    self._begin(connection)
                self._finish_startup(connection, opened, plan, evidence, data_version)
                self.inspected_target = ("sqlite", opened)

    def _finish_startup(self, connection, opened, plan, evidence, data_version) -> None:
        if self._check_file() != opened:
            raise MigrationError("migration_lock_lost", "The SQLite database changed during migration.")
        if connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalars().all() != [
            self.bundle.head
        ]:
            raise MigrationError("verification_failed", "The committed Server revision is not the target.")
        if not plan.revisions and self.bundle.backfill_profile is not None:
            ensure_vector_backfill(connection, self.bundle.backfill_profile)
        # The final revision was audited before commit. On the same connection
        # data_version changes only for commits from another writer.
        if not plan.revisions or connection.exec_driver_sql("PRAGMA data_version").scalar_one() != data_version:
            self._verify_schema(connection, self.bundle.head)
        if "embedding_enablement" in plan.domain_steps and evidence:
            evidence = self._record_enablement(evidence)
        connection.commit()
        # Only close an existing journal after the database has passed
        # admission under the same file lock. Preserve its recovery point.
        if evidence and evidence["state"] == "active":
            if self._evidence() != evidence:
                raise MigrationError("recovery_required", "The maintenance record changed during startup.")
            self._complete_evidence(connection, evidence)

    def _enable_vectors(self, connection: Connection, plan: MigrationPlan) -> None:
        from .vector_enablement import prepare_sqlite_vectors

        if plan.adopt_baseline or plan.source_revision != self.bundle.head:
            raise MigrationError("migration_required", "Start the Server with its previous configuration first.")
        target = self._vector_target
        if target is None:
            return
        prepare_sqlite_vectors(connection, target)
        self.bundle, self._vector_target = target, None

    def _record_enablement(self, evidence):
        # Keep the old recovery point. Only mark the transition after all
        # database checks pass, immediately before the SQLite commit.
        if evidence.get("embedding_enablement"):
            return evidence
        if self._evidence() != evidence:
            raise MigrationError("recovery_required", "The maintenance record changed during preparation.")
        pending = dict(
            evidence,
            state="active",
            embedding_enablement={
                "target_profile": self.configuration["embedding_profile"],
                "source_release_checksums": dict(evidence["release_checksums"]),
                "completed": False,
            },
        )
        self._write_evidence(pending)
        return pending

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
        if initial.state == "ready":
            return MigrationResult(
                revision=self.bundle.head, changed=False, readiness_scope=self.bundle.readiness_scope
            )
        self._require_acceptance(initial, plan_id, accepted, maintenance_confirmed, backup_confirmed, accept_no_backup)
        with local_migration_lock(self.database):
            if self.plan(**options) != initial:
                raise MigrationError("plan_changed", "State changed while acquiring the migration lock.")
            with self._connect(mode="rwc") as connection:
                connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
                connection.commit()
                self._begin(connection)
                if self._inspect(connection, **options) != initial:
                    raise MigrationError("plan_changed", "State changed before acquiring the write transaction.")
                evidence = self._prepare_evidence(initial, backup_ref)
                self._prepare_version_table(connection, initial)
                connection.commit()
                self._upgrade(connection)
                if self._vector_target is not None:
                    from .vector_enablement import prepare_sqlite_vectors

                    evidence["embedding_enablement"]["source_release_checksums"] = dict(self.bundle.checksums)
                    self._write_evidence(evidence)
                    self._begin(connection)
                    target = self._vector_target
                    prepare_sqlite_vectors(connection, target)
                    self.bundle, self._vector_target = target, None
                    self._verify_schema(connection, self.bundle.head)
                    connection.commit()
                self._begin(connection)
                self._verify_schema(connection, self.bundle.head)
                connection.commit()
                self._complete_evidence(connection, evidence)
        ref = evidence.get("backup")
        return MigrationResult(
            revision=self.bundle.head,
            changed=True,
            readiness_scope=self.bundle.readiness_scope,
            backup_state=evidence["backup_state"],
            backup_ref=ref["location"] if ref else evidence.get("manual_ref"),
        )

    @staticmethod
    def _require_acceptance(
        initial: MigrationPlan,
        plan_id: str | None,
        accepted: bool,
        maintenance_confirmed: bool,
        backup_confirmed: bool,
        accept_no_backup: bool,
    ) -> None:
        if not accepted or plan_id is None:
            raise MigrationError("confirmation_required", "Accept the displayed plan ID explicitly.")
        if not maintenance_confirmed:
            raise MigrationError(
                "maintenance_required", "Stop every writer and coordinate all affected shared-db nodes."
            )
        if initial.plan_id != plan_id:
            raise MigrationError("plan_changed", "The reviewed target, schema, bundle or maintenance choices changed.")
        if initial.state != "uninitialized":
            if initial.backup_policy == "manual" and not backup_confirmed:
                raise MigrationError(
                    "backup_confirmation_required", "Declare your manual backup; PC does not verify it."
                )
            if initial.backup_policy == "skip" and not accept_no_backup:
                raise MigrationError(
                    "backup_confirmation_required", "Accept that the original data may be unrecoverable."
                )
        if initial.backup_policy == "auto" and not initial.backup_available:
            raise MigrationError("backup_unsupported", "; ".join(initial.backup_reason))

    def check_database_file(self) -> tuple[int, int] | None:
        """Check the target before opening SQLite. Even a read-only query can discard an orphaned WAL."""
        try:
            info = self.database.stat()
        except FileNotFoundError:
            info = None
        if info is None or info.st_size == 0:
            if self.evidence_path.exists() or any(
                self.database.with_name(self.database.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
            ):
                raise MigrationError(
                    "recovery_required",
                    "The SQLite database is missing or empty but recovery files remain. Check the original database.",
                )
            if info is None:
                return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MigrationError("unsupported_target", "Use a regular SQLite file without hard-link aliases.")
        return info.st_dev, info.st_ino

    def _check_file(self) -> tuple[int, int]:
        inode = self.check_database_file()
        if inode is None:
            raise MigrationError("unsupported_target", "The SQLite database file disappeared.")
        return inode

    @contextmanager
    def _connect(self, *, mode: Literal["ro", "rw", "rwc"], snapshot: Path | None = None) -> Iterator[Connection]:
        if snapshot is not None and mode != "ro":
            raise MigrationError("unsupported_target", "A snapshot is only available for read-only admission.")
        uri = (snapshot or self.database).as_uri() + f"?mode={mode}"

        def connect() -> sqlite3.Connection:
            driver = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0)
            if self.bundle.vector_profile is not None:
                from powercontext.builtin.persistence.sqlite.profile import load_sqlite_vec

                try:
                    load_sqlite_vec(driver)
                except BaseException:
                    driver.close()
                    raise
            return driver

        engine = create_engine("sqlite://", creator=connect)
        try:
            with engine.connect() as connection:
                if mode != "rwc":
                    connection.exec_driver_sql("PRAGMA query_only=ON")
                    connection.exec_driver_sql("BEGIN")
                yield connection
        except DatabaseError as error:
            if (storage := migration_storage_error(error)) is not None:
                raise storage from error
            if isinstance(error.orig, sqlite3.Error):
                raise MigrationError(
                    "invalid_database", "SQLite could not read or execute the registered schema."
                ) from error
            raise
        finally:
            engine.dispose()

    def _inspect(self, connection: Connection, *, admission_only: bool = False, **options: Any) -> MigrationPlan:  # noqa: C901 -- Ordered source and recovery checks.
        self._compatibility_steps = ()
        inventory = sqlite_inventory(connection)
        controls = [row for row in inventory if row[1] in _CONTROL_NAMES or row[2] in _CONTROL_NAMES]
        initialized = bool(controls)
        if initialized and controls != [["table", "pc_schema_revision", "pc_schema_revision", _VERSION_DDL]]:
            raise MigrationError("recovery_required", "The Alembic version table has an unknown shape.")
        revisions = (
            list(connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalars())
            if initialized
            else []
        )
        if len(revisions) > 1:
            raise MigrationError("incompatible_schema", "Multiple revision heads are unsupported.")
        revision = revisions[0] if revisions else None
        if self.startup and initialized and revision is None and inventory != controls:
            raise MigrationError("unknown_baseline", "An empty revision row cannot authorize a nonempty database.")
        evidence = self._evidence()
        self.bundle = self.sources.select(
            evidence=evidence, revision=revision, initialized=initialized, inventory=inventory
        )
        self.bundle.assert_unchanged()
        excluded = _CONTROL_NAMES | frozenset(self.bundle.retained_objects)
        fingerprint = digest([row for row in inventory if row[1] not in excluded and row[2] not in excluded])
        self._vector_target = None
        configured = None if self.bundle.vector_profile is None else self.bundle.vector_profile.profile
        # An active migration without enablement intent can be a fresh vector
        # initialization with the version table committed before its first revision.
        if (
            initialized
            and self.bundle.readiness_scope == "server"
            and (
                self.startup
                or evidence is None
                or evidence["state"] == "complete"
                or evidence.get("embedding_enablement") is not None
            )
        ):
            from .vector_enablement import full_text_bundle
            from .vector_profile import read_embedding_profile, require_matching_embedding_profile

            stored = read_embedding_profile(connection)
            if stored is None and configured is not None:
                # The vector baseline commits before the profile declaration. Only
                # an empty version table or the exact vector layout can resume it.
                initializing = revision is None or self.bundle.baselines.get(fingerprint) == revision
                if not (self.startup and initializing):
                    self._vector_target = self.bundle
                    self.bundle = full_text_bundle(self.bundle)
            else:
                require_matching_embedding_profile(stored, configured)
        if initialized:
            if (
                admission_only
                and self.startup
                and revision == self.bundle.head
                and self._vector_target is None
                and (not evidence or evidence["state"] == "complete")
            ):
                from .server_readiness import check_current_admission

                self._verify_layout(connection, revision, inventory, fingerprint)
                check_current_admission(connection, configured, self.configuration)
            else:
                self._verify_schema(connection, revision)
            if (
                not self.startup
                and (self.bundle.pending(revision) or self._vector_target is not None)
                and evidence is None
            ):
                raise MigrationError(
                    "recovery_required",
                    "The original external maintenance evidence is missing; do not back up partial state.",
                )
        elif inventory:
            revision = self.bundle.baselines.get(fingerprint)
            if self.bundle.readiness_scope == "server":
                from .historical import recognizes, select_source

                selected = (
                    select_source(connection, (self.sources.default, *self.sources.sources))
                    if recognizes(connection)
                    else None
                )
                if selected is not None:
                    self.bundle, revision, self._compatibility_steps = selected
            if revision is None:
                source = recognize_sqlite_server_baseline(connection)
                if source is not None:
                    raise MigrationError(
                        "server_migration_unavailable",
                        f"Complete Server {source.release} schema recognized; "
                        "the installed bundle has no registered full Server upgrade path. No changes were made.",
                    )
                raise MigrationError("unknown_baseline", "Schema is not registered; no changes were made.")
            self._verify_retained(inventory, revision)
            self._verify_integrity(connection)
            if not self._compatibility_steps:
                self.bundle.domains.validate(
                    connection, revision, backend="sqlite", configuration=self._domain_configuration
                )
        else:
            revision = None
        if not self._compatibility_steps:
            self.bundle.domains.preflight(
                connection, revision, backend="sqlite", configuration=self._domain_configuration
            )
        if self.startup and initialized and revision == self.bundle.head and self.bundle.backfill_profile is not None:
            options["missing_tasks"] = needs_vector_backfill_state(connection, self.bundle.backfill_profile)
        return self._plan(revision, fingerprint, initialized=initialized, **options)

    def _plan(  # noqa: C901 -- Bind source, recovery and backup choices to one plan.
        self,
        revision: str | None,
        fingerprint: str,
        *,
        initialized: bool,
        backup_policy: BackupPolicy,
        service: dict[str, Any] | None,
        shared_database: bool,
        missing_tasks: bool = False,
        preparing_vectors: bool = False,
    ) -> MigrationPlan:
        pending = self.bundle.pending(revision)
        domain_steps = self.bundle.domains.pending(revision, "sqlite")
        adopt = not initialized and revision is not None
        state = (
            "migration_required" if pending or adopt or missing_tasks or self._vector_target is not None else "ready"
        )
        if not initialized and revision is None:
            state = "uninitialized"
        evidence = self._evidence()
        if evidence:
            from .vector_enablement import verify_enablement_history

            verify_enablement_history(evidence, self._vector_target or self.bundle) if evidence.get(
                "embedding_enablement"
            ) else verify_release_checksums(evidence["release_checksums"], self.bundle.checksums)
            if self.startup and evidence["state"] != "complete":
                if (
                    revision is not None
                    and evidence["backup_policy"] == "auto"
                    and self._pristine_preparation(evidence, revision, fingerprint)
                ):
                    raise MigrationError(
                        "recovery_required",
                        f"SQLite backup still preparing at {revision}. Keep writers stopped, preserve maintenance.json "
                        "and check the original backup error. Only if no newer writes occurred and the original "
                        "release supports this database, rerun its db-migrate plan and apply with the original "
                        "configuration before retrying startup.",
                    )
                transition = evidence.get("embedding_enablement")
                enabling = transition is not None and not transition["completed"]
                if (
                    evidence["state"] != "active"
                    or not initialized
                    or revision is None
                    or evidence["source_revision"] in pending
                    or (evidence.get("compatibility_checksum") and not preparing_vectors)
                    or enabling != preparing_vectors
                ):
                    raise MigrationError(
                        "recovery_required", "Check the original maintenance task and database before startup."
                    )
                # Even if the final revision committed, close the old window
                # only after a second inspection under the migration lock.
                state = "migration_required"
            elif evidence["state"] != "complete":
                if evidence.get("compatibility_checksum"):
                    from .historical import checksum

                    if evidence["compatibility_checksum"] != checksum():
                        raise MigrationError(
                            "recovery_required", "Keep the original historical conversion definitions."
                        )
                expected_checksum = self.bundle.checksum
                transition = evidence.get("embedding_enablement")
                if transition is not None and not transition["completed"]:
                    from .vector_enablement import full_text_bundle

                    expected_checksum = full_text_bundle(self._vector_target or self.bundle).checksum
                if (
                    evidence["bundle_checksum"] != expected_checksum
                    or evidence["configuration_digest"] != self.configuration_digest
                ):
                    raise MigrationError("recovery_required", "Keep the original bundle and configuration.")
                pristine = self._pristine_preparation(evidence, revision, fingerprint)
                if evidence["backup_policy"] != backup_policy and backup_policy == "auto" and not pristine:
                    raise MigrationError(
                        "recovery_required", "Do not create an automatic backup of partially migrated state."
                    )
                if not pristine:
                    state = "recovery_required"
        context = self._backup_context(revision, "preview")
        available = True
        reasons: tuple[str, ...] = ()
        if backup_policy == "auto" and revision is not None and state != "ready":
            capability = self.backup_provider.capabilities(context)
            available, reasons = capability.available, capability.reasons
        fields = {
            "database_id": self._database_id(),
            "source_revision": revision,
            "target_revision": self.bundle.head,
            "readiness_scope": self.bundle.readiness_scope,
            "schema_fingerprint": fingerprint,
            "bundle_checksum": self.bundle.checksum,
            "configuration_digest": self.configuration_digest,
            "state": state,
            "revisions": pending,
            "domain_steps": tuple(step.id for step in domain_steps)
            + (("embedding_enablement",) if self._vector_target is not None else ()),
            "domain_validators": self.bundle.domains.readiness.get(self.bundle.head, ()),
            "adopt_baseline": adopt,
            "backup_policy": backup_policy,
            "backup_available": available,
            "backup_reason": reasons,
            "affected_objects": self.bundle.affected_objects,
            "retained_objects": self.bundle.retained_objects,
            "service": service,
            "shared_database": shared_database,
        }
        if self._compatibility_steps:
            from .historical import checksum

            fields["compatibility_steps"] = self._compatibility_steps
            fields["compatibility_checksum"] = checksum()
        return MigrationPlan.model_validate({"plan_id": digest(fields), **fields})

    def _database_id(self) -> str:
        return digest({"kind": "sqlite", "path": str(self.database)})

    def _backup_context(self, revision: str | None, window: str) -> BackupContext:
        return BackupContext(
            database_id=self._database_id(),
            source_revision=revision,
            bundle_checksum=self.bundle.checksum,
            maintenance_window_id=window,
            objects=self.bundle.affected_objects,
            writers_stopped=True,
        )

    def _complete_evidence(self, connection: Connection, evidence: dict[str, Any]) -> None:
        evidence["state"] = "complete"
        evidence["release_checksums"] = self.bundle.checksums
        if evidence.get("embedding_enablement") is not None:
            evidence["embedding_enablement"]["completed"] = True
        inventory = sqlite_inventory(connection)
        evidence["retained_objects"] = [
            name for name in self.bundle.retained_objects if any(row[1] == name for row in inventory)
        ]
        self._write_evidence(evidence)

    def _prepare_evidence(self, plan: MigrationPlan, manual_ref: str | None) -> dict[str, Any]:
        previous = self._evidence()
        if previous and previous["state"] != "complete":
            if previous["backup_policy"] != plan.backup_policy:
                # apply has already required the new plan ID and explicit backup consent.
                previous.setdefault("backup_history", []).append({
                    key: previous.get(key) for key in ("backup_policy", "backup_state", "backup", "manual_ref")
                })
                previous.update(
                    state="preparing",
                    backup_policy=plan.backup_policy,
                    backup_state="pending",
                    backup=None,
                    manual_ref=None,
                )
                if plan.backup_policy in {"manual", "skip"}:
                    previous.update(
                        state="active",
                        backup_state="user_confirmed" if plan.backup_policy == "manual" else "skipped",
                        manual_ref=manual_ref if plan.backup_policy == "manual" else None,
                    )
                    self._write_evidence(previous)
                    return previous
            recovered = self._reuse_evidence(previous, plan)
            if recovered is not None:
                return recovered
        evidence: dict[str, Any] = (
            previous
            if previous and previous["state"] != "complete"
            else {
                "state": "preparing",
                "database_id": plan.database_id,
                "source_revision": plan.source_revision,
                "source_fingerprint": plan.schema_fingerprint,
                "bundle_checksum": plan.bundle_checksum,
                "configuration_digest": plan.configuration_digest,
                "backup_policy": plan.backup_policy,
                "maintenance_window_id": uuid4().hex,
                "backup_state": "pending",
                "backup": None,
                "release_checksums": previous.get("release_checksums", {}) if previous else {},
                "retained_objects": previous.get("retained_objects", []) if previous else [],
                "compatibility_checksum": plan.compatibility_checksum,
                "embedding_enablement": previous.get("embedding_enablement") if previous else None,
            }
        )
        if self._vector_target is not None and evidence.get("embedding_enablement") is None:
            evidence["embedding_enablement"] = {
                "target_profile": self.configuration["embedding_profile"],
                "source_release_checksums": dict(evidence["release_checksums"]),
                "completed": False,
            }
        self._write_evidence(evidence)
        if plan.source_revision is None:
            evidence["backup_state"] = "not_required"
        elif plan.backup_policy == "auto":
            ref = self.backup_provider.create_backup(
                self._backup_context(plan.source_revision, evidence["maintenance_window_id"])
            )
            if self.backup_provider.inspect_backup(ref).state != "completed":
                raise MigrationError("backup_failed", "The automatic recovery point did not pass provider inspection.")
            evidence.update(backup=ref.model_dump(mode="json"), backup_state="completed")
        elif plan.backup_policy == "manual":
            evidence.update(backup_state="user_confirmed", manual_ref=manual_ref)
        else:
            evidence["backup_state"] = "skipped"
        evidence["state"] = "active"
        self._write_evidence(evidence)
        return evidence

    def _reuse_evidence(self, previous: dict[str, Any], plan: MigrationPlan) -> dict[str, Any] | None:
        if self._pristine_preparation(previous, plan.source_revision, plan.schema_fingerprint):
            previous["backup_policy"] = plan.backup_policy
        if previous.get("backup"):
            ref = BackupRef.model_validate(previous["backup"])
            if self.backup_provider.inspect_backup(ref).state != "completed":
                raise MigrationError(
                    "backup_required", "The original automatic recovery point or manifest is unavailable."
                )
            return previous
        if previous["backup_state"] in {"user_confirmed", "skipped", "not_required"}:
            return previous
        if previous["source_fingerprint"] != plan.schema_fingerprint:
            raise MigrationError(
                "backup_required", "Do not replace a missing original recovery point after schema changes."
            )
        return None

    @staticmethod
    def _pristine_preparation(evidence: dict[str, Any], revision: str | None, fingerprint: str) -> bool:
        return (
            evidence["state"] == "preparing"
            and evidence["backup_state"] == "pending"
            and evidence["backup"] is None
            and evidence["source_revision"] == revision
            and evidence["source_fingerprint"] == fingerprint
        )

    def _evidence(self) -> dict[str, Any] | None:
        return read_maintenance_evidence(self.evidence_path, self._database_id())

    def _write_evidence(self, evidence: dict[str, Any]) -> None:
        directory = self.evidence_path.parent
        temporary = directory / f".{uuid4().hex}.json"
        try:
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            with temporary.open("x", encoding="utf-8") as output:
                os.chmod(temporary, 0o600)
                json.dump(evidence, output, ensure_ascii=False, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.evidence_path)
            if os.name != "nt":
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except OSError as error:
            raise MigrationError(
                "recovery_required", "Cannot persist external recovery evidence; migration is blocked."
            ) from error

    @staticmethod
    def _begin(connection: Connection) -> None:
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as error:
            if isinstance(error.orig, sqlite3.OperationalError) and error.orig.sqlite_errorcode in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise MigrationError("active_writers", "SQLite is busy; stop writers before retrying.") from error
            raise

    def _config(self, connection):
        config = self.bundle.config(connection)
        config.attributes["configuration"] = self._domain_configuration
        return config

    def _upgrade(self, connection: Connection, *, opened: tuple[int, int] | None = None) -> None:
        from powercontext.service.startup_progress import report_startup

        driver = connection.connection
        validated_version = data_version = None
        current = connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalar_one_or_none()
        connection.commit()
        pending = self.bundle.pending(current)
        for revision in pending:
            if self.startup:
                report_startup("applying", revision=current, applying=revision)
                logging.getLogger(__name__).info("Applying Server revision %s", revision)
            self._begin(connection)
            # Under the startup file lock, the preceding post-check is still
            # valid if no other writer committed before this BEGIN IMMEDIATE.
            if opened is not None and len(pending) > 1:
                if connection.connection is not driver or self._check_file() != opened:
                    raise MigrationError("migration_lock_lost", "The SQLite database changed during migration.")
                data_version = connection.exec_driver_sql("PRAGMA data_version").scalar_one()
            if data_version is None or data_version != validated_version:
                self._verify_schema(connection, current)
            if self.bundle.readiness_scope == "server":
                from .sqlite_compatibility import adopt_existing_tables

                with adopt_existing_tables(connection, self.bundle, revision), ALEMBIC_CONTEXT_LOCK:
                    command.upgrade(self._config(connection), revision)
            else:
                with ALEMBIC_CONTEXT_LOCK:
                    command.upgrade(self._config(connection), revision)
            if self.bundle.vector_profile is not None:
                self.bundle.vector_profile.sqlite_upgrade(connection, revision)
            if revision == self.bundle.head and self.bundle.backfill_profile is not None:
                ensure_vector_backfill(connection, self.bundle.backfill_profile)
            self.bundle.domains.apply(connection, revision, backend="sqlite", configuration=self._domain_configuration)
            self._verify_schema(connection, revision)
            connection.commit()
            validated_version = data_version
            if self.startup:
                report_startup("committed", revision=revision)
            current = revision

    def _verify_schema(self, connection: Connection, revision: str | None) -> None:
        if self.bundle.vector_profile is not None:
            self.bundle.vector_profile.verify_declaration(connection, required=False)
        excluded = _CONTROL_NAMES | frozenset(self.bundle.retained_objects)
        inventory = sqlite_inventory(connection)
        fingerprint = digest([row for row in inventory if row[1] not in excluded and row[2] not in excluded])
        self._verify_layout(connection, revision, inventory, fingerprint)
        self._verify_integrity(connection)
        self.bundle.domains.validate(connection, revision, backend="sqlite", configuration=self._domain_configuration)

    def _verify_layout(self, connection, revision, inventory, fingerprint):
        self._verify_retained(inventory, revision)
        try:
            self.bundle.verify(revision, fingerprint)
        except MigrationError as error:
            if error.code != "incompatible_schema" or self.bundle.readiness_scope != "server":
                raise
            from .sqlite_compatibility import verify

            verify(connection, self.bundle, revision)

    def _verify_retained(self, inventory: list[list[Any]], revision: str | None) -> None:
        verify_retained_objects(inventory, revision, bundle=self.bundle, evidence=self._evidence())

    def _verify_integrity(self, connection: Connection) -> None:
        if any(
            row[0] not in self.bundle.retained_objects for row in connection.exec_driver_sql("PRAGMA foreign_key_check")
        ):
            raise MigrationError("verification_failed", "Foreign-key violations block migration readiness.")
        if connection.exec_driver_sql("PRAGMA quick_check").scalars().all() != ["ok"]:
            raise MigrationError("verification_failed", "SQLite integrity verification failed.")
