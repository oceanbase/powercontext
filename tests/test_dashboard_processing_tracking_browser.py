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

"""Track a fixed Memory batch through the processing panel in a real browser.

Processing readings are scripted at the Dashboard's API boundary; the panel template and script are real.
Requires Playwright and an installed Chromium browser.
POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge instead.
"""

from contextlib import suppress
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser

playwright = pytest.importorskip("playwright.sync_api")

# `(cursor, head)`, `(cursor, head, "retry_wait")`, an HTTP status or `None` (no progress) for a scripted read.
Reading = tuple[int, int] | tuple[int, int, str] | int | None
FRAGMENT = "**/dashboard/artifact-processing-status?*"
SETTLED = """() => {
  const root = document.querySelector('[data-artifact-processing]');
  return root?.querySelector('[data-processing-snapshot]') && !root.hasAttribute('aria-busy');
}"""


@pytest.fixture
def readings(dashboard: TestClient, monkeypatch) -> dict[str, Reading]:
    values: dict[str, Reading] = {}
    read = DashboardAPI.read

    async def scripted(self, path, payload=None):
        value = await read(self, path, payload)
        if "/processing-status?" not in path:
            return value
        reading = values[value["scope_id"]]
        if isinstance(reading, int):
            raise ReadError(reading, "scripted")
        if reading is None:
            value["progress"] = None
            value["availability"]["progress"] = "unavailable"
            return value
        cursor, head, *executor = reading
        value["progress"] = {
            "source_cursor": cursor,
            "source_head": head,
            "target_source_through": None,
            "pending_inputs": cursor < head,
        }
        value["availability"]["progress"] = "available" if cursor <= head else "unavailable"
        if executor:
            queried = value["queried_at"]
            expires = datetime.fromisoformat(queried) + timedelta(seconds=30)
            value["executor"] = {
                "binding": "memory-source-window",
                "family": "atomic-memory",
                "state": "retry_wait",
                "reason": "retry_backoff",
                "observed_at": queried,
                "scheduler_observed": True,
                "running_seconds": None,
                "next_check_seconds": 5.0,
                "retry_failures": 2,
                "last_error_code": "inference_timeout",
                "last_error_stage": None,
                "last_error_at": queried,
            }
            value["executor_expires_at"] = expires.isoformat()
            value["evidence"]["executor"] = {
                "origin": "processing_schedule",
                "durability": "durable",
                "scope_id": value["scope_id"],
                "binding": "memory-source-window",
                "observed_at": queried,
                "read_at": queried,
                "freshness": "fresh",
            }
        return value

    monkeypatch.setattr(DashboardAPI, "read", scripted)
    return values


@pytest.fixture
def browser(dashboard: TestClient):
    with playwright.sync_playwright() as runtime:
        instance = _launch_playwright_browser(playwright, runtime)
        context = instance.new_context()
        context.route("http://testserver/**", lambda route: _serve(dashboard, route))
        yield context
        instance.close()


def _serve(dashboard: TestClient, route) -> None:
    request = route.request
    response = dashboard.request(request.method, request.url, content=request.post_data_buffer)
    headers = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
    route.fulfill(status=response.status_code, headers=headers, body=response.content)


class Panel:
    def __init__(self, page):
        self.page = page
        self.root = page.locator("[data-artifact-processing]")
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(error))

    def open(self, scope: str) -> "Panel":
        self.page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
        self.page.wait_for_function(SETTLED)
        return self

    def refresh(self) -> None:
        self.root.locator("[data-processing-refresh]").click()
        self.page.wait_for_function("!document.querySelector('[data-artifact-processing]').hasAttribute('aria-busy')")

    def hold_refresh(self):
        """Start a refresh whose response waits until the returned route is served."""
        held = []
        ready = self.page.evaluate_handle("() => ({held: false})")

        def hold(route):
            held.append(route)
            ready.evaluate("flag => flag.held = true")

        self.page.route(FRAGMENT, hold, times=1)
        self.root.locator("[data-processing-refresh]").click()
        self.page.wait_for_function("flag => flag.held", arg=ready)
        return held[0]

    def can_start(self) -> bool:
        return self.root.locator('button[data-track="start"]').is_enabled()

    def press(self, action: str) -> None:
        self.root.locator(f'button[data-track="{action}"]').click()

    def visible(self, part: str) -> bool:
        return self.root.locator(f'[data-track="{part}"]').is_visible()

    def values(self) -> tuple[str, str, str]:
        return tuple(
            self.root.locator(f'[data-track="{part}"]').text_content() for part in ("cursor", "target", "head")
        )

    def notices(self) -> set[str]:
        return {part for part in ("last-known", "pending", "complete", "newer") if self.visible(part)}

    def text(self) -> str:
        return self.root.inner_text()


def test_fixed_target_survives_new_inputs_failures_and_reset(dashboard, readings, browser):
    scope = create_scope(dashboard, "Tracked batch")["scope_id"]
    readings[scope] = (40, 60)
    panel = Panel(browser.new_page()).open(scope)
    assert not panel.visible("result") and panel.visible("start")

    panel.press("start")
    assert panel.values() == ("40", "60", "60")
    assert panel.notices() == {"pending"}
    assert "Positions identify Source inputs, not memories created." in panel.text()
    assert panel.visible("cancel") and panel.visible("reset") and not panel.visible("start")

    readings[scope] = (50, 70)
    panel.refresh()
    assert panel.values() == ("50", "60", "70")
    assert panel.notices() == {"pending"}
    assert "Consumed through 50; input head is 70." in panel.text()
    # An unchanged cursor between refreshes is not a block.
    panel.refresh()
    assert panel.notices() == {"pending"}
    assert "blocked" not in panel.text()

    readings[scope] = 503
    panel.refresh()
    assert panel.values() == ("50", "60", "70")
    assert panel.notices() == {"last-known", "pending"}
    assert "Processing status is unavailable." in panel.text()
    # Missing or inconsistent positions are not a valid reading and cannot complete the batch.
    for invalid in (None, (75, 70)):
        readings[scope] = invalid
        panel.refresh()
        assert panel.values() == ("50", "60", "70")
        assert panel.notices() == {"last-known", "pending"}

    readings[scope] = (60, 70)
    panel.refresh()
    assert panel.values() == ("60", "60", "70")
    assert panel.notices() == {"complete", "newer"}

    panel.press("reset")
    assert panel.values() == ("60", "70", "70")
    assert panel.notices() == {"pending"}
    readings[scope] = (80, 90)
    panel.refresh()
    assert panel.values() == ("80", "70", "90")
    assert panel.notices() == {"complete", "newer"}

    panel.press("cancel")
    assert not panel.visible("result") and panel.visible("start")
    assert panel.errors == []


def test_late_refresh_cannot_restart_canceled_tracking(dashboard, readings, browser):
    scope = create_scope(dashboard, "Canceled batch")["scope_id"]
    readings[scope] = (40, 40)
    page = browser.new_page()
    panel = Panel(page).open(scope)
    # After an import, Track waits for the refresh instead of fixing the head read before it.
    readings[scope] = (40, 60)
    pending = panel.hold_refresh()
    assert not panel.can_start()
    _serve(dashboard, pending)
    page.wait_for_function(SETTLED)
    panel.press("start")
    assert panel.values() == ("40", "60", "60")
    late = panel.hold_refresh()
    panel.press("cancel")
    readings[scope] = (50, 70)
    _serve(dashboard, late)
    page.wait_for_function(SETTLED)
    assert "Consumed through 50; input head is 70." in panel.text()
    assert not panel.visible("result") and panel.visible("start")
    # Cancel hid the focused button while Refresh was busy; focus returns once the refresh settles.
    assert page.evaluate("document.activeElement.dataset.track") == "start"

    # Leaving the page, including into the back/forward cache, drops the target.
    panel.press("start")
    page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    assert not panel.visible("result") and panel.visible("start")
    assert not panel.can_start()
    assert panel.errors == []


def test_scope_change_clears_target_and_discards_late_reading(dashboard, readings, browser):
    first = create_scope(dashboard, "Tracked Scope Alpha")["scope_id"]
    second = create_scope(dashboard, "Tracked Scope Beta")["scope_id"]
    readings[first], readings[second] = (40, 60), (5, 9)
    page = browser.new_page()
    panel = Panel(page).open(first)

    def pick(scope: str) -> None:
        page.evaluate(
            """value => {
              const picker = document.querySelector('#scope').tomselect;
              picker.addOption({scope_id: value, display_title: value});
              picker.setValue(value);
            }""",
            scope,
        )

    # A switch that never replaces the page still clears the target before the panel resumes.
    panel.press("start")
    page.route("**/dashboard/notes?*", lambda route: route.fulfill(status=503))
    pick(second)
    page.locator("[data-scope-switch-error]").wait_for()
    page.unroute("**/dashboard/notes?*")
    page.wait_for_function(SETTLED)
    assert page.locator("[data-processing-snapshot]").get_attribute("data-scope") == first
    assert not panel.visible("result") and panel.visible("start")

    panel.press("start")
    late = panel.hold_refresh()
    pick(second)
    page.wait_for_url(f"**scope={second}**")
    page.wait_for_function(SETTLED)
    readings[first] = (60, 60)
    with suppress(playwright.Error):  # The Scope change already canceled the old read.
        _serve(dashboard, late)
    if response := late.request.response():
        response.finished()
    assert page.locator("[data-processing-snapshot]").get_attribute("data-scope") == second
    assert "Consumed through 5; input head is 9." in panel.text()
    assert not panel.visible("result") and panel.visible("start")
    assert panel.errors == []


def test_caught_up_start_retry_wait_tabs_and_lost_access(dashboard, readings, browser):
    scope = create_scope(dashboard, "Caught up batch")["scope_id"]
    readings[scope] = (70, 70, "retry_wait")
    panel = Panel(browser.new_page()).open(scope)
    panel.press("start")
    assert panel.values() == ("70", "70", "70")
    assert panel.notices() == {"complete"}
    assert "Waiting for retry backoff when observed." in panel.text()
    assert "The last model request timed out" in panel.root.locator("[data-processing-drawer]").text_content()

    other = Panel(browser.new_page()).open(scope)
    assert not other.visible("result") and other.visible("start")
    assert panel.values() == ("70", "70", "70")

    readings[scope] = 403
    panel.refresh()
    assert "You cannot read processing status for this Scope." in panel.text()
    assert not panel.visible("result") and panel.values() == ("", "", "")
    assert not panel.can_start()
    assert panel.errors == [] and other.errors == []


def test_selecting_another_memory_keeps_the_target(dashboard, readings, browser):
    scope = create_scope(dashboard, "Browsed batch")["scope_id"]
    for text in ("First imported memory.", "Second imported memory."):
        response = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert response.status_code == 200
    readings[scope] = (40, 60)
    page = browser.new_page()
    panel = Panel(page).open(scope)
    panel.press("start")

    readings[scope] = (50, 70)
    page.locator(".note-selector:not(.active)").first.click()
    page.wait_for_url("**artifact=**")
    page.wait_for_function(SETTLED)
    assert panel.values() == ("50", "60", "70")
    assert panel.notices() == {"pending"}
    assert panel.errors == []


def _failed_back(dashboard, readings, browser, status):
    scope = create_scope(dashboard, "Restored batch")["scope_id"]
    readings[scope] = (40, 60)
    page = browser.new_page()
    panel = Panel(page).open(scope)
    page.locator('#notes-browser a[href*="note_state=forgotten"]').click()
    page.wait_for_url("**note_state=forgotten**")
    page.wait_for_function(SETTLED)
    panel.press("start")
    assert panel.values() == ("40", "60", "60")

    page.route("**/dashboard/notes?*", lambda route: route.fulfill(status=status), times=1)
    page.go_back()
    message = "You cannot read processing status" if status == 403 else "Processing status is unavailable"
    panel.root.get_by_text(message).wait_for()
    return panel, scope


def test_failed_back_resumes_manual_refresh(dashboard, readings, browser):
    panel, scope = _failed_back(dashboard, readings, browser, 503)
    assert panel.notices() == {"last-known", "pending"}
    readings[scope] = (50, 70)
    panel.refresh()
    assert panel.values() == ("50", "60", "70")
    assert panel.notices() == {"pending"}
    assert panel.root.locator("[data-processing-refresh]").is_enabled()
    assert panel.errors == []


@pytest.mark.parametrize("back_status", [403, 503])
def test_denied_back_or_refresh_clears_the_target(dashboard, readings, browser, back_status):
    panel, scope = _failed_back(dashboard, readings, browser, back_status)
    if back_status == 503:
        readings[scope] = 403
        panel.refresh()
    assert "You cannot read processing status for this Scope." in panel.text()
    assert not panel.visible("result") and panel.values() == ("", "", "")

    readings[scope] = (60, 70)
    panel.page.go_forward()
    panel.page.wait_for_function(SETTLED)
    assert "Consumed through 60; input head is 70." in panel.text()
    assert not panel.visible("result") and panel.visible("start") and panel.can_start()
    assert panel.errors == []
