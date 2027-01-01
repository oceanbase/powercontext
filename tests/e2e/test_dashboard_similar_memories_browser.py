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

"""Drive the similar-memory panel with the real page scripts and a signed-in Dashboard session."""

import re
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser
from tests.test_dashboard_similar_memories import revise, save

SIMILAR = "/dashboard/notes/similar?"
COMPARE = "/dashboard/notes/similar/compare?"


class _Panel:
    """One opened memory, its panel, and control over how the network answers."""

    def __init__(self, page, expect, client: TestClient, scope: str, memories: dict[str, str]) -> None:
        self.page, self.expect, self.client = page, expect, client
        self.scope, self.memories = scope, memories
        # The browser reaches the Server through its session cookie only.
        self.token = client.headers.pop("Authorization").removeprefix("Bearer ")
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.answers: list[int | str] = []
        self.held: list[Any] = []
        self.root = page.locator("#note-reading [data-similar-memories]")
        # The same panel, as mounted for narrow screens. Only one of the two layouts is visible at a time.
        self.narrow = page.locator("#memory-accordion [data-similar-memories]")
        page.route("http://testserver/**", self._serve)

    def _serve(self, route) -> None:
        request = route.request
        if "/dashboard/notes/similar" in request.url:
            self.requests.append((request.url, request.headers))
            answer = self.answers.pop(0) if self.answers else None
            if answer == "hold":
                self.held.append(route)
                return
            if isinstance(answer, int):
                route.fulfill(status=answer, body="")
                return
        self.forward(route)

    def forward(self, route) -> None:
        request = route.request
        # The test client keeps the session cookie, because it follows the sign-in redirect itself.
        owned = {"host", "content-length", "cookie"}
        headers = {key: value for key, value in request.headers.items() if key not in owned}
        response = self.client.request(request.method, request.url, content=request.post_data_buffer, headers=headers)
        dropped = {"content-length", "content-encoding", "transfer-encoding"}
        route.fulfill(
            status=response.status_code,
            headers={key: value for key, value in response.headers.items() if key not in dropped},
            body=response.content,
        )

    def count(self, path: str) -> int:
        return sum(path in url for url, _ in self.requests)

    def part(self, name: str):
        return self.root.locator(f"[data-similar-{name}]")

    def compare(self, artifact: str) -> None:
        self.root.locator(f'[data-similar-suggestion="{artifact}"] [data-similar-compare]').click()

    def show_comparison(self) -> None:
        self.part("search").click()
        self.compare(self.memories["newer"])
        self.expect(self.root.locator("ins")).to_have_text("3.12")

    def resize(self, width: int) -> None:
        self.page.set_viewport_size({"width": width, "height": 1000})
        self.expect(self.root if width >= 1200 else self.narrow).to_be_visible()

    def expect_cleared(self, *, explained: bool = True) -> None:
        """No mounted copy, visible or not, still holds a suggestion or a compared text."""
        copies = self.page.locator("[data-similar-memories]")
        self.expect(copies).to_have_count(2)
        self.expect(copies.locator("[data-similar-suggestion], [data-similar-side], del, ins")).to_have_count(0)
        if explained:
            self.expect(self.part("status")).to_contain_text("You no longer have access to this Scope.")
            self.expect(self.part("retry")).to_be_hidden()


@pytest.fixture
def panel(dashboard: TestClient):
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Browser release project")["scope_id"]
    text = "The release project requires Python 3.11.\n部署环境是 Linux。"
    memories = {
        "source": save(dashboard, scope, text),
        "newer": save(dashboard, scope, text.replace("3.11", "3.12")),
        "copy": save(dashboard, scope, text, kind="fact"),
    }
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            opened = _Panel(page, playwright.expect, dashboard, scope, memories)
            page.goto(
                f"http://testserver/dashboard/notes?scope={scope}&artifact={memories['source']}&revision=1&lang=en"
            )
            page.locator('input[name="token"]').fill(opened.token)
            page.locator('button[type="submit"]').click()
            opened.root.wait_for(state="visible")
            # The page's own first reads must not be the ones that notice a session removed by a test.
            page.wait_for_load_state("networkidle")
            yield opened
            assert errors == []
        finally:
            browser.close()


def test_session_finds_and_compares_without_repeating_the_search(panel) -> None:
    expect, memories = panel.expect, panel.memories
    assert panel.requests == []
    panel.part("search").dblclick()
    expect(panel.part("suggestion")).to_have_count(2)
    panel.compare(memories["newer"])
    expect(panel.root.locator("del")).to_have_text("3.11")
    expect(panel.root.locator("ins")).to_have_text("3.12")
    assert panel.root.locator("del").evaluate("node => getComputedStyle(node).textDecorationLine") == "line-through"
    assert panel.root.locator("ins").evaluate("node => getComputedStyle(node).textDecorationLine") == "underline"
    panel.compare(memories["copy"])
    expect(panel.part("comparison")).to_contain_text("The two texts are identical.")
    expect(panel.root.locator("del, ins")).to_have_count(0)
    assert (panel.count(SIMILAR), panel.count(COMPARE)) == (1, 2)
    assert not any("authorization" in headers for _, headers in panel.requests)
    assert panel.token not in panel.page.content()
    assert panel.token not in panel.page.evaluate(
        "document.cookie + JSON.stringify({...localStorage, ...sessionStorage})"
    )

    panel.part("close-comparison").click()
    expect(panel.part("comparison")).to_be_empty()
    expect(panel.part("suggestion")).to_have_count(2)
    panel.part("close").click()
    expect(panel.part("results")).to_be_empty()
    details = panel.page.locator("#note-reading details.supporting-details").last
    details.locator(":scope > summary").click()
    assert details.evaluate("node => node.open")


def test_failures_are_retried_once_and_stay_on_the_selected_revision(panel) -> None:
    expect, memories = panel.expect, panel.memories
    panel.answers = [503]
    panel.part("search").click()
    expect(panel.part("status")).to_have_text("The search failed, so similar memories are unknown.")
    assert "No similar memories found" not in panel.root.inner_text()
    panel.part("retry").click()
    expect(panel.part("suggestion")).to_have_count(2)
    assert panel.count(SIMILAR) == 2

    headers = {"Authorization": f"Bearer {panel.token}"}
    panel.client.headers.update(headers)
    revise(panel.client, panel.scope, memories["newer"], "The release project requires Python 3.13.")
    del panel.client.headers["Authorization"]
    panel.answers = [503]
    panel.compare(memories["newer"])
    expect(panel.part("status")).to_have_text("The selected revisions could not be compared.")
    expect(panel.part("suggestion")).to_have_count(2)
    panel.part("retry").click()
    expect(panel.root.locator("ins")).to_have_text("3.12")
    expect(panel.part("comparison")).to_contain_text("is now at revision 2")
    assert (panel.count(SIMILAR), panel.count(COMPARE)) == (2, 2)


def test_lost_access_clears_suggestions_and_comparison(panel) -> None:
    expect, memories = panel.expect, panel.memories
    panel.part("search").click()
    panel.compare(memories["newer"])
    expect(panel.root.locator("ins")).to_have_text("3.12")
    panel.client.cookies.clear()
    panel.compare(memories["copy"])
    expect(panel.part("status")).to_contain_text("You no longer have access to this Scope.")
    expect(panel.part("results")).to_be_empty()
    expect(panel.part("comparison")).to_be_empty()
    expect(panel.part("retry")).to_be_hidden()


@pytest.mark.parametrize("status", [401, 403, 404])
def test_lost_access_in_one_layout_clears_the_other(panel, status: int) -> None:
    panel.resize(1280)
    panel.show_comparison()
    panel.resize(1000)
    if status == 401:
        panel.client.cookies.clear()
    else:
        panel.answers = [status]
    panel.narrow.locator("[data-similar-search]").click()
    panel.expect(panel.narrow.locator("[data-similar-status]")).to_contain_text("You no longer have access")
    panel.resize(1280)
    panel.expect_cleared()


def test_lost_access_found_by_another_request_clears_the_comparison(panel) -> None:
    page = panel.page
    session = dict(panel.client.cookies)
    refresh = page.locator("[data-processing-refresh]")

    def lose_access(notice: Callable[[], None]) -> None:
        panel.client.cookies.update(session)
        panel.show_comparison()
        panel.client.cookies.clear()
        notice()
        panel.expect_cleared()

    lose_access(refresh.click)
    lose_access(lambda: page.locator("#scope").evaluate("select => select.tomselect.load('release')"))
    # The memory cites this source, which opens in a dialog above the comparison.
    page.locator("#note-reading details.supporting-details > summary").first.click()
    lose_access(page.locator("#note-reading [data-evidence]").click)


@pytest.mark.parametrize("status", [403, 404])
def test_denied_processing_status_clears_the_comparison(panel, status: int) -> None:
    panel.show_comparison()
    panel.page.route("**/dashboard/artifact-processing-status?*", lambda route: route.fulfill(status=status, body=""))
    panel.page.locator("[data-processing-refresh]").click()
    panel.expect_cleared()


def test_lost_access_discards_pending_answers_in_every_layout(panel) -> None:
    session = dict(panel.client.cookies)
    panel.resize(1280)
    panel.part("search").click()
    panel.answers = ["hold", "hold"]
    panel.compare(panel.memories["newer"])
    panel.expect(panel.part("status")).to_have_text("Comparing the selected revisions…")
    panel.resize(1000)
    panel.narrow.locator("[data-similar-search]").click()
    panel.expect(panel.narrow.locator("[data-similar-status]")).to_have_text("Searching this Scope…")
    panel.client.cookies.clear()
    panel.page.locator("[data-processing-refresh]").click()
    panel.expect_cleared()
    # Both answers were produced while access was valid and arrive after its loss was detected.
    panel.client.cookies.update(session)
    assert len(panel.held) == 2
    for route in panel.held:
        panel.forward(route)
    panel.page.wait_for_timeout(100)
    panel.expect_cleared()


def test_temporary_failures_elsewhere_keep_the_comparison(panel) -> None:
    page, expect = panel.page, panel.expect
    refresh = page.locator("[data-processing-refresh]")
    status = re.compile(r"/dashboard/artifact-processing-status\?")
    answers: list[tuple[Callable[[Any], None], Callable[[], Any]]] = [
        (
            lambda route: route.fulfill(status=503, body=""),
            # The page may cancel the rest of a refused answer, so wait for the answer and not for its completion.
            lambda: page.expect_response(lambda response: bool(status.search(response.url)) and response.status == 503),
        ),
        (
            lambda route: route.abort("connectionfailed"),
            lambda: page.expect_event("requestfailed", lambda request: bool(status.search(request.url))),
        ),
    ]
    panel.show_comparison()
    for answer, arrival in answers:
        page.route(status, answer)
        with arrival():
            refresh.click()
        expect(refresh).to_be_enabled()
        expect(page.locator("[data-processing-feedback]")).not_to_be_empty()
        expect(panel.root.locator("ins")).to_have_text("3.12")
        expect(panel.part("suggestion")).to_have_count(2)


def test_history_does_not_restore_a_comparison(panel) -> None:
    page, expect, memories = panel.page, panel.expect, panel.memories
    entries = page.locator("#notes-browser nav.memory-items a")
    page.goto(f"http://testserver/dashboard/notes?scope={panel.scope}&artifact={memories['source']}&revision=1&lang=en")
    panel.show_comparison()
    entries.and_(page.locator(f'[href*="{memories["copy"]}"]')).click()
    selected = entries.and_(page.locator("[aria-current]"))
    expect(selected).to_have_attribute("href", re.compile(memories["copy"]))
    panel.expect_cleared(explained=False)
    page.go_back()
    expect(selected).to_have_attribute("href", re.compile(memories["source"]))
    panel.expect_cleared(explained=False)

    panel.show_comparison()
    panel.client.cookies.clear()
    page.go_forward()
    panel.expect_cleared(explained=False)


def test_late_answers_are_ignored(panel) -> None:
    expect, memories = panel.expect, panel.memories
    panel.answers = ["hold"]
    panel.part("search").click()
    expect(panel.part("status")).to_have_text("Searching this Scope…")
    panel.part("search").click()
    panel.part("close").click()
    panel.part("search").click()
    expect(panel.part("suggestion")).to_have_count(2)
    assert panel.count(SIMILAR) == 2

    # The answer for the first choice arrives after the reader picked another memory.
    panel.answers = ["hold"]
    panel.compare(memories["newer"])
    expect(panel.part("status")).to_have_text("Comparing the selected revisions…")
    panel.compare(memories["copy"])
    expect(panel.part("comparison")).to_contain_text("The two texts are identical.")
    for route in panel.held:
        panel.forward(route)
    panel.page.wait_for_timeout(100)
    expect(panel.part("comparison")).to_contain_text("The two texts are identical.")
    expect(panel.root.locator("ins")).to_have_count(0)


def test_scope_change_clears_the_panel_before_the_next_page_arrives(panel) -> None:
    expect, memories, page = panel.expect, panel.memories, panel.page
    page.evaluate("window.sameDocument = true")
    panel.part("search").click()
    panel.answers = ["hold"]
    panel.compare(memories["newer"])
    expect(panel.part("status")).to_have_text("Comparing the selected revisions…")
    navigation = []
    page.route("http://testserver/dashboard/notes?*", lambda route: navigation.append(route))
    page.locator("#scope").evaluate("""select => {
        select.tomselect.addOption({scope_id: 'another-scope', display_title: 'Another Scope'});
        select.tomselect.setValue('another-scope');
    }""")
    expect(panel.part("results")).to_be_empty()
    expect(panel.part("status")).to_be_empty()
    panel.forward(panel.held.pop())
    page.wait_for_timeout(100)
    expect(panel.part("comparison")).to_be_empty()
    assert len(navigation) == 1
    panel.forward(navigation.pop())
    expect(panel.root).to_have_count(0)
    assert page.evaluate("window.sameDocument") is True
    assert "Python 3.1" not in page.content()
