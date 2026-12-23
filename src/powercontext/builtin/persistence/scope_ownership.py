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


"""Relational catalog of managed Scope owners and their eligibility."""

from collections.abc import Sequence
from typing import TypedDict

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Table,
    UniqueConstraint,
    inspect,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.tables import SCOPES_TABLE, identity_string

MANAGED_SCOPE_BATCH_SIZE = 300

METADATA = MetaData()
ORGANIZATIONS = Table(
    "pc_organizations",
    METADATA,
    Column("org_id", identity_string(64), primary_key=True),
    Column("singleton", Integer, nullable=False),
    Column("deployment_id", identity_string(128), nullable=False),
    Column("invitation_key_id", identity_string(64), nullable=False),
    Column("slug", identity_string(128), nullable=False),
    Column("name", identity_string(255), nullable=False),
    Column("state", identity_string(16), nullable=False),
    Column("creator_id", identity_string(255), nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    Column("updated_at", identity_string(32), nullable=False),
    UniqueConstraint("singleton", name="uq_pc_organizations_singleton"),
    UniqueConstraint("slug", name="uq_pc_organizations_slug"),
    CheckConstraint("singleton = 1", name="ck_pc_organizations_singleton"),
    CheckConstraint("state IN ('initializing', 'active', 'removed')", name="ck_pc_organizations_state"),
)

TEAMS = Table(
    "pc_teams",
    METADATA,
    Column("org_id", identity_string(64), ForeignKey(ORGANIZATIONS.c.org_id), primary_key=True),
    Column("team_id", identity_string(64), primary_key=True),
    Column("name", identity_string(255), nullable=False),
    Column("scope_id", SCOPES_TABLE.c.scope_id.type, ForeignKey(SCOPES_TABLE.c.scope_id), nullable=False),
    UniqueConstraint("scope_id", name="uq_pc_teams_scope_id"),
)
PROJECTS = Table(
    "pc_projects",
    METADATA,
    Column("org_id", identity_string(64), ForeignKey(ORGANIZATIONS.c.org_id), primary_key=True),
    Column("project_id", identity_string(64), primary_key=True),
    Column("name", identity_string(255), nullable=False),
    Column("scope_id", SCOPES_TABLE.c.scope_id.type, ForeignKey(SCOPES_TABLE.c.scope_id), nullable=False),
    UniqueConstraint("scope_id", name="uq_pc_projects_scope_id"),
)
MEMBERS = Table(
    "pc_organization_members",
    METADATA,
    Column("member_id", identity_string(64), primary_key=True),
    Column("org_id", identity_string(64), ForeignKey(ORGANIZATIONS.c.org_id), nullable=False),
    Column("account_id", identity_string(255)),
    Column("invite_email", identity_string(255), nullable=False),
    Column("kind", identity_string(16), nullable=False),
    Column("state", identity_string(16), nullable=False),
    Column("invited_at", identity_string(32)),
    Column("created_at", identity_string(32), nullable=False),
    Column("updated_at", identity_string(32), nullable=False),
    Column("team_id", identity_string(64)),
    Column("personal_scope_id", SCOPES_TABLE.c.scope_id.type, ForeignKey(SCOPES_TABLE.c.scope_id)),
    ForeignKeyConstraint(("org_id", "team_id"), ("pc_teams.org_id", "pc_teams.team_id")),
    UniqueConstraint("org_id", "account_id", name="uq_pc_org_members_account"),
    UniqueConstraint("personal_scope_id", name="uq_pc_org_members_scope"),
    Index("ix_pc_org_members_team", "org_id", "team_id"),
    Index("ix_pc_org_members_account", "account_id"),
    Index("ix_pc_org_members_email", "org_id", "invite_email"),
    CheckConstraint("kind IN ('admin', 'collaborator')", name="ck_pc_org_members_kind"),
    CheckConstraint("state IN ('invited', 'active', 'rejected', 'expired')", name="ck_pc_org_members_state"),
    CheckConstraint(
        "state <> 'active' OR (account_id IS NOT NULL AND personal_scope_id IS NOT NULL)",
        name="ck_pc_org_members_active",
    ),
)
SCOPE_OWNERS = Table(
    "pc_organization_scope_owners",
    METADATA,
    Column("scope_id", SCOPES_TABLE.c.scope_id.type, ForeignKey(SCOPES_TABLE.c.scope_id), primary_key=True),
    Column("org_id", identity_string(64), ForeignKey(ORGANIZATIONS.c.org_id), nullable=False),
    Column("owner_kind", identity_string(16), nullable=False),
    Column("owner_id", identity_string(64), nullable=False),
    UniqueConstraint("org_id", "owner_kind", "owner_id", name="uq_pc_org_scope_owner"),
    CheckConstraint("owner_kind IN ('team', 'project', 'personal')", name="ck_pc_org_scope_owners_kind"),
)


class ScopeOwner(TypedDict):
    org_id: str
    owner_kind: str
    owner_id: str


async def lock_scope_ownership(connection: AsyncConnection) -> None:
    # The Server identity exists before the first organization is created.
    await connection.execute(text("UPDATE pc_server_identity SET server_id = server_id WHERE singleton_key = 1"))


def managed_scope_query(scope_ids: Sequence[str]):
    return select(SCOPE_OWNERS.c.scope_id).where(SCOPE_OWNERS.c.scope_id.in_(scope_ids))


async def read_managed_scope_ids(connection: AsyncConnection, scope_ids: Sequence[str]) -> Sequence[str]:
    if not scope_ids:
        return ()
    has_catalog = connection.info.get("managed_scope_catalog_installed")
    if has_catalog is None:
        # Managed migrations run with writers stopped. Only table availability is cached.
        has_catalog = connection.info["managed_scope_catalog_installed"] = await connection.run_sync(
            lambda sync: inspect(sync).has_table(SCOPE_OWNERS.name)
        )
    if not has_catalog:
        return ()
    return await select_managed_scope_ids(connection, scope_ids)


async def select_managed_scope_ids(connection: AsyncConnection, scope_ids: Sequence[str]) -> Sequence[str]:
    """Query an installed catalog. Authorization must not treat a missing table as an empty catalog."""
    unique_ids = tuple(dict.fromkeys(scope_ids))
    managed: list[str] = []
    for offset in range(0, len(unique_ids), MANAGED_SCOPE_BATCH_SIZE):
        batch = unique_ids[offset : offset + MANAGED_SCOPE_BATCH_SIZE]
        managed.extend((await connection.scalars(managed_scope_query(batch))).all())
    return managed


async def read_scope_owners(connection: AsyncConnection, scope_ids: Sequence[str]) -> dict[str, ScopeOwner]:
    if not scope_ids:
        return {}
    if not await connection.run_sync(lambda sync: inspect(sync).has_table(SCOPE_OWNERS.name)):
        return {}
    owner = SCOPE_OWNERS.c
    unique_ids = tuple(dict.fromkeys(scope_ids))
    result: dict[str, ScopeOwner] = {}
    for offset in range(0, len(unique_ids), MANAGED_SCOPE_BATCH_SIZE):
        batch = unique_ids[offset : offset + MANAGED_SCOPE_BATCH_SIZE]
        rows = (
            await connection.execute(
                select(owner.scope_id, owner.org_id, owner.owner_kind, owner.owner_id)
                .select_from(SCOPE_OWNERS.join(ORGANIZATIONS, owner.org_id == ORGANIZATIONS.c.org_id))
                .where(owner.scope_id.in_(batch))
                .order_by(owner.scope_id)
            )
        ).mappings()
        for row in rows:
            result[row["scope_id"]] = ScopeOwner(
                org_id=row["org_id"], owner_kind=row["owner_kind"], owner_id=row["owner_id"]
            )
    return result


async def read_scope_authority_deployment(connection: AsyncConnection) -> str | None:
    installed = connection.info.get("organization_catalog_installed")
    if installed is None:
        installed = await connection.run_sync(lambda sync: inspect(sync).has_table(ORGANIZATIONS.name))
        connection.info["organization_catalog_installed"] = installed
    if not installed:
        return None
    return await connection.scalar(select(ORGANIZATIONS.c.deployment_id).where(ORGANIZATIONS.c.singleton == 1))
