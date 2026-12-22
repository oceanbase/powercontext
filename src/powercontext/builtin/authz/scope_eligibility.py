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

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import and_, case, false, func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import (
    ROLE_RESOURCE_TYPES,
    AccessAction,
    AccessBindingState,
    AccessResourceType,
    AccessRole,
    AccessSubjectRef,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.repository import ACCESS_BINDINGS_TABLE
from powercontext.builtin.authz.service import BindingSearchRequest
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

_SCOPE_ROLES = tuple(role for role, kind in ROLE_RESOURCE_TYPES.items() if kind is AccessResourceType.SCOPE)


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
                direct_roles = (
                    select(
                        grant.scope_id,
                        func.max(case((grant.role == AccessRole.SCOPE_ADMIN.value, 1), else_=0)).label("scope_admin"),
                        func.max(case((grant.role == AccessRole.SCOPE_CONTRIBUTOR.value, 1), else_=0)).label(
                            "contributor"
                        ),
                    )
                    .where(
                        grant.scope_id.in_(batch),
                        grant.resource_type == AccessResourceType.SCOPE.value,
                        grant.subject_type == subject.type,
                        grant.subject_id == subject.id,
                        grant.state == AccessBindingState.ACTIVE.value,
                        or_(grant.expires_at.is_(None), grant.expires_at > now),
                    )
                    .group_by(grant.scope_id)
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
                        direct_roles,
                        and_(direct_roles.c.scope_id == managed.c.scope_id, member.account_id.is_not(None)),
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
                    direct_roles.c.scope_id.is_not(None).label("project_role"),
                    direct_roles.c.scope_admin,
                    direct_roles.c.contributor,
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
        checks: Sequence[tuple[AccessAction, ResourceRef, bool]],
        *,
        background: bool = False,
    ) -> tuple[bool, ...]:
        scope_ids = tuple({resource.scope_id for _, resource, _ in checks if resource.scope_id is not None})
        memberships = await self.membership(subject, scope_ids)
        if background:
            return tuple(
                (assignment := memberships.get(resource.scope_id)) is None or _active_scope(assignment)
                for _, resource, _ in checks
            )
        return tuple(
            _eligible(
                memberships.get(resource.scope_id),
                scope_management=action is AccessAction.SCOPE_ADMIN,
                ownership_only=ownership_only,
            )
            for action, resource, ownership_only in checks
        )

    async def _binding_manager(self, actor: PrincipalRef, resource: ResourceRef) -> Mapping[str, Any] | None:
        if resource.type is not AccessResourceType.SCOPE or resource.scope_id is None:
            return None
        manager = (await self.membership(actor, (resource.scope_id,))).get(resource.scope_id)
        if manager is None or not _active_scope(manager):
            return None
        if manager["owner_kind"] == "personal":
            return manager
        # A delegated Scope admin already has the full Access listing, including Artifact shares.
        if _active_admin(manager) and not _eligible(manager, scope_management=True):
            return manager
        return None

    async def organization_binding_search(
        self, actor: PrincipalRef, request: BindingSearchRequest
    ) -> BindingSearchRequest | None:
        """Narrow organization-only listings before pagination. Owners use ordinary Access."""
        manager = await self._binding_manager(actor, request.management_resource)
        if manager is None or (request.role is not None and request.role not in _SCOPE_ROLES):
            return None
        if manager["owner_kind"] == "personal":
            if _eligible(manager) or not _active_admin(manager):
                return None
            if request.subject is not None and request.subject.type != "service":
                raise AccessDeniedError
            return replace(request, scope_services_only=True)
        return replace(request, visible_roles=_SCOPE_ROLES)

    async def organization_binding_roles(
        self,
        actor: PrincipalRef,
        subject: AccessSubjectRef | None,
        resource: ResourceRef,
        *,
        operation: Literal["host", "grant", "revoke"],
    ) -> tuple[AccessRole, ...]:
        """Extra authority over Scope bindings only. Content actions still require Access."""
        manager = await self._binding_manager(actor, resource)
        if manager is None:
            return ()
        if manager["owner_kind"] != "personal":
            return _SCOPE_ROLES
        if operation == "host":
            return ()
        # Membership owns the human grants. Former services remain revocable after rotation.
        if subject is None or subject.type != "service":
            raise AccessDeniedError
        if operation == "grant" and not self._is_background_service(subject):
            raise AccessDeniedError
        if _active_admin(manager) or _eligible(manager):
            return (AccessRole.SCOPE_CONTRIBUTOR,)
        return ()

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
        if resource.type is AccessResourceType.SCOPE:
            if assignment["owner_kind"] == "personal":
                if self._is_background_service(recipient) and role is AccessRole.SCOPE_CONTRIBUTOR:
                    return
            elif _eligible(assignment, granting=True) or (
                self._is_background_service(recipient) and role is not AccessRole.SCOPE_ADMIN
            ):
                return
            raise AccessDeniedError

        # Artifact shares use Access delegation and still require eligible participants.
        manager = (await self.membership(actor, scope_ids)).get(resource.scope_id)
        if not _eligible(manager) or not _eligible(assignment):
            raise AccessDeniedError

    def _is_background_service(self, recipient: AccessSubjectRef) -> bool:
        return recipient.type == "service" and recipient.id == self.background_principal_id


def _eligible(
    assignment, *, scope_management: bool = False, granting: bool = False, ownership_only: bool = False
) -> bool:
    if assignment is None:
        return True
    if not _active_scope(assignment) or assignment["member_state"] != "active":
        return False
    # Read grants and explicit shares already authorize their own actions. A retained owner
    # relation alone must not restore access after transfer or expand a read-only grant.
    if ownership_only and not assignment["contributor"]:
        return False
    # Deployment roles cannot substitute for a direct management grant.
    if scope_management and not assignment["scope_admin"]:
        return False
    kind = assignment["owner_kind"]
    if kind == "personal":
        return (
            assignment["member_id"] == assignment["owner_id"]
            and assignment["personal_scope_id"] == assignment["scope_id"]
        )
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
