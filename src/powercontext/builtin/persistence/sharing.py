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
    UniqueConstraint,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.persistence.tables import ARTIFACTS_TABLE, SCOPES_TABLE, identity_string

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
    UniqueConstraint("provider_id", "request_id", name="uq_pc_share_request"),
)
ENTRIES = Table(
    "pc_share_entries",
    METADATA,
    Column("share_id", _ID, primary_key=True),
    Column("source_scope_id", _SCOPE, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("admin_binding", _ID, nullable=False),
    Column("read_binding", _ID, nullable=False),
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
    Index("ix_pc_grant_recipient", "target_scope_id", "share_id"),
    Index("ix_pc_grant_share", "share_id"),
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
READY = Table(
    "pc_share_ready",
    METADATA,
    Column("source_scope_id", _SCOPE, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("position", BigInteger, nullable=False),
)
CHANGES = Table(
    "pc_share_changes",
    METADATA,
    Column("source_scope_id", _SCOPE, primary_key=True),
    Column("family", identity_string(32), primary_key=True),
    Column("position", BigInteger, primary_key=True, autoincrement=False),
    Column("artifact_id", _ARTIFACT, nullable=False),
    Column("revision", Integer, nullable=False),
)
DELIVERIES = Table(
    "pc_share_deliveries",
    METADATA,
    Column("delivery_key", _ID, primary_key=True),
    Column("target_scope_id", _SCOPE, nullable=False),
    Column("copy_id", _ARTIFACT, nullable=False),
    Column("copy_revision", Integer, nullable=False),
    Column("source_scope_id", _SCOPE, nullable=False),
    Column("family", identity_string(32), nullable=False),
    Column("artifact_id", _ARTIFACT, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("content_digest", _ID, nullable=False),
    Column("retain", Integer, nullable=False),
    Column("derive_skill", Integer, nullable=False),
    UniqueConstraint("target_scope_id", "copy_id", "copy_revision", name="uq_pc_share_copy"),
)
DELIVERY_GRANTS = Table(
    "pc_share_delivery_grants",
    METADATA,
    Column("delivery_key", _ID, primary_key=True),
    Column("grant_id", _ID, primary_key=True),
    Column("grant_version", Integer, nullable=False),
    Column("share_version", Integer, nullable=False),
)


async def sharing_installed(connection: AsyncConnection) -> bool:
    if "sharing_installed" not in connection.info:
        connection.info["sharing_installed"] = await connection.run_sync(
            lambda sync: inspect(sync).has_table(CHANGES.name)
        )
    return connection.info["sharing_installed"]


async def watermark(connection: AsyncConnection, scope_id: str, family: str) -> int:
    # Serialize subscription starts with writers, including the first change in an empty Scope.
    await connection.execute(
        select(SCOPES_TABLE.c.scope_id).where(SCOPES_TABLE.c.scope_id == scope_id).with_for_update()
    )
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
    start = await watermark(connection, scope_id, "experience")
    await connection.execute(
        insert(CHANGES),
        [
            {
                "source_scope_id": scope_id,
                "family": ref.family,
                "position": start + i,
                "artifact_id": ref.artifact_id,
                "revision": ref.revision,
            }
            for i, ref in enumerate(refs, 1)
        ],
    )

    # Subscription activation takes the same Scope lock as watermark(). A
    # later subscriber starts after this write, so it needs no notification.
    s = STREAMS.c
    interested = select(s.grant_id).where(s.source_scope_id == scope_id, s.family == "experience").limit(1)
    if await connection.scalar(interested.with_for_update()) is not None:
        key = {"source_scope_id": scope_id, "family": "experience"}
        position = start + len(refs)
        changed = await connection.execute(update(READY).filter_by(**key).values(position=position))
        if not changed.rowcount:
            await connection.execute(insert(READY).values(**key, position=position))


async def delivery(connection: AsyncConnection, scope_id: str, ref: ArtifactRef):
    if not await sharing_installed(connection):
        return None
    d = DELIVERIES.c
    return (
        (
            await connection.execute(
                select(DELIVERIES).where(
                    d.target_scope_id == scope_id,
                    d.family == ref.family,
                    d.copy_id == ref.artifact_id,
                    d.copy_revision == ref.revision,
                )
            )
        )
        .mappings()
        .one_or_none()
    )
