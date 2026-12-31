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

"""Exercise the context preview controller with the real HTMX and Tom Select scripts.

Requires Playwright and Chromium. POWERCONTEXT_TEST_CHROMIUM can select a local executable.
POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge instead.
"""

import os
from contextlib import suppress

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.runtime.models import PreparedContext
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_context_preview import return_prepared

playwright = pytest.importorskip("playwright.sync_api")

# localhost is a secure context, so the Clipboard API is available to the page.
BASE = "http://localhost"
RUN = "/dashboard/context-preview/run"
FORWARDED = {"origin", "content-type", "cookie", "hx-request"}


class _Proxy:
    """Serve the page from the TestClient and hold requests to deliver them late."""

    def __init__(self, client, page):
        self.client = client
        self.page = page
        self.runs = []
        self.held = []
        self.hold = False

    def respond(self, route):
        request = route.request
        headers = {key: value for key, value in request.all_headers().items() if key in FORWARDED}
        # Fulfilled redirects are not reliably followed by Playwright, so follow them here and keep their cookies.
        response = self.client.request(
            request.method, request.url, content=request.post_data_buffer, headers=headers, follow_redirects=True
        )
        self.client.cookies.clear()
        headers = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
        cookies = [cookie for hop in (*response.history, response) for cookie in hop.headers.get_list("set-cookie")]
        if cookies:
            headers["set-cookie"] = "\n".join(cookies)
        # The page may already have aborted the request.
        with suppress(playwright.Error):
            route.fulfill(status=response.status_code, headers=headers, body=response.content)

    def serve(self, route):
        if route.request.url.startswith(BASE + RUN):
            self.runs.append(route.request.url)
            if self.hold:
                self.held.append(route)
                return
        self.respond(route)

    def wait_held(self):
        for _ in range(100):
            if self.held:
                return self.held.pop()
            self.page.wait_for_timeout(50)
        pytest.fail("the expected request was not sent")


def test_preview_controller_validates_submits_once_and_drops_late_responses(dashboard: TestClient, monkeypatch) -> None:
    first = create_scope(dashboard, "Preview browser Alpha")["scope_id"]
    second = create_scope(dashboard, "Preview browser Beta")["scope_id"]
    remembered = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": first, "kind": "fact", "text": "Release steps: tag the version, then publish."},
    )
    assert remembered.status_code == 200

    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(
                channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"),
                executable_path=os.environ.get("POWERCONTEXT_TEST_CHROMIUM"),
            )
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
            raise
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        proxy = _Proxy(dashboard, page)
        result = page.locator("[data-preview-result]")
        submit = page.locator("[data-preview-submit]")
        token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
        page.route(BASE + "/**", proxy.serve)
        page.goto(f"{BASE}/dashboard/context-preview?scope={first}&lang=en")
        page.locator("#token").fill(token)
        page.locator('form[action="/dashboard/session"] button[type="submit"]').click()
        playwright.expect(submit).to_be_enabled()
        assert token not in page.content()

        page.locator("#context-preview-query").fill("How do we release this project?")
        page.locator('input[name="families"][value="profile"]').uncheck()
        page.locator("#context-preview-budget").fill("2048")
        assert proxy.runs == []

        page.locator("#context-preview-query").fill("  ")
        for checkbox in page.locator('input[name="families"]').all():
            checkbox.uncheck()
        page.locator("#context-preview-budget").fill("511")
        submit.click()
        for field in ("query", "families", "max_bytes"):
            assert page.locator(f'[data-field-error="{field}"]').inner_text()
        assert page.locator("#context-preview-query").get_attribute("aria-invalid") == "true"
        assert proxy.runs == []

        page.locator("#context-preview-query").fill("How do we release this project?")
        assert page.locator('[data-field-error="query"]').inner_text() == ""
        page.locator('input[name="families"][value="memory"]').check()
        page.locator("#context-preview-budget").fill("4096")
        submit.dblclick()
        page.locator('[data-preview-fragment][data-preview-state="ready"]').wait_for()
        assert len(proxy.runs) == 1

        page.locator("[data-preview-copy]").click()
        page.wait_for_function("document.querySelector('[data-preview-copy-status]').textContent !== ''")
        exact = page.evaluate("JSON.parse(document.querySelector('[data-preview-raw-text]').textContent)")
        assert page.evaluate("navigator.clipboard.readText()") == exact
        assert "Release steps: tag the version, then publish." in exact

        page.locator("#context-preview-budget").fill("8192")
        assert page.locator("[data-preview-stale]").is_visible()
        assert result.get_attribute("data-stale") is not None

        proxy.hold = True
        submit.click()
        late = proxy.wait_held()
        page.locator("#context-preview-query").fill("How do we roll back a release?")
        assert page.locator("[data-preview-stale]").is_visible()
        assert submit.is_enabled()
        proxy.hold = False
        proxy.respond(late)
        page.wait_for_timeout(300)
        assert result.locator("[data-preview-fragment]").count() == 0

        page.route(
            lambda url: url.startswith(f"{BASE}/dashboard/context-preview?"), lambda route: proxy.held.append(route)
        )

        def switch_scope():
            page.locator(".scope-picker .ts-control").click()
            page.locator(".scope-picker .dropdown-input").fill("Preview browser Beta")
            page.locator(f'.scope-picker .option[data-value="{second}"]').click()
            return proxy.wait_held()

        navigation = switch_scope()
        assert submit.is_disabled()
        page.locator("#context-preview-budget").press("Enter")
        navigation.fulfill(status=204)
        page.locator("[data-scope-switch-error]").wait_for()
        assert submit.is_enabled()
        assert len(proxy.runs) == 2

        proxy.hold = True
        submit.click()
        late = proxy.wait_held()
        proxy.hold = False
        navigation = switch_scope()
        assert submit.is_disabled()
        proxy.respond(navigation)
        page.wait_for_url(lambda url: f"scope={second}" in url)
        page.locator(f'[data-context-preview][data-scope="{second}"]').wait_for()
        proxy.respond(late)
        page.wait_for_timeout(300)
        assert page.locator("#context-preview-query").input_value() == ""
        assert result.locator("[data-preview-fragment]").count() == 0

        content = '\n<script>&"上下文" \r\n…  '
        return_prepared(
            monkeypatch, PreparedContext(status="ready", content=content, content_bytes=len(content.encode()))
        )
        page.locator("#context-preview-query").fill("How do we release this project?")
        submit.click()
        result.locator('[data-preview-receipt-state="missing"]').wait_for()
        assert result.locator("[data-preview-output]").text_content() == content
        assert result.locator("[data-preview-omitted]").count() == 0
        result.locator("[data-preview-copy]").click()
        page.wait_for_function("document.querySelector('[data-preview-copy-status]').textContent !== ''")
        assert page.evaluate("navigator.clipboard.readText()") == content

        context.clear_cookies()
        submit.click()
        alert = result.locator('[role="alert"]')
        alert.wait_for()
        assert alert.locator('a[href*="/dashboard/context-preview?"]').count() == 1
        assert result.locator('[name="token"]').count() == 0
        assert not errors
        browser.close()
