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

"""Browser clients and invited account setup over public HTTP."""

import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE

EMAIL = "owner@example.test"


def browser_client(server: httpx.AsyncClient) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=server.base_url, headers={"Origin": str(server.base_url).rstrip("/")}, timeout=20)


async def register_owner(operator: httpx.AsyncClient, browser: httpx.AsyncClient, password: str) -> str:
    invitation = await operator.post("/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": EMAIL})
    invitation.raise_for_status()
    registration = await browser.post(
        "/v1/org-registration", json={"invitation_code": invitation.json()["invitation_code"], "password": password}
    )
    registration.raise_for_status()
    assert registration.headers["cache-control"] == "no-store"
    assert password not in registration.text and invitation.json()["invitation_code"] not in registration.text
    session = await browser.get("/v1/auth/session")
    session.raise_for_status()
    browser.headers["X-CSRF-Token"] = session.json()["csrf_token"]
    return session.json()["account"]["id"]


async def issue_recovery_link(directory: Path, endpoint: str, account_id: str) -> str:
    env_file = directory / "operator.env"
    env_file.write_text(
        "POWERCONTEXT_SERVER_ACCESS_MODE=enforced\n"
        f"POWERCONTEXT_SERVER_AUTH_TOKEN={ADMIN_AUTHORIZATION_VALUE}\nPOWERCONTEXT_SERVER_PUBLIC_URL={endpoint}\n"
    )
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("powercontext")),
        "server",
        "password-reset",
        account_id,
        "--env-file",
        str(env_file),
        cwd=directory,
        env={k: v for k, v in os.environ.items() if not k.startswith("POWERCONTEXT_SERVER_")},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, stderr.decode()
    assert ADMIN_AUTHORIZATION_VALUE.encode() not in stdout + stderr
    (link,) = stdout.decode().splitlines()
    assert link.partition("#")[0] == f"{endpoint}/dashboard/reset"
    (code,) = parse_qs(urlsplit(link).fragment)["code"]
    assert code and code.encode() not in stderr
    return link
