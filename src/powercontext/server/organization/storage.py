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


"""Relational account credentials and invitations owned by Server."""

from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, Integer, Table, UniqueConstraint, inspect, select
from sqlalchemy.exc import SQLAlchemyError

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.scope_ownership import METADATA, ORGANIZATIONS
from powercontext.builtin.persistence.tables import identity_string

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


class OrganizationCatalog:
    """Read the deployment configuration required to open the management plane."""

    def __init__(self, database: AsyncDatabase) -> None:
        self.database = database

    @classmethod
    async def open(cls, database: AsyncDatabase) -> "OrganizationCatalog | None":
        async with database.transaction() as connection:
            installed = await connection.run_sync(lambda sync: inspect(sync).has_table(ORGANIZATIONS.name))
        return cls(database) if installed else None

    async def deployment(self) -> str | None:
        async with self.database.transaction() as connection:
            return await connection.scalar(select(ORGANIZATIONS.c.deployment_id))

    async def access_required(self) -> bool:
        try:
            return await self.deployment() is not None
        except (PersistenceError, SQLAlchemyError):
            return True

    async def invitation_key_id(self) -> str | None:
        async with self.database.transaction() as connection:
            return await connection.scalar(select(ORGANIZATIONS.c.invitation_key_id))
