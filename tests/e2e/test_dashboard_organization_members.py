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

import asyncio
import os
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

import pytest

from tests.e2e.plugin_server import running_server


@pytest.fixture
async def organization_browser(tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as pw:
        executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
        if not await asyncio.to_thread(Path(executable).is_file):
            pytest.skip("Chromium is required for browser acceptance.")
        async with (
            running_server(tmp_path, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}) as server,
            await pw.chromium.launch(executable_path=executable) as browser,
        ):

            async def register(invitation, name):
                invitation.raise_for_status()
                token = token_urlsafe(32)
                response = await server.post(
                    "/v1/org-registration",
                    json={
                        "invitation_code": invitation.json()["invitation_code"],
                        "token_digest": sha256(token.encode()).hexdigest(),
                        "name": name,
                    },
                )
                response.raise_for_status()
                return token

            bootstrap = await server.post(
                "/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": "owner@example.test"}
            )
            owner = await register(bootstrap, "Jules")
            invitation = await server.post(
                "/v1/orgs/example/members/invite",
                headers={"Authorization": f"Bearer {owner}"},
                json={"email": "taylor@example.test", "org_member_kind": "collaborator"},
            )
            member = await register(invitation, "Taylor")

            yield server, browser, owner, member


async def signed_in_page(browser, base_url, token):
    page = await browser.new_page(base_url=str(base_url))
    await page.goto("/dashboard/home?lang=en")
    await page.get_by_label("Access token", exact=True).first.fill(token)
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await page.wait_for_url("**/dashboard/home")
    return page


@pytest.mark.anyio
async def test_organization_admin_confirms_member_removal_in_dashboard(organization_browser):
    expect = pytest.importorskip("playwright.async_api").expect

    server, browser, owner, member = organization_browser
    page = await signed_in_page(browser, server.base_url, owner)
    await page.goto("/dashboard/organization-members?lang=en")
    row = page.get_by_role("row").filter(has_text="taylor@example.test")
    trigger = row.get_by_role("button", name="Remove Taylor from organization")
    await trigger.click()
    dialog = page.get_by_role("dialog", name="Remove Taylor from Example?")
    await expect(dialog).to_be_visible()
    await dialog.get_by_role("button", name="Cancel").click()
    await expect(dialog).to_be_hidden()
    await expect(row).to_be_visible()

    await trigger.click()
    await dialog.get_by_role("button", name="Remove from organization").click()
    await expect(row).to_have_count(0)
    member_headers = {"Authorization": f"Bearer {member}"}
    assert (await server.get("/v1/my/orgs", headers=member_headers)).json() == []
    assert (await server.get("/v1/access/me", headers=member_headers)).status_code == 200


@pytest.mark.anyio
async def test_project_work_follows_explicit_memory_grants(organization_browser):
    expect = pytest.importorskip("playwright.async_api").expect

    server, browser, owner, member = organization_browser
    admin = await signed_in_page(browser, server.base_url, owner)
    await admin.goto("/dashboard/organization-projects?lang=en")
    await admin.get_by_role("link", name="Create project").click()
    await admin.get_by_label("Project name", exact=True).fill("Search")
    await admin.get_by_label("Members", exact=True).select_option(label="Taylor · taylor@example.test")
    await admin.get_by_label("Project memory access", exact=True).select_option(label="Can contribute")
    await admin.get_by_role("button", name="Create and open project").click()
    await expect(admin.get_by_role("heading", name="Search")).to_be_visible()
    await expect(admin.get_by_role("link", name="Open project memory")).to_be_visible()

    collaborator = await signed_in_page(browser, server.base_url, member)
    await collaborator.goto("/dashboard/my-projects?lang=en")
    await collaborator.get_by_role("link", name="Search", exact=True).click()
    await expect(collaborator.get_by_role("heading", name="Search")).to_be_visible()
    project_url = collaborator.url
    scope = await collaborator.get_by_label("Project Scope ID").input_value()
    await collaborator.context.grant_permissions(["clipboard-read", "clipboard-write"])
    await collaborator.get_by_role("button", name="Copy Scope ID").click()
    assert await collaborator.evaluate("navigator.clipboard.readText()") == scope
    saved = await server.post(
        "/v1/memory/remember",
        headers={"Authorization": f"Bearer {member}"},
        json={"scope_id": scope, "kind": "fact", "text": "Search uses a fixed query set."},
    )
    saved.raise_for_status()
    await collaborator.reload()
    await expect(collaborator.get_by_role("link", name="Search uses a fixed query set.")).to_be_visible()
    await collaborator.get_by_role("link", name="Open project memory").click()
    await expect(collaborator.get_by_text("Search uses a fixed query set.", exact=True).first).to_be_visible()

    await admin.goto("/dashboard/my-projects?lang=en")
    await expect(admin.get_by_role("link", name="Search", exact=True)).to_be_visible()
    await admin.goto("/dashboard/organization-projects?lang=en")
    await admin.get_by_role("link", name="Search", exact=True).click()
    await expect(admin.get_by_role("link", name="Open memory", exact=True)).to_be_visible()
    await admin.get_by_role("button", name="Revoke Taylor's Can contribute permission").click()
    for url, status in ((project_url, 404), (f"/dashboard/notes?scope={scope}&lang=en", 403)):
        denied = await collaborator.goto(url)
        assert denied.status == status
        await expect(collaborator.get_by_role("link", name="Back to my projects")).to_be_visible()
        await expect(collaborator.get_by_role("link", name="Open personal memory")).to_be_visible()
        await expect(collaborator.get_by_role("heading", name="Search")).to_have_count(0)
        assert scope not in await collaborator.content()
    await collaborator.get_by_role("link", name="Open personal memory").click()
    await expect(collaborator.get_by_role("heading", name="No memories yet").first).to_be_visible()

    create = "/dashboard/organization-projects?view=create&lang=en"
    response = await admin.request.post(
        create,
        headers={"Origin": str(server.base_url)},
        form={
            "action": "create",
            "name": "Incomplete",
            "account": "unknown",
            "role": "scope.viewer",
        },
    )
    assert response.status == 403
    await admin.goto("/dashboard/organization-projects?lang=en")
    await expect(admin.get_by_role("link", name="Incomplete")).to_have_count(0)
    await admin.get_by_role("link", name="Create project").click()
    await admin.get_by_label("Project name", exact=True).fill("Index")
    await admin.get_by_role("button", name="Create and open project").click()
    await expect(admin.get_by_role("heading", name="Index")).to_be_visible()
    await expect(admin.get_by_role("link", name="Open project memory")).to_be_visible()


@pytest.mark.anyio
async def test_promoted_admin_can_manage_project_grants_without_memory_access(organization_browser):
    expect = pytest.importorskip("playwright.async_api").expect

    server, browser, owner, member = organization_browser
    headers = {"Authorization": f"Bearer {owner}"}
    project = await server.post("/v1/orgs/example/projects", headers=headers, json={"name": "Roadmap"})
    project.raise_for_status()
    (membership,) = (await server.get("/v1/my/orgs", headers={"Authorization": f"Bearer {member}"})).json()
    edit = f"/v1/orgs/example/members/{membership['id']}/edit"
    promoted = await server.post(edit, headers=headers, json={"member_kind": "admin"})
    promoted.raise_for_status()

    page = await signed_in_page(browser, server.base_url, member)
    await page.goto("/dashboard/my-projects?lang=en")
    await expect(page.get_by_role("link", name="Roadmap")).to_have_count(0)
    await page.goto("/dashboard/organization-projects?lang=en")
    await page.get_by_role("link", name="Roadmap").click()
    await expect(page.get_by_role("heading", name="Roadmap")).to_be_visible()
    await expect(page.get_by_role("link", name="Open memory", exact=True)).to_have_count(0)
    await expect(page.get_by_role("button", name="Grant access")).to_be_visible()
    await page.get_by_label("Members", exact=True).select_option(label="Taylor")
    await page.get_by_label("Role", exact=True).select_option(value="scope.viewer")
    await page.get_by_role("button", name="Grant access").click()
    await expect(page.get_by_role("link", name="Open memory", exact=True)).to_be_visible()
    await page.get_by_role("button", name="Revoke Taylor's Can view permission").click()
    await expect(page.get_by_role("link", name="Open memory", exact=True)).to_have_count(0)
    await expect(page.get_by_role("button", name="Grant access")).to_be_visible()

    # A direct Scope role survives demotion, but does not confer organization or memory access.
    await page.get_by_label("Members", exact=True).select_option(label="Taylor")
    await page.get_by_label("Role", exact=True).select_option(value="scope.admin")
    await page.get_by_role("button", name="Grant access").click()
    await expect(
        page.get_by_role("button", name="Revoke Taylor's Project Scope administrator permission")
    ).to_be_visible()
    demoted = await server.post(edit, headers=headers, json={"member_kind": "collaborator"})
    demoted.raise_for_status()
    response = await page.reload()
    assert response.status == 403
    await expect(page.get_by_role("button", name="Grant access")).to_have_count(0)

    scope = project.json()["scope_id"]
    delegated = {"Authorization": f"Bearer {member}"}
    bindings = await server.post(
        "/v1/access/bindings/list",
        headers=delegated,
        json={"management_resource": {"type": "scope", "scope_id": scope}},
    )
    assert bindings.status_code == 200, bindings.text
    assert (await server.get(f"/v1/scopes/{scope}", headers=delegated)).status_code == 403
