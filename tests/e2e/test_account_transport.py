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


"""Account credentials across Dashboard, HTTP and the public MCP transport."""

from pathlib import Path
from secrets import token_urlsafe

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from tests.e2e.account_client import EMAIL, browser_client, register_owner
from tests.e2e.plugin_server import running_server


@pytest.mark.anyio
async def test_session_and_bearer_follow_the_published_credential_options(tmp_path: Path) -> None:
    async with (
        running_server(
            tmp_path, public_cli=True, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
        ) as operator,
        browser_client(operator) as browser,
    ):
        password = token_urlsafe(32)
        await register_owner(operator, browser, password)
        missing = await browser.post("/dashboard/session", data={"email": EMAIL, "password": password})
        assert missing.status_code == 403 and password not in missing.text
        schema = await operator.get("/openapi.json")
        schema.raise_for_status()
        paths = schema.json()["paths"]
        for method, path in (("get", "/v1/access/me"), ("post", "/v1/access/resources/list")):
            security = paths[path][method]["security"]
            assert {"SessionCookie": []} in security and {"BearerAuth": []} in security
        assert (await browser.get("/v1/access/me")).status_code == 200
        query = {"resource_type": "scope", "action": "scope.read"}
        assert (await browser.post("/v1/access/resources/list", json=query)).status_code == 200
        assert (await operator.post("/v1/access/resources/list", json=query)).status_code == 200
        proof = browser.headers.pop("X-CSRF-Token")
        assert (await browser.post("/v1/access/resources/list", json=query)).status_code == 403
        assert (await operator.get("/v1/auth/session")).status_code == 403
        assert (
            await browser.get("/v1/server-info", headers={"X-PowerContext-Dashboard-Delegation": "1"})
        ).status_code == 401
        # Explicit credentials never fall back to a valid session.
        assert (await browser.get("/v1/access/me", headers={"Authorization": "Bearer invalid"})).status_code == 401
        duplicate = await browser.post("/dashboard/logout", data={"csrf": [proof, proof]})
        assert duplicate.status_code == 403
        assert (await browser.get("/v1/auth/session")).status_code == 200
        assert (await browser.post("/dashboard/logout", data={"csrf": proof})).status_code == 303
        assert (await browser.get("/v1/auth/session")).status_code == 401


@pytest.mark.anyio
async def test_declared_size_precedes_cookie_auth_and_csrf(tmp_path: Path) -> None:
    env = {"POWERCONTEXT_SERVER_HTTP_MAX_REQUEST_BODY_BYTES": "4096"}
    async with (
        running_server(tmp_path, public_cli=True, extra_env=env) as operator,
        browser_client(operator) as browser,
    ):
        await register_owner(operator, browser, token_urlsafe(32))
        for proof in (True, False):
            if not proof:
                del browser.headers["X-CSRF-Token"]
            response = await browser.post("/v1/my/tokens", json={"name": "x" * 4096})
            assert response.status_code == 413
            assert response.json()["error"]["code"] == "request_too_large"
            assert response.headers["cache-control"] == "no-store"
        assert (await browser.post("/v1/my/tokens", json={})).status_code == 403


@pytest.mark.anyio
async def test_dashboard_audit_correlates_delegated_reads_and_honors_grant_loss(tmp_path: Path) -> None:
    env = {"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
    async with (
        running_server(tmp_path, public_cli=True, extra_env=env) as operator,
        browser_client(operator) as browser,
    ):
        account = await register_owner(operator, browser, token_urlsafe(32))
        created = await operator.post(
            "/v1/scopes", json={"title": "Private project", "summary": "Team", "idempotency_key": "project"}
        )
        assert created.status_code == 201
        scope = created.json()["scope_id"]
        resource = {"type": "scope", "scope_id": scope}
        subject = {"type": "user", "id": account}
        grant = await operator.post(
            "/v1/access/bindings/create",
            json={"subject": subject, "resource": resource, "role": "scope.contributor", "idempotency_key": "grant"},
        )
        assert grant.status_code == 201

        async def events():
            result = await operator.post(
                "/v1/access/audit/list", json={"resource": resource, "subject": subject, "action": "scope.read"}
            )
            assert result.status_code == 200
            return {item["event_id"]: item for item in result.json()["items"]}

        for path in ("/dashboard", "/dashboard/"):
            assert (await browser.get(path)).is_redirect
        before = await events()
        page = await browser.get("/dashboard/home", params={"scope": scope})
        assert page.status_code == 200 and "Private project" in page.text
        after = await events()
        reads = [event for key, event in after.items() if key not in before]
        assert reads and all(event["request_id"] == page.headers["X-PowerContext-Request-ID"] for event in reads)
        assert any(event["transport"] == "dashboard" for event in reads)
        direct = await browser.get("/v1/scopes/" + scope)
        assert direct.status_code == 200
        assert any(
            event["transport"] == "http" and event["request_id"] == direct.headers["X-PowerContext-Request-ID"]
            for event in (await events()).values()
        )
        revoked = await operator.post(
            "/v1/access/bindings/revoke",
            json={
                "binding_id": grant.json()["binding_id"],
                "expected_version": grant.json()["version"],
                "idempotency_key": "revoke",
            },
        )
        assert revoked.status_code == 200
        denied = await browser.get("/dashboard/home", params={"scope": scope})
        assert denied.status_code in {403, 404} and "Private project" not in denied.text


@pytest.mark.anyio
async def test_mcp_rechecks_token_on_every_tool_call(tmp_path: Path) -> None:
    env = {"POWERCONTEXT_SERVER_MCP_ENABLED": "true"}
    async with (
        running_server(tmp_path, public_cli=True, extra_env=env) as operator,
        browser_client(operator) as browser,
    ):
        await register_owner(operator, browser, token_urlsafe(32))
        scope = (await browser.get("/v1/my/org-session")).json()["personal_scope_id"]
        project = await browser.post("/v1/orgs/example/projects", json={"name": "Search"})
        assert project.status_code == 201
        other = project.json()["scope_id"]
        assert (await browser.get(f"/v1/scopes/{other}")).status_code == 200
        assert (
            await browser.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        ).status_code == 401

        for profile in ("read", "contribute", "workspace"):
            created = await browser.post(
                "/v1/my/tokens",
                json={
                    "name": profile,
                    "permission_profile": profile,
                    "resource_mode": "selected",
                    "scope_ids": [scope],
                },
            )
            assert created.status_code == 201
            token = created.json()
            transport = StreamableHttpTransport(
                str(operator.base_url.join("/mcp/")), headers={"Authorization": "Bearer " + token["token"]}
            )
            rejected = False
            try:
                async with Client(transport) as agent:
                    read = await agent.call_tool("get_scope", {"scope_id": scope})
                    assert read.structured_content["scope_id"] == scope
                    denied = await agent.call_tool("get_scope", {"scope_id": other}, raise_on_error=False)
                    assert denied.is_error and "403" in denied.content[0].text
                    for target in (scope, other):
                        saved = await agent.call_tool(
                            "remember_memory",
                            {"scope_id": target, "kind": "preference", "text": "The user prefers uv for Python."},
                            raise_on_error=False,
                        )
                        if target == scope and profile != "read":
                            assert not saved.is_error and saved.structured_content["records"]
                        else:
                            assert saved.is_error and "403" in saved.content[0].text
                    assert (await browser.delete("/v1/my/tokens/" + token["token_id"])).status_code == 204
                    with pytest.raises(httpx.HTTPStatusError) as failure:
                        await agent.call_tool("get_scope", {"scope_id": scope})
                    assert failure.value.response.status_code == 401
                    rejected = True
            except httpx.HTTPStatusError as error:
                # The SDK may repeat the failed request's status while closing the transport.
                if not rejected or error.response.status_code != 401:
                    raise


@pytest.mark.anyio
async def test_identity_map_cannot_accept_session_or_pat_as_external_bearer(tmp_path: Path) -> None:
    identities = {
        name: prefix + token_urlsafe(32)
        for name, prefix in (("external", ""), ("session", "pc_sess_"), ("pat", "pc_pat_"))
    }
    async with (
        running_server(tmp_path, public_cli=True, identities=identities) as server,
        browser_client(server) as client,
    ):
        path = "/v1/access/me"
        valid = ("Authorization", "Bearer " + identities["external"])
        assert (await client.get(path, headers=[valid])).status_code == 200
        assert (await client.get(path, headers=[valid, valid])).status_code == 401
        for identity in ("pat", "session"):
            response = await client.get(path, headers={"Authorization": "Bearer " + identities[identity]})
            assert response.status_code == 401


@pytest.mark.anyio
async def test_deployment_token_rotation_invalidates_browser_login(tmp_path: Path) -> None:
    env = {"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
    original, replacement = token_urlsafe(32), token_urlsafe(32)
    async with (
        running_server(
            tmp_path, public_cli=True, extra_env={**env, "POWERCONTEXT_SERVER_AUTH_TOKEN": original}
        ) as server,
        browser_client(server) as browser,
    ):
        logged_in = await browser.post("/dashboard/session", data={"token": original})
        assert logged_in.status_code == 303 and original not in logged_in.headers["set-cookie"]
        assert (await browser.get("/dashboard/home")).status_code == 200
        old = httpx.Cookies(browser.cookies)
    async with (
        running_server(
            tmp_path, public_cli=True, extra_env={**env, "POWERCONTEXT_SERVER_AUTH_TOKEN": replacement}
        ) as server,
        browser_client(server) as browser,
    ):
        browser.cookies.update(old)
        assert (await browser.get("/dashboard/home")).status_code == 401
        assert (await browser.post("/dashboard/session", data={"token": original})).status_code == 401
        assert (await browser.post("/dashboard/session", data={"token": replacement})).status_code == 303
        assert (await browser.get("/dashboard/home")).status_code == 200
