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
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from .bundle import sqlite_inventory
from .models import MigrationError, digest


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


def pending_processing_widening(
    connection, configured, target_digest: str, *, enabling: bool, recorded_digest: str | None
) -> tuple[dict[str, Any] | None, str]:
    """Defer a widening only for the vector enablement that reviewed it, including verify and retries."""
    from powercontext.builtin.persistence.processing_migration import widens_capabilities

    if configured is None or not (enabling or recorded_digest):
        return None, target_digest
    if "pc_artifact_processing_schema" not in inspect(connection).get_table_names():
        return None, target_digest
    # A later offline switch can restore the same capabilities under a new migration ID.
    marker = connection.exec_driver_sql(
        "SELECT config_manifest, migration_id FROM pc_artifact_processing_schema WHERE singleton=1"
    ).one_or_none()
    if marker is None:
        return None, target_digest
    try:
        persisted = json.loads(marker.config_manifest)
        if not widens_capabilities(persisted, configured):
            return None, target_digest
    except (TypeError, ValueError):
        # The registered domain validator diagnoses malformed declarations.
        return None, target_digest

    combined = digest({"target": target_digest, "processing": persisted, "migration_id": marker.migration_id})
    if enabling or recorded_digest == combined:
        return persisted, combined
    return None, target_digest


def check_server_schema(
    connection, *, _archive_recovery=False, _startup=False, _spawned_worker: bool = False, _bundle=None
):
    bundle = check_server_layout(connection) if _bundle is None else _bundle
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


def check_server_layout(connection):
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
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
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
async def server_startup_storage(
    settings, *, embedding_profile=None, before_adoption: Callable[[], Coroutine[Any, Any, None]] | None = None
):
    """Validate Server storage once and share only its data audit with this startup's opens.

    ``before_adoption`` is awaited while the start holds a planned capability widening and before the switch
    applies it. The Server passes the checks that also see what its application injected; without one, the
    configured runtime alone is composed.
    """
    validated = await asyncio.to_thread(
        _prepare_server_storage, settings, embedding_profile=embedding_profile, before_adoption=before_adoption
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


def _prepare_server_storage(  # noqa: C901 -- Keep startup admission and bootstrap decisions together.
    settings, *, injected_embedding=False, embedding_profile=None, before_adoption=None
):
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
        plan = _startup_plan(runner)
    except MigrationError as error:
        plan = _adopt_capability_widening(error, runner, settings, database, profile, before_adoption)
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


def _startup_plan(runner):
    """A completed storage operation still needs the target Processing declaration before startup."""
    plan = runner.plan()
    if plan.state == "ready" and plan.pending_operation == "processing_configuration":
        raise MigrationError("incompatible_processing_configuration", "Processing capabilities are still pending.")
    return plan


def _persisted_processing_manifest(database):
    """Read the declaration a database persists, read-only; None when it cannot be read, so nothing is adopted."""
    from powercontext.builtin.persistence.processing_migration import persisted_processing_manifest

    from .connections import MaintenanceConnections

    def read(connection, identity, guard):
        return None if connection is None else persisted_processing_manifest(connection)

    try:
        return MaintenanceConnections(database).run(read)
    except Exception:
        # An unreadable declaration is never a widening; the readiness refusal stands.
        return None


async def _preflight_runtime(settings) -> None:
    """Compose the configured runtime, without persistence or requests.

    Storage admission accepts a model that the runtime cannot open. Adopting it first would leave the configuration
    that still starts a narrowing, which only the offline switch can run.
    """
    from powercontext.builtin.runtime import preflight_builtin_runtime
    from powercontext.builtin.runtime.config import BuiltinConfig

    await preflight_builtin_runtime(
        BuiltinConfig(
            code=settings.code,
            runtime=settings.runtime,
            database=settings.database,
            handoff_report=settings.handoff_report,
            inference=settings.inference,
            external_skills=settings.external_skills,
        )
    )


def _check_before_adoption(settings, before_adoption: Callable[[], Coroutine[Any, Any, None]] | None) -> None:
    """Run what must hold before a start applies the switch, on a loop of its own.

    Storage admission is not async, and a host may call it under a loop of its own. Without a check from the
    caller, the configured runtime alone is composed.
    """
    from concurrent.futures import ThreadPoolExecutor

    check = before_adoption or partial(_preflight_runtime, settings)
    with ThreadPoolExecutor(max_workers=1) as helper:
        helper.submit(asyncio.run, check()).result()


def _adopt_capability_widening(error, runner, settings, database, profile, before_adoption=None):
    """Let the one process of a database adopt, or finish, its own capability widening; other refusals stand.

    SQLite and embedded seekDB admit a single ``all`` process, so no other instance can still hold the declaration
    the switch fences. OceanBase instances cannot prove the others are stopped, and a narrowing or a change of
    mode or bindings withdraws what another instance relies on: those keep the offline switch.
    """
    from powercontext.builtin.persistence.processing_migration import widens_capabilities

    from .deployment import deployment_runner

    if database.kind not in {"sqlite", "seekdb"} or error.code not in {
        "incompatible_processing_configuration",
        "recovery_required",
    }:
        raise error
    configured = runner.configuration.get("processing_manifest")
    # The ID names the declaration that gets adopted. A startup interrupted inside the switch, or after its commit
    # but before the evidence recorded it, therefore meets the same unfinished switch again.
    switch = deployment_runner(
        settings,
        embedding_profile=profile,
        bundle="processing",
        migration_id="startup-" + digest(configured)[:24],
    )
    # SQLite takes its recovery point itself. The managed runner has none for embedded seekDB, and no operator
    # is present to declare one.
    policy: Literal["auto", "skip"] = "auto" if database.kind == "sqlite" else "skip"
    plan = switch.plan(backup_policy=policy)
    # An offline switch can precede vector preparation. Startup must keep the original admission error.
    if plan.pending_operation == "embedding_enablement":
        raise error
    # A pure widening is adopted. An unfinished switch recorded under this ID is this rule's own and is finished;
    # any other refuses the plan, and that refusal stands.
    unfinished = plan.state == "recovery_required"
    if not unfinished and not widens_capabilities(_persisted_processing_manifest(database), configured):
        raise error
    if plan.state != "ready":
        # Storage admission accepts a configuration that the runtime refuses only once it opens. Adopting that first
        # would leave the configuration that worked a narrowing, which only the offline switch can run.
        _check_before_adoption(settings, before_adoption)
        switch.apply(
            plan_id=plan.plan_id,
            accepted=True,
            maintenance_confirmed=True,
            backup_policy=policy,
            accept_no_backup=policy == "skip",
        )
    switch.verify()
    return _startup_plan(runner)


def next_start_adopts(settings) -> bool:
    """Whether the next start records the configured declaration: a capability widening on SQLite or embedded seekDB.

    This is the rule ``_adopt_capability_widening`` applies when a start meets the refusal of such a declaration.
    """
    from powercontext.builtin.persistence.processing_migration import widens_capabilities

    from .deployment import _migration_configuration

    return settings.database.kind in {"sqlite", "seekdb"} and widens_capabilities(
        _persisted_processing_manifest(settings.database),
        _migration_configuration(settings)["processing_manifest"],
    )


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
