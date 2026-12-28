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

"""Shared in-process HTTP setup for storage and expiration tests."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from secrets import token_urlsafe

import httpx
from pydantic import SecretStr

from powercontext.builtin.persistence.migrations.server_readiness import prepare_server_storage
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, ServerSettings
from tests.e2e.account_client import register_owner
from tests.e2e.server_storage import prepare_server_database

ORIGIN = "https://example.test"


@asynccontextmanager
async def open_replicas(database, workspace):
    token = token_urlsafe(32)
    settings = ServerSettings(
        workspace=workspace,
        database=database,
        runtime=RuntimeConfig(artifact_processing_families=()),
        cursor_signing_secret=SecretStr(token_urlsafe(32)),
        access=AccessControlConfig(mode="enforced"),
        auth=BearerAuthConfig(token=SecretStr(token)),
    )
    if database.kind == "oceanbase":
        await asyncio.to_thread(prepare_server_database, settings, evidence_dir=workspace)
    else:
        await asyncio.to_thread(prepare_server_storage, settings)
    async with AsyncExitStack() as stack:
        apps = [create_server_app(settings=settings) for _ in range(2)]
        for app in apps:
            await stack.enter_async_context(app.router.lifespan_context(app))

        async def client(app):
            return await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)
            )

        deployment = await client(apps[0])
        deployment.headers.update(bearer(token))
        first, second = [await client(app) for app in apps]
        for browser in (first, second):
            browser.headers["Origin"] = ORIGIN
        password = " " + token_urlsafe(24) + " "
        await register_owner(deployment, first, password)
        scope = (await first.get("/v1/my/org-session")).json()["personal_scope_id"]
        yield first, second, deployment, password, scope


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def create_token(client, scope):
    response = await client.post(
        "/v1/my/tokens",
        json={"name": "reader", "permission_profile": "read", "resource_mode": "selected", "scope_ids": [scope]},
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()
