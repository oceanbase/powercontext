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

"""Async engine ownership and explicit transaction boundaries."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from sqlite3 import (
    SQLITE_AUTH,
    SQLITE_CANTOPEN,
    SQLITE_INTERRUPT,
    SQLITE_PERM,
    SQLITE_READONLY,
    SQLITE_READONLY_DBMOVED,
    SQLITE_READONLY_ROLLBACK,
)
from typing import Any

from aiosqlite import Connection as SQLiteConnection
from aiosqlite import Cursor as SQLiteCursor
from sqlalchemy import Table, event
from sqlalchemy.engine import Connection
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.exc import DBAPIError, OperationalError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.errors import DatabaseClosedError, PersistenceError

# Repositories that read a whole Scope selection in one statement chunk it to stay
# below the lowest bind-parameter ceiling across the supported backends.
SELECTION_BATCH_SIZE = 500

# Statements that store nothing; a raw WITH statement in this package only reads. Any other statement counts as a write.
_READ = re.compile(
    r"\s*(?:SELECT|WITH|VALUES|EXPLAIN|PRAGMA|SHOW|SET|BEGIN|START|SAVEPOINT|RELEASE|ROLLBACK)\b", re.IGNORECASE
)


class ModelUsageAttemptExpired(TimeoutError):
    """A usage attempt stopped before its body could commit.

    Raised only where the record cannot have been applied, which is the same
    rollback-safe shape as a lost race: the recorder may spend more of the same
    record budget on another attempt. A deadline that may have raced a commit
    stays a plain ``TimeoutError``, because repeating that one could count the
    same usage twice.
    """


@asynccontextmanager
async def _expiring(deadline: float) -> AsyncIterator[None]:
    """Bound a step that cannot have applied anything when it expires.

    Guard acquisition and checkout run before the body, so an expired step
    leaves the record unapplied and worth another attempt within its budget.
    """

    try:
        async with asyncio.timeout_at(deadline):
            yield
    except TimeoutError as error:
        raise ModelUsageAttemptExpired from error


async def begin_mysql_read_snapshot(connection: AsyncConnection) -> None:
    """Start an owned read snapshot without changing the session default.

    The caller owns a fresh connection and must close or roll it back afterward.
    Never use this inside a transaction that has already read business data.
    """
    try:
        await connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        await connection.exec_driver_sql("START TRANSACTION WITH CONSISTENT SNAPSHOT")
    except BaseException:
        # A one-shot setting may have applied before START failed or was
        # cancelled. Pool rollback alone does not consume that setting.
        await connection.invalidate()
        raise


class _TrackedWork:
    """What one unit of work, such as an HTTP request and the tasks it starts, may have stored."""

    def __init__(self, ignored: Collection[Table]) -> None:
        self.ignored = frozenset(ignored)
        self.may_have_committed = False


_TRACKED_WORK: ContextVar[_TrackedWork | None] = ContextVar("powercontext_tracked_work", default=None)


@contextmanager
def track_committed_writes(*, ignoring: Collection[Table] = ()) -> Iterator[None]:
    """Remember whether the enclosed work commits a write to any table outside ``ignoring``.

    Such a write also counts for tracked work around this block, for example a request that calls the Server in process.
    """

    work = _TrackedWork(ignoring)
    token = _TRACKED_WORK.set(work)
    try:
        yield
    finally:
        _TRACKED_WORK.reset(token)
        if work.may_have_committed:
            mark_committed_write()


def mark_committed_write() -> None:
    """Record that the tracked work may have committed a write, for example in another process."""

    work = _TRACKED_WORK.get()
    if work is not None:
        work.may_have_committed = True


def nothing_committed() -> bool:
    """Whether the tracked work has certainly stored nothing, so that repeating it is safe."""

    work = _TRACKED_WORK.get()
    return work is not None and not work.may_have_committed


class _TransactionWrites:
    """Notice the writes of one transaction, and record them in the tracked work once they may be committed."""

    def __init__(self, connection: AsyncConnection) -> None:
        self._wrote = False
        work = _TRACKED_WORK.get()
        if work is not None and not work.may_have_committed:
            self._ignored = work.ignored
            event.listen(connection.sync_connection, "after_cursor_execute", self._executed)

    def _executed(
        self,
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: object,
        context: DefaultExecutionContext,
        executemany: bool,
    ) -> None:
        if context.isinsert or context.isupdate or context.isdelete:
            self._wrote |= getattr(context.invoked_statement, "table", None) not in self._ignored
        elif not _READ.match(statement):
            self._wrote = True

    @contextmanager
    def committing(self) -> Iterator[None]:
        rolled_back = False
        try:
            yield
        except DBAPIError as error:
            rolled_back = is_transaction_contention(error)
            raise
        finally:
            # After any other failed commit, the writes may still be stored.
            if self._wrote and not rolled_back:
                mark_committed_write()


class AsyncDatabase:
    """Own or attach to one SQLAlchemy async engine.

    Repositories receive the yielded ``AsyncConnection`` and never own this
    object. Closing an attached database leaves the caller's engine available.
    """

    def __init__(self, engine: AsyncEngine, *, owns_engine: bool, shared_connection: bool = False) -> None:
        self._engine = engine
        self._owns_engine = owns_engine
        self._closed = False
        self._closing = False
        self._active_transactions = 0
        self._state_changed = asyncio.Condition()
        self._close_lock = asyncio.Lock()
        # In-memory SQLite shares one physical connection. Its transactions
        # cannot overlap, including read snapshots used by tag pagination.
        self._shared_connection_lock = asyncio.Lock() if shared_connection else None
        self._transaction_owner: asyncio.Task[object] | None = None
        self._shared_connection: AsyncConnection | None = None

    @classmethod
    def attach(cls, engine: AsyncEngine, /) -> AsyncDatabase:
        """Use a caller-owned async engine without taking disposal ownership."""

        return cls(engine, owns_engine=False)

    @classmethod
    def own(cls, engine: AsyncEngine, /, *, shared_connection: bool = False) -> AsyncDatabase:
        """Take disposal ownership of an already configured async engine."""

        return cls(engine, owns_engine=True, shared_connection=shared_connection)

    @property
    def engine(self) -> AsyncEngine:
        """Return the upstream engine used by this database."""

        return self._engine

    def owns_shared_transaction(self) -> bool:
        """Return whether this task can reuse the shared connection for nested transactions."""
        return self._shared_connection is not None and self._transaction_owner is asyncio.current_task()

    @asynccontextmanager
    async def transaction(self, *, consistent_snapshot: bool = False) -> AsyncIterator[AsyncConnection]:
        """Yield an owned transaction, optionally pinning its short read snapshot.

        MySQL snapshot isolation applies only to this transaction. Nested
        in-memory SQLite reads retain their caller's transaction and writes.
        An already borrowed MySQL transaction cannot be upgraded in place.
        """

        connection = self._shared_connection if self.owns_shared_transaction() else None
        if connection is not None:
            # Nested lookups join their caller's transaction. Only its owner
            # runs connection cleanup, so nested exits cannot close its cursors.
            if consistent_snapshot and connection.dialect.name != "sqlite":
                raise PersistenceError("cannot establish a snapshot inside an existing transaction")  # noqa: TRY003
            async with connection.begin_nested() if consistent_snapshot else nullcontext():
                yield connection
            return
        context = self._transaction(consistent_snapshot=consistent_snapshot)
        connection = await context.__aenter__()
        writes = _TransactionWrites(connection)
        sqlite_stop = None
        sqlite_cursors: Collection[SQLiteCursor] | None = None
        info: dict[str, Any] | None = None
        if connection.dialect.name == "sqlite":
            # Hold the info dict itself. `connection.info` re-resolves the DBAPI
            # connection and raises once it has been invalidated, and cleanup has
            # to survive that.
            info = connection.info
            sqlite_stop = info.get("_powercontext_sqlite_stop")
            sqlite_cursors = info.get("_powercontext_sqlite_cursors")
            # An interrupt recorded by a statement outside this transaction (the
            # usage recorder owns its own) must not fail this one.
            info.pop("_powercontext_sqlite_interrupted", None)
        try:
            yield connection
        except BaseException as error:
            if info is not None:
                info.pop("_powercontext_sqlite_interrupted", None)
            await _finish_transaction(context, connection, error, sqlite_stop, sqlite_cursors)
            raise
        if info is not None and info.pop("_powercontext_sqlite_interrupted", False):
            # An interrupted statement rolled SQLite's whole native transaction
            # back, so writes that already reported success are gone. Committing
            # now would persist only the later ones; fail the transaction instead.
            interrupted = PendingRollbackError(
                "The transaction was interrupted, so its earlier writes were rolled back.", code="8s2b"
            )
            await _finish_transaction(context, connection, interrupted, sqlite_stop, sqlite_cursors)
            raise interrupted
        try:
            with writes.committing():
                await context.__aexit__(None, None, None)
        finally:
            # The commit itself can be cancelled, and its error handler records the
            # mark after the check above; clear it so the next borrower of this
            # pooled connection cannot inherit an interrupt that was not theirs.
            if info is not None:
                info.pop("_powercontext_sqlite_interrupted", None)

    @asynccontextmanager
    async def _transaction(self, *, consistent_snapshot: bool = False) -> AsyncIterator[AsyncConnection]:
        owner = asyncio.current_task()
        async with self._state_changed:
            if self._closed or self._closing:
                raise DatabaseClosedError
            self._active_transactions += 1
        try:
            guard = self._shared_connection_lock if self._shared_connection_lock is not None else nullcontext()
            async with guard, self._engine.begin() as connection:
                if connection.dialect.name == "mysql":
                    # The MySQL dialect's begin hook is a no-op. Explicitly start
                    # the owned transaction even when the server session uses autocommit.
                    if consistent_snapshot:
                        await begin_mysql_read_snapshot(connection)
                    else:
                        await connection.exec_driver_sql("START TRANSACTION")
                snapshot = nullcontext()
                if consistent_snapshot and connection.dialect.name == "sqlite":
                    # SQLAlchemy's logical begin does not start a native SQLite
                    # transaction for SELECT. One native BEGIN pins a fresh
                    # owned snapshot. Retain a SAVEPOINT if the attached driver
                    # has already started a physical transaction.
                    driver = (await connection.get_raw_connection()).driver_connection
                    if isinstance(driver, SQLiteConnection) and not driver.in_transaction:
                        await connection.exec_driver_sql("BEGIN")
                    else:
                        snapshot = connection.begin_nested()
                if self._shared_connection_lock is not None:
                    self._transaction_owner = owner
                    self._shared_connection = connection
                try:
                    async with snapshot:
                        yield connection
                finally:
                    self._transaction_owner = None
                    self._shared_connection = None
        finally:
            async with self._state_changed:
                self._active_transactions -= 1
                self._state_changed.notify_all()

    @asynccontextmanager
    async def statistics_transaction(self, timeout_seconds: float) -> AsyncIterator[AsyncConnection]:
        """Own a bounded statistics transaction, never join a caller's transaction.

        Call only outside a business transaction. SQLite SQL is interrupted
        natively, not by cancelling SQLAlchemy (which invalidates its connection
        and destroys a StaticPool's in-memory database). A step that expires
        before the body commits raises ``ModelUsageAttemptExpired``; only the
        usage recorders retry that rollback-safe outcome.
        """

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        async with self._state_changed:
            if self._closed or self._closing:
                raise DatabaseClosedError
            self._active_transactions += 1
        guard = self._shared_connection_lock
        acquired = False
        try:
            if guard is not None:
                # Cancellation is safe here: no driver operation has started.
                async with _expiring(deadline):
                    await guard.acquire()
                acquired = True
            connection = self._engine.connect()
            try:
                # Pool timeout only bounds waiting for a slot, not pre-ping or
                # the driver's handshake. SQLAlchemy returns an interrupted
                # checkout to the pool; aiomysql closes cancelled socket reads.
                async with _expiring(deadline):
                    await connection.start()
                if connection.dialect.name == "sqlite":
                    async with _sqlite_model_usage_transaction(connection, deadline):
                        yield connection
                else:
                    async with _mysql_model_usage_transaction(connection, deadline):
                        yield connection
            finally:
                # A completed checkout belongs to us, even if cancellation
                # arrives before the transaction starts. Keep the shared lock
                # until close finishes so pool reset cannot roll back business.
                if connection.sync_connection is not None:
                    await connection.close()
        finally:
            if acquired and guard is not None:
                guard.release()
            async with self._state_changed:
                self._active_transactions -= 1
                self._state_changed.notify_all()

    def connection(
        self,
        bound: AsyncConnection | None = None,
    ) -> AbstractAsyncContextManager[AsyncConnection]:
        """Use ``bound`` when supplied, otherwise own a transaction."""

        return self.transaction() if bound is None else nullcontext(bound)

    async def wait_for_idle(self, timeout_seconds: float) -> None:
        """Give active transactions a bounded head start without reserving a connection.

        This is a scheduling hint only. New transactions can enter at any time.
        """
        async with self._state_changed:
            if self._active_transactions:
                try:
                    async with asyncio.timeout(timeout_seconds):
                        await self._state_changed.wait_for(lambda: self._active_transactions == 0)
                except TimeoutError:
                    pass

    async def ping(self) -> None:
        """Verify that the configured database can execute a trivial query."""

        async with self.transaction() as connection:
            await connection.exec_driver_sql("SELECT 1")

    async def close(self) -> None:
        """Drain active transactions, then dispose only an owned engine."""

        async with self._close_lock:
            if self._closed:
                return
            async with self._state_changed:
                self._closing = True
                try:
                    await self._state_changed.wait_for(lambda: self._active_transactions == 0)
                except BaseException:
                    self._closing = False
                    self._state_changed.notify_all()
                    raise
            try:
                if self._owns_engine:
                    await self._engine.dispose()
            except BaseException:
                async with self._state_changed:
                    self._closing = False
                    self._state_changed.notify_all()
                raise
            async with self._state_changed:
                self._closed = True
                self._closing = False
                self._state_changed.notify_all()


async def _retire_cancelled_connection(
    connection: AsyncConnection,
    error: BaseException,
    sqlite_cursors: Collection[SQLiteCursor] | None,
) -> None:
    """Close a cancelled connection's native cursor, then discard a dead driver."""

    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if sqlite_cursors and isinstance(driver, SQLiteConnection) and driver._running:
        # A cancelled await leaves the native cursor held by the exception stack;
        # rollback cannot complete until it closes.
        for cursor in tuple(sqlite_cursors):
            await cursor.close()
    if _driver_is_dead(driver, connection.dialect.name):
        # A cancelled invalidate can close the driver before updating SQLAlchemy's state.
        await connection.invalidate(error)


def _driver_is_dead(driver: object, dialect_name: str) -> bool:
    """Report whether a cancelled driver already exited and must not be reused."""

    if isinstance(driver, SQLiteConnection):
        return not driver._running
    if dialect_name == "mysql":
        from aiomysql import Connection as MySQLConnection

        return isinstance(driver, MySQLConnection) and driver.closed
    return False


async def _finish_transaction(
    context: AbstractAsyncContextManager[AsyncConnection],
    connection: AsyncConnection,
    error: BaseException,
    sqlite_stop: Callable[[], asyncio.Future[object] | None] | None,
    sqlite_cursors: Collection[SQLiteCursor] | None = None,
) -> None:
    """Retire a failed transaction before its error propagates to the caller."""

    async def finish() -> None:
        try:
            if isinstance(error, asyncio.CancelledError) and not connection.closed:
                if not connection.invalidated:
                    await _retire_cancelled_connection(connection, error, sqlite_cursors)
                if connection.invalidated and sqlite_stop is not None:
                    stopped = sqlite_stop()
                    if stopped is not None:
                        await stopped
        finally:
            await context.__aexit__(type(error), error, error.__traceback__)

    finishing = asyncio.create_task(finish(), name="powercontext-transaction-cleanup")
    interrupted = None
    # Keep connection ownership until cleanup finishes, even under repeated cancellation.
    while not finishing.done():
        try:
            await asyncio.shield(finishing)
        except asyncio.CancelledError as cancellation:
            interrupted = cancellation
    finishing.result()
    if interrupted is not None:
        raise interrupted


@asynccontextmanager
async def _sqlite_model_usage_transaction(connection: AsyncConnection, deadline: float) -> AsyncIterator[None]:
    driver = (await connection.get_raw_connection()).driver_connection
    if not isinstance(driver, SQLiteConnection):
        raise TypeError("model usage requires the aiosqlite driver")  # noqa: TRY003
    loop = asyncio.get_running_loop()
    remaining = deadline - loop.time()
    if remaining <= 0:
        # No usage statement ran. The recorder owns the batch deadline and
        # decides whether a fresh attempt can use its remaining budget.
        raise ModelUsageAttemptExpired
    # The worker thread uses a monotonic clock, not the event loop's clock API.
    stop_at = time.monotonic() + remaining
    async with driver.execute("PRAGMA busy_timeout") as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("SQLite did not return busy_timeout")  # noqa: TRY003
    busy_timeout = int(row[0])
    timer: asyncio.TimerHandle | None = None
    interrupted = False

    def _past_deadline() -> int:
        # Abort at most one statement, then stop voting. A handler left installed
        # by a cancelled cleanup would otherwise keep its already-expired deadline
        # and interrupt every later statement on this pooled connection.
        nonlocal interrupted
        if interrupted:
            return 0
        if time.monotonic() >= stop_at:
            interrupted = True
            return 1
        return 0

    try:
        # The recorder's own consumer owns this connection and its budget, so
        # waiting out a concurrent business writer here cannot consume a model
        # deadline. Bound the wait by the same deadline that stops the work:
        # abandoning on first contact would drop most records on file-backed
        # SQLite, where one writer at a time is the normal state.
        acquire_timeout_ms = max(int(remaining * 1000), 1)
        async with driver.execute(f"PRAGMA busy_timeout = {acquire_timeout_ms}"):
            pass
        await driver.set_progress_handler(_past_deadline, 1_000)
        # aiosqlite.interrupt() itself calls sqlite3.Connection.interrupt directly,
        # without queuing work. Use that same thread-safe primitive in a timer so
        # each record needs no additional asyncio task.
        timer = loop.call_at(deadline, driver._conn.interrupt)
        async with _sqlite_usage_attempt(connection, deadline):
            yield
        # busy_timeout stays bounded through COMMIT and any automatic ROLLBACK.
    finally:
        if timer is not None:
            timer.cancel()
        await _restore_sqlite_usage_connection(driver, busy_timeout)
    # SQLite cannot interrupt a user-defined function or a blocked filesystem
    # syscall. Await native cleanup rather than falsely report it as cancelled.


@asynccontextmanager
async def _sqlite_usage_attempt(connection: AsyncConnection, deadline: float) -> AsyncIterator[None]:
    """Repeat only an expired body, never an interruption with an unknown commit."""

    loop = asyncio.get_running_loop()
    committing = False
    try:
        async with connection.begin():
            if loop.time() >= deadline:
                raise ModelUsageAttemptExpired
            # sqlite3's legacy mode does not begin a transaction for SELECT.
            # Include the Scope existence read in the write's actual snapshot.
            await connection.exec_driver_sql("BEGIN")
            yield
            # Native interruption and a body that returns after its slice are
            # both unapplied attempts. Let the recorder spend its remaining budget.
            if loop.time() >= deadline:
                raise ModelUsageAttemptExpired
            committing = True
    except OperationalError as error:
        # The transaction has rolled back. Connection-level restoration must
        # also succeed before the enclosing context can return this expiry.
        sqlite_code = getattr(error.orig, "sqlite_errorcode", None)
        if not committing and sqlite_code == SQLITE_INTERRUPT and loop.time() >= deadline:
            raise ModelUsageAttemptExpired from error
        raise


def _disabled_progress() -> int:
    """Unused callback for disabling SQLite's progress handler."""

    # SQLite disables the handler when its step count is below one, so this is
    # never invoked; it only satisfies the driver's callable-only signature.
    return 0


async def _restore_sqlite_usage_connection(driver: SQLiteConnection, busy_timeout: int) -> None:
    """Undo this write's connection-level changes, each step independently.

    A step that fails or is cancelled must not skip the rest: a pooled connection
    left with a truncated busy_timeout makes every later business write fail
    early, and one left with an open transaction keeps holding the write lock.
    """

    try:
        await driver.set_progress_handler(_disabled_progress, 0)
    finally:
        try:
            if driver.in_transaction:
                await driver.rollback()
        finally:
            async with driver.execute(f"PRAGMA busy_timeout = {busy_timeout}"):
                pass


@asynccontextmanager
async def _mysql_model_usage_transaction(connection: AsyncConnection, deadline: float) -> AsyncIterator[None]:
    # OceanBase's official async dialect uses aiomysql. Its cancellation path
    # closes the socket; reject other drivers instead of guessing server options.
    from aiomysql import Connection as MySQLConnection

    driver = (await connection.get_raw_connection()).driver_connection
    if connection.dialect.name != "mysql" or not isinstance(driver, MySQLConnection):
        raise TypeError("model usage requires the aiomysql driver")  # noqa: TRY003
    timer = asyncio.get_running_loop().call_at(deadline, driver.close)
    try:
        async with asyncio.timeout_at(deadline), connection.begin():
            await connection.exec_driver_sql("START TRANSACTION")
            yield
    finally:
        timer.cancel()
        if driver.closed:
            # Never return a timed-out socket to the pool. A lost COMMIT reply is
            # an unknown outcome, not permission to repeat the increment.
            await connection.invalidate()


def is_transaction_contention(error: DBAPIError) -> bool:
    """Recognize only rollback-safe SQLite busy and MySQL transaction conflicts."""
    original = error.orig
    sqlite_code = getattr(original, "sqlite_errorcode", None)
    if isinstance(sqlite_code, int) and sqlite_code & 0xFF in {5, 6}:
        return True
    return mysql_error_code(error) in {1205, 1213}


def storage_error_code(error: DBAPIError) -> str | None:
    """Recognize driver evidence without parsing SQL, parameters or exception text."""
    if is_transaction_contention(error):
        return "storage_lock_contention"
    code = mysql_error_code(error)
    sqlite_code = getattr(error.orig, "sqlite_errorcode", None)
    if isinstance(sqlite_code, int):
        primary = sqlite_code & 0xFF
        if primary == SQLITE_CANTOPEN:
            return "storage_connection_unavailable"
        if primary in {SQLITE_AUTH, SQLITE_PERM, SQLITE_READONLY} and sqlite_code not in {
            SQLITE_READONLY_DBMOVED,
            SQLITE_READONLY_ROLLBACK,
        }:
            return "database_access_denied"
    if code in {1044, 1045, 1130, 1142, 1143, 1227}:
        return "database_access_denied"
    if error.connection_invalidated or code in {1040, 1203, 2002, 2003, 2006, 2013, 2055}:
        return "storage_connection_unavailable"
    return None
