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

"""在启用权限控制的 Dashboard 中验证会话启动选择。"""

import asyncio
import os
from pathlib import Path

import pytest

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server


def test_dashboard_startup_selection(tmp_path):
    playwright = pytest.importorskip("playwright.async_api")

    async def scenario():
        async with (
            running_server(tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}) as client,
            playwright.async_playwright() as pw,
        ):
            executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
            if not await asyncio.to_thread(Path(executable).exists):
                pytest.skip("Install Chromium or set POWERCONTEXT_TEST_CHROMIUM")
            created = await client.post(
                "/v1/scopes",
                json={"title": "Release engineering", "summary": "Prepare a release", "idempotency_key": "release"},
            )
            scope = created.raise_for_status().json()["scope_id"]
            memory = await client.post(
                "/v1/memory/remember",
                json={
                    "scope_id": scope,
                    "kind": "constraint",
                    "text": "Run tests with `make test`",
                },
            )
            ref = memory.raise_for_status().json()["records"][0]["artifact"]
            base = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
            tags = (await client.get(base + "/tags")).raise_for_status()
            (
                await client.put(base + "/tags", headers={"If-Match": tags.headers["etag"]}, json={"tags": ["Testing"]})
            ).raise_for_status()

            async def observe(event, selected):
                # 宿主单独验证三次启动请求。浏览器只用登录会话操作标签。
                response = await client.post(
                    "/v1/context/bootstrap",
                    json={
                        "scope_id": scope,
                        "enabled": True,
                        "integration": "acceptance",
                        "lifecycle": "startup",
                        "max_bytes": 4096,
                        "event_id": event,
                    },
                )
                items = response.raise_for_status().json()["items"]
                assert [item["artifact"] for item in items] == ([ref] if selected else [])
                actual = (await client.get(base + "/tags")).raise_for_status().json()["tags"]
                assert set(actual) == ({"Testing", "bootstrap-context"} if selected else {"Testing"})
                assert (await client.get(base)).raise_for_status().json()["revision"] == 1

            browser = await pw.chromium.launch(executable_path=executable)
            try:
                context = await browser.new_context(base_url=str(client.base_url), reduced_motion="reduce")
                page = await context.new_page()
                writes = []
                context.on("request", lambda r: writes.append(r) if "/notes/startup?" in r.url else None)
                url = f"/dashboard/notes?scope={scope}&lang=en"
                await page.goto(url)
                await page.locator("input[name=token]").fill(ADMIN_AUTHORIZATION_VALUE)
                async with page.expect_response(lambda response: response.url.endswith("/dashboard/session")):
                    await page.locator('button[type="submit"]').click()
                await page.goto(url)
                panel = page.get_by_role("region", name="Session startup")
                expect = playwright.expect
                await expect(panel).to_contain_text("Not selected")
                await observe("before", False)
                await panel.get_by_text("Select for startup").click()
                await panel.get_by_text("Cancel").click()
                assert not writes

                second = await context.new_page()
                await second.goto(url)
                stale = second.get_by_role("region", name="Session startup")
                await stale.get_by_text("Select for startup").click()
                await panel.get_by_text("Select for startup").click()
                await panel.get_by_text("Confirm selection").click()
                await expect(panel).to_contain_text("Selected")
                await observe("selected", True)
                async with second.expect_response(lambda r: "/notes/startup?" in r.url) as conflict:
                    await stale.get_by_text("Confirm selection").click()
                assert (await conflict.value).status == 412
                await expect(stale.get_by_role("alert")).to_contain_text("Reload")
                await page.reload()
                await expect(panel).to_contain_text("Selected")
                await panel.get_by_text("Remove from startup").click()
                await panel.get_by_text("Confirm removal").click()
                await expect(panel).to_contain_text("Not selected")
                await observe("removed", False)
                assert len(writes) == 3
                assert all("authorization" not in request.headers for request in writes)
                assert ADMIN_AUTHORIZATION_VALUE not in await page.content()
            finally:
                await browser.close()

    asyncio.run(scenario())
