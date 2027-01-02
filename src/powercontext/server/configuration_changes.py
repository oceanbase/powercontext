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

"""Atomic multi-instance edits to existing configuration records."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.server.configuration_seed import Level
from powercontext.server.configuration_store import (
    DEFAULT_CONFIG_ID,
    WRITABLE,
    StoredValue,
    heads,
    parameters,
    read_heads,
    read_values,
    update_scope,
)
from powercontext.server.configuration_values import encoded_value, parameter_value, resolve_settings
from powercontext.server.settings import ServerSettings


@dataclass(frozen=True, slots=True)
class Change:
    name: str
    value: Any
    config_id: str | None = None
    level: Level | None = None

    def scope(self) -> tuple[Level, str]:
        item = WRITABLE.get(self.name)
        if not item or (self.level is not None and self.level != item.level):
            raise ValueError("Unknown, mismatched or read-only configuration parameter")  # noqa: TRY003
        if item.level == "global":
            if self.config_id is not None:
                raise ValueError("A global parameter cannot specify config_id")  # noqa: TRY003
            return "global", ""
        return "server", DEFAULT_CONFIG_ID if self.config_id is None else self.config_id


def writable_inputs(records: Mapping[str, StoredValue]) -> dict[str, Any]:
    return {name: json.loads(value.encoded) for name, value in records.items() if name in WRITABLE}


@dataclass(frozen=True, slots=True)
class ProcessingUpdate:
    revision: int
    manifest: dict[str, Any]
    generation: tuple[str | None, str | None]
    changes: dict[str, StoredValue]

    async def apply(self, connection: AsyncConnection) -> None:
        await update_scope(connection, "global", "", self.revision, self.changes, "processing-migrate")


async def plan_processing_update(connection: AsyncConnection, settings: ServerSettings) -> ProcessingUpdate | None:
    """Resolve the offline target on the maintenance connection, without initializing any scope."""
    from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest

    head = (await read_heads(connection, settings.config_id)).get("global")
    if head is None:
        return None
    records = await read_values(connection, settings.config_id)
    values = writable_inputs(records)
    changes = {}
    # Only the first Generation connection comes from the maintenance input.
    # A mode switch must never replace an existing model with a stale file value.
    if values["generation_model"] is None and settings.inference.generation_model is not None:
        for name in ("generation_model", "generation_base_url"):
            if getattr(settings.inference, name) is not None:
                row = parameter_value(settings, WRITABLE[name], previous=records[name], revision=head.revision + 1)
                changes[name] = row
                values[name] = json.loads(row.encoded)

    effective = resolve_settings(settings.model_dump(round_trip=True, exclude_unset=True), values)
    config = BuiltinConfig(database=effective.database, runtime=effective.runtime, inference=effective.inference)
    manifest = canonical_processing_manifest(config)
    _validate_schedules(config, set(manifest["capabilities"]))
    for name, key in (
        ("artifact_processing_supervisor_mode", "mode"),
        ("artifact_processing_families", "capabilities"),
    ):
        encoded = encoded_value(manifest[key])
        if records[name].encoded != encoded:
            changes[name] = StoredValue(encoded, None, None)
    generation = (values["generation_model"], values["generation_base_url"])
    return ProcessingUpdate(head.revision, manifest, generation, changes)


def _group_changes(changes: Sequence[Change]) -> dict[str, dict[str, Any]]:
    if not changes:
        raise ValueError("Empty configuration update")  # noqa: TRY003
    grouped: dict[str, dict[str, Any]] = {}
    for change in changes:
        level, key = change.scope()
        if level == "server" and not key:
            raise ValueError("Empty instance identifier")  # noqa: TRY003
        group = grouped.setdefault(key, {})
        if change.name in group:
            raise ValueError("Duplicate configuration parameter")  # noqa: TRY003
        group[change.name] = change.value

    return grouped


async def _lock_changes(
    connection: AsyncConnection, targets: list[str], shared: Mapping[str, Any], changes: Sequence[Change]
) -> None:
    if connection.dialect.name == "sqlite":
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        # A shared model and its per-instance addresses can change in separate
        # transactions. Acquire their common head before reading either side.
        keys = [("server", target) for target in targets]
        if shared or any(c.name in {"rerank_base_url", "decision_base_url"} for c in changes):
            keys.append(("global", ""))
        await connection.execute(
            select(heads.c.revision)
            .where(tuple_(heads.c.level, heads.c.config_id).in_(keys))
            .order_by(heads.c.level, heads.c.config_id)
            .with_for_update()
        )


async def _check_addresses(connection: AsyncConnection, shared: Mapping[str, Any]) -> None:
    for purpose in ("rerank", "decision"):
        if shared.get(f"{purpose}_model", False) is None:
            still_set = await connection.scalar(
                select(parameters.c.config_id)
                .where(
                    parameters.c.level == "server",
                    parameters.c.name == f"{purpose}_base_url",
                    parameters.c.value != "null",
                )
                .limit(1)
            )
            if still_set is not None:
                raise ValueError("Clear all independent service addresses before removing the model")  # noqa: TRY003


def validate_managed_models(config: BuiltinConfig, *, require_generation: bool) -> None:
    """Validate the effective model settings before initialization or an edit is committed."""
    from powercontext.builtin.runtime.composition import validate_configured_models

    validate_configured_models(config, require_generation=require_generation)
    # Explicit families bypass the provider check in processing_capabilities.
    declared = config.runtime.artifact_processing_families
    if declared and "topic-memory" in declared and config.inference.generation_model is not None:
        from powercontext.builtin.runtime.topic_memory_processing import validate_topic_memory_provider_settings

        validate_topic_memory_provider_settings(config.inference)


def _check_processing(settings: ServerSettings, available: set[str], *, had_generation: bool) -> None:
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError
    from powercontext.builtin.runtime.processing_registry import processing_capabilities

    config = BuiltinConfig(database=settings.database, runtime=settings.runtime, inference=settings.inference)
    if set(processing_capabilities(config)) != available:
        raise ValueError("Changing processing capabilities requires maintenance")  # noqa: TRY003
    # API-only deployments can declare families without a model, but an API edit
    # must not remove the shared model used by existing background workers.
    try:
        validate_managed_models(config, require_generation=bool(available) and had_generation)
    except BuiltinConfigurationError as error:
        raise ValueError(str(error)) from error
    _validate_schedules(config, available)


def _validate_schedules(config: BuiltinConfig, available: set[str]) -> None:
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError, validate_processing_schedules

    try:
        validate_processing_schedules(config, available)
    except BuiltinConfigurationError as error:
        raise ValueError("Unsupported processing schedule") from error  # noqa: TRY003


async def save_changes(
    database: AsyncDatabase,
    deployment: Mapping[str, Any],
    current_id: str,
    changes: Sequence[Change],
    actor: str,
    *,
    processing_families: set[str] | None = None,
) -> list[Change]:
    """Validate the final combinations under the same locks as the write."""
    grouped = _group_changes(changes)
    shared = grouped.get("", {})
    targets = sorted(grouped.keys() - {""}) or [current_id]
    saved: dict[tuple[str, str], Any] = {}
    async with database.transaction() as connection:
        await _lock_changes(connection, targets, shared, changes)
        for target in targets:
            versions = await read_heads(connection, target)
            records = await read_values(connection, target)
            if len(versions) != 2 or not WRITABLE.keys() <= records.keys():
                raise ValueError("Unknown or incomplete instance configuration")  # noqa: TRY003
            local = grouped.get(target, {})
            current = writable_inputs(records)
            validated = resolve_settings(deployment, {**current, **shared, **local})
            if processing_families is not None and target == targets[0]:
                _check_processing(
                    validated, processing_families, had_generation=current["generation_model"] is not None
                )
            for level, key in (("global", ""), ("server", target)):
                if not key and target != targets[0]:
                    continue
                version = versions[level].revision
                updates = {}
                for name in grouped.get(key, {}):
                    previous = records[name]
                    row = parameter_value(validated, WRITABLE[name], previous=previous, revision=version + 1)
                    if row != previous:
                        updates[name] = row
                    saved[key, name] = json.loads(row.encoded)
                await update_scope(connection, level, key, version, updates, actor)
        await _check_addresses(connection, shared)
    return [Change(c.name, saved[c.scope()[1], c.name], c.scope()[1] or None, c.scope()[0]) for c in changes]
