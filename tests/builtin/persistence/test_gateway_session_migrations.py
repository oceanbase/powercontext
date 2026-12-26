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

"""Managed Gateway replay storage across registered Server source paths."""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.persistence.gateway_sessions import (
    GatewayConversationIdentity,
    GatewayReplayBlock,
    GatewaySessionRepository,
)
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.models import MigrationError
from tests.builtin.persistence.test_release140_server_migrations import _apply, _source


@pytest.mark.parametrize("release", ["1.3.0", "1.4.0"])
@pytest.mark.parametrize("vectors", [False, True])
def test_opt_in_replay_upgrade(tmp_path, release, vectors):
    settings, embedding, ordinary = _source(tmp_path, release=release, vectors=vectors, code=vectors)
    runner = deployment_runner(settings, embedding_profile=embedding, bundle="gateway-state")
    assert runner.plan().plan_id != ordinary.plan().plan_id
    assert _apply(runner).changed
    assert runner.verify().state == "ready"
    assert ordinary.verify().state == "ready"
    assert not _apply(runner).changed

    async def round_trip():
        engine = create_async_engine(settings.database.url)
        try:
            repository = GatewaySessionRepository()
            identity = GatewayConversationIdentity("api_key", "owner", "scope", "history")
            block = GatewayReplayBlock("message", 1, 0, 0, b"\x00\xffexact", b"binding", b"metadata")
            async with engine.begin() as connection:
                assert await repository.put_block(connection, identity, block)
            async with engine.connect() as connection:
                assert await repository.blocks_page(connection, identity) == (block,)
        finally:
            await engine.dispose()

    asyncio.run(round_trip())
    with closing(sqlite3.connect(ordinary.database)) as connection:
        connection.execute("DROP INDEX ix_pc_gateway_replay_blocks_order")
    with pytest.raises(MigrationError, match="incompatible_schema"):
        runner.verify()
