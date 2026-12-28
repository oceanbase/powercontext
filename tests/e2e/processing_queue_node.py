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

"""One processing node for the multi-node check: a Supervisor on the database-table or the Redis queue.

Started as a separate process by ``test_processing_nodes_oceanbase.py``; not
collected by pytest. The Worker is a stand-in that only acknowledges its
request; the Supervisor, the Lease, the queue and the claims are real.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from pathlib import Path

from pydantic import SecretStr

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkerCompletion
from powercontext.builtin.runtime.processing_database_queue import DatabaseArtifactProcessingQueue
from powercontext.builtin.runtime.processing_queue import ArtifactProcessingQueue

BINDING = "node-check-binding"
FAMILY = "memory"


class _Launcher:
    def __init__(self, database, node: str, events: Path, holds: list[tuple[str, Path]]) -> None:
        self.database, self.node, self.events, self.holds = database, node, events, holds

    def record(self, event: str, scope: str | None = None) -> None:
        line = json.dumps({"node": self.node, "event": event, "scope": scope}) + "\n"
        # One short append per event, so lines of the two nodes do not interleave.
        descriptor = os.open(self.events, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, line.encode())
        finally:
            os.close(descriptor)

    async def start(self, assignment):
        return _Handle(self, assignment)


class _Handle:
    def __init__(self, launcher: _Launcher, assignment) -> None:
        self.launcher, self.assignment = launcher, assignment

    async def wait(self):
        launcher, work = self.launcher, self.assignment
        launcher.record("started", work.scope_id)
        # A held Scope runs until the test removes its marker, unless the test kills this process first.
        while any(marker.exists() for prefix, marker in launcher.holds if work.scope_id.startswith(prefix)):  # noqa: ASYNC110 - the test process removes the file
            await asyncio.sleep(0.1)
        # Long enough for the other node to pop the Scopes this node has no free slot for.
        await asyncio.sleep(0.3)
        async with launcher.database.transaction() as connection:
            intents = ArtifactProcessingIntentRepository()
            row = await intents.require_claim(connection, work.scope_id, work.binding_name, work.worker_id)
            await intents.acknowledge(
                connection,
                work.scope_id,
                work.binding_name,
                work.claimed_request_generation,
                clean_generation=row.dirty_generation,
                claim_token=work.worker_id,
            )
        launcher.record("done", work.scope_id)
        return ArtifactProcessingWorkerCompletion()

    async def terminate(self) -> None:
        return None


async def _run(arguments: argparse.Namespace) -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    config = OceanBaseConfig(url=SecretStr(arguments.url))
    async with OceanBaseProfile.open(config, tables=()) as profile:
        holds = [(prefix, Path(marker)) for prefix, marker in arguments.hold]
        launcher = _Launcher(profile.database, arguments.node, arguments.events, holds)
        queue: ArtifactProcessingQueue = DatabaseArtifactProcessingQueue(profile.database)
        if arguments.redis_url is not None:
            from powercontext.builtin.runtime.processing_redis_queue import RedisArtifactProcessingQueue

            queue = RedisArtifactProcessingQueue(arguments.redis_url, key_prefix=arguments.redis_prefix)
        async with ArtifactProcessingSupervisor(
            database=profile.database,
            bindings=(ArtifactProcessingBinding(BINDING, FAMILY, launcher, max_workers=2),),
            lease_mode="oceanbase",
            oceanbase_lease_seconds=3,
            oceanbase_tick_seconds=0.5,
            scan_interval_seconds=0.2,
            pop_interval_seconds=0.2,
            queue=queue,
        ):
            launcher.record("ready")
            await stop.wait()
    launcher.record("stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument(
        "--hold",
        nargs=2,
        action="append",
        default=[],
        metavar=("SCOPE_PREFIX", "MARKER"),
        help="Scopes whose ID starts with SCOPE_PREFIX run until MARKER is removed",
    )
    parser.add_argument("--redis-url")
    parser.add_argument("--redis-prefix")
    asyncio.run(_run(parser.parse_args()))
