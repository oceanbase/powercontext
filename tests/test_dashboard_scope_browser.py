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

"""Exercise scope navigation with the real HTMX and Tom Select scripts.

Requires the notebooks extra and an installed Playwright Chromium browser.
POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge instead.
"""

import os
import time

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

playwright = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize("selection", ["mouse", "keyboard"])
def test_scope_navigation_keeps_picker_closed(dashboard: TestClient, selection: str) -> None:
    first = create_scope(dashboard, "Browser scope Alpha")["scope_id"]
    second = create_scope(dashboard, "Browser scope Beta")["scope_id"]

    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"))
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
            raise
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))

        def serve(route):
            request = route.request
            if "/dashboard/scope-options?" in request.url:
                # Exercise options arriving after workspace replacement, too.
                time.sleep(0.3)
            response = dashboard.request(request.method, request.url, content=request.post_data_buffer)
            headers = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
            route.fulfill(status=response.status_code, headers=headers, body=response.content)

        page.route("http://testserver/**", serve)
        page.goto(f"http://testserver/dashboard/home?scope={first}")
        page.locator(".scope-picker .ts-control").click()
        search = page.locator(".scope-picker .dropdown-input")
        search.fill("Browser scope Beta")
        option = page.locator(f'.scope-picker .option[data-value="{second}"]')
        option.wait_for(state="visible")
        if selection == "mouse":
            option.click()
        else:
            search.press("ArrowDown")
            search.press("Enter")
        page.wait_for_url(f"**scope={second}")
        page.wait_for_function("document.querySelector('#scope').tomselect.loading === 0")
        assert page.evaluate("document.querySelector('#scope').tomselect.isOpen") is False
        assert page.locator("#main").evaluate("element => element === document.activeElement")

        # The replacement picker must still open, search, and close normally.
        page.locator(".scope-picker .ts-control").click()
        search.fill("Browser scope Alpha")
        page.locator(f'.scope-picker .option[data-value="{first}"]').wait_for(state="visible")
        search.press("Escape")
        assert page.evaluate("document.querySelector('#scope').tomselect.isOpen") is False
        assert not errors
        browser.close()


@pytest.mark.parametrize("language", ["zh", "en"])
def test_prompt_groups_search_and_source_filter(dashboard: TestClient, language: str) -> None:
    scope = create_scope(dashboard, "Grouped prompts")["scope_id"]
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"))
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
            raise
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))

        def serve(route):
            response = dashboard.get(route.request.url)
            headers = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
            route.fulfill(status=response.status_code, headers=headers, body=response.content)

        page.route("http://testserver/**", serve)
        page.goto(f"http://testserver/dashboard/prompts?scope={scope}&lang={language}")
        assert page.locator(".prompt-group").count() == 6
        assert page.locator(".prompt-group[open]").count() == 0
        assert page.locator("[data-prompt-count]").all_text_contents() == ["3", "7", "2", "1", "1", "1"]
        topics = page.locator(".prompt-group").nth(1)
        topics.locator(":scope > summary").click()
        assert topics.locator(".prompt-record > summary:visible").count() == 7
        assert topics.locator(".page-body-pre:visible").count() == 0
        topics.locator(".prompt-record > summary").first.click()
        assert topics.locator(".page-body-pre:visible").count() == 1
        page.locator("#prompt-search").fill("PROFILE.GENERATE")
        assert page.locator(".prompt-group:visible").count() == 1
        assert page.locator(".prompt-record > summary:visible").count() == 1
        page.locator("#prompt-source").select_option("custom")
        assert page.locator("[data-prompt-empty]").is_visible()
        page.locator("#prompt-source").select_option("auto")
        assert page.locator(".prompt-group:visible").count() == 1
        page.locator("#prompt-search").fill("")
        assert page.locator(".prompt-group:visible").count() == 6
        assert page.locator("[data-prompt-empty]").is_hidden()
        page.locator("#prompt-source").select_option("")
        assert page.locator(".prompt-group[open]").count() == 1
        assert topics.locator(".page-body-pre:visible").count() == 1
        topics.locator(":scope > summary").click()
        page.locator("#prompt-search").fill("generate")
        page.locator("#prompt-search").fill("")
        assert page.locator(".prompt-group[open]").count() == 0
        assert not errors
        browser.close()
