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
