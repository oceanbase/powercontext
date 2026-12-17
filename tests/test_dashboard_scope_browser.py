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

"""Exercise scope navigation with the real HTMX and Web Awesome Tree scripts.

Requires the notebooks extra and an installed Playwright Chromium browser.
POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge instead.
"""

import os
import re
import time
from itertools import pairwise

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import revoke_scope


def test_switcher_paginates_roots_and_children_independently(dashboard: TestClient) -> None:
    def options(**params):
        response = dashboard.get("/dashboard/scope-options", params={"group": "independent", **params})
        assert response.status_code == 200
        return response.json()

    roots = {create_scope(dashboard, f"Root {index:02d}")["scope_id"] for index in range(27)}
    first = options()
    second = options(cursor=first["next_cursor"])
    assert roots <= {row["scope_id"] for row in first["items"] + second["items"]}
    branch = next(row["scope_id"] for row in second["items"] if row["scope_id"] in roots)
    assert not any(row["has_children"] for row in second["items"])
    children = {create_scope(dashboard, f"Child {index:02d}", parent=branch)["scope_id"] for index in range(26)}
    assert [row["scope_id"] for row in options(cursor=first["next_cursor"])["items"] if row["has_children"]] == [branch]
    page = options(branch=branch)
    last = options(branch=branch, cursor=page["next_cursor"])
    assert last["next_cursor"] is None
    assert {row["scope_id"] for row in page["items"] + last["items"]} == children
    assert options()["items"] == first["items"]


def test_scope_navigation_has_no_separate_catalog_or_native_picker(dashboard: TestClient) -> None:
    for path in ("scopes", "entry", "entry/scopes"):
        assert dashboard.get(f"/dashboard/{path}").status_code == 404
    for path in ("notes", "home?scope=", "observability", "runtime", "notes?scope=missing"):
        markup = dashboard.get(f"/dashboard/{path}").text
        assert markup.count('id="scope-switcher"') == 1
        assert markup.count('aria-controls="scope-switcher"') == 1
        assert '<select id="scope"' not in markup
        assert 'data-choose=""' not in markup
        assert "/dashboard/scopes" not in markup and "/dashboard/entry" not in markup


@pytest.fixture
def scope_page(dashboard: TestClient):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"))
        except playwright.Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
            raise
        context = browser.new_context()
        page = context.new_page()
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

        context.route("http://testserver/**", serve)
        yield page
        browser.close()
        assert not errors


@pytest.mark.parametrize(
    ("source", "destination"), [("observability", "home"), ("runtime", "home"), ("notes", "notes")]
)
def test_switching_from_global_or_empty_pages_uses_the_top_bar(dashboard: TestClient, scope_page, source, destination):
    page = scope_page
    target = create_scope(dashboard, "Target scope")["scope_id"]
    page.goto(f"http://testserver/dashboard/{source}?scope=&period=30d")
    assert not page.locator(".scope-hub").is_visible()
    page.locator("[data-scope-trigger]").click()
    page.locator("#scope-find").fill("Target scope")
    page.locator(f'#scope-switcher button[data-choose="{target}"]').click()
    page.wait_for_url(re.compile(rf"/dashboard/{destination}\?.*scope={target}"))
    assert "period=30d" in page.url
    assert page.locator("#scope").input_value() == target
    assert page.locator("#scope-switcher").is_hidden()


@pytest.mark.parametrize("selection", ["mouse", "keyboard"])
def test_scope_navigation_keeps_picker_closed(dashboard: TestClient, selection: str, scope_page) -> None:
    page = scope_page
    first = create_scope(dashboard, "Browser scope Alpha")["scope_id"]
    second = create_scope(dashboard, "Browser scope Beta")["scope_id"]

    page.goto(f"http://testserver/dashboard/home?scope={first}")
    page.locator("[data-scope-trigger]").click()
    search = page.locator("#scope-find")
    search.fill("Browser scope Beta")
    option = page.locator(f'#scope-switcher button[data-choose="{second}"]')
    option.wait_for(state="visible")
    if selection == "mouse":
        option.click()
    else:
        search.press("ArrowDown")
        search.press("Enter")
    page.wait_for_url(f"**scope={second}")
    page.wait_for_function("document.activeElement === document.querySelector('#main')")
    assert page.locator("#scope-switcher").is_hidden()
    assert page.locator("#main").evaluate("element => element === document.activeElement")

    # The replacement picker must still open, search, and close normally.
    page.locator("[data-scope-trigger]").click()
    search.fill("Browser scope Alpha")
    page.locator(f'#scope-switcher button[data-choose="{first}"]').wait_for(state="visible")
    search.press("Escape")
    assert page.locator("#scope-switcher").is_hidden()


def test_pins_and_inline_branches_preserve_the_selected_scope_and_feature(dashboard: TestClient, scope_page):
    page = scope_page
    start = create_scope(dashboard, "Start")["scope_id"]
    parent = create_scope(dashboard, "Engineering")["scope_id"]
    child = create_scope(dashboard, "Search", parent=parent)["scope_id"]
    leaf = create_scope(dashboard, "Ranking", parent=child)["scope_id"]
    page.goto(f"http://testserver/dashboard/handoff?scope={start}")
    location = page.url
    page.locator(".scope-form [data-pin]").click()
    page.keyboard.press("Control+k")
    search = page.locator("#scope-find")
    search.fill("Engineering/Search/Ranking")
    dialog = page.locator("#scope-switcher")
    dialog.locator(f'[data-locate="{leaf}"]').click()
    page.wait_for_function("document.activeElement.dataset.scopeId === " + repr(leaf))
    page.keyboard.press("p")
    for scope_id in (parent, child):
        dialog.locator(f'wa-tree-item[data-scope-id="{scope_id}"] > .scope-line [data-pin]').click()
    assert page.url == location
    assert page.locator("#scope").input_value() == start
    assert page.locator("[data-scope-pins] .scope-target").count() == 3
    page.keyboard.press("Escape")
    page.locator("[data-scope-trigger]").click()
    dialog.locator('[data-section="independent"][aria-pressed="true"]').wait_for()
    assert page.url == location
    dialog.locator('[data-section="pins"]').click()
    dialog.locator(f'button[data-choose="{leaf}"]').click()
    page.wait_for_url(re.compile(r"/dashboard/handoff\?.*scope=" + leaf))
    page.reload()
    page.locator("[data-all-pins]").click()
    dialog.locator('[data-section="pins"][aria-pressed="true"]').wait_for()
    assert dialog.locator("[data-scope-hits] .scope-target").count() == 4
    assert "Engineering" not in page.evaluate("JSON.stringify(localStorage)")
    dialog.locator(f'button[data-choose="{start}"]').click()
    page.wait_for_url(re.compile(r"/dashboard/handoff\?.*scope=" + start))


def test_pins_from_open_tabs_preserve_each_others_changes(dashboard: TestClient, scope_page):
    first = create_scope(dashboard, "First")["scope_id"]
    second = create_scope(dashboard, "Second")["scope_id"]
    other = scope_page.context.new_page()
    for page, scope in ((scope_page, first), (other, second)):
        page.goto(f"http://testserver/dashboard/home?scope={scope}")
        page.locator(".scope-form [data-pin]").wait_for()

    def reload_pins():
        other.reload()
        other.locator(".scope-form [data-pin]").wait_for()
        return other.locator("[data-scope-pins] [data-pin]").evaluate_all("nodes => nodes.map(n => n.dataset.pin)")

    scope_page.locator(".scope-form [data-pin]").click()
    other.locator(".scope-form [data-pin]").click()
    assert reload_pins() == [second, first]
    scope_page.locator(".scope-form [data-pin]").click()
    assert reload_pins() == [second]


def test_reopening_after_expiry_drops_revoked_ancestors_and_pins(dashboard: TestClient, scope_page):
    page = scope_page
    page.clock.install()
    root = create_scope(dashboard, "Former parent")["scope_id"]
    child = create_scope(dashboard, "Current", parent=root)["scope_id"]
    page.goto(f"http://testserver/dashboard/home?scope={child}")
    page.keyboard.press("Control+k")
    parent = page.locator(f'wa-tree-item[data-scope-id="{root}"]')
    parent.locator(":scope > .scope-line [data-pin]").click()
    page.keyboard.press("Escape")
    page.locator(f'[data-scope-pins] [data-pin="{root}"]').wait_for()

    revoke_scope(dashboard, root)
    page.clock.fast_forward(31_000)
    page.keyboard.press("Control+k")
    page.locator(f'wa-tree > wa-tree-item[data-scope-id="{child}"]').wait_for(timeout=5000)
    assert not parent.count()
    assert not page.locator("[data-scope-pins] [data-pin]").count()
    assert "Former parent" not in page.locator("[data-scope-trigger]").inner_text()


def test_search_appends_results_without_replacing_earlier_choices(dashboard: TestClient, scope_page):
    page = scope_page
    ids = {create_scope(dashboard, f"Appendable {index}")["scope_id"] for index in range(10)}
    page.goto("http://testserver/dashboard/home?scope=&lang=en")
    page.locator("[data-scope-trigger]").click()
    page.locator("#scope-find").fill("Appendable")
    hits = page.locator("[data-scope-hits]")
    choices = hits.locator("[data-choose]")
    choices.first.wait_for()
    first = choices.first.get_attribute("data-choose")
    hits.evaluate("element => element.scrollTop = element.scrollHeight")
    choices.nth(len(ids) - 1).wait_for()
    loaded = choices.evaluate_all("nodes => nodes.map(node => node.dataset.choose)")
    assert loaded[0] == first
    assert len(loaded) == len(ids)
    assert set(loaded) == ids
    choices.last.click()
    page.wait_for_url(f"**scope={loaded[-1]}**")


def test_switcher_reads_on_demand_and_reuses_results_across_pages(dashboard: TestClient, scope_page):
    page = scope_page
    page.clock.install()
    root = create_scope(dashboard, "Root")["scope_id"]
    child = create_scope(dashboard, "Child", parent=root)["scope_id"]
    requests = []
    page.on("request", lambda request: requests.append(request.url))

    def reads():
        return [url for url in requests if "group=initial" in url or "locate=" in url]

    page.goto(f"http://testserver/dashboard/home?scope={child}")
    page.locator("[data-scope-trigger]").hover()
    page.clock.fast_forward(1_000)
    assert not reads()
    for feature, expected in (("home", 2), ("notes", 2), ("handoff", 4)):
        if feature != "home":
            page.locator(f'a.nav-link[href*="/dashboard/{feature}?"]').click()
            page.wait_for_url(f"**/dashboard/{feature}?**")
        page.keyboard.press("Control+k")
        page.locator(f'wa-tree-item[data-scope-id="{child}"]').wait_for()
        page.keyboard.press("Escape")
        assert len(reads()) == expected
        if feature == "notes":
            page.clock.fast_forward(31_000)


def test_deep_scope_tree_distinguishes_descendants_from_siblings(dashboard: TestClient, scope_page):
    page = scope_page
    chain = []
    for title in ("Engineering", "Search", "Ranking", "Benchmarks", "Offline", "Queries", "Samples", "Results"):
        scope = create_scope(dashboard, title, parent=chain[-1] if chain else None)
        chain.append(scope["scope_id"])
    sibling = create_scope(dashboard, "Online", parent=chain[3])["scope_id"]

    def row(scope_id):
        return page.locator(f'wa-tree-item[data-scope-id="{scope_id}"]')

    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.goto(f"http://testserver/dashboard/home?scope={chain[0]}&lang=en")
    page.locator(".scope-form [data-pin]").wait_for()
    assert not any(url.endswith("/wa-tree.js") for url in requests)
    requests.clear()
    page.locator("[data-scope-trigger]").click()
    row(chain[0]).wait_for()
    assert sum("/dashboard/scope-options?" in url for url in requests) == 1
    for scope_id in chain[:-1]:
        row(scope_id).press("ArrowRight")
    row(chain[-1]).wait_for()
    page.keyboard.press("Escape")
    page.locator("[data-scope-trigger]").click()
    row(chain[-1]).wait_for()

    for width in (1100, 390):
        page.set_viewport_size({"width": width, "height": 880})
        offsets = [
            row(key).locator(":scope > .scope-line strong").evaluate("el => el.getBoundingClientRect().x")
            for key in chain
        ]
        assert all(left < right for left, right in pairwise(offsets))
        assert (
            row(sibling).locator(":scope > .scope-line strong").evaluate("el => el.getBoundingClientRect().x")
            == offsets[4]
        )

    page.set_viewport_size({"width": 320, "height": 880})
    assert row(chain[-1]).get_by_text("Parent · Samples").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    toggle = row(chain[4])
    toggle.press("ArrowLeft")
    row(chain[-1]).wait_for(state="hidden")
    assert all(row(key).is_visible() for key in [*chain[:5], sibling])
    assert all(row(key).is_hidden() for key in chain[5:])
    toggle.press("ArrowRight")
    row(chain[-1]).wait_for()
    assert all(row(key).is_visible() for key in chain)

    # Opening on a deep selection includes nearby branches without one request per level.
    page.goto(f"http://testserver/dashboard/home?scope={chain[5]}&lang=en")
    page.locator(".scope-form [data-pin]").wait_for()
    requests.clear()
    page.locator("[data-scope-trigger]").click()
    row(chain[5]).wait_for()
    row(sibling).wait_for()
    assert sum("/dashboard/scope-options?" in url for url in requests) == 2


@pytest.mark.parametrize("language", ["zh", "en"])
def test_prompt_groups_search_and_source_filter(dashboard: TestClient, language: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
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
        assert not errors
        browser.close()
