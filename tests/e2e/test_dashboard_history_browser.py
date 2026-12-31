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

"""Keep the Dashboard URL and displayed record together across overlapping navigations."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

playwright = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize(
    ("delayed", "latest"),
    [("back", "forward"), ("back", "record"), ("back", "page"), ("record", "back"), ("page", "back")],
)
def test_late_navigation_cannot_replace_the_newer_page_or_record(dashboard, delayed, latest):
    scope = create_scope(dashboard, "History navigation")["scope_id"]
    records = {}
    for text in ("First release", "Second release", "Third release"):
        response = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        records[text] = response.raise_for_status().json()["records"][0]["artifact"]["artifact_id"]

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)
            page.goto(
                f"http://testserver/dashboard/notes?scope={scope}&artifact={records['First release']}&revision=1&lang=en"
            )
            directory = page.locator(".note-selector")
            reading = page.locator("#note-reading .note-body")
            directory.filter(has_text="Second release").click()
            playwright.expect(reading).to_have_text("Second release")
            previous = reading.element_handle()
            actions = {
                "back": page.go_back,
                "forward": page.go_forward,
                "record": directory.filter(has_text="Third release").click,
                "page": page.locator(".navbar").get_by_role("link", name="Home", exact=True).click,
            }

            pending = []

            def release_older():
                older = pending.pop()
                older.fallback()
                if response := older.request.response():
                    response.body()

            def order_requests(route):
                if not pending:
                    pending.append(route)
                    return
                if latest == "back":
                    # A previous link must not push its URL while the history page loads.
                    release_older()
                route.fallback()

            navigation = re.compile(r"/dashboard/(?:home|notes)\?")
            page.route(navigation, order_requests, times=2)
            with page.expect_request(navigation):
                actions[delayed]()
            actions[latest]()
            if latest != "back":
                # Forward may show the same record. Wait for the new fragment before releasing Back.
                page.wait_for_function("previous => !previous.isConnected", arg=previous)
                release_older()

            if latest == "page":
                playwright.expect(page.locator(".home-view")).to_be_visible()
                assert urlsplit(page.url).path == "/dashboard/home"
            else:
                selected = {"back": "First release", "forward": "Second release", "record": "Third release"}[latest]
                playwright.expect(reading).to_have_text(selected)
                assert parse_qs(urlsplit(page.url).query).get("artifact") == [records[selected]]
            assert not errors
        finally:
            browser.close()
