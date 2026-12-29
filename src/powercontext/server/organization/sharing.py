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
from powercontext.builtin.authz.models import ROLE_ACTIONS, AccessAction, PrincipalRef, ResourceRef
from powercontext.builtin.authz.repository import ACCESS_BINDINGS_TABLE, ACCESS_POLICY_HEADS_TABLE
from powercontext.builtin.authz.service import AccessAuditContext, AccessControlService
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE
from powercontext.builtin.persistence.scope_ownership import MEMBERS, SCOPE_OWNERS
from powercontext.builtin.persistence.sharing import GRANTS, RULES, SHARES, STREAMS, delivery, watermark
from powercontext.server.organization.application import OrganizationError, Row, _one, _required

ACTIVE = ("manual", "automatic")


def conflict():
    return OrganizationError(409, "share_conflict", "The share or subscription has changed. Refresh it and try again.")


def check_version(row, expected):
    if row["version"] != expected:
        raise conflict()


def recipient(owner):
    return {"kind": owner["owner_kind"], "id": owner["owner_id"]}


def grant_view(grant, target, share, inactive):
    total = len(share["entries"])
    source_status = "paused" if len(inactive) == total else "partial" if inactive else "available"
    return {
        "grant_id": grant["grant_id"],
        "share_id": grant["share_id"],
        "share_name": share["name"],
        "provider_id": share["provider_id"],
        "source_status": source_status,
        "recipient": target,
        "version": grant["version"],
        "subscription": grant["subscription"],
        "families": [grant["family"]],
        "retain": True,
        "derive_skill": True,
    }


async def rows(conn, table, *conditions):
    return (await conn.execute(select(table).where(*conditions))).mappings().all()


def selection(share):
    return {entry["source_scope_id"]: entry for entry in json.loads(share["entries"])}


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
        share = _required(await _one(conn, SHARES, SHARES.c.share_id == grant["share_id"]))
        for entry in selection(share).values():
            await start_stream(conn, gid, entry)
    change = {"subscription": state, "version": grant["version"] + 1}
    if state in ("manual", "stopped"):
        change["stopped"] = int(state == "stopped")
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
            if original is None:
                raise AccessDeniedError
            if not original.active_at(datetime.now(UTC)):
                await self.require_continuity(scope_id, action, original)
        return binding

    async def require_continuity(self, scope_id, action, original):
        # Follow overlapping assignments for this exact capability. Rejoining
        # between two worker polls cannot bridge an interval without access.
        if original.resource != ResourceRef.scope(scope_id) or original.subject != self.actor:
            raise AccessDeniedError
        end = min(t for t in (original.expires_at, original.revoked_at) if t is not None)
        b = ACCESS_BINDINGS_TABLE.c
        history = (
            select(b.created_at, b.expires_at, b.revoked_at, b.policy_revision)
            .where(
                b.subject_type == self.actor.type,
                b.subject_id == self.actor.id,
                b.resource_type == "scope",
                b.scope_id == scope_id,
                b.role.in_([role.value for role, actions in ROLE_ACTIONS.items() if action in actions]),
            )
            .order_by(b.created_at)
        )
        now = datetime.now(UTC)
        revision = original.policy_revision
        for row in await self.conn.execute(history):
            start = datetime.fromisoformat(row.created_at)
            if start > end:
                break
            if start == end and row.policy_revision != revision:
                continue
            until = min((datetime.fromisoformat(t) for t in (row.expires_at, row.revoked_at) if t), default=None)
            if until is None or until > now:
                return
            if until > end:
                end, revision = until, row.policy_revision
        raise AccessDeniedError

    async def source(self, source, entry=None):
        owner = await _one(self.conn, SCOPE_OWNERS, SCOPE_OWNERS.c.scope_id == source)
        if owner is not None and (owner["owner_kind"] != "personal" or self.member["personal_scope_id"] != source):
            raise AccessDeniedError
        admin = await self.scope(source, AccessAction.SCOPE_ADMIN, entry and entry["admin_binding"])
        read = await self.scope(source, AccessAction.SCOPE_READ, entry and entry["read_binding"])
        return {"source_scope_id": source, "family": "experience", "admin_binding": admin, "read_binding": read}

    async def sources(self, share_id):
        share = _required(await _one(self.conn, SHARES, SHARES.c.share_id == share_id))
        for entry in selection(share).values():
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

    async def inactive_sources(self, shares):
        # Batch the common case across shares. Only changed bindings need a
        # continuity check, even for invitations that have never been pulled.
        ids = list({
            entry[key]
            for share in shares
            for entry in share["entries"].values()
            for key in ("admin_binding", "read_binding")
        })
        active = set()
        b = ACCESS_BINDINGS_TABLE.c
        now = datetime.now(UTC).isoformat(timespec="microseconds")
        for start in range(0, len(ids), SELECTION_BATCH_SIZE):
            active.update(
                await self.conn.scalars(
                    select(b.binding_id).where(
                        b.binding_id.in_(ids[start : start + SELECTION_BATCH_SIZE]),
                        b.state == "active",
                        (b.expires_at.is_(None)) | (b.expires_at > now),
                    )
                )
            )
        inactive = {}
        providers = {self.provider_id: self.authority}
        for share in shares:
            lost = inactive[share["share_id"]] = []
            for scope, entry in share["entries"].items():
                if entry["admin_binding"] in active and entry["read_binding"] in active:
                    continue
                provider = share["provider_id"]
                try:
                    if provider not in providers:
                        providers[provider] = await self.provider(provider)
                    await providers[provider].source(scope, entry)
                except AccessDeniedError:
                    lost.append(scope)
        return inactive

    async def views(self, share_id=None):
        # Keep the number of reads independent of the number of recipients.
        own = select(SHARES).where(SHARES.c.provider_id == self.provider_id)
        if share_id is not None:
            own = own.where(SHARES.c.share_id == share_id)
        items = {}
        shares = {
            row["share_id"]: dict(row, entries=selection(row))
            for row in (await self.conn.execute(own.order_by(SHARES.c.share_id))).mappings()
        }
        inactive = await self.inactive_sources(shares.values())
        for row in shares.values():
            entries = row["entries"]
            items[row["share_id"]] = {
                "share_id": row["share_id"],
                "name": row["name"],
                "version": row["version"],
                "grants": [],
                "entries": [{"source_scope_id": scope, "family": e["family"]} for scope, e in entries.items()],
                "inactive_source_scope_ids": inactive[row["share_id"]],
            }
        if not items:
            return []
        ids = own.with_only_columns(SHARES.c.share_id)
        grants = (
            select(GRANTS, SCOPE_OWNERS.c.owner_id, SCOPE_OWNERS.c.owner_kind)
            .join(SCOPE_OWNERS, SCOPE_OWNERS.c.scope_id == GRANTS.c.target_scope_id)
            .where(GRANTS.c.share_id.in_(ids), GRANTS.c.subscription != "revoked")
            .order_by(GRANTS.c.grant_id)
        )
        for grant in (await self.conn.execute(grants)).mappings():
            item = items[grant["share_id"]]
            item["grants"].append(
                grant_view(grant, recipient(grant), shares[grant["share_id"]], item["inactive_source_scope_ids"])
            )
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
        entries = [await self.authority.source(source) for source in sorted(sources)]
        await self.conn.execute(insert(SHARES).values(**share, entries=json.dumps(entries)))
        return await self.view(share["share_id"])

    async def advance(self, share, **changes):
        await self.conn.execute(
            update(SHARES).where(SHARES.c.share_id == share["share_id"]).values(version=share["version"] + 1, **changes)
        )

    async def check_renewal(self, share, entries, sources, renew):
        if not renew:
            return
        # Reconfirming a healthy source would silently discard its backlog.
        inactive = await self.inactive_sources([dict(share, entries=entries)])
        if not renew <= sources.intersection(inactive[share["share_id"]]):
            raise conflict()

    async def confirm_recipients(self, grants, confirmed):
        if confirmed != {g["grant_id"] for g in grants}:
            raise conflict()
        for grant in grants:
            if grant["subscription"] != "expired":
                await self.authority.grant(grant)

    async def activate_pending_after_renewal(self, share_id):
        rule = select(RULES).where(
            RULES.c.target_scope_id == GRANTS.c.target_scope_id,
            RULES.c.provider_id == self.provider_id,
            RULES.c.family == GRANTS.c.family,
            RULES.c.enabled == 1,
        )
        pending = await rows(
            self.conn, GRANTS, GRANTS.c.share_id == share_id, GRANTS.c.subscription == "pending", rule.exists()
        )
        if not pending:
            return
        # Recipient access was confirmed before replacing the selection. Another
        # lapsed source can still prevent the whole invitation from activating.
        try:
            await self.authority.sources(share_id)
        except AccessDeniedError:
            return
        for grant in pending:
            await transition(self.conn, grant, "automatic")

    async def replace(self, share_id, sources, expected, confirmed, renew):
        share = await self.owned(share_id)
        check_version(share, expected)
        entries = selection(share)
        await self.check_renewal(share, entries, sources, renew)
        added = (sources - entries.keys()) | renew
        removed = (entries.keys() - sources) | renew
        if not added and not removed:
            return await self.view(share_id)
        grants = await self.grants(share_id)
        if added:
            await self.confirm_recipients(grants, confirmed)
        if removed:
            await self.conn.execute(
                delete(STREAMS).where(
                    STREAMS.c.grant_id.in_(select(GRANTS.c.grant_id).where(GRANTS.c.share_id == share_id)),
                    STREAMS.c.source_scope_id.in_(removed),
                )
            )
        for source in sorted(added):
            entries[source] = await self.authority.source(source)
            for grant in grants:
                if grant["subscription"] in ACTIVE:
                    await start_stream(self.conn, grant["grant_id"], entries[source])
        await self.advance(share, entries=json.dumps([entries[source] for source in sorted(sources)]))
        if renew:
            await self.activate_pending_after_renewal(share_id)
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
        old = await _one(
            self.conn,
            GRANTS,
            GRANTS.c.share_id == share_id,
            GRANTS.c.target_scope_id == target,
            GRANTS.c.family == "experience",
        )
        if old and old["subscription"] not in ("revoked", "expired"):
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
            "grant_id": old["grant_id"] if old else uuid4().hex,
            "family": "experience",
            "stopped": old["stopped"] if old else 0,
            "share_id": share_id,
            "target_scope_id": target,
            "read_binding": binding,
            "subscription": "stopped" if old and old["stopped"] else "pending",
            "version": old["version"] + 1 if old else 1,
        }
        if old:
            await self.conn.execute(update(GRANTS).where(GRANTS.c.grant_id == old["grant_id"]).values(**grant))
        else:
            await self.conn.execute(insert(GRANTS).values(**grant))
        if not grant["stopped"] and rule and rule["enabled"]:
            grant = await transition(self.conn, grant, "automatic")
        await self.advance(share)
        return grant_view(grant, recipient(owner), dict(share, entries=selection(share)), [])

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
        details = dict(share, entries=selection(share))
        inactive = await self.inactive_sources([details])
        return grant_view(grant, recipient(owner), details, inactive[share["share_id"]])

    async def inbox(self, kind, identifier):
        owner = await self.target(kind, identifier)
        scope = owner["scope_id"]
        await self.authority.scope(scope, AccessAction.SCOPE_ADMIN)
        invitations = (
            select(GRANTS, SHARES.c.name, SHARES.c.provider_id, SHARES.c.entries)
            .join(SHARES, SHARES.c.share_id == GRANTS.c.share_id)
            .where(GRANTS.c.target_scope_id == scope, GRANTS.c.subscription != "revoked")
            .order_by(GRANTS.c.grant_id)
        )
        offers = [dict(row, entries=selection(row)) for row in (await self.conn.execute(invitations)).mappings()]
        inactive = await self.inactive_sources(offers)
        grants = [grant_view(row, recipient(owner), row, inactive[row["share_id"]]) for row in offers]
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
