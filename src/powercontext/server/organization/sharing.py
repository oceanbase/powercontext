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


"""Bilateral, member-authorized artifact sharing within one organization."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import AccessAction, PrincipalRef, ResourceRef
from powercontext.builtin.authz.repository import ACCESS_POLICY_HEADS_TABLE
from powercontext.builtin.authz.service import AccessAuditContext, AccessControlService
from powercontext.builtin.persistence.scope_ownership import MEMBERS, SCOPE_OWNERS
from powercontext.builtin.persistence.sharing import ENTRIES, GRANTS, RULES, SHARES, STREAMS, delivery, watermark
from powercontext.server.organization.application import OrganizationError, Row, _one, _required

ACTIVE = ("manual", "automatic")


def conflict():
    return OrganizationError(409, "share_conflict", "The share or subscription has changed. Refresh it and try again.")


def check_version(row, expected):
    if row["version"] != expected:
        raise conflict()


def recipient(owner):
    return {"kind": owner["owner_kind"], "id": owner["owner_id"]}


def grant_view(grant, target, name, provider_id):
    return {
        "grant_id": grant["grant_id"],
        "share_id": grant["share_id"],
        "share_name": name,
        "provider_id": provider_id,
        "recipient": target,
        "version": grant["version"],
        "subscription": grant["subscription"],
        "families": ["experience"],
        "retain": True,
        "derive_skill": True,
    }


async def rows(conn, table, *conditions):
    return (await conn.execute(select(table).where(*conditions))).mappings().all()


async def start_stream(conn, grant_id, entry):
    scope, family = entry["source_scope_id"], entry["family"]
    position = await watermark(conn, scope, family)
    await conn.execute(
        insert(STREAMS).values(grant_id=grant_id, source_scope_id=scope, family=family, position=position)
    )


async def transition(conn, grant, state):
    current = grant["subscription"]
    if current == state:
        return grant
    gid = grant["grant_id"]
    if current in ACTIVE and state not in ACTIVE:
        await conn.execute(delete(STREAMS).where(STREAMS.c.grant_id == gid))
    if current not in ACTIVE and state in ACTIVE:
        for entry in await rows(conn, ENTRIES, ENTRIES.c.share_id == grant["share_id"]):
            await start_stream(conn, gid, entry)
    change = {"subscription": state, "version": grant["version"] + 1}
    await conn.execute(update(GRANTS).where(GRANTS.c.grant_id == gid).values(**change))
    return dict(grant, **change)


@asynccontextmanager
async def sharing_transaction(organization):
    async with organization._write() as conn:
        # Organization changes take the ownership lock. Independent Scope role
        # mutations serialize on the Access policy head instead.
        await conn.execute(select(ACCESS_POLICY_HEADS_TABLE.c.revision).with_for_update())
        yield conn


@dataclass
class Authority:
    conn: AsyncConnection
    access: AccessControlService
    member: Row
    context: AccessAuditContext

    @property
    def actor(self):
        return PrincipalRef(type="user", id=self.member["account_id"])

    async def scope(self, scope_id, action, previous=None):
        result = await self.access.require(self.actor, action, ResourceRef.scope(scope_id), context=self.context)
        binding = result.matched_binding_id
        if not binding or self.access.relationships is None:
            raise AccessDeniedError
        # A fresh role after departure must never reactivate old consent. An
        # additional role does not invalidate an existing, still-active grant.
        if previous and binding != previous:
            original = await self.access.relationships.get_binding(previous)
            if original is None or not original.active_at(datetime.now(UTC)):
                raise AccessDeniedError
        return binding

    async def source(self, source, entry=None):
        owner = await _one(self.conn, SCOPE_OWNERS, SCOPE_OWNERS.c.scope_id == source)
        if owner is not None and (owner["owner_kind"] != "personal" or self.member["personal_scope_id"] != source):
            raise AccessDeniedError
        admin = await self.scope(source, AccessAction.SCOPE_ADMIN, entry and entry["admin_binding"])
        read = await self.scope(source, AccessAction.SCOPE_READ, entry and entry["read_binding"])
        return {"source_scope_id": source, "family": "experience", "admin_binding": admin, "read_binding": read}

    async def sources(self, share_id):
        for entry in await rows(self.conn, ENTRIES, ENTRIES.c.share_id == share_id):
            await self.source(entry["source_scope_id"], entry)

    async def grant(self, grant):
        await self.scope(grant["target_scope_id"], AccessAction.SCOPE_READ, grant["read_binding"])


@dataclass
class Sharing:
    authority: Authority

    @property
    def conn(self):
        return self.authority.conn

    @property
    def provider_id(self):
        return self.authority.member["member_id"]

    async def target(self, kind, identifier):
        if kind not in ("team", "project"):
            raise AccessDeniedError
        c = SCOPE_OWNERS.c
        return _required(
            await _one(
                self.conn,
                SCOPE_OWNERS,
                c.org_id == self.authority.member["org_id"],
                c.owner_kind == kind,
                c.owner_id == identifier,
            )
        )

    async def owner(self, scope_id):
        return _required(
            await _one(
                self.conn,
                SCOPE_OWNERS,
                SCOPE_OWNERS.c.scope_id == scope_id,
                SCOPE_OWNERS.c.org_id == self.authority.member["org_id"],
            )
        )

    async def provider(self, provider_id):
        member = await _one(
            self.conn,
            MEMBERS,
            MEMBERS.c.member_id == provider_id,
            MEMBERS.c.org_id == self.authority.member["org_id"],
            MEMBERS.c.state == "active",
        )
        if member is None:
            raise AccessDeniedError
        return Authority(
            self.conn,
            self.authority.access,
            member,
            AccessAuditContext(transport="background", operation="share_eligibility"),
        )

    async def owned(self, share_id):
        return _required(
            await _one(self.conn, SHARES, SHARES.c.share_id == share_id, SHARES.c.provider_id == self.provider_id)
        )

    async def grants(self, share_id):
        return await rows(self.conn, GRANTS, GRANTS.c.share_id == share_id, GRANTS.c.subscription != "revoked")

    async def views(self, share_id=None):
        # Keep the number of reads independent of the number of recipients.
        own = select(SHARES).where(SHARES.c.provider_id == self.provider_id)
        if share_id is not None:
            own = own.where(SHARES.c.share_id == share_id)
        items = {
            row["share_id"]: {
                "share_id": row["share_id"],
                "name": row["name"],
                "version": row["version"],
                "grants": [],
                "entries": [],
            }
            for row in (await self.conn.execute(own.order_by(SHARES.c.share_id))).mappings()
        }
        if not items:
            return []
        ids = own.with_only_columns(SHARES.c.share_id)
        entries = select(ENTRIES).where(ENTRIES.c.share_id.in_(ids)).order_by(ENTRIES.c.source_scope_id)
        for entry in (await self.conn.execute(entries)).mappings():
            items[entry["share_id"]]["entries"].append({
                "source_scope_id": entry["source_scope_id"],
                "family": entry["family"],
            })
        grants = (
            select(GRANTS, SCOPE_OWNERS.c.owner_id, SCOPE_OWNERS.c.owner_kind)
            .join(SCOPE_OWNERS, SCOPE_OWNERS.c.scope_id == GRANTS.c.target_scope_id)
            .where(GRANTS.c.share_id.in_(ids), GRANTS.c.subscription != "revoked")
            .order_by(GRANTS.c.grant_id)
        )
        for grant in (await self.conn.execute(grants)).mappings():
            item = items[grant["share_id"]]
            item["grants"].append(grant_view(grant, recipient(grant), item["name"], self.provider_id))
        return list(items.values())

    async def view(self, share_id):
        (item,) = await self.views(share_id)
        return item

    async def create(self, name, request_id, sources):
        digest = sha256(json.dumps([name, sorted(sources), "experience"]).encode()).hexdigest()
        old = await _one(self.conn, SHARES, SHARES.c.provider_id == self.provider_id, SHARES.c.request_id == request_id)
        if old:
            if old["request_digest"] != digest:
                raise conflict()
            return await self.view(old["share_id"])
        share = {
            "share_id": uuid4().hex,
            "provider_id": self.provider_id,
            "name": name,
            "request_id": request_id,
            "request_digest": digest,
            "version": 1,
        }
        entries = [
            dict(share_id=share["share_id"], **await self.authority.source(source)) for source in sorted(sources)
        ]
        await self.conn.execute(insert(SHARES).values(**share))
        await self.conn.execute(insert(ENTRIES), entries)
        return await self.view(share["share_id"])

    async def advance(self, share):
        await self.conn.execute(
            update(SHARES).where(SHARES.c.share_id == share["share_id"]).values(version=share["version"] + 1)
        )

    async def replace(self, share_id, sources, expected, confirmed):
        share = await self.owned(share_id)
        check_version(share, expected)
        grants = await self.grants(share_id)
        current = {e["source_scope_id"] for e in await rows(self.conn, ENTRIES, ENTRIES.c.share_id == share_id)}
        if sources - current:
            if confirmed != {g["grant_id"] for g in grants}:
                raise conflict()
            for g in grants:
                if g["subscription"] != "expired":
                    await self.authority.grant(g)
        for source in sorted(sources - current):
            entry = await self.authority.source(source)
            await self.conn.execute(insert(ENTRIES).values(share_id=share_id, **entry))
            for g in grants:
                if g["subscription"] in ACTIVE:
                    await start_stream(self.conn, g["grant_id"], entry)
        if removed := current - sources:
            await self.conn.execute(
                delete(STREAMS).where(
                    STREAMS.c.grant_id.in_(select(GRANTS.c.grant_id).where(GRANTS.c.share_id == share_id)),
                    STREAMS.c.source_scope_id.in_(removed),
                )
            )
            await self.conn.execute(
                delete(ENTRIES).where(ENTRIES.c.share_id == share_id, ENTRIES.c.source_scope_id.in_(removed))
            )
        if sources != current:
            await self.advance(share)
        return await self.view(share_id)

    async def offer(self, share_id, kind, identifier, expected, *, retain, derive_skill):
        if not retain or not derive_skill:
            raise OrganizationError(
                400, "share_consent_required", "Sharing requires retention and local skill derivation."
            )
        share = await self.owned(share_id)
        check_version(share, expected)
        owner = await self.target(kind, identifier)
        target = owner["scope_id"]
        if any(g["target_scope_id"] == target for g in await self.grants(share_id)):
            raise conflict()
        binding = await self.authority.scope(target, AccessAction.SCOPE_READ)
        await self.authority.sources(share_id)
        rule = await _one(
            self.conn,
            RULES,
            RULES.c.target_scope_id == target,
            RULES.c.provider_id == self.provider_id,
            RULES.c.family == "experience",
        )
        grant = {
            "grant_id": uuid4().hex,
            "share_id": share_id,
            "target_scope_id": target,
            "read_binding": binding,
            "subscription": "pending",
            "version": 1,
        }
        await self.conn.execute(insert(GRANTS).values(**grant))
        if rule and rule["enabled"]:
            grant = await transition(self.conn, grant, "automatic")
        await self.advance(share)
        return grant_view(grant, recipient(owner), share["name"], share["provider_id"])

    async def invitation(self, grant_id):
        return _required(
            await _one(self.conn, GRANTS, GRANTS.c.grant_id == grant_id, GRANTS.c.subscription != "revoked")
        )

    async def revoke(self, grant_id, expected):
        grant = await self.invitation(grant_id)
        share = await self.owned(grant["share_id"])
        check_version(grant, expected)
        await transition(self.conn, grant, "revoked")
        await self.advance(share)

    async def subscribe(self, grant_id, expected, *, enabled):
        grant = await self.invitation(grant_id)
        owner = await self.owner(grant["target_scope_id"])
        await self.authority.scope(owner["scope_id"], AccessAction.SCOPE_ADMIN)
        check_version(grant, expected)
        share = _required(await _one(self.conn, SHARES, SHARES.c.share_id == grant["share_id"]))
        if enabled:
            provider = await self.provider(share["provider_id"])
            await provider.grant(grant)
            if grant["subscription"] not in ACTIVE:
                await provider.sources(grant["share_id"])
        grant = await transition(self.conn, grant, "manual" if enabled else "stopped")
        return grant_view(grant, recipient(owner), share["name"], share["provider_id"])

    async def inbox(self, kind, identifier):
        owner = await self.target(kind, identifier)
        scope = owner["scope_id"]
        await self.authority.scope(scope, AccessAction.SCOPE_ADMIN)
        invitations = (
            select(GRANTS, SHARES.c.name, SHARES.c.provider_id)
            .join(SHARES, SHARES.c.share_id == GRANTS.c.share_id)
            .where(GRANTS.c.target_scope_id == scope, GRANTS.c.subscription != "revoked")
            .order_by(GRANTS.c.grant_id)
        )
        grants = [
            grant_view(row, recipient(owner), row["name"], row["provider_id"])
            for row in (await self.conn.execute(invitations)).mappings()
        ]
        rules = [
            {
                "recipient": recipient(owner),
                "provider_id": r["provider_id"],
                "family": r["family"],
                "enabled": bool(r["enabled"]),
                "version": r["version"],
            }
            for r in await rows(self.conn, RULES, RULES.c.target_scope_id == scope)
        ]
        return {"grants": grants, "rules": rules}

    async def rule(self, kind, identifier, provider_id, expected, *, enabled):
        owner = await self.target(kind, identifier)
        scope = owner["scope_id"]
        await self.authority.scope(scope, AccessAction.SCOPE_ADMIN)
        key = (RULES.c.target_scope_id == scope, RULES.c.provider_id == provider_id, RULES.c.family == "experience")
        rule = await _one(self.conn, RULES, *key)
        if expected != (rule["version"] if rule else 0):
            raise conflict()
        provider = await self.provider(provider_id) if enabled else None
        if provider is not None:
            await provider.scope(scope, AccessAction.SCOPE_READ)
        values = {"enabled": int(enabled), "version": expected + 1}
        if rule:
            await self.conn.execute(update(RULES).where(*key).values(**values))
        else:
            await self.conn.execute(
                insert(RULES).values(target_scope_id=scope, provider_id=provider_id, family="experience", **values)
            )
        eligible = select(SHARES.c.share_id).where(SHARES.c.provider_id == provider_id)
        for grant in await rows(
            self.conn,
            GRANTS,
            GRANTS.c.target_scope_id == scope,
            GRANTS.c.share_id.in_(eligible),
            GRANTS.c.subscription == ("pending" if enabled else "automatic"),
        ):
            if provider is not None:
                try:
                    await provider.grant(grant)
                    await provider.sources(grant["share_id"])
                except AccessDeniedError:
                    continue
            await transition(self.conn, grant, "automatic" if enabled else "pending")
        return {
            "recipient": recipient(owner),
            "provider_id": provider_id,
            "family": "experience",
            "enabled": enabled,
            "version": expected + 1,
        }

    async def receipt(self, scope, artifact_id, revision):
        await self.owner(scope)
        actor = self.authority.actor
        ctx = self.authority.context
        resource = ResourceRef.artifact(scope, family="experience", artifact_id=artifact_id)
        await self.authority.access.require(actor, AccessAction.ARTIFACT_READ, resource, context=ctx)
        ref = ArtifactRef(family="experience", artifact_id=artifact_id, revision=revision)
        row = _required(await delivery(self.conn, scope, ref))
        result = {
            "scope_id": scope,
            "artifact_id": artifact_id,
            "revision": revision,
            "family": "experience",
            "content_digest": row["content_digest"],
            "retain": bool(row["retain"]),
            "derive_skill": bool(row["derive_skill"]),
        }
        source = ResourceRef.artifact(row["source_scope_id"], family="experience", artifact_id=row["artifact_id"])
        if (await self.authority.access.check(actor, AccessAction.ARTIFACT_READ, source, context=ctx)).allowed:
            result.update(
                source_scope_id=row["source_scope_id"],
                source_artifact_id=row["artifact_id"],
                source_revision=row["revision"],
            )
        return result
