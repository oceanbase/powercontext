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

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    Table,
    UniqueConstraint,
    inspect,
    select,
    text,
)
from sqlalchemy.exc import SQLAlchemyError

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import PersistenceError
from powercontext.builtin.persistence.scope_ownership import METADATA, ORGANIZATIONS
from powercontext.builtin.persistence.tables import SCOPES_TABLE, identity_string

ACCOUNTS = Table(
    "pc_organization_accounts",
    METADATA,
    Column("account_id", identity_string(255), primary_key=True),
    Column("invited_email", identity_string(255), nullable=False),
    Column("name", identity_string(255), nullable=False),
    Column("token_digest", identity_string(64)),
    Column("state", identity_string(16), nullable=False, server_default="active"),
    Column("auth_mode", identity_string(32), nullable=False, server_default="password"),
    Column("session_epoch", Integer, nullable=False, server_default=text("1")),
    Column("token_epoch", Integer, nullable=False, server_default=text("1")),
    Column("email_verified_at", identity_string(32)),
    Column("created_at", identity_string(32), nullable=False),
    Column("updated_at", identity_string(32), nullable=False),
    UniqueConstraint("invited_email", name="uq_pc_org_account_email"),
    UniqueConstraint("token_digest", name="uq_pc_org_account_token"),
    CheckConstraint("state IN ('active', 'disabled')", name="ck_pc_org_account_state"),
    CheckConstraint("auth_mode IN ('password', 'legacy_token_pending_enrollment')", name="ck_pc_org_account_mode"),
)
PASSWORDS = Table(
    "pc_auth_passwords",
    METADATA,
    Column("account_id", ForeignKey(ACCOUNTS.c.account_id), primary_key=True),
    Column("password_verifier", identity_string(512), nullable=False),
    Column("password_version", Integer, nullable=False, server_default=text("1")),
    Column("created_at", identity_string(32), nullable=False),
    Column("updated_at", identity_string(32), nullable=False),
)
SESSIONS = Table(
    "pc_auth_sessions",
    METADATA,
    Column("session_id", identity_string(64), primary_key=True),
    Column("secret_digest", identity_string(64), nullable=False),
    Column("account_id", ForeignKey(ACCOUNTS.c.account_id), nullable=False),
    Column("session_epoch", Integer, nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    Column("authenticated_at", identity_string(32), nullable=False),
    Column("last_seen_at", identity_string(32), nullable=False),
    Column("idle_expires_at", identity_string(32), nullable=False),
    Column("absolute_expires_at", identity_string(32), nullable=False),
    Column("revoked_at", identity_string(32)),
    UniqueConstraint("secret_digest", name="uq_pc_auth_session_secret"),
    Index("ix_pc_auth_sessions_account", "account_id", "revoked_at", "created_at"),
    Index("ix_pc_auth_sessions_absolute", "absolute_expires_at"),
    Index("ix_pc_auth_sessions_idle", "idle_expires_at"),
)
TOKENS = Table(
    "pc_auth_tokens",
    METADATA,
    Column("token_id", identity_string(64), primary_key=True),
    Column("account_id", ForeignKey(ACCOUNTS.c.account_id), nullable=False),
    Column("selector", identity_string(64), nullable=False),
    Column("secret_digest", identity_string(64), nullable=False),
    Column("token_kind", identity_string(32), nullable=False, server_default="pat"),
    Column("name", identity_string(255), nullable=False),
    Column("description", identity_string(1024)),
    Column("permission_profile", identity_string(16), nullable=False),
    Column("resource_mode", identity_string(16), nullable=False),
    Column("token_epoch", Integer, nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    Column("expires_at", identity_string(32)),
    Column("last_used_at", identity_string(32)),
    Column("revoked_at", identity_string(32)),
    Column("revoked_by", identity_string(255)),
    Column("idempotency_digest", identity_string(64)),
    Column("request_digest", identity_string(64)),
    UniqueConstraint("selector", name="uq_pc_auth_token_selector"),
    UniqueConstraint("secret_digest", name="uq_pc_auth_token_secret"),
    UniqueConstraint("account_id", "idempotency_digest", name="uq_pc_auth_token_idempotency"),
    Index("ix_pc_auth_tokens_account", "account_id", "revoked_at", "created_at"),
    CheckConstraint("token_kind = 'pat'", name="ck_pc_auth_token_kind"),
    CheckConstraint(
        "permission_profile IN ('read', 'contribute', 'review', 'workspace')", name="ck_pc_auth_token_profile"
    ),
    CheckConstraint("resource_mode IN ('selected', 'all_authorized')", name="ck_pc_auth_token_resources"),
)
TOKEN_SCOPES = Table(
    "pc_auth_token_scopes",
    METADATA,
    Column("token_id", ForeignKey(TOKENS.c.token_id), primary_key=True),
    # Keep the selection even after Scope deletion. Deleting a Scope must never widen a token.
    Column("scope_id", SCOPES_TABLE.c.scope_id.type, primary_key=True),
)
RECOVERY_CODES = Table(
    "pc_auth_recovery_codes",
    METADATA,
    Column("recovery_id", identity_string(64), primary_key=True),
    Column("account_id", ForeignKey(ACCOUNTS.c.account_id), nullable=False),
    Column("secret_digest", identity_string(64), nullable=False),
    Column("purpose", identity_string(32), nullable=False),
    Column("issued_by_type", identity_string(16), nullable=False),
    Column("issued_by_id", identity_string(255), nullable=False),
    Column("password_version", Integer, nullable=False),
    Column("created_at", identity_string(32), nullable=False),
    Column("expires_at", identity_string(32), nullable=False),
    Column("used_at", identity_string(32)),
    Column("revoked_at", identity_string(32)),
    UniqueConstraint("secret_digest", name="uq_pc_auth_recovery_secret"),
    Index("ix_pc_auth_recovery_account", "account_id", "used_at", "revoked_at"),
    CheckConstraint("purpose IN ('password_reset', 'legacy_password_enroll')", name="ck_pc_auth_recovery_purpose"),
)
RATE_LIMITS = Table(
    "pc_auth_rate_limits",
    METADATA,
    Column("bucket_key", identity_string(64), primary_key=True),
    Column("generation", identity_string(64), nullable=False),
    Column("window_started_at", identity_string(32), nullable=False),
    Column("attempt_count", Integer, nullable=False),
    Column("blocked_until", identity_string(32)),
    Column("updated_at", identity_string(32), nullable=False),
    Index("ix_pc_auth_rate_limits_updated", "updated_at"),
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
