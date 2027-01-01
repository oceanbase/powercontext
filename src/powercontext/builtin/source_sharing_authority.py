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

"""Authorize delivery in its transaction. Only subscription revisions retain grants for later use."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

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


async def _lock_bindings(connection: AsyncConnection, ids: tuple[str, ...]) -> dict[str, AccessBinding]:
    # Each delivery checks at most three bindings. Lock in deterministic order against revocation.
    table = ACCESS_BINDINGS_TABLE
    statement = select(table).where(table.c.binding_id.in_(ids)).order_by(table.c.binding_id).with_for_update()
    try:
        rows = (await connection.execute(statement)).mappings()
        return {row["binding_id"]: _decode_binding(row) for row in rows}
    except (SQLAlchemyError, ValueError, TypeError) as error:
        raise AccessUnavailableError() from error


def _check_bindings(
    bindings: Mapping[str, AccessBinding],
    principal: PrincipalRef,
    checks: tuple[_Check, ...],
    ids: tuple[str, ...],
) -> bool:
    # Archives preserve grant IDs but omit access bindings. A successful lookup missing an
    # original ID is final for this grant. Lookup failures still raise in _lock_bindings.
    now = datetime.now(UTC)
    return all(
        key in bindings
        and bindings[key].subject == principal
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
    """Capture the grants for a delivery or subscription change in its write transaction."""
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
        # Only direct grants can be locked. A group grant could otherwise mask a
        # direct grant on either Scope, even within a single policy decision.
        if context.subject_groups:
            context = replace(context, subject_groups=())
        decisions = await bound.require_any(principal, alternatives, context=context)
        check, decision = next((c, d) for c, d in zip(alternatives, decisions, strict=True) if d.allowed)
        binding = _binding_id(decision, principal)
        bindings = await _lock_bindings(connection, (binding,))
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


@dataclass(frozen=True, slots=True, repr=False)
class DeliveryPolicy:
    """Only the sharing service needs to check the publisher and delivery worker."""

    access: AccessControlService | None = None
    worker: PrincipalRef | None = None

    async def grant_active(
        self,
        connection: AsyncConnection,
        authority: bytes | None,
        source_scope_id: str,
        target_scope_id: str,
        *,
        background: bool = False,
    ) -> bool:
        """Lock the exact delivery grant. A new binding cannot resume an old subscription."""
        access = self.access
        if access is None:
            return authority is None
        if authority is None:
            return False
        grant = _Grant.decode(authority)
        if access.deployment_id != grant.deployment_id or not grant.bindings:
            return False
        if type(access.provider) is not BuiltinAuthorizationProvider or not access.supports_read_snapshot(
            connection.engine
        ):
            raise AccessUnavailableError("sharing_authority_unavailable")
        checks = sharing_checks(source_scope_id, target_scope_id)
        principal = PrincipalRef(grant.principal_type, grant.principal_id)
        bindings = await _lock_bindings(connection, grant.bindings)
        if not _check_bindings(bindings, principal, checks, grant.bindings):
            return False
        if background:
            # A misconfigured worker must block the subscription, not terminate the user's grant.
            worker = self.worker
            if worker is None:
                raise AccessUnavailableError("sharing_worker_unavailable")
            try:
                read, contribute = await access.with_connection(connection).require_all(
                    worker,
                    checks[1:],
                    context=AccessAuditContext(transport="background", operation="subscribe_sources"),
                )
                ids = (_binding_id(read, worker), _binding_id(contribute, worker))
            except AccessDeniedError as error:
                raise AccessUnavailableError("sharing_worker_unavailable") from error
            bindings = await _lock_bindings(connection, ids)
            if not _check_bindings(bindings, worker, checks[1:], ids):
                raise AccessUnavailableError("sharing_worker_unavailable")
        return True
