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


"""Browser onboarding after a committed registration loses its response."""

import asyncio
import os
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlsplit

import pytest

from tests.e2e.plugin_server import running_server


@pytest.mark.anyio
async def test_invited_user_resumes_registration_with_the_saved_token(tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as pw:
        executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
        if not await asyncio.to_thread(Path(executable).is_file):
            pytest.skip("Chromium is required for browser acceptance.")
        async with (
            running_server(tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}) as server,
            await pw.chromium.launch(executable_path=executable) as browser,
        ):
            invitation = await server.post(
                "/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": "owner@example.test"}
            )
            invitation.raise_for_status()
            code = invitation.json()["invitation_code"]
            page = await browser.new_page(base_url=str(server.base_url))
            await page.goto("/dashboard/home?lang=en")
            await page.get_by_text("Register with an invitation code", exact=True).click()
            candidate = page.get_by_label("Access token", exact=True).last
            await page.get_by_role("button", name="Show", exact=True).click()
            saved = await candidate.input_value()
            await page.get_by_label("Invitation code", exact=True).fill(code)
            await page.get_by_label("I have saved my access token").check()

            async def lose_confirmation(route):
                await route.fetch()
                await route.abort()

            await page.route("**/v1/org-registration", lose_confirmation, times=1)
            await page.get_by_role("button", name="Register and sign in").click()
            await playwright.expect(page.get_by_role("alert")).to_contain_text("Retry with the same invitation code")
            session = await server.get("/v1/my/org-session", headers={"Authorization": f"Bearer {saved}"})
            session.raise_for_status()
            assert session.json()["org_slug"] == "example"

            await page.reload()
            await page.get_by_text("Register with an invitation code", exact=True).click()
            await candidate.fill(saved)
            await page.get_by_label("Invitation code", exact=True).fill(code)
            await page.get_by_label("I have saved my access token").check()
            await page.get_by_role("button", name="Register and sign in").click()
            await page.wait_for_url("**/dashboard/home")
            await page.goto("/dashboard/my-organization?lang=en")
            await playwright.expect(page.get_by_text("owner@example.test", exact=True).first).to_be_visible()


@pytest.mark.anyio
async def test_recipient_registers_from_a_shared_invitation_and_can_resume(tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as pw:
        executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
        if not await asyncio.to_thread(Path(executable).is_file):
            pytest.skip("Chromium is required for browser acceptance.")
        async with (
            running_server(tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}) as server,
            await pw.chromium.launch(executable_path=executable) as browser,
        ):
            bootstrap = await server.post(
                "/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": "owner@example.test"}
            )
            bootstrap.raise_for_status()
            owner_token = token_hex(32)
            owner = await server.post(
                "/v1/org-registration",
                json={
                    "invitation_code": bootstrap.json()["invitation_code"],
                    "token_digest": sha256(owner_token.encode()).hexdigest(),
                },
            )
            owner.raise_for_status()
            admin = await browser.new_page(base_url=str(server.base_url))
            await admin.goto("/dashboard/home?lang=en")
            await admin.get_by_label("Access token", exact=True).first.fill(owner_token)
            await admin.get_by_role("button", name="Sign in", exact=True).click()
            await admin.wait_for_url("**/dashboard/home")
            await admin.goto("/dashboard/organization-invitations?lang=en")

            async def invite(email):
                await admin.get_by_label("Email", exact=True).fill(email)
                await admin.get_by_role("button", name="Invite member").click()
                return await admin.get_by_label("Join link", exact=True).input_value()

            old_link = await invite("withdrawn@example.test")
            await (
                admin
                .get_by_role("row")
                .filter(has_text="withdrawn@example.test")
                .get_by_role("button", name="Cancel invitation")
                .click()
            )
            recipient = await browser.new_page(base_url=str(server.base_url))
            await recipient.goto(old_link)
            await recipient.locator(".display-preferences button").click()
            await recipient.get_by_role("link", name="English").click()
            await playwright.expect(recipient.get_by_role("alert")).to_contain_text("Invitation unavailable")
            await playwright.expect(recipient.get_by_text("withdrawn@example.test")).to_have_count(0)

            link = await invite("recipient@example.test")
            parts = urlsplit(link)
            assert parts.path == "/dashboard/join" and not parts.query and parts.fragment
            await admin.goto("/dashboard/organization-invitations")
            row = admin.get_by_role("row").filter(has_text="recipient@example.test")
            await row.get_by_role("button", name="Show join link").click()
            assert await admin.get_by_label("Join link", exact=True).input_value() == link
            await admin.context.grant_permissions(["clipboard-read", "clipboard-write"])
            await admin.get_by_role("button", name="Copy join link").click()
            assert await admin.evaluate("navigator.clipboard.readText()") == link

            requested_urls = []
            recipient.on("request", lambda request: requested_urls.append(request.url.split("#")[0]))
            await recipient.goto(link)
            await playwright.expect(recipient.get_by_role("heading", name="Join Example")).to_be_visible()
            await playwright.expect(recipient.get_by_text("recipient@example.test", exact=True)).to_be_visible()
            await playwright.expect(recipient.get_by_text("Collaborator", exact=True)).to_be_visible()
            token = recipient.get_by_label("Access token", exact=True).last
            saved = await token.input_value()
            await recipient.get_by_label("I have saved my access token").check()

            async def lose_confirmation(route):
                await route.fetch()
                await route.abort()

            await recipient.route("**/v1/org-registration", lose_confirmation, times=1)
            await recipient.get_by_role("button", name="Join organization", exact=True).click()
            await playwright.expect(recipient.get_by_role("alert")).to_contain_text(
                "Retry with the same invitation code"
            )
            await recipient.reload()
            await playwright.expect(recipient.get_by_text("recipient@example.test", exact=True)).to_have_count(0)
            await recipient.get_by_role("button", name="Resume registration with a saved token").click()
            await token.fill(saved)
            await recipient.get_by_label("I have saved my access token").check()
            await recipient.get_by_role("button", name="Join organization", exact=True).click()
            await recipient.wait_for_url("**/dashboard/home")
            # Cancelling from an out-of-date roster must not remove an account that just joined.
            async with admin.expect_response(lambda response: response.request.is_navigation_request()) as cancellation:
                await row.get_by_role("button", name="Cancel invitation").click()
            assert (await cancellation.value).status == 409
            await recipient.goto("/dashboard/my-organization")
            await playwright.expect(recipient.get_by_text("recipient@example.test", exact=True).first).to_be_visible()
            assert all(parts.fragment not in url for url in requested_urls)
