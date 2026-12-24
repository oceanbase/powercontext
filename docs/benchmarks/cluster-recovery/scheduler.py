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

"""Measure Supervisor dispatch past held claims on an isolated OceanBase database."""

from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from datetime import timedelta
from importlib.util import find_spec
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy import event, insert
from sqlalchemy.engine import make_url
from typing_extensions import override

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_LEASES_TABLE,
    ARTIFACT_PROCESSING_QUEUE_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
)
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkerCompletion
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue

VERSION = "candidate" if find_spec("powercontext.builtin.runtime.recovery") else "master"
CAPACITY = int(os.getenv("CAPACITY", "100"))
SCOPES = int(os.getenv("SCOPES", "100000"))
TABLES = (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_LEASES_TABLE,
    ARTIFACT_PROCESSING_QUEUE_TABLE,
    ARTIFACT_PROCESSING_BINDING_STATES_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
)


class Intents(ArtifactProcessingIntentRepository):
    def __init__(self, done):
        self.done = done
        self.pages = self.rows = 0

    @override
    async def scan_schedule(self, *args, **kwargs):
        page = await super().scan_schedule(*args, **kwargs)
        self.pages += 1
        self.rows += len(page)
        # On the final page let any eligible row reach the queue, claim and acknowledgement.
        if self.pages == 1000 and self.rows < SCOPES:
            self.done.set()
        return page


class Leases(ArtifactProcessingLeaseRepository):
    def __init__(self):
        self.renew_ms = []

    @override
    async def renew(self, *args, **kwargs):
        start = perf_counter()
        try:
            return await super().renew(*args, **kwargs)
        finally:
            self.renew_ms.append(round(1000 * (perf_counter() - start), 2))


class Worker:
    """A single slot that records dispatch and commits only an acknowledgement."""

    def __init__(self, database):
        self.database = database
        self.started = None

    async def start(self, assignment):
        assert self.started is None and assignment.scope_id == f"s{SCOPES - 1:06d}"
        self.started = perf_counter()
        self.assignment = assignment
        return self

    async def wait(self):
        work = self.assignment
        async with self.database.transaction() as connection:
            await ArtifactProcessingIntentRepository().acknowledge(
                connection,
                work.scope_id,
                work.binding_name,
                work.claimed_request_generation,
                claim_token=work.worker_id,
            )
        return ArtifactProcessingWorkerCompletion()

    async def terminate(self):
        pass


async def seed(database):
    assert CAPACITY in (1, 100) and 0 < SCOPES <= 100000
    async with database.transaction() as connection:
        now = await database_utc_now(connection)
        expiry = now + timedelta(days=1)
        # Begin with an expired term as on repeated scans of the same deployment.
        await connection.execute(
            insert(ARTIFACT_PROCESSING_LEASES_TABLE).values(
                supervisor_group="global",
                holder_id=str(uuid4()),
                supervisor_generation=1,
                lease_expires_at=now - timedelta(days=1),
            )
        )
    for start in range(0, SCOPES, 1000):
        rows = [
            {
                "binding_name": "foo",
                "scope_id": f"s{i:06d}",
                "pending_sequence": i + 1,
                "dirty_generation": 1,
                "requested_generation": 1,
                "is_dirty": True,
                "is_requested": True,
                "claim_token": "held" if i < SCOPES - 1 else None,
                "claim_expires_at": expiry if i < SCOPES - 1 else None,
            }
            for i in range(start, min(start + 1000, SCOPES))
        ]
        async with database.transaction() as connection:
            await connection.execute(insert(ARTIFACT_PROCESSING_INTENTS_TABLE).values(rows))
    async with database.transaction() as connection:
        await connection.execute(insert(ARTIFACT_PROCESSING_SEQUENCES_TABLE).values(singleton=1, sequence=SCOPES))


async def measure(database):
    done = asyncio.Event()
    intents, leases, worker = Intents(done), Leases(), Worker(database)
    sql = Counter()
    lock_sql_ms = []

    @event.listens_for(database.engine.sync_engine, "before_cursor_execute")
    def before(conn, cursor, statement, params, context, many):
        locking = "FOR UPDATE" in statement
        if locking:
            context.lock_start = perf_counter()
        # Count statements through dispatch. Time locking statements through the ACK.
        if worker.started is None:
            sql[statement.partition(" ")[0].upper()] += 1
            sql["locking"] += int(locking)
            sql["lease_ops"] += int(ARTIFACT_PROCESSING_LEASES_TABLE.name in statement)

    @event.listens_for(database.engine.sync_engine, "after_cursor_execute")
    def after(conn, cursor, statement, params, context, many):
        if hasattr(context, "lock_start"):
            # Full statement latency including network and execution, not just lock wait.
            lock_sql_ms.append(round(1000 * (perf_counter() - context.lock_start), 2))

    if directory := os.getenv("PAIR_DIR"):
        marker = Path(directory) / VERSION
        peer = marker.with_name("master" if VERSION == "candidate" else "candidate")
        await asyncio.to_thread(marker.touch, exist_ok=False)
        async with asyncio.timeout(180):
            while not await asyncio.to_thread(peer.exists):  # noqa: ASYNC110 - independent benchmark processes
                await asyncio.sleep(0.005)

    start = perf_counter()
    async with (
        asyncio.timeout(300),
        ArtifactProcessingSupervisor(
            database=database,
            bindings=(ArtifactProcessingBinding("foo", "memory", worker),),
            lease_mode="oceanbase",
            queue=DatabaseArtifactProcessingQueue(database),
            queue_limit=CAPACITY,
            leases=leases,
            intents=intents,
            processing_observer=lambda *_: done.set(),
            scan_interval_seconds=1,
            pop_interval_seconds=1,
            discovery_page_size=100,
            discovery_page_delay_seconds=0.01,
        ) as supervisor,
    ):
        await done.wait()
        wall = (worker.started or perf_counter()) - start
        status = supervisor.family_status["memory"]
        assert not status["failed"] and not status["timeouts"] and intents.pages <= 1000
        assert status["completed"] == int(intents.rows == SCOPES)
        return {
            "series": "scheduler_paired" if directory else "scheduler_sequential",
            "version": "Candidate" if VERSION == "candidate" else "Base",
            "scopes": SCOPES,
            "limit": CAPACITY,
            "pages": intents.pages,
            "rows": intents.rows,
            "starts": int(worker.started is not None),
            "completed": status["completed"],
            "wall_s": round(wall, 3),
            "sql": dict(sql),
            "renew_ms": list(leases.renew_ms),
            "lock_sql_ms": list(lock_sql_ms),
        }


async def main():
    url = make_url(os.environ["POWERCONTEXT_TEST_OCEANBASE_URL"])
    name = "pc_scheduler_" + uuid4().hex

    def config(url):
        return OceanBaseConfig(url=SecretStr(url.render_as_string(hide_password=False)))

    async with OceanBaseProfile.open(config(url), tables=()) as admin:
        async with admin.database.transaction() as connection:
            await connection.exec_driver_sql(f"CREATE DATABASE {name}")
        try:
            async with OceanBaseProfile.open(config(url.set(database=name)), tables=TABLES) as profile:
                await seed(profile.database)
                result = await measure(profile.database)
        finally:
            async with admin.database.transaction() as connection:
                await connection.exec_driver_sql(f"DROP DATABASE {name}")
    print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(main())
