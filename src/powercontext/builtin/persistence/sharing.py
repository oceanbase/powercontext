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


"""Server sharing records. Runtime-only databases do not install this catalog."""

from collections.abc import Sequence

from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    and_,
    delete,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PUBLICATIONS_TABLE,
    ARTIFACTS_TABLE,
    SCOPES_TABLE,
    identity_string,
)

METADATA = MetaData()
_SCOPE = SCOPES_TABLE.c.scope_id.type
_ARTIFACT = ARTIFACTS_TABLE.c.artifact_id.type
_ID = identity_string(64)

SHARES = Table(
    "pc_shares",
    METADATA,
    Column("share_id", _ID, primary_key=True),
    Column("provider_id", _ID, nullable=False),
    Column("name", identity_string(128), nullable=False),
    Column("request_id", identity_string(128), nullable=False),
    Column("request_digest", _ID, nullable=False),
    Column("version", Integer, nullable=False),
    # The bounded source selection is replaced atomically with the Share version.
    Column("entries", Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False),
    UniqueConstraint("provider_id", "request_id", name="uq_pc_share_request"),
)
GRANTS = Table(
    "pc_share_grants",
    METADATA,
    Column("grant_id", _ID, primary_key=True),
    Column("share_id", _ID, nullable=False),
    Column("target_scope_id", _SCOPE, nullable=False),
    Column("read_binding", _ID, nullable=False),
    Column("subscription", identity_string(16), nullable=False),
    Column("version", Integer, nullable=False),
    Column("stopped", Integer, nullable=False),
    Column("family", identity_string(32), nullable=False),
    Index("ix_pc_grant_recipient", "target_scope_id", "share_id"),
    UniqueConstraint("share_id", "target_scope_id", "family", name="uq_pc_share_recipient"),
)
RULES = Table(
    "pc_share_rules",
    METADATA,
    Column("target_scope_id", _SCOPE, primary_key=True),
    Column("provider_id", _ID, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("enabled", Integer, nullable=False),
    Column("version", Integer, nullable=False),
)
STREAMS = Table(
    "pc_share_streams",
    METADATA,
    Column("grant_id", _ID, primary_key=True),
    Column("source_scope_id", _SCOPE, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("position", BigInteger, nullable=False),
    Index("ix_pc_stream_source", "source_scope_id", "family", "position", "grant_id"),
)
CHANGES = Table(
    "pc_share_changes",
    METADATA,
    Column("source_scope_id", _SCOPE, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("artifact_id", _ARTIFACT, primary_key=True),
    Column("position", BigInteger, nullable=False),
    Column("ready", Integer, nullable=False),
    UniqueConstraint("source_scope_id", "family", "position", name="uq_pc_share_position"),
    Index("ix_pc_share_ready", "ready", "source_scope_id", "family"),
)
PUBLICATIONS = Table(
    "pc_share_publications",
    METADATA,
    Column("origin_key", _ID, primary_key=True),
    Column("source_revision", Integer, primary_key=True, autoincrement=False),
    Column("grant_id", _ID, primary_key=True),
    Column("grant_version", Integer, nullable=False),
    Column("share_version", Integer, nullable=False),
    Column("target_scope_id", _SCOPE, nullable=False),
    Column("copy_id", _ARTIFACT, nullable=False),
    Column("copy_revision", Integer, nullable=False),
    Column("retain", Integer, nullable=False),
    Column("derive_skill", Integer, nullable=False),
    Index("ix_pc_share_copy", "target_scope_id", "copy_id", "copy_revision"),
)


async def sharing_installed(connection: AsyncConnection) -> bool:
    if "sharing_installed" not in connection.info:
        connection.info["sharing_installed"] = await connection.run_sync(
            lambda sync: inspect(sync).has_table(CHANGES.name)
        )
    return connection.info["sharing_installed"]


async def lock_source(connection: AsyncConnection, scope_id: str) -> None:
    # Serialize subscription starts with writers, including the first change in an empty Scope.
    await connection.execute(
        select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id == scope_id).with_for_update()
    )


async def watermark(connection: AsyncConnection, scope_id: str, family: str) -> int:
    await lock_source(connection, scope_id)
    return await _position(connection, scope_id, family)


async def _position(connection: AsyncConnection, scope_id: str, family: str) -> int:
    c = CHANGES.c
    return (
        await connection.scalar(
            select(c.position)
            .where(c.source_scope_id == scope_id, c.family == family)
            .order_by(c.position.desc())
            .limit(1)
            .with_for_update()
        )
        or 0
    )


async def record_experiences(connection: AsyncConnection, scope_id: str, refs: Sequence[ArtifactRef]) -> None:
    if not refs or not await sharing_installed(connection):
        return
    await lock_source(connection, scope_id)
    s = STREAMS.c
    interested = select(s.grant_id).where(s.source_scope_id == scope_id, s.family == "experience").limit(1)
    if await connection.scalar(interested.with_for_update()) is None:
        return

    # Only the highest position wakes subscribers. Moving a head to the end
    # coalesces edits without losing the watermark of an already active stream.
    start = await _position(connection, scope_id, "experience")
    c = CHANGES.c
    source = (c.source_scope_id == scope_id, c.family == "experience")
    if start:
        await connection.execute(update(CHANGES).where(*source, c.position == start, c.ready == 1).values(ready=0))
        await connection.execute(delete(CHANGES).where(*source, c.artifact_id.in_([ref.artifact_id for ref in refs])))
    await connection.execute(
        insert(CHANGES),
        [
            {
                "source_scope_id": scope_id,
                "family": ref.family,
                "artifact_id": ref.artifact_id,
                "position": start + i,
                "ready": int(i == len(refs)),
            }
            for i, ref in enumerate(refs, 1)
        ],
    )


async def delivery(connection: AsyncConnection, scope_id: str, ref: ArtifactRef):
    if ref.family != "experience" or not await sharing_installed(connection):
        return None
    p, d = ARTIFACT_PUBLICATIONS_TABLE.c, PUBLICATIONS.c
    statement = (
        select(
            p.source_scope_id,
            p.source_family.label("family"),
            p.source_artifact_id.label("artifact_id"),
            p.source_revision.label("revision"),
            p.content_digest,
            d.retain,
            d.derive_skill,
        )
        .select_from(
            PUBLICATIONS.join(
                ARTIFACT_PUBLICATIONS_TABLE,
                and_(
                    p.target_scope_id == d.target_scope_id,
                    p.target_family == ref.family,
                    p.target_artifact_id == d.copy_id,
                    p.target_revision == d.copy_revision,
                    p.source_revision == d.source_revision,
                ),
            )
        )
        .where(d.target_scope_id == scope_id, d.copy_id == ref.artifact_id, d.copy_revision == ref.revision)
        .limit(1)
    )
    return (await connection.execute(statement)).mappings().first()
