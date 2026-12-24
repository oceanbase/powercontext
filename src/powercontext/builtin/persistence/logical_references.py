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

"""Enforce the Server's logical references inside managed native transactions.

The same table definitions still provide physical constraints for SQLite and
unmanaged stores. Repository and archive writes use SQLAlchemy Core, so a
connection-local execution hook covers bulk operations and savepoints without
changing caller-owned engines or intercepting the migration runner's raw SQL.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from sqlalchemy import (
    Column,
    Connection,
    Delete,
    ForeignKeyConstraint,
    Insert,
    Table,
    Update,
    delete,
    event,
    select,
    tuple_,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.elements import BindParameter, ClauseElement, Null

from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.tables import SHARED_METADATA

_Key = tuple[Any, ...]
_Row = Mapping[Any, Any]
_CASCADE = object()
_ORDER = SHARED_METADATA.sorted_tables


class _UnsupportedWrite(PersistenceError):
    def __init__(self) -> None:
        super().__init__("Managed references require explicit insert rows or a single selection with bound key values")


def _parent_columns(fk: ForeignKeyConstraint) -> tuple[Column[Any], ...]:
    return tuple(element.column for element in fk.elements)


def _relations():
    children: dict[Table, list[ForeignKeyConstraint]] = defaultdict(list)
    parents: dict[Table, list[ForeignKeyConstraint]] = defaultdict(list)
    for table in _ORDER:
        for fk in sorted(table.foreign_key_constraints, key=lambda key: (key.referred_table.name, key.column_keys)):
            parents[table].append(fk)
            children[fk.referred_table].append(fk)
    return dict(parents), dict(children)


_PARENTS, _CHILDREN = _relations()


def _key(row: _Row, columns: Iterable[Column[Any]]) -> _Key:
    return tuple(row.get(col.name) for col in columns)


def _matches(columns: Sequence[Column[Any]], keys: Sequence[_Key]):
    if len(columns) == 1:
        return columns[0].in_([key[0] for key in keys])
    return tuple_(*columns).in_(keys)


def _batches(keys: Iterable[_Key]):
    ordered = sorted(set(keys))
    for start in range(0, len(ordered), SELECTION_BATCH_SIZE):
        yield ordered[start : start + SELECTION_BATCH_SIZE]


def _require_parents(
    connection: Connection,
    rows: Sequence[_Row],
    refs: Iterable[ForeignKeyConstraint],
    *,
    ordered_insert: bool = False,
) -> None:
    # Both ends of a Scope link may lock the same parent table. Combine their
    # keys and lock in index order, including across a bulk archive restore.
    requested: dict[tuple[Column[Any], ...], set[_Key]] = defaultdict(set)
    for fk in refs:
        columns = _parent_columns(fk)
        prior: set[_Key] = set()
        for row in rows:
            key = _key(row, fk.columns)
            if None not in key and key not in prior:  # MATCH SIMPLE permits partial composite nulls.
                requested[columns].add(key)
            if ordered_insert and fk.referred_table is fk.table:
                # A plain bulk INSERT can reference a Scope inserted earlier
                # in the same batch. A skipped row (INSERT IGNORE) cannot.
                prior.add(_key(row, columns))
    for columns, keys in requested.items():
        for batch in _batches(keys):
            query = select(*columns).where(_matches(columns, batch)).order_by(*columns).with_for_update(read=True)
            found = {tuple(row) for row in connection.execute(query)}
            if found != set(batch):
                raise IntegrityError(None, None, ValueError("Missing parent for a managed reference"))


def _target_columns(table: Table) -> tuple[Column[Any], ...]:
    # The legacy entry-head reference includes a non-primary unique-key column.
    columns = dict.fromkeys(table.primary_key.columns)
    for fk in _CHILDREN.get(table, ()):
        columns.update(dict.fromkeys(_parent_columns(fk)))
    return tuple(columns)


def _dependent_rows(
    connection: Connection, fk: ForeignKeyConstraint, parents: Iterable[_Row], *, first_only: bool = False
):
    child = fk.table
    columns = _parent_columns(fk)
    for batch in _batches(_key(row, columns) for row in parents):
        query = (
            select(*_target_columns(child))
            .where(_matches(tuple(fk.columns), batch))
            .order_by(*child.primary_key.columns)
            .with_for_update()
        )
        if first_only:
            query = query.limit(1)
        yield from connection.execute(query).mappings()


def _cascade_targets(connection: Connection, table: Table, rows: Sequence[_Row]):
    # Traverse the registered acyclic cascade graph in dependency order. Two
    # paths can reach the same candidate head, and a policy removed by this
    # operation may also hold a RESTRICT reference to that head.
    targets = {table: {_key(row, table.primary_key.columns): row for row in rows}}
    for parent in _ORDER:
        if parent not in targets:
            continue
        for fk in _CHILDREN.get(parent, ()):
            if fk.ondelete == "CASCADE":
                for child in _dependent_rows(connection, fk, targets[parent].values()):
                    targets.setdefault(fk.table, {})[_key(child, fk.table.primary_key.columns)] = child
    return targets


def _delete_dependents(connection: Connection, table: Table, rows: Sequence[_Row]) -> None:
    targets = _cascade_targets(connection, table, rows)
    for parent, selected in targets.items():
        for fk in _CHILDREN.get(parent, ()):
            if fk.ondelete == "RESTRICT":
                for child in _dependent_rows(connection, fk, selected.values(), first_only=fk.table not in targets):
                    if _key(child, fk.table.primary_key.columns) not in targets.get(fk.table, {}):
                        raise IntegrityError(None, None, ValueError("A managed reference prevents deletion"))
    # No write until all RESTRICT checks pass. The original statement deletes
    # its own locked rows and returns their row count to the repository.
    for child in reversed(_ORDER):
        if child is table or child not in targets:
            continue
        for keys in _batches(targets[child]):
            statement = delete(child).where(_matches(tuple(child.primary_key.columns), keys))
            connection.execute(statement.execution_options(pc_cascade=_CASCADE))


def _values(statement: Insert | Update, parameters: _Row, names: set[str]) -> dict[str, Any]:
    # Core stores values bound with .values() separately from execute()'s
    # parameters. Only scalar assignments can establish an exact referenced key.
    result = {}
    # SQLAlchemy 2.0 stores ordered UPDATEs separately. In 2.1 those
    # assignments are part of the ordinary value mapping as well.
    assignments = getattr(statement, "_ordered_values", None) or (statement._values or {}).items()
    for column, value in assignments:
        name = column if isinstance(column, str) else column.name
        if name not in names or value is statement.table.c[name]:
            continue
        if isinstance(value, BindParameter):
            if value.callable is not None:
                raise _UnsupportedWrite
            result[name] = parameters.get(value.key, value.value)
        elif isinstance(value, Null):
            result[name] = None
        else:
            raise _UnsupportedWrite
    result.update((name, value) for name, value in parameters.items() if name in names)
    return result


def _insert(connection: Connection, statement: Insert, batches: Sequence[_Row]) -> None:
    refs = _PARENTS.get(statement.table)
    if not refs:
        return
    if statement.select is not None or getattr(statement, "_post_values_clause", None) is not None:
        raise _UnsupportedWrite
    names = {name for fk in refs for name in fk.column_keys}
    if statement._multi_values:
        rows = []
        for values in statement._multi_values:
            for row in values:
                if not isinstance(row, Mapping) or any(isinstance(value, ClauseElement) for value in row.values()):
                    raise _UnsupportedWrite
                rows.append({key.name if isinstance(key, Column) else key: value for key, value in row.items()})
    elif statement._values:
        rows = [_values(statement, row, names) for row in batches]
    else:
        rows = list(batches)
    _require_parents(connection, rows, refs, ordered_insert=len(rows) > 1 and not statement._prefixes)


def _lock_targets(connection: Connection, statement: Update | Delete, parameters: _Row, columns: Sequence[Column[Any]]):
    primary = tuple(cast(Table, statement.table).primary_key.columns)
    query = select(*columns).order_by(*primary).with_for_update()
    if statement.whereclause is not None:
        query = query.where(statement.whereclause)
    rows = connection.execute(query, parameters).mappings().all()
    # Prevent phantoms from entering the mutation after taking the row locks.
    guarded = statement.where(_matches(primary, [_key(row, primary) for row in rows]))
    return guarded, rows


def _update(connection: Connection, statement: Update, parameters: _Row):
    table = cast(Table, statement.table)
    columns = dict.fromkeys(_target_columns(table))
    for fk in _PARENTS.get(table, ()):
        columns.update(dict.fromkeys(fk.columns))
    changes = _values(statement, parameters, {column.name for column in columns})
    if not changes:
        return statement
    guarded, rows = _lock_targets(connection, statement, parameters, tuple(columns))
    for fk in _CHILDREN.get(table, ()):
        # All registered references restrict updates to the referenced key.
        changed = [
            row
            for row in rows
            if any(col.name in changes and changes[col.name] != row[col.name] for col in _parent_columns(fk))
        ]
        if not changed:
            continue
        # A simultaneous rename and reparent must not validate an outgoing
        # reference against the same row's disappearing key.
        removed = {_key(row, _parent_columns(fk)) for row in changed} if fk.table is table else set()
        if (removed and any(_key({**row, **changes}, fk.columns) in removed for row in rows)) or next(
            _dependent_rows(connection, fk, changed, first_only=True), None
        ) is not None:
            raise IntegrityError(None, None, ValueError("A managed reference prevents key update"))
    affected = [fk for fk in _PARENTS.get(table, ()) if not changes.keys().isdisjoint(fk.column_keys)]
    _require_parents(connection, [{**row, **changes} for row in rows], affected)
    return guarded


def _before_execute(connection: Connection, statement, multiparams, params, options):
    if isinstance(statement, Insert):
        _insert(connection, statement, multiparams or [params])
    elif isinstance(statement, (Delete, Update)) and options.get("pc_cascade") is not _CASCADE:
        table = statement.table
        if table in _CHILDREN or (isinstance(statement, Update) and table in _PARENTS):
            if multiparams:
                raise _UnsupportedWrite
            if isinstance(statement, Update):
                statement = _update(connection, statement, params)
            else:
                statement, rows = _lock_targets(connection, statement, params, _target_columns(table))
                if rows:
                    _delete_dependents(connection, table, rows)
    return statement, multiparams, params


def protect_references(connection: Connection) -> None:
    """Bind the logical constraints only to this checked-out transaction."""
    event.listen(connection, "before_execute", _before_execute, retval=True)
