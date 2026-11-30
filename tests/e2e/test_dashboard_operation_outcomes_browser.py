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

"""Exercise operation-drawer cleanup through actual HTMX browser navigation."""

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser


@pytest.mark.parametrize("state", ["shown", "opening", "hiding", "closed"])
def test_history_removes_operation_drawer_without_leaving_page_locked(dashboard: TestClient, state: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Drawer history cleanup")["scope_id"]

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)
            page.goto(f"http://testserver/dashboard/home?scope={scope}&lang=en")
            page.evaluate("window.drawerHistoryNavigation = true")
            page.locator('a[href*="/dashboard/methods"]').first.click()
            page.wait_for_url("**/dashboard/methods**")
            assert page.evaluate("window.drawerHistoryNavigation") is True
            # Complete transitions explicitly so history reads cannot race the animation.
            page.add_style_tag(
                content="""
                #operation-outcomes-details {
                    transition-property: none !important;
                    transition-duration: 60s !important;
                }
            """
            )
            drawer = page.locator("#operation-outcomes-details")
            detached_drawer = drawer.element_handle()
            assert detached_drawer is not None
            if state == "opening":
                assert page.evaluate("""() => {
                    document.querySelector('[data-bs-target="#operation-outcomes-details"]').click();
                    const showing = document.querySelector('#operation-outcomes-details').classList.contains('showing');
                    history.back();
                    return showing;
                }""")
            else:
                page.locator('[data-bs-target="#operation-outcomes-details"]').click()
                drawer.dispatch_event("transitionend")
                page.wait_for_function(
                    "document.querySelector('#operation-outcomes-details').classList.contains('show')"
                )
                if state == "hiding":
                    assert page.evaluate("""() => {
                        const drawer = document.querySelector('#operation-outcomes-details');
                        drawer.querySelector('[data-bs-dismiss="offcanvas"]').click();
                        const hiding = drawer.classList.contains('hiding');
                        history.back();
                        return hiding;
                    }""")
                else:
                    if state == "closed":
                        drawer.locator('[data-bs-dismiss="offcanvas"]').click()
                        drawer.dispatch_event("transitionend")
                        page.wait_for_function(
                            "!document.querySelector('#operation-outcomes-details').hasAttribute('aria-modal')"
                        )
                    page.go_back()

            page.wait_for_url("**/dashboard/home**")
            page.wait_for_function("drawer => !drawer.isConnected", arg=detached_drawer)
            detached_drawer.dispatch_event("transitionend")
            playwright.expect(page.locator("body")).not_to_have_css("overflow", "hidden")
            page.wait_for_function(
                "drawer => !drawer.isConnected && tabler.Offcanvas.getInstance(drawer) === null",
                arg=detached_drawer,
            )
            playwright.expect(page.locator(".offcanvas-backdrop")).to_have_count(0)
            page.evaluate("""() => {
                const input = document.createElement('input');
                input.id = 'restored-page-focus';
                document.querySelector('#main').append(input);
            }""")
            page.locator("#restored-page-focus").fill("Restored page accepts input")
            playwright.expect(page.locator("#restored-page-focus")).to_be_focused()

            page.locator('a[href*="/dashboard/methods"]').first.click()
            page.wait_for_url("**/dashboard/methods**")
            page.locator('[data-bs-target="#operation-outcomes-details"]').click()
            page.locator("#operation-outcomes-details").dispatch_event("transitionend")
            page.wait_for_function("document.querySelector('#operation-outcomes-details').classList.contains('show')")
            page.locator('#operation-outcomes-details [data-bs-dismiss="offcanvas"]').click()
            page.locator("#operation-outcomes-details").dispatch_event("transitionend")
            playwright.expect(page.locator("body")).not_to_have_css("overflow", "hidden")
            playwright.expect(page.locator(".offcanvas-backdrop")).to_have_count(0)
            assert errors == []
        finally:
            browser.close()
