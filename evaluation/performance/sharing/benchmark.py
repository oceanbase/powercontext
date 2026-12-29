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


"""Measure sharing discovery independently of authorization and copy costs."""

import argparse
import asyncio
import json
import math
import sqlite3
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.sharing import CHANGES, METADATA, STREAMS, record_experiences
from powercontext.builtin.persistence.tables import SCOPES_TABLE
from powercontext.server.organization.delivery import acknowledge, pending, subscribers


def summarize(times):
    return {
        "median_ms": round(statistics.median(times), 3),
        "p95_ms": round(sorted(times)[math.ceil(len(times) * 0.95) - 1], 3),
    }


async def scan(database):
    """Reference query from adc13b5c5, before the source index."""
    s, c = STREAMS.c, CHANGES.c
    keys = (s.grant_id, s.source_scope_id, s.family)
    changed = select(c.position).where(
        c.source_scope_id == s.source_scope_id, c.family == s.family, c.position > s.position
    )
    async with database.transaction() as conn:
        return (await conn.execute(select(*keys).where(changed.exists()).order_by(*keys).limit(32))).all()


async def discover(database):
    batch = await pending(database)
    return [(row.grant_id, row.source_scope_id, row.family) for row in batch[:32] if row.grant_id is not None]


async def measure(database, label, samples, *, expected):
    for query in (scan, discover):
        await time_query(database, label, samples, expected, query)


async def time_query(database, label, samples, expected, query):
    times = []
    for i in range(samples + 1):
        start = perf_counter()
        keys = await query(database)
        if i:
            times.append((perf_counter() - start) * 1000)
        if len(keys) != expected:
            raise RuntimeError(f"{label} returned {len(keys)} streams, expected {expected}")  # noqa: TRY003
    print(json.dumps({"workload": label, "query": query.__name__, **summarize(times)}), flush=True)


async def benchmark(path, count, samples):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    database = AsyncDatabase.attach(engine)
    async with engine.begin() as connection:
        await connection.run_sync(SCOPES_TABLE.create)
        await connection.run_sync(METADATA.create_all)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            """WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<?)
            INSERT INTO pc_scopes SELECT printf('scp_%026d',i),'Lab','',printf('scp_%026d',i),'lab','',NULL,1 FROM seq""",
            (count,),
        )
        db.commit()
        print(json.dumps({"sqlite": sqlite3.sqlite_version, "scopes": count, "samples": samples}), flush=True)
        await measure(database, "no_streams", samples, expected=0)
        db.execute("""INSERT INTO pc_share_changes SELECT scope_id,'experience','art_seed',1,0 FROM pc_scopes""")
        for size in sorted({min(1000, count), min(100000, count), count}):
            db.execute(
                """INSERT OR IGNORE INTO pc_share_streams
                SELECT printf('%032d',rowid),scope_id,'experience',1 FROM pc_scopes WHERE rowid<=?""",
                (size,),
            )
            db.commit()
            await measure(database, f"idle_{size}", samples, expected=0)
        last = f"scp_{count:026d}"
        async with database.transaction() as conn:
            await record_experiences(conn, last, [ArtifactRef(family="experience", artifact_id="art_seed", revision=2)])
        await measure(database, "last_source", samples, expected=1)
        db.execute("UPDATE pc_share_streams SET position=0")
        db.execute("UPDATE pc_share_changes SET ready=1")
        db.commit()
        await measure(database, "all_ready_first_page", samples, expected=min(count, 32))
        db.execute("UPDATE pc_share_streams SET source_scope_id=?,position=1", (last,))
        db.execute("UPDATE pc_share_changes SET ready=0 WHERE source_scope_id<>?", (last,))
        db.commit()
        await measure(database, "one_to_many_first_page", samples, expected=min(count, 32))

        async def seek_tail(database):
            return await subscribers(database, (last, "experience", 2), (1, f"{max(count - 32, 0):032d}"))

        await time_query(database, "one_to_many_last_page", samples, min(count, 32), seek_tail)
        times = []
        for i in range(samples + 1):
            ref = ArtifactRef(family="experience", artifact_id="art_seed", revision=i + 3)
            start = perf_counter()
            async with database.transaction() as conn:
                await record_experiences(conn, last, [ref])
            if i:
                times.append((perf_counter() - start) * 1000)
        print(json.dumps({"workload": "replace_head_at_max_fanout", **summarize(times)}))
        if db.execute("SELECT COUNT(*) FROM pc_share_changes WHERE source_scope_id=?", (last,)).fetchone()[0] != 1:
            raise RuntimeError("Repeated edits must coalesce")  # noqa: TRY003
        # A stale acknowledgement may race a newer change. Even if every
        # subscriber has caught up, only the latest notification may be retired.
        db.execute("UPDATE pc_share_streams SET position=?", (samples + 3,))
        db.commit()
        await acknowledge(database, (last, "experience", 2))
        if not await pending(database):
            raise RuntimeError("Lost the newer notification")  # noqa: TRY003
        await acknowledge(database, (last, "experience", samples + 3))
        if await pending(database):
            raise RuntimeError("Caught-up source still scheduled")  # noqa: TRY003
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--scopes", type=int, default=1000000)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if min(args.scopes, args.samples) < 1:
        parser.error("Counts must be positive")
    with tempfile.TemporaryDirectory(dir=args.directory) as directory:
        asyncio.run(benchmark(Path(directory) / "sharing.sqlite", args.scopes, args.samples))
