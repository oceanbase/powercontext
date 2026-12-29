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

"""Request and scheduler authorization for Profile publication."""

from __future__ import annotations

from contextlib import nullcontext

from powercontext.builtin.authz import (
    AccessAction,
    AccessAuditContext,
    AccessControlService,
    AccessIdentityRequiredError,
    PrincipalRef,
    ResourceRef,
    bounded_idempotency_key,
)
from powercontext.builtin.authz.owner_recovery import owner_write_access


class ProfileWriteAccess:
    """Check the selected head again before committing a snapshot, receipt or cursor."""

    def __init__(
        self,
        access: AccessControlService | None,
        principal: PrincipalRef | None,
        scope_id: str,
        context: AccessAuditContext,
        *,
        initial_sources: bool = False,
    ):
        self.access = access
        self.principal = principal
        self.scope_id = scope_id
        self.context = context
        self.resource = ResourceRef.artifact(scope_id, family="profile", artifact_id="profile")
        self.scope = ResourceRef.scope(scope_id)
        self.initial_sources = initial_sources

    def decision_audit(self):
        # A denied check raises inside the Profile transaction. Keep its audit
        # until rollback releases the writer, without deferring the decision.
        return nullcontext() if self.access is None else self.access.defer_decision_audit()

    async def authorize_snapshot(self, current):
        if self.access is not None and current is not None:
            await self.access.require(self.principal, AccessAction.ARTIFACT_WRITE, self.resource, context=self.context)
            await self.access.flush_deferred_decision_audit()

    async def _authorize_commit(self, connection, checks):
        if self.access is None:
            return
        # A second local connection cannot append audit events while SQLite
        # holds the writer. External stores retain their own policy and audit.
        access = (
            self.access.with_connection(connection)
            if self.access.supports_write_transaction(connection.engine)
            else self.access.for_read(connection)
        )
        for action, resource in checks:
            await access.require(self.principal, action, resource, context=self.context)
        # Persist successful decisions before allowing any publication.
        await access.flush_deferred_decision_audit()

    async def authorize_flush(self, connection, current):
        checks = [(AccessAction.SCOPE_CONTRIBUTE, self.scope)]
        if self.initial_sources:
            checks.append((AccessAction.SCOPE_READ, self.scope))
        if current is not None:
            checks.append((AccessAction.ARTIFACT_WRITE, self.resource))
        await self._authorize_commit(connection, checks)

    async def authorize_patch(self, connection, current):
        write = (
            (AccessAction.SCOPE_CONTRIBUTE, self.scope)
            if current is None
            else (AccessAction.ARTIFACT_WRITE, self.resource)
        )
        await self._authorize_commit(connection, ((AccessAction.ARTIFACT_READ, self.resource), write))

    async def on_commit(self, connection, artifact, candidate):
        if self.access is None:
            return
        if self.principal is None:
            raise AccessIdentityRequiredError
        bound = owner_write_access(self.access, connection)
        if artifact is not None and await bound.artifact_owner(self.resource) is None:
            await bound.establish_artifact_owner(
                self.resource,
                self.principal,
                idempotency_key=bounded_idempotency_key("profile-owner", self.scope_id),
                context=self.context,
            )
        if candidate is not None:
            await bound.attest_candidate_owner(
                scope_id=self.scope_id,
                candidate_id=candidate.candidate_id,
                family="profile",
                proposed_owner=self.principal,
                target=None if candidate.target is None else self.resource,
                idempotency_key=bounded_idempotency_key("candidate-owner", self.scope_id, candidate.candidate_id),
            )
