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

"""Exercise operator recovery and credential isolation across process and archive boundaries."""

import asyncio
import json
import os
import sys
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from powercontext.client import PowerContextClient, ServerResponseError
from tests.e2e.account_client import issue_recovery_link
from tests.e2e.plugin_server import running_server


@pytest.mark.anyio
async def test_operator_link_resets_once_and_credentials_stay_out_of_logs_and_archives(tmp_path: Path) -> None:
    password, replacement = token_urlsafe(32), token_urlsafe(32)
    services = {"POWERCONTEXT_SERVER_MCP_ENABLED": "true"}
    async with running_server(tmp_path, extra_env=services, public_cli=True) as operator:
        endpoint = str(operator.base_url).rstrip("/")
        invitation = await operator.post(
            "/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": "owner@example.test"}
        )
        invitation.raise_for_status()
        invite = invitation.json()["invitation_code"]
        async with httpx.AsyncClient(base_url=endpoint, headers={"Origin": endpoint}) as browser:
            registration = await browser.post(
                "/v1/org-registration", json={"invitation_code": invite, "password": password, "name": "Owner"}
            )
            registration.raise_for_status()
            scope_id = registration.json()["personal_scope_id"]
            cookie = browser.cookies["pc_session"]
            session = await browser.get("/v1/auth/session")
            session.raise_for_status()
            account_id = session.json()["account"]["id"]
            token_name, idempotency_key = token_urlsafe(16), token_urlsafe(16)
            token = await browser.post(
                "/v1/my/tokens",
                headers={"X-CSRF-Token": session.json()["csrf_token"]},
                json={
                    "name": token_name,
                    "permission_profile": "read",
                    "resource_mode": "selected",
                    "scope_ids": [scope_id],
                    "idempotency_key": idempotency_key,
                },
            )
            token.raise_for_status()
            pat = token.json()["token"]
            async with PowerContextClient(endpoint, token=pat) as sdk:
                identity = await sdk.get_connection_identity()
                assert identity.authentication == "authenticated"
                assert identity.principal is not None and identity.principal.id == account_id
                assert (await sdk.get_scope(scope_id)).scope_id == scope_id
            transport = StreamableHttpTransport(endpoint + "/mcp/", headers={"Authorization": "Bearer " + pat})
            async with Client(transport) as mcp:
                assert not (await mcp.call_tool("get_scope", {"scope_id": scope_id})).is_error
            link = await issue_recovery_link(tmp_path, endpoint, account_id)
            async with httpx.AsyncClient() as signed_out:
                form = await signed_out.get(link)
                assert form.status_code == 200
                assert form.headers["cache-control"] == "no-store"
            (code,) = parse_qs(urlsplit(link).fragment)["code"]
            payload = {"code": code, "new_password": replacement}
            assert (await browser.post("/v1/auth/password/reset", json=payload)).status_code == 204
            assert (await browser.post("/v1/auth/password/reset", json=payload)).status_code == 403
            assert (await browser.get("/v1/auth/session")).status_code == 401
            async with PowerContextClient(endpoint, token=pat) as sdk:
                with pytest.raises(ServerResponseError) as denied:
                    await sdk.get_connection_identity()
                assert denied.value.status_code == 401
            old = await browser.post("/v1/auth/login", json={"email": "owner@example.test", "password": password})
            assert old.status_code == 401

    archive = tmp_path / "personal.pcb"
    env = {k: v for k, v in os.environ.items() if not k.startswith("POWERCONTEXT_SERVER_")}
    env["POWERCONTEXT_SERVER_DATABASE"] = json.dumps({
        "kind": "sqlite",
        "url": f"sqlite+aiosqlite:///{tmp_path / 'server.db'}",
    })
    env["POWERCONTEXT_SERVER_RUNTIME"] = '{"artifact_processing_families":[]}'
    export = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("powercontext")),
        "archive",
        "export",
        "--scope-id",
        scope_id,
        "--output",
        str(archive),
        cwd=tmp_path,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await export.communicate()
    assert export.returncode == 0, errors.decode()
    with ZipFile(archive) as bundle:
        contents = b"\n".join(bundle.read(name) for name in bundle.namelist())
    assert scope_id.encode() in contents
    logs = (tmp_path / "server.log").read_bytes() + output + errors
    for secret in (
        invite,
        password,
        replacement,
        code,
        cookie,
        pat,
        token_name,
        idempotency_key,
        token.json()["token_id"],
        token.json()["selector"],
        session.json()["csrf_token"],
        session.json()["session"]["id"],
    ):
        assert secret.encode() not in contents
        assert secret.encode() not in logs
