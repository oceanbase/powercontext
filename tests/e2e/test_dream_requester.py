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


"""Compatibility of explicit Dream requests on standalone Scopes."""

from __future__ import annotations

import pytest

from tests.e2e.dream_server import dream_result, dream_server, submit_revision
from tests.e2e.plugin_server import create_scope, wait_for


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["personal", "static", "static-worker", "multi"])
async def test_standalone_dream_follows_the_requester_without_a_worker_grant(tmp_path, mode):
    identities = {"author": "author-token"} if mode == "multi" else None
    worker = "processor" if mode == "static-worker" else None
    async with dream_server(tmp_path, identities=identities, worker=worker, personal=mode == "personal") as (
        client,
        model,
    ):
        scope = await create_scope(client, "Standalone")
        actor = {}
        if mode == "multi":
            await _grant_author(client, scope, "scope.contributor")
            actor = {"Authorization": "Bearer author-token"}
        run_id, payload = await submit_revision(client, scope, actor, correction=True)
        result = await dream_result(client, scope, actor, run_id)
        assert (result["status"], result["outcome"]) == ("succeeded", "proposed"), result
        assert model.started.is_set()
        replay = await client.post(f"/v1/scopes/{scope}/dream", headers=actor, json=payload)
        assert replay.status_code == 200 and replay.json()["run_id"] == run_id

        candidate = result["candidate"]
        approval = {
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        }
        if mode == "multi":
            denied = await client.post("/v1/candidates/approve", headers=actor, json=approval)
            assert denied.status_code == 403, denied.text
            await _grant_author(client, scope, "scope.reviewer")
        approved = await client.post("/v1/candidates/approve", headers=actor, json=approval)
        assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text


@pytest.mark.anyio
async def test_cold_dream_start_keeps_other_scopes_available(tmp_path):
    # A short SQLite busy timeout makes an extended write lock visible through the public API.
    async with dream_server(tmp_path, busy_timeout_ms=300) as (client, model):
        target = await create_scope(client, "Dream")
        other = await create_scope(client, "Independent")
        run_id, _ = await submit_revision(client, target, {})

        async def read_during_startup():
            response = await client.get(f"/v1/scopes/{other}")
            assert response.status_code == 200, response.text
            status = await client.get(f"/v1/scopes/{target}/dream/{run_id}")
            assert status.status_code == 200, status.text
            return status.json()

        result = await wait_for(read_during_startup, lambda run: run["status"] in {"succeeded", "failed"})
        assert result["status"] == "succeeded", result
        assert model.started.is_set()


async def _grant_author(client, scope, role):
    grant = await client.post(
        "/v1/access/bindings/create",
        json={
            "subject": {"type": "service", "id": "author"},
            "resource": {"type": "scope", "scope_id": scope},
            "role": role,
            "idempotency_key": f"grant-{role}",
        },
    )
    assert grant.status_code == 201, grant.text
