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

"""Confirm, cancel and conflict handling for session startup selection in a real browser and Server."""

import asyncio
import os
from pathlib import Path

import pytest

from powercontext.server.dashboard.preferences import CATALOGS
from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server


def test_cancel_sends_no_request_and_second_window_conflict_prompts_reload(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.async_api")
    labels = CATALOGS["en"]

    async def scenario() -> None:
        async with (
            running_server(
                tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}, startup_seconds=120
            ) as host,
            playwright.async_playwright() as runtime,
        ):
            executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", runtime.chromium.executable_path)
            if not await asyncio.to_thread(Path(executable).exists):
                pytest.skip("Install Chromium with playwright install chromium, or set POWERCONTEXT_TEST_CHROMIUM")
            created = await host.post(
                "/v1/scopes", json={"title": "Startup browser", "summary": "Browser", "idempotency_key": "browser"}
            )
            assert created.status_code == 201, created.text
            scope = created.json()["scope_id"]
            memory = await host.post(
                f"/v1/scopes/{scope}/artifacts",
                json={
                    "family": "atomic-memory",
                    "content": {"kind": "convention", "text": "Run tests with `make test`"},
                },
            )
            assert memory.status_code == 201, memory.text
            artifact = memory.json()["artifact_id"]
            tags_path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/tags"
            etag = (await host.get(tags_path)).headers["ETag"]
            tagged = await host.put(tags_path, json={"tags": ["testing"]}, headers={"If-Match": etag})
            assert tagged.status_code == 200, tagged.text
            notes = f"{host.base_url}/dashboard/notes?scope={scope}&artifact={artifact}&revision=1&lang=en"

            browser = await runtime.chromium.launch(executable_path=executable)
            try:
                context = await browser.new_context(viewport={"width": 1440, "height": 1000})
                first = await context.new_page()
                errors = []
                first.on("pageerror", lambda error: errors.append(error))
                await first.goto(notes)
                await first.locator('input[name="token"]').fill(ADMIN_AUTHORIZATION_VALUE)
                await first.locator('button[type="submit"]').click()
                await first.wait_for_url("**/dashboard/notes?**")
                card = first.locator("#note-reading [data-startup-context]")
                await playwright.expect(card).to_contain_text(labels["startup_context_unselected"])

                writes = []
                first.on("request", lambda request: writes.append(request.url) if request.method != "GET" else None)
                confirmation = card.locator("[data-startup-confirm]")
                await confirmation.locator("summary").click()
                await playwright.expect(confirmation.locator("form")).to_be_visible()
                await playwright.expect(confirmation).to_contain_text(
                    labels["startup_context_scope_explain"].format(scope="Startup browser")
                )
                await confirmation.locator("[data-startup-cancel]").click()
                assert await confirmation.evaluate("element => element.open") is False
                assert writes == []

                second = await context.new_page()
                await second.goto(notes)
                second_card = second.locator("#note-reading [data-startup-context]")
                await playwright.expect(second_card).to_contain_text(labels["startup_context_unselected"])

                await confirmation.locator("summary").click()
                await confirmation.locator('button[type="submit"]').click()
                await playwright.expect(card).to_contain_text(labels["startup_context_added"])

                await second_card.locator("[data-startup-confirm] summary").click()
                await second_card.locator('[data-startup-confirm] button[type="submit"]').click()
                await playwright.expect(second_card.get_by_role("alert")).to_contain_text(
                    labels["startup_context_error_conflict"]
                )
                await playwright.expect(second_card.locator("form")).to_have_count(0)
                await second_card.locator("[data-startup-reload]").click()
                await playwright.expect(second_card).to_contain_text(labels["startup_context_selected"])
                await playwright.expect(second_card.get_by_role("alert")).to_have_count(0)
                assert (await host.get(tags_path)).json()["tags"] == ["bootstrap-context", "testing"]

                await second_card.locator("[data-startup-confirm] summary").click()
                await second_card.locator('[data-startup-confirm] button[type="submit"]').click()
                await playwright.expect(second_card).to_contain_text(labels["startup_context_removed"])
                await first.reload()
                await playwright.expect(card).to_contain_text(labels["startup_context_unselected"])
                assert ADMIN_AUTHORIZATION_VALUE not in await first.content()
                assert ADMIN_AUTHORIZATION_VALUE not in await second.content()
                assert errors == []
            finally:
                await browser.close()
            assert (await host.get(tags_path)).json()["tags"] == ["testing"]

    asyncio.run(scenario())
