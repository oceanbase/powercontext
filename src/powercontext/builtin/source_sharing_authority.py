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

"""Freeze the exact authorization of a delivery and recheck it against the current database."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessBinding,
    AccessControlService,
    AccessDecision,
    AccessDeniedError,
    AccessUnavailableError,
    BuiltinAuthorizationProvider,
    PrincipalRef,
    ResourceRef,
)
from powercontext.builtin.authz.repository import ACCESS_BINDINGS_TABLE, _decode_binding
from powercontext.builtin.authz.service import _binding_grants

_Check = tuple[AccessAction, ResourceRef]
_GrantKey = tuple[str, bytes | None]
_BINDINGS_PER_STATEMENT = 500


@dataclass(frozen=True, slots=True, repr=False)
class _SharingPolicy:
    access: AccessControlService
    worker: PrincipalRef | None


def configure_sharing_authority(
    engine: AsyncEngine, *, access: AccessControlService | None, principal: PrincipalRef | None
) -> None:
    """Keep each runtime's policy local to its engine, including in spawned workers."""
    policy = None if access is None else _SharingPolicy(access, principal)
    engine.update_execution_options(powercontext_source_sharing_policy=policy)


class _Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal[1]
    deployment_id: str
    principal_type: Literal["user", "service"]
    principal_id: str
    # Ordered by sharing_checks. Stop revisions need only an identity for replay.
    bindings: tuple[str, str, str] | tuple[()]

    @classmethod
    def decode(cls, value: bytes) -> _Grant:
        try:
            return cls.model_validate_json(value)
        except ValidationError as error:
            raise AccessUnavailableError() from error


def same_principal(first: bytes | None, second: bytes | None) -> bool:
    if first is None or second is None:
        return first is second
    a, b = _Grant.decode(first), _Grant.decode(second)
    return (a.deployment_id, a.principal_type, a.principal_id) == (b.deployment_id, b.principal_type, b.principal_id)


def sharing_checks(source_scope_id: str, target_scope_id: str) -> tuple[_Check, _Check, _Check]:
    origin = ResourceRef.scope(source_scope_id)
    return (
        (AccessAction.SCOPE_ADMIN, origin),
        (AccessAction.SCOPE_READ, origin),
        (AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(target_scope_id)),
    )


def stop_checks(source_scope_id: str, target_scope_id: str) -> tuple[_Check, _Check]:
    return (
        (AccessAction.SCOPE_ADMIN, ResourceRef.scope(source_scope_id)),
        (AccessAction.SCOPE_ADMIN, ResourceRef.scope(target_scope_id)),
    )


def _binding_id(decision: AccessDecision, principal: PrincipalRef) -> str:
    # A future group membership cannot be reconstructed from the original HTTP request.
    if not decision.matched_binding_id or decision.matched_subject != principal:
        raise AccessDeniedError
    return decision.matched_binding_id


async def _load_bindings(
    connection: AsyncConnection, ids: Iterable[str], *, for_update: bool
) -> dict[str, AccessBinding]:
    # Fetch only the originally bound IDs, in deterministic lock order.
    table = ACCESS_BINDINGS_TABLE
    keys = sorted(set(ids))
    bindings: dict[str, AccessBinding] = {}
    for start in range(0, len(keys), _BINDINGS_PER_STATEMENT):
        batch = keys[start : start + _BINDINGS_PER_STATEMENT]
        statement = select(table).where(table.c.binding_id.in_(batch)).order_by(table.c.binding_id)
        if for_update:
            statement = statement.with_for_update()
        try:
            rows = (await connection.execute(statement)).mappings()
            bindings.update((row["binding_id"], _decode_binding(row)) for row in rows)
        except (SQLAlchemyError, ValueError, TypeError) as error:
            raise AccessUnavailableError() from error
    return bindings


def _check_bindings(
    bindings: Mapping[str, AccessBinding],
    principal: PrincipalRef,
    checks: tuple[_Check, ...],
    ids: tuple[str, ...],
) -> bool:
    # Revocations leave a durable row. Absent bindings may mean an incomplete restore.
    if not all(key in bindings for key in ids):
        raise AccessUnavailableError
    now = datetime.now(UTC)
    return all(
        bindings[key].subject == principal
        and bindings[key].active_at(now)
        and _binding_grants(bindings[key], action, resource)
        for key, (action, resource) in zip(ids, checks, strict=True)
    )


async def capture_authority(
    connection: AsyncConnection,
    source_scope_id: str,
    target_scope_id: str,
    *,
    access: AccessControlService,
    principal: PrincipalRef,
    context: AccessAuditContext,
    administrative: bool = False,
) -> bytes:
    """Authorize a new delivery in its write transaction, retaining the exact grants used."""
    if (
        type(access.provider) is not BuiltinAuthorizationProvider
        or not access.supports_read_snapshot(connection.engine)
        or not access.supports_write_transaction(connection.engine)
    ):
        raise AccessUnavailableError("sharing_authority_unavailable")
    bound = access.with_connection(connection)
    ids: tuple[str, str, str] | tuple[()] = ()
    if administrative:
        # For purge the source and target are the same Scope. Stop allows either administrator.
        actions = stop_checks(source_scope_id, target_scope_id)
        alternatives = actions[:1] if source_scope_id == target_scope_id else actions
        decisions = await bound.require_any(principal, alternatives, context=context)
        check, decision = next((c, d) for c, d in zip(alternatives, decisions, strict=True) if d.allowed)
        binding = _binding_id(decision, principal)
        bindings = await _load_bindings(connection, (binding,), for_update=True)
        if not _check_bindings(bindings, principal, (check,), (binding,)):
            raise AccessDeniedError
    else:
        checks = sharing_checks(source_scope_id, target_scope_id)
        admin, read, contribute = await bound.require_all(principal, checks, context=context)
        ids = (_binding_id(admin, principal), _binding_id(read, principal), _binding_id(contribute, principal))
        # The sharing service immediately rechecks these exact IDs under a lock before committing.
    return (
        _Grant(
            version=1,
            deployment_id=access.deployment_id,
            principal_type=principal.type,
            principal_id=principal.id,
            bindings=ids,
        )
        .model_dump_json()
        .encode()
    )


async def active_grants(
    connection: AsyncConnection, keys: set[_GrantKey], target_scope_id: str, *, for_update: bool
) -> set[_GrantKey]:
    """Batch binding I/O within this transaction. Each grant still has its own principal and checks."""
    policy: _SharingPolicy | None = connection.engine.get_execution_options().get("powercontext_source_sharing_policy")
    if policy is None:
        return {key for key in keys if key[1] is None}
    access = policy.access
    grants: dict[_GrantKey, _Grant] = {}
    for key in keys:
        if key[1] is None:
            continue
        grant = _Grant.decode(key[1])
        if access.deployment_id == grant.deployment_id and grant.bindings:
            grants[key] = grant
    if not grants:
        return set()
    if type(access.provider) is not BuiltinAuthorizationProvider or not access.supports_read_snapshot(
        connection.engine
    ):
        raise AccessUnavailableError("sharing_authority_unavailable")
    ids = (binding for grant in grants.values() for binding in grant.bindings)
    bindings = await _load_bindings(connection, ids, for_update=for_update)
    return {
        key
        for key, grant in grants.items()
        if _check_bindings(
            bindings,
            PrincipalRef(grant.principal_type, grant.principal_id),
            sharing_checks(key[0], target_scope_id),
            grant.bindings,
        )
    }


async def grant_active(
    connection: AsyncConnection,
    authority: bytes | None,
    source_scope_id: str,
    target_scope_id: str,
    *,
    delivery: bool = False,
    for_update: bool = False,
) -> bool:
    """A replacement grant cannot revive a reference."""
    key = (source_scope_id, authority)
    if key not in await active_grants(connection, {key}, target_scope_id, for_update=for_update or delivery):
        return False
    policy: _SharingPolicy | None = connection.engine.get_execution_options().get("powercontext_source_sharing_policy")
    if delivery and policy is not None:
        access = policy.access
        checks = sharing_checks(source_scope_id, target_scope_id)
        # A misconfigured worker must block the subscription, not terminate the user's grant.
        worker = policy.worker
        if worker is None:
            raise AccessUnavailableError("sharing_worker_unavailable")
        try:
            read, contribute = await access.with_connection(connection).require_all(
                worker, checks[1:], context=AccessAuditContext(transport="background", operation="share_source")
            )
            ids = (_binding_id(read, worker), _binding_id(contribute, worker))
        except AccessDeniedError as error:
            raise AccessUnavailableError("sharing_worker_unavailable") from error
        bindings = await _load_bindings(connection, ids, for_update=True)
        if not _check_bindings(bindings, worker, checks[1:], ids):
            raise AccessUnavailableError("sharing_worker_unavailable")
    return True
