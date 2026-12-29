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


"""Pull exact Experience revisions under current bilateral authority."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import delete, insert, select, tuple_, update

from powercontext._logging import log_safely
from powercontext.artifacts import ArtifactAddress, ArtifactRef
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import AccessAction, ResourceRef
from powercontext.builtin.authz.service import AccessAuditContext
from powercontext.builtin.persistence.scope_ownership import MEMBERS
from powercontext.builtin.persistence.sharing import (
    CHANGES,
    DELIVERIES,
    DELIVERY_GRANTS,
    ENTRIES,
    GRANTS,
    SHARES,
    STREAMS,
)
from powercontext.builtin.publication import ArtifactPublicationRequest
from powercontext.server.organization.application import _one, _required
from powercontext.server.organization.sharing import ACTIVE, Authority, sharing_transaction, transition

logger = logging.getLogger(__name__)
_CONTEXT = AccessAuditContext(transport="background", operation="pull_share")


async def pending(database, after):
    # Discover work without holding the organization mutation lock. Re-read
    # every stream and its current offset inside the delivery transaction.
    s, c = STREAMS.c, CHANGES.c
    keys = (s.grant_id, s.source_scope_id, s.family)
    changed = select(c.position).where(
        c.source_scope_id == s.source_scope_id, c.family == s.family, c.position > s.position
    )
    statement = select(*keys).where(changed.exists()).order_by(*keys).limit(32)
    if after is not None:
        statement = statement.where(tuple_(*keys) > tuple_(*after))
    async with database.transaction() as conn:
        return (await conn.execute(statement)).all()


async def copy_revision(conn, publications, share, grant, source):
    target = grant["target_scope_id"]
    ref = source.artifact
    identity = [target, source.scope_id, ref.family, ref.artifact_id, ref.revision]
    key = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    if not await _one(conn, DELIVERIES, DELIVERIES.c.delivery_key == key):

        async def record(connection, publication):
            ref = publication.target.artifact
            await connection.execute(
                insert(DELIVERIES).values(
                    delivery_key=key,
                    target_scope_id=target,
                    copy_id=ref.artifact_id,
                    copy_revision=ref.revision,
                    source_scope_id=source.scope_id,
                    family=source.artifact.family,
                    artifact_id=source.artifact.artifact_id,
                    revision=source.artifact.revision,
                    content_digest=publication.content_digest,
                    retain=1,
                    derive_skill=1,
                )
            )

        # The durable delivery key owns deduplication. Do not accept a user-
        # supplied publication with a matching public idempotency key as consent.
        await publications.publish_in_transaction(
            conn,
            ArtifactPublicationRequest(source=source, target_scope_id=target, idempotency_key=uuid4().hex),
            on_commit=record,
        )
    await conn.execute(
        insert(DELIVERY_GRANTS).values(
            delivery_key=key, grant_id=grant["grant_id"], grant_version=grant["version"], share_version=share["version"]
        )
    )


async def pull(organization, publications, worker, grant_id, scope_id, family):
    s, c = STREAMS.c, CHANGES.c
    stream_key = (s.grant_id == grant_id, s.source_scope_id == scope_id, s.family == family)
    async with sharing_transaction(organization) as conn:
        stream = await _one(conn, STREAMS, *stream_key)
        if stream is None:
            return False
        change = (
            (
                await conn.execute(
                    select(CHANGES)
                    .where(c.source_scope_id == scope_id, c.family == family, c.position > stream["position"])
                    .order_by(c.position)
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        if change is None:
            return False
        grant = _required(await _one(conn, GRANTS, GRANTS.c.grant_id == grant_id, GRANTS.c.subscription.in_(ACTIVE)))
        share = _required(await _one(conn, SHARES, SHARES.c.share_id == grant["share_id"]))
        entry = _required(
            await _one(
                conn,
                ENTRIES,
                ENTRIES.c.share_id == share["share_id"],
                ENTRIES.c.source_scope_id == scope_id,
                ENTRIES.c.family == family,
            )
        )
        member = await _one(conn, MEMBERS, MEMBERS.c.member_id == share["provider_id"], MEMBERS.c.state == "active")
        access = organization.access.with_connection(conn)
        if member is None:
            await transition(conn, grant, "expired")
            return False
        provider = Authority(conn, access, member, _CONTEXT)
        try:
            await provider.grant(grant)
        except AccessDeniedError:
            await transition(conn, grant, "expired")
            return False
        try:
            await provider.source(scope_id, entry)
        except AccessDeniedError:
            await conn.execute(delete(STREAMS).where(*stream_key))
            return False
        ref = ArtifactRef(family=family, artifact_id=change["artifact_id"], revision=change["revision"])
        resource = ResourceRef.artifact(scope_id, family=family, artifact_id=ref.artifact_id)
        await access.require(provider.actor, AccessAction.ARTIFACT_SHARE, resource, context=_CONTEXT)
        await access.for_background(worker).require(
            worker, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(grant["target_scope_id"]), context=_CONTEXT
        )
        await copy_revision(conn, publications, share, grant, ArtifactAddress(scope_id=scope_id, artifact=ref))
        await conn.execute(update(STREAMS).where(*stream_key).values(position=change["position"]))
        return True


async def _run(organization, publications, worker):
    after = None
    while True:
        advanced = False
        try:
            batch = await pending(organization.database, after)
            for key in batch:
                after = key
                try:
                    if await pull(organization, publications, worker, *key):
                        advanced = True
                except AccessDeniedError:
                    # Service grants can be restored independently of the subscription.
                    continue
            if len(batch) < 32:
                after = None
        except Exception:
            log_safely(logger, logging.WARNING, "Share delivery failed. Pending changes will be retried.")
        if not advanced:
            await asyncio.sleep(1)


@asynccontextmanager
async def serve_deliveries(organization, publications):
    worker = None if organization is None else organization._background_principal
    if worker is None or publications is None:
        yield
        return
    task = asyncio.create_task(_run(organization, publications, worker))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
