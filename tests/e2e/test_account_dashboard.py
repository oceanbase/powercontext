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

"""Walk invitation, password, and revocation flows against a real local Server."""

import asyncio
import json
import os
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from secrets import token_urlsafe

import httpx
import pytest

from tests.e2e.account_client import EMAIL, browser_client, issue_recovery_link, register_owner
from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server


@pytest.fixture
async def chromium():
    required = os.environ.get("POWERCONTEXT_TEST_ACCOUNT_BROWSER") == "1"
    playwright = (import_module if required else pytest.importorskip)("playwright.async_api")
    async with playwright.async_playwright() as pw:
        executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
        if not required and not await asyncio.to_thread(Path(executable).exists):
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_CHROMIUM")
        browser = await pw.chromium.launch(executable_path=executable)
        try:
            yield browser, playwright.expect
        finally:
            await browser.close()


@pytest.mark.anyio
async def test_member_account_in_browser(tmp_path: Path, chromium):
    browser, expect = chromium
    async with running_server(
        tmp_path, public_cli=True, extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
    ) as admin:
        secrets = await _walk_account(admin, browser, expect)
    log = (tmp_path / "server.log").read_text()
    assert all(value not in log for value in secrets)


async def _login(page, email, password, *, personal_scope=None):
    await page.goto("/dashboard/login?lang=en")
    await page.fill("#email", email)
    await page.fill("#password", password)
    target = "/dashboard/home" if personal_scope else "/dashboard/account"
    async with page.expect_response("**" + target) as destination:
        await page.click("form:has(#password) button")
    assert (await destination.value).status == 200
    await page.wait_for_url("**" + target)
    if personal_scope:
        assert await page.input_value("#scope") == personal_scope
        await page.locator('a[href="/dashboard/account"]').wait_for()
    else:
        await page.locator("#organizations").wait_for()


async def _walk_invitations(browser, page, context, origin, session_response, expect):
    member_email = "josé@example.test"
    member_password = token_urlsafe(24)

    async def invite():
        await page.fill("#invitee", member_email)
        await page.click("#invite button")
        dialog = page.get_by_role("dialog", name="Invitation link")
        field = dialog.get_by_role("textbox")
        await expect(field).to_be_visible()
        assert await field.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")
        link = await field.input_value()
        assert link.startswith(origin + "/dashboard/join#code=")
        await dialog.get_by_role("button", name="Copy").click()
        await expect(dialog).to_be_hidden()
        assert await page.evaluate("navigator.clipboard.readText()") == link
        return link

    async def remove():
        members = await context.request.get("/v1/orgs/example/members")
        member_id = next(item["id"] for item in await members.json() if item["account_email"] == member_email)
        headers = {"Origin": origin, "X-CSRF-Token": (await session_response.json())["csrf_token"]}
        assert (await context.request.delete("/v1/orgs/example/members/" + member_id, headers=headers)).status == 204

    invitation = await invite()
    invited = await browser.new_page(base_url=origin)
    await invited.goto(invitation)
    await expect(invited.locator("#email")).to_have_value(member_email)
    assert "#" not in invited.url
    # A preview is not a reservation. The inviter can revoke the link before submission.
    await remove()
    replacement = await invite()
    assert replacement != invitation
    await invited.fill("#new-password", member_password)
    async with invited.expect_response("**/v1/org-registration") as revoked:
        await invited.click("#register button")
    assert (await revoked.value).status == 403
    assert (await invited.request.get("/v1/auth/session")).status == 401
    async with invited.expect_response(
        lambda response: response.url.endswith("/dashboard/join") and response.request.method == "POST"
    ) as preview:
        await invited.goto(replacement)
    assert (await preview.value).status == 200
    await expect(invited.locator("#new-password")).to_have_value("")
    await invited.fill("#name", "Chen")
    await invited.fill("#new-password", member_password)
    await invited.click("#register button")
    await invited.wait_for_url("**/dashboard/home?scope=*")
    member_scope = await invited.input_value("#scope")
    await invited.click('form[action="/dashboard/logout"] button')
    await invited.wait_for_url("**/dashboard/login")
    await _login(invited, member_email, member_password, personal_scope=member_scope)
    await invited.click('form[action="/dashboard/logout"] button')
    await invited.wait_for_url("**/dashboard/login")

    await remove()
    for decision in ("Decline", "Accept invitation"):
        await page.fill("#invitee", member_email)
        async with page.expect_response("**/v1/orgs/example/members/invite") as invitation_response:
            await page.click("#invite button")
        assert (await invitation_response.value).status == 200
        if decision == "Decline":
            await _login(invited, member_email, member_password)
        else:
            await invited.reload()
        organizations = invited.locator("#organizations")
        await expect(organizations.get_by_text("Example", exact=True)).to_have_count(1)
        await expect(organizations).not_to_contain_text("collaborator")
        await organizations.get_by_role("button", name=decision).click()
        if decision == "Decline":
            await expect(organizations).to_have_text("No entries.")
            assert (await invited.request.get("/v1/my/org-session")).status in {403, 404}
        else:
            await expect(organizations).to_contain_text("collaborator")
            assert (await invited.request.get("/v1/my/org-session")).status == 200
    await invited.close()
    return (invitation.split("#code=")[1], replacement.split("#code=")[1]), member_password


async def _walk_account(admin, browser, expect):
    origin = str(admin.base_url).rstrip("/")
    email = "owner@example.test"
    password = token_urlsafe(24)
    bootstrap = await admin.post("/v1/org-bootstrap", json={"name": "Example", "slug": "example", "email": email})
    assert bootstrap.status_code == 200, bootstrap.text
    code = bootstrap.json()["invitation_code"]
    context = await browser.new_context(base_url=origin, permissions=["clipboard-read", "clipboard-write"])
    page = await context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    await page.goto("/dashboard/join?lang=en#code=" + code)
    await expect(page.locator("#email")).to_have_value(email)
    assert code not in page.url
    await page.fill("#name", "Mei")
    await page.fill("#new-password", password)
    await page.click("#register button")
    await page.wait_for_url("**/dashboard/home?scope=*")
    scope_id = await page.input_value("#scope")
    await page.locator('a[href="/dashboard/account"]').click()
    await expect(page.locator("#account-name")).to_have_text("Mei")
    session_response = await context.request.get("/v1/auth/session")
    account_id = (await session_response.json())["account"]["id"]
    (cookie,) = [item for item in await context.cookies() if item["name"] == "pc_session"]
    assert cookie["httpOnly"] and cookie["sameSite"] == "Lax"
    assert cookie["value"] not in await page.content()
    assert cookie["value"] not in await page.evaluate("document.cookie")
    invitation_codes, member_password = await _walk_invitations(
        browser, page, context, origin, session_response, expect
    )
    await page.fill("#password", password)
    async with page.expect_response("**/v1/auth/reauthenticate") as reauth:
        await page.click("#reauth button")
    assert (await reauth.value).status == 204
    await page.fill("#token-name", "Search")
    picker = page.get_by_role("combobox", name="Selected Scopes")
    await picker.fill("Mei")
    await page.get_by_role("option").filter(has_text=scope_id).click()
    await page.get_by_role("button", name="Create token", exact=True).click()
    dialog = page.get_by_role("dialog", name="Personal access token")
    token = await dialog.get_by_role("textbox").input_value()
    assert token.startswith("pc_pat_")
    await page.keyboard.press("Escape")
    await expect(dialog).to_be_hidden()
    await expect(page.locator("#value")).to_have_value("")
    async with httpx.AsyncClient(base_url=origin, headers={"Authorization": "Bearer " + token}) as agent:
        assert (await agent.get("/v1/scopes/" + scope_id)).status_code == 200
        resources = await agent.post(
            "/v1/access/resources/list", json={"resource_type": "scope", "action": "scope.read"}
        )
        assert resources.status_code == 200
        assert [item["scope_id"] for item in resources.json()["items"]] == [scope_id]
        revoke_token = page.locator("#tokens").get_by_role("button", name="Revoke", exact=True)
        await revoke_token.click()
        await expect(page.locator("#tokens")).to_contain_text("Revoked")
        assert (await agent.get("/v1/scopes/" + scope_id)).status_code == 401

    # Commit a second token and drop the HTTP response before the UI sees it.
    async def drop_response(route):
        response = await route.fetch()
        assert response.status == 201
        await route.abort()

    await page.fill("#token-name", "Interrupted")
    headers = {"Origin": origin, "X-CSRF-Token": (await session_response.json())["csrf_token"]}
    project = await context.request.post("/v1/orgs/example/projects", data={"name": "Search project"}, headers=headers)
    assert project.status == 201
    project_id = (await project.json())["scope_id"]
    await picker.fill("Search project")
    await expect(page.get_by_role("option").filter(has_text=project_id)).to_be_visible()
    await picker.press("Enter")
    await picker.fill("Mei")
    await page.get_by_role("option").filter(has_text=scope_id).click()
    await page.route("**/v1/my/tokens", drop_response, times=1)
    await page.get_by_role("button", name="Create token", exact=True).click()
    await expect(page.locator("#status")).to_be_visible()
    # Re-select the same scopes in the opposite order after the uncertain response.
    await picker.focus()
    await picker.press("Backspace")
    await picker.press("Backspace")
    for title, selected in (("Mei", scope_id), ("Search project", project_id)):
        await picker.fill(title)
        await page.get_by_role("option").filter(has_text=selected).click()
    await page.get_by_role("button", name="Create token", exact=True).click()
    await expect(page.locator("#status")).to_contain_text("cannot be displayed again")
    await expect(page.locator("#secret")).not_to_be_visible()
    current = [item for item in await (await context.request.get("/v1/my/tokens")).json() if not item["revoked_at"]]
    assert len(current) == 1 and set(current[0]["scope_ids"]) == {scope_id, project_id}
    await revoke_token.click()
    await expect(revoke_token).not_to_be_visible()
    second = await browser.new_context(base_url=origin)
    other = await second.new_page()
    await _login(other, email, password, personal_scope=scope_id)
    await page.reload()
    async with page.expect_response("**/v1/my/sessions/*") as revoked:
        await page.locator("#sessions").get_by_role("button", name="Revoke", exact=True).click()
    assert (await revoked.value).status == 204
    assert (await second.request.get("/v1/auth/session")).status == 401
    await _login(other, email, password, personal_scope=scope_id)
    changed = token_urlsafe(24)
    await page.fill("#current-password", password)
    await page.fill("#new-password", changed)
    async with page.expect_response("**/v1/auth/password") as change:
        await page.click("#change button")
    assert (await change.value).status == 204
    assert (await second.request.get("/v1/auth/session")).status == 401
    await expect(page.locator("#account-name")).to_have_text("Mei")
    await page.click('form[action="/dashboard/logout"] button')
    await page.wait_for_url("**/dashboard/login")
    assert (await context.request.get("/v1/auth/session")).status == 401
    recovery = await admin.post(f"/v1/admin/accounts/{account_id}/password-reset", json={})
    assert recovery.status_code == 201, recovery.text
    recovery_code = recovery.json()["code"]
    reset = token_urlsafe(24)
    await page.goto("/dashboard/reset#code=" + recovery_code)
    await page.fill("#new-password", reset)
    await page.click("#reset button")
    await page.wait_for_url("**/dashboard/login")
    await _login(page, email, reset, personal_scope=scope_id)
    assert all(
        all(secret not in url.split("#", 1)[0] for secret in (code, recovery_code, token, password, reset))
        for url in requests
    )
    assert not errors
    return (
        code,
        *invitation_codes,
        cookie["value"],
        recovery_code,
        token,
        password,
        member_password,
        changed,
        reset,
    )


@pytest.mark.anyio
async def test_token_scope_picker_preserves_choices_across_pages(tmp_path: Path, chromium):
    browser, expect = chromium
    env = {"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
    async with running_server(tmp_path, public_cli=True, extra_env=env) as admin, browser_client(admin) as owner:
        password = token_urlsafe(32)
        await register_owner(admin, owner, password)
        projects = set()
        for index in range(28):
            response = await owner.post("/v1/orgs/example/projects", json={"name": f"Picker project {index:02d}"})
            assert response.status_code == 201
            projects.add(response.json()["scope_id"])
        page = await browser.new_page(base_url=str(admin.base_url))
        page.set_default_timeout(10000)
        scope = (await owner.get("/v1/my/org-session")).json()["personal_scope_id"]
        await _login(page, EMAIL, password, personal_scope=scope)
        await page.locator('a[href="/dashboard/account"]').click()
        await page.set_viewport_size({"width": 412, "height": 915})
        await page.fill("#token-name", "Paged")
        picker = page.get_by_role("combobox", name="Selected Scopes")
        await picker.fill("Picker project")
        listing = await owner.get("/dashboard/scope-options", params={"query": "Picker project"})
        first_page = [item["scope_id"] for item in listing.json()["items"]]
        first = first_page[0]
        later = min(projects.difference(first_page))
        await page.get_by_role("option").filter(has_text=first).click()
        # The selected scope and its remove action must fit on a phone.
        remove = page.get_by_title("Remove", exact=True)
        await expect(remove).to_be_in_viewport()
        await remove.click()
        await expect(remove).to_have_count(0)
        await picker.fill("Picker project")
        await page.get_by_role("option").filter(has_text=first).click()
        await picker.fill("Picker project")
        await page.get_by_role("listbox").hover()
        await page.mouse.wheel(0, 3000)
        await page.get_by_role("option").filter(has_text=later).click()
        await page.get_by_role("button", name="Create token", exact=True).click()
        await expect(page.locator("#secret")).to_be_visible()
        await page.click("#hide")
        (token,) = (await owner.get("/v1/my/tokens")).json()
        assert set(token["scope_ids"]) == {first, later}
        await page.close()


@pytest.mark.anyio
async def test_cli_recovery_page_works_without_dashboard(tmp_path: Path, chromium):
    browser, expect = chromium
    async with running_server(tmp_path, public_cli=True) as admin:
        endpoint = str(admin.base_url).rstrip("/")
        email = "member@example.test"
        invitation = await admin.post("/v1/org-bootstrap", json={"name": "Team", "slug": "team", "email": email})
        async with httpx.AsyncClient(base_url=endpoint) as member:
            signup = await member.post(
                "/v1/org-registration",
                json={"invitation_code": invitation.json()["invitation_code"], "password": token_urlsafe(24)},
            )
            signup.raise_for_status()
            account_id = (await member.get("/v1/auth/session")).json()["account"]["id"]
            link = await issue_recovery_link(tmp_path, endpoint, account_id)
            page = await browser.new_page()
            failures = []
            page.on("response", lambda response: failures.append(response.status) if response.status >= 400 else None)
            await page.goto(link)
            await expect(page.locator("#code")).not_to_have_value("")
            assert "#" not in page.url
            replacement = token_urlsafe(24)
            await page.fill("#new-password", replacement)
            async with page.expect_response("**/v1/auth/password/reset") as reset:
                await page.click("#reset button")
            assert (await reset.value).status == 204
            await expect(page.locator("#reset")).to_be_hidden()
            await expect(page.get_by_role("status")).to_be_visible()
            assert not failures
            assert (await member.get("/v1/auth/session")).status_code == 401
            login = await member.post("/v1/auth/login", json={"email": email, "password": replacement})
            assert login.json()["account"]["id"] == account_id
            assert (await member.get("/dashboard/home")).status_code == 401


@pytest.mark.anyio
async def test_external_member_responds_to_invitation_without_local_session(tmp_path: Path, chromium):
    browser, expect = chromium
    token = token_urlsafe(24)
    identity_file = tmp_path / "identities.json"
    identity_file.write_text(
        json.dumps({
            "identities": [
                {
                    "credential_id": "operator",
                    "token_digest": sha256(ADMIN_AUTHORIZATION_VALUE.encode()).hexdigest(),
                    "subject": {"type": "user", "id": "operator"},
                },
                {
                    "credential_id": "external",
                    "token_digest": sha256(token.encode()).hexdigest(),
                    "subject": {"type": "user", "id": "external"},
                    "verified_email": "guest@example.test",
                },
            ]
        })
    )
    identity_file.chmod(0o600)
    environment = {
        "POWERCONTEXT_SERVER_AUTH_TOKEN": None,
        "POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE": str(identity_file),
        "POWERCONTEXT_SERVER_AUTH_ADMINISTRATORS": '["user:operator"]',
    }
    async with running_server(tmp_path, public_cli=True, extra_env=environment) as admin:
        endpoint = str(admin.base_url).rstrip("/")
        invitation = await admin.post(
            "/v1/org-bootstrap", json={"name": "Team", "slug": "team", "email": "owner@example.test"}
        )
        invitation.raise_for_status()
        async with httpx.AsyncClient(base_url=endpoint, headers={"Origin": endpoint}) as owner:
            assert (await owner.get("/dashboard/organizations")).status_code == 401
            signup = await owner.post(
                "/v1/org-registration",
                json={"invitation_code": invitation.json()["invitation_code"], "password": token_urlsafe(24)},
            )
            signup.raise_for_status()
            session = (await owner.get("/v1/auth/session")).json()
            invite = await owner.post(
                "/v1/orgs/team/members/invite",
                json={"email": "guest@example.test", "org_member_kind": "collaborator"},
                headers={"X-CSRF-Token": session["csrf_token"]},
            )
            assert invite.status_code == 200 and invite.json()["invitation_code"] is None
        # The authenticated host supplies the existing external credential on each request.
        page = await browser.new_page(base_url=endpoint, extra_http_headers={"Authorization": "Bearer " + token})
        await page.goto("/dashboard/organizations?lang=en")
        await page.get_by_role("button", name="Accept invitation").click()
        await expect(page.locator("#organizations")).to_contain_text("collaborator")
        assert token not in await page.content()
        assert token not in await page.evaluate("document.cookie")
        assert not any(cookie["name"].endswith("pc_session") for cookie in await page.context.cookies())
        session = await page.request.get("/v1/my/org-session")
        assert session.status == 200 and (await session.json())["org_slug"] == "team"
        assert (await admin.post("/v1/admin/accounts/external/password-reset", json={})).status_code == 404
    assert token not in (tmp_path / "server.log").read_text()


@pytest.mark.anyio
async def test_member_shares_and_manages_project_subscriptions(tmp_path: Path, chromium):
    browser, expect = chromium
    env = {
        "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
        "POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID": "processor",
    }
    async with running_server(tmp_path, public_cli=True, extra_env=env) as admin, browser_client(admin) as owner:
        password = token_urlsafe(32)
        await register_owner(admin, owner, password)
        project = (await owner.post("/v1/orgs/example/projects", json={"name": "Orders"})).json()
        scope = (await owner.get("/v1/my/org-session")).json()["personal_scope_id"]
        page = await browser.new_page(base_url=str(admin.base_url))
        page.set_default_timeout(7000)
        await _login(page, EMAIL, password, personal_scope=scope)
        assert (await admin.get("/dashboard/sharing/options?slug=example&mode=source")).status_code in (401, 403)
        await page.get_by_role("link", name="Memory sharing").click()
        await expect(page.locator("#my-id")).not_to_be_empty()
        member_id = await page.locator("#my-id").inner_text()
        await page.get_by_role("button", name="New share").click()
        await page.get_by_label("Share name").fill("Load testing")
        await expect(page.get_by_role("button", name="Create share")).to_be_disabled()
        await page.locator("#sources + .ts-wrapper .ts-control").click()
        await expect(page.locator("#sources-ts-dropdown")).to_contain_text("Personal workspace")
        await expect(page.locator("#sources-ts-dropdown")).not_to_contain_text("Orders")
        await page.locator("#sources-ts-dropdown .option").first.click()
        await page.get_by_role("button", name="Create share").click()
        await page.get_by_role("button", name="Add recipient").click()
        await page.get_by_role("combobox", name="Recipient").fill("Orders")
        await page.locator("#recipient-ts-dropdown .option").filter(has_text="Orders").click()
        await expect(page.get_by_role("button", name="Grant access")).to_be_enabled()
        await page.get_by_role("button", name="Grant access").click()
        await expect(page.locator("#editor")).to_be_visible()
        await page.check("#consent")
        await page.get_by_role("button", name="Grant access").click()
        await expect(page.locator("#outgoing")).to_contain_text("Pending")
        await page.get_by_role("button", name="Subscriptions", exact=True).click()
        await page.locator("#target + .ts-wrapper .ts-control").click()
        await page.locator("#target-ts-dropdown .option").filter(has_text="Orders").click()
        await page.get_by_role("button", name="Subscribe", exact=True).click()
        await expect(page.locator("#inbox")).to_contain_text("Subscribed")
        link = page.get_by_role("link", name="Choose experiences for Dream")
        await expect(link).to_have_attribute(
            "href",
            f"/dashboard/methods?scope={project['scope_id']}&kind=skill&generate=1&generation_mode=dream&evidence_type=experience",
        )
        response = await page.request.get(await link.get_attribute("href"))
        assert response.status == 200 and 'id="generation-evidence-type"' in await response.text()
        await page.set_viewport_size({"width": 390, "height": 800})
        await page.get_by_role("button", name="Unsubscribe", exact=True).click()
        await page.locator("#confirm-action").click()
        await expect(page.locator("#inbox")).to_contain_text("Stopped")
        await page.get_by_role("button", name="Auto-subscribe to this member").click()
        await page.locator("#confirm-action").click()
        await expect(page.get_by_role("button", name="Disable rule")).to_be_visible()
        await expect(page.locator("#inbox")).to_contain_text("Stopped")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.get_by_role("button", name="My shares", exact=True).click()
        await page.get_by_role("button", name="Edit sources").click()
        await page.locator("#sources + .ts-wrapper .remove").click()
        await page.get_by_role("button", name="Save sources").click()
        await expect(page.locator("#notice")).to_have_text("Saved")
        await page.reload()
        await expect(page.locator("#outgoing")).to_contain_text("Paused")
        await expect(page.locator("#outgoing")).to_contain_text("Stopped")
        await page.get_by_role("button", name="Revoke", exact=True).click()
        await page.locator("#confirm-action").click()
        await expect(page.locator("#notice")).to_have_text("Saved")
        await page.reload()
        await expect(page.locator("#outgoing")).to_contain_text("Load testing")
        await expect(page.locator("#outgoing")).not_to_contain_text("Orders")
        await page.get_by_role("button", name="Subscriptions", exact=True).click()
        await page.locator("#target + .ts-wrapper .ts-control").click()
        await page.locator("#target-ts-dropdown .option").filter(has_text="Orders").click()
        await page.get_by_role("button", name="Disable rule").click()
        await page.locator("#confirm-action").click()
        await expect(page.locator("#inbox")).to_contain_text("Auto-subscribe to this member")
        await page.get_by_role("button", name="Add rule by member ID").click()
        await page.get_by_label("Provider member ID").fill(member_id)
        await page.locator("#confirm-action").click()
        await expect(page.get_by_role("button", name="Disable rule")).to_be_visible()
        await page.close()
