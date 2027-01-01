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

"""Hold a shared-database startup lock independently of implicit DDL commits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from time import monotonic
from typing import TypeVar

from sqlalchemy import Connection, event
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.database import is_transaction_contention, storage_error_code

from .models import MigrationError, migration_storage_error
from .mysql_schema import MAINTENANCE_DDL, MAINTENANCE_TABLE, _parse_table, validate_maintenance_table

STARTUP_TIMEOUT_SECONDS = 3600
_T = TypeVar("_T")
_READ_HEAD = "SELECT version_num FROM pc_schema_revision LIMIT 2 FOR UPDATE"


def lock_revision(connection: Connection, expected_revision: str | None) -> None:
    """Compare against a current read inside the writer's transaction, never a prior snapshot."""
    rows = connection.exec_driver_sql(_READ_HEAD).scalars().all()
    expected = [] if expected_revision is None else [expected_revision]
    if rows != expected:
        raise MigrationError("schema_changed", "The migration head changed. Roll back and recheck the database.")


def _prepare(connection: Connection) -> None:
    """Bootstrap only the mutex. A competing bootstrap still needs full validation."""
    tables = connection.exec_driver_sql("SHOW FULL TABLES").scalars().all()
    if MAINTENANCE_TABLE not in tables:
        try:
            connection.exec_driver_sql(MAINTENANCE_DDL)
        except DBAPIError as error:
            if mysql_error_code(error) != 1050:
                raise
            connection.rollback()
    definition = connection.exec_driver_sql("SHOW CREATE TABLE pc_maintenance_state").one()[1]
    name, table = _parse_table(definition)
    if name != MAINTENANCE_TABLE:
        raise MigrationError("incompatible_schema", "The startup control table name is inconsistent.")
    triggers = [dict(row) for row in connection.exec_driver_sql("SHOW TRIGGERS").mappings()]
    if not validate_maintenance_table(connection, table, triggers):
        try:
            connection.exec_driver_sql("INSERT INTO pc_maintenance_state (singleton) VALUES (1)")
        except DBAPIError as error:
            if mysql_error_code(error) != 1062:
                raise
            connection.rollback()
    connection.commit()


def _guard_marker_present(guard: Connection) -> bool:
    try:
        marker = guard.exec_driver_sql("SELECT singleton FROM pc_maintenance_state WHERE singleton = 0").first()
    except DBAPIError as error:
        code = storage_error_code(error)
        if code != "storage_connection_unavailable":
            raise
        raise MigrationError(
            code,
            "Lost the connection used to check the upgrade lock. Lock ownership is unknown. "
            "Previously submitted SQL may still be running. Keep writers stopped and check database activity "
            "and other instances before retrying startup.",
        ) from error
    return marker is not None


def _acquire(guard: Connection, work: Connection) -> Callable[[], None]:
    if guard is work or any(
        session.exec_driver_sql("SELECT @@autocommit").scalar_one() != 0 for session in (guard, work)
    ):
        raise MigrationError("migration_lock_unsupported", "Startup requires two independent transactional sessions.")
    try:
        _prepare(guard)
        deadline = monotonic() + STARTUP_TIMEOUT_SECONDS
        guard.exec_driver_sql("START TRANSACTION")
        rows = (
            guard
            .exec_driver_sql("SELECT singleton FROM pc_maintenance_state WHERE singleton = 1 FOR UPDATE")
            .scalars()
            .all()
        )
    except DBAPIError as error:
        if not is_transaction_contention(error):
            raise
        raise MigrationError(
            "maintenance_busy",
            "Could not acquire the database startup lock. Another instance may be initializing or upgrading the "
            "database. Check its logs and readiness. Retry startup after it finishes.",
        ) from error
    if rows != [1]:
        raise MigrationError("migration_lock_unsupported", "Cannot lock the startup control row.")
    # A live socket alone does not establish transaction ownership. This
    # uncommitted row disappears on server rollback or session loss. No guard
    # transaction is ever committed and no claimant ID or lease is persisted.
    guard.exec_driver_sql("INSERT INTO pc_maintenance_state (singleton) VALUES (0)")
    transaction = guard.get_transaction()
    session = work.connection

    def verify() -> None:
        # The marker query itself can cross the deadline.
        if (
            monotonic() >= deadline
            or guard.invalidated
            or guard.get_transaction() is not transaction
            or work.invalidated
            or work.connection is not session
            or not _guard_marker_present(guard)
            or monotonic() >= deadline
        ):
            raise MigrationError(
                "migration_lock_lost", "Startup lost the original database transaction. Stop and retry."
            )

    # A committed marker would mean this backend cannot provide the required
    # transaction isolation. Never proceed under such a lock.
    work.rollback()
    if work.exec_driver_sql("SELECT singleton FROM pc_maintenance_state LIMIT 2").scalars().all() != [1]:
        raise MigrationError("migration_lock_unsupported", "The startup transaction is not isolated.")
    if "pc_schema_revision" in work.exec_driver_sql("SHOW FULL TABLES").scalars().all():
        # Drain an old, already-running data or publication transaction.
        # Every later write still needs its own predecessor check.
        work.exec_driver_sql(_READ_HEAD).all()
    work.rollback()
    verify()
    return verify


def _rollback(connection: Connection, failure: BaseException | None, *, commit_hook: bool = False) -> None:
    if connection.closed or connection.invalidated:
        return
    try:
        if isinstance(failure, asyncio.CancelledError):
            # After timeout, avoid waiting for either a rollback or a graceful
            # QUIT. The dedicated aiomysql driver closes its socket locally.
            raw = connection.connection.driver_connection
            if raw is not None:
                raw.close()
            connection.invalidate()
        else:
            (connection.connection if commit_hook else connection).rollback()
    except Exception:
        with suppress(Exception):
            connection.invalidate()
        if failure is None:
            raise
        failure.add_note("Could not confirm startup session cleanup.")


@contextmanager
def _release_on_exit(connection: Connection) -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        _rollback(connection, error)
        raise
    else:
        _rollback(connection, None)


def guarded_startup(guard: Connection, work: Connection, operation: Callable[[Callable[[], None]], _T]) -> _T:
    """Bind the guard to the entire chain and stop dispatch on lost ownership.

    This cannot cancel requests already dispatched on the work connection.
    Deciding whether an interrupted DDL is safe to replay belongs to the runner.
    """

    def before_statement(_conn, _cursor, statement, _parameters, _context, _many):
        if not statement.lstrip().upper().startswith(("SELECT ", "SHOW ")):
            verify()

    def before_commit(conn: Connection) -> None:
        try:
            verify()
        except BaseException as error:
            # SQLAlchemy deactivates the transaction if a commit hook
            # raises. Roll back the driver here while W is still pinned.
            _rollback(conn, error, commit_hook=True)
            raise

    try:
        with _release_on_exit(guard), _release_on_exit(work):
            verify = _acquire(guard, work)
            event.listen(work, "before_cursor_execute", before_statement)
            event.listen(work, "commit", before_commit)
            try:
                result = operation(verify)
                verify()
                return result
            finally:
                event.remove(work, "before_cursor_execute", before_statement)
                event.remove(work, "commit", before_commit)
    except SQLAlchemyError as error:
        if storage := migration_storage_error(error):
            raise storage from error
        raise MigrationError("recovery_required", "Cannot confirm the startup transaction or its result.") from error
