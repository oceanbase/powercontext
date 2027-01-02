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

"""Real Chromium and a spawned authenticated Server using isolated SQLite."""

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from secrets import token_urlsafe

import httpx
import pytest

from tests.test_dashboard_startup_selection import bootstrap, setup_memory

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def live_dashboard(tmp_path):
    module = tmp_path / "startup_browser_server.py"
    module.write_text("""import os
import re
from pydantic import SecretStr
from powercontext.server.factory import create_server_app
from powercontext.server.settings import ServerSettings, DashboardConfig, AccessControlConfig, BearerAuthConfig, McpConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
app = create_server_app(settings=ServerSettings(database=SQLiteConfig(url=os.environ['STARTUP_TEST_DB']), dashboard=DashboardConfig(enabled=True), access=AccessControlConfig(mode='enforced'), auth=BearerAuthConfig(token=SecretStr(os.environ['STARTUP_TEST_TOKEN'])), mcp=McpConfig(enabled=False)))
""")
    token = token_urlsafe(24)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = dict(os.environ, STARTUP_TEST_TOKEN=token, STARTUP_TEST_DB=f"sqlite+aiosqlite:///{tmp_path / 'server.db'}")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src") + os.pathsep + str(tmp_path)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "startup_browser_server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "error",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"}, trust_env=False
        ) as client:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    pytest.fail("Isolated Server exited before readiness")
                try:
                    if client.get("/health/ready").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                if time.monotonic() >= deadline:
                    pytest.fail("Isolated Server readiness timed out")
                time.sleep(0.1)
            yield client
    finally:
        process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()


def test_browser_cancel_add_conflict_and_responsive_removal(live_dashboard, tmp_path):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    assert not bootstrap(dashboard, scope)["items"]
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    writes = []

    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.on(
            "request",
            lambda request: (
                writes.append(request.url) if request.method == "POST" and "/notes/startup" in request.url else None
            ),
        )
        page = context.new_page()
        page.goto(
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en"
        )
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        panel = page.locator("#note-reading [data-startup-root]")
        playwright.expect(panel).to_contain_text("Not selected for startup")
        panel.locator("[data-startup-open]").click()
        panel.locator("[data-startup-cancel]").click()
        assert not writes
        page.screenshot(path=str(tmp_path / "startup-cancelled.png"), full_page=True)
        second = context.new_page()
        second.goto(page.url)
        stale = second.locator("#note-reading [data-startup-root]")
        playwright.expect(stale).to_contain_text("Not selected for startup")
        stale.locator("[data-startup-open]").click()
        panel.locator("[data-startup-open]").click()
        panel.locator('button[type="submit"]').dblclick()
        playwright.expect(panel).to_contain_text("readback verified")
        assert len(writes) == 1
        dashboard.headers["Authorization"] = "Bearer " + token
        assert bootstrap(dashboard, scope)["items"][0]["artifact"] == ref
        dashboard.headers.pop("Authorization")
        stale.locator('button[type="submit"]').click()
        playwright.expect(stale).to_contain_text("Tags changed elsewhere")
        assert stale.locator("form").count() == 0
        second.screenshot(path=str(tmp_path / "startup-conflict.png"), full_page=True)
        page.screenshot(path=str(tmp_path / "startup-selected.png"), full_page=True)
        page.set_viewport_size({"width": 420, "height": 900})
        panel = page.locator("#memory-accordion [data-startup-root]")
        playwright.expect(panel).to_contain_text("readback verified")
        panel.locator("[data-startup-reload]").click()
        playwright.expect(panel.locator("[data-startup-open]")).to_be_visible()
        panel.locator("[data-startup-open]").click()
        panel.locator('button[type="submit"]').click()
        playwright.expect(panel).to_contain_text("Removed startup selection")
        page.screenshot(path=str(tmp_path / "startup-removed-mobile.png"), full_page=True)
        dashboard.headers["Authorization"] = "Bearer " + token
        assert not bootstrap(dashboard, scope)["items"]
        dashboard.headers.pop("Authorization")
        context.clear_cookies()
        panel.locator("[data-startup-reload]").click()
        playwright.expect(page.locator('input[name="token"]')).to_be_visible()
        assert len(writes) == 3
        browser.close()
    dashboard.headers["Authorization"] = "Bearer " + token
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_delayed_response_cannot_overwrite_returned_memory(live_dashboard):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    other = dashboard.post(
        "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Another memory for navigation"}
    ).json()["records"][0]["artifact"]
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    held = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en"
        )
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        panel = page.locator("#note-reading [data-startup-root]")
        playwright.expect(panel).to_contain_text("Not selected for startup")

        def delay(route):
            if not held:
                response = route.fetch()
                held.append((route, response))
            else:
                route.continue_()

        page.route("**/dashboard/notes/startup?*", delay)
        panel.locator("[data-startup-reload]").click()
        # Wait for the intercepted read, rather than a timing-dependent sleep.
        page.locator(f'.memory-directory a.note-selector[href*="{other["artifact_id"]}"]:visible').click()
        playwright.expect(page.locator("#note-reading")).to_contain_text("Another memory for navigation")
        assert held
        dashboard.headers["Authorization"] = "Bearer " + token
        current = dashboard.get(base + "/tags")
        assert (
            dashboard.put(
                base + "/tags", json={"tags": ["Testing", "New label"]}, headers={"If-Match": current.headers["ETag"]}
            ).status_code
            == 200
        )
        dashboard.headers.pop("Authorization")
        page.locator(f'.memory-directory a.note-selector[href*="{ref["artifact_id"]}"]:visible').click()
        panel = page.locator("#note-reading [data-startup-root]")
        playwright.expect(panel).to_contain_text("New label")
        route, response = held[0]
        route.fulfill(response=response)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        playwright.expect(panel).to_contain_text("New label")
        browser.close()


def hold_response(page, held, route):
    response = route.fetch()
    held.append((route, response))
    page.evaluate("window.__startupResponseHeld = true")


def sign_in(page, url, token):
    page.goto(url)
    page.locator('input[name="token"]').fill(token)
    page.locator('button[type="submit"]').click()
    panel = page.locator("#note-reading [data-startup-root]")
    playwright.expect(panel.locator("[data-startup-reload]")).to_be_visible()
    return panel


def test_search_conflict_reload_and_pagination_keep_navigation(live_dashboard, tmp_path):
    from urllib.parse import parse_qs, urlsplit

    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    head = dashboard.get(base)
    updated = dashboard.put(
        base,
        json={"content": {"kind": "constraint", "text": "Release convention: run make test"}},
        headers={"If-Match": head.headers["ETag"]},
    )
    assert updated.status_code == 200
    ref = {**ref, "revision": updated.json()["revision"]}
    for index in range(8):
        result = dashboard.post(
            "/v1/memory/remember",
            json={"scope_id": scope, "kind": "fact", "text": f"Use make test for release check {index}"},
        )
        assert result.status_code == 200
    hits = dashboard.post(
        "/v1/atomic-memory/search", json={"scope_id": scope, "query": "Release", "mode": "text", "limit": 50}
    )
    assert hits.status_code == 200, hits.text
    assert len(hits.json()["hits"]) >= 7, hits.text
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&q=Release&mode=fts&artifact={ref['artifact_id']}&revision={ref['revision']}&lang=en",
            token,
        )
        panel.locator("[data-startup-open]").click()
        original_url = page.url
        dashboard.headers["Authorization"] = "Bearer " + token
        tags = dashboard.get(base + "/tags")
        assert (
            dashboard.put(
                base + "/tags", json={"tags": ["Testing", "Concurrent"]}, headers={"If-Match": tags.headers["ETag"]}
            ).status_code
            == 200
        )
        dashboard.headers.pop("Authorization")
        panel.locator('button[type="submit"]').click()
        playwright.expect(panel).to_contain_text("Tags changed elsewhere")
        assert page.url == original_url
        panel.locator("[data-startup-reload]").click()
        playwright.expect(panel).to_contain_text("Concurrent")
        assert page.url == original_url
        (tmp_path / "search-before-next.html").write_text(page.content(), encoding="utf-8")
        assert page.locator(".memory-directory a.page-link", has_text="Next").count(), page.locator(
            ".memory-directory"
        ).inner_text()
        page.locator(".memory-directory a.page-link", has_text="Next").click()
        playwright.expect(page.locator(".memory-directory")).to_contain_text("Page 2")
        query = parse_qs(urlsplit(page.url).query)
        assert query["q"] == ["Release"] and query["mode"] == ["fts"] and query["scope"] == [scope]
        page.locator(".memory-directory a.page-link", has_text="Previous").click()
        playwright.expect(page.locator(".memory-directory")).to_contain_text("Page 1")
        page.screenshot(path=str(tmp_path / "startup-search-navigation.png"), full_page=True)
        browser.close()


@pytest.mark.parametrize("fault", ["lost_response", "malformed_fragment"])
def test_browser_uncertain_write_requires_fresh_read_and_never_retries(live_dashboard, fault, tmp_path):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    writes = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )

        def fail_response(route):
            if route.request.method != "POST":
                route.continue_()
                return
            writes.append(route.request.url)
            response = route.fetch()
            assert response.status == 200
            if fault == "lost_response":
                route.abort()
            else:
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/html", "X-Startup-HTML": "1"},
                    body="<div>Unexpected response</div>",
                )

        page.route("**/dashboard/notes/startup?*", fail_response)
        panel.locator("[data-startup-open]").click()
        panel.locator('button[type="submit"]').focus()
        panel.locator('button[type="submit"]').press("Enter")
        playwright.expect(panel).to_contain_text("response could not be confirmed")
        playwright.expect(panel.locator("[data-startup-feedback]")).to_be_focused()
        assert panel.locator("form").count() == 0
        assert len(writes) == 1
        page.set_viewport_size({"width": 420, "height": 900})
        mobile = page.locator("#memory-accordion [data-startup-root]")
        playwright.expect(mobile).to_contain_text("response could not be confirmed")
        assert mobile.locator("form").count() == 0
        playwright.expect(page.locator("#memory-accordion [data-startup-page-link]")).to_be_visible()
        mobile.locator("[data-startup-reload]").click()
        playwright.expect(mobile).to_contain_text("Selected for startup")
        assert "readback verified" not in mobile.inner_text()
        assert len(writes) == 1
        page.screenshot(path=str(tmp_path / f"startup-{fault}-recovered.png"), full_page=True)
        page.locator("#memory-accordion [data-startup-page-link]").click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        playwright.expect(page.locator("[data-startup-panel]")).to_contain_text("Selected for startup")
        assert len(writes) == 1
        browser.close()
    dashboard.headers["Authorization"] = "Bearer " + token
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]


def test_missing_precondition_escapes_labels_and_restores_focus(live_dashboard, tmp_path):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    label = "<img src=x onerror=alert(1)>"
    current = dashboard.get(base + "/tags")
    assert (
        dashboard.put(
            base + "/tags", json={"tags": ["Testing", label]}, headers={"If-Match": current.headers["ETag"]}
        ).status_code
        == 200
    )
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    dialogs = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )
        playwright.expect(panel).to_contain_text(label)
        assert panel.locator("img").count() == 0 and not dialogs
        assert token not in page.content()
        playwright.expect(panel.locator("section.card[data-startup-panel]")).to_have_count(1)
        playwright.expect(panel.locator("[data-startup-badges]")).to_contain_text("Not selected for startup")
        opener = panel.locator("[data-startup-open]")
        playwright.expect(opener).to_have_attribute("aria-expanded", "false")
        opener.click()
        playwright.expect(opener).to_have_attribute("aria-expanded", "true")
        playwright.expect(panel.locator("[data-startup-confirm]")).to_contain_text("future revisions")
        panel.locator('button[type="submit"]').press("Escape")
        playwright.expect(opener).to_be_focused()
        playwright.expect(opener).to_have_attribute("aria-expanded", "false")
        opener.click()
        panel.locator('input[name="etag"]').evaluate("(input) => input.remove()")
        with page.expect_response(
            lambda response: "/notes/startup?" in response.url and response.request.method == "POST"
        ) as received:
            panel.locator('button[type="submit"]').click()
        assert received.value.status == 428
        playwright.expect(panel).to_contain_text("tag precondition is missing")
        playwright.expect(panel.locator("[data-startup-feedback]")).to_be_focused()
        assert panel.locator("form").count() == 0
        panel.locator("[data-startup-reload]").click()
        playwright.expect(panel).to_contain_text(label)
        panel.locator("[data-startup-open]").click()
        panel.locator('button[type="submit"]').click()
        playwright.expect(panel).to_contain_text("readback verified")
        playwright.expect(panel.locator("[data-startup-feedback]")).to_be_focused()
        playwright.expect(panel.locator("[data-startup-feedback]")).to_have_attribute("role", "status")
        page.screenshot(path=str(tmp_path / "startup-escaped-tags.png"), full_page=True)
        browser.close()


def test_open_current_version_updates_url_body_and_controls(live_dashboard):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    head = dashboard.get(base)
    result = dashboard.put(
        base,
        json={"content": {"kind": "fact", "text": "The current convention is make test-all"}},
        headers={"If-Match": head.headers["ETag"]},
    )
    assert result.status_code == 200
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            (
                f"{dashboard.base_url}/dashboard/notes?scope={scope}&q=Release&mode=fts"
                f"&note_state=active&period=30d&artifact={ref['artifact_id']}&revision=1&lang=en"
            ),
            token,
        )
        playwright.expect(panel).to_contain_text("Historical revision")
        assert panel.locator("form").count() == 0
        panel.locator("[data-startup-current]").click()
        playwright.expect(page).to_have_url(re.compile(r"revision=2"))
        from urllib.parse import parse_qs, urlsplit

        query = parse_qs(urlsplit(page.url).query)
        assert query["q"] == ["Release"]
        assert query["mode"] == ["fts"]
        assert query["note_state"] == ["active"]
        assert query["period"] == ["30d"]
        playwright.expect(page.locator("#note-reading")).to_contain_text("The current convention is make test-all")
        playwright.expect(page.locator("#note-reading [data-startup-open]")).to_be_visible()
        browser.close()


def test_no_script_fallback_and_standalone_page(live_dashboard, tmp_path):
    from urllib.parse import parse_qs, urlsplit

    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        context = browser.new_context(java_script_enabled=False, viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.goto(
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en"
        )
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        root = page.locator("#note-reading [data-startup-root]")
        assert "Scripts are unavailable" in root.inner_html()
        fallback = root.locator("noscript a")
        assert "/dashboard/notes/startup-page?" in fallback.get_attribute("href")
        playwright.expect(fallback).to_be_visible()
        fallback.click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        target = page.locator("[data-startup-target]")
        playwright.expect(target).to_contain_text(scope)
        playwright.expect(target).to_contain_text(ref["artifact_id"])
        playwright.expect(target).to_contain_text("Run tests with make test")
        playwright.expect(page.locator("[data-startup-panel]")).to_contain_text("Not selected for startup")
        confirmation = page.locator("[data-startup-confirm]")
        confirmation.locator("summary").click()
        confirmation.locator("form").get_by_role("button", name="Confirm add to startup").click()
        playwright.expect(page.locator("[data-startup-feedback]")).to_contain_text("readback verified")
        playwright.expect(page.locator("[data-startup-panel]")).to_contain_text("Selected for startup")
        page.screenshot(path=str(tmp_path / "startup-no-script.png"), full_page=True)
        page.locator("[data-startup-reload]").click()
        settings_url = page.url
        context.clear_cookies()
        page.reload()
        destination = page.locator('input[name="next"]').input_value()
        assert urlsplit(destination).path == urlsplit(settings_url).path
        assert parse_qs(urlsplit(destination).query) == parse_qs(urlsplit(settings_url).query)
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        playwright.expect(page.locator("[data-startup-target]")).to_contain_text("Run tests with make test")
        confirmation = page.locator("[data-startup-confirm]")
        confirmation.locator("summary").click()
        confirmation.locator("form").get_by_role("button", name="Confirm removal").click()
        playwright.expect(page.locator("[data-startup-feedback]")).to_contain_text("Removed startup selection")
        browser.close()
    dashboard.headers["Authorization"] = "Bearer " + token
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_no_script_list_return_and_login_preserve_search_context(live_dashboard):
    from urllib.parse import parse_qs, urlsplit

    dashboard = live_dashboard
    scope, _ref, _base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        context = browser.new_context(java_script_enabled=False, viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.goto(f"{dashboard.base_url}/dashboard/notes?scope={scope}&q=Run&mode=fts&lang=en")
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        fallback = page.locator("#note-reading [data-startup-root] noscript a")
        playwright.expect(fallback).to_be_visible()
        assert "/dashboard/notes/startup-page?" in fallback.get_attribute("href")
        fallback.click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        back = page.locator('a[href*="/dashboard/notes?"]').first
        back_href = back.get_attribute("href")
        assert back_href is not None
        assert parse_qs(urlsplit(back_href).query)["q"] == ["Run"]
        assert parse_qs(urlsplit(back_href).query)["mode"] == ["fts"]
        settings_url = page.url
        context.clear_cookies()
        page.reload()
        next_url = page.locator('input[name="next"]').input_value()
        next_parts = urlsplit(next_url)
        assert next_parts.path == "/dashboard/notes/startup-page"
        nested = parse_qs(next_parts.query)["return_to"][0]
        assert parse_qs(urlsplit(nested).query)["q"] == ["Run"]
        assert parse_qs(urlsplit(nested).query)["mode"] == ["fts"]
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        assert parse_qs(urlsplit(page.url).query) == parse_qs(urlsplit(settings_url).query)
        back = page.locator('a[href*="/dashboard/notes?"]').first
        back_href = back.get_attribute("href")
        assert back_href is not None
        assert parse_qs(urlsplit(back_href).query)["q"] == ["Run"]
        assert parse_qs(urlsplit(back_href).query)["mode"] == ["fts"]
        browser.close()
    dashboard.headers["Authorization"] = "Bearer " + token


def test_overlapping_refreshes_keep_the_newest_same_display_result(live_dashboard):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    held = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )

        def delay_first_read(route):
            if not held:
                hold_response(page, held, route)
            else:
                route.continue_()

        page.route("**/dashboard/notes/startup?*", delay_first_read)
        panel.locator("[data-startup-reload]").click()
        playwright.expect(panel.locator("[data-startup-reload]")).to_be_disabled()
        page.wait_for_function("window.__startupResponseHeld === true")
        dashboard.headers["Authorization"] = "Bearer " + token
        old = dashboard.get(base + "/tags")
        assert (
            dashboard.put(
                base + "/tags", json={"tags": ["Testing", "Newest refresh"]}, headers={"If-Match": old.headers["ETag"]}
            ).status_code
            == 200
        )
        dashboard.headers.pop("Authorization")
        # Schedule overlapping refresh events at the browser boundary; business reads remain real HTTP.
        panel.locator("[data-startup-reload]").dispatch_event("click")
        playwright.expect(panel).to_contain_text("Newest refresh")
        route, response = held[0]
        route.fulfill(response=response)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        playwright.expect(panel).to_contain_text("Newest refresh")
        browser.close()


@pytest.mark.parametrize("outcome", ["success", "lost_response"])
def test_delayed_refresh_preserves_focus_moved_to_search(live_dashboard, outcome):
    dashboard = live_dashboard
    scope, ref, base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    held = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )
        dashboard.headers["Authorization"] = "Bearer " + token
        previous = dashboard.get(base + "/tags")
        assert (
            dashboard.put(
                base + "/tags",
                json={"tags": ["Testing", "Refresh result"]},
                headers={"If-Match": previous.headers["ETag"]},
            ).status_code
            == 200
        )
        dashboard.headers.pop("Authorization")
        page.route("**/dashboard/notes/startup?*", lambda route: hold_response(page, held, route))
        panel.locator("[data-startup-reload]").click()
        page.wait_for_function("window.__startupResponseHeld === true")
        search = page.locator("#content-query")
        search.focus()
        route, response = held[0]
        if outcome == "success":
            route.fulfill(response=response)
            playwright.expect(panel).to_contain_text("Refresh result")
        else:
            route.abort()
            playwright.expect(panel).to_contain_text("response could not be confirmed")
        playwright.expect(search).to_be_focused()
        browser.close()


def test_pending_write_locks_both_responsive_copies(live_dashboard):
    dashboard = live_dashboard
    scope, ref, _base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    held = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )

        def hold_write(route):
            if route.request.method == "POST":
                hold_response(page, held, route)
            else:
                route.continue_()

        page.route("**/dashboard/notes/startup?*", hold_write)
        panel.locator("[data-startup-open]").click()
        panel.locator('button[type="submit"]').click()
        playwright.expect(panel.locator('button[type="submit"]')).to_be_disabled()
        page.wait_for_function("window.__startupResponseHeld === true")
        page.set_viewport_size({"width": 420, "height": 900})
        mobile = page.locator("#memory-accordion [data-startup-root]")
        playwright.expect(mobile.locator("[data-startup-open]")).to_be_disabled()
        # A second submit event from the other copy cannot bypass the shared in-flight lock.
        mobile.locator("form").dispatch_event("submit")
        assert len(held) == 1
        route, response = held[0]
        route.fulfill(response=response)
        playwright.expect(mobile).to_contain_text("readback verified")
        playwright.expect(mobile.locator("[data-startup-feedback]")).to_be_focused()
        assert mobile.locator("form").count() == 0
        browser.close()


def test_failed_fragment_read_keeps_working_standalone_exit(live_dashboard):
    dashboard = live_dashboard
    scope, ref, _base = setup_memory(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.route("**/dashboard/notes/startup?*", lambda route: route.abort())
        page.goto(
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en"
        )
        page.locator('input[name="token"]').fill(token)
        page.locator('button[type="submit"]').click()
        panel = page.locator("#note-reading [data-startup-root]")
        playwright.expect(panel).to_contain_text("response could not be confirmed")
        page.locator("#note-reading [data-startup-page-link]").click()
        playwright.expect(page).to_have_url(re.compile(r"/dashboard/notes/startup-page"))
        playwright.expect(page.locator("[data-startup-target]")).to_contain_text(ref["artifact_id"])
        playwright.expect(page.locator("[data-startup-panel]")).to_contain_text("Not selected for startup")
        browser.close()


def test_delayed_read_cannot_fill_another_scope(live_dashboard):
    from tests.test_dashboard import create_scope

    dashboard = live_dashboard
    scope, ref, _base = setup_memory(dashboard)
    other_scope = create_scope(dashboard, "Other startup Scope")["scope_id"]
    other = dashboard.post(
        "/v1/memory/remember", json={"scope_id": other_scope, "kind": "fact", "text": "A convention in the other Scope"}
    ).json()["records"][0]["artifact"]
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    held = []
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("POWERCONTEXT_TEST_CHROMIUM"))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        panel = sign_in(
            page,
            f"{dashboard.base_url}/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&lang=en",
            token,
        )

        def delay_first_read(route):
            if not held:
                hold_response(page, held, route)
            else:
                route.continue_()

        page.route("**/dashboard/notes/startup?*", delay_first_read)
        panel.locator("[data-startup-reload]").click()
        page.wait_for_function("window.__startupResponseHeld === true")
        page.locator(".scope-picker .ts-control").click()
        page.locator(".scope-picker .ts-dropdown input").fill("Other startup Scope")
        page.locator(f'.scope-picker .ts-dropdown .option[data-value="{other_scope}"]').click()
        other_panel = page.locator("#note-reading [data-startup-root]")
        playwright.expect(other_panel).to_have_attribute("data-artifact", other["artifact_id"])
        playwright.expect(other_panel).to_contain_text("Not selected for startup")
        route, response = held[0]
        route.fulfill(response=response)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        playwright.expect(other_panel).to_have_attribute("data-scope", other_scope)
        assert "Testing" not in other_panel.inner_text()
        browser.close()
