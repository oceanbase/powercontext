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

"""Transaction hooks shared by built-in Scope processors.

The scheduler's request generation acknowledges an invocation, while each
processor remains responsible for deciding whether domain work remains.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError
from powercontext.builtin.persistence.processing_intents import (
    ArtifactProcessingIntentRepository,
    StoredArtifactProcessingIntent,
)
from powercontext.builtin.persistence.scope_ownership import read_managed_scope_ids
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment


class InvocationAlreadyHandled(Exception):
    """A duplicate invocation must finish without selecting any new input."""


async def require_unmanaged_scope(connection: AsyncConnection, scope_id: str) -> None:
    if await read_managed_scope_ids(connection, (scope_id,)):
        raise AccessDeniedError


class ScopeInvocation:
    """Bind every processor transaction to its claim and accepted request."""

    def __init__(
        self,
        assignment: ArtifactProcessingWorkAssignment,
        *,
        authorize_transaction: Callable[[AsyncConnection], Awaitable[None]] | None = None,
    ) -> None:
        self.assignment = assignment
        self.intents = ArtifactProcessingIntentRepository()
        self.dirty_generation: int | None = None
        self.authorize_transaction = authorize_transaction

    async def guard_claim(self, connection: AsyncConnection) -> StoredArtifactProcessingIntent:
        work = self.assignment
        try:
            # Locks the intent row and fails unless this invocation still holds its claim.
            intent = await self.intents.require_claim(connection, work.scope_id, work.binding_name, work.worker_id)
        except ArtifactProcessingClaimLostError:
            # Acknowledging ends the claim, so a replay of a handled invocation finds none. It has
            # nothing left to do, which is different from losing an unfinished invocation to a successor.
            handled = await self.intents.load(connection, work.scope_id, work.binding_name)
            if handled is not None and handled.handled_generation >= work.claimed_request_generation:
                raise InvocationAlreadyHandled from None
            raise
        if intent.requested_generation < work.claimed_request_generation:
            raise ValueError("processor invocation has no accepted request")  # noqa: TRY003
        if intent.handled_generation >= work.claimed_request_generation:
            raise InvocationAlreadyHandled
        return intent

    async def guard(self, connection: AsyncConnection) -> StoredArtifactProcessingIntent:
        intent = await self.guard_claim(connection)
        if self.authorize_transaction is None:
            await require_unmanaged_scope(connection, self.assignment.scope_id)
        else:
            await self.authorize_transaction(connection)
        return intent

    async def start(self, connection: AsyncConnection) -> StoredArtifactProcessingIntent:
        intent = await self.guard(connection)
        self.dirty_generation = intent.dirty_generation
        return intent

    async def complete(self, connection: AsyncConnection, *, remaining_work: bool, dream: bool = False) -> None:
        await self.guard(connection)
        work = self.assignment
        await self.intents.acknowledge(
            connection,
            work.scope_id,
            work.binding_name,
            work.claimed_request_generation,
            clean_generation=None if remaining_work else self.dirty_generation,
            dream=dream,
            # Success ends the claim and the stored report in the statement that acknowledges.
            claim_token=work.worker_id,
        )

    async def complete_denied(self, connection: AsyncConnection, *, remaining_work: bool, dream: bool = False) -> None:
        """Acknowledge an invocation after recording terminal access-denied failure under the active claim."""
        await self.guard_claim(connection)
        work = self.assignment
        await self.intents.acknowledge(
            connection,
            work.scope_id,
            work.binding_name,
            work.claimed_request_generation,
            clean_generation=None if remaining_work else self.dirty_generation,
            dream=dream,
            claim_token=work.worker_id,
        )
