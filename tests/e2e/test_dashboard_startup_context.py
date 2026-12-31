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

"""A signed-in Dashboard session controls whether a memory reaches session startup context."""

import asyncio
import re
from html import unescape
from typing import Any

import httpx
from pydantic import SecretStr

from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.e2e.atomic_memory_migration_backend import MigrationBackend
from tests.e2e.server_storage import prepare_server_database

TOKEN = "startup-selection-acceptance"  # noqa: S105 -- test-only Server credential
BASE_URL = "http://test"


def _startup_form(html: str) -> dict[str, Any]:
    form = re.search(r'<form[^>]*action="(/dashboard/notes/startup-context[^"]*)"[^>]*>(.*?)</form>', html, re.S)
    assert form is not None, html
    data = {
        name: unescape(value)
        for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form[2])
    }
    return {"path": unescape(form[1]), "data": data, "headers": {"Origin": BASE_URL}}


def test_signed_in_dashboard_selection_controls_three_bootstrap_responses(migration_backend: MigrationBackend) -> None:
    settings = ServerSettings(
        database=migration_backend.config,
        runtime=RuntimeConfig(artifact_processing_families=()),
        dashboard=DashboardConfig(enabled=True),
        access=AccessControlConfig(mode="enforced"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr(TOKEN)),
        mcp=McpConfig(enabled=False),
    )
    prepare_server_database(settings, evidence_dir=migration_backend.directory / "migration-evidence")
    app = create_server_app(settings=settings)
    labels = CATALOGS["en"]

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=transport, base_url=BASE_URL, headers={"Authorization": f"Bearer {TOKEN}"}
            ) as host,
            httpx.AsyncClient(transport=transport, base_url=BASE_URL) as browser,
        ):
            created = await host.post(
                "/v1/scopes",
                json={"title": "Startup selection", "summary": "Isolated startup scope", "idempotency_key": "startup"},
            )
            assert created.status_code == 201, created.text
            scope = created.json()["scope_id"]
            remembered = await host.post(
                "/v1/memory/remember",
                json={"scope_id": scope, "kind": "convention", "text": "Run tests with `make test`"},
            )
            assert remembered.status_code == 200, remembered.text
            ref = remembered.json()["records"][0]["artifact"]
            tags_path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}/tags"
            initial = await host.get(tags_path)
            tagged = await host.put(
                tags_path, json={"tags": ["testing"]}, headers={"If-Match": initial.headers["ETag"]}
            )
            assert tagged.status_code == 200, tagged.text

            async def bootstrap(event_id: str, *, enabled: bool = True) -> dict[str, Any]:
                body = {"scope_id": scope, "lifecycle": "startup", "integration": "acceptance", "event_id": event_id}
                if enabled:
                    body.update(enabled=True, max_bytes=4096)
                response = await host.post("/v1/context/bootstrap", json=body)
                assert response.status_code == 200, response.text
                return response.json()

            pages: list[str] = []

            async def dashboard(method: str, path: str, **kwargs) -> httpx.Response:
                response = await browser.request(method, path, **kwargs)
                pages.append(response.text)
                return response

            assert (await dashboard("GET", "/dashboard/notes")).status_code == 401
            login = await dashboard("POST", "/dashboard/session", headers={"Origin": BASE_URL}, data={"token": TOKEN})
            assert login.status_code in {200, 303}, login.text
            assert (await browser.get("/v1/scopes")).status_code == 401

            before = await bootstrap("evt-1")
            assert before["status"] == "empty"
            assert ref not in [item["artifact"] for item in before["items"]]

            notes = {"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"}
            page = await dashboard("GET", "/dashboard/notes", params=notes)
            assert page.status_code == 200, page.text
            assert labels["startup_context_unselected"] in page.text
            added = await dashboard("POST", **_startup_form(page.text))
            assert added.status_code == 303, added.text
            confirmed = await dashboard("GET", added.headers["location"])
            assert labels["startup_context_selected"] in confirmed.text
            assert labels["startup_context_added"] in confirmed.text
            assert (await host.get(tags_path)).json()["tags"] == ["bootstrap-context", "testing"]

            selected = await bootstrap("evt-2")
            assert selected["status"] == "ready"
            assert [item["artifact"] for item in selected["items"]] == [ref]
            assert "make test" in selected["content"]

            not_enabled = await bootstrap("evt-x", enabled=False)
            assert (not_enabled["status"], not_enabled["reason"]) == ("skipped", "disabled")

            removed = await dashboard("POST", **_startup_form(confirmed.text))
            assert removed.status_code == 303, removed.text
            assert labels["startup_context_removed"] in (await dashboard("GET", removed.headers["location"])).text

            after = await bootstrap("evt-3")
            assert after["status"] == "empty"
            assert ref not in [item["artifact"] for item in after["items"]]
            assert (await host.get(tags_path)).json()["tags"] == ["testing"]
            head = await host.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}")
            assert head.json()["revision"] == ref["revision"] == 1
            stale = await dashboard("POST", **_startup_form(confirmed.text))
            assert stale.status_code == 303, stale.text
            conflict = await dashboard("GET", stale.headers["location"])
            assert labels["startup_context_error_conflict"] in conflict.text
            assert (await host.get(tags_path)).json()["tags"] == ["testing"]
            assert all(TOKEN not in text for text in pages)

    asyncio.run(scenario())
