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

"""Gateway content scanning requires Scope access but no model-target approval."""

import pytest

from powercontext.client import PowerContextClient
from powercontext.http import CheckContextRequest
from tests.e2e.test_access_control_regressions import _grant, _scope, _server
from tests.e2e.test_context_check_authorization import _inference, _release, _send


@pytest.mark.anyio
async def test_scope_viewer_scans_without_gateway_invoke_or_core_target_configuration(tmp_path):
    async with _server(tmp_path, inference=_inference()) as (_, client, _):
        scope = await _scope(client)
        await _grant(client, scope, "alice", "scope.viewer")
        sdk = PowerContextClient("http://localhost", token="alice", http_client=client)  # noqa: S106 - synthetic identity
        for request in (_send(scope, "safe"), _release(scope, "safe")):
            scanned = await sdk.check_context(CheckContextRequest.model_validate(request))
            assert scanned.decision == "allow" and scanned.coverage.complete
            assert not {"binding", "valid_until", "target_endpoint", "target_protocol"} & set(scanned.model_dump())
            legacy_header = await client.post(
                "/v1/context/check",
                json=request,
                headers={"Authorization": "Bearer alice", "X-PowerContext-Resolve-Target": "true"},
            )
            assert legacy_header.status_code == 200, legacy_header.text
            assert not {"target_endpoint", "target_protocol"} & set(legacy_header.json())


@pytest.mark.anyio
async def test_capabilities_report_trusted_mode_and_scan_resources_without_credentials(tmp_path):
    async with _server(tmp_path, inference=_inference("shadow")) as (_, client, _):
        response = await client.get("/v1/capabilities")
        assert response.status_code == 200, response.text
        protection = response.json()["context_protection"]
        assert protection["check_versions"] == ["powercontext.context-check.v2"]
        assert protection["mode"] == "shadow" and protection["enforcing"] is False
        assert set(protection) == {"check_versions", "payload_versions", "mode", "enforcing", "limits"}
        assert protection["limits"]["payload_bytes"] > 0
        assert set(protection["limits"]) <= {"payload_bytes", "atomic_memory_input_tokens", "capture_batch_sources"}


@pytest.mark.anyio
async def test_removed_gateway_permissions_cannot_be_granted_or_checked(tmp_path):
    async with _server(tmp_path, inference=_inference()) as (_, client, _):
        scope = await _scope(client)
        granted = await client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": "user", "id": "alice"},
                "resource": {"type": "scope", "scope_id": scope},
                "role": "gateway.user",
                "idempotency_key": "old-gateway-role",
            },
        )
        assert granted.status_code == 422, granted.text
        checked = await client.post(
            "/v1/access/check",
            json={
                "match": "all",
                "requirements": [{"action": "gateway.invoke", "resource": {"type": "scope", "scope_id": scope}}],
            },
        )
        assert checked.status_code == 422, checked.text


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["builtin", "casbin"])
async def test_retired_gateway_records_remain_readable_without_granting_scope_access(tmp_path, backend):
    from sqlalchemy import text

    async with _server(tmp_path, backend=backend, inference=_inference()) as (app, client, _):
        scope = await _scope(client)
        binding = await _grant(client, scope, "alice", "scope.viewer")
        # Model records written by a previous release, without exercising a removed issuance path.
        async with app.state.application.primary_database.transaction() as connection:
            await connection.execute(
                text("UPDATE pc_access_relationships SET role = 'gateway.user' WHERE binding_id = :id"),
                {"id": binding["binding_id"]},
            )
            await connection.execute(
                text(
                    "UPDATE pc_access_audit SET action = 'gateway.invoke', role = 'gateway.user' WHERE binding_id = :id"
                ),
                {"id": binding["binding_id"]},
            )
        resource = {"type": "scope", "scope_id": scope}
        listed = await client.post("/v1/access/bindings/list", json={"management_resource": resource})
        assert listed.status_code == 200, listed.text
        old = next(item for item in listed.json()["items"] if item["binding_id"] == binding["binding_id"])
        assert old["role"] == "gateway.user"
        audited = await client.post("/v1/access/audit/list", json={"resource": resource})
        assert audited.status_code == 200, audited.text
        assert any(
            event["action"] == "gateway.invoke" and event["role"] == "gateway.user" for event in audited.json()["items"]
        )
        roles = await client.post("/v1/access/roles/list", json={"resource_type": "scope"})
        assert roles.status_code == 200, roles.text
        assert "gateway.user" not in {item["role"] for item in roles.json()["items"]}
        denied = await client.post(
            "/v1/context/check", json=_send(scope, "safe"), headers={"Authorization": "Bearer alice"}
        )
        assert denied.status_code == 403, denied.text
        await _grant(
            client, scope, "alice", "server.observer", resource={"type": "server", "deployment_id": "regressions"}
        )
        scopes = await client.get("/v1/scopes", headers={"Authorization": "Bearer alice"})
        assert scopes.status_code == 200, scopes.text
        assert scope in {item["scope_id"] for item in scopes.json()["items"]}
        still_denied = await client.post(
            "/v1/context/check", json=_send(scope, "safe"), headers={"Authorization": "Bearer alice"}
        )
        assert still_denied.status_code == 403, still_denied.text
        replacement = await client.post(
            "/v1/access/bindings/replace",
            json={
                "binding_id": binding["binding_id"],
                "expected_version": binding["version"],
                "replacement": {"subject": {"type": "user", "id": "bob"}},
                "idempotency_key": "replace-retired",
            },
        )
        assert replacement.status_code == 422, replacement.text
        revoked = await client.post(
            "/v1/access/bindings/revoke",
            json={
                "binding_id": binding["binding_id"],
                "expected_version": binding["version"],
                "idempotency_key": "revoke-retired",
            },
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["role"] == "gateway.user" and revoked.json()["state"] == "revoked"
