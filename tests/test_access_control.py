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

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import event

from powercontext.builtin.authz import (
    ROLE_CARDINALITIES,
    AccessAction,
    AccessAuditContext,
    AccessAuditEvent,
    AccessBinding,
    AccessBindingState,
    AccessConflictError,
    AccessControlService,
    AccessDeniedError,
    AccessInvalidRequestError,
    AccessProviderCapabilities,
    AccessResourceType,
    AccessRole,
    AccessRoleCardinality,
    AccessUnavailableError,
    BindingSearchRequest,
    BuiltinAuthorizationProvider,
    CandidateOwnerAttestation,
    CreateBinding,
    GroupRef,
    HandoffReceiptIdentity,
    MemoryEntrySelector,
    PrincipalRef,
    ReplaceBinding,
    ResourceRef,
)
from powercontext.builtin.authz.composition import open_builtin_access_control, open_casbin_access_control
from powercontext.builtin.authz.repository import (
    ACCESS_TABLES,
    RelationalAccessRepository,
)
from powercontext.builtin.authz.worker import WorkerSecurity
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile

ADMIN = PrincipalRef(type="service", id="admin", description="deployment administrator")
ALICE = PrincipalRef(type="user", id="alice", description="artifact owner")
BOB = PrincipalRef(type="user", id="bob")
TEAM = GroupRef(type="group", id="team-platform", description="Platform team")
AUDIT = AccessAuditContext(transport="http", operation="test", request_id="req-1")


@pytest.mark.parametrize("deferred", [False, True])
def test_batch_decision_audit_commits_once_in_order(tmp_path: Path, deferred: bool) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'access.db'}")
        checks = tuple(
            check
            for index in range(20)
            for check in (
                (AccessAction.SERVER_ADMIN, ResourceRef.server()),
                (AccessAction.ACCESS_SELF, ResourceRef.server()),
                (AccessAction.SCOPE_READ, ResourceRef.scope(f"restricted-{index}")),
            )
        )
        audit = replace(AUDIT, actor=BOB)
        before, after = (replace(audit, operation=operation) for operation in ("before", "after"))
        start = datetime(2030, 1, 1, tzinfo=UTC)
        audit_times = (start + timedelta(microseconds=index) for index in range(42))
        audit_writes: list[int] = []
        audit_commits: list[None] = []
        async with SQLiteProfile.open(config, tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
                clock=lambda: next(audit_times),
            )
            engine = profile.database.engine.sync_engine

            @event.listens_for(engine, "after_cursor_execute")
            def watch_audit_inserts(connection, _cursor, statement, parameters, _context, executemany):
                if statement.startswith("INSERT INTO pc_access_audit "):
                    connection.info["inserted_audit"] = True
                    audit_writes.append(len(parameters) if executemany else 1)

            @event.listens_for(engine, "commit")
            def watch_audit_commits(connection):
                if connection.info.pop("inserted_audit", False):
                    audit_commits.append(None)

            expected = []
            server_admin_check = (AccessAction.SERVER_ADMIN, ResourceRef.server())
            async with service.defer_decision_audit() if deferred else nullcontext():
                if deferred:
                    first = await service.check(ADMIN, *server_admin_check, context=before)
                    expected.append((*server_admin_check, first, before))
                async with service.defer_decision_audit() if deferred else nullcontext():
                    decisions = await service.check_batch(ADMIN, checks, context=audit)
                assert [decision.allowed for decision in decisions] == [True, True, False] * 20
                expected.extend(
                    (action, resource, decision, audit)
                    for (action, resource), decision in zip(checks, decisions, strict=True)
                    if action is not AccessAction.ACCESS_SELF
                )
                if deferred:
                    last = await service.check(ADMIN, *server_admin_check, context=after)
                    expected.append((*server_admin_check, last, after))
                    assert audit_writes == audit_commits == []

            assert audit_writes == [len(expected)]
            assert len(audit_commits) == 1

        async with SQLiteProfile.open(config, tables=ACCESS_TABLES) as profile:
            events = await RelationalAccessRepository(profile.database).list_audit(resource=ResourceRef.server())

        assert len({item.event_id for item in events}) == len(expected)
        for cursor, (item, (action, resource, decision, context)) in enumerate(zip(events, expected, strict=True), 1):
            assert UUID(item.event_id).version == 4
            assert item == AccessAuditEvent(
                cursor=cursor,
                event_id=item.event_id,
                occurred_at=start + timedelta(microseconds=cursor - 1),
                request_id=context.request_id,
                transport=context.transport,
                operation=context.operation,
                principal=ADMIN,
                actor=BOB,
                action=action,
                resource=resource,
                allowed=decision.allowed,
                reason_code=decision.reason_code,
                policy_revision=decision.policy_revision,
                matched_subject=decision.matched_subject,
                binding_id=decision.matched_binding_id,
            )

    asyncio.run(scenario())


def test_batch_decision_audit_rolls_back_if_a_later_insert_fails(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'access.db'}")
        async with SQLiteProfile.open(config, tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            async with profile.database.transaction() as connection:
                await connection.exec_driver_sql("""
                    CREATE TRIGGER reject_audit BEFORE INSERT ON pc_access_audit
                    WHEN NEW.scope_id = 'reject-audit'
                    BEGIN SELECT RAISE(ABORT, 'test audit write rejected'); END
                    """)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository), relationships=repository, audit=repository
            )
            checks = (
                (AccessAction.SERVER_ADMIN, ResourceRef.server()),
                (AccessAction.SCOPE_READ, ResourceRef.scope("reject-audit")),
            )
            with pytest.raises(AccessUnavailableError) as failure:
                await service.check_batch(ADMIN, checks, context=AUDIT)
            assert "test audit write rejected" in str(failure.value.__cause__)

        async with SQLiteProfile.open(config, tables=ACCESS_TABLES) as profile:
            assert await RelationalAccessRepository(profile.database).list_audit(resource=ResourceRef.server()) == ()

    asyncio.run(scenario())


def test_receipt_commit_proof_is_separate_from_identity_reservation() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            identity = HandoffReceiptIdentity("scope-a", "receipt-a", ALICE, True)

            assert await repository.get_committed_receipt_identity("scope-a", "receipt-a") is None
            assert await repository.record_receipt_identity(identity) == identity
            assert await repository.get_receipt_identity("scope-a", "receipt-a") == identity
            assert await repository.get_committed_receipt_identity("scope-a", "receipt-a") is None
            assert await repository.commit_receipt_identity(identity) == identity
            assert await repository.commit_receipt_identity(identity) == identity
            assert await repository.get_committed_receipt_identity("scope-a", "receipt-a") == identity

    asyncio.run(scenario())


def test_logical_artifact_share_is_read_only_across_all_versions() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            owner = await service.establish_artifact_owner(skill, ALICE, idempotency_key="owner-skill-a", context=AUDIT)
            assert owner.owner == ALICE

            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=skill,
                    role=AccessRole.ARTIFACT_VIEWER,
                    idempotency_key="share-skill-a-with-bob",
                ),
                context=AUDIT,
            )

            assert (await service.require(BOB, AccessAction.ARTIFACT_READ, skill, context=AUDIT)).allowed
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.ARTIFACT_WRITE, skill, context=AUDIT)
            assert (await service.require(ALICE, AccessAction.ARTIFACT_WRITE, skill, context=AUDIT)).allowed
            assert (await service.require(ALICE, AccessAction.ARTIFACT_SHARE, skill, context=AUDIT)).allowed
            assert "revision" not in skill.key

    asyncio.run(scenario())


def test_memory_share_targets_one_logical_entry_without_entry_version() -> None:
    entry = ResourceRef.artifact(
        "scope-a",
        family="memory",
        artifact_id="memory",
        selector=MemoryEntrySelector(entry_id="entry-a"),
    )
    assert entry.selector == MemoryEntrySelector(entry_id="entry-a")
    assert "entry_version_id" not in entry.key


def test_administration_roles_do_not_become_content_writers() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            handoff = ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff")
            await service.establish_artifact_owner(handoff, ALICE, idempotency_key="owner-handoff-a", context=AUDIT)
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=ResourceRef.scope("scope-a"),
                    role=AccessRole.SCOPE_ADMIN,
                    idempotency_key="scope-admin-bob",
                ),
                context=AUDIT,
            )

            assert (await service.require(BOB, AccessAction.ARTIFACT_SHARE, handoff, context=AUDIT)).allowed
            for action in (AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE):
                with pytest.raises(AccessDeniedError):
                    await service.require(BOB, action, handoff, context=AUDIT)

    asyncio.run(scenario())


def test_group_binding_is_inherited_from_trusted_authentication_context() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            provider = BuiltinAuthorizationProvider(repository)
            service = AccessControlService(
                provider,
                relationships=repository,
                audit=repository,
                provider_capabilities=AccessProviderCapabilities(
                    safe_resource_filtering=True,
                    multi_requirement_check=True,
                    relationship_management=True,
                    group_subjects=True,
                ),
            )
            handoff = ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff")
            await service.establish_artifact_owner(handoff, ALICE, idempotency_key="owner-handoff-group", context=AUDIT)
            binding = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=TEAM,
                    resource=handoff,
                    role=AccessRole.HANDOFF_VIEWER,
                    idempotency_key="share-handoff-with-team",
                ),
                context=AUDIT,
            )
            grouped = AccessAuditContext(
                transport="http",
                operation="test",
                request_id="req-group",
                subject_groups=(TEAM,),
            )
            decision = await service.require(BOB, AccessAction.ARTIFACT_READ, handoff, context=grouped)
            assert decision.matched_subject == TEAM
            assert decision.matched_binding_id == binding.binding_id

            with pytest.raises(AccessInvalidRequestError, match="subject"):
                await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=TEAM,
                        resource=handoff,
                        role=AccessRole.HANDOFF_RECEIVER,
                        idempotency_key="invalid-group-receiver",
                    ),
                    context=AUDIT,
                )

    asyncio.run(scenario())


def test_singleton_binding_replacement_is_atomic() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            handoff = ResourceRef.artifact("scope-a", family="handoff", artifact_id="handoff")
            await service.establish_artifact_owner(
                handoff, ALICE, idempotency_key="owner-handoff-receiver", context=AUDIT
            )
            first = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=handoff,
                    role=AccessRole.HANDOFF_RECEIVER,
                    idempotency_key="receiver-bob",
                ),
                context=AUDIT,
            )
            with pytest.raises(AccessConflictError, match="maximum active Bindings"):
                await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=ALICE,
                        resource=handoff,
                        role=AccessRole.HANDOFF_RECEIVER,
                        idempotency_key="receiver-alice-conflict",
                    ),
                    context=AUDIT,
                )

            request = ReplaceBinding(
                binding_id=first.binding_id,
                expected_version=1,
                subject=ALICE,
                idempotency_key="reassign-to-alice",
            )
            changed = await service.replace_binding(ADMIN, request, context=AUDIT)
            replayed = await service.replace_binding(ADMIN, request, context=AUDIT)
            assert changed.previous.state is AccessBindingState.REVOKED
            assert changed.current.subject == ALICE
            assert changed.current.resource == handoff
            assert changed.current.role is AccessRole.HANDOFF_RECEIVER
            assert replayed == changed
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.HANDOFF_ACKNOWLEDGE, handoff, context=AUDIT)
            assert (await service.require(ALICE, AccessAction.HANDOFF_ACKNOWLEDGE, handoff, context=AUDIT)).allowed

            await service.revoke_binding(
                ADMIN,
                changed.current.binding_id,
                expected_version=1,
                idempotency_key="revoke-alice-receiver",
                context=AUDIT,
            )
            replacement = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=handoff,
                    role=AccessRole.HANDOFF_RECEIVER,
                    idempotency_key="receiver-bob-again",
                ),
                context=AUDIT,
            )
            assert replacement.subject == BOB

    asyncio.run(scenario())


def test_access_role_cardinalities_are_explicit() -> None:
    assert ROLE_CARDINALITIES[AccessRole.HANDOFF_RECEIVER] is AccessRoleCardinality.ONE_PER_RESOURCE
    assert ROLE_CARDINALITIES[AccessRole.ARTIFACT_OWNER] is AccessRoleCardinality.ONE_PER_RESOURCE
    assert ROLE_CARDINALITIES[AccessRole.ARTIFACT_VIEWER] is AccessRoleCardinality.MANY_PER_RESOURCE


def test_many_binding_can_be_replaced_without_domain_specific_behavior() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            await service.establish_artifact_owner(skill, ALICE, idempotency_key="owner-replaced-skill", context=AUDIT)
            original = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=skill,
                    role=AccessRole.ARTIFACT_VIEWER,
                    idempotency_key="viewer-bob",
                ),
                context=AUDIT,
            )

            changed = await service.replace_binding(
                ADMIN,
                ReplaceBinding(
                    binding_id=original.binding_id,
                    expected_version=1,
                    subject=ALICE,
                    idempotency_key="replace-viewer-with-alice",
                ),
                context=AUDIT,
            )

            assert changed.previous.state is AccessBindingState.REVOKED
            assert changed.current.subject == ALICE
            assert changed.current.resource == skill
            assert changed.current.role is AccessRole.ARTIFACT_VIEWER

    asyncio.run(scenario())


def test_resource_cursor_is_bound_to_policy_revision() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            resources = tuple(
                ResourceRef.artifact("scope-a", family="skill", artifact_id=f"skill-{index}") for index in range(3)
            )
            for index, resource in enumerate(resources):
                await service.establish_artifact_owner(resource, ALICE, idempotency_key=f"owner-{index}", context=AUDIT)
                await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=BOB,
                        resource=resource,
                        role=AccessRole.ARTIFACT_VIEWER,
                        idempotency_key=f"share-{index}",
                    ),
                    context=AUDIT,
                )

            first = await service.list_resources(
                BOB,
                action=AccessAction.ARTIFACT_READ,
                resource_type=AccessResourceType.ARTIFACT,
                family="skill",
                limit=2,
                context=AUDIT,
            )
            assert len(first.items) == 2
            assert first.total == 3
            assert first.next_cursor is not None

            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=ALICE,
                    resource=ResourceRef.server(),
                    role=AccessRole.SERVER_OBSERVER,
                    idempotency_key="advance-policy-revision",
                ),
                context=AUDIT,
            )
            with pytest.raises(AccessConflictError, match="older policy revision"):
                await service.list_resources(
                    BOB,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    family="skill",
                    cursor=first.next_cursor,
                    limit=2,
                    context=AUDIT,
                )

    asyncio.run(scenario())


def test_worker_rechecks_current_scope_grants_and_audits_the_publication_revision() -> None:
    async def scenario() -> None:
        now = datetime(2030, 1, 1, tzinfo=UTC)
        scope = ResourceRef.scope("scope-a")
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository, clock=lambda: now),
                relationships=repository,
                audit=repository,
                clock=lambda: now,
            )
            worker = WorkerSecurity(service, BOB)
            grant = CreateBinding(
                subject=BOB,
                resource=scope,
                role=AccessRole.SCOPE_CONTRIBUTOR,
                idempotency_key="initial-grant",
            )
            original = await service.create_binding(ADMIN, grant, context=AUDIT)
            async with profile.database.transaction() as connection:
                await worker.authorize_transaction(connection, "scope-a")
                owner = await service.with_connection(connection).establish_artifact_owner(
                    ResourceRef.artifact("scope-a", family="skill", artifact_id="artifact-a"),
                    BOB,
                    idempotency_key="owner-a",
                    context=AUDIT,
                )
                await worker.authorize_transaction(connection, "scope-a")
                with pytest.raises(AccessDeniedError):
                    await worker.authorize_transaction(connection, "scope-b")
            assert owner.policy_revision != original.policy_revision
            checks = await repository.list_audit(resource=scope, action=AccessAction.SCOPE_CONTRIBUTE)
            assert [(entry.binding_id, entry.policy_revision) for entry in checks] == [
                (original.binding_id, original.policy_revision),
                (original.binding_id, owner.policy_revision),
            ]

            expiry = now + timedelta(minutes=1)
            alternative = await service.create_binding(
                ADMIN, replace(grant, idempotency_key="alternate-grant", expires_at=expiry), context=AUDIT
            )
            revoked = await service.revoke_binding(
                ADMIN, original.binding_id, expected_version=1, idempotency_key="revoke-original", context=AUDIT
            )
            async with profile.database.transaction() as connection:
                await worker.authorize_transaction(connection, "scope-a")
                now = expiry
                with pytest.raises(AccessDeniedError):
                    await worker.authorize_transaction(connection, "scope-a")
            checks = await repository.list_audit(resource=scope, action=AccessAction.SCOPE_CONTRIBUTE)
            assert checks[-2].binding_id == alternative.binding_id
            assert checks[-2].policy_revision == revoked.policy_revision
            assert not checks[-1].allowed

    asyncio.run(scenario())


def test_independent_artifact_owners_share_a_write_without_losing_identity_or_audit() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            resources = tuple(
                ResourceRef.artifact("scope-a", family="skill", artifact_id=f"batch-{index}") for index in range(3)
            )
            requests = tuple((resource, f"batch-owner-{index}") for index, resource in enumerate(resources))
            first = await service.establish_artifact_owners(requests, ALICE, context=AUDIT)
            assert tuple(relation.resource for relation in first) == resources
            assert len({relation.policy_revision for relation in first}) == len(first)
            for resource in resources:
                await service.require(ALICE, AccessAction.ARTIFACT_READ, resource, context=AUDIT)
            audits = await service.audit.list_audit(resource=ResourceRef.scope("scope-a"))
            assert {event.resource for event in audits if event.reason_code == "artifact-owner-established"} == set(
                resources
            )
            assert await service.establish_artifact_owners(requests, ALICE, context=AUDIT) == first
            with pytest.raises(AccessConflictError):
                await service.establish_artifact_owners(
                    ((resources[0], "batch-owner-0"), (resources[1], "different-key")), ALICE, context=AUDIT
                )

    asyncio.run(scenario())


def test_resource_cursor_is_bound_to_trusted_group_membership() -> None:
    async def scenario() -> None:
        async with SQLiteProfile.open(SQLiteConfig(), tables=ACCESS_TABLES) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository),
                relationships=repository,
                audit=repository,
                provider_capabilities=AccessProviderCapabilities(
                    safe_resource_filtering=True,
                    multi_requirement_check=True,
                    relationship_management=True,
                    group_subjects=True,
                ),
            )
            for index in range(2):
                resource = ResourceRef.artifact("scope-a", family="skill", artifact_id=f"team-skill-{index}")
                await service.establish_artifact_owner(
                    resource,
                    ALICE,
                    idempotency_key=f"team-owner-{index}",
                    context=AUDIT,
                )
                await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=TEAM,
                        resource=resource,
                        role=AccessRole.ARTIFACT_VIEWER,
                        idempotency_key=f"team-share-{index}",
                    ),
                    context=AUDIT,
                )

            grouped = AccessAuditContext(transport="http", operation="test", subject_groups=(TEAM,))
            first = await service.list_resources(
                BOB,
                action=AccessAction.ARTIFACT_READ,
                resource_type=AccessResourceType.ARTIFACT,
                family="skill",
                limit=1,
                context=grouped,
            )
            assert first.next_cursor is not None

            with pytest.raises(AccessConflictError, match="older policy revision"):
                await service.list_resources(
                    BOB,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    family="skill",
                    cursor=first.next_cursor,
                    limit=1,
                    context=AUDIT,
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["builtin", "casbin"])
def test_missing_owner_preserves_explicit_grants_and_owner_is_immutable(backend: str) -> None:
    async def scenario() -> None:
        opener = open_builtin_access_control if backend == "builtin" else open_casbin_access_control
        async with opener(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            scope = ResourceRef.scope("scope-a")
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            neighbor = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-b")
            await service.require(ADMIN, AccessAction.ARTIFACT_SHARE, skill, context=AUDIT)
            for principal, action in (
                (ADMIN, AccessAction.ARTIFACT_READ),
                (ALICE, AccessAction.ARTIFACT_READ),
                (ALICE, AccessAction.ARTIFACT_WRITE),
                (ALICE, AccessAction.ARTIFACT_SHARE),
            ):
                with pytest.raises(AccessDeniedError):
                    await service.require(principal, action, skill, context=AUDIT)
            scope_grant = await service.create_binding(
                ADMIN,
                CreateBinding(subject=BOB, resource=scope, role=AccessRole.SCOPE_VIEWER, idempotency_key="scope-read"),
                context=AUDIT,
            )
            direct_grant = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB, resource=skill, role=AccessRole.ARTIFACT_VIEWER, idempotency_key="artifact-read"
                ),
                context=AUDIT,
            )
            await service.require(BOB, AccessAction.ARTIFACT_READ, skill, context=AUDIT)
            await service.require(BOB, AccessAction.ARTIFACT_READ, neighbor, context=AUDIT)
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.ARTIFACT_WRITE, skill, context=AUDIT)
            await service.revoke_binding(
                ADMIN, scope_grant.binding_id, expected_version=1, idempotency_key="revoke-scope", context=AUDIT
            )
            await service.require(BOB, AccessAction.ARTIFACT_READ, skill, context=AUDIT)
            for action, resource in ((AccessAction.SCOPE_READ, scope), (AccessAction.ARTIFACT_READ, neighbor)):
                with pytest.raises(AccessDeniedError):
                    await service.require(BOB, action, resource, context=AUDIT)
            await service.revoke_binding(
                ADMIN, direct_grant.binding_id, expected_version=1, idempotency_key="revoke-artifact", context=AUDIT
            )
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.ARTIFACT_READ, skill, context=AUDIT)
            await service.establish_artifact_owner(skill, ALICE, idempotency_key="owner-a", context=AUDIT)
            for action in (AccessAction.ARTIFACT_READ, AccessAction.ARTIFACT_WRITE, AccessAction.ARTIFACT_SHARE):
                await service.require(ALICE, action, skill, context=AUDIT)
            repeated = await service.establish_artifact_owner(skill, ALICE, idempotency_key="owner-a", context=AUDIT)
            assert repeated.owner == ALICE
            with pytest.raises(AccessConflictError, match="different owner"):
                await service.establish_artifact_owner(skill, BOB, idempotency_key="owner-b", context=AUDIT)

    asyncio.run(scenario())


def test_candidate_owner_is_locked_to_proposer_and_target() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            first = await service.attest_candidate_owner(
                scope_id="scope-a",
                candidate_id="candidate-a",
                family="experience",
                proposed_owner=ALICE,
                target=None,
                idempotency_key="candidate-owner-a",
            )
            repeated = await service.attest_candidate_owner(
                scope_id="scope-a",
                candidate_id="candidate-a",
                family="experience",
                proposed_owner=ALICE,
                target=None,
                idempotency_key="candidate-owner-a",
            )
            assert repeated == first
            with pytest.raises(AccessConflictError, match="different proposed owner"):
                await service.attest_candidate_owner(
                    scope_id="scope-a",
                    candidate_id="candidate-a",
                    family="experience",
                    proposed_owner=BOB,
                    target=None,
                    idempotency_key="candidate-owner-b",
                )

    asyncio.run(scenario())


def test_candidate_owner_window_preserves_idempotency_and_conflicts() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            attestations = tuple(
                CandidateOwnerAttestation(
                    scope_id="scope-a",
                    candidate_id=f"candidate-{index}",
                    family="experience",
                    proposed_owner=ALICE,
                    target=None,
                    idempotency_key=f"candidate-window-{index}",
                )
                for index in range(3)
            )
            assert await service.attest_candidate_owners(attestations) == attestations
            assert await service.candidate_owners("scope-a", tuple(item.candidate_id for item in attestations)) == {
                item.candidate_id: item for item in attestations
            }
            assert await service.attest_candidate_owners(attestations) == attestations
            assert await service.attest_candidate_owners((attestations[0], attestations[0])) == (
                attestations[0],
                attestations[0],
            )
            with pytest.raises(AccessConflictError):
                await service.attest_candidate_owners((attestations[0], replace(attestations[1], proposed_owner=BOB)))

    asyncio.run(scenario())


async def _seed_server_admin(repository: RelationalAccessRepository) -> None:
    await repository.create_binding(
        AccessBinding(
            binding_id="seed-admin",
            subject=ADMIN,
            resource=ResourceRef.server(),
            role=AccessRole.SERVER_ADMIN,
            granted_by=ADMIN,
            reason="test bootstrap",
            created_at=datetime.now(UTC),
            expires_at=None,
            state=AccessBindingState.ACTIVE,
            version=1,
            policy_revision="pending",
            idempotency_key="seed-admin",
        )
    )


@pytest.mark.parametrize("offset_hours", [-7, 8])
def test_expired_receiver_can_be_reclaimed_once_without_losing_history(offset_hours: int, tmp_path: Path) -> None:
    async def scenario() -> None:
        now = datetime(2030, 1, 1, tzinfo=UTC)
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'access.db'}"), tables=ACCESS_TABLES
        ) as profile:
            repository = RelationalAccessRepository(profile.database)
            await _seed_server_admin(repository)
            service = AccessControlService(
                BuiltinAuthorizationProvider(repository, clock=lambda: now),
                relationships=repository,
                audit=repository,
                clock=lambda: now,
            )
            handoff = ResourceRef.artifact("scope-expiry", family="handoff", artifact_id="handoff")
            await service.establish_artifact_owner(handoff, ADMIN, idempotency_key="owner-expiry", context=AUDIT)
            first = await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=BOB,
                    resource=handoff,
                    role=AccessRole.HANDOFF_RECEIVER,
                    idempotency_key="expiring-receiver",
                    expires_at=(now + timedelta(seconds=30)).astimezone(timezone(timedelta(hours=offset_hours))),
                ),
                context=AUDIT,
            )
            carol = PrincipalRef(type="user", id="carol")

            async def claim(subject: PrincipalRef) -> AccessBinding:
                return await service.create_binding(
                    ADMIN,
                    CreateBinding(
                        subject=subject,
                        resource=handoff,
                        role=AccessRole.HANDOFF_RECEIVER,
                        idempotency_key=f"claim-{subject.id}",
                    ),
                    context=AUDIT,
                )

            with pytest.raises(AccessConflictError):
                await claim(ALICE)
            now += timedelta(seconds=30)
            results = await asyncio.gather(claim(ALICE), claim(carol), return_exceptions=True)
            winners = [value for value in results if isinstance(value, AccessBinding)]
            assert len(winners) == 1, [
                (type(value).__name__, repr(value.__cause__)) if isinstance(value, Exception) else value
                for value in results
            ]
            assert sum(isinstance(value, AccessConflictError) for value in results) == 1
            winner = winners[0]
            assert await repository.get_binding(first.binding_id) == first
            assert await repository.create_binding(first) == first
            with pytest.raises(AccessConflictError):
                await service.replace_binding(
                    ADMIN,
                    ReplaceBinding(
                        binding_id=first.binding_id,
                        expected_version=first.version,
                        subject=BOB,
                        idempotency_key="replace-reclaimed-receiver",
                    ),
                    context=AUDIT,
                )
            await service.revoke_binding(
                ADMIN,
                first.binding_id,
                expected_version=first.version,
                idempotency_key="revoke-expired-receiver",
                context=AUDIT,
            )
            assert isinstance(winner.subject, PrincipalRef)
            assert (
                await service.require(winner.subject, AccessAction.HANDOFF_ACKNOWLEDGE, handoff, context=AUDIT)
            ).allowed
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.HANDOFF_ACKNOWLEDGE, handoff, context=AUDIT)
            with pytest.raises(AccessConflictError):
                await claim(BOB)

    asyncio.run(scenario())


def test_candidate_attestation_does_not_grant_or_overwrite_artifact_ownership() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            target = ResourceRef.artifact("scope-a", family="skill", artifact_id="same-id")
            attestation = await service.attest_candidate_owner(
                scope_id="scope-a",
                candidate_id="same-id",
                family="skill",
                proposed_owner=BOB,
                target=target,
                idempotency_key="candidate-same-id",
            )
            assert await service.artifact_owner(target) is None
            assert (
                await service.list_resources(
                    BOB,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    context=AUDIT,
                )
            ).items == ()
            with pytest.raises(AccessDeniedError):
                await service.require(BOB, AccessAction.ARTIFACT_WRITE, target, context=AUDIT)
            await service.establish_artifact_owner(target, ALICE, idempotency_key="formal-same-id", context=AUDIT)
            assert await service.candidate_owner("scope-a", "same-id") == attestation
            owner = await service.artifact_owner(target)
            assert owner is not None and owner.owner == ALICE
            assert (
                await service.list_resources(
                    BOB,
                    action=AccessAction.ARTIFACT_READ,
                    resource_type=AccessResourceType.ARTIFACT,
                    context=AUDIT,
                )
            ).items == ()
            with pytest.raises(AccessConflictError):
                await service.attest_candidate_owner(
                    scope_id="scope-a",
                    candidate_id="same-id",
                    family="experience",
                    proposed_owner=BOB,
                    target=None,
                    idempotency_key="change-candidate-family",
                )
            await service.attest_candidate_owner(
                scope_id="scope-b",
                candidate_id="same-id",
                family="skill",
                proposed_owner=ALICE,
                target=None,
                idempotency_key="candidate-other-scope",
            )
            assert await service.candidate_owner("scope-a", "same-id") == attestation

    asyncio.run(scenario())


def test_legacy_topic_memory_owners_are_removed_without_touching_other_relations() -> None:
    async def scenario() -> None:
        async with open_builtin_access_control(SQLiteConfig(), bootstrap_administrators=(ADMIN,)) as service:
            # The pre-#1794 Worker wrote an Artifact owner for the Scope-owned
            # Topic Memory family; the owner-derived resource filter reads it back.
            legacy = ResourceRef.artifact("scope-a", family="topic-memory", artifact_id="legacy-topic")
            skill = ResourceRef.artifact("scope-a", family="skill", artifact_id="skill-a")
            await service.establish_artifact_owner(legacy, ALICE, idempotency_key="legacy-topic", context=AUDIT)
            await service.establish_artifact_owner(skill, ALICE, idempotency_key="skill-owner", context=AUDIT)
            await service.attest_candidate_owner(
                scope_id="scope-a",
                candidate_id="candidate-a",
                family="experience",
                proposed_owner=ALICE,
                target=None,
                idempotency_key="candidate-owner-a",
            )

            relationships = service.relationships
            assert isinstance(relationships, RelationalAccessRepository)
            before = await relationships.policy_revision()
            assert await relationships.delete_legacy_topic_memory_owners() == 1
            # Ownership feeds the decision snapshot, so the deletion must move
            # the revision that labels it.
            assert await relationships.policy_revision() != before
            assert await service.artifact_owner(legacy) is None
            assert await service.artifact_owner(skill) is not None
            assert await service.candidate_owner("scope-a", "candidate-a") is not None

            clean = await relationships.policy_revision()
            # A repeated run is a no-op: no deletion, and no revision churn.
            assert await relationships.delete_legacy_topic_memory_owners() == 0
            assert await relationships.policy_revision() == clean

    asyncio.run(scenario())


def test_access_relationship_queries_use_composite_indexes_without_table_scans(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'indexed-access.db'}")
        async with open_builtin_access_control(config, bootstrap_administrators=(ADMIN,)) as service:
            await service.create_binding(
                ADMIN,
                CreateBinding(
                    subject=ALICE,
                    resource=ResourceRef.scope("scope-indexed"),
                    role=AccessRole.SCOPE_CONTRIBUTOR,
                    idempotency_key="grant-alice-indexed",
                ),
                context=AUDIT,
            )
            page = await service.list_bindings(
                ADMIN,
                BindingSearchRequest(management_resource=ResourceRef.scope("scope-indexed"), limit=10),
                context=AUDIT,
            )
            assert len(page.items) == 1

            captured_relationship_sql: list[tuple[str, tuple[object, ...] | dict[str, object]]] = []
            repository = service.relationships
            assert isinstance(repository, RelationalAccessRepository)
            engine = repository._database.engine.sync_engine

            @event.listens_for(engine, "after_cursor_execute")
            def record_selects(_conn, _cursor, statement, parameters, _context, _executemany):
                if "FROM pc_access_relationships" in statement and statement.lstrip().startswith("SELECT"):
                    captured_relationship_sql.append((statement, parameters))

            decision = await service.check(
                ALICE, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope("scope-indexed"), context=AUDIT
            )
            assert decision.allowed
            resources = await service.list_resources(
                ALICE, action=AccessAction.SCOPE_READ, resource_type=AccessResourceType.SCOPE, context=AUDIT
            )
            assert resources.total == 1
            paged = await service.list_bindings(
                ADMIN,
                BindingSearchRequest(management_resource=ResourceRef.scope("scope-indexed"), limit=10),
                context=AUDIT,
            )
            assert len(paged.items) == 1
            assert len(captured_relationship_sql) >= 3

            async with repository._database.connection() as connection:
                plans = []
                for statement, parameters in captured_relationship_sql:
                    rows = (await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)).all()
                    details = " | ".join(str(row[-1]) for row in rows)
                    assert "SCAN pc_access_relationships" not in details, details
                    plans.append(details)
                joined = "\n".join(plans)
                assert "ix_pc_access_relationships_subject_resource" in joined
                assert "ix_pc_access_relationships_scope_binding" in joined

    asyncio.run(scenario())
