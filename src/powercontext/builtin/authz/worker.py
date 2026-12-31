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

"""Reconstruct the Server's authorization inside a processing child.

Runtime-only SDK users do not import or require this adapter. The serialized
identity is resolved from trusted deployment settings, never from model output.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.keys import bounded_idempotency_key
from powercontext.builtin.authz.models import AccessAction, CandidateOwnerAttestation, PrincipalRef, ResourceRef
from powercontext.builtin.authz.repository import RelationalAccessRepository
from powercontext.builtin.authz.service import AccessAuditContext, AccessControlService, BuiltinAuthorizationProvider
from powercontext.builtin.persistence.database import AsyncDatabase


class HostSecuritySpec(BaseModel):
    """Authorization reconstructed for requests whose identity is supplied by Server."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["builtin"] = "builtin"
    deployment_id: str
    static_scope_principal: PrincipalRef | None = Field(default=None, repr=False)


def build_host_access(security: dict[str, Any] | None, database: AsyncDatabase) -> AccessControlService | None:
    if security is None:
        return None
    spec = HostSecuritySpec.model_validate(security)
    repository = RelationalAccessRepository(database)
    return AccessControlService(
        BuiltinAuthorizationProvider(repository, deployment_id=spec.deployment_id),
        relationships=repository,
        audit=repository,
        deployment_id=spec.deployment_id,
        static_scope_principal=spec.static_scope_principal,
    )


class WorkerSecuritySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["builtin"] = "builtin"
    principal: PrincipalRef = Field(repr=False)
    deployment_id: str
    static_preset: bool = False


class WorkerSecurity:
    def __init__(self, access: AccessControlService, principal: PrincipalRef) -> None:
        self.access = access
        self.principal = principal
        self.context = AccessAuditContext(transport="background", operation="artifact_processing")
        self._contributor_binding_id: str | None = None

    async def authorize_scope(self, scope_id: str) -> None:
        await self._authorize_scope(self.access, scope_id)

    async def _authorize_scope(self, access: AccessControlService, scope_id: str) -> None:
        await access.bootstrap_static_scope(self.principal, scope_id, context=self.context)
        # Only give the transaction-local provider a lookup hint. The final guard
        # may run under the owner publication lock; avoid scanning all grants there.
        if type(access.provider) is BuiltinAuthorizationProvider and access.provider is not self.access.provider:
            access.provider.scope_contribution_hint = self._contributor_binding_id
        decision = await access.require(
            self.principal, AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(scope_id), context=self.context
        )
        self._contributor_binding_id = decision.matched_binding_id

    async def authorize_transaction(self, connection: AsyncConnection, scope_id: str) -> None:
        await self._authorize_scope(self.access.with_connection(connection), scope_id)

    async def experience_commit(self, connection: AsyncConnection, candidates: Sequence[Any], *, scope_id: str) -> None:
        bound = self.access.with_connection(connection)
        await bound.attest_candidate_owners(
            tuple(
                CandidateOwnerAttestation(
                    scope_id=scope_id,
                    candidate_id=candidate.candidate_id,
                    family="experience",
                    proposed_owner=self.principal,
                    target=None,
                    idempotency_key=bounded_idempotency_key(
                        "background-candidate-owner", scope_id, candidate.candidate_id
                    ),
                )
                for candidate in candidates
            )
        )

    async def automatic_reviewer(self, connection, scope_id, candidate):
        from powercontext.builtin.authz.dream import evidence_resource
        from powercontext.builtin.authz.errors import AccessUnavailableError

        bound = self.access.with_connection(connection)
        context = AccessAuditContext(transport="background", operation="auto_approve_candidate")
        scope = ResourceRef.scope(scope_id)
        await bound.require(self.principal, AccessAction.SCOPE_REVIEW, scope, context=context)
        owner = await bound.candidate_owner(scope_id, candidate.candidate_id)
        if owner is None:
            raise AccessUnavailableError("artifact_owner_pending")

        async def authorize(ref):
            resource = evidence_resource(scope_id, ref)
            action = AccessAction.SCOPE_READ if resource == scope else AccessAction.ARTIFACT_READ
            await bound.require(self.principal, action, resource, context=context)

        return owner.proposed_owner, authorize

    async def record_approved_owner(self, connection, scope_id, candidate, owner):
        result = candidate.result_artifact
        await self.access.with_connection(connection).establish_artifact_owner(
            ResourceRef.artifact(scope_id, family=result.family, artifact_id=result.artifact_id),
            owner,
            idempotency_key=bounded_idempotency_key("candidate-artifact-owner", scope_id, candidate.candidate_id),
            context=AccessAuditContext(transport="background", operation="auto_approve_candidate"),
        )

    async def authorize_profile(self, scope_id: str, current: Any) -> None:
        if current is not None:
            await self.access.require(
                self.principal,
                AccessAction.ARTIFACT_WRITE,
                ResourceRef.artifact(scope_id, family="profile", artifact_id="profile"),
                context=self.context,
            )

    async def authorize_profile_commit(self, connection: AsyncConnection, current: Any, *, scope_id: str) -> None:
        if current is not None:
            await self.access.with_connection(connection).require(
                self.principal,
                AccessAction.ARTIFACT_WRITE,
                ResourceRef.artifact(scope_id, family="profile", artifact_id="profile"),
                context=self.context,
            )

    async def profile_commit(
        self, connection: AsyncConnection, artifact: Any, candidate: Any, *, scope_id: str
    ) -> None:
        bound = self.access.with_connection(connection)
        resource = ResourceRef.artifact(scope_id, family="profile", artifact_id="profile")
        if artifact is not None:
            if await bound.artifact_owner(resource) is None:
                await bound.establish_artifact_owner(
                    resource,
                    self.principal,
                    idempotency_key=bounded_idempotency_key("profile-owner", scope_id),
                    context=self.context,
                )
            else:
                await bound.require(self.principal, AccessAction.ARTIFACT_WRITE, resource, context=self.context)
        if candidate is not None:
            if candidate.target is not None:
                await bound.require(self.principal, AccessAction.ARTIFACT_WRITE, resource, context=self.context)
            await bound.attest_candidate_owner(
                scope_id=scope_id,
                candidate_id=candidate.candidate_id,
                family="profile",
                proposed_owner=self.principal,
                target=None if candidate.target is None else resource,
                idempotency_key=bounded_idempotency_key("candidate-owner", scope_id, candidate.candidate_id),
            )

    async def topic_commit(self, connection: AsyncConnection, scope_id: str, _operations: Sequence[Any]) -> None:
        """Authorize one Scope-owned Topic Memory publication.

        Topic Memory is shared Scope knowledge: it registers no Artifact Family
        Access Profile and carries no per-topic owner, so its publications are
        authorized by Scope authority alone. The batch is accepted unchanged.
        """
        await self._authorize_scope(self.access.with_connection(connection), scope_id)


@asynccontextmanager
async def open_worker_security(
    security: dict[str, Any] | None, database: AsyncDatabase
) -> AsyncIterator[WorkerSecurity | None]:
    if security is None:
        yield None
        return
    spec = WorkerSecuritySpec.model_validate(security)
    repository = RelationalAccessRepository(database)
    access = AccessControlService(
        BuiltinAuthorizationProvider(repository, deployment_id=spec.deployment_id),
        relationships=repository,
        audit=repository,
        deployment_id=spec.deployment_id,
        static_scope_principal=spec.principal if spec.static_preset else None,
    )
    yield WorkerSecurity(access, spec.principal)
