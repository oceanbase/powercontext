# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessConflictError,
    AccessDeniedError,
    AccessInvalidRequestError,
    AccessResourceType,
    AccessRole,
    AuditSearchRequest,
    BindingSearchRequest,
    CreateBinding,
    PrincipalRef,
    ReplaceBinding,
    ResourceRef,
)
from powercontext.builtin.authz.composition import open_builtin_access_control, open_casbin_access_control
from powercontext.builtin.authz.repository import (
    ACCESS_POLICY_HEADS_TABLE,
    ACCESS_TABLES,
    RelationalAccessRepository,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile

ADMIN = PrincipalRef(type="service", id="admin")
ALICE = PrincipalRef(type="user", id="alice")
BOB = PrincipalRef(type="user", id="bob")
AUDIT = AccessAuditContext(transport="http", operation="test")
A, B = ResourceRef.scope("a"), ResourceRef.scope("b")

pytestmark = pytest.mark.parametrize("open_access", [open_builtin_access_control, open_casbin_access_control])


@pytest.mark.parametrize("mutation", ["revoke", "replace"])
def test_prefetch_tracks_the_checked_scopes_and_inherited_server_authority(tmp_path: Path, open_access, mutation):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'policy.db'}")
        async with (
            open_access(config, bootstrap_administrators=(ADMIN,)) as service,
            SQLiteProfile.open(config, tables=ACCESS_TABLES) as reader,
        ):
            grant = await service.create_binding(
                ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_VIEWER, "read-a"), context=AUDIT
            )
            await service.create_binding(ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "read-b"), context=AUDIT)
            before_b = await service.check(ALICE, AccessAction.SCOPE_READ, B, context=AUDIT)
            await service.establish_artifact_owner(
                ResourceRef.artifact("a", family="skill", artifact_id="isolated-a"),
                BOB,
                idempotency_key="owner-isolated-a",
                context=AUDIT,
            )
            after_additive_b = await service.check(ALICE, AccessAction.SCOPE_READ, B, context=AUDIT)
            assert before_b.policy_revision is not None and after_additive_b.policy_revision == before_b.policy_revision

            async def prefetched(scope, action, resources, *, observed_revision=None):
                async with reader.database.transaction(consistent_snapshot=True) as connection:
                    bound = service.with_connection(connection)
                    async with bound.prefetch_point_decisions(
                        connection, ALICE, resources, context=AUDIT, observed_revision=observed_revision
                    ) as ready:
                        if observed_revision is None and len(resources) == 1:
                            assert ready
                        return await bound.check(ALICE, action, scope, context=AUDIT)

            async with service.point_decision_batch(ALICE, context=AUDIT):
                # Bumping the Server epoch on revocation makes A alone match an earlier multi-Scope sum.
                first = await prefetched(A, AccessAction.SCOPE_READ, (A, B))
                assert first.allowed
                if mutation == "replace":
                    await service.replace_binding(
                        ADMIN, ReplaceBinding(grant.binding_id, grant.version, BOB, "replace-a"), context=AUDIT
                    )
                    await service.require(BOB, AccessAction.SCOPE_READ, A, context=AUDIT)
                else:
                    await service.revoke_binding(
                        ADMIN,
                        grant.binding_id,
                        expected_version=grant.version,
                        idempotency_key="revoke-a",
                        context=AUDIT,
                    )
                current = await service.check(ALICE, AccessAction.SCOPE_READ, A, context=AUDIT)
                assert not current.allowed and current.policy_revision is not None
                assert first.policy_revision != current.policy_revision
                # Recheck a model input with the new observation before refreshing the batch normally.
                observed = await prefetched(A, AccessAction.SCOPE_READ, (A,), observed_revision=current.policy_revision)
                assert not observed.allowed
                assert not (await prefetched(A, AccessAction.SCOPE_READ, (A,))).allowed
                after_b = await prefetched(B, AccessAction.SCOPE_READ, (B,))
                assert not after_b.allowed
                assert not (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                server = await service.create_binding(
                    ADMIN, CreateBinding(ALICE, ResourceRef.server(), AccessRole.SERVER_ADMIN, "admin"), context=AUDIT
                )
                assert (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                await service.revoke_binding(
                    ADMIN,
                    server.binding_id,
                    expected_version=server.version,
                    idempotency_key="revoke-admin",
                    context=AUDIT,
                )
                assert not (await prefetched(B, AccessAction.SCOPE_ADMIN, (B,))).allowed
                assert after_b.policy_revision != before_b.policy_revision

    asyncio.run(scenario())


def test_cross_scope_owners_invalidate_resource_discovery(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            start = int(await repository.policy_revision())
            owners = (
                (ResourceRef.artifact("b", family="skill", artifact_id="same"), "owner-b"),
                (ResourceRef.artifact("a", family="skill", artifact_id="same"), "owner-a"),
            )
            created = await service.establish_artifact_owners(owners, ALICE, context=AUDIT)
            assert tuple(item.resource for item in created) == tuple(resource for resource, _ in owners)
            assert int(await repository.policy_revision()) == start + 2
            assert await service.establish_artifact_owners(owners, ALICE, context=AUDIT) == created
            assert int(await repository.policy_revision()) == start + 2

            async def discover(cursor=None):
                return await service.list_resources(
                    ALICE,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    family="skill",
                    cursor=cursor,
                    limit=1,
                    context=AUDIT,
                )

            page = await discover()
            assert page.total == 2 and page.next_cursor
            owned = owners[0][0]
            before = await service.require(ALICE, AccessAction.ARTIFACT_READ, owned, context=AUDIT)
            await service.establish_artifact_owner(
                ResourceRef.artifact("c", family="skill", artifact_id="same"),
                ALICE,
                idempotency_key="owner-c",
                context=AUDIT,
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(page.next_cursor)
            assert (await discover()).total == 3
            after = await service.require(ALICE, AccessAction.ARTIFACT_READ, owned, context=AUDIT)
            assert before.policy_revision is not None and after.policy_revision == before.policy_revision

    asyncio.run(scenario())


@pytest.mark.parametrize("listing", ["bindings", "audit"])
def test_server_pages_follow_server_authority_across_scope_writes(open_access, listing):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            server = ResourceRef.server()
            grant = await service.create_binding(
                ADMIN, CreateBinding(ALICE, server, AccessRole.SERVER_ADMIN, "alice-admin"), context=AUDIT
            )
            await service.create_binding(ADMIN, CreateBinding(BOB, A, AccessRole.SCOPE_VIEWER, "view-a"), context=AUDIT)

            async def page(cursor=None, actor=ALICE):
                if listing == "bindings":
                    query = BindingSearchRequest(management_resource=server, cursor=cursor, limit=1)
                    return await service.list_bindings(actor, query, context=AUDIT)
                audit = AuditSearchRequest(resource=server, cursor=cursor, limit=1)
                return await service.list_audit(actor, audit, context=AUDIT)

            first = await page()
            assert first.next_cursor
            await service.create_binding(ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "view-b"), context=AUDIT)
            await service.establish_artifact_owner(
                ResourceRef.artifact("a", family="skill", artifact_id="new"),
                BOB,
                idempotency_key="owner",
                context=AUDIT,
            )
            second = await page(first.next_cursor)
            assert second.items and second.items != first.items
            with pytest.raises(AccessInvalidRequestError):
                await page(first.next_cursor, actor=ADMIN)

            await service.create_binding(
                ADMIN, CreateBinding(BOB, server, AccessRole.SERVER_ADMIN, "bob-admin"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(first.next_cursor)
            fresh = await page()
            assert fresh.next_cursor
            await service.revoke_binding(
                ADMIN,
                grant.binding_id,
                expected_version=grant.version,
                idempotency_key="revoke-alice-admin",
                context=AUDIT,
            )
            with pytest.raises(AccessDeniedError):
                await page(fresh.next_cursor)

    asyncio.run(scenario())


def test_scope_pages_ignore_unrelated_writes_but_expire_after_local_or_server_changes(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            for user in (ALICE, BOB):
                await service.create_binding(
                    ADMIN, CreateBinding(user, A, AccessRole.SCOPE_VIEWER, "read-" + user.id), context=AUDIT
                )
            query = BindingSearchRequest(management_resource=A, limit=1)

            async def page(cursor=None):
                return await service.list_bindings(ADMIN, replace(query, cursor=cursor), context=AUDIT)

            first = await page()
            assert first.next_cursor
            await service.create_binding(
                ADMIN, CreateBinding(ALICE, B, AccessRole.SCOPE_VIEWER, "other"), context=AUDIT
            )
            assert (await page(first.next_cursor)).items
            await service.create_binding(
                ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_CONTRIBUTOR, "local"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(first.next_cursor)
            fresh = await page()
            assert fresh.next_cursor
            await service.create_binding(
                ADMIN, CreateBinding(BOB, ResourceRef.server(), AccessRole.SERVER_ADMIN, "server"), context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await page(fresh.next_cursor)

    asyncio.run(scenario())


def test_discovery_tracks_the_principals_grants_without_invalidating_unrelated_pages(open_access):
    async def scenario():
        async with open_access(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:

            async def discover(cursor=None):
                return await service.list_resources(
                    ALICE,
                    action=AccessAction.SCOPE_READ,
                    resource_type=AccessResourceType.SCOPE,
                    cursor=cursor,
                    limit=1,
                    context=AUDIT,
                )

            async def grant(subject, resource, key):
                return await service.create_binding(
                    ADMIN, CreateBinding(subject, resource, AccessRole.SCOPE_VIEWER, key), context=AUDIT
                )

            await grant(ALICE, A, "alice-a")
            b = await grant(ALICE, B, "alice-b")
            first = await discover()
            assert first.next_cursor and first.total == 2
            await grant(BOB, ResourceRef.scope("other"), "bob-other")
            second = await discover(first.next_cursor)
            assert set(first.items + second.items) == {A, B}

            await grant(ALICE, ResourceRef.scope("new"), "alice-new")
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(first.next_cursor)
            fresh = await discover()
            assert fresh.next_cursor and fresh.total == 3
            await service.revoke_binding(
                ADMIN, b.binding_id, expected_version=b.version, idempotency_key="revoke-b", context=AUDIT
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await discover(fresh.next_cursor)
            latest = await discover()
            assert latest.next_cursor and latest.total == 2
            assert B not in latest.items + (await discover(latest.next_cursor)).items

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["revoke", "replace"])
def test_scope_revocation_fences_pre_split_global_head_batch_caches(tmp_path: Path, open_access, mutation, monkeypatch):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'rolling.db'}")
        async with (
            open_access(config, bootstrap_administrators=(ADMIN,)) as writer,
            open_access(config) as legacy_reader,
            SQLiteProfile.open(config, tables=ACCESS_TABLES) as reader_db,
        ):
            grant = await writer.create_binding(
                ADMIN, CreateBinding(ALICE, A, AccessRole.SCOPE_VIEWER, "read-a"), context=AUDIT
            )

            async def global_only_revision(self, _scope_ids=None):
                async with self._database.connection(self._bound_connection) as connection:
                    value = await connection.scalar(
                        select(ACCESS_POLICY_HEADS_TABLE.c.revision).where(
                            ACCESS_POLICY_HEADS_TABLE.c.name == "authorization"
                        )
                    )
                return str(value or 0)

            async def legacy_prefetched():
                async with reader_db.database.transaction(consistent_snapshot=True) as connection:
                    bound = legacy_reader.with_connection(connection)
                    bound_repo = getattr(bound.provider, "_repository", None)
                    assert isinstance(bound_repo, RelationalAccessRepository)
                    monkeypatch.setattr(
                        bound_repo,
                        "revision_for_scopes",
                        global_only_revision.__get__(bound_repo, RelationalAccessRepository),
                    )
                    async with bound.prefetch_point_decisions(connection, ALICE, (A,), context=AUDIT) as ready:
                        assert ready
                        return await bound.check(ALICE, AccessAction.SCOPE_READ, A, context=AUDIT)

            initial_global = await global_only_revision(writer.relationships)
            async with legacy_reader.point_decision_batch(ALICE, context=AUDIT):
                assert (await legacy_prefetched()).allowed

                # High-frequency additive Scope writes do not contend on the global 'authorization' row.
                await writer.create_binding(
                    ADMIN, CreateBinding(BOB, B, AccessRole.SCOPE_VIEWER, "read-b"), context=AUDIT
                )
                await writer.establish_artifact_owner(
                    ResourceRef.artifact("a", family="skill", artifact_id="item-1"),
                    BOB,
                    idempotency_key="owner-item-1",
                    context=AUDIT,
                )
                assert await global_only_revision(writer.relationships) == initial_global

                # Revoking or replacing a Scope grant advances 'authorization', invalidating pre-split caches.
                if mutation == "replace":
                    await writer.replace_binding(
                        ADMIN, ReplaceBinding(grant.binding_id, grant.version, BOB, "replace-a"), context=AUDIT
                    )
                else:
                    await writer.revoke_binding(
                        ADMIN,
                        grant.binding_id,
                        expected_version=grant.version,
                        idempotency_key="revoke-a",
                        context=AUDIT,
                    )
                assert await global_only_revision(writer.relationships) != initial_global
                assert not (await legacy_prefetched()).allowed

    asyncio.run(scenario())
