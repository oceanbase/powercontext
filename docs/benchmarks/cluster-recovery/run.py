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

"""Run on a disposable OceanBase tenant with CREATE DATABASE privileges."""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import threading
from collections import Counter
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from time import perf_counter as clock
from types import SimpleNamespace
from uuid import uuid4

import httpx2
from openai import AsyncOpenAI
from pydantic import AnyHttpUrl, SecretStr
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from sqlalchemy import event, func, insert, select
from sqlalchemy.engine import make_url
from typing_extensions import override

from powercontext.builtin.inference.pydantic_ai import PydanticAIStructuredGenerator
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository, database_utc_now
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE as intents,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_LEASES_TABLE as leases,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_QUEUE_TABLE as queue,
)
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import QueuedScope

CANDIDATE = find_spec("powercontext.builtin.runtime.recovery") is not None
BINDING = "memory-source-window"
COUNT = int(os.getenv("SCOPES", "100000"))
SAMPLES = 128
NODES = 3


@dataclass
class Value:
    value: str


class Fixture(ThreadingHTTPServer):
    sent: list[float]
    down = False


class Handler(BaseHTTPRequestHandler):
    server: Fixture

    @override
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        started = clock()
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.sent.append(started)
        response = {
            "id": "fixed",
            "created": 1,
            "object": "chat.completion",
            "model": "fixture",
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"value":"ok"}'}}
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        }
        down = self.server.down
        if down:
            response = {"error": {"code": "deployment_unavailable", "scope": "deployment"}}
        b = json.dumps(response).encode()
        self.send_response(503 if down else 200)
        if down:
            self.send_header("Retry-After", "60")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


def p95(values):
    return round(1000 * statistics.quantiles(values, n=100, method="inclusive")[94], 3) if len(values) > 1 else 0


async def outage_test(db, server, generator, repo, managed, controllers, counts):
    """A known mandatory dependency, a real HTTP error and no synthetic time shifts."""
    from powercontext.builtin.inference.recovery import DependencyInterrupted

    server.down = True
    try:
        async with managed(0):
            await generator.generate(Value("fail"))
    except DependencyInterrupted as exc:
        assert exc.reason == "shared"
    else:
        raise AssertionError("expected shared outage")  # noqa: TRY003
    server.down = False
    start = clock()
    async with db.transaction() as conn:
        deadline = await conn.scalar(select(leases.c.lease_expires_at).where(leases.c.recovery_state.is_not(None)))
        now = await database_utc_now(conn)
    due = clock() + (deadline - now).total_seconds()

    def available():
        return [
            i
            for i, c in enumerate(controllers)
            if not c.processing_recovery.blocked("memory", local=False, capability="generation")
        ]

    async with asyncio.timeout(5):
        while available():  # noqa: ASYNC110 - sample cache visibility without forcing refresh
            await asyncio.sleep(0.01)
    result = {"propagation_ms": round((clock() - start) * 1000, 3)}
    server.sent.clear()
    counts.clear()
    start = clock()
    offset = skipped = 0
    while offset < COUNT:
        async with db.transaction() as conn:
            rows = await repo.scan_schedule(conn, BINDING, after_sequence=offset, limit=100, upper_sequence=COUNT)
        for _row in rows:
            skipped += int(controllers[0].processing_recovery.blocked("memory", local=False, capability="generation"))
        offset = rows[-1].pending_sequence
    assert skipped == COUNT and not server.sent
    result.update(skipped=skipped, scan_s=round(clock() - start, 3), scan_sql=dict(counts))
    async with asyncio.timeout(90):
        while not (candidates := available()):  # noqa: ASYNC110 - sample cache visibility without forcing refresh
            await asyncio.sleep(0.01)
        assert not server.sent
        async with managed(candidates[0]):
            response = await generator.generate(Value("trial"))
            assert response.output.value == "ok"
        assert len(server.sent) == 1
        result["trial_after_deadline_ms"] = round(1000 * (server.sent[0] - due), 3)
        while len(available()) < NODES:  # noqa: ASYNC110 - sample cache visibility without forcing refresh
            await asyncio.sleep(0.01)
        result["all_available_after_deadline_ms"] = round(1000 * (clock() - due), 3)
    print("outage", result, flush=True)
    return result


async def database_test(db, endpoint, server, stack):  # noqa: C901 - one measured database lifetime
    counts = Counter()
    timings = []
    renewals = []

    def before(conn, cursor, sql, parameters, ctx, many):
        ctx.started = clock()
        counts["total"] += 1
        if "pc_artifact_processing_leases" in sql and " IN (" in sql:
            counts["refresh"] += 1
        if "pc_artifact_processing_leases" in sql:
            counts["lease"] += 1

    def after(conn, cursor, sql, parameters, ctx, many):
        if "FOR UPDATE" in sql:
            timings.append(clock() - ctx.started)

    def scope(i):
        return "scope-" + str(i).zfill(6)

    async with db.transaction() as conn:
        version = await conn.scalar(select(func.version()))
    assert "oceanbase" in version.lower()
    for i in range(0, COUNT, 1000):
        rows = [
            {
                "binding_name": BINDING,
                "scope_id": scope(j),
                "pending_sequence": j,
                "dirty_generation": 1,
                "requested_generation": 1,
                "is_requested": True,
                "is_dirty": True,
            }
            for j in range(i + 1, min(COUNT, i + 1000) + 1)
        ]
        async with db.transaction() as conn:
            await conn.execute(insert(intents).values(rows))
    print("seeded", COUNT, flush=True)
    repo = ArtifactProcessingIntentRepository()
    lease_repo = ArtifactProcessingLeaseRepository()
    q = DatabaseArtifactProcessingQueue(db)
    async with db.transaction() as conn:
        lease = await lease_repo.try_acquire(conn, str(uuid4()), 60)
    assert lease is not None
    fence = lease.fence("oceanbase")
    controllers = []
    if CANDIDATE:
        from powercontext.builtin.inference.recovery import processing_calls
        from powercontext.builtin.runtime.recovery import RecoveryController

        config = BuiltinConfig(
            inference=InferenceConfig(generation_model="openai-chat:fixture", generation_base_url=AnyHttpUrl(endpoint))
        )
        for _ in range(NODES):
            control = await stack.enter_async_context(RecoveryController(db, config))
            controllers.append(SimpleNamespace(processing_recovery=control))
    sdk = await stack.enter_async_context(
        AsyncOpenAI(
            base_url=endpoint, api_key="fixture", max_retries=0, http_client=httpx2.AsyncClient(trust_env=False)
        )
    )
    generator = PydanticAIStructuredGenerator(
        model=OpenAIChatModel("fixture", provider=OpenAIProvider(openai_client=sdk)),
        instructions="Return a value.",
        input_type=Value,
        output_type=Value,
    )

    def managed(i):
        return processing_calls(controllers[i % NODES]) if CANDIDATE else nullcontext()

    for i in range(NODES):
        async with managed(i):
            result = await generator.generate(Value("warmup"))
            assert result.output.value == "ok"
    event.listen(db.engine.sync_engine, "before_cursor_execute", before)
    event.listen(db.engine.sync_engine, "after_cursor_execute", after)

    async def renew():
        while True:
            t = clock()
            async with db.transaction() as conn:
                await lease_repo.renew(conn, fence, 60)
            renewals.append(clock() - t)
            await asyncio.sleep(0.2)

    task = asyncio.create_task(renew())
    result = {"candidate": CANDIDATE, "backend": version, "n": COUNT}
    try:
        if CANDIDATE and os.getenv("OUTAGE") == "1":
            result["outage"] = await outage_test(db, server, generator, repo, managed, controllers, counts)
            counts.clear()
            timings.clear()
            renewals.clear()
        pages = []
        t = clock()
        offset = seen = 0
        while offset < COUNT:
            start = clock()
            async with db.transaction() as conn:
                rows = await repo.scan_schedule(conn, BINDING, after_sequence=offset, limit=100, upper_sequence=COUNT)
            for _row in rows:
                if CANDIDATE and controllers[0].processing_recovery.blocked(
                    "memory", local=False, capability="generation"
                ):
                    continue
                seen += 1
            pages.append(clock() - start)
            offset = rows[-1].pending_sequence
        assert seen == COUNT
        result.update(scan_s=round(clock() - t, 3), page_p95_ms=p95(pages), scan_sql=dict(counts))
        print("scan", result, flush=True)
        counts.clear()
        server.sent.clear()
        totals = []
        sent = []
        t = clock()
        for i in range(SAMPLES):
            start = clock()
            sid = scope(i + 1)
            async with db.transaction() as conn:
                now = await database_utc_now(conn)
            await q.put(BINDING, [QueuedScope(sid, 0)], now)
            (msg,) = await q.pop(BINDING, 1)
            token = str(uuid4())
            async with db.transaction() as conn:
                row = await repo.schedule(conn, msg.scope_id, BINDING, for_update=True)
                assert row is not None and not row.handled_generation and not row.claim_token
                await repo.claim(conn, sid, BINDING, token, now + timedelta(seconds=60))
            async with managed(i):
                response = await generator.generate(Value(sid))
                assert response.output.value == "ok"
            sent.append(server.sent[-1] - start)
            async with db.transaction() as conn:
                await repo.acknowledge(conn, sid, BINDING, 1, clean_generation=1, claim_token=token)
            totals.append(clock() - start)
        assert len(server.sent) == SAMPLES
        result.update(
            sample_s=round(clock() - t, 3),
            sample=SAMPLES,
            e2e_p95_ms=p95(totals),
            send_p95_ms=p95(sent),
            sample_sql=dict(counts),
            renew_count=len(renewals),
            renew_p95_ms=p95(renewals),
            lock_stmt_p95_ms=p95(timings),
        )
        counts.clear()
        if CANDIDATE:
            from powercontext.builtin.inference.recovery import model_call

            async with managed(0):
                async with model_call("generation"):
                    pass
                counts.clear()
                t = clock()
                for _ in range(10000):
                    async with model_call("generation"):
                        pass
                result.update(hot_10k_ms=round((clock() - t) * 1000, 3), hot_sql=dict(counts))
        async with db.transaction() as conn:
            audited = (
                await conn.exec_driver_sql(
                    "SELECT count(*),sum(LOCK_FOR_READ_TIME),max(LOCK_FOR_READ_TIME),sum(CONCURRENCY_WAIT_TIME),sum(CASE WHEN EVENT LIKE '%%lock%%' THEN TOTAL_WAIT_TIME_MICRO ELSE 0 END) FROM oceanbase.GV$OB_SQL_AUDIT WHERE DB_NAME=database()"
                )
            ).one()
            result.update(
                audit_rows=int(audited[0]),
                readlock_us=int(audited[1] or 0),
                max_readlock_us=int(audited[2] or 0),
                concurrency_us=int(audited[3] or 0),
                lock_event_us=int(audited[4] or 0),
            )
        assert audited[0], "SQL audit must be enabled for this run"
        if task.done():
            await task
        print(json.dumps(result), flush=True)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def main():
    server = Fixture(("127.0.0.1", 0), Handler)
    server.sent = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{server.server_port}/v1"
    url = make_url(os.environ["POWERCONTEXT_TEST_OCEANBASE_URL"])
    database = "pc_perf_" + uuid4().hex

    def config(url):
        return OceanBaseConfig(url=SecretStr(url.render_as_string(hide_password=False)))

    async with OceanBaseProfile.open(config(url), tables=()) as admin:
        async with admin.database.transaction() as conn:
            await conn.exec_driver_sql(f"CREATE DATABASE `{database}`")
        try:
            async with (
                OceanBaseProfile.open(config(url.set(database=database)), tables=(leases, intents, queue)) as p,
                AsyncExitStack() as stack,
            ):
                await database_test(p.database, endpoint, server, stack)
        finally:
            async with admin.database.transaction() as conn:
                await conn.exec_driver_sql(f"DROP DATABASE `{database}`")
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
