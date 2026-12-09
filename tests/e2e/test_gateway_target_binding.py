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

"""A Gateway can only receive a Core-approved target with a privileged identity."""

import json
from base64 import b64encode

import httpx
import pytest

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.authz.composition import open_builtin_access_control
from powercontext.builtin.inference.privacy import UpstreamProfile
from powercontext.client import PowerContextClient
from powercontext.http import CheckContextRequest
from powercontext.server.factory import create_server_app
from tests.e2e.oauth_subscription_acceptance import create_scope as create_oauth_acceptance_scope
from tests.e2e.server_storage import prepare_server_database
from tests.e2e.test_context_protection_transports import _ADMIN, _OTHER, _app, _Authentication, _create_scope, _settings


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/v1/server-info", "/v1/capabilities", "/v1/access/me"])
async def test_discovery_enforces_the_expected_gateway_identity(tmp_path, path):
    settings = _settings(tmp_path)
    prepare_server_database(settings)
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(_ADMIN,), deployment_id="context-transports"
    ):
        pass
    app = _app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        server = await client.get("/v1/server-info")
        assert server.status_code == 200, server.text
        for server_id, expected_status in [(server.json()["server_id"], 200), ("another-deployment", 403)]:
            identity = {
                "server_id": server_id,
                "principal": {"type": "service", "id": _ADMIN.id},
            }
            response = await client.get(
                path,
                headers={"X-PowerContext-Expected-Gateway-Identity": b64encode(json.dumps(identity).encode()).decode()},
            )
            assert response.status_code == expected_status, response.text
            assert response.headers["X-PowerContext-Gateway-Identity-Bound"] == (
                "true" if expected_status == 200 else "mismatch"
            )
            assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.anyio
async def test_oauth_acceptance_scope_allows_identity_bound_invocation(tmp_path):
    settings = _settings(tmp_path)
    prepare_server_database(settings)
    principal = PrincipalRef(type="service", id="server-token")
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(principal,), deployment_id="context-transports"
    ):
        pass
    authentication = _Authentication()
    authentication.principals["Bearer transport-admin"] = principal
    app = create_server_app(settings=settings, authentication_provider=authentication)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        scope_id = await create_oauth_acceptance_scope(client)
        server_info = await client.get("/v1/server-info")
        request = {
            "scope_id": scope_id,
            "phase": "before_send",
            "target_profile": "model",
            "expected_gateway_identity": {
                "server_id": server_info.json()["server_id"],
                "principal": {"type": principal.type, "id": principal.id},
            },
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": json.dumps({
                    "model": "test",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "safe"}],
                }),
            },
            "prepared_contexts": [],
        }
        admitted = await client.post("/v1/context/check", json=request)
        assert admitted.status_code == 200, admitted.text
        assert admitted.json()["decision"] == "allow"
        assert admitted.json()["binding"]


@pytest.mark.anyio
async def test_target_is_only_returned_to_privileged_service_on_allowed_before_send(tmp_path):
    settings = _settings(tmp_path)
    prepare_server_database(settings)
    async with open_builtin_access_control(
        settings.database,
        bootstrap_administrators=(_ADMIN, _OTHER),
        deployment_id="context-transports",
    ):
        pass
    app = _app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        scope = await _create_scope(client, "gateway-target")
        gateway_grant = None
        for principal in (_ADMIN, _OTHER):
            granted = await client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": principal.type, "id": principal.id},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": "scope.viewer",
                    "idempotency_key": f"gateway-target-{principal.id}",
                },
            )
            assert granted.status_code == 201, granted.text
        request = {
            "scope_id": scope,
            "phase": "before_send",
            "target_profile": "model",
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": '{"model":"test","max_tokens":64,"messages":[{"role":"user","content":"hello"}]}',
            },
            "prepared_contexts": [],
        }
        ordinary = await client.post("/v1/context/check", json=request)
        assert ordinary.status_code == 200, ordinary.text
        assert ordinary.json()["decision"] == "allow"
        assert "target_endpoint" not in ordinary.json()

        # An administrator's deployment powers do not implicitly grant paid gateway invocation.
        ungranted = await client.post(
            "/v1/context/check", json=request, headers={"X-PowerContext-Resolve-Target": "true"}
        )
        assert ungranted.status_code == 403, ungranted.text
        for principal in (_ADMIN, _OTHER):
            granted = await client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": principal.type, "id": principal.id},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": "gateway.user",
                    "idempotency_key": f"gateway-invoke-{principal.id}",
                },
            )
            assert granted.status_code == 201, granted.text
            if principal == _ADMIN:
                gateway_grant = granted.json()
        privileged = await client.post(
            "/v1/context/check", json=request, headers={"X-PowerContext-Resolve-Target": "true"}
        )
        assert privileged.status_code == 200, privileged.text
        assert privileged.json()["decision"] == "allow"
        assert privileged.json()["target_endpoint"] == "https://model.example/v1/chat/completions"
        assert privileged.json()["target_protocol"] == "openai-chat"
        assert privileged.json()["binding"]
        sdk = PowerContextClient("http://localhost", http_client=client)
        sdk_result = await sdk.check_context(CheckContextRequest.model_validate(request), resolve_target=True)
        assert sdk_result.target_endpoint == "https://model.example/v1/chat/completions"
        assert sdk_result.target_protocol == "openai-chat"

        other_scope = await _create_scope(client, "gateway-other-scope")
        granted = await client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": _ADMIN.type, "id": _ADMIN.id},
                "resource": {"type": "scope", "scope_id": other_scope},
                "role": "scope.viewer",
                "idempotency_key": "gateway-other-viewer",
            },
        )
        assert granted.status_code == 201, granted.text
        other_target = await client.post(
            "/v1/context/check",
            json={**request, "scope_id": other_scope},
            headers={"X-PowerContext-Resolve-Target": "true"},
        )
        assert other_target.status_code == 403, other_target.text

        user = await client.post(
            "/v1/context/check",
            json=request,
            headers={"Authorization": "Bearer transport-other", "X-PowerContext-Resolve-Target": "true"},
        )
        assert user.status_code == 403
        blocked = await client.post(
            "/v1/context/check",
            json={
                **request,
                "payload": {
                    **request["payload"],
                    "body": request["payload"]["body"].replace("hello", "synthetic-transport-secret"),
                },
            },
            headers={"X-PowerContext-Resolve-Target": "true"},
        )
        assert blocked.status_code == 200
        assert blocked.json()["decision"] == "block"
        assert "target_endpoint" not in blocked.json()

        assert gateway_grant is not None
        revoked = await client.post(
            "/v1/access/bindings/revoke",
            json={
                "binding_id": gateway_grant["binding_id"],
                "expected_version": gateway_grant["version"],
                "idempotency_key": "revoke-gateway-target-invocation",
            },
        )
        assert revoked.status_code == 200, revoked.text
        denied_after_revoke = await client.post(
            "/v1/context/check", json=request, headers={"X-PowerContext-Resolve-Target": "true"}
        )
        assert denied_after_revoke.status_code == 403
        # Revocation denies the next admission; it does not retroactively invalidate the earlier allow.
        ordinary_after_revoke = await client.post("/v1/context/check", json=request)
        assert ordinary_after_revoke.status_code == 200
        assert ordinary_after_revoke.json()["decision"] == "allow"
        assert "target_endpoint" not in ordinary_after_revoke.json()


@pytest.mark.anyio
async def test_invocation_revocation_blocks_before_release_for_bound_gateway(tmp_path):
    settings = _settings(tmp_path)
    prepare_server_database(settings)
    async with open_builtin_access_control(
        settings.database,
        bootstrap_administrators=(_ADMIN,),
        deployment_id="context-transports",
    ):
        pass
    app = _app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        scope = await _create_scope(client, "gateway-release-revocation")
        gateway_grant = None
        for role in ("scope.viewer", "gateway.user"):
            granted = await client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": _ADMIN.type, "id": _ADMIN.id},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": f"gateway-release-revocation-{role}",
                },
            )
            assert granted.status_code == 201, granted.text
            if role == "gateway.user":
                gateway_grant = granted.json()
        assert gateway_grant is not None

        server_info = await client.get("/v1/server-info")
        assert server_info.status_code == 200, server_info.text
        identity = {
            "server_id": server_info.json()["server_id"],
            "principal": {"type": _ADMIN.type, "id": _ADMIN.id},
        }
        send = {
            "scope_id": scope,
            "phase": "before_send",
            "target_profile": "model",
            "expected_gateway_identity": identity,
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": '{"model":"test","max_tokens":64,"messages":[{"role":"user","content":"hello"}]}',
            },
            "prepared_contexts": [],
        }
        admitted = await client.post("/v1/context/check", json=send)
        assert admitted.status_code == 200, admitted.text
        assert admitted.json()["decision"] == "allow"

        revoked = await client.post(
            "/v1/access/bindings/revoke",
            json={
                "binding_id": gateway_grant["binding_id"],
                "expected_version": gateway_grant["version"],
                "idempotency_key": "revoke-gateway-before-release",
            },
        )
        assert revoked.status_code == 200, revoked.text

        release = {
            "scope_id": scope,
            "phase": "before_release",
            "target_profile": "model",
            "expected_gateway_identity": identity,
            "request_binding": admitted.json()["binding"],
            "completion": "complete",
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": '{"model":"test","choices":[{"message":{"role":"assistant","content":"answer"},"finish_reason":"stop"}]}',
            },
        }
        released = await client.post("/v1/context/check", json=release)
        assert released.status_code == 403, released.text


@pytest.mark.anyio
async def test_rerank_target_resolution_is_consumable_via_http_and_sdk(tmp_path):
    settings = _settings(tmp_path)
    settings.inference.protection.targets["model"] = UpstreamProfile(
        endpoint="https://rerank.example/v1/rerank", model="rerank-v1", protocol="jev-rerank"
    )
    prepare_server_database(settings)
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(_ADMIN,), deployment_id="context-transports"
    ):
        pass
    app = create_server_app(settings=settings, authentication_provider=_Authentication())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        scope = await _create_scope(client, "rerank-target")
        for role in ("scope.viewer", "gateway.user"):
            granted = await client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": _ADMIN.id},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": f"rerank-target-{role}",
                },
            )
            assert granted.status_code == 201, granted.text
        request = {
            "scope_id": scope,
            "phase": "before_send",
            "target_profile": "model",
            "payload": {
                "schema": "powercontext.model-json-payload.v1",
                "headers": {"content-type": "application/json"},
                "body": '{"model":"rerank-v1","state":"sample","questions":["hello"]}',
            },
            "prepared_contexts": [],
        }
        response = await client.post(
            "/v1/context/check", json=request, headers={"X-PowerContext-Resolve-Target": "true"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["decision"] == "allow"
        assert response.json()["target_endpoint"] == "https://rerank.example/v1/rerank"
        assert response.json()["target_protocol"] == "jev-rerank"
        sdk = PowerContextClient("http://localhost", http_client=client)
        admitted = await sdk.check_context(CheckContextRequest.model_validate(request), resolve_target=True)
        assert admitted.target_protocol == "jev-rerank"


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["google-codeassist", "google-codeassist-chat", "claude-cli-prompt"])
async def test_subscription_target_resolution_returns_public_http_contract(protocol, tmp_path):
    settings = _settings(tmp_path)
    profile = settings.inference.protection.targets["model"].model_copy(
        update={
            "protocol": protocol,
            "endpoint": "claude-cli://execute"
            if protocol == "claude-cli-prompt"
            else "https://cloudcode-pa.googleapis.com/v1internal:generateContent",
        }
    )
    settings.inference.protection = settings.inference.protection.model_copy(update={"targets": {"model": profile}})
    if protocol == "claude-cli-prompt":
        settings.inference.protection = settings.inference.protection.model_copy(update={"mode": "disabled"})
    prepare_server_database(settings)
    async with open_builtin_access_control(
        settings.database, bootstrap_administrators=(_ADMIN,), deployment_id="context-transports"
    ):
        pass
    app = create_server_app(settings=settings, authentication_provider=_Authentication())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Authorization": "Bearer transport-admin"},
        ) as client,
    ):
        scope = await _create_scope(client, "codeassist-target")
        for role in ("scope.viewer", "gateway.user"):
            granted = await client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": _ADMIN.type, "id": _ADMIN.id},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": role,
                },
            )
            assert granted.status_code == 201, granted.text
        envelope = {
            "model": "test",
            "project": "project",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": "safe"}]}],
                "generationConfig": {"maxOutputTokens": 64},
            },
        }
        if protocol == "claude-cli-prompt":
            envelope = {"model": "test", "messages": [{"role": "user", "content": "safe"}], "max_tokens": 64}
        result = await client.post(
            "/v1/context/check",
            headers={"X-PowerContext-Resolve-Target": "true"},
            json={
                "scope_id": scope,
                "phase": "before_send",
                "target_profile": "model",
                "prepared_contexts": [],
                "payload": {
                    "schema": "powercontext.model-json-payload.v1",
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps(envelope),
                },
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["decision"] == "allow"
        assert result.json()["target_protocol"] == protocol
