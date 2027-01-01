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

"""Exercise suggestion retries, dismissal and late responses in Chromium."""

from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser
from tests.test_dashboard_similar_memories import SIMILAR, _save

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
ROUTE = f"**{SIMILAR}?*"


@pytest.fixture
def browser_page(dashboard):
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        errors = []
        try:
            page = browser.new_page()
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)
            yield page
            assert not errors
        finally:
            browser.close()


def test_explicit_search_and_retry_compare_exact_revisions_and_return_focus(dashboard, browser_page):
    scope = create_scope(dashboard, "Versions")["scope_id"]
    source = _save(dashboard, scope, "Build using Python 3.11.\n生产环境。")["artifact_id"]
    target = _save(dashboard, scope, "Build using Python 3.12.\n生产环境。")["artifact_id"]
    same = _save(dashboard, scope, "Build using Python 3.11.\n生产环境。")["artifact_id"]
    page = browser_page
    requests = []
    page.on("request", lambda req: requests.append(parse_qs(urlsplit(req.url).query)) if SIMILAR in req.url else None)
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={source}&revision=1&lang=en")
    find = page.get_by_role("button", name="Find similar memories")
    dialog = page.get_by_role("dialog", name="Compare memories")
    retry = dialog.get_by_role("button", name="Retry")
    find.wait_for()
    assert not requests
    page.route(ROUTE, lambda route: route.fulfill(status=503), times=1)
    find.click()
    expect(dialog).to_contain_text("Could not search")
    expect(dialog).not_to_contain_text("No other active memories")
    assert len(requests) == 1
    retry.click()
    entries = dialog.get_by_role("listitem")
    expect(entries).to_have_count(2)
    assert len(requests) == 2 and requests[0] == requests[1]
    compare = entries.filter(has_text=target).get_by_role("button")
    compare.click()
    expect(dialog.locator("del")).to_have_text("3.11")
    expect(dialog.locator("ins")).to_have_text("3.12")
    assert len(requests) == 3 and requests[-1]["other_revision"] == ["1"]
    page.route(ROUTE, lambda route: route.fulfill(status=404), times=1)
    entries.filter(has_text=same).get_by_role("button").click()
    expect(dialog).to_contain_text("A selected revision is no longer available")
    expect(dialog.locator("del, ins")).to_have_count(0)
    retry.click()
    expect(dialog).to_contain_text("Both revisions have identical text.")
    assert requests[-1] == requests[-2] and requests[-1]["other"] == [same]
    page.keyboard.press("Escape")
    expect(find).to_be_focused()
    page.get_by_text("Revisions and changes").click()
    expect(page.get_by_role("heading", name="Revision history")).to_be_visible()

    find.click()
    compare.click()
    expect(dialog.locator("ins")).to_have_text("3.12")
    page.route(ROUTE, lambda route: route.fulfill(status=403), times=1)
    entries.filter(has_text=same).get_by_role("button").click()
    expect(dialog).to_contain_text("Access to these memories is no longer available")
    expect(dialog).not_to_contain_text("Python")
    expect(dialog.get_by_role("link")).to_have_count(0)
    dialog.get_by_role("button", name="Close comparison").click()
    expect(find).to_be_focused()


def test_late_comparison_cannot_follow_history_to_another_scope(dashboard, browser_page):
    first = create_scope(dashboard, "First scope")["scope_id"]
    second = create_scope(dashboard, "Second scope")["scope_id"]
    _save(dashboard, first, "First scope content")
    _save(dashboard, second, "Second scope Python 3.11")
    _save(dashboard, second, "Second scope Python 3.12")
    page = browser_page
    page.goto(f"http://testserver/dashboard/home?scope={first}&lang=en")
    page.locator(".navbar").get_by_role("link", name="Memories", exact=True).click()
    page.wait_for_url("**/dashboard/notes?**")
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Second scope")
    page.locator(f'.scope-picker .option[data-value="{second}"]').click()
    page.wait_for_url(f"**scope={second}")
    find = page.get_by_role("button", name="Find similar memories")
    dialog = page.get_by_role("dialog", name="Compare memories")
    find.click()
    pending = []
    page.route(ROUTE, lambda route: pending.append(route), times=1)
    with page.expect_request(ROUTE):
        dialog.get_by_role("button", name="Compare", exact=True).click()
    delayed = dashboard.get(pending[0].request.url).raise_for_status()
    assert "Python" in delayed.text
    page.go_back()
    expect(page.locator("#note-reading")).to_contain_text("First scope content")
    expect(dialog).not_to_be_visible()
    find.click()
    expect(dialog).to_contain_text("No other active memories matched")
    pending[0].fulfill(status=200, content_type="text/html", body=delayed.content)
    expect(dialog).not_to_contain_text("Python")
    expect(dialog.get_by_role("button", name="Retry")).not_to_be_visible()


@pytest.mark.parametrize(
    ("separator", "version", "new_arch"),
    [
        pytest.param("\n", "3.12", None, id="release-matrix"),
        pytest.param("\n", "3.12", "riscv64", id="changes-at-both-ends"),
        pytest.param(" | ", "3.12", None, id="single-line"),
        pytest.param(" | ", "3.12", "riscv64", id="single-line-changes-at-both-ends"),
        pytest.param(" | ", "3.12+", "riscv64", id="shifted-single-line"),
        pytest.param(" | ", "3.12 stable", "riscv64 (new)", id="shifted-at-both-ends"),
    ],
)
def test_only_changed_versions_and_platforms_are_marked(dashboard, browser_page, separator, version, new_arch):
    scope = create_scope(dashboard, "Release matrix")["scope_id"]
    matrix = separator.join(
        f"- {component} / {system} / {arch}"
        for component in ("api", "worker", "cli", "gateway", "scheduler")
        for system in ("Linux", "macOS")
        for arch in ("x86_64", "arm64")
    )
    before = f"最低 Python 版本为 3.11{separator}{matrix}"
    after = before.replace("3.11", version)
    if new_arch:
        after = after.removesuffix("arm64") + new_arch
    source = _save(dashboard, scope, before)["artifact_id"]
    _save(dashboard, scope, after)
    page = browser_page
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={source}&revision=1&lang=en")
    page.get_by_role("button", name="Find similar memories").click()
    dialog = page.get_by_role("dialog", name="Compare memories")
    dialog.get_by_role("button", name="Compare", exact=True).click()
    expect(dialog.locator(".similar-text")).to_have_count(2)
    assert dialog.locator(".similar-text").all_text_contents() == [before, after]
    assert dialog.locator("del").all_text_contents() == (["3.11", "arm64"] if new_arch else ["3.11"])
    assert dialog.locator("ins").all_text_contents() == ([version, new_arch] if new_arch else [version])
