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

"""Relational persistence for durable Scope organization."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from hashlib import sha256

from sqlalchemy import (
    Select,
    bindparam,
    case,
    delete,
    false,
    func,
    insert,
    inspect,
    literal,
    null,
    or_,
    select,
    true,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE
from powercontext.builtin.persistence.scope_ownership import SCOPE_OWNERS
from powercontext.builtin.persistence.tables import (
    SCOPE_BINDINGS_TABLE,
    SCOPE_CONTEXT_REFERENCES_TABLE,
    SCOPE_CREATION_REQUESTS_TABLE,
    SCOPE_EXTERNAL_REFERENCES_TABLE,
    SCOPE_SETTINGS_TABLE,
    SCOPES_TABLE,
)
from powercontext.builtin.scope.models import (
    ProjectDiscovery,
    ScopeBinding,
    ScopeBindingKey,
    ScopeDescriptor,
    ScopeDiscovery,
    ScopeDraft,
    ScopeExternalReference,
    ScopeMutation,
)
from powercontext.builtin.scope.search import literal_contains

_DEFAULT_SETTING = "default"
_TARGETED_SUBTREE_LEVELS = 2


def _without_reference_kind(kind: str | None):
    """Scopes that carry no external reference of this kind; every Scope when no kind is given."""

    if kind is None:
        return true()
    external = SCOPE_EXTERNAL_REFERENCES_TABLE.alias("scope_excluded_external_reference")
    return ~(
        select(1)
        .where(external.c.scope_id == SCOPES_TABLE.c.scope_id, external.c.kind == kind)
        .correlate(SCOPES_TABLE)
        .exists()
    )


async def _owner_filter(connection, group):
    if group is None:
        return true()
    # Standalone stores need not install the organization tables.
    if not await connection.run_sync(lambda sync: inspect(sync).has_table(SCOPE_OWNERS.name)):
        return true() if group == "independent" else false()
    owners = select(SCOPE_OWNERS.c.scope_id)
    if group == "primary":
        owners = owners.where(SCOPE_OWNERS.c.owner_kind.in_(("personal", "team")))
    elif group == "project":
        owners = owners.where(SCOPE_OWNERS.c.owner_kind == "project")
    managed = SCOPES_TABLE.c.scope_id.in_(owners)
    return ~managed if group == "independent" else managed


def _candidate_filter(candidates: Select[tuple[str]] | None):
    return true() if candidates is None else SCOPES_TABLE.c.scope_id.in_(candidates)


async def root_candidates(connection, candidates, readable, *, exclude_external_reference_kind):
    """Prune wide branches only after verifying their parents in this snapshot."""
    columns = SCOPES_TABLE.c
    parent = columns.parent_scope_id
    # Bound the preflight. The normal root check covers every remaining parent.
    frequent = (
        select(parent)
        .where(parent.is_not(None), _candidate_filter(candidates))
        .group_by(parent)
        .having(func.count() > 1)
        .order_by(func.count().desc(), parent)
        .limit(100)
        .subquery()
    )
    parents = (
        select(columns.scope_id)
        .join(frequent, columns.scope_id == frequent.c.parent_scope_id)
        .where(
            await _owner_filter(connection, "independent"),
            _without_reference_kind(exclude_external_reference_kind),
            _candidate_filter(candidates),
        )
    )
    ids = tuple(await connection.scalars(parents))
    visible = await readable(connection, ids)
    if not visible:
        return candidates
    return select(columns.scope_id).where(_candidate_filter(candidates), or_(parent.is_(None), parent.not_in(visible)))


async def expandable_scopes(connection, parent_ids, readable, *, exclude_external_reference_kind, candidates=None):
    """Probe one child per parent first, then page through any unresolved branches."""
    if not parent_ids:
        return set()
    columns = SCOPES_TABLE.c
    parent = columns.parent_scope_id
    children = select(columns.scope_id, parent).where(
        parent.in_(parent_ids),
        await _owner_filter(connection, "independent"),
        _without_reference_kind(exclude_external_reference_kind),
        _candidate_filter(candidates),
    )
    first = children.with_only_columns(func.min(columns.scope_id).label("scope_id"), parent).group_by(parent)
    batch = (await connection.execute(first)).all()
    pending = {row.parent_scope_id for row in batch}
    expandable = set()
    children = children.where(columns.scope_id.not_in([row.scope_id for row in batch]))
    after = ""
    while batch:
        visible = await readable(connection, tuple(row.scope_id for row in batch))
        expandable.update(row.parent_scope_id for row in batch if row.scope_id in visible)
        pending.difference_update(expandable)
        if not pending:
            break
        batch = (
            await connection.execute(
                children.where(parent.in_(pending), columns.scope_id > after).order_by(columns.scope_id).limit(100)
            )
        ).all()
        if batch:
            after = batch[-1].scope_id
    return expandable


def _discovery_window(discovery, after):
    columns = SCOPES_TABLE.c
    if not isinstance(discovery, ProjectDiscovery):
        return columns.scope_id > after, (columns.scope_id,)
    order = [columns.title, columns.scope_id]
    if discovery.recent:
        priority = {item: rank for rank, item in enumerate(discovery.recent)}
        order.insert(0, case(priority, value=columns.scope_id, else_=len(priority)))
    if not after:
        return true(), order
    # Seek with the database's own collation. Only the stable ID travels in the cursor.
    position = select(*order).where(columns.scope_id == after).correlate(None).scalar_subquery()
    return tuple_(*order) > position, order


def _scope_projection(statement):
    """Read Scope metadata and its relationships in one ordered result."""
    metadata = ("scope_id", "title", "summary", "parent_scope_id", "version")
    selected = statement.with_only_columns(*(SCOPES_TABLE.c[name] for name in metadata)).cte("selected_scopes")
    scope_ids = select(selected.c.scope_id)
    context = SCOPE_CONTEXT_REFERENCES_TABLE.c
    external = SCOPE_EXTERNAL_REFERENCES_TABLE.c
    columns = (*metadata, "relation", "value", "kind", "ordinal")

    def project(**values):
        return select(*(values.get(name, null()).label(name) for name in columns))

    relations = union_all(
        project(**dict(selected.c.items()), relation=literal(-1), ordinal=literal(0)),
        project(
            scope_id=context.scope_id,
            relation=literal(0),
            value=context.referenced_scope_id,
            ordinal=literal(0),
        ).where(context.scope_id.in_(scope_ids)),
        project(
            scope_id=external.scope_id,
            relation=literal(1),
            value=external.value,
            kind=external.kind,
            ordinal=external.ordinal,
        ).where(external.scope_id.in_(scope_ids)),
    ).subquery("scope_relations")
    return select(relations).order_by(
        relations.c.scope_id, relations.c.relation, relations.c.ordinal, relations.c.value
    )


@lru_cache(maxsize=1)
def _scopes_by_id_query():
    """Keep the common exact-read query and bind a fresh ID set per execution."""
    selected = (
        select(SCOPES_TABLE)
        .where(SCOPES_TABLE.c.scope_id.in_(bindparam("scope_ids", expanding=True)))
        .order_by(SCOPES_TABLE.c.scope_id)
    )
    return _scope_projection(selected)


@lru_cache(maxsize=1)
def _children_query():
    """Read direct children in the identity order the subtree walk exposes."""
    return (
        select(SCOPES_TABLE.c.scope_id, SCOPES_TABLE.c.parent_scope_id)
        .where(SCOPES_TABLE.c.parent_scope_id.in_(bindparam("parent_scope_ids", expanding=True)))
        .order_by(SCOPES_TABLE.c.parent_scope_id, SCOPES_TABLE.c.scope_id)
        .limit(SELECTION_BATCH_SIZE + 1)
    )


def _group_parent_links(rows: Iterable[Row[tuple[object, object]]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for scope_id, parent_scope_id in rows:
        children[str(parent_scope_id)].append(str(scope_id))
    return children


async def _all_parent_links(connection: AsyncConnection) -> dict[str, list[str]]:
    """Read only the identifiers and parent links, in sibling order."""
    rows = await connection.execute(
        select(SCOPES_TABLE.c.scope_id, SCOPES_TABLE.c.parent_scope_id)
        .where(SCOPES_TABLE.c.parent_scope_id.is_not(None))
        .order_by(SCOPES_TABLE.c.scope_id)
    )
    return _group_parent_links(rows)


async def _bounded_children(connection: AsyncConnection, parents: list[str]) -> dict[str, list[str]] | None:
    rows = (await connection.execute(_children_query(), {"parent_scope_ids": parents})).all()
    return _group_parent_links(rows) if len(rows) <= SELECTION_BATCH_SIZE else None


class ScopeRepository:
    async def get(self, connection: AsyncConnection, scope_id: str, /) -> ScopeDescriptor | None:
        scopes = await self.get_many(connection, (scope_id,))
        return None if not scopes else scopes[0]

    async def get_many(
        self,
        connection: AsyncConnection,
        scope_ids: tuple[str, ...],
        /,
    ) -> tuple[ScopeDescriptor, ...]:
        if not scope_ids:
            return ()
        return await self._load(connection, _scopes_by_id_query(), {"scope_ids": scope_ids})

    async def navigation(self, connection, scope_ids, *, exclude_external_reference_kind=None):
        """Read only the names and parent links needed for Scope navigation."""
        rows = (
            await connection.execute(
                select(SCOPES_TABLE.c.scope_id, SCOPES_TABLE.c.title, SCOPES_TABLE.c.parent_scope_id).where(
                    SCOPES_TABLE.c.scope_id.in_(scope_ids), _without_reference_kind(exclude_external_reference_kind)
                )
            )
        ).mappings()
        return tuple(dict(row) for row in rows)

    async def subtree_ids(self, connection: AsyncConnection, root_scope_id: str, /) -> tuple[str, ...] | None:
        """Walk one subtree by parent links without materializing unrelated Scope descriptors."""
        root = (
            await connection.execute(select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id == root_scope_id))
        ).scalar_one_or_none()
        if root is None:
            return None
        ordered = [str(root)]
        pending = [str(root)]
        visited = {str(root)}
        # SQLite has no parent index. Other backends can answer small, shallow
        # selections with two targeted reads. Bound the round trips and rows
        # before switching to one narrow read for deep or wide subtrees.
        targeted_levels = 0 if connection.dialect.name == "sqlite" else _TARGETED_SUBTREE_LEVELS
        all_links = None
        while pending:
            children = all_links
            if children is None:
                children = await _bounded_children(connection, pending) if targeted_levels > 0 else None
                targeted_levels -= 1
                if children is None:
                    all_links = children = await _all_parent_links(connection)
            next_pending: list[str] = []
            for parent_scope_id in pending:
                for child_scope_id in children.get(parent_scope_id, ()):
                    if child_scope_id in visited:
                        continue
                    visited.add(child_scope_id)
                    ordered.append(child_scope_id)
                    next_pending.append(child_scope_id)
            pending = next_pending
        return tuple(ordered)

    async def list(
        self, connection: AsyncConnection, /, *, exclude_external_reference_kind: str | None = None
    ) -> tuple[ScopeDescriptor, ...]:
        statement = select(SCOPES_TABLE).where(_without_reference_kind(exclude_external_reference_kind))
        return await self._load(connection, _scope_projection(statement.order_by(SCOPES_TABLE.c.scope_id)))

    async def with_external_reference(
        self, connection: AsyncConnection, reference: ScopeExternalReference, /
    ) -> tuple[ScopeDescriptor, ...]:
        external = SCOPE_EXTERNAL_REFERENCES_TABLE
        matching = (
            select(1)
            .where(
                external.c.scope_id == SCOPES_TABLE.c.scope_id,
                external.c.kind == reference.kind,
                external.c.value == reference.value,
            )
            .correlate(SCOPES_TABLE)
            .exists()
        )
        found = await self._load(
            connection, _scope_projection(select(SCOPES_TABLE).where(matching).order_by(SCOPES_TABLE.c.scope_id))
        )
        # OceanBase and seekdb compare these columns without regard to case or accents; a reference matches exactly.
        return tuple(
            descriptor
            for descriptor in found
            if any(
                item.kind == reference.kind and item.value == reference.value for item in descriptor.external_references
            )
        )

    async def discover(
        self,
        connection: AsyncConnection,
        discovery: ScopeDiscovery,
        /,
        *,
        after: str,
        candidates: Select[tuple[str]] | None = None,
    ) -> tuple[tuple[ScopeDescriptor, ...], bool]:
        window, order = _discovery_window(discovery, after)
        statement = select(SCOPES_TABLE).where(
            window, _candidate_filter(candidates), await _owner_filter(connection, discovery.owner_group)
        )
        query = discovery.query

        if query is not None and discovery.query_field in {"scope_id", "title", "summary"}:
            search_column = {
                "scope_id": SCOPES_TABLE.c.scope_id,
                "title": SCOPES_TABLE.c.title,
                "summary": SCOPES_TABLE.c.summary,
            }[discovery.query_field]
            statement = statement.where(literal_contains(search_column, query, connection.dialect.name))
        if discovery.parent_scope_id is not None:
            statement = statement.where(SCOPES_TABLE.c.parent_scope_id == discovery.parent_scope_id)

        external_reference = SCOPE_EXTERNAL_REFERENCES_TABLE.alias("scope_discovery_external_reference")
        external_conditions = [external_reference.c.scope_id == SCOPES_TABLE.c.scope_id]
        if discovery.external_reference_kind is not None:
            external_conditions.append(external_reference.c.kind == discovery.external_reference_kind)
        if query is not None and discovery.query_field == "external_reference_value":
            external_conditions.append(literal_contains(external_reference.c.value, query, connection.dialect.name))
        if len(external_conditions) > 1:
            statement = statement.where(select(1).where(*external_conditions).correlate(SCOPES_TABLE).exists())

        statement = statement.where(_without_reference_kind(discovery.exclude_external_reference_kind))

        binding = SCOPE_BINDINGS_TABLE.alias("scope_discovery_binding")
        binding_conditions = [binding.c.scope_id == SCOPES_TABLE.c.scope_id]
        if discovery.binding_integration is not None:
            binding_conditions.append(binding.c.integration == discovery.binding_integration)
        if discovery.binding_kind is not None:
            binding_conditions.append(binding.c.kind == discovery.binding_kind)
        if query is not None and discovery.query_field == "binding_external_id":
            binding_conditions.append(literal_contains(binding.c.external_id, query, connection.dialect.name))
        if len(binding_conditions) > 1:
            statement = statement.where(select(1).where(*binding_conditions).correlate(SCOPES_TABLE).exists())

        statement = statement.order_by(*order).limit(discovery.limit + 1)
        return await self._discovery_page(connection, statement, discovery)

    async def _discovery_page(self, connection, statement, discovery):
        if isinstance(discovery, ProjectDiscovery):
            # The relationship projection groups rows by ID, so keep the ordered keys separately.
            ids = tuple(await connection.scalars(statement.with_only_columns(SCOPES_TABLE.c.scope_id)))
            projects = {scope.scope_id: scope for scope in await self.get_many(connection, ids[: discovery.limit])}
            return tuple(projects[key] for key in ids if key in projects), len(ids) > discovery.limit
        scopes = await self._load(connection, _scope_projection(statement))
        return scopes[: discovery.limit], len(scopes) > discovery.limit

    async def lock_write_transaction(self, connection: AsyncConnection, /) -> None:
        """Acquire SQLite's writer boundary before reading state that will change."""

        if connection.dialect.name == "sqlite":
            # Even an empty UPDATE starts a write transaction. Acquiring it
            # before reads avoids lock-upgrade races across application instances.
            await connection.execute(update(SCOPES_TABLE).where(false()).values(version=SCOPES_TABLE.c.version))

    async def lock_hierarchy(self, connection: AsyncConnection, /) -> None:
        """Serialize Parent validation and mutation across Runtime instances."""

        # A no-op write acquires the same graph-wide boundary on SQLite and
        # row-locking databases without relying on dialect-specific locks.
        await connection.execute(update(SCOPES_TABLE).values(version=SCOPES_TABLE.c.version))

    async def _load(self, connection: AsyncConnection, statement, parameters=None, /) -> tuple[ScopeDescriptor, ...]:
        # Send metadata once and stack relation rows. Neither evidence counts
        # nor long summaries multiply each other's transfer size.
        rows = (await connection.execute(statement, parameters)).mappings()
        descriptors = {}
        context_references: dict[str, list[str]] = defaultdict(list)
        external_references: dict[str, list[ScopeExternalReference]] = defaultdict(list)
        for row in rows:
            scope_id = str(row["scope_id"])
            if row["relation"] == -1:
                descriptors[scope_id] = row
            elif row["relation"] == 0:
                context_references[scope_id].append(str(row["value"]))
            elif row["relation"] == 1:
                external_references[scope_id].append(
                    ScopeExternalReference(kind=str(row["kind"]), value=str(row["value"]))
                )
        return tuple(
            ScopeDescriptor(
                scope_id=scope_id,
                title=str(row["title"]),
                summary=str(row["summary"]),
                parent_scope_id=None if row["parent_scope_id"] is None else str(row["parent_scope_id"]),
                context_references=tuple(context_references[scope_id]),
                external_references=tuple(external_references[scope_id]),
                version=int(row["version"]),
            )
            for scope_id, row in descriptors.items()
        )

    async def creation(self, connection: AsyncConnection, idempotency_key: str, /) -> tuple[str, str] | None:
        row = (
            await connection.execute(
                select(
                    SCOPE_CREATION_REQUESTS_TABLE.c.request_digest,
                    SCOPE_CREATION_REQUESTS_TABLE.c.scope_id,
                ).where(SCOPE_CREATION_REQUESTS_TABLE.c.idempotency_key == idempotency_key)
            )
        ).one_or_none()
        return None if row is None else (str(row.request_digest), str(row.scope_id))

    async def add(
        self,
        connection: AsyncConnection,
        scope_id: str,
        draft: ScopeDraft,
        request_digest: str,
        /,
    ) -> ScopeDescriptor:
        await connection.execute(
            insert(SCOPES_TABLE).values(
                scope_id=scope_id,
                title=draft.title,
                summary=draft.summary,
                scope_id_search=scope_id,
                title_search=draft.title,
                summary_search=draft.summary,
                parent_scope_id=draft.parent_scope_id,
                version=1,
            )
        )
        await self._replace_relationships(
            connection,
            scope_id,
            draft.context_references,
            draft.external_references,
        )
        await connection.execute(
            insert(SCOPE_CREATION_REQUESTS_TABLE).values(
                idempotency_key=draft.idempotency_key,
                request_digest=request_digest,
                scope_id=scope_id,
            )
        )
        created = await self.get(connection, scope_id)
        if created is None:
            raise AssertionError
        return created

    async def replace(
        self,
        connection: AsyncConnection,
        scope_id: str,
        mutation: ScopeMutation,
        /,
    ) -> bool:
        result = await connection.execute(
            update(SCOPES_TABLE)
            .where(
                SCOPES_TABLE.c.scope_id == scope_id,
                SCOPES_TABLE.c.version == mutation.expected_version,
            )
            .values(
                title=mutation.title,
                summary=mutation.summary,
                title_search=mutation.title,
                summary_search=mutation.summary,
                parent_scope_id=mutation.parent_scope_id,
                version=mutation.expected_version + 1,
            )
        )
        if result.rowcount != 1:
            return False
        await self._replace_relationships(
            connection,
            scope_id,
            mutation.context_references,
            mutation.external_references,
        )
        return True

    async def default_scope_id(self, connection: AsyncConnection, /) -> str | None:
        value = (
            await connection.execute(
                select(SCOPE_SETTINGS_TABLE.c.scope_id).where(SCOPE_SETTINGS_TABLE.c.name == _DEFAULT_SETTING)
            )
        ).scalar_one_or_none()
        return None if value is None else str(value)

    async def set_default(self, connection: AsyncConnection, scope_id: str, /) -> None:
        result = await connection.execute(
            update(SCOPE_SETTINGS_TABLE)
            .where(SCOPE_SETTINGS_TABLE.c.name == _DEFAULT_SETTING)
            .values(scope_id=scope_id)
        )
        if result.rowcount == 0:
            await connection.execute(insert(SCOPE_SETTINGS_TABLE).values(name=_DEFAULT_SETTING, scope_id=scope_id))

    async def binding(self, connection: AsyncConnection, key: ScopeBindingKey, /) -> ScopeBinding | None:
        value = (
            await connection.execute(
                select(SCOPE_BINDINGS_TABLE.c.scope_id).where(
                    SCOPE_BINDINGS_TABLE.c.integration == key.integration,
                    SCOPE_BINDINGS_TABLE.c.kind == key.kind,
                    SCOPE_BINDINGS_TABLE.c.external_id == key.external_id,
                )
            )
        ).scalar_one_or_none()
        return None if value is None else ScopeBinding(key=key, scope_id=str(value))

    async def ensure_binding(self, connection: AsyncConnection, key: ScopeBindingKey, scope_id: str, /) -> ScopeBinding:
        """Insert only; the caller rolls back and retries a concurrent binding race."""
        await connection.execute(
            insert(SCOPE_BINDINGS_TABLE).values(
                integration=key.integration,
                kind=key.kind,
                external_id=key.external_id,
                external_id_search=key.external_id,
                scope_id=scope_id,
            )
        )
        return ScopeBinding(key=key, scope_id=scope_id)

    async def set_binding(
        self,
        connection: AsyncConnection,
        key: ScopeBindingKey,
        scope_id: str,
        /,
    ) -> ScopeBinding:
        result = await connection.execute(
            update(SCOPE_BINDINGS_TABLE)
            .where(
                SCOPE_BINDINGS_TABLE.c.integration == key.integration,
                SCOPE_BINDINGS_TABLE.c.kind == key.kind,
                SCOPE_BINDINGS_TABLE.c.external_id == key.external_id,
            )
            .values(scope_id=scope_id, external_id_search=key.external_id)
        )
        if result.rowcount == 0:
            await connection.execute(
                insert(SCOPE_BINDINGS_TABLE).values(
                    integration=key.integration,
                    kind=key.kind,
                    external_id=key.external_id,
                    external_id_search=key.external_id,
                    scope_id=scope_id,
                )
            )
        return ScopeBinding(key=key, scope_id=scope_id)

    async def clear_binding(self, connection: AsyncConnection, key: ScopeBindingKey, /) -> bool:
        result = await connection.execute(
            delete(SCOPE_BINDINGS_TABLE).where(
                SCOPE_BINDINGS_TABLE.c.integration == key.integration,
                SCOPE_BINDINGS_TABLE.c.kind == key.kind,
                SCOPE_BINDINGS_TABLE.c.external_id == key.external_id,
            )
        )
        return result.rowcount == 1

    async def _replace_relationships(
        self,
        connection: AsyncConnection,
        scope_id: str,
        context_references: tuple[str, ...],
        external_references: tuple[ScopeExternalReference, ...],
    ) -> None:
        await connection.execute(
            delete(SCOPE_CONTEXT_REFERENCES_TABLE).where(SCOPE_CONTEXT_REFERENCES_TABLE.c.scope_id == scope_id)
        )
        if context_references:
            await connection.execute(
                insert(SCOPE_CONTEXT_REFERENCES_TABLE),
                [
                    {"scope_id": scope_id, "referenced_scope_id": referenced_scope_id}
                    for referenced_scope_id in context_references
                ],
            )
        await connection.execute(
            delete(SCOPE_EXTERNAL_REFERENCES_TABLE).where(SCOPE_EXTERNAL_REFERENCES_TABLE.c.scope_id == scope_id)
        )
        if external_references:
            await connection.execute(
                insert(SCOPE_EXTERNAL_REFERENCES_TABLE),
                [
                    {
                        "scope_id": scope_id,
                        "ordinal": ordinal,
                        "kind": reference.kind,
                        "value": reference.value,
                        "value_search": reference.value,
                        "value_digest": sha256(reference.value.encode()).hexdigest(),
                    }
                    for ordinal, reference in enumerate(external_references)
                ],
            )
