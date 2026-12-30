# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hold the claim that a node records on an intent row before it starts a Worker."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.memory.canonical import canonical_json
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_INTENTS_TABLE, SCOPES_TABLE, SHARED_TABLES

# Built-in bindings check the Scope processing switch during both discovery and claim.
SUPERVISOR_TABLES = (*SHARED_TABLES, SCOPES_TABLE)


async def claim_intent(connection: AsyncConnection, scope_id: str, binding_name: str, worker_id: str) -> None:
    """Claim an existing intent row for ``worker_id``, as the consuming node does."""

    await ArtifactProcessingIntentRepository().claim(
        connection, scope_id, binding_name, worker_id, await database_utc_now(connection) + timedelta(hours=1)
    )


async def hold_claim(connection: AsyncConnection, scope_id: str, binding_name: str, worker_id: str) -> None:
    """Register the intent row if it is missing and claim it, without accepting or marking any work."""

    await ArtifactProcessingIntentRepository().ensure(connection, scope_id, binding_name)
    await claim_intent(connection, scope_id, binding_name, worker_id)


async def age_report(connection: AsyncConnection, scope_id: str, binding_name: str, seconds: float) -> None:
    """Move the stored report into the past, as if ``seconds`` had elapsed since it was written.

    Backoff is computed from the database clock, so tests make a retry due by
    ageing the report instead of waiting or replacing the clock.
    """

    intents = ArtifactProcessingIntentRepository()
    row = await intents.schedule(connection, scope_id, binding_name, for_update=True)
    assert row is not None and row.report is not None
    field = "blocked_at" if row.report.category == "blocked" else "failed_at"
    report = row.report.model_copy(update={field: row.report.reported_at - timedelta(seconds=seconds)})
    table = ARTIFACT_PROCESSING_INTENTS_TABLE
    await connection.execute(
        update(table)
        .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
        .values(last_report=canonical_json(report.model_dump(mode="json")))
    )


async def expire_claim(connection: AsyncConnection, scope_id: str, binding_name: str) -> None:
    """Let the claim on an intent row run out without ending it, as when its node died."""

    table = ARTIFACT_PROCESSING_INTENTS_TABLE
    await connection.execute(
        update(table)
        .where(table.c.scope_id == scope_id, table.c.binding_name == binding_name)
        .values(claim_expires_at=await database_utc_now(connection) - timedelta(seconds=1))
    )
