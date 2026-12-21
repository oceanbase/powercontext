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


"""Organization eligibility for Access point decisions and binding mutations."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, false, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.errors import AccessConflictError, AccessDeniedError
from powercontext.builtin.authz.models import (
    AccessAction,
    AccessBindingState,
    AccessResourceType,
    AccessRole,
    AccessSubjectRef,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.repository import ACCESS_BINDINGS_TABLE
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.scope_ownership import (
    MANAGED_SCOPE_BATCH_SIZE,
    MEMBERS,
    ORGANIZATIONS,
    PROJECTS,
    SCOPE_OWNERS,
    TEAMS,
    lock_scope_ownership,
    managed_scope_query,
)


async def require_scope_administrators(
    connection: AsyncConnection, *, scope_id: str | None = None, departing_member: str | None = None
) -> None:
    """Check the affected team/project Scopes under the organization writer lock."""
    owner, grant, member = SCOPE_OWNERS.c, ACCESS_BINDINGS_TABLE.c, MEMBERS.c
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    base_admin_grants = (
        select(grant.scope_id)
        .join(MEMBERS, member.account_id == grant.subject_id)
        .where(
            grant.scope_id == owner.scope_id,
            grant.resource_type == AccessResourceType.SCOPE.value,
            grant.role == AccessRole.SCOPE_ADMIN.value,
            grant.subject_type == "user",
            grant.state == AccessBindingState.ACTIVE.value,
            member.org_id == owner.org_id,
            member.state == "active",
            member.kind == "admin",
        )
        .correlate(SCOPE_OWNERS)
    )
    current_grants = base_admin_grants.where(or_(grant.expires_at.is_(None), grant.expires_at > now))
    # Require a non-expiring successor so a temporary grant cannot strand a team/project Scope.
    permanent_grants = base_admin_grants.where(grant.expires_at.is_(None))
    affected = select(owner.scope_id).where(owner.owner_kind.in_(("team", "project")))
    if departing_member is not None:
        affected = affected.where(current_grants.where(member.member_id == departing_member).exists())
        permanent_grants = permanent_grants.where(member.member_id != departing_member)
    else:
        affected = affected.where(owner.scope_id == scope_id)
    if await connection.scalar(affected.where(~permanent_grants.exists()).limit(1)) is not None:
        raise AccessConflictError("scope_admin_handoff_required")


class RelationalScopeEligibility:
    def __init__(
        self, database: AsyncDatabase, *, deployment_id: str | None = None, connection: AsyncConnection | None = None
    ) -> None:
        self.database = database
        self._deployment_id = deployment_id
        self._connection = connection
        self.background_principal_id: str | None = None

    def with_connection(self, connection: AsyncConnection) -> RelationalScopeEligibility:
        policy = copy(self)
        policy._connection = connection
        return policy

    @property
    def is_bound(self) -> bool:
        return self._connection is not None

    @classmethod
    async def open(
        cls, database: AsyncDatabase, *, deployment_id: str | None = None
    ) -> RelationalScopeEligibility | None:
        async with database.transaction() as connection:
            installed = await connection.run_sync(lambda sync: inspect(sync).has_table(ORGANIZATIONS.name))
        return cls(database, deployment_id=deployment_id) if installed else None

    async def manages(self, scope_id: str | None) -> bool:
        return scope_id is not None and bool(await self.managed_scope_ids((scope_id,)))

    async def managed_scope_ids(self, scope_ids: Sequence[str]) -> Sequence[str]:
        if not scope_ids:
            return ()
        unique_ids = tuple(dict.fromkeys(scope_ids))
        async with self.database.connection(self._connection) as connection:
            if len(unique_ids) <= MANAGED_SCOPE_BATCH_SIZE:
                return (await connection.scalars(managed_scope_query(unique_ids))).all()
            managed: list[str] = []
            for offset in range(0, len(unique_ids), MANAGED_SCOPE_BATCH_SIZE):
                batch = unique_ids[offset : offset + MANAGED_SCOPE_BATCH_SIZE]
                managed.extend((await connection.scalars(managed_scope_query(batch))).all())
            return managed

    @asynccontextmanager
    async def mutation(self) -> AsyncIterator[AsyncConnection]:
        async with self.database.connection(self._connection) as connection:
            await lock_scope_ownership(connection)
            yield connection

    async def membership(
        self,
        subject: AccessSubjectRef,
        scope_ids: Sequence[str],
    ) -> dict[str, Any]:
        if not scope_ids:
            return {}
        unique_ids = tuple(dict.fromkeys(scope_ids))
        owner = SCOPE_OWNERS.c
        org = ORGANIZATIONS.c
        member = MEMBERS.c
        grant = ACCESS_BINDINGS_TABLE.c
        organization_join = owner.org_id == org.org_id
        if self._deployment_id is not None:
            organization_join = and_(organization_join, org.deployment_id == self._deployment_id)
        projects = PROJECTS.c
        teams = TEAMS.c
        project_owner = (
            select(1)
            .where(
                projects.org_id == owner.org_id,
                projects.project_id == owner.owner_id,
                projects.scope_id == owner.scope_id,
            )
            .exists()
        )
        team_owner = (
            select(1)
            .where(
                teams.org_id == owner.org_id,
                teams.team_id == owner.owner_id,
                teams.scope_id == owner.scope_id,
            )
            .exists()
        )
        now = datetime.now(UTC).isoformat(timespec="microseconds")
        result: dict[str, Any] = {}
        async with self.database.connection(self._connection) as connection:
            for offset in range(0, len(unique_ids), MANAGED_SCOPE_BATCH_SIZE):
                batch = unique_ids[offset : offset + MANAGED_SCOPE_BATCH_SIZE]
                managed = managed_scope_query(batch).subquery()
                # Collect direct grants once for this bounded eligibility batch.
                project_roles = (
                    select(grant.scope_id)
                    .where(
                        grant.scope_id.in_(batch),
                        grant.resource_type == AccessResourceType.SCOPE.value,
                        grant.subject_type == subject.type,
                        grant.subject_id == subject.id,
                        grant.state == AccessBindingState.ACTIVE.value,
                        or_(grant.expires_at.is_(None), grant.expires_at > now),
                    )
                    .distinct()
                    .subquery()
                )
                relations = (
                    managed
                    .outerjoin(SCOPE_OWNERS, owner.scope_id == managed.c.scope_id)
                    .outerjoin(ORGANIZATIONS, organization_join)
                    .outerjoin(
                        MEMBERS,
                        and_(member.org_id == owner.org_id, member.account_id == subject.id)
                        if subject.type == "user"
                        else false(),
                    )
                    .outerjoin(
                        project_roles,
                        and_(project_roles.c.scope_id == managed.c.scope_id, member.account_id.is_not(None)),
                    )
                )
                statement = select(
                    managed.c.scope_id,
                    owner.owner_kind,
                    owner.owner_id,
                    org.state.label("organization_state"),
                    member.member_id,
                    member.team_id,
                    member.personal_scope_id,
                    member.state.label("member_state"),
                    member.kind,
                    project_roles.c.scope_id.is_not(None).label("project_role"),
                    project_owner.label("project_owner"),
                    team_owner.label("team_owner"),
                    owner.scope_id.label("owned_scope_id"),
                ).select_from(relations)
                rows = (await connection.execute(statement)).mappings()
                for row in rows:
                    result[row["scope_id"]] = row
        return result

    async def check(
        self,
        subject: PrincipalRef,
        checks: Sequence[tuple[AccessAction, ResourceRef]],
        *,
        background: bool = False,
    ) -> tuple[bool, ...]:
        scope_ids = tuple({resource.scope_id for _, resource in checks if resource.scope_id is not None})
        memberships = await self.membership(subject, scope_ids)
        if background:
            return tuple(
                (assignment := memberships.get(resource.scope_id)) is None or _active_scope(assignment)
                for _, resource in checks
            )
        return tuple(
            _eligible(
                memberships.get(resource.scope_id),
                scope_management=action is AccessAction.SCOPE_ADMIN,
            )
            for action, resource in checks
        )

    async def validate_admin_coverage(self, scope_id: str) -> None:
        async with self.database.connection(self._connection) as connection:
            await require_scope_administrators(connection, scope_id=scope_id)

    async def allows_personal_background_service_management(
        self,
        actor: PrincipalRef,
        subject: AccessSubjectRef | None,
        resource: ResourceRef,
        *,
        role: AccessRole | None = None,
    ) -> bool:
        """Allow an organization admin or the personal Scope owner to manage only the background service grant."""
        if (
            resource.type is not AccessResourceType.SCOPE
            or resource.scope_id is None
            or subject is None
            or not self._is_background_service(subject)
            or (role is not None and role is not AccessRole.SCOPE_CONTRIBUTOR)
        ):
            return False
        manager = (await self.membership(actor, (resource.scope_id,))).get(resource.scope_id)
        if manager is None or manager["owner_kind"] != "personal" or not _active_scope(manager):
            return False
        return _active_admin(manager) or _eligible(manager)

    async def validate_grant(
        self,
        actor: PrincipalRef,
        recipient: AccessSubjectRef,
        resource: ResourceRef,
        *,
        role: AccessRole | None = None,
    ) -> None:
        """Validate a managed-Scope grant against organization membership and ownership."""
        if resource.scope_id is None:
            return
        scope_ids = (resource.scope_id,)
        assignment = (await self.membership(recipient, scope_ids)).get(resource.scope_id)
        if assignment is None:
            return
        manager = (await self.membership(actor, scope_ids)).get(resource.scope_id)
        if resource.type is not AccessResourceType.SCOPE:
            # Artifact-level shares (for example handoff.receiver) rely on Access delegation policy
            # rather than organization-admin Scope administration, while still enforcing membership.
            actor_allowed = _eligible(manager) or (assignment["owner_kind"] != "personal" and _active_admin(manager))
            if not actor_allowed or not _eligible(assignment):
                raise AccessDeniedError
            return
        if assignment["owner_kind"] == "personal":
            if (
                self._is_background_service(recipient)
                and role is AccessRole.SCOPE_CONTRIBUTOR
                and (_active_admin(manager) or _eligible(manager))
            ):
                return
            raise AccessDeniedError
        if not _active_admin(manager) or not _eligible(manager, scope_management=True):
            raise AccessDeniedError
        if self._is_background_service(recipient):
            return
        admin_handoff = role is AccessRole.SCOPE_ADMIN and assignment["kind"] == "admin"
        if _eligible(assignment, scope_management=admin_handoff, granting=True):
            return
        raise AccessDeniedError

    def _is_background_service(self, recipient: AccessSubjectRef) -> bool:
        return recipient.type == "service" and recipient.id == self.background_principal_id


def _eligible(assignment, *, scope_management: bool = False, granting: bool = False) -> bool:
    if assignment is None:
        return True
    if not _active_scope(assignment) or assignment["member_state"] != "active":
        return False
    kind = assignment["owner_kind"]
    if kind == "personal":
        return (
            assignment["member_id"] == assignment["owner_id"]
            and assignment["personal_scope_id"] == assignment["scope_id"]
        )
    if scope_management:
        return assignment["kind"] == "admin"
    if kind == "team":
        return assignment["team_id"] == assignment["owner_id"]
    return granting or assignment["project_role"]


def _active_scope(assignment) -> bool:
    if assignment["organization_state"] != "active" or assignment["owned_scope_id"] is None:
        return False
    return {
        "personal": True,  # A removed member's durable ownership record still bounds accepted work.
        "team": assignment["team_owner"],
        "project": assignment["project_owner"],
    }.get(assignment["owner_kind"], False)


def _active_admin(assignment) -> bool:
    return (
        assignment is not None
        and assignment["member_state"] == "active"
        and assignment["kind"] == "admin"
        and _active_scope(assignment)
    )
