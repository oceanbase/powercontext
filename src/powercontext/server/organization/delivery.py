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
from itertools import groupby
from uuid import uuid4

from sqlalchemy import and_, delete, insert, select, tuple_, update

from powercontext._logging import log_safely
from powercontext.artifacts import ArtifactAddress, ArtifactRef
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import AccessAction, ResourceRef
from powercontext.builtin.authz.service import AccessAuditContext
from powercontext.builtin.persistence.scope_ownership import MEMBERS
from powercontext.builtin.persistence.sharing import (
    CHANGES,
    GRANTS,
    PUBLICATIONS,
    SHARES,
    STREAMS,
)
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE
from powercontext.builtin.publication import ArtifactPublicationRequest
from powercontext.server.organization.application import _one, _required
from powercontext.server.organization.sharing import ACTIVE, Authority, selection, sharing_transaction, transition

logger = logging.getLogger(__name__)
_CONTEXT = AccessAuditContext(transport="background", operation="pull_share")


_PAGE_SIZE = 32


async def pending(database, after=None):
    """Drive the bounded lookup from changed sources, including stale notifications."""
    r, s = CHANGES.c, STREAMS.c
    key = (r.source_scope_id, r.family)
    match = and_(s.source_scope_id == r.source_scope_id, s.family == r.family, s.position < r.position)
    statement = (
        select(*key, r.position, s.grant_id)
        .select_from(CHANGES.outerjoin(STREAMS, match))
        .where(r.ready == 1)
        .order_by(*key)
        .limit(_PAGE_SIZE + 1)
    )
    if after is not None:
        statement = statement.where(tuple_(*key) > tuple_(*after))
    async with database.transaction() as conn:
        return (await conn.execute(statement)).all()


async def subscribers(database, source, after=None):
    scope_id, family, position = source
    s = STREAMS.c
    key = (s.position, s.grant_id)
    statement = (
        select(*key)
        .where(s.source_scope_id == scope_id, s.family == family, s.position < position)
        .order_by(*key)
        .limit(_PAGE_SIZE)
    )
    if after is not None:
        statement = statement.where(tuple_(*key) > tuple_(*after))
    async with database.transaction() as conn:
        return (await conn.execute(statement)).all()


async def acknowledge(database, source):
    # Another worker may be draining the same source. A concurrent write
    # advances the position and must survive acknowledgement of the old one.
    scope_id, family, position = source
    s, r = STREAMS.c, CHANGES.c
    lagging = select(s.grant_id).where(s.source_scope_id == scope_id, s.family == family, s.position < position)
    async with database.transaction() as conn:
        await conn.execute(
            update(CHANGES)
            .values(ready=0)
            .where(r.source_scope_id == scope_id, r.family == family, r.position == position, ~lagging.exists())
        )


async def active_head(conn, scope, family, artifact_id):
    h = ARTIFACT_HEADS_TABLE.c
    return await conn.scalar(
        select(h.revision)
        .where(h.scope_id == scope, h.family == family, h.artifact_id == artifact_id, h.lifecycle_state == "active")
        .with_for_update()
    )


async def copy_revision(conn, publications, share, grant, source):
    target = grant["target_scope_id"]
    ref = source.artifact
    identity = [target, source.scope_id, ref.family, ref.artifact_id]
    key = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    p = PUBLICATIONS.c
    latest = (
        (
            await conn.execute(
                select(PUBLICATIONS).where(p.origin_key == key).order_by(p.source_revision.desc()).limit(1)
            )
        )
        .mappings()
        .first()
    )
    previous = None
    if latest:
        if latest["source_revision"] > ref.revision:
            return
        previous = ArtifactRef(family=ref.family, artifact_id=latest["copy_id"], revision=latest["copy_revision"])
    if latest and latest["source_revision"] == ref.revision:
        if await _one(
            conn, PUBLICATIONS, p.origin_key == key, p.source_revision == ref.revision, p.grant_id == grant["grant_id"]
        ):
            return
        copy_id, local_revision = latest["copy_id"], latest["copy_revision"]
    else:
        if previous and await active_head(conn, target, ref.family, previous.artifact_id) != previous.revision:
            return
        # A caller-controlled public idempotency key cannot stand in for consent.
        publication = await publications.publish_in_transaction(
            conn,
            ArtifactPublicationRequest(source=source, target_scope_id=target, idempotency_key=uuid4().hex),
            previous_copy=previous,
        )
        copy_id, local_revision = publication.target.artifact.artifact_id, publication.target.artifact.revision
    await conn.execute(
        insert(PUBLICATIONS).values(
            origin_key=key,
            source_revision=ref.revision,
            grant_id=grant["grant_id"],
            grant_version=grant["version"],
            share_version=share["version"],
            target_scope_id=target,
            copy_id=copy_id,
            copy_revision=local_revision,
            retain=1,
            derive_skill=1,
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
        entry = selection(share)[scope_id]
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
        revision = await active_head(conn, scope_id, family, change["artifact_id"])
        if revision is None:
            await conn.execute(update(STREAMS).where(*stream_key).values(position=change["position"]))
            return True
        ref = ArtifactRef(family=family, artifact_id=change["artifact_id"], revision=revision)
        resource = ResourceRef.artifact(scope_id, family=family, artifact_id=ref.artifact_id)
        await access.require(provider.actor, AccessAction.ARTIFACT_SHARE, resource, context=_CONTEXT)
        await access.for_background(worker).require(
            worker, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(grant["target_scope_id"]), context=_CONTEXT
        )
        await copy_revision(conn, publications, share, grant, ArtifactAddress(scope_id=scope_id, artifact=ref))
        await conn.execute(update(STREAMS).where(*stream_key).values(position=change["position"]))
        return True


async def _drain_page(organization, publications, worker, source, grants):
    advanced = failed = False
    for grant_id in grants:
        try:
            if await pull(organization, publications, worker, grant_id, *source[:2]):
                advanced = True
        except AccessDeniedError:
            # Service grants can be restored independently of the subscription.
            continue
        except Exception:
            # A publication failure for one recipient must not starve its peers.
            failed = True
    if failed:
        log_safely(logger, logging.WARNING, "Share delivery failed. Pending changes will be retried.")
    await acknowledge(organization.database, source)
    return advanced


async def _round(organization, publications, worker, cursors):
    after = None
    advanced = False
    following = {}
    while batch := await pending(organization.database, after):
        for source, rows in groupby(batch[:_PAGE_SIZE], key=lambda row: row[:3]):
            after = source[:2]
            try:
                if len(batch) > _PAGE_SIZE and batch[-1][:3] == source:
                    # Give other sources a turn before resuming a large fanout.
                    # These hints are disposable. STREAMS owns committed progress.
                    page = await subscribers(organization.database, source, cursors.get(after))
                    if len(page) == _PAGE_SIZE:
                        following[after] = page[-1]
                    grants = [grant for _, grant in page]
                else:
                    grants = [row.grant_id for row in rows if row.grant_id is not None]
                if await _drain_page(organization, publications, worker, source, grants):
                    advanced = True
            except Exception:
                log_safely(logger, logging.WARNING, "Share delivery failed. Pending changes will be retried.")
        if len(batch) <= _PAGE_SIZE:
            break
    return advanced, following


async def _run(organization, publications, worker):
    cursors = {}
    while True:
        try:
            advanced, cursors = await _round(organization, publications, worker, cursors)
        except Exception:
            log_safely(logger, logging.WARNING, "Share discovery failed. Pending changes will be retried.")
            advanced = False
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
