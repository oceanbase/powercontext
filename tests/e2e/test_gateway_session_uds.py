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

"""Development installer acceptance through a real UDS and Server-owned SQLite."""

import base64
import json
import multiprocessing
import secrets
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import httpx
import pytest
from typer.testing import CliRunner

from powercontext.cli.app import create_cli
from powercontext.server.cli import app
from powercontext.server.gateway_sessions import PREFIX
from tests.e2e import test_server_uds as uds

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="UDS required")


def _host_tool(socket_path, token, scope, handle, marker):
    from powercontext.client.gateway_compaction import CodexAutoCompaction, CompactionHarness

    def execute():
        # A second dispatch from another process would fail exclusive creation.
        marker.touch(exist_ok=False)
        return {"success": True, "contentItems": [{"text": "saved"}]}

    with httpx.Client(
        transport=httpx.HTTPTransport(uds=str(socket_path)), base_url="http://localhost", headers=uds._HEADERS
    ) as core:
        host = CompactionHarness(
            core, state_token=token, scope=scope, conversation="conversation", handle=handle, history=[]
        )
        controller = CodexAutoCompaction(host, "worker")
        params = {"threadId": "worker", "turnId": "turn"}
        item = {"type": "function_call", "call_id": "id", "name": "create", "arguments": "{}"}
        controller.observe({"method": "rawResponseItem/completed", "params": {**params, "item": item}})
        event = {"method": "item/tool/call", "params": {**params, "callId": "id", "tool": "create", "arguments": {}}}
        return controller.run_tool(event, "server", execute)


def test_gateway_sessions_persist_over_uds(tmp_path, short_tmp_path, monkeypatch):
    environment = uds._environment(tmp_path)
    socket_path = short_tmp_path / "sessions.sock"
    with (
        uds._running_server(tmp_path, socket_path, environment),
        sqlite3.connect(tmp_path / "runtime.db") as connection,
    ):
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB 'pc_gateway_*'"
            ).fetchall()
            == []
        )

    # Enable replay after normal startup has already installed the Server head.
    cli = create_cli([app])

    def migrate(action, *options):
        result = CliRunner().invoke(
            cli, ["server", "db-migrate", action, "--bundle", "gateway-state", *options], env=environment
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    plan = migrate("plan", "--backup", "auto")
    assert plan["state"] == "migration_required"
    assert "pc_gateway_conversations" in plan["affected_objects"]
    migrate("apply", "--backup", "auto", "--plan-id", plan["plan_id"], "--yes", "--maintenance-confirmed")
    assert migrate("verify")["server_ready"]
    assert migrate("plan")["state"] == "ready"

    # Mount explicitly in the spawned process; production startup does not install it.
    environment["POWERCONTEXT_SERVER_HTTP_UDS"] = str(socket_path)
    environment["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"] = secrets.token_hex(16)
    environment["POWERCONTEXT_SERVER_GATEWAY_TOOL_KEY"] = secrets.token_hex(32)
    epoch_path = "/_powercontext/private/gateway-epochs"

    def generation(client):
        client.headers["X-PowerContext-Gateway-State"] = environment["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"]
        return client.get(epoch_path + "/process").json()["generation"]

    script = """
import os
import sys
import uvicorn
from powercontext.server.factory import create_server_app
from powercontext.server.gateway_sessions import install_gateway_session_dev_routes
from powercontext.server.uds import unix_socket_listener
from pathlib import Path
from powercontext.server.authentication import AuthenticationResult, AuthenticationRejectedError, ProviderReadiness
from powercontext.builtin.authz import PrincipalRef
class DevAuthentication:
    async def authenticate(self, request):
        token = request.headers.get('authorization', '')
        if token == 'Bearer disposable-uds-test-token':
            return AuthenticationResult(subject=PrincipalRef(type='service', id='server-token'), credential_id='owner')
        if token == 'Bearer other':
            return AuthenticationResult(subject=PrincipalRef(type='service', id='other'), credential_id='other')
        raise AuthenticationRejectedError
    async def readiness(self):
        return ProviderReadiness(ready=True)
app = create_server_app()
from powercontext.server.middleware import AuthenticationMiddleware
for middleware in app.user_middleware:
    if middleware.cls is AuthenticationMiddleware:
        middleware.kwargs['provider'] = DevAuthentication()
install_gateway_session_dev_routes(app, token=os.environ["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"], storage_key=b"k" * 32)
with unix_socket_listener(Path(sys.argv[-1])) as listener:
    uvicorn.Server(uvicorn.Config(app, log_level='error', proxy_headers=False)).run(sockets=[listener])
"""
    monkeypatch.setattr(uds, "_CLI", [sys.executable, "-c", script])
    with uds._running_server(tmp_path, socket_path, environment) as (_, client):
        created = client.post(
            "/v1/scopes",
            json={
                "title": "Replay",
                "summary": "Private replay",
                "idempotency_key": "replay-scope",
            },
        )
        assert created.status_code == 201, created.text
        scope_id = created.json()["scope_id"]

        def grant(principal):
            response = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": principal},
                    "resource": {"type": "scope", "scope_id": scope_id},
                    "role": "gateway.user",
                    "idempotency_key": "gateway-" + principal,
                },
            )
            assert response.status_code == 201, response.text

        grant("server-token")
        session = {
            "scope_id": scope_id,
            "conversation_id": "powercontext:conversation",
            "generation": generation(client),
        }

        def acquire(headers):
            response = client.post(
                epoch_path + "/open",
                headers=headers,
                json={
                    **session,
                    "establishment_reference": "first",
                    "expires_at": int(time.time()) + 3600,
                    "compatibility": "chat",
                },
            )
            assert response.status_code == 200, response.text
            epoch = response.json()
            return client.post(
                epoch_path + "/acquire",
                headers=headers,
                json={**session, "handle": epoch["handle"], "version": epoch["version"], "owner": "writer"},
            ).json()

        execution = acquire({})
        identity = {**session, "handle": execution["handle"]}

        def run_fresh_host():
            with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
                return pool.submit(
                    _host_tool,
                    socket_path,
                    environment["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"],
                    scope_id,
                    execution["handle"],
                    tmp_path / "tool-effect",
                ).result(timeout=30)

        assert run_fresh_host() == {"success": True, "contentItems": [{"text": "saved"}]}
        assert (tmp_path / "tool-effect").exists()
        tools = PREFIX + "/tools/"
        call = {**identity, "thread": "thread", "turn": "turn", "call": "call", "signature": "a" * 64}
        assert client.post(tools + "status", json=call).json() == {"state": "absent"}
        claimed = client.post(tools + "claim", json=call).json()
        assert claimed["state"] == "claimed"
        pending = client.post(tools + "claim", json=call).json()
        assert pending["state"] == "pending" and "owner" not in pending
        for change in ({"signature": "b" * 64}, {"call": "replacement"}):
            assert client.post(tools + "claim", json={**call, **change}).status_code == 409
        result = {"success": True, "contentItems": [{"text": "receipt-secret"}]}
        completion = {**call, "owner": claimed["owner"], "result": result}
        assert client.post(tools + "complete", json={**completion, "owner": pending["receipt"]}).status_code == 409
        assert client.post(tools + "complete", json=completion).status_code == 200
        assert client.post(tools + "complete", json=completion).status_code == 200
        assert client.post(tools + "complete", json={**completion, "result": {"success": False}}).status_code == 409
        interrupted = {**call, "turn": "interrupted"}
        assert client.post(tools + "claim", json=interrupted).json()["state"] == "claimed"
        block = {
            **session,
            "execution": execution,
            "message_anchor": "anchor",
            "ordinal": 0,
            "message_position": 2,
            "insertion_position": 2**31 - 1,
            "content": base64.b64encode(b"\x00\xffexact\r\n").decode(),
            "core_binding": "",
            "metadata": None,
            "format_version": 1,
        }
        put = PREFIX + "/blocks/put"
        read = PREFIX + "/blocks/read"
        assert client.post(put, json=block, headers={"Authorization": ""}).status_code == 401
        assert client.post(put, json={**block, "principal": {"id": "forged"}}).status_code == 422
        response = client.post(put, json=block)
        assert response.status_code == 200, response.text
        assert response.json() == {"version": 1, "created": True}
        assert client.post(put, json=block).json()["created"] is False
        for change in ({"content": "YQ=="}, {"metadata": ""}, {"message_position": 4}, {"message_anchor": "different"}):
            assert client.post(put, json={**block, **change}).status_code == 409
        other_headers = {"Authorization": "Bearer other"}
        assert client.post(read, json=identity, headers=other_headers).status_code == 403
        granted = client.post(
            "/v1/access/bindings/create",
            json={
                "subject": {"type": "service", "id": "other"},
                "resource": {"type": "scope", "scope_id": scope_id},
                "role": "scope.contributor",
                "idempotency_key": "other-contributor",
            },
        )
        assert granted.status_code == 201, granted.text
        grant("other")
        isolated = client.post(read, json=identity, headers=other_headers)
        assert isolated.status_code == 409, isolated.text
        assert client.post(put, json=block, headers=other_headers).status_code == 409
        other_execution = acquire(other_headers)
        assert (
            client.post(read, json={**session, "handle": other_execution["handle"]}, headers=other_headers).json()[
                "blocks"
            ]
            == []
        )
        assert (
            client.post(
                put, json={**block, "execution": other_execution, "content": "Yg=="}, headers=other_headers
            ).json()["created"]
            is True
        )
        assert client.post(
            tools + "status", json={**call, "handle": other_execution["handle"]}, headers=other_headers
        ).json() == {"state": "absent"}
        second_scope = client.post(
            "/v1/scopes",
            json={
                "title": "Other",
                "summary": "Other scope",
                "idempotency_key": "other-scope",
            },
        ).json()["scope_id"]
        assert client.post(read, json={**identity, "scope_id": second_scope}).status_code == 403
        page = client.post(read, json={**identity, "limit": 1})
        assert page.status_code == 200, page.text
        expected = {k: v for k, v in block.items() if k not in session and k != "execution"}
        assert page.json() == {"version": 1, "blocks": [expected], "next_after": [2, 2**31 - 1, 0]}
        snapshot = client.post(read, json={**identity, "include_revision": True})
        assert snapshot.json() == {**page.json(), "snapshot_revision": 1}
        assert (
            client.post(read, json={**identity, "after": page.json()["next_after"], "limit": 1}).json()["blocks"] == []
        )
        assert client.post(read, json={**identity, "conversation_id": "other"}).status_code == 409
        assert client.post(read, json={**identity, "limit": 2}).status_code == 422
        assert client.post(put, json={**block, "insertion_position": 2**31}).status_code == 422
        assert client.post(read, json={**identity, "after": [0, 2**31, 0]}).status_code == 422
        assert client.post(read, json={**identity, "scope_id": "s" * 256}).status_code != 422
        assert client.post(read, json={**identity, "scope_id": "s" * 257}).status_code == 422
        assert client.post(put, json={**block, "content": "%%%"}).status_code == 422
        assert (
            client.post(put, json={**block, "content": base64.b64encode(b"x" * (1048576 + 1)).decode()}).status_code
            == 413
        )
    # A fresh Server process must read the same bytes, not an in-memory projection.
    with uds._running_server(tmp_path, socket_path, environment) as (_, client):
        identity["generation"] = generation(client)
        assert run_fresh_host() == {"success": True, "contentItems": [{"text": "saved"}]}
        assert client.post(put, json=block).status_code == 412
        assert client.post(tools + "claim", json=call).status_code == 412
        assert client.post(tools + "claim", json={**call, **identity}).json() == {
            "state": "completed",
            "result": result,
        }
        assert client.post(tools + "claim", json={**interrupted, **identity}).json()["state"] == "pending"
        page = client.post(read, json=identity)
        assert page.status_code == 200, page.text
        assert page.json()["blocks"] == [expected]

    with sqlite3.connect(tmp_path / "runtime.db") as connection:
        connection.execute("UPDATE pc_gateway_replay_blocks SET content = ?", (b"x" * (1048576 + 1),))
    with uds._running_server(tmp_path, socket_path, environment) as (_, client):
        identity["generation"] = generation(client)
        rejected = client.post(read, json=identity)
        assert rejected.status_code == 500
        assert rejected.json() == {"detail": "invalid_stored_block"}


def test_normal_factory_does_not_install_session_routes():
    from powercontext.server.factory import create_server_app

    assert not any(getattr(route, "path", "").startswith(PREFIX) for route in create_server_app().routes)
