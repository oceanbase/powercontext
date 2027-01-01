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

"""Read durable processing progress and the scheduling state stored on intent rows.

Claims, failures and blocks live on the intent row, so every node reads the
same scheduling state. Only how long a Worker has been running is known to
the process that started it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.processing_intents import BlockedReport, stored_schedule
from powercontext.builtin.persistence.supervision import database_utc_now
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_INTENTS_TABLE
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.runtime.processing_schedule import next_attempt_at
from powercontext.builtin.statistics.models import ProcessingObservation

if TYPE_CHECKING:
    from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingSupervisors


def project_processing_observation(
    row: Mapping[Any, Any], family: str | None, observed_at: datetime
) -> ProcessingObservation:
    requested, handled = row["requested_generation"], row["handled_generation"]
    dirty, clean = row["dirty_generation"], row["clean_generation"]
    return ProcessingObservation(
        binding=row["binding_name"],
        family=family,
        state="pending" if requested > handled else "dirty" if dirty > clean else "acknowledged" if handled else "idle",
        observed_at=observed_at,
        requested_generation=requested,
        handled_generation=handled,
        dirty_generation=dirty,
        clean_generation=clean,
    )


def schedule_observation(
    row: Mapping[Any, Any],
    family: str | None,
    now: datetime,
    observed_at: datetime,
    local: Iterable[ProcessingObservation] = (),
    *,
    supervisors: ArtifactProcessingSupervisors | None = None,
) -> ProcessingObservation:
    """Project the scheduling state of one intent row. Every node gives the same answer.

    ``now`` is the database clock that claims and reports are written with; it
    only affects what is shown, never what runs. ``local`` are this process's
    samples for the Scope: they add when the pending request was first seen
    and, for a Worker this process started, how long it has been running.
    """

    schedule = stored_schedule(row)
    report = schedule.report
    claimed = (
        schedule.claim_token is not None and schedule.claim_expires_at is not None and schedule.claim_expires_at > now
    )
    next_check = None
    if report is not None:
        deadline = (
            supervisors.next_attempt_at(schedule)
            if supervisors is not None
            else next_attempt_at(report, schedule.scope_id)
        )
        next_check = max(0.0, (deadline - now).total_seconds())
    if claimed:
        state, reason = "running", "executing"
    elif report is not None and report.category == "failure" and next_check:
        state, reason = "retry_wait", "retry_backoff"
    elif report is not None and report.category == "blocked":
        state, reason = "blocked", "policy_block"
    elif schedule.requested_generation > schedule.handled_generation:
        state, reason = "queued", "waiting_dispatch"
    elif row["dirty_generation"] > row["clean_generation"]:
        state, reason = "dirty", "idle"
    else:
        state, reason = "idle", "idle"
    # The holder of a claim has passed the block check, so the stored block no longer applies.
    block_code = report.block_code if isinstance(report, BlockedReport) and state == "blocked" else None
    # Custom adapters must not expose arbitrary provider messages through this field.
    if block_code is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", block_code) is None:
        block_code = None
    # A block keeps the unresolved failure it replaced.
    failure = report.failure if isinstance(report, BlockedReport) else report
    samples = [item for item in local if item.binding == schedule.binding_name]
    worker = next((item for item in samples if claimed and item.worker_id == schedule.claim_token), None)
    return ProcessingObservation(
        binding=schedule.binding_name,
        family=family,
        state=state,
        reason=reason,
        observed_at=observed_at,
        scheduler_observed=True,
        pending_since=next((item.pending_since for item in samples if item.pending_since is not None), None),
        running_seconds=None if worker is None else worker.running_seconds,
        next_check_seconds=next_check if state in {"retry_wait", "blocked"} else None,
        worker_id=schedule.claim_token if claimed else None,
        attempt_generation=None if worker is None else worker.attempt_generation,
        retry_failures=None if report is None else report.failures,
        block_code=block_code,
        last_error_code=None if failure is None else failure.error_code,
        last_error_stage=None if failure is None else failure.stage,
        last_error_at=None if failure is None else failure.failed_at.replace(tzinfo=UTC),
        last_error_worker_id=None if failure is None else failure.worker_id,
        last_error_trace_id=None if failure is None else failure.trace_id,
    )


def merge_processing_observation(
    durable: ProcessingObservation | None, local: ProcessingObservation
) -> ProcessingObservation:
    if durable is None:
        return local
    updates = local.model_dump(
        exclude={
            "requested_generation",
            "handled_generation",
            "dirty_generation",
            "clean_generation",
        }
    )
    if local.state == "idle":
        updates["state"] = durable.state
        if durable.state == "pending":
            updates["reason"] = "waiting_dispatch"
            updates["next_check_seconds"] = None
        elif durable.state in {"idle", "acknowledged"}:
            updates["reason"] = "idle"
    return durable.model_copy(update=updates)


async def observe_processing(
    database: AsyncDatabase,
    scope_ids: tuple[str, ...],
    supervisors: ArtifactProcessingSupervisors | None,
) -> dict[str, tuple[ProcessingObservation, ...]]:
    """Read only selected Scopes; counters prove acknowledgement, never artifact creation.

    A process that runs background processing also reports the scheduling state
    stored on the same rows, whichever node runs the work.
    """
    if not scope_ids:
        return {}
    table = ARTIFACT_PROCESSING_INTENTS_TABLE
    async with database.transaction() as connection:
        rows = (await connection.execute(select(table).where(table.c.scope_id.in_(scope_ids)))).mappings().all()
        now = await database_utc_now(connection)
    observed_at = datetime.now(UTC)
    values: dict[str, dict[str, ProcessingObservation]] = {scope: {} for scope in scope_ids}
    families = {binding: family for family, binding in FAMILY_BINDINGS.items()}
    families[TOPIC_MEMORY_SOURCE_WINDOW_BINDING] = "topic-memory"
    if supervisors is not None:
        # Plugin bindings are known by the Family they were registered with.
        families.update(supervisors.binding_families)
    local = {scope: () if supervisors is None else supervisors.observe_scope(scope) for scope in scope_ids}
    for row in rows:
        binding = row["binding_name"]
        family = families.get(binding)
        durable = project_processing_observation(row, family, observed_at)
        if supervisors is not None:
            durable = merge_processing_observation(
                durable,
                schedule_observation(row, family, now, observed_at, local[row["scope_id"]], supervisors=supervisors),
            )
        values[row["scope_id"]][binding] = durable
    return {scope: tuple(rows[key] for key in sorted(rows)) for scope, rows in values.items()}
