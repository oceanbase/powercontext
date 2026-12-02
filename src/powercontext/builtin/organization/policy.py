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

from sqlalchemy import and_, false, inspect, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.authz.models import (
    AccessAction,
    AccessBindingState,
    AccessResourceType,
    AccessSubjectRef,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.repository import ACCESS_BINDINGS_TABLE
from powercontext.builtin.organization.storage import (
    MEMBERS,
    ORGANIZATION_SCOPE_REFERENCE,
    ORGANIZATIONS,
    PROJECTS,
    SCOPE_OWNERS,
    TEAMS,
)
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.tables import SCOPE_EXTERNAL_REFERENCES_TABLE

_SCOPE_MANAGEMENT_OPERATIONS = frozenset({
    "list_access_bindings",
    "create_access_binding",
    "replace_access_binding",
    "revoke_access_binding",
    "list_access_audit",
    "plan_access_ownership",
    "apply_access_ownership",
})


async def lock_organization(connection: AsyncConnection) -> None:
    # Server readiness establishes this shared row before the first registration.
    # Lock it even before the organization exists, so competing initializers serialize.
    await connection.execute(text("UPDATE pc_server_identity SET server_id = server_id WHERE singleton_key = 1"))


class OrganizationPolicy:
    def __init__(
        self, database: AsyncDatabase, *, deployment_id: str | None = None, connection: AsyncConnection | None = None
    ) -> None:
        self.database = database
        self._deployment_id = deployment_id
        self._connection = connection
        self.background_principal_id: str | None = None

    def with_connection(self, connection: AsyncConnection) -> OrganizationPolicy:
        policy = copy(self)
        policy._connection = connection
        return policy

    @property
    def is_bound(self) -> bool:
        return self._connection is not None

    @classmethod
    async def open(cls, database: AsyncDatabase, *, deployment_id: str | None = None) -> OrganizationPolicy | None:
        async with database.transaction() as connection:
            installed = await connection.run_sync(lambda sync: inspect(sync).has_table(ORGANIZATIONS.name))
        return cls(database, deployment_id=deployment_id) if installed else None

    async def deployment(self) -> str | None:
        async with self.database.connection(self._connection) as connection:
            return await connection.scalar(select(ORGANIZATIONS.c.deployment_id))

    async def access_required(self) -> bool:
        try:
            return await self.deployment() is not None
        except (PersistenceError, SQLAlchemyError):
            return True

    async def invitation_key_id(self) -> str | None:
        async with self.database.connection(self._connection) as connection:
            return await connection.scalar(select(ORGANIZATIONS.c.invitation_key_id))

    async def manages(self, scope_id: str | None) -> bool:
        return scope_id is not None and bool(await self.managed_scope_ids((scope_id,)))

    async def managed_scope_ids(self, scope_ids: Sequence[str]) -> Sequence[str]:
        if not scope_ids:
            return ()
        async with self.database.connection(self._connection) as connection:
            return (await connection.scalars(_managed_ids(scope_ids))).all()

    @asynccontextmanager
    async def mutation(self) -> AsyncIterator[AsyncConnection]:
        async with self.database.connection(self._connection) as connection:
            await lock_organization(connection)
            yield connection

    async def membership(
        self,
        subject: AccessSubjectRef,
        scope_ids: Sequence[str],
    ) -> dict[str, Any]:
        if not scope_ids:
            return {}
        owner = SCOPE_OWNERS.c
        org = ORGANIZATIONS.c
        member = MEMBERS.c
        grant = ACCESS_BINDINGS_TABLE.c
        managed = _managed_ids(scope_ids).subquery()
        organization_join = owner.org_id == org.org_id
        if self._deployment_id is not None:
            organization_join = and_(organization_join, org.deployment_id == self._deployment_id)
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
        )
        project_role = (
            select(1)
            .where(
                grant.scope_id == managed.c.scope_id,
                grant.resource_type == AccessResourceType.SCOPE.value,
                grant.subject_type == "user",
                grant.subject_id == member.account_id,
                grant.state == AccessBindingState.ACTIVE.value,
                or_(
                    grant.expires_at.is_(None), grant.expires_at > datetime.now(UTC).isoformat(timespec="microseconds")
                ),
            )
            .exists()
        )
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
            project_role.label("project_role"),
            project_owner.label("project_owner"),
            team_owner.label("team_owner"),
            owner.scope_id.label("owned_scope_id"),
        ).select_from(relations)
        async with self.database.connection(self._connection) as connection:
            rows = (await connection.execute(statement)).mappings()
            return {row["scope_id"]: row for row in rows}

    async def check(
        self,
        subject: PrincipalRef,
        checks: Sequence[tuple[AccessAction, ResourceRef]],
        *,
        operation: str,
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
                scope_management=action is AccessAction.SCOPE_ADMIN and operation in _SCOPE_MANAGEMENT_OPERATIONS,
            )
            for action, resource in checks
        )

    async def validate_grant(self, actor: PrincipalRef, recipient: AccessSubjectRef, resource: ResourceRef) -> bool:
        """Validate a grant and report whether it delegates to the configured background service."""
        if resource.scope_id is None:
            return False
        scope_ids = (resource.scope_id,)
        assignment = (await self.membership(recipient, scope_ids)).get(resource.scope_id)
        if assignment is None:
            return False
        manager = (await self.membership(actor, scope_ids)).get(resource.scope_id)
        if not _active_admin(manager):
            raise AccessDeniedError
        if self._is_background_service(recipient):
            return True
        if _eligible(manager, scope_management=True) and _eligible(assignment, granting=True):
            return False
        raise AccessDeniedError

    async def may_revoke_background_binding(
        self, actor: PrincipalRef, recipient: AccessSubjectRef, resource: ResourceRef
    ) -> bool:
        if resource.scope_id is None or not self._is_background_service(recipient):
            return False
        manager = (await self.membership(actor, (resource.scope_id,))).get(resource.scope_id)
        return _active_admin(manager)

    def _is_background_service(self, recipient: AccessSubjectRef) -> bool:
        return recipient.type == "service" and recipient.id == self.background_principal_id


def _managed_ids(scope_ids: Sequence[str]):
    reference = SCOPE_EXTERNAL_REFERENCES_TABLE.c
    return (
        select(SCOPE_OWNERS.c.scope_id)
        .where(SCOPE_OWNERS.c.scope_id.in_(scope_ids))
        .union(
            select(reference.scope_id).where(
                reference.kind == ORGANIZATION_SCOPE_REFERENCE, reference.scope_id.in_(scope_ids)
            )
        )
    )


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
    if kind == "team":
        return assignment["team_id"] == assignment["owner_id"] or (scope_management and assignment["kind"] == "admin")
    return granting or scope_management or assignment["project_role"]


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
