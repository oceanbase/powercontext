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


"""Profile policy persistence; processing metadata lives in existing content BLOBs."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.profile.models import ProfilePolicy
from powercontext.builtin.persistence.tables import PROFILE_POLICIES_TABLE, SCOPE_BINDINGS_TABLE
from powercontext.builtin.profile_config import AttributeSelection, ProfileAttributeConfig, decode_attribute_config
from powercontext.builtin.records import BaseValueConflictError


def _row(policy: ProfilePolicy, *, include_config: bool = True):
    values = policy.model_dump(exclude={"attributes"})
    if not include_config:
        return values
    config = ProfileAttributeConfig(attributes=policy.attributes, subject_key=policy.subject_key)
    payload = (
        None if config.attributes is False and config.subject_key is None else config.model_dump_json(exclude_none=True)
    )
    return {**values, "attribute_config": payload}


async def bound_subject(connection: AsyncConnection, scope_id: str, known: str | None = None) -> str | None:
    """Resolve only a unique personal route, including while deployment generation is paused."""
    bindings = SCOPE_BINDINGS_TABLE.c
    keys = (
        (
            await connection.execute(
                select(bindings.external_id)
                .where(bindings.scope_id == scope_id, bindings.integration == "subject", bindings.kind == "user")
                .limit(2)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if len(keys) > 1 or (known is not None and keys and keys[0] != known):
        raise BaseValueConflictError("subject_scope", (scope_id,))
    return keys[0] if keys else known


class ProfilePolicyRepository:
    async def get(
        self, connection: AsyncConnection, scope_id: str, *, for_update: bool = False
    ) -> ProfilePolicy | None:
        query = select(PROFILE_POLICIES_TABLE).where(PROFILE_POLICIES_TABLE.c.scope_id == scope_id)
        if for_update and connection.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Reserve the writer before reading the
            # policy, Profile head or idempotency receipt, even on first publish.
            await connection.execute(
                update(PROFILE_POLICIES_TABLE)
                .where(PROFILE_POLICIES_TABLE.c.scope_id == scope_id)
                .values(version=PROFILE_POLICIES_TABLE.c.version)
            )
        elif for_update:
            query = query.with_for_update()
        row = (await connection.execute(query)).mappings().one_or_none()
        if row is None:
            return None
        values = dict(row)
        config = decode_attribute_config(values.pop("attribute_config"))
        values.update(attributes=config.attributes, subject_key=config.subject_key)
        timestamp = values["updated_at"]
        if timestamp.tzinfo is None:
            values["updated_at"] = timestamp.replace(tzinfo=UTC)
        return ProfilePolicy.model_validate(values)

    async def create(
        self,
        connection: AsyncConnection,
        scope_id: str,
        *,
        enabled: bool = False,
        activation_mode="automatic",
        attributes: AttributeSelection = False,
        subject_key: str | None = None,
    ) -> ProfilePolicy:
        policy = ProfilePolicy(
            scope_id=scope_id,
            generation_enabled=enabled,
            activation_mode=activation_mode,
            attributes=attributes,
            subject_key=subject_key,
            version=1,
            updated_at=datetime.now(UTC),
        )
        await connection.execute(insert(PROFILE_POLICIES_TABLE).values(**_row(policy)))
        return policy

    async def update(self, connection: AsyncConnection, policy: ProfilePolicy, **changes) -> ProfilePolicy:
        updated = policy.model_copy(update={**changes, "version": policy.version + 1, "updated_at": datetime.now(UTC)})
        result = await connection.execute(
            update(PROFILE_POLICIES_TABLE)
            .where(
                PROFILE_POLICIES_TABLE.c.scope_id == policy.scope_id, PROFILE_POLICIES_TABLE.c.version == policy.version
            )
            .values(**_row(updated, include_config=bool({"attributes", "subject_key"} & changes.keys())))
        )
        if result.rowcount != 1:
            raise BaseValueConflictError("profile_policy", (policy.scope_id,))
        return updated
