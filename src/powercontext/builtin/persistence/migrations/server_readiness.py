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

"""Full Server bootstrap and read-only admission for versioned storage."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Connection, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from .bundle import sqlite_inventory
from .models import MigrationError, digest, migration_storage_error

if TYPE_CHECKING:
    from .mysql import MySQLMigrationRunner

_GATEWAY_TABLES = frozenset({"pc_gateway_conversations", "pc_gateway_epoch_admission"})


@dataclass
class _ValidatedStartup:
    """A Server startup bound to its target and task, pending until any deferred check completes."""

    target: tuple[object, ...]
    revision: str
    embedding_profile: object
    task: asyncio.Task[object] | None = None
    pid: int = field(default_factory=os.getpid, init=False)
    active: bool = field(default=True, init=False)
    deferred: "MySQLMigrationRunner | None" = None


_STARTUP_DATA_VALIDATION: ContextVar[_ValidatedStartup | None] = ContextVar(
    "powercontext_startup_data_validation", default=None
)


def _current_task() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _sqlite_main_file(connection) -> str:
    return next(
        (filename for _, name, filename in connection.exec_driver_sql("PRAGMA database_list") if name == "main"),
        "",
    )


def _file_inode(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def _connection_target(connection, identity=None) -> tuple[object, ...] | None:
    if connection.dialect.name == "sqlite":
        filename = _sqlite_main_file(connection)
        inode = _file_inode(Path(filename)) if filename else None
        return ("sqlite", inode) if inode is not None else None
    url = connection.engine.url
    if url.drivername == "mysql+aseekdb":
        from powercontext.builtin.persistence.seekdb.profile import engine_storage_path

        path = engine_storage_path(connection.engine)
        inode = _file_inode(path) if path is not None else None
        if inode is None:
            return None
        return ("seekdb", inode, connection.exec_driver_sql("SELECT DATABASE()").scalar_one())
    if url.drivername == "mysql+aoceanbase":
        # Driver options can override the URL authority. Always include the actual server identity.
        _, options = connection.dialect.create_connect_args(url)
        # A single endpoint can reach another tenant or standalone seekDB instance.
        if identity is None:
            from .connections import _oceanbase_identity

            identity = _oceanbase_identity(connection)
        return ("oceanbase", options["host"], options["port"], options["user"], identity)
    return None


def _record_validated_startup(target, revision: str, profile, *, deferred=None) -> _ValidatedStartup:
    if target is None:
        raise MigrationError("target_identity_unavailable", "Cannot confirm the admitted Server database.")
    return _ValidatedStartup(
        target, revision, None if profile is None else profile.model_copy(deep=True), deferred=deferred
    )


def current_startup() -> _ValidatedStartup | None:
    """Only the task opening this Server's runtime owns the admission."""
    validated = _STARTUP_DATA_VALIDATION.get()
    if (
        validated is not None
        and validated.active
        and validated.pid == os.getpid()
        and validated.task is not None
        and _current_task() is validated.task
    ):
        return validated
    return None


def check_startup_target(connection, names: set[str]) -> None:
    """A Server must never fall back to SDK initialization after admission."""
    validated = current_startup()
    if validated is None:
        return
    if _connection_target(connection) != validated.target:
        raise MigrationError("target_identity_unavailable", "The Server database changed after startup checks.")
    if "pc_schema_revision" not in names:
        raise MigrationError("migration_required", "The Server revision table disappeared after startup checks.")


def startup_data_validated(connection, *, embedding_profile, revision=None) -> bool:
    """Return whether this startup already admitted the same store and embedding profile."""
    validated = current_startup()
    if validated is None or validated.deferred is not None:
        return False
    # Socket and defaults-file destinations cannot safely reuse a prior data audit.
    if connection.engine.url.query.keys() & {"read_default_file", "unix_socket"}:
        return False
    return (
        (revision is None or validated.revision == revision)
        and validated.embedding_profile == embedding_profile
        and _connection_target(connection) == validated.target
    )


async def complete_deferred_startup(engine, validated: _ValidatedStartup) -> None:
    """Use one fresh read snapshot on the business engine before any SDK initialization."""
    from powercontext.service.startup_progress import report_startup

    from ..database import begin_mysql_read_snapshot
    from .connections import _PREFLIGHT_TIMEOUT_SECONDS, _maintenance_identity

    runner = validated.deferred
    if runner is None:
        raise MigrationError("migration_required", "Missing the Server startup admission context.")

    def admit(connection: Connection) -> None:
        url = connection.engine.url
        if url.drivername != "mysql+aoceanbase" or url.query.keys() & {"read_default_file", "unix_socket"}:
            raise MigrationError("target_identity_unavailable", "The Server database changed after startup checks.")
        identity = _maintenance_identity(connection)
        if _connection_target(connection, identity) != validated.target:
            raise MigrationError("target_identity_unavailable", "The Server database changed after startup checks.")
        _admit_current_oceanbase(connection, identity, runner)

    timeout = asyncio.timeout(_PREFLIGHT_TIMEOUT_SECONDS)
    try:
        async with timeout, engine.connect() as connection:
            await begin_mysql_read_snapshot(connection)
            await connection.run_sync(admit)
    except Exception as error:
        failure = migration_storage_error(error)
        if isinstance(error, TimeoutError) and timeout.expired():
            failure = MigrationError(
                "storage_connection_unavailable", "Database preflight timed out. Check connectivity and retry."
            )
        if failure is not None:
            report_startup("failed", error_code=failure.code)
            raise failure from error
        report_startup("failed", error_code=error.code if isinstance(error, MigrationError) else "startup_failed")
        raise
    validated.deferred = None
    report_startup("verified", revision=validated.revision)


def check_current_admission(connection, profile, configuration):
    """Check live declarations at the committed head. Full audits belong to verify and migration."""
    from ..experience_index import APPROVED_ARTIFACT_PROJECTION_VERSION
    from ..lexical_projection import LEXICAL_ANALYZER_VERSION
    from ..processing_migration import PROCESSING_SCHEMA_VERSION
    from ..topic_memory_index import topic_memory_embedding_profile_fingerprint

    if connection.exec_driver_sql(
        "SELECT 1 FROM pc_portable_restore_receipts WHERE projections_ready = false LIMIT 1"
    ).first():
        raise MigrationError("recovery_required", "Finish the interrupted archive restore before startup.")
    marker = connection.exec_driver_sql(
        "SELECT schema_version, phase, config_manifest FROM pc_artifact_processing_schema WHERE singleton=1"
    ).first()
    if marker is None or marker[:2] != (PROCESSING_SCHEMA_VERSION, "complete"):
        raise MigrationError("recovery_required", "Complete Processing maintenance before startup.")
    try:
        manifest = json.loads(marker[2])
    except (TypeError, ValueError) as error:
        raise MigrationError("incompatible_processing_configuration", "Invalid Processing declaration.") from error
    target = configuration.get("processing_manifest")
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("bindings"), dict)
        or (target and any(manifest.get(key) != target[key] for key in ("bindings", "mode", "capabilities")))
    ):
        raise MigrationError(
            "incompatible_processing_configuration", "Processing ownership differs from the migrated declaration."
        )

    # The binding index is sufficient here. Leave intent payloads to verify.
    for (binding,) in connection.exec_driver_sql("SELECT DISTINCT binding_name FROM pc_artifact_processing_intents"):
        if binding not in manifest["bindings"] and not binding.startswith("plugin:"):
            raise MigrationError("unsupported_task_format", "A pending Processing intent has no registered binding.")

    expected = ("fts", None) if profile is None else ("hybrid", topic_memory_embedding_profile_fingerprint(profile))
    if (
        connection.exec_driver_sql(
            "SELECT shape, profile_fingerprint FROM pc_topic_memory_retrieval_shape WHERE singleton=1"
        ).first()
        != expected
    ):
        raise MigrationError("embedding_profile_mismatch", "The Topic retrieval shape differs from configuration.")
    versions = dict(
        connection.exec_driver_sql("SELECT projection, analyzer_version FROM pc_lexical_projection_versions").all()
    )
    if versions != {
        "pc_atomic_memory_current": LEXICAL_ANALYZER_VERSION,
        "pc_topic_memory_active_topics": LEXICAL_ANALYZER_VERSION,
        "pc_topic_memory_active_chunks": LEXICAL_ANALYZER_VERSION,
        "pc_artifact_heads": APPROVED_ARTIFACT_PROJECTION_VERSION,
    }:
        raise MigrationError("projection_migration_required", "The registered search projections are not current.")
    if connection.dialect.name == "sqlite":
        _check_sqlite_search_keys(connection)


def _check_sqlite_search_keys(connection):
    from ..sqlite.atomic_memory_index import _FTS_IDENTITY_SQL

    # Count source rows as +1 and helper rows as -1 per retrieval key. This
    # catches missing, stale and duplicate rows with one scan of each FTS table.
    # Leave bodies, embeddings and historical revisions to the full audit.
    keys = "scope_id, artifact_id, revision"
    atomic_keys = f"{keys}, state_version"
    for source, helper, columns in (
        (
            "(SELECT scope_id, artifact_id, revision, governance_generation AS state_version "
            "FROM pc_artifact_heads WHERE family='atomic-memory' AND lifecycle_state='active')",
            "pc_atomic_memory_current",
            atomic_keys,
        ),
        (
            f"(SELECT {atomic_keys}, {_FTS_IDENTITY_SQL} AS identity_token FROM pc_atomic_memory_current)",  # noqa: S608
            "pc_atomic_memory_current_fts",
            f"{atomic_keys}, identity_token",
        ),
        (
            "pc_artifact_heads WHERE family IN ('experience', 'skill') AND searchable_text IS NOT NULL",
            "pc_artifact_fts",
            "scope_id, family, artifact_id, revision",
        ),
        ("pc_topic_memory_active_topics", "pc_topic_memory_topic_fts", keys),
        ("pc_topic_memory_active_chunks", "pc_topic_memory_chunk_fts", f"{keys}, chunk_ordinal"),
    ):
        if connection.exec_driver_sql(
            f"SELECT 1 FROM (SELECT {columns}, 1 AS delta FROM {source} "  # noqa: S608 -- fixed Server projections
            f"UNION ALL SELECT {columns}, -1 FROM {helper}) "
            f"GROUP BY {columns} HAVING SUM(delta) <> 0 LIMIT 1"
        ).first():
            raise MigrationError("projection_verification_failed", "Full-text keys differ from their source records.")


def check_server_schema(
    connection, *, _archive_recovery=False, _startup=False, _spawned_worker: bool = False, _bundle=None
):
    bundle = (
        check_server_layout(connection, _startup=_startup and not _archive_recovery) if _bundle is None else _bundle
    )
    if _startup and connection.dialect.name == "sqlite":
        _check_sqlite_startup_history(connection, bundle)
    pending_restore = connection.exec_driver_sql(
        "SELECT 1 FROM pc_portable_restore_receipts WHERE projections_ready = false LIMIT 1"
    ).first()
    if pending_restore is not None:
        if _archive_recovery and not _spawned_worker:
            # Only the explicit archive restore path may open an incomplete
            # projection set. Its registered schema is still checked above.
            return
        from powercontext.builtin.portability import BundleRecoveryRequiredError

        raise BundleRecoveryRequiredError()
    if _spawned_worker:
        return
    stored = bundle.vector_profile.profile if bundle.vector_profile is not None else None
    if (
        _startup
        and not _archive_recovery
        and startup_data_validated(connection, embedding_profile=stored, revision=bundle.head)
    ):
        return
    backend = "sqlite" if connection.dialect.name == "sqlite" else "seekdb"
    configuration = {"embedding_profile": stored.model_dump(mode="json")} if stored is not None else {}
    bundle.domains.validate(connection, bundle.head, backend=backend, configuration=configuration)


def check_server_layout(connection, *, _startup=False):
    """Validate the exact managed layout before a registered domain repair."""
    from .deployment import server_bundle
    from .mysql_schema import MySQLSchema, mysql_inventory
    from .vector_profile import load_sqlite_vector_extension, read_embedding_profile

    bundle = server_bundle(
        embedding_profile=read_embedding_profile(connection),
        gateway_state=inspect(connection).has_table("pc_gateway_conversations"),
    )
    if connection.dialect.name == "sqlite" and bundle.vector_profile is not None:
        load_sqlite_vector_extension(connection)
    revisions = connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalars().all()
    if revisions != [bundle.head]:
        raise MigrationError("migration_required", "The full Server revision chain is incomplete.")
    if connection.dialect.name == "sqlite":
        inventory = sqlite_inventory(connection)
        for name in bundle.retained_objects:
            objects = [row for row in inventory if row[1] == name or row[2] == name]
            if objects and digest(objects) not in bundle.retained_fingerprints[name]:
                raise MigrationError("incompatible_schema", "A retained migration object has changed.")
        try:
            bundle.verify(
                bundle.head,
                digest(
                    sqlite_inventory(connection, exclude=frozenset({"pc_schema_revision", *bundle.retained_objects}))
                ),
            )
        except MigrationError as error:
            if error.code != "incompatible_schema":
                raise
            from .sqlite_compatibility import verify

            verify(connection, bundle, bundle.head)
        profile = bundle.vector_profile.profile if bundle.vector_profile is not None else None
        admitted = _startup and startup_data_validated(connection, embedding_profile=profile, revision=bundle.head)
        if not admitted and connection.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise MigrationError("verification_failed", "A live foreign key is invalid.")
    else:
        inventory = mysql_inventory(connection)
        embedded_code = connection.engine.url.drivername == "mysql+aseekdb" and any(
            name.startswith("pc_code_") for name in inventory["tables"]
        )
        schema = MySQLSchema(bundle, embedded_code=embedded_code)
        schema.verify(inventory, bundle.head)
    return bundle


def _check_sqlite_startup_history(connection, bundle):
    """Honor observable local history without requiring an external journal to exist."""
    from .connections import BackendIdentity
    from .deployment import server_bundle
    from .mysql import require_completed_domain_maintenance
    from .sources import MigrationSources
    from .sqlite import read_maintenance_evidence, verify_retained_objects

    filename = _sqlite_main_file(connection)
    if not filename:
        return
    target = Path(filename).resolve()
    directory = target.with_name(target.name + ".pc-migration-state")
    identity = BackendIdentity("sqlite", digest({"kind": "sqlite", "path": str(target)}), target.name)
    evidence = read_maintenance_evidence(directory / "maintenance.json", identity.database_id)
    if evidence is not None:
        if evidence["state"] != "complete":
            raise MigrationError("recovery_required", "Complete the recorded full Server maintenance before startup.")
        profile = bundle.vector_profile.profile if bundle.vector_profile is not None else None
        bundle = MigrationSources(
            bundle,
            (server_bundle(embedding_profile=profile, source_release="1.4.0", gateway_state=bundle.gateway_state),),
        ).from_evidence(evidence)
        from .vector_enablement import verify_enablement_history

        verify_enablement_history(evidence, bundle)
        verify_retained_objects(sqlite_inventory(connection), bundle.head, bundle=bundle, evidence=evidence)
    require_completed_domain_maintenance(directory, identity)


def prepare_server_storage(settings, *, injected_embedding=False, embedding_profile=None) -> None:
    _prepare_server_storage(settings, injected_embedding=injected_embedding, embedding_profile=embedding_profile)


@asynccontextmanager
async def server_startup_storage(settings, *, embedding_profile=None):
    """Share this Server's admission only with opens in the same startup scope."""
    validated = await asyncio.to_thread(
        _prepare_server_storage, settings, embedding_profile=embedding_profile, defer_same_version=True
    )
    if validated is None:
        yield
        return
    validated.task = _current_task()
    if validated.task is None:
        yield
        return
    token = _STARTUP_DATA_VALIDATION.set(validated)
    try:
        yield
    finally:
        validated.active = False
        _STARTUP_DATA_VALIDATION.reset(token)


def _prepare_server_storage(
    settings, *, injected_embedding=False, embedding_profile=None, defer_same_version: bool = False
):
    from powercontext.service.startup_progress import report_startup

    report_startup("checking")
    try:
        admitted = _admit_storage(
            settings,
            injected_embedding=injected_embedding,
            embedding_profile=embedding_profile,
            defer_same_version=defer_same_version,
        )
    except MigrationError as error:
        report_startup("failed", error_code=error.code)
        raise
    if admitted is None or admitted.deferred is None:
        report_startup("verified", revision=admitted.revision if admitted else None)
    return admitted


def _can_defer_same_version(settings, *, profile, injected_embedding: bool, defer_same_version: bool) -> bool:
    database = settings.database
    if (
        not defer_same_version
        or injected_embedding
        or profile is not None
        or database.kind != "oceanbase"
        or settings.runtime.artifact_processing_role == "background"
        or settings.access.mode != "disabled"
    ):
        return False
    url = make_url(database.url.get_secret_value())
    return not (url.query.keys() & {"read_default_file", "unix_socket"})


def _is_same_version_candidate(connection: Connection, runner) -> bool:
    try:
        full_tables = [(str(name), str(kind)) for name, kind in connection.exec_driver_sql("SHOW FULL TABLES")]
    except DBAPIError as error:
        if (storage := migration_storage_error(error)) is not None:
            raise storage from error
        return False
    if any(kind != "BASE TABLE" for _, kind in full_tables):
        return False
    tables = {name for name, _ in full_tables}
    expected_tables = runner.schema._schemas[runner.bundle.head]["tables"].keys()
    if (
        "pc_schema_revision" not in tables
        or "pc_server_storage_profile" in tables
        or "pc_artifact_vector_spaces" in tables
        or (not runner.bundle.gateway_state and bool(tables & _GATEWAY_TABLES))
        or not (expected_tables <= tables)
        or bool(runner.schema._removed_tables & (tables - expected_tables))
    ):
        return False
    try:
        revisions = connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision LIMIT 2").all()
    except DBAPIError as error:
        if (storage := migration_storage_error(error)) is not None:
            raise storage from error
        return False
    return revisions == [(runner.bundle.head,)]


def _admit_current_oceanbase(connection: Connection, identity, runner) -> None:
    runner._assert_unchanged()
    names = set(inspect(connection).get_table_names())
    if "pc_schema_revision" not in names:
        raise MigrationError("migration_required", "The Server revision table disappeared after startup checks.")
    # Optional storage present at preflight already took the ordinary migration path.
    if (not runner.bundle.gateway_state and names & _GATEWAY_TABLES) or names & {
        "pc_server_storage_profile",
        "pc_artifact_vector_spaces",
    }:
        raise MigrationError("incompatible_schema", "Optional Server storage changed after preflight. Retry startup.")
    plan = runner._inspect(connection, identity, backup_policy="skip", admission_only=True)
    if plan.state != "ready" or plan.source_revision != runner.bundle.head:
        raise MigrationError(
            plan.state if plan.state != "ready" else "migration_required",
            "The full Server revision chain is incomplete.",
        )


def _probe_same_version_oceanbase(runner):
    """Lightweight read-only preflight; non-candidates fall back to full _inspect on the same connection."""
    runner._assert_unchanged()

    def probe(connection, identity, _guard):
        if (
            connection is not None
            and runner.evidence_directory is None
            and _is_same_version_candidate(connection, runner)
        ):
            runner.inspected_target = _connection_target(connection, identity)
            return None, runner
        plan = runner._inspect(connection, identity, backup_policy="skip", admission_only=True)
        runner._inspected_identity = identity
        if plan.state == "ready" and connection is not None:
            runner.inspected_target = _connection_target(connection, identity)
        return plan, None

    return runner.connections.run(probe, preflight=True)


def _admit_storage(settings, *, injected_embedding, embedding_profile, defer_same_version: bool = False):  # noqa: C901 -- Keep startup admission and bootstrap decisions together.
    from ..vector_backfill import VectorBackfillError
    from .deployment import configured_embedding_profile, deployment_runner
    from .mysql import MySQLMigrationRunner
    from .sqlite import SQLiteMigrationRunner

    database = settings.database
    if database.kind == "sqlite" and database.is_in_memory:
        return None
    if database.kind == "sqlite":
        from .locking import assert_no_local_migration

        url = make_url(database.url)
        if url.database and not url.query:
            assert_no_local_migration(Path(os.path.abspath(url.database)))
    profile = embedding_profile or configured_embedding_profile(settings)
    if injected_embedding and profile is None:
        _check_unmanaged_optional_profile(database)
        return None
    if database.kind == "oceanbase" and settings.runtime.artifact_processing_role == "background":
        return _admit_remote_worker(database, profile)
    runner = deployment_runner(settings, embedding_profile=profile, startup=True)
    if not isinstance(runner, (SQLiteMigrationRunner, MySQLMigrationRunner)):
        raise MigrationError("unsupported_backend", "No Server upgrade adapter is registered.")
    can_defer = _can_defer_same_version(
        settings, profile=profile, injected_embedding=injected_embedding, defer_same_version=defer_same_version
    )
    try:
        if can_defer and isinstance(runner, MySQLMigrationRunner):
            plan, deferred = _probe_same_version_oceanbase(runner)
        else:
            plan = runner.plan(
                backup_policy="skip", admission_only=settings.runtime.artifact_processing_role != "background"
            )
            deferred = None
    except VectorBackfillError as error:
        raise MigrationError(error.code, "Check the stored vector backfill profile.") from error
    except MigrationError as error:
        guidance = _processing_configuration_guidance(error, runner, database)
        if guidance is error:
            raise
        raise guidance from error
    if plan is not None and plan.state != "ready":
        if settings.runtime.artifact_processing_role == "background":
            raise MigrationError(plan.state, "Start the Server before starting background workers.")
        if plan.state == "recovery_required":
            raise MigrationError(plan.state, "Resolve unfinished legacy maintenance before startup.")
        plan.require_startup_profile()
        logging.getLogger(__name__).warning(
            "Preparing Server storage (%s -> %s). No automatic backup or restore. %s",
            plan.source_revision or "empty",
            plan.target_revision,
            "Check Server logs or powercontext service status while embedded seekDB is running."
            if database.kind == "seekdb"
            else "Check progress with powercontext server db-migrate status.",
        )
        runner.upgrade_at_startup()
    # Bind reuse to the actual admission, including a locked recheck after another
    # instance finished. Never reconstruct the target from a path after closing.
    return _record_validated_startup(runner.inspected_target, runner.bundle.head, profile, deferred=deferred)


def _admit_remote_worker(database, profile):
    """Workers cannot initialize storage, acquire a migration guard or change schema."""
    from .connections import MaintenanceConnections
    from .vector_profile import require_matching_embedding_profile

    def verify(connection, identity, guard):
        if connection is None or "pc_schema_revision" not in inspect(connection).get_table_names():
            raise MigrationError("migration_required", "Start the Server before starting background workers.")
        bundle = check_server_layout(connection)
        stored = bundle.vector_profile.profile if bundle.vector_profile is not None else None
        require_matching_embedding_profile(stored, profile)
        check_server_schema(connection, _bundle=bundle)
        return _record_validated_startup(_connection_target(connection, identity), bundle.head, profile)

    return MaintenanceConnections(database).run(verify, preflight=True)


def _processing_configuration_guidance(error, runner, database):
    """Name the supported offline switch when the refusal is a pure capability widening."""
    if error.code != "incompatible_processing_configuration":
        return error
    configured = runner.configuration.get("processing_manifest")
    persisted = _persisted_processing_manifest(database)
    if (
        configured is None
        or persisted is None
        or persisted.get("mode") != configured.get("mode")
        or persisted.get("bindings") != configured.get("bindings")
        or not set(persisted.get("capabilities", ())) <= set(configured.get("capabilities", ()))
    ):
        return error
    return MigrationError(
        error.code,
        "Processing ownership differs from the migrated declaration: the configured capabilities widen the "
        "persisted declaration without changing bindings or mode. Adopt them with the offline Processing "
        "configuration switch, with all writers stopped. Run every step with the new configuration loaded "
        "(--env-file or a discovered .env) and with one new --migration-id: 'powercontext server "
        "processing-migrate --action plan --migration-id <new-id> --backup auto' prints a plan_id, then "
        "'--action apply --migration-id <new-id> --plan-id <plan_id> --backup auto --maintenance-confirmed "
        "--yes', then '--action verify --migration-id <new-id>'. See "
        "https://powercontext.oceanbase.io/en/docs/operate/artifact-processing-migration/ for the full "
        "procedure. Committed work survives.",
    )


def _persisted_processing_manifest(database):
    """Read the persisted Processing declaration read-only; the guidance stays best effort."""
    if database.kind != "sqlite":
        return None
    from urllib.parse import quote

    from sqlalchemy import create_engine

    try:
        url = make_url(database.url)
        if url.query or not url.database or not Path(url.database).is_file():
            return None
        path = quote(str(Path(url.database).absolute()), safe="/")
        engine = create_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
        try:
            with engine.connect() as connection:
                row = connection.exec_driver_sql(
                    "SELECT config_manifest FROM pc_artifact_processing_schema WHERE singleton=1"
                ).first()
        finally:
            engine.dispose()
        manifest = json.loads(row[0]) if row is not None else None
        if not isinstance(manifest, dict) or not isinstance(manifest.get("capabilities"), list):
            return None
        return manifest if all(isinstance(name, str) for name in manifest["capabilities"]) else None
    except Exception:
        # Guidance only ever adds text; an unreadable database keeps the original refusal.
        return None


def _check_unmanaged_optional_profile(database):
    """Preserve existing optional-profile bootstrap without adopting managed storage.

    Optional layouts need separate full-bundle profiles. Existing domain startup
    checks still reject old Candidate layouts; this is not an upgrade fallback.
    """
    from powercontext.builtin.persistence.dream_schema import check_dream_schema

    from .connections import MaintenanceConnections

    def check(connection):
        if "pc_schema_revision" in inspect(connection).get_table_names():
            raise MigrationError(
                "unsupported_upgrade_configuration",
                "This managed database has no registered vector/Code configuration transition.",
            )
        check_dream_schema(connection)

    if database.kind != "sqlite":
        MaintenanceConnections(database).run(
            lambda connection, identity, guard: check(connection) if connection is not None else None, preflight=True
        )
        return
    from pathlib import Path
    from urllib.parse import quote

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    url = make_url(database.url)
    # Unmanaged URI profiles retain their existing domain admission behavior.
    if url.query or not url.database or not Path(url.database).is_file():
        return
    path = quote(str(Path(url.database).absolute()), safe="/")
    engine = create_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
    try:
        with engine.connect() as connection:
            check(connection)
    finally:
        engine.dispose()
