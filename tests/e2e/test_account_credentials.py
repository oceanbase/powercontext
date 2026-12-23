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

"""Exercise password rotation and recovery over the supported Server storage backends."""

import asyncio
from secrets import token_urlsafe

import pytest

from tests.account_server import bearer, create_token, open_replicas
from tests.e2e.account_client import EMAIL


@pytest.fixture
async def storage_replicas(migration_backend):
    async with open_replicas(migration_backend.config, migration_backend.directory) as pair:
        yield pair


@pytest.mark.anyio
async def test_password_rotation_recovery_and_replay(storage_replicas):
    first, second, deployment, password, scope = storage_replicas
    second.cookies.update(first.cookies)
    token = await create_token(first, scope)
    account = (await first.get("/v1/auth/session")).json()["account"]["id"]
    url = f"/v1/admin/accounts/{account}/password-reset"
    assert (await first.post(url, json={})).status_code in {401, 403}
    issued = await deployment.post(url, json={})
    assert issued.status_code == 201, issued.text
    new = token_urlsafe(32)
    response = await first.put("/v1/auth/password", json={"current_password": password, "new_password": new})
    assert response.status_code == 204, response.text
    assert (await second.get("/v1/auth/session")).status_code == 401
    assert (await second.get(f"/v1/scopes/{scope}", headers=bearer(token["token"]))).status_code == 200
    assert (await second.post("/v1/auth/login", json={"email": EMAIL, "password": password})).status_code == 401
    assert (
        await second.post("/v1/auth/password/reset", json={"code": issued.json()["code"], "new_password": password})
    ).status_code == 403
    assert (await second.post("/v1/auth/login", json={"email": EMAIL, "password": new})).status_code == 200
    one, two = [(await deployment.post(url, json={})).json()["code"] for _ in range(2)]
    assert (
        await first.post("/v1/auth/password/reset", json={"code": one, "new_password": password})
    ).status_code == 403
    reset = {"code": two, "new_password": token_urlsafe(32)}
    responses = await asyncio.gather(*(c.post("/v1/auth/password/reset", json=reset) for c in (first, second)))
    assert sorted(r.status_code for r in responses) == [204, 403]
    for client in (first, second):
        assert (await client.get("/v1/auth/session")).status_code == 401
        assert (await client.get(f"/v1/scopes/{scope}", headers=bearer(token["token"]))).status_code == 401
    assert (
        await first.post("/v1/auth/login", json={"email": EMAIL, "password": reset["new_password"]})
    ).status_code == 200
