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

"""Exercise actual Dashboard navigation, form submission and clipboard behavior in Chromium."""

from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest

from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_context_preview import limited_dashboard as limited_dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
ORIGIN = "https://testserver"


@pytest.fixture
def preview(dashboard):
    with _open_preview(dashboard) as state:
        yield state


@contextmanager
def _open_preview(dashboard):
    scope = create_scope(dashboard, "Release engineering")["scope_id"]
    other = create_scope(dashboard, "Documentation")["scope_id"]
    saved = dashboard.post(
        "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Pending private release."}
    )
    assert saved.status_code == 200
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    login = dashboard.post(
        f"{ORIGIN}/dashboard/session", headers={"Origin": ORIGIN}, data={"token": token}, follow_redirects=False
    )
    assert login.status_code == 303
    posts = []
    errors = []

    def serve(route):
        request = route.request
        headers = request.headers
        # TestClient owns the signed-in session and language cookie for this in-process server.
        headers.pop("cookie", None)
        assert "authorization" not in headers
        if request.method == "POST":
            assert urlsplit(request.url).path == "/dashboard/context-preview"
            posts.append(request.post_data_json)
        response = dashboard.request(
            request.method, request.url, headers=headers, content=request.post_data_buffer, follow_redirects=False
        )
        returned = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
        route.fulfill(status=response.status_code, headers=returned, body=response.content)

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(permissions=["clipboard-read", "clipboard-write"])
            page.on("pageerror", lambda error: errors.append(error))
            page.route(f"{ORIGIN}/**", serve)
            page.goto(f"{ORIGIN}/dashboard/home?scope={scope}&lang=en")
            page.get_by_role("link", name="Context preview").click()
            expect(page.get_by_role("button", name="Prepare preview")).to_be_enabled()
            assert token not in page.content() and token not in page.evaluate("document.cookie")
            yield page, posts, scope, other
            assert not errors
        finally:
            browser.close()


@pytest.mark.parametrize("limited_dashboard", [3], indirect=True)
def test_entry_limit_feedback_precedes_submission_and_tracks_selection(limited_dashboard):
    with _open_preview(limited_dashboard) as (page, posts, _, _):
        page.get_by_label("Question", exact=True).fill("release")
        submit = page.get_by_role("button", name="Prepare preview")
        expect(page.get_by_text("Select at most 3 types.", exact=False)).to_be_visible()
        expect(page.get_by_text("Up to two items per type", exact=False)).to_be_visible()
        page.get_by_role("checkbox", name="Experience").check()
        expect(page.get_by_text("Up to one item per type", exact=False)).to_be_visible()
        page.get_by_role("checkbox", name="Profile").check()
        page.get_by_role("checkbox", name="Topic Memory").check()
        warning = page.get_by_role("alert").filter(has_text="Select at most 3 types.")
        expect(warning).to_be_visible()
        expect(page.get_by_text("Enter a whole number", exact=False)).to_be_hidden()
        submit.click()
        assert not posts

        page.get_by_role("checkbox", name="Experience").uncheck()
        expect(warning).to_be_hidden()
        submit.click()
        expect(page.locator("pre")).to_contain_text("Pending private release.")
        assert len(posts) == 1 and posts[0]["families"] == ["memory", "profile", "topic-memory"]


def test_no_implicit_preparation_and_exact_copy_without_receipt(preview, monkeypatch):
    page, posts, scope, _ = preview
    question = page.get_by_label("Question", exact=True)
    budget = page.get_by_role("spinbutton", name="Byte budget")
    memory = page.get_by_label("Atomic Memory")
    submit = page.get_by_role("button", name="Prepare preview")
    question.fill("  \n ")
    memory.uncheck()
    budget.fill("511")
    expect(page.get_by_text("Enter a question", exact=False)).to_be_visible()
    expect(page.get_by_text("Select at least one type.")).to_be_visible()
    expect(page.get_by_text("Enter a whole number", exact=False)).to_be_visible()
    submit.click()
    expect(question).to_be_focused()
    for amount in ("32769", "", "512.5"):
        budget.fill(amount)
        submit.click()
        expect(page.get_by_text("Enter a whole number", exact=False)).to_be_visible()

    question.fill("Which tag?")
    for family in ("Topic Memory", "Experience", "Profile", "Atomic Memory"):
        page.get_by_role("checkbox", name=family).check()
    page.get_by_role("button", name="4,096").click()
    assert not posts
    text = "\r\n  发布 🚀  <em>release</em> & 'tag'\n\t\n"

    async def without_receipt(self, path, payload):
        return {"status": "ready", "content": text, "content_bytes": len(text.encode())}

    monkeypatch.setattr(DashboardAPI, "read", without_receipt)
    submit.click()
    expect(page.get_by_text("No receipt was returned", exact=False)).to_be_visible()
    assert posts == [
        {
            "scope_id": scope,
            "query": "Which tag?",
            "families": ["memory", "experience", "profile", "topic-memory"],
            "max_bytes": 4096,
        }
    ]
    assert page.locator("pre").text_content() == text
    expect(page.get_by_text(f"{len(text.encode())} / 4,096 UTF-8 bytes")).to_be_visible()
    expect(page.get_by_text("Reported omissions")).to_have_count(0)
    page.get_by_role("button", name="Copy text").click()
    expect(page.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == text
    for edit in (memory.uncheck, lambda: budget.fill("512"), lambda: question.fill("Changed question")):
        edit()
        expect(page.locator("pre")).to_have_count(0)
        submit.click()
        expect(page.locator("pre")).to_be_visible()
    assert len(posts) == 4
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_late_results_cannot_replace_new_input_or_cross_scopes(preview, dashboard):
    page, posts, _, other = preview
    question = page.get_by_label("Question", exact=True)
    submit = page.get_by_role("button", name="Prepare preview")
    held = []

    def intercept(route):
        request = route.request
        if request.method == "POST":
            query = request.post_data_json["query"]
            if query == "pending":
                response = dashboard.post(request.url, headers={"Origin": ORIGIN}, json=request.post_data_json)
                assert response.status_code == 200
                held.append((route, response))
                return
            errors = {"expired": 401, "denied": 403, "failure": 503}
            if query in errors:
                route.fulfill(status=errors[query], body="private detail")
                return
        route.fallback()

    page.route("**/dashboard/context-preview?*", intercept)
    for query, message in (
        ("expired", "Sign in to continue."),
        ("denied", "You do not have access"),
        ("failure", "Context preparation failed"),
    ):
        question.fill(query)
        submit.click()
        expect(page.get_by_role("alert")).to_contain_text(message)
        assert "private detail" not in page.locator("#main").inner_text()
        expect(page.get_by_text("No context was returned")).to_have_count(0)

    def start_delayed_request():
        question.fill("pending")
        with page.expect_request(lambda request: request.method == "POST"):
            submit.click()
        expect(submit).to_be_disabled()

    start_delayed_request()
    question.fill("new question")
    submit.click()
    expect(page.get_by_text("No matches were found", exact=False)).to_be_visible()
    route, old = held.pop()
    assert "Pending private release." in old.text
    route.fulfill(status=200, content_type="text/html", body=old.content)
    expect(page.locator("pre")).to_have_count(0)
    expect(page.get_by_role("alert")).to_have_count(0)

    page.get_by_role("checkbox", name="Experience").check()
    page.get_by_role("spinbutton", name="Byte budget").fill("2000")
    start_delayed_request()
    page.locator(".scope-picker .ts-control").click()
    page.locator(f'.scope-picker .option[data-value="{other}"]').click()
    page.wait_for_url(f"**scope={other}")
    route, old = held.pop()
    assert "Pending private release." in old.text
    route.fulfill(status=200, content_type="text/html", body=old.content)
    expect(question).to_have_value("")
    expect(page.locator("pre")).to_have_count(0)
    expect(page.get_by_role("checkbox", name="Experience")).not_to_be_checked()
    expect(page.get_by_role("spinbutton", name="Byte budget")).to_have_value("4096")
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.get_by_text("No matches were found", exact=False)).to_have_count(0)
    question.fill("documentation")
    submit.click()
    expect(page.get_by_text("No matches were found", exact=False)).to_be_visible()
    assert len(posts) == 2 and posts[-1]["scope_id"] == other
