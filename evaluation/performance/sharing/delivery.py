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


"""Time real, authorized project copies alongside synthetic idle subscriptions."""

import argparse
import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path
from secrets import token_urlsafe
from time import perf_counter

from pydantic import SecretStr

from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, DashboardConfig, ServerSettings
from tests.e2e.test_organization import (
    _bootstrap_admin,
    _create_entity,
    _headers,
    _replica,
)
from tests.e2e.test_organization_sharing import copies, create_share, offer, subscribe, write

from .benchmark import summarize


def idle_load(path, count):
    if not count:
        return
    with sqlite3.connect(path) as db:
        db.execute(
            """WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<?)
            INSERT INTO pc_scopes SELECT printf('sim_%026d',i),'Lab','',printf('sim_%026d',i),'lab','',NULL,1 FROM seq""",
            (count,),
        )
        db.execute("""INSERT INTO pc_share_changes SELECT scope_id,'experience','art_seed',1,0
                       FROM pc_scopes WHERE scope_id GLOB 'sim_*'""")
        db.execute("""INSERT INTO pc_share_streams
                SELECT printf('%032d',rowid),scope_id,'experience',1 FROM pc_scopes WHERE scope_id GLOB 'sim_*'""")


async def picker_latency(client, admin, mode, expected):
    times = []
    for i in range(11):
        before = perf_counter()
        response = await client.get(
            "/dashboard/sharing/options", headers=admin, params={"slug": "example", "mode": mode}
        )
        response.raise_for_status()
        if len(response.json()["items"]) != expected:
            raise ValueError(mode)
        if i:
            times.append((perf_counter() - before) * 1000)
    return summarize(times)


async def run(path, idle, projects, revisions):
    token = token_urlsafe(32)
    settings = ServerSettings(
        auth=BearerAuthConfig(token=SecretStr(token)),
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"),
        dashboard=DashboardConfig(enabled=True),
        access=AccessControlConfig(mode="enforced", background_principal_id="processor"),
    )
    await asyncio.to_thread(prepare_server_storage, settings)
    accounts = None
    targets = []
    async with _replica(settings, accounts) as client:
        admin, personal = await _bootstrap_admin(client, _headers(token))
        share = await create_share(client, admin, personal)
        for i in range(projects):
            project = await _create_entity(client, admin, name=f"Project {i}")
            grant = await offer(client, admin, share, project, i + 1)
            target = project["scope_id"]
            response = await subscribe(client, admin, grant)
            response.raise_for_status()
            targets.append(target)
    await asyncio.to_thread(idle_load, path, idle)
    offline = settings.model_copy(update={"access": AccessControlConfig(mode="enforced")})
    writes = []
    async with _replica(offline, accounts) as client:
        for i in range(revisions):
            before = perf_counter()
            await write(client, admin, personal, f"Lesson {i}")
            writes.append((perf_counter() - before) * 1000)
    started = perf_counter()
    expected = projects * revisions
    async with _replica(settings, accounts) as client:
        online = perf_counter()
        with sqlite3.connect(path) as db:
            async with asyncio.timeout(180):
                while db.execute("SELECT COUNT(*) FROM pc_share_publications").fetchone()[0] < expected:  # noqa: ASYNC110 - observe committed rows from another connection
                    await asyncio.sleep(0.025)
            elapsed = perf_counter() - online
        for target in targets:
            await copies(client, admin, target, revisions)
        print(
            json.dumps({
                "idle_streams": idle,
                "projects": projects,
                "experiences": revisions,
                "copies": expected,
                "source_writes": summarize(writes),
                "source_picker": await picker_latency(client, admin, "source", 1),
                "target_picker": await picker_latency(client, admin, "target", min(projects, 25)),
                "startup_s": round(online - started, 3),
                "drain_s": round(elapsed, 3),
                "copies_per_s": round(expected / elapsed, 2),
            })
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--idle", type=int, default=1000000)
    parser.add_argument("--projects", type=int, default=36)
    parser.add_argument("--revisions", type=int, default=3)
    args = parser.parse_args()
    if args.idle < 0 or args.projects < 1 or not 1 <= args.revisions <= 10:
        parser.error("Set a nonnegative idle count, positive project count and 1 to 10 experiences")
    with tempfile.TemporaryDirectory(dir=args.directory) as directory:
        asyncio.run(run(Path(directory) / "server.sqlite", args.idle, args.projects, args.revisions))
