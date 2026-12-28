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

"""Topic revision reads and cross-Scope lineage verification for vector backfill."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, select, tuple_
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import Artifact, ArtifactAddress, ArtifactLineage, ArtifactRef
from powercontext.sources import SourceRef

from .artifacts import ArtifactRepository, _require_scope, _StoredSourceLocator
from .codec import load_model, stored_bytes
from .errors import InvalidPublicationLineageError, RepositoryNotFoundError
from .revision_meta import meta_from_row
from .tables import (
    ARTIFACT_LINEAGE_ARTIFACTS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    ARTIFACT_PUBLICATIONS_TABLE,
    ARTIFACT_SOURCE_LOCATORS_TABLE,
    ARTIFACTS_TABLE,
)

_RevisionKey = tuple[str, str, str, int]
_IDENTITY = ("scope_id", "family", "artifact_id", "revision")
_WINDOW = 200  # Four binds per exact revision, including its Scope.


def _key(row: RowMapping, prefix: str = "") -> _RevisionKey:
    return (
        str(row[prefix + "scope_id"]),
        str(row[prefix + "family"]),
        str(row[prefix + "artifact_id"]),
        int(row[prefix + "revision"]),
    )


async def _publication_edges(
    connection: AsyncConnection, keys: Sequence[_RevisionKey]
) -> dict[_RevisionKey, RowMapping]:
    """Fetch each distinct frontier once. Only the consumer validates individual paths."""
    table = ARTIFACT_PUBLICATIONS_TABLE.c
    identity = tuple_(*(table["target_" + name] for name in _IDENTITY))
    statement = select(
        *(table["target_" + name] for name in _IDENTITY),
        *(table["source_" + name] for name in _IDENTITY),
        table.content_digest,
    )
    known = set()
    edges = {}
    frontier = keys
    while frontier:
        known.update(frontier)
        pending = set()
        for offset in range(0, len(frontier), _WINDOW):
            result = await connection.execute(statement.where(identity.in_(frontier[offset : offset + _WINDOW])))
            for row in result.mappings():
                edges[_key(row, "target_")] = row
                try:
                    pending.add(_key(row, "source_"))
                except (TypeError, ValueError, OverflowError):
                    # A malformed edge can't be followed. Raise when its owning head is reached.
                    continue
        frontier = sorted(pending - known)
    return edges


def _provenance(key: _RevisionKey, edges: dict[_RevisionKey, RowMapping]) -> tuple[ArtifactAddress | None, str | None]:
    visited = set()
    digest = None
    while (edge := edges.get(key)) is not None:
        if key in visited:
            raise InvalidPublicationLineageError("cycle")
        visited.add(key)
        source = _key(edge, "source_")
        if digest is not None and digest != str(edge["content_digest"]):
            raise InvalidPublicationLineageError("digest")
        digest = str(edge["content_digest"])
        key = source
    if digest is None:
        return None, None
    scope_id, family, artifact_id, revision = key
    return ArtifactAddress(
        scope_id=scope_id, artifact=ArtifactRef(family=family, artifact_id=artifact_id, revision=revision)
    ), digest


def _source(row: RowMapping) -> SourceRef:
    locator = None
    if row["locator"] is not None:
        locator = load_model(
            _StoredSourceLocator, stored_bytes(row["locator"], column="locator"), kind="source", name="locator"
        ).root
    return SourceRef(source_type=str(row["source_type"]), source_id=str(row["source_id"]), locator=locator)


def _require_body(row: RowMapping) -> None:
    _require_scope(row["scope_id"])
    if row["content"] is None:
        scope, family, artifact_id, revision = _key(row)
        ref = ArtifactRef(family=family, artifact_id=artifact_id, revision=revision)
        raise RepositoryNotFoundError("artifact", (scope, ref))


class BackfillArtifactRepository(ArtifactRepository):
    """Load vector inputs locally and expand lineage only during readiness verification."""

    def decode_input_content(self, row: RowMapping) -> BaseModel:
        """Validate the joined revision without looking up any lineage edges."""
        _require_body(row)
        meta_from_row(row)
        return self.decode_content(row)

    async def decode_head_page(
        self, connection: AsyncConnection, rows: Sequence[RowMapping]
    ) -> Iterator[Artifact[Any]]:
        """Prefetch raw edges in batches, preserving stop-on-first-missing and error order."""
        keys = tuple(_key(row) for row in rows if row["content"] is not None and isinstance(row["revision"], int))
        sources: dict[_RevisionKey, list[RowMapping]] = {}
        artifacts: dict[_RevisionKey, list[RowMapping]] = {}
        s, locator = ARTIFACT_LINEAGE_SOURCES_TABLE.c, ARTIFACT_SOURCE_LOCATORS_TABLE.c
        a = ARTIFACT_LINEAGE_ARTIFACTS_TABLE.c
        source_rows = select(*s, locator.locator).outerjoin(
            ARTIFACT_SOURCE_LOCATORS_TABLE, and_(*(s[k] == locator[k] for k in (*_IDENTITY, "ordinal")))
        )
        artifact_rows = select(
            *(a[k] for k in _IDENTITY), a.upstream_family, a.upstream_artifact_id, a.upstream_revision
        )
        for table, statement, grouped in ((s, source_rows, sources), (a, artifact_rows, artifacts)):
            identity = tuple(table[k] for k in _IDENTITY)
            ordered = statement.order_by(*identity, table.ordinal)
            for offset in range(0, len(keys), _WINDOW):
                result = await connection.execute(ordered.where(tuple_(*identity).in_(keys[offset : offset + _WINDOW])))
                for edge in result.mappings():
                    grouped.setdefault(_key(edge), []).append(edge)
        publications = await _publication_edges(connection, keys)
        timestamp_type = ARTIFACTS_TABLE.c.created_at.type.dialect_impl(connection.dialect)
        timestamp = timestamp_type.result_processor(connection.dialect, None)

        def decode() -> Iterator[Artifact[Any]]:
            for row in rows:
                _require_body(row)
                key = _key(row)
                body = row if timestamp is None else {**row, "created_at": timestamp(row["created_at"])}
                refs = tuple(
                    ArtifactRef(
                        family=str(edge["upstream_family"]),
                        artifact_id=str(edge["upstream_artifact_id"]),
                        revision=int(edge["upstream_revision"]),
                    )
                    for edge in artifacts.get(key, ())
                )
                source_refs = tuple(_source(edge) for edge in sources.get(key, ()))
                address, digest = _provenance(key, publications)
                lineage = ArtifactLineage(
                    sources=source_refs, artifacts=refs, publication_source=address, publication_digest=digest
                )
                yield self._decode_artifact(body, lineage)

        return decode()
