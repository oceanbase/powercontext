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
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from .bundle import SQLiteBundleChecks, sqlite_inventory
from .models import MigrationError, digest


@dataclass
class WorkerSQLiteChecks:
    """One worker's non-vector layout inputs. Never retain a connection or a validation result."""

    target: tuple[object, ...] | None = None
    base: SQLiteBundleChecks | None = None
    bridge: SQLiteBundleChecks | None = None

    def match(self, connection, profile, gateway_state: bool) -> SQLiteBundleChecks | None:
        target = _connection_target(connection)
        if (
            target is not None
            and target == self.target
            and profile is None
            and self.base is not None
            and self.base.gateway_state == gateway_state
            and self.base.installation_unchanged(self.bridge)
        ):
            return self.base
        self.target = target
        self.base = self.bridge = None
        return None


worker_sqlite_checks: ContextVar[WorkerSQLiteChecks | None] = ContextVar("worker_sqlite_checks", default=None)


@dataclass
class _ValidatedStartup:
    """One completed Server startup data audit bound to its target, task, and scope."""

    target: tuple[object, ...]
    revision: str
    embedding_profile: object
    task: asyncio.Task[object] | None = None
    pid: int = field(default_factory=os.getpid, init=False)
    active: bool = field(default=True, init=False)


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


def _connection_target(connection) -> tuple[object, ...] | None:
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
        # The driver merges query overrides into the URL authority. Options
        # read from a defaults file and socket destinations are not stable here.
        _, options = connection.dialect.create_connect_args(url)
        if options.get("read_default_file") or options.get("unix_socket"):
            return None
        return (
            "oceanbase",
            options["host"],
            options["port"],
            options["user"],
            connection.exec_driver_sql("SELECT DATABASE()").scalar_one(),
        )
    return None


def _record_validated_startup(target, revision: str, profile) -> _ValidatedStartup | None:
    if target is None:
        return None
    return _ValidatedStartup(target, revision, None if profile is None else profile.model_copy(deep=True))


def startup_data_validated(connection, *, embedding_profile, revision=None) -> bool:
    """Return whether the active Server startup scope already validated this connection's data."""
    validated = _STARTUP_DATA_VALIDATION.get()
    return (
        validated is not None
        and validated.active
        and validated.pid == os.getpid()
        and validated.task is not None
        and _current_task() is validated.task
        and (revision is None or validated.revision == revision)
        and validated.embedding_profile == embedding_profile
        and _connection_target(connection) == validated.target
    )


def check_server_schema(
    connection, *, _archive_recovery=False, _startup=False, _spawned_worker: bool = False, _bundle=None
):
    sqlite_startup = _startup and connection.dialect.name == "sqlite"
    checks = None
    if sqlite_startup and _spawned_worker and not _archive_recovery and _bundle is None:
        checks = worker_sqlite_checks.get()
    bundle = check_server_layout(connection, _checks=checks) if _bundle is None else _bundle
    if sqlite_startup:
        _check_sqlite_startup_history(connection, bundle, checks)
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


def check_server_layout(connection, *, _checks: WorkerSQLiteChecks | None = None):
    """Validate the exact managed layout before a registered domain repair."""
    from .deployment import server_bundle
    from .mysql_schema import MySQLSchema, mysql_inventory
    from .vector_profile import load_sqlite_vector_extension, read_embedding_profile

    profile = read_embedding_profile(connection)
    gateway_state = inspect(connection).has_table("pc_gateway_conversations")
    if connection.dialect.name == "sqlite":
        cached = _checks.match(connection, profile, gateway_state) if _checks is not None else None
        layout = cached or server_bundle(embedding_profile=profile, gateway_state=gateway_state)
        if layout.vector_profile is not None:
            load_sqlite_vector_extension(connection)
        _require_server_revision(connection, layout.head)
        return _check_sqlite_layout(connection, layout, _checks)
    bundle = server_bundle(embedding_profile=profile, gateway_state=gateway_state)
    _require_server_revision(connection, bundle.head)
    inventory = mysql_inventory(connection)
    embedded_code = connection.engine.url.drivername == "mysql+aseekdb" and any(
        name.startswith("pc_code_") for name in inventory["tables"]
    )
    schema = MySQLSchema(bundle, embedded_code=embedded_code)
    schema.verify(inventory, bundle.head)
    return bundle


def _require_server_revision(connection, head):
    revisions = connection.exec_driver_sql("SELECT version_num FROM pc_schema_revision").scalars().all()
    if revisions != [head]:
        raise MigrationError("migration_required", "The full Server revision chain is incomplete.")


def _check_sqlite_layout(connection, bundle, checks):
    inventory = sqlite_inventory(connection)
    for name in bundle.retained_objects:
        objects = [row for row in inventory if row[1] == name or row[2] == name]
        if objects and digest(objects) not in bundle.retained_fingerprints[name]:
            raise MigrationError("incompatible_schema", "A retained migration object has changed.")
    try:
        bundle.verify(
            bundle.head,
            digest(sqlite_inventory(connection, exclude=frozenset({"pc_schema_revision", *bundle.retained_objects}))),
        )
    except MigrationError as error:
        if error.code != "incompatible_schema":
            raise
        from .sqlite_compatibility import verify

        # Compatibility replay needs the executable snapshot, never cached metadata.
        if isinstance(bundle, SQLiteBundleChecks):
            checks.base = checks.bridge = None
            return check_server_layout(connection)
        verify(connection, bundle, bundle.head)
    else:
        if checks is not None and checks.target is not None and bundle.vector_profile is None and checks.base is None:
            checks.base = bundle.sqlite_checks()
    if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise MigrationError("verification_failed", "A live foreign key is invalid.")
    return bundle


def _check_sqlite_startup_history(connection, bundle, checks: WorkerSQLiteChecks | None = None):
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
        bridge = checks.bridge if checks is not None else None
        if bridge is None:
            bridge = server_bundle(
                embedding_profile=profile, source_release="1.4.0", gateway_state=bundle.gateway_state
            )
            if checks is not None and checks.base is not None:
                checks.bridge = bridge.sqlite_checks()
        bundle = MigrationSources(bundle, (bridge,)).from_evidence(evidence)
        from .vector_enablement import verify_enablement_history

        verify_enablement_history(evidence, bundle)
        verify_retained_objects(sqlite_inventory(connection), bundle.head, bundle=bundle, evidence=evidence)
    require_completed_domain_maintenance(directory, identity)


def prepare_server_storage(settings, *, injected_embedding=False, embedding_profile=None) -> None:
    _prepare_server_storage(settings, injected_embedding=injected_embedding, embedding_profile=embedding_profile)


@asynccontextmanager
async def server_startup_storage(settings, *, embedding_profile=None):
    """Validate Server storage once and share only its data audit with this startup's opens."""
    validated = await asyncio.to_thread(_prepare_server_storage, settings, embedding_profile=embedding_profile)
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


def _prepare_server_storage(settings, *, injected_embedding=False, embedding_profile=None):  # noqa: C901 -- Keep startup admission and bootstrap decisions together.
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
            assert_no_local_migration(Path(url.database).absolute())
    profile = embedding_profile or configured_embedding_profile(settings)
    if injected_embedding and profile is None:
        _check_unmanaged_optional_profile(database)
        return None
    if database.kind == "oceanbase":
        from .connections import MaintenanceConnections
        from .vector_profile import require_matching_embedding_profile

        def verify(connection, identity, guard):
            if connection is None or "pc_schema_revision" not in inspect(connection).get_table_names():
                raise MigrationError(
                    "migration_required", "Initialize the remote database with an explicit db-migrate job."
                )
            bundle = check_server_layout(connection)
            stored = bundle.vector_profile.profile if bundle.vector_profile is not None else None
            require_matching_embedding_profile(stored, profile)
            check_server_schema(connection, _bundle=bundle)
            return _record_validated_startup(_connection_target(connection), bundle.head, profile)

        return MaintenanceConnections(database).run(verify)
    runner = deployment_runner(settings, embedding_profile=profile)
    try:
        plan = runner.plan()
    except MigrationError as error:
        guidance = _processing_configuration_guidance(error, runner, database)
        if guidance is error:
            raise
        raise guidance from error
    if plan.state == "uninitialized" and database.kind in {"sqlite", "seekdb"}:
        runner.apply(plan_id=plan.plan_id, accepted=True, maintenance_confirmed=True)
        return None
    if plan.state != "ready":
        raise MigrationError(plan.state, "Stop writers and run powercontext server db-migrate apply before startup.")
    # Use the identity recorded during the audit. The path may already point elsewhere.
    if isinstance(runner, SQLiteMigrationRunner) and runner.inspected_inode is not None:
        return _record_validated_startup(("sqlite", runner.inspected_inode), plan.target_revision, profile)
    if isinstance(runner, MySQLMigrationRunner) and runner.connections.seekdb_inode is not None:
        target = ("seekdb", runner.connections.seekdb_inode, database.database)
        return _record_validated_startup(target, plan.target_revision, profile)
    return None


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
        return json.loads(row[0]) if row is not None else None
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
            lambda connection, identity, guard: check(connection) if connection is not None else None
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
