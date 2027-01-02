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

"""Drive the similar-memory comparison through a real browser and Dashboard routes."""

from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2
import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser
from tests.test_dashboard_scope_selection import _bindings, _revoke, _revoke_observer
from tests.test_dashboard_similar_memories import _memory, _revise

S = "This project requires Python 3.11."
P = "This project requires Python 3.12."


def _seed(client: TestClient) -> dict[str, str]:
    scope = create_scope(client, "Similar browser A")["scope_id"]
    other = create_scope(client, "Similar browser B")["scope_id"]
    remembered = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": S})
    assert remembered.status_code == 200, remembered.text
    return {
        "A": scope,
        "B": other,
        "S": remembered.json()["records"][0]["artifact"]["artifact_id"],
        "P": _memory(client, scope, P),
        "D": _memory(client, scope, S, "constraint"),
        "X": _memory(client, other, S),
    }


def _route(page: Any, client: TestClient, intercept: Callable[[Any], bool] = lambda route: False) -> list[str]:
    """Serve the Dashboard through the test client, letting a test fulfill or hold selected requests."""
    requested: list[str] = []

    def serve(route: Any) -> None:
        request = route.request
        requested.append(request.url)
        if intercept(route):
            return
        response = _fulfillment(client, request)
        if urlsplit(request.url).path == "/dashboard/session":
            # Playwright only routes the first request in a redirect chain. Follow Location in _open.
            assert response["status"] == 303
            response.update(status=200, content_type="text/html")
        route.fulfill(**response)

    page.route("http://testserver/**", serve)
    return requested


def _fulfillment(client: TestClient, request: Any) -> dict[str, Any]:
    # Send only browser headers and cookies, without TestClient's default bearer token or cookie jar.
    response = client.send(
        httpx2.Request(request.method, request.url, content=request.post_data_buffer, headers=request.all_headers()),
        follow_redirects=False,
    )
    return {
        "status": response.status_code,
        "headers": {
            key: value
            for key, value in response.headers.items()
            if key.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
        },
        "body": response.content,
    }


def _revoke_scope(client: TestClient, scope: str) -> None:
    for binding in _bindings(client, {"type": "scope", "scope_id": scope}):
        if binding["resource"]["type"] == "scope":
            _revoke(client, binding)


def _open(page: Any, client: TestClient, ids: dict[str, str], lang: str = "en") -> Any:
    url = f"http://testserver/dashboard/notes?scope={ids['A']}&artifact={ids['S']}&revision=1&lang={lang}"
    assert page.goto(url).status == 401
    page.locator("#token").fill(client.headers["Authorization"].removeprefix("Bearer "))
    with page.expect_response("**/dashboard/session") as login:
        page.locator('form[action="/dashboard/session"] button[type="submit"]').click()
    page.wait_for_url("**/dashboard/session")
    assert page.goto(urljoin(url, login.value.headers["location"])).status == 200
    return page.locator("#note-reading [data-similar-memories]")


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_find_and_compare_flow(dashboard: TestClient, lang: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    t = CATALOGS[lang]
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            requested = _route(page, dashboard)
            root = _open(page, dashboard, ids, lang)
            root.wait_for()
            assert not any("/dashboard/notes/similar" in url for url in requested)
            root.locator("[data-similar-search]").click()
            compare = root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]')
            compare.wait_for()
            identical = root.locator(f'[data-similar-compare][data-right-artifact="{ids["D"]}"]')
            playwright.expect(identical).to_be_visible()
            playwright.expect(root.locator("[data-similar-compare]")).to_have_count(2)
            for key in ("P", "D"):
                href = f"/dashboard/notes?scope={ids['A']}&artifact={ids[key]}&revision=1&lang={lang}"
                playwright.expect(root.locator(f'a[href="{href}"]')).to_be_visible()
            _revise(dashboard, ids["A"], ids["P"], "This project now requires Python 3.14.")
            compare.click()
            comparison = root.locator("[data-similar-comparison]")
            playwright.expect(comparison.locator("del")).to_have_text("3.11")
            playwright.expect(comparison.locator("ins")).to_have_text("3.12")
            playwright.expect(comparison).to_contain_text(t["historical_revision"])
            playwright.expect(comparison.locator("td.similar-glyph").first).to_contain_text("-")
            playwright.expect(comparison).to_contain_text(t["similar_memories_diff_legend"])
            comparison.locator("[data-similar-close]").click()
            playwright.expect(comparison).to_have_count(0)
            playwright.expect(compare).to_be_focused()

            identical.click()
            playwright.expect(comparison).to_contain_text(t["similar_memories_identical"])
            playwright.expect(comparison).to_be_focused()
            page.keyboard.press("Escape")
            playwright.expect(comparison).to_have_count(0)
            playwright.expect(identical).to_be_focused()

            page.locator("#note-reading details:has(.evidence-link) > summary").click()
            page.locator("#note-reading .evidence-link").first.click()
            modal = page.locator("#evidence")
            playwright.expect(modal).to_be_visible()
            modal.locator('[data-bs-dismiss="modal"]').first.click()
            playwright.expect(modal).to_be_hidden()
            page.locator("#revision-history > summary").click()
            playwright.expect(page.locator("#revision-history")).to_have_attribute("open", "")
            assert not [url for url in requested if urlsplit(url).path.startswith("/v1/")]
            assert errors == []
        finally:
            browser.close()


@pytest.mark.parametrize("operation", ["similar", "compare"])
def test_late_response_after_scope_switch_is_ignored(dashboard: TestClient, operation: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    held: list[tuple[Any, dict[str, Any]]] = []

    def hold(route: Any) -> bool:
        if f"/dashboard/notes/{operation}" in route.request.url:
            held.append((route, _fulfillment(dashboard, route.request)))
            return True
        return False

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route(page, dashboard, hold)
            root = _open(page, dashboard, ids)
            root.locator("[data-similar-search]").click()
            if operation == "compare":
                root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]').click()
            for _ in range(100):
                if held:
                    break
                page.wait_for_timeout(50)
            assert len(held) == 1
            page.locator(".scope-picker .ts-control").click()
            page.locator(".scope-picker .dropdown-input").fill("Similar browser B")
            option = page.locator(f'.scope-picker .option[data-value="{ids["B"]}"]')
            option.wait_for(state="visible")
            option.click()
            page.wait_for_url(f"**scope={ids['B']}**")
            route, response = held[0]
            route.fulfill(**response)
            page.wait_for_timeout(500)
            playwright.expect(page.locator("[data-similar-compare]")).to_have_count(0)
            playwright.expect(page.locator("[data-similar-comparison]")).to_have_count(0)
            playwright.expect(page.locator("#workspace")).not_to_contain_text(P)
            assert ids["D"] not in page.content()
            assert errors == []
        finally:
            browser.close()


def test_failed_search_offers_single_retry(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    searches: list[str] = []

    def fail_first(route: Any) -> bool:
        if "/dashboard/notes/similar" not in route.request.url:
            return False
        searches.append(route.request.url)
        if len(searches) == 1:
            route.fulfill(status=503, body="")
            return True
        return False

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            _route(page, dashboard, fail_first)
            root = _open(page, dashboard, ids)
            root.locator("[data-similar-search]").click()
            alert = root.locator('[role="alert"]')
            playwright.expect(alert).to_contain_text(CATALOGS["en"]["similar_memories_failed"])
            alert.locator("[data-similar-retry]").click()
            root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]').wait_for()
            assert len(searches) == 2
        finally:
            browser.close()


@pytest.mark.parametrize("action", ["mobile_search", "evidence", "compare"])
def test_access_loss_clears_comparison(dashboard: TestClient, action: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    compares: list[str] = []

    def deny_second(route: Any) -> bool:
        if "/dashboard/notes/compare" not in route.request.url:
            return False
        compares.append(route.request.url)
        if len(compares) == 2:
            route.fulfill(status=403, body="<p>denied</p>", headers={"Content-Type": "text/html"})
            return True
        return False

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            _route(page, dashboard, deny_second)
            root = _open(page, dashboard, ids)
            root.locator("[data-similar-search]").click()
            compare = root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]')
            compare.click()
            playwright.expect(root.locator("[data-similar-comparison] ins")).to_have_text("3.12")
            if action == "compare":
                root.locator(f'[data-similar-compare][data-right-artifact="{ids["D"]}"]').click()
                message = CATALOGS["en"]["similar_memories_access_denied"]
            else:
                page.context.clear_cookies()
                if action == "mobile_search":
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.locator("#memory-accordion [data-similar-search]").click()
                else:
                    page.locator("#note-reading details:has(.evidence-link) > summary").click()
                    page.locator("#note-reading .evidence-link").first.click()
                message = CATALOGS["en"]["similar_memories_sign_in_required"]
            playwright.expect(page.locator("[data-similar-feedback]:visible")).to_have_text(message)
            playwright.expect(page.locator("[data-similar-results-region] *")).to_have_count(0)
            playwright.expect(page.locator("[data-similar-comparison-region] *")).to_have_count(0)
        finally:
            browser.close()


@pytest.mark.parametrize(("loss", "width"), [("session", 1400), ("scope", 1400), ("scope", 390)])
def test_access_loss_from_processing_clears_both_layouts(dashboard: TestClient, loss: str, width: int) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    holding: list[bool] = []
    held: list[tuple[Any, dict[str, Any]]] = []

    def hold(route: Any) -> bool:
        if holding and "/dashboard/notes/compare" in route.request.url:
            held.append((route, _fulfillment(dashboard, route.request)))
            return True
        return False

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route(page, dashboard, hold)
            desktop = _open(page, dashboard, ids)
            mobile = page.locator("#memory-accordion [data-similar-memories]")
            for viewport, root in (({"width": 1400, "height": 900}, desktop), ({"width": 390, "height": 844}, mobile)):
                page.set_viewport_size(viewport)
                root.locator("[data-similar-search]").click()
                root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]').click()
                playwright.expect(root.locator("[data-similar-comparison] ins")).to_have_text("3.12")
            holding.append(True)
            mobile.locator(f'[data-similar-compare][data-right-artifact="{ids["D"]}"]').click()
            for _ in range(100):
                if held:
                    break
                page.wait_for_timeout(50)
            assert len(held) == 1
            assert held[0][1]["status"] == 200
            playwright.expect(desktop.locator("[data-similar-comparison] ins")).to_have_text("3.12")
            playwright.expect(mobile.locator("[data-similar-compare]")).to_have_count(2)

            page.set_viewport_size({"width": width, "height": 900})
            if loss == "session":
                page.context.clear_cookies()
            else:
                _revoke_scope(dashboard, ids["A"])
            with page.expect_response("**/dashboard/artifact-processing-status?**") as status:
                page.locator("[data-artifact-processing] [data-processing-refresh]").click()
            assert status.value.status == (401 if loss == "session" else 403)
            message = CATALOGS["en"][
                "similar_memories_sign_in_required" if loss == "session" else "similar_memories_access_denied"
            ]

            def assert_cleared() -> None:
                for root in (desktop, mobile):
                    playwright.expect(root.locator("[data-similar-feedback]")).to_have_text(message)
                    playwright.expect(root.locator("[data-similar-results-region] *")).to_have_count(0)
                    playwright.expect(root.locator("[data-similar-comparison-region] *")).to_have_count(0)

            assert_cleared()
            route, response = held[0]
            route.fulfill(**response)
            page.wait_for_timeout(500)
            assert_cleared()
            assert errors == []
        finally:
            browser.close()


@pytest.mark.parametrize("denial", ["scope_options", "other_scope_processing"])
def test_unrelated_denial_keeps_comparison(dashboard: TestClient, denial: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    ids = _seed(dashboard)
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route(page, dashboard)
            root = _open(page, dashboard, ids)
            root.locator("[data-similar-search]").click()
            root.locator(f'[data-similar-compare][data-right-artifact="{ids["P"]}"]').click()
            playwright.expect(root.locator("[data-similar-comparison] ins")).to_have_text("3.12")
            if denial == "scope_options":
                # The picker caches its preloaded empty query, so only a new query is sent after the revoke.
                page.locator(".scope-picker .ts-control").click()
                page.wait_for_function("document.querySelector('#scope').tomselect.loading === 0")
                _revoke_observer(dashboard)
                with page.expect_response("**/dashboard/scope-options?**query=Similar**") as denied:
                    page.locator(".scope-picker .dropdown-input").fill("Similar")
            else:
                _revoke_scope(dashboard, ids["B"])
                url = f"/dashboard/artifact-processing-status?scope={ids['B']}&family=atomic-memory&lang=en"
                with page.expect_response("**/dashboard/artifact-processing-status?**") as denied:
                    page.evaluate("url => fetch(url)", url)
            assert denied.value.status == 403
            page.wait_for_timeout(500)
            playwright.expect(root.locator("[data-similar-compare]")).to_have_count(2)
            playwright.expect(root.locator("[data-similar-comparison] ins")).to_have_text("3.12")
            playwright.expect(root.locator("[data-similar-feedback]")).to_have_text("")
            assert errors == []
        finally:
            browser.close()
