# Copyright (c) 2026 OceanBase.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Check the fixed batch target through rendered Dashboard controls and status reads."""

import pytest

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.sources import SourceCursor
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def page(dashboard):
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            tab = browser.new_context().new_page()
            _route_dashboard_browser(tab, dashboard)
            yield tab
        finally:
            browser.close()


def _positions(dashboard, scope, cursor, new_sources):
    for index in new_sources:
        response = dashboard.post(
            "/v1/sources/content",
            json={"scope_id": scope, "source_id": str(index), "content": f"Conversation {index}"},
        )
        response.raise_for_status()

    # Simulate worker progress in the isolated SQLite database without invoking a model.
    async def advance():
        cursors = SourceCursorRepository()
        binding = FAMILY_BINDINGS["memory"]
        async with dashboard.app.state.application.primary_database.transaction() as connection:
            stored = await cursors.load(connection, scope, binding)
            await cursors.save(
                connection,
                scope,
                binding,
                SourceCursor(sequence=cursor),
                expected_generation=stored.generation if stored else None,
            )

    dashboard.portal.call(advance)


def test_track_through_a_moving_head_and_unavailable_progress(page, dashboard):
    scope = create_scope(dashboard, "Imported conversations")["scope_id"]
    _positions(dashboard, scope, 40, range(60))
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
    panel = page.locator("[data-artifact-processing]")
    refresh = panel.get_by_role("button", name="Refresh status")
    batch = panel.get_by_role("status").filter(has=page.locator("dl"))
    positions = batch.get_by_role("definition")
    panel.get_by_role("button", name="Track up to here").click()
    playwright.expect(positions).to_have_text(["40", "60", "60"])
    refresh.click()
    playwright.expect(refresh).to_be_enabled()
    playwright.expect(batch).to_contain_text("Batch pending")
    playwright.expect(panel).not_to_contain_text("blocked")

    _positions(dashboard, scope, 50, range(60, 70))
    refresh.click()
    playwright.expect(positions).to_have_text(["50", "60", "70"])
    playwright.expect(batch).to_contain_text("Batch pending")
    _positions(dashboard, scope, 60, [])
    refresh.click()
    playwright.expect(positions).to_have_text(["60", "60", "70"])
    playwright.expect(batch).to_contain_text("Batch complete")
    playwright.expect(batch.get_by_text("Newer inputs have arrived.")).to_be_visible()

    reset = panel.get_by_role("button", name="Reset")
    reset.click()
    playwright.expect(positions).to_have_text(["60", "70", "70"])
    playwright.expect(batch).to_contain_text("Batch pending")
    fragment = "**/dashboard/artifact-processing-status?*"
    page.route(fragment, lambda route: route.fulfill(status=503))
    refresh.click()
    playwright.expect(batch).to_contain_text("Last known positions")
    playwright.expect(positions).to_have_text(["60", "70", "70"])
    playwright.expect(reset).to_be_disabled()
    page.unroute(fragment)

    _positions(dashboard, scope, 71, [])
    refresh.click()
    playwright.expect(panel).to_contain_text("Input progress is unavailable")
    playwright.expect(batch).to_contain_text("Last known positions")
    playwright.expect(positions).to_have_text(["60", "70", "70"])
    _positions(dashboard, scope, 71, range(70, 72))
    refresh.click()
    playwright.expect(positions).to_have_text(["71", "70", "72"])
    playwright.expect(batch).to_contain_text("Batch complete")

    # Complete a refresh after the user cancels tracking.
    pending = []
    page.route(fragment, lambda route: pending.append(route))
    with page.expect_request(fragment):
        refresh.click()
    playwright.expect(refresh).to_be_disabled()
    panel.get_by_role("button", name="Cancel").click()
    route = pending.pop()
    route.fulfill(content_type="text/html", body=dashboard.get(route.request.url).text)
    playwright.expect(refresh).to_be_enabled()
    playwright.expect(batch).to_be_hidden()
    playwright.expect(panel.get_by_text("Consumed through 71; input head is 72.").first).to_be_visible()


def test_selecting_another_memory_keeps_the_original_target(page, dashboard):
    scope = create_scope(dashboard, "Saved memories")["scope_id"]
    for text in ("Use metric units.", "Write dates in ISO format."):
        dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text}).raise_for_status()
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
    panel = page.locator("[data-artifact-processing]")
    positions = panel.get_by_role("definition")
    track = panel.get_by_role("button", name="Track up to here")
    track.click()
    playwright.expect(positions).to_have_text(["0", "2", "2"])
    dashboard.post(
        "/v1/sources/content", json={"scope_id": scope, "source_id": "3", "content": "New conversation"}
    ).raise_for_status()
    panel.get_by_role("button", name="Refresh status").click()
    playwright.expect(positions).to_have_text(["0", "2", "3"])

    reading = page.locator("#note-reading .note-body")
    original = reading.inner_text()
    other = page.locator(".note-selector:not([aria-current])")
    selected = other.locator(".note-summary").inner_text()
    other.click()
    playwright.expect(reading).to_have_text(selected)
    playwright.expect(positions).to_have_text(["0", "2", "3"])
    playwright.expect(panel.get_by_text("Newer inputs have arrived.")).to_be_visible()

    panel.get_by_role("button", name="Cancel").click()
    page.go_back()
    playwright.expect(reading).to_have_text(original)
    playwright.expect(track).to_be_enabled()
    playwright.expect(positions).to_have_count(0)


def test_leaving_memories_via_browser_history_forgets_the_target(page, dashboard):
    scope = create_scope(dashboard, "History navigation")["scope_id"]
    page.goto(f"http://testserver/dashboard/topics?scope={scope}&lang=en")
    page.locator(".navbar-nav").get_by_role("link", name="Memories", exact=True).click()
    panel = page.locator("[data-artifact-processing]")
    track = panel.get_by_role("button", name="Track up to here")
    track.click()
    playwright.expect(panel.get_by_text("Batch complete")).to_be_visible()
    page.go_back()
    playwright.expect(panel).to_have_attribute("data-family", "topic-memory")
    page.go_forward()
    playwright.expect(track).to_be_enabled()
    playwright.expect(panel.get_by_role("definition")).to_have_count(0)


def test_denied_history_restore_does_not_revive_the_batch_after_recovery(page, dashboard):
    scope = create_scope(dashboard, "Restored access")["scope_id"]
    url = f"http://testserver/dashboard/notes?scope={scope}&lang=en"
    page.goto(url)
    page.get_by_role("link", name="Forgotten", exact=True).click()
    page.wait_for_url("**note_state=forgotten*")
    track = page.get_by_role("button", name="Track up to here")
    track.click()
    playwright.expect(page.get_by_text("Batch complete")).to_be_visible()

    # A failed history request leaves the existing workspace in place.
    page.route(url, lambda route: route.fulfill(status=401))
    with page.expect_response(url):
        page.go_back()
    page.unroute(url)
    page.get_by_role("link", name="Active", exact=True).click()
    page.wait_for_url("**note_state=active*")
    playwright.expect(track).to_be_enabled()


def test_tracking_stays_in_one_tab_and_clears_on_scope_change_or_denial(page, dashboard):
    scope = create_scope(dashboard, "New conversations")["scope_id"]
    other = create_scope(dashboard, "Another project")["scope_id"]
    url = f"http://testserver/dashboard/notes?scope={scope}&lang=en"
    page.goto(url)
    panel = page.locator("[data-artifact-processing]")
    track = panel.get_by_role("button", name="Track up to here")
    track.click()
    playwright.expect(panel.get_by_text("Batch complete")).to_be_visible()
    second = page.context.new_page()
    _route_dashboard_browser(second, dashboard)
    second.goto(url)
    playwright.expect(second.get_by_role("button", name="Track up to here")).to_be_enabled()
    playwright.expect(panel.get_by_text("Batch complete")).to_be_visible()

    _positions(dashboard, other, 0, [1])
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Another project")
    page.locator(f'.scope-picker .option[data-value="{other}"]').click()
    page.wait_for_url(f"**scope={other}*")
    playwright.expect(track).to_be_enabled()
    track.click()
    playwright.expect(panel.get_by_text("Batch pending.")).to_be_visible()
    fragment = "**/dashboard/artifact-processing-status?*"
    page.route(fragment, lambda route: route.fulfill(status=403))
    panel.get_by_role("button", name="Refresh status").click()
    playwright.expect(panel).to_contain_text("You cannot read processing status")
    playwright.expect(track).to_be_disabled()
    playwright.expect(panel.get_by_role("definition")).to_have_count(0)
    playwright.expect(panel).not_to_contain_text("Batch pending.")
    page.unroute(fragment)
    panel.get_by_role("button", name="Refresh status").click()
    playwright.expect(track).to_be_enabled()
