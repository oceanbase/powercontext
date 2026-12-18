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

"""Opt-in check of two real processing nodes on one real OceanBase database.

Set POWERCONTEXT_TEST_OCEANBASE_URL to a disposable OceanBase MySQL tenant
with database create/drop rights. Two separate processes each run a real
Supervisor on the database-table queue; their Worker is a stand-in that only
acknowledges its request. The case creates and drops its own database.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.tables import BUILTIN_TABLES
from tests.e2e.processing_queue_node import BINDING
from tests.processing_claims import expire_claim

# Generous on purpose: a slow machine must not turn a wait into a failure.
_TIMEOUT_SECONDS = 180


@pytest.fixture
def oceanbase_url():
    configured = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not configured:
        pytest.skip("requires a dedicated real OceanBase MySQL tenant")
    name = f"pc_nodes_{uuid4().hex}"

    async def execute(statement):
        async with (
            OceanBaseProfile.open(OceanBaseConfig(url=SecretStr(configured)), tables=()) as profile,
            profile.database.transaction() as connection,
        ):
            version = str((await connection.exec_driver_sql("SELECT VERSION()")).scalar_one())
            assert "oceanbase" in version.lower(), "requires real OceanBase, not a compatible substitute"
            await connection.exec_driver_sql(statement)

    asyncio.run(execute(f"CREATE DATABASE `{name}`"))
    try:
        yield make_url(configured).set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(execute(f"DROP DATABASE `{name}`"))


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait(condition, describe):
    deadline = time.monotonic() + _TIMEOUT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, describe()
        time.sleep(0.2)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX signals")
def test_two_processes_share_the_database_queue_and_one_takes_over_an_expired_claim(oceanbase_url, tmp_path):  # noqa: C901
    events_path, hold_marker = tmp_path / "events.jsonl", tmp_path / "hold"
    hold_marker.touch()
    intents = ArtifactProcessingIntentRepository()

    async def database(action, tables=()):
        config = OceanBaseConfig(url=SecretStr(oceanbase_url))
        async with (
            OceanBaseProfile.open(config, tables=tables) as profile,
            profile.database.transaction() as connection,
        ):
            return await action(connection)

    async def request(connection, scopes):
        for scope in scopes:
            await intents.request(connection, scope, BINDING)

    async def schedules(connection, scopes):
        return {scope: await intents.schedule(connection, scope, BINDING) for scope in scopes}

    def rows(scopes):
        return asyncio.run(database(lambda connection: schedules(connection, scopes)))

    def handled(scopes):
        return all(row.handled_generation == row.requested_generation for row in rows(scopes).values())

    def started(scope=None):
        return [e for e in _events(events_path) if e["event"] == "started" and scope in (None, e["scope"])]

    # Create the tables before either node starts.
    asyncio.run(database(lambda connection: request(connection, ()), BUILTIN_TABLES))
    logs, processes = {}, {}
    try:
        for node in ("one", "two"):
            logs[node] = (tmp_path / f"{node}.log").open("w+")
            processes[node] = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("processing_queue_node.py")),
                    "--url",
                    oceanbase_url,
                    "--node",
                    node,
                    "--events",
                    str(events_path),
                    "--hold-scope",
                    "held",
                    "--hold-while",
                    str(hold_marker),
                ],
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                stdin=subprocess.DEVNULL,
                stdout=logs[node],
                stderr=subprocess.STDOUT,
            )

        def output():
            return "\n".join(f"== {node}\n{(tmp_path / f'{node}.log').read_text()}" for node in logs)

        def alive(nodes):
            assert all(processes[node].poll() is None for node in nodes), output()
            return True

        _wait(
            lambda: (
                alive(processes)
                and {e["node"] for e in _events(events_path) if e["event"] == "ready"} == {"one", "two"}
            ),
            output,
        )

        # Both nodes run Scopes from the one queue, and no Scope runs twice.
        scopes = [f"scope-{index:02d}" for index in range(24)]
        asyncio.run(database(lambda connection: request(connection, scopes)))
        _wait(lambda: alive(processes) and handled(scopes), output)
        runs = Counter(event["scope"] for event in started())
        assert runs == dict.fromkeys(scopes, 1), runs
        assert {event["node"] for event in started()} == {"one", "two"}
        assert all(row.claim_token is None for row in rows(scopes).values())

        # A node dies while it holds a claim.
        asyncio.run(database(lambda connection: request(connection, ["held"])))
        _wait(lambda: alive(processes) and started("held"), output)
        (holder,) = (event["node"] for event in started("held"))
        survivor = "two" if holder == "one" else "one"
        token = rows(["held"])["held"].claim_token
        assert token is not None
        processes[holder].send_signal(signal.SIGKILL)
        processes[holder].wait(timeout=30)
        hold_marker.unlink()

        # The survivor keeps working, as the master node if the dead node was it, and leaves the dead
        # node's claim alone until it expires: the pending Scope is in every scan that put "after".
        asyncio.run(database(lambda connection: request(connection, ["after"])))
        _wait(lambda: alive([survivor]) and handled(["after"]), output)
        held = rows(["held"])["held"]
        assert held.claim_token == token and held.handled_generation == 0
        assert len(started("held")) == 1

        asyncio.run(database(lambda connection: expire_claim(connection, "held", BINDING)))
        _wait(lambda: alive([survivor]) and handled(["held"]), output)
        assert [event["node"] for event in started("held")] == [holder, survivor]
        assert rows(["held"])["held"].claim_token is None

        processes[survivor].send_signal(signal.SIGTERM)
        assert processes[survivor].wait(timeout=60) == 0, output()
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        for log in logs.values():
            log.close()
