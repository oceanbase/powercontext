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

"""Keep a signed-in Skill package panel aligned with the access the browser has actually lost."""

from typing import cast
from urllib.parse import urljoin

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import capture_source, create_scope, create_skill
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser
from tests.test_dashboard_scope_selection import _grant, _revoke
from tests.test_dashboard_skill_package import FIRST_FILES, _publish

EN = CATALOGS["en"]
DOWNLOAD = 'a[href^="/dashboard/skill-download"]'


def sign_in(dashboard: TestClient, route, locations: list[str]) -> None:
    request = route.request
    response = dashboard.post(
        "/dashboard/session",
        content=request.post_data_buffer,
        headers={key: value for key, value in request.headers.items() if key.lower() in {"content-type", "origin"}},
        follow_redirects=False,
    )
    dashboard.cookies.clear()
    locations.append(response.headers["location"])
    route.fulfill(status=200, headers={"set-cookie": "\n".join(response.headers.get_list("set-cookie"))})


@pytest.fixture
def signed_in_skill(dashboard: TestClient, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Signed-in Skill package")["scope_id"]
    source = capture_source(dashboard, scope, "Release evidence.")
    artifact = create_skill(dashboard, scope, source, "release-verification")
    _publish(dashboard, scope, FIRST_FILES, target={"family": "skill", "artifact_id": artifact, "revision": 1})
    reader = {"type": "user", "id": "skill-reader"}
    binding = _grant(
        dashboard,
        reader,
        {"type": "artifact", "scope_id": scope, "identity": {"family": "skill", "artifact_id": artifact}},
        "artifact.viewer",
    )
    provider = cast(FastAPI, dashboard.app).state.authentication_provider
    owner = provider._principal
    monkeypatch.setattr(provider, "_principal", PrincipalRef(**reader))
    token = dashboard.headers.pop("Authorization")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            _route_dashboard_browser(page, dashboard)
            # Return the session cookie to the browser, not the test client, and follow the sign-in redirect here
            # because Playwright does not route a redirect the browser follows.
            locations: list[str] = []
            page.route("http://testserver/dashboard/session", lambda route: sign_in(dashboard, route, locations))
            page.goto(f"http://testserver/dashboard/skill?scope={scope}&artifact={artifact}&revision=1&lang=en")
            page.locator("#token").fill(token.removeprefix("Bearer "))
            with page.expect_response("http://testserver/dashboard/session"):
                page.get_by_role("button", name=EN["login"]).click()
            page.goto(urljoin("http://testserver", locations[0]))
            panel = page.locator("#skill-package")
            playwright.expect(panel).to_have_attribute("data-skill-package-revision", "1")
            playwright.expect(panel.locator('[data-skill-package-path="SKILL.md"]')).to_be_visible()
            assert any(cookie["name"] == "powercontext_dashboard_token" for cookie in page.context.cookies())
            yield playwright, page, provider, owner, token, binding
        finally:
            browser.close()


def test_scope_search_after_session_loss_clears_the_package(dashboard: TestClient, signed_in_skill) -> None:
    playwright, page, *_ = signed_in_skill
    page.context.clear_cookies()
    dashboard.cookies.clear()
    page.locator(".scope-picker .ts-control").click()
    with page.expect_response("**/dashboard/scope-options?**query=Other**") as response:
        page.locator(".scope-picker .dropdown-input").fill("Other")
    assert response.value.status == 401
    page.keyboard.press("Escape")
    playwright.expect(page.locator("[data-scope-error]")).to_be_visible()
    playwright.expect(page.locator("#skill-package")).to_have_count(0)
    assert page.locator("[data-skill-package-path]").count() == 0
    assert page.locator(DOWNLOAD).count() == 0


def test_denied_source_keeps_the_readable_skill_package(dashboard: TestClient, signed_in_skill) -> None:
    playwright, page, *_ = signed_in_skill
    page.get_by_text(EN["source_references"]).click()
    with page.expect_response("**/dashboard/evidence/**") as response:
        page.get_by_role("link", name=f"{EN['read_material']} 1").click()
    assert response.value.status == 403
    modal = page.locator("#evidence")
    playwright.expect(modal).to_be_visible()
    modal.get_by_role("button", name=EN["evidence_close"]).click()
    playwright.expect(modal).to_be_hidden()
    panel = page.locator("#skill-package")
    playwright.expect(panel.locator('[data-skill-package-path="SKILL.md"]')).to_be_visible()
    download = page.locator(DOWNLOAD)
    playwright.expect(download).to_be_visible()
    status, content_type = page.evaluate(
        "url => fetch(url).then(response => [response.status, response.headers.get('content-type')])",
        download.get_attribute("href"),
    )
    assert (status, content_type) == (200, "application/zip")


def test_skill_read_denial_clears_the_package(dashboard: TestClient, signed_in_skill) -> None:
    playwright, page, provider, owner, token, binding = signed_in_skill
    reader, provider._principal = provider._principal, owner
    dashboard.headers["Authorization"] = token
    _revoke(dashboard, binding)
    dashboard.headers.pop("Authorization")
    provider._principal = reader
    history = page.locator("#revision-history")
    history.locator("summary").click()
    with page.expect_response("**/dashboard/skill?**revision=2**") as response:
        history.get_by_role("link", name="Revision 2", exact=True).click()
    assert response.value.status == 403
    playwright.expect(page.locator("#skill-package")).to_have_count(0)
    assert page.locator(DOWNLOAD).count() == 0
