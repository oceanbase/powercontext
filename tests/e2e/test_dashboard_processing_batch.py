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

"""Track a fixed batch of inputs with the real Dashboard pages, templates and scripts.

The positions reported by the processing-status API are simulated. Requires Playwright and a Chromium, Chrome or
Edge browser; POWERCONTEXT_TEST_BROWSER_CHANNEL selects an installed browser.
"""

import pytest

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect

STATUS = "**/dashboard/artifact-processing-status?*"
PENDING = "Processing has not reached the end of the original batch."
COMPLETE = "The original batch is complete."
NEWER = "Newer inputs have arrived."
UNCONFIRMED = "Completion of this batch is not confirmed."
RETAINED = "Last known result; current progress could not be read."


@pytest.fixture
def readings(monkeypatch):
    """Map each Scope to its reported (cursor, head), an HTTP error status, or None for missing progress."""

    values = {}
    read = DashboardAPI.read

    async def simulated(self, path, payload=None):
        value = await read(self, path, payload)
        if "/processing-status?" not in path or value["scope_id"] not in values:
            return value
        reading = values[value["scope_id"]]
        if isinstance(reading, int):
            raise ReadError(reading, "simulated")
        if reading is None:
            value["progress"] = None
            value["availability"]["progress"] = "unavailable"
            return value
        cursor, head = reading
        value["progress"] = {
            "source_cursor": cursor,
            "source_head": head,
            "target_source_through": None,
            "pending_inputs": cursor < head,
        }
        value["availability"]["progress"] = "available" if cursor <= head else "unavailable"
        return value

    monkeypatch.setattr(DashboardAPI, "read", simulated)
    return values


@pytest.fixture
def context():
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            yield browser.new_context()
        finally:
            browser.close()


class Panel:
    def __init__(self, context, dashboard, scope, lang="en"):
        self.page = context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(error))
        _route_dashboard_browser(self.page, dashboard)
        self.root = self.page.locator("[data-artifact-processing]")
        self.batch = self.root.locator("[data-processing-batch]")
        self.outcome = self.batch.get_by_role("status")
        self.track = self.root.get_by_role("button", name="Track up to here")
        self.reset = self.root.get_by_role("button", name="Reset")
        self.cancel = self.root.get_by_role("button", name="Cancel")
        self.page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang={lang}")
        self.settle()

    def settle(self):
        expect(self.root.locator("[data-processing-refresh]")).to_be_enabled()

    def refresh(self):
        self.root.locator("[data-processing-refresh]").click()
        self.settle()

    def shows(self, cursor, target, head, *outcome):
        expect(self.batch.get_by_role("term")).to_have_text(["Current cursor", "Fixed target", "Latest input position"])
        expect(self.batch.get_by_role("definition")).to_have_text([str(cursor), str(target), str(head)])
        expect(self.outcome).to_have_text(" ".join(outcome))

    def is_ordinary(self):
        expect(self.batch).to_be_hidden()
        expect(self.track).to_be_visible()
        # Hidden markup must not retain the progress of an ended batch either.
        assert self.batch.locator("dd").all_text_contents() == ["", "", ""]
        assert not self.errors

    def choose_scope(self, scope):
        self.page.locator("#scope").evaluate(
            """(node, scope) => {
              node.tomselect.addOption({scope_id: scope, display_title: scope});
              node.tomselect.setValue(scope);
            }""",
            scope,
        )


@pytest.fixture
def scope(dashboard):
    return create_scope(dashboard, "Imported conversations")["scope_id"]


def test_target_stays_fixed_while_new_inputs_arrive(context, dashboard, readings, scope):
    readings[scope] = (40, 60)
    panel = Panel(context, dashboard, scope)
    panel.is_ordinary()
    panel.track.click()
    panel.shows(40, 60, 60, PENDING)

    # An unchanged position is only a pause; nothing suggests that processing is blocked.
    panel.refresh()
    panel.shows(40, 60, 60, PENDING)
    expect(panel.root).not_to_contain_text("blocked")

    readings[scope] = (50, 70)
    panel.refresh()
    panel.shows(50, 60, 70, PENDING, NEWER)
    expect(panel.batch).to_contain_text("not how many memories were created")

    readings[scope] = (60, 70)
    panel.refresh()
    panel.shows(60, 60, 70, COMPLETE, NEWER)
    expect(panel.root).to_contain_text("Consumed through 60; input head is 70.")

    panel.reset.click()
    panel.shows(60, 70, 70, PENDING)
    readings[scope] = 503
    panel.refresh()
    panel.shows(60, 70, 70, UNCONFIRMED, RETAINED)
    expect(panel.root).to_contain_text("Showing the previous observation.")

    readings[scope] = (72, 75)
    panel.refresh()
    panel.shows(72, 70, 75, COMPLETE, NEWER)
    assert not panel.errors


@pytest.mark.parametrize("unusable", [None, (80, 70), 503], ids=["missing", "cursor-ahead", "failed-refresh"])
def test_unusable_reading_keeps_the_last_known_result(context, dashboard, readings, scope, unusable):
    readings[scope] = (40, 60)
    panel = Panel(context, dashboard, scope)
    panel.track.click()

    readings[scope] = unusable
    panel.refresh()
    panel.shows(40, 60, 60, UNCONFIRMED, RETAINED)

    # Completion that a valid reading already established is retained, but Reset needs a new valid reading.
    readings[scope] = (65, 65)
    panel.refresh()
    panel.shows(65, 60, 65, COMPLETE, NEWER)
    readings[scope] = unusable
    panel.refresh()
    panel.shows(65, 60, 65, COMPLETE, NEWER, RETAINED)
    panel.reset.click()
    panel.shows(65, 65, 65, UNCONFIRMED, RETAINED)
    readings[scope] = (65, 66)
    panel.refresh()
    panel.shows(65, 65, 66, COMPLETE, NEWER)

    readings[scope] = unusable
    panel.refresh()
    panel.cancel.click()
    panel.is_ordinary()
    expect(panel.track).to_be_disabled()


def test_retry_wait_message_remains_beside_the_tracked_batch(context, dashboard, readings, scope, monkeypatch):
    readings[scope] = (40, 60)
    read = DashboardAPI.read

    async def retrying(self, path, payload=None):
        value = await read(self, path, payload)
        if "/processing-status?" in path:
            observed = value["queried_at"]
            value["executor"] = {
                "state": "retry_wait",
                "reason": "retry_wait",
                "observed_at": observed,
                "last_error_code": "database_access_denied",
                "last_error_stage": None,
                "last_error_at": observed,
            }
            value["executor_expires_at"] = "2999-01-01T00:00:00Z"
            value["evidence"]["executor"] = {
                "origin": "processing_schedule",
                "freshness": "fresh",
                "read_at": observed,
                "observed_at": observed,
            }
        return value

    monkeypatch.setattr(DashboardAPI, "read", retrying)
    panel = Panel(context, dashboard, scope)
    executor = panel.root.locator("[data-processing-executor]").first
    message = executor.inner_text()
    assert "retry" in message.lower()
    failure = panel.root.locator("[data-processing-drawer]").get_by_text("Database access denied")
    expect(failure).to_have_count(1)
    panel.track.click()
    readings[scope] = (60, 60)
    panel.refresh()
    panel.shows(60, 60, 60, COMPLETE)
    expect(executor).to_have_text(message)
    expect(failure).to_have_count(1)


def test_late_refresh_does_not_restart_a_canceled_batch(context, dashboard, readings, scope):
    readings[scope] = (40, 60)
    panel = Panel(context, dashboard, scope)
    panel.track.click()

    held = []
    panel.page.route(STATUS, lambda route: held.append(route))
    with panel.page.expect_request(STATUS):
        panel.root.locator("[data-processing-refresh]").click()
    panel.cancel.click()
    panel.is_ordinary()
    readings[scope] = (60, 70)
    held.pop().fallback()
    panel.settle()
    expect(panel.root).to_contain_text("Consumed through 60; input head is 70.")
    panel.is_ordinary()

    # A target chosen while a refresh is pending is the input position the user saw.
    with panel.page.expect_request(STATUS):
        panel.root.locator("[data-processing-refresh]").click()
    panel.track.click()
    readings[scope] = (70, 90)
    held.pop().fallback()
    panel.shows(70, 70, 90, COMPLETE, NEWER)


def test_scope_switch_clears_the_target_and_ignores_late_responses(context, dashboard, readings, scope):
    other = create_scope(dashboard, "Another project")["scope_id"]
    readings.update({scope: (40, 60), other: (5, 9)})
    panel = Panel(context, dashboard, scope)
    panel.track.click()

    # The switch fails, so the user is still following the same Scope.
    notes = f"**/dashboard/notes?*scope={other}*"
    panel.page.route(notes, lambda route: route.fulfill(status=503))
    panel.choose_scope(other)
    expect(panel.page.locator("[data-scope-switch-error]")).to_be_visible()
    panel.settle()
    panel.shows(40, 60, 60, PENDING)
    panel.page.unroute(notes)

    late = []
    panel.page.route(f"**/dashboard/artifact-processing-status?scope={scope}*", lambda route: late.append(route))
    with panel.page.expect_request(STATUS):
        panel.root.locator("[data-processing-refresh]").click()
    panel.choose_scope(other)
    panel.page.wait_for_url(f"**scope={other}*")
    panel.settle()
    readings[scope] = (60, 70)
    late.pop().fulfill(
        content_type="text/html",
        body=dashboard.get(
            "/dashboard/artifact-processing-status", params={"scope": scope, "family": "atomic-memory", "lang": "en"}
        ).text,
    )
    expect(panel.root).to_contain_text("Consumed through 5; input head is 9.")
    panel.is_ordinary()
    panel.track.click()
    panel.shows(5, 9, 9, PENDING)

    panel.page.unroute(f"**/dashboard/artifact-processing-status?scope={scope}*")
    panel.page.go_back()
    expect(panel.root).to_have_attribute("data-scope", scope)
    panel.settle()
    panel.is_ordinary()


def test_target_survives_browsing_memories_but_not_leaving_the_page(context, dashboard, readings, scope):
    for text in ["Imported fact one.", "Imported fact two."]:
        saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text
    readings[scope] = (40, 60)
    panel = Panel(context, dashboard, scope)
    panel.track.click()

    readings[scope] = (50, 70)
    panel.page.locator(".note-selector:not(.active)").click()
    panel.page.wait_for_url("**artifact=*")
    panel.shows(50, 60, 70, PENDING, NEWER)

    for leave in ["/dashboard/topics", "/dashboard/home"]:
        panel.page.locator(f'.nav-link[href*="{leave}"]').first.click()
        panel.page.wait_for_url(f"**{leave}*")
        panel.page.go_back()
        panel.page.wait_for_url("**/dashboard/notes*")
        panel.settle()
        panel.is_ordinary()
        panel.track.click()

    panel.page.reload()
    panel.settle()
    panel.is_ordinary()

    # Simulate a document restored from the back/forward cache, which keeps its page memory.
    panel.track.click()
    with panel.page.expect_request(STATUS):
        panel.page.evaluate(
            """() => ['pagehide', 'pageshow'].forEach(
              type => window.dispatchEvent(new PageTransitionEvent(type, {persisted: true})))"""
        )
    panel.settle()
    panel.is_ordinary()


@pytest.mark.parametrize("denied", [401, 403, 404])
def test_lost_access_clears_the_tracked_progress(context, dashboard, readings, scope, denied):
    readings[scope] = (40, 60)
    panel = Panel(context, dashboard, scope)
    panel.track.click()
    readings[scope] = denied
    panel.refresh()
    expect(panel.root).to_contain_text("You cannot read processing status for this Scope.")
    panel.is_ordinary()
    expect(panel.track).to_be_disabled()

    readings[scope] = (60, 70)
    panel.refresh()
    panel.is_ordinary()
    expect(panel.track).to_be_enabled()


def test_tabs_track_independent_targets(context, dashboard, readings, scope):
    readings[scope] = (60, 60)
    first = Panel(context, dashboard, scope)
    first.track.click()
    first.shows(60, 60, 60, COMPLETE)

    # These two positions are equal when rounded to a JavaScript Number.
    readings[scope] = (2**53, 2**53 + 1)
    second = Panel(context, dashboard, scope)
    second.is_ordinary()
    second.track.click()
    second.shows(2**53, 2**53 + 1, 2**53 + 1, PENDING)
    first.refresh()
    first.shows(2**53, 60, 2**53 + 1, COMPLETE, NEWER)


def test_chinese_controls_and_results(context, dashboard, readings, scope):
    readings[scope] = (60, 70)
    panel = Panel(context, dashboard, scope, lang="zh")
    panel.root.get_by_role("button", name="跟踪到这里").click()
    expect(panel.batch.get_by_role("term")).to_have_text(["当前游标", "固定目标", "最新输入位置"])
    expect(panel.outcome).to_have_text("尚未处理到原批次的末尾。")
    readings[scope] = (70, 80)
    panel.refresh()
    expect(panel.outcome).to_have_text("原批次已处理完成。 已有新的输入到达。")
    panel.root.get_by_role("button", name="重置").click()
    expect(panel.batch.get_by_role("definition")).to_have_text(["70", "80", "80"])
    panel.root.get_by_role("button", name="取消").click()
    expect(panel.batch).to_be_hidden()
