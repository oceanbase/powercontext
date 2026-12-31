# Copyright (c) 2026 OceanBase.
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


"""Exercise the memory comparison dialog through a signed-in Dashboard session."""

import re

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser


def test_compare_selected_revisions_after_update_and_session_loss(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Release builds")["scope_id"]

    def create(version: str) -> str:
        response = dashboard.post(
            f"/v1/scopes/{scope}/artifacts",
            json={
                "family": "atomic-memory",
                "content": {"kind": "constraint", "text": f"Use Python {version}.\n发布版本。"},
            },
        )
        assert response.status_code == 201
        return response.json()["artifact_id"]

    source, candidate = create("3.11"), create("3.12")
    authorization = dashboard.headers.pop("authorization")
    login = dashboard.post(
        "/dashboard/session",
        data={"token": authorization.removeprefix("Bearer ")},
        headers={"Origin": "http://testserver"},
    )
    assert login.status_code == 200

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            page.context.add_cookies([
                {"name": cookie.name, "value": cookie.value, "url": "http://testserver/dashboard/", "httpOnly": True}
                for cookie in dashboard.cookies.jar
            ])
            dashboard.cookies.clear()
            _route_dashboard_browser(page, dashboard)
            page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={source}&revision=1&lang=en")
            page.route("**/dashboard/notes/comparison*", lambda route: route.fulfill(status=503), times=1)
            page.get_by_role("button", name="Find similar memories").click()
            dialog = page.get_by_role("dialog")
            playwright.expect(dialog).to_contain_text("search this Scope. Try again.")
            dialog.get_by_role("button", name="Retry").click()
            compare = dialog.get_by_role("button", name=re.compile(candidate))
            playwright.expect(compare).to_be_visible()

            # Another client revises the memory while the suggestions are open.
            updated = dashboard.put(
                f"/v1/scopes/{scope}/artifacts/atomic-memory/{candidate}",
                headers={"Authorization": authorization, "If-Match": '"revision:1"'},
                json={"content": {"kind": "constraint", "text": "Use Python 3.13."}},
            )
            assert updated.status_code == 200
            compare.click()
            playwright.expect(dialog.locator("del")).to_have_text("3.11")
            playwright.expect(dialog.locator("ins")).to_have_text("3.12")
            playwright.expect(dialog).not_to_contain_text("3.13")
            dialog.get_by_role("button", name="Back to suggestions").click()
            page.context.clear_cookies()
            compare.click()
            playwright.expect(dialog).to_contain_text("Access to these memories is unavailable")
            playwright.expect(dialog).not_to_contain_text(candidate)
            page.keyboard.press("Escape")
            playwright.expect(dialog).not_to_be_visible()
            page.locator("#revision-history > summary").click()
            playwright.expect(page.locator("#revision-history[open]")).to_be_visible()
        finally:
            browser.close()
