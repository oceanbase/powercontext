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
import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.persistence.gateway_sessions import (
    GatewayReplayBlock,
    GatewaySessionRepository,
)
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.migrations.server_readiness import check_server_layout, prepare_server_storage
from powercontext.server.settings import BearerAuthConfig, HttpConfig, ServerSettings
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
            from powercontext.builtin.persistence.database import AsyncDatabase
            from powercontext.server.gateway_epochs import EpochSpec, EpochStore, Session

            store = EpochStore(AsyncDatabase(engine, owns_engine=False), clock=lambda: 1000)
            repository = GatewaySessionRepository(store, storage_key=b"k" * 32)
            identity = Session("deployment", "api_key:owner", "scope", "history")
            epoch = await store.open(
                identity, EpochSpec(establishment_reference="first", expires_at=2000, compatibility="chat")
            )
            execution = await store.acquire(identity, epoch.handle, epoch.version, "writer")
            block = GatewayReplayBlock("message", 1, 0, 0, b"\x00\xffexact", b"binding", b"metadata")
            async with engine.begin() as connection:
                assert await repository.put_block(connection, identity, execution, block)
            async with engine.connect() as connection:
                assert await repository.blocks_page(connection, identity, epoch.handle) == (block,)
        finally:
            await engine.dispose()

    asyncio.run(round_trip())
    with closing(sqlite3.connect(ordinary.database)) as connection:
        connection.execute("DROP INDEX ix_pc_gateway_replay_blocks_order")
    with pytest.raises(MigrationError, match="incompatible_schema"):
        runner.verify()
    engine = create_engine("sqlite:///" + str(ordinary.database))
    try:
        with engine.connect() as connection, pytest.raises(MigrationError, match="incompatible_schema"):
            check_server_layout(connection)
    finally:
        engine.dispose()


def test_provision_replay_preserves_released_gateway_sessions(short_tmp_path):
    settings, _, ordinary = _source(short_tmp_path)
    _apply(ordinary)
    source = ordinary.bundle.snapshot_directory / "schemas/sqlite-v1_6_5.json"
    with closing(sqlite3.connect(ordinary.database)) as connection:
        for statement in json.loads(source.read_text())["gateway_state"]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO pc_gateway_conversations "
            "(handle,session_key,establishment_reference,compatibility,lifecycle,expires_at,updated_at,"
            "execution_state,process_generation,version) VALUES ('session','key','first','chat',"
            "'active',2000,1000,'idle','process',4)"
        )
        connection.commit()

    prepare_server_storage(settings)
    enabled = ServerSettings(
        database=settings.database,
        http=HttpConfig(uds=short_tmp_path / "gateway.sock"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr("core-token")),
        gateway_state_token=SecretStr("state-token"),
    )
    with pytest.raises(MigrationError, match=r"replay storage.*apply --bundle gateway-state"):
        prepare_server_storage(enabled)

    runner = deployment_runner(settings, bundle="gateway-state")
    assert _apply(runner).changed
    assert runner.verify().state == "ready"
    assert not _apply(runner).changed
    with closing(sqlite3.connect(ordinary.database)) as connection:
        assert connection.execute(
            "SELECT handle, version, snapshot_revision FROM pc_gateway_conversations"
        ).fetchall() == [("session", 4, 0)]
