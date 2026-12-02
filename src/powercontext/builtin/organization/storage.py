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


"""Canonical relational schema for organization management."""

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
)

from powercontext.builtin.persistence.tables import SCOPES_TABLE, identity_string

ORGANIZATION_SCOPE_REFERENCE = "organization-scope-owner"

METADATA = MetaData()
ACCOUNTS = Table(
    "pc_organization_accounts",
    METADATA,
    Column("account_id", identity_string(255), primary_key=True),
    Column("invited_email", identity_string(255), nullable=False),
    Column("name", identity_string(255), nullable=False),
    Column("token_digest", identity_string(64), nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    UniqueConstraint("invited_email", name="uq_pc_org_account_email"),
    UniqueConstraint("token_digest", name="uq_pc_org_account_token"),
)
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
INVITATIONS = Table(
    "pc_invitation_codes",
    METADATA,
    Column("invitation_id", identity_string(64), primary_key=True),
    Column("code", identity_string(64), nullable=False),
    Column("email", identity_string(255), nullable=False),
    Column("org_id", identity_string(64), ForeignKey(ORGANIZATIONS.c.org_id)),
    Column("member_id", identity_string(64)),
    Column("org_name", identity_string(255)),
    Column("org_slug", identity_string(128)),
    Column("member_kind", identity_string(16), nullable=False),
    Column("expire_seconds", Integer, nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    Column("used_at", identity_string(32)),
    Column("deleted_at", identity_string(32)),
    UniqueConstraint("code", name="uq_pc_invitation_codes_code"),
    Index("ix_pc_invitation_codes_member", "org_id", "member_id"),
    CheckConstraint(
        "(org_id IS NULL AND org_name IS NOT NULL AND org_slug IS NOT NULL AND member_kind = 'admin')"
        " OR (org_id IS NOT NULL AND member_id IS NOT NULL AND org_name IS NULL AND org_slug IS NULL)",
        name="ck_pc_invitation_codes_target",
    ),
    CheckConstraint("used_at IS NULL OR member_id IS NOT NULL", name="ck_pc_invitation_codes_consumed"),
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
