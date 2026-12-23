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

"""The processing queue kept in a database table, which every node of a deployment can pop."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Select, delete, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from typing_extensions import override

from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import InvalidRepositoryArgumentError, PersistenceError
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_QUEUE_TABLE
from powercontext.builtin.runtime.processing_queue import ArtifactProcessingQueue, QueuedScope

# Without locking reads, several nodes read the same head. Leave some rows for a node outpaced by another.
_POP_OVERREAD = 2
_SKIP_LOCKED_EXTRA_WINDOWS = (0, 8, 32)


class _SkipLockedUnavailable(Exception):
    """The server rejected the locking SELECT before any rows were deleted."""


def _oldest_messages(binding_name: str) -> Select[tuple[str, int, datetime]]:
    table = ARTIFACT_PROCESSING_QUEUE_TABLE
    return (
        select(table.c.scope_id, table.c.report_generation, table.c.put_at)
        .where(table.c.binding_name == binding_name)
        .order_by(table.c.put_at, table.c.scope_id)
    )


class DatabaseArtifactProcessingQueue(ArtifactProcessingQueue):
    """Messages are rows; the node whose delete removes a row has popped it.

    The messages of one put are equally old and pop in ``scope_id`` order.
    """

    shared = True

    def __init__(self, database: AsyncDatabase) -> None:
        self._database = database
        self._skip_locked = database.engine.dialect.name == "mysql"

    @override
    async def put(self, binding_name: str, items: Sequence[QueuedScope], put_at: datetime) -> None:
        if not items:
            return
        table = ARTIFACT_PROCESSING_QUEUE_TABLE
        rows = [
            {
                "binding_name": binding_name,
                "scope_id": item.scope_id,
                "put_at": put_at,
                "report_generation": item.report_generation,
            }
            for item in items
        ]
        async with self._database.transaction() as connection:
            # One statement with every row: a driver may send a parameter list as one statement per row.
            if connection.dialect.name == "sqlite":
                statement = sqlite_insert(table).values(rows).on_conflict_do_nothing()
            elif connection.dialect.name == "mysql":
                # An update that changes nothing keeps a queued message as it is. INSERT IGNORE has the
                # same result but OceanBase runs it row by row: 220 ms for 100 new rows against 10 ms.
                statement = mysql_insert(table).values(rows)
                statement = statement.on_duplicate_key_update(binding_name=statement.inserted.binding_name)
            else:
                raise InvalidRepositoryArgumentError("dialect", "unsupported processing queue dialect")
            await connection.execute(statement)

    @override
    async def pop(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]:
        if limit <= 0:
            return ()
        if self._skip_locked:
            try:
                return await self._pop_available(binding_name, limit)
            except _SkipLockedUnavailable:
                # Older MySQL-compatible servers can still consume with conditional deletes.
                self._skip_locked = False
        table = ARTIFACT_PROCESSING_QUEUE_TABLE
        async with self._database.transaction() as connection:
            head = (await connection.execute(_oldest_messages(binding_name).limit(limit * _POP_OVERREAD))).all()
        if not head:
            return ()
        taken: list[QueuedScope] = []
        # The deletes share one short transaction. Nodes delete in the same order, so one that meets a
        # row another node is removing waits for that node's commit and then finds the row gone.
        async with self._database.transaction() as connection:
            for scope_id, report_generation, put_at in head:
                if len(taken) == limit:
                    break
                removed = await connection.execute(
                    delete(table).where(
                        table.c.binding_name == binding_name,
                        table.c.scope_id == scope_id,
                        # A message put again since the read is another message.
                        table.c.report_generation == report_generation,
                        table.c.put_at == put_at,
                    )
                )
                if removed.rowcount == 1:
                    taken.append(QueuedScope(scope_id, report_generation, put_at))
        return tuple(taken)

    async def _pop_available(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]:
        table = ARTIFACT_PROCESSING_QUEUE_TABLE
        statement = _oldest_messages(binding_name).with_for_update(skip_locked=True)
        async with self._database.transaction() as connection:
            # OceanBase 4.3.5 applies LIMIT before skipping locked rows. Widen a short read only when
            # committed rows exist beyond the current window, bounding both empty-poll queries and locks.
            head = ()
            for index, extra in enumerate(_SKIP_LOCKED_EXTRA_WINDOWS):
                window = limit + extra
                try:
                    head = (await connection.execute(statement.limit(window))).all()
                except DBAPIError as error:
                    if error.connection_invalidated or mysql_error_code(error) not in {1064, 1235}:
                        raise
                    raise _SkipLockedUnavailable from error
                if len(head) >= limit or index == len(_SKIP_LOCKED_EXTRA_WINDOWS) - 1:
                    break
                more = await connection.scalar(
                    select(1).select_from(table).where(table.c.binding_name == binding_name).offset(window).limit(1)
                )
                if more is None:
                    break
            if not head:
                return ()
            # The row locks pin each message's generation and put time until commit.
            taken = tuple(QueuedScope(*row) for row in head[:limit])
            removed = await connection.execute(
                delete(table).where(
                    table.c.binding_name == binding_name,
                    table.c.scope_id.in_([item.scope_id for item in taken]),
                )
            )
            if removed.rowcount != len(taken):
                raise PersistenceError("locked queue messages changed during pop")  # noqa: TRY003
        return taken

    @override
    async def size(self, binding_name: str) -> int:
        table = ARTIFACT_PROCESSING_QUEUE_TABLE
        async with self._database.transaction() as connection:
            count = await connection.scalar(
                select(func.count()).select_from(table).where(table.c.binding_name == binding_name)
            )
        return int(count or 0)
