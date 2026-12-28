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

"""Account and token expiration through the public HTTP API."""

from datetime import UTC, datetime, timedelta

import pytest
import time_machine

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from tests.account_server import bearer, create_token, open_replicas
from tests.e2e.account_client import EMAIL


@pytest.fixture
async def replicas(tmp_path):
    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'accounts.sqlite'}")
    async with open_replicas(database, tmp_path) as pair:
        yield pair


@pytest.mark.anyio
async def test_session_deadlines_reauthentication_and_token_expiry(replicas):
    first, second, deployment, password, scope = replicas
    identity = (await first.get("/v1/auth/session")).json()
    account_id = identity["account"]["id"]
    code = (await deployment.post(f"/v1/admin/accounts/{account_id}/password-reset", json={})).json()["code"]
    start = datetime.now(UTC)
    with time_machine.travel(start, tick=False) as clock:
        create = {
            "name": "test",
            "permission_profile": "read",
            "resource_mode": "selected",
            "scope_ids": [scope],
            "expires_in_days": 1,
        }
        for invalid in (
            {"scope_ids": []},
            {"resource_mode": "all_authorized"},
            {"expires_in_days": 0},
            {"expires_in_days": 366},
        ):
            response = await first.post("/v1/my/tokens", json={**create, **invalid})
            assert response.status_code == 400, response.text
        clock.shift(timedelta(minutes=11))
        stale = await first.post("/v1/my/tokens", json=create)
        assert stale.status_code == 403 and stale.json()["error"]["code"] == "reauthentication_required"
        assert (await first.post("/v1/auth/reauthenticate", json={"password": password})).status_code == 204
        token = (await first.post("/v1/my/tokens", json=create)).json()["token"]
        clock.shift(timedelta(minutes=20))
        assert (
            await second.post("/v1/auth/password/reset", json={"code": code, "new_password": password})
        ).status_code == 403
        clock.shift(timedelta(hours=8))
        assert (await first.get("/v1/auth/session")).status_code == 401
        assert (await second.get(f"/v1/scopes/{scope}", headers=bearer(token))).status_code == 200
        clock.shift(timedelta(days=1))
        assert (await second.get(f"/v1/scopes/{scope}", headers=bearer(token))).status_code == 401
        assert (await first.post("/v1/auth/login", json={"email": EMAIL, "password": password})).status_code == 200
        cookie = first.cookies["__Host-pc_session"]
        for _ in range(23):
            clock.shift(timedelta(hours=7))
            assert (await first.get("/v1/auth/session")).status_code == 200
        clock.shift(timedelta(hours=7))
        # Supply the cookie even if the browser would already have expired it.
        expired = await first.get("/v1/auth/session", headers={"Cookie": f"__Host-pc_session={cookie}"})
        assert expired.status_code == 401


@pytest.mark.anyio
async def test_usage_timestamps_coalesce_without_delaying_revocation(replicas):
    first, second, _, _, scope = replicas
    token = await create_token(first, scope)
    assert token["last_used_at"] is None
    created = datetime.fromisoformat(token["created_at"])
    assert datetime.fromisoformat(token["expires_at"]) == created + timedelta(days=90)
    starting_idle = (await first.get("/v1/auth/session")).json()["session"]["idle_expires_at"]
    with time_machine.travel(created, tick=False) as clock:

        async def use_token():
            response = await second.get(f"/v1/scopes/{scope}", headers=bearer(token["token"]))
            assert response.status_code == 200
            return (await first.get("/v1/my/tokens")).json()[0]["last_used_at"]

        used = await use_token()
        assert datetime.fromisoformat(used) == created
        clock.shift(timedelta(minutes=4))
        assert (await first.get("/v1/auth/session")).json()["session"]["idle_expires_at"] == starting_idle
        clock.shift(timedelta(minutes=2))
        renewed = (await first.get("/v1/auth/session")).json()["session"]["idle_expires_at"]
        assert datetime.fromisoformat(renewed) > datetime.fromisoformat(starting_idle)
        clock.shift(timedelta(minutes=8))
        assert await use_token() == used
        clock.shift(timedelta(minutes=2))
        assert datetime.fromisoformat(await use_token()) > datetime.fromisoformat(used)
        assert (await first.delete("/v1/my/tokens/" + token["token_id"])).status_code == 204
        assert (await second.get(f"/v1/scopes/{scope}", headers=bearer(token["token"]))).status_code == 401
