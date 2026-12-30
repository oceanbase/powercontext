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

"""Shared Core operations for authenticated configuration management clients."""

from __future__ import annotations

import json
from typing import Any, cast

from sqlalchemy import select

from powercontext.http._generated.models import (
    GetConfigRequest,
    ServerConfigurationChange,
    ServerConfigurationItem,
    ServerConfigurationResponse,
    UpdateConfigRequest,
    UpdateConfigResponse,
)
from powercontext.server.configuration_changes import Change, save_changes
from powercontext.server.configuration_seed import READONLY_PARAMETERS, Level
from powercontext.server.configuration_store import (
    MIRRORS,
    WRITABLE,
    heads,
    parameters,
)
from powercontext.server.configuration_values import encoded_value
from powercontext.server.managed_configuration import ManagedConfiguration


def _filters(query: GetConfigRequest):
    if query.level not in {None, "server", "global"} or query.section not in {None, "server", "runtime", "inference"}:
        raise ValueError("Invalid configuration filter")  # noqa: TRY003
    criteria = []
    for key, value in query.model_dump(exclude_none=True).items():
        criteria.append(parameters.c[key] == value)
    return criteria


def _restart(process: ManagedConfiguration, row) -> bool | None:
    if row.level == "server" and row.config_id != process.config_id:
        return None
    role = process.settings.runtime.artifact_processing_role
    if role == "background" and row.section == "server" and row.name != "logging_level":
        return None
    if role == "api" and row.name in {"profile_schedule_enabled", "worker_reuse", "memory_extraction_profile"}:
        return None
    revision = process.startup.shared if row.level == "global" else process.startup.instance
    return row.value_revision > revision if row.value_revision is not None else None


async def list_configuration(
    process: ManagedConfiguration, query: GetConfigRequest, *, observe: bool, admin: bool
) -> ServerConfigurationResponse:
    """Return committed values, even before the caller's process has refreshed."""
    conditions = _filters(query)
    if not admin:
        conditions.append(parameters.c.name.not_in(("experience_auto_approve_scopes", "skill_auto_approve_scopes")))
    statement = (
        select(parameters, heads.c.revision)
        .join(heads, (parameters.c.level == heads.c.level) & (parameters.c.config_id == heads.c.config_id))
        .where(*conditions, parameters.c.name.in_((*WRITABLE, *MIRRORS)))
        .order_by(parameters.c.level, parameters.c.config_id, parameters.c.name)
    )
    async with process.database.transaction(consistent_snapshot=True) as connection:
        ids = (
            await connection.scalars(
                select(heads.c.config_id).where(heads.c.level == "server").order_by(heads.c.config_id)
            )
        ).all()
        rows = (await connection.execute(statement)).all()
    items = []
    for row in rows:
        fields: dict[str, Any] = {
            "name": row.name,
            "section": row.section,
            "level": row.level,
            "value": json.loads(row.value),
            "edit_level": row.edit_level,
            "data_type": row.data_type,
            "revision": row.revision,
        }
        if row.config_id:
            fields["config_id"] = row.config_id
        if row.name in WRITABLE:
            definition = WRITABLE[row.name]
            fields.update(
                default_value=json.loads(encoded_value(definition.default_value)),
                is_explicit=row.is_explicit,
                description=definition.description,
            )
            if observe and query.name and row.edit_level == "static" and (row.level == "global" or query.config_id):
                fields["pending_restart"] = _restart(process, row)
        else:
            fields["description"] = MIRRORS[row.name].description
        items.append(ServerConfigurationItem(**fields))
    direct = {
        "config_id": process.config_id,
        "artifact_processing_role": process.settings.runtime.artifact_processing_role,
        "embedding_profile": process.profile.model_dump(mode="json") if process.profile else None,
    }
    if query.level is None and query.config_id is None:
        items.extend(
            ServerConfigurationItem(
                name=item.name,
                section=item.section,
                value=direct[item.name],
                description=item.description,
                edit_level="readonly",
            )
            for item in READONLY_PARAMETERS
            if item.read_mode == "direct" and query.name in {None, item.name} and query.section in {None, item.section}
        )
    return ServerConfigurationResponse(items=items, config_ids=list(ids))


async def write_configuration(
    process: ManagedConfiguration, request: UpdateConfigRequest, actor: str
) -> UpdateConfigResponse:
    items = []
    for change in request.items:
        if change.level not in {"server", "global", None}:
            raise ValueError("Unknown configuration scope")  # noqa: TRY003
        items.append(Change(change.name, change.value, change.config_id, cast("Level | None", change.level)))
    saved = await save_changes(
        process.database,
        process.deployment_inputs,
        process.config_id,
        items,
        actor,
        processing_families=set(process.processing_families),
    )
    return UpdateConfigResponse(
        items=[
            ServerConfigurationChange(
                name=item.name,
                value=item.value,
                level=item.level,
                **({"config_id": item.config_id} if item.config_id is not None else {}),
            )
            for item in saved
        ]
    )
