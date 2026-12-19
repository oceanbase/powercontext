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

"""Core startup waits use the Server setup budget."""

import asyncio
from contextlib import suppress

import pytest
import uvicorn

from tests.e2e import test_gateway_target_real_process as gateway_tests


@pytest.mark.anyio
async def test_core_startup_outlives_gateway_listener_budget(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def application(scope, receive, send):
        assert scope["type"] == "lifespan"
        assert (await receive())["type"] == "lifespan.startup"
        entered.set()
        await release.wait()
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await send({"type": "lifespan.shutdown.complete"})

    monkeypatch.setattr(gateway_tests, "_LISTEN_TIMEOUT_SECONDS", 0.01)
    core = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0, lifespan="on", log_level="error"))
    serving = asyncio.create_task(core.serve())
    waiting = asyncio.create_task(gateway_tests._wait_for_core_startup(core, serving))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        # The application is still initializing after the Gateway listener budget.
        await asyncio.sleep(0.1)
        assert not waiting.done()
        assert not core.started
        release.set()
        await asyncio.wait_for(waiting, timeout=5)
        assert core.started
    finally:
        release.set()
        core.should_exit = True
        waiting.cancel()
        with suppress(asyncio.CancelledError, pytest.fail.Exception):
            await waiting
        await asyncio.wait_for(serving, timeout=5)
