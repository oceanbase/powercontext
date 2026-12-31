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

"""Exercise preview submission, invalidation and copying in a real browser.

Requires Playwright and Chromium. POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge.
"""

import json
from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_context_preview import QUESTION, SHORT, remember
from tests.test_dashboard_context_preview import prepare as prepare
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

playwright = pytest.importorskip("playwright.sync_api")

EXACT = "\r\n# Heading\r\n\t多字节 🚀  \n</script><img src=x onerror='window.executed=true'>\n<b>bold</b> &amp;\u2028end \n\n"
# Real responses arrive, but the page sees each one only when the test releases it, even after an abort.
HOLD_RESPONSES = """
window.held = [];
const realFetch = window.fetch;
window.fetch = async (url, options) => {
  if (!String(url).startsWith('/dashboard/context-preview')) return realFetch(url, options);
  const response = await realFetch(url, {...options, signal: undefined});
  await new Promise(resolve => window.held.push(resolve));
  return response;
};
"""


class Preview:
    def __init__(self, page, posts, errors):
        self.page = page
        self.posts = posts
        self.errors = errors
        self.question = page.locator("#preview-question")
        self.budget = page.locator("#preview-budget")
        self.submit = page.locator('[data-context-preview] button[type="submit"]')
        self.output = page.locator("[data-preview-output]")
        self.status = page.locator("[data-preview-status]")
        self.stale = page.locator("[data-preview-stale]")

    def open(self, scope):
        self.page.goto(f"http://testserver/dashboard/context-preview?scope={scope}&lang=en")

    def choose(self, *families):
        for box in self.page.locator('[data-preview-field="families"]').all():
            box.set_checked(box.get_attribute("value") in families)

    def run(self, question=QUESTION, budget=4096):
        self.question.fill(question)
        self.budget.fill(str(budget))
        self.submit.click()

    def answer(self, **response):
        """Replace the Dashboard endpoint's answer, for states the local service does not produce."""
        self.page.route(
            lambda url: url.startswith("http://testserver/dashboard/context-preview?period"),
            lambda route: route.fulfill(**response) if response else route.abort(),
        )

    def release(self, index):
        self.page.wait_for_function("index => window.held.length > index", arg=index)
        self.page.evaluate("index => window.held[index]()", index)
        self.page.evaluate("() => new Promise(resolve => setTimeout(resolve, 50))")


@contextmanager
def opened(dashboard, *scripts):
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            errors, posts = [], []
            page.on("pageerror", lambda error: errors.append(error))
            page.on("request", lambda request: posts.append(request) if request.method == "POST" else None)
            for script in scripts:
                page.add_init_script(script)
            _route_dashboard_browser(page, dashboard)
            yield Preview(page, posts, errors)
            assert errors == []
            for request in posts:
                assert QUESTION not in request.url and "authorization" not in request.headers
        finally:
            browser.close()


def test_only_a_valid_explicit_submission_prepares_once(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Preview browser submit")["scope_id"]
    remember(dashboard, scope, SHORT)
    expect = playwright.expect
    with opened(dashboard) as preview:
        preview.open(scope)
        preview.question.fill(" \n ")
        preview.choose()
        preview.budget.fill("511")
        preview.submit.click()
        for name in ("question", "families", "budget"):
            expect(preview.page.locator(f'[data-preview-field-error="{name}"]')).not_to_be_empty()
        expect(preview.question).to_be_focused()
        preview.question.fill("🚀" * 8193)
        preview.choose("memory", "topic-memory")
        for invalid in ("511", "32769", "600.5", "-600", ""):
            preview.budget.fill(invalid)
            preview.submit.click()
            expect(preview.budget).to_have_attribute("aria-invalid", "true")
            expect(preview.question).to_have_attribute("aria-invalid", "true")
        assert preview.posts == []

        # Enter types a line break in the question and never submits it.
        preview.budget.fill("4096")
        preview.question.fill(QUESTION)
        preview.question.press("Enter")
        assert preview.question.input_value() == QUESTION + "\n"
        assert preview.posts == []

        preview.submit.dblclick()
        expect(preview.output.locator("[data-preview-text]")).to_contain_text("redeploy the previous tag")
        assert len(preview.posts) == 1
        assert json.loads(preview.posts[0].post_data) == {
            "scope_id": scope,
            "query": QUESTION + "\n",
            "families": ["memory", "topic-memory"],
            "max_bytes": 4096,
        }
        # A completed response cannot turn the second half of a double click into another submission.
        preview.submit.dispatch_event("click", {"detail": 2})
        expect(preview.status).to_have_text("Preview ready.")
        assert len(preview.posts) == 1
        # Holding Enter in the budget repeats the key but submits once.
        preview.budget.focus()
        for _ in range(4):
            preview.page.keyboard.down("Enter")
        preview.page.keyboard.up("Enter")
        expect(preview.status).to_have_text("Preview ready.")
        assert len(preview.posts) == 2


def test_committing_composed_text_does_not_submit(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Preview browser composition")["scope_id"]
    with opened(dashboard) as preview:
        preview.open(scope)
        session = preview.page.context.new_cdp_session(preview.page)
        enter = {"key": "Process", "code": "Enter", "windowsVirtualKeyCode": 229}
        for field, composing, committed in (
            (preview.question, "ru he fa bu", "如何发布"),
            (preview.budget, "4096", "4096"),
        ):
            field.fill("")
            field.focus()
            session.send("Input.imeSetComposition", {"text": composing, "selectionStart": 0, "selectionEnd": 4})
            session.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", **enter})
            session.send("Input.insertText", {"text": committed})
            session.send("Input.dispatchKeyEvent", {"type": "keyUp", **enter})
            assert field.input_value() == committed
        assert preview.posts == []


@pytest.mark.parametrize("clipboard", ["copy event", "clipboard API"])
def test_displayed_and_copied_text_is_exact_and_inert(dashboard, prepare, clipboard: str) -> None:
    scope = create_scope(dashboard, "Preview browser copy")["scope_id"]
    size = len(EXACT.encode())
    prepare.respond = httpx.Response(
        200,
        json={
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": EXACT,
            "content_bytes": size,
        },
    )
    # This origin is not a secure context, so the browser offers no Clipboard API until a test supplies one.
    script = (
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { window.copied = text; }}});"
        if clipboard == "clipboard API"
        else "window.addEventListener('paste', event => { window.copied = event.clipboardData.getData('text/plain'); });"
    )
    with opened(dashboard, script) as preview:
        preview.open(scope)
        preview.run()
        view = preview.output.locator("[data-preview-text]")
        playwright.expect(view).to_contain_text("bold")
        assert view.evaluate("element => element.textContent") == EXACT
        assert view.locator("*").count() == 0
        playwright.expect(preview.output.locator("[data-preview-bytes]")).to_have_text(f"{size} of 4,096 UTF-8 bytes")
        playwright.expect(preview.output.locator('[data-preview-receipt="missing"]')).to_be_visible()

        preview.output.locator("[data-preview-copy]").click()
        playwright.expect(preview.output.locator("[data-preview-copy-status]")).to_have_text("Copied")
        if clipboard == "copy event":
            preview.question.focus()
            preview.page.keyboard.press("ControlOrMeta+V")
        assert preview.page.evaluate("window.copied") == EXACT
        assert preview.page.evaluate("window.executed") is None


def test_a_refused_copy_says_so(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Preview browser refused copy")["scope_id"]
    remember(dashboard, scope, SHORT)
    with opened(dashboard, "document.execCommand = () => false;") as preview:
        preview.open(scope)
        preview.run()
        preview.output.locator("[data-preview-copy]").click()
        playwright.expect(preview.output.locator("[data-preview-copy-status]")).to_contain_text("Copying failed")


@pytest.mark.parametrize("edit", ["question", "families", "budget"])
def test_edits_mark_a_result_stale_and_drop_an_unfinished_one(dashboard: TestClient, edit: str) -> None:
    scope = create_scope(dashboard, "Preview browser stale")["scope_id"]
    remember(dashboard, scope, SHORT)
    expect = playwright.expect

    def change():
        if edit == "question":
            preview.question.press("a")
        elif edit == "families":
            preview.page.locator('[data-preview-field="families"]').last.click()
        else:
            preview.budget.press("ArrowUp")

    with opened(dashboard, HOLD_RESPONSES) as preview:
        preview.open(scope)
        preview.run()
        expect(preview.status).to_have_text("Preparing context…")
        change()
        expect(preview.status).to_contain_text("discarded")
        preview.submit.click()
        # The dropped response arrives while its replacement is still running.
        preview.release(0)
        expect(preview.output).to_be_empty()
        expect(preview.status).to_have_text("Preparing context…")
        preview.release(1)
        expect(preview.output.locator("[data-preview-text]")).to_contain_text("redeploy the previous tag")
        expect(preview.stale).to_be_hidden()
        assert len(preview.posts) == 2

        change()
        expect(preview.stale).to_be_visible()
        assert len(preview.posts) == 2


def test_responses_finishing_out_of_order_keep_the_latest_submission(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Preview browser order")["scope_id"]
    remember(dashboard, scope, SHORT)
    with opened(dashboard, HOLD_RESPONSES) as preview:
        preview.open(scope)
        preview.run(budget=512)
        preview.page.wait_for_function("window.held.length === 1")
        # Submitting again without an edit waits for the running request.
        preview.budget.press("Enter")
        assert len(preview.posts) == 1
        preview.run(budget=4096)
        preview.release(1)
        playwright.expect(preview.output.locator("[data-preview-bytes]")).to_contain_text("of 4,096")
        preview.release(0)
        playwright.expect(preview.output.locator("[data-preview-bytes]")).to_contain_text("of 4,096")
        assert len(preview.posts) == 2


def _switch(page, title, scope):
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill(title)
    page.locator(f'.scope-picker .option[data-value="{scope}"]').click()


def test_changing_scope_clears_the_form_and_ignores_the_late_response(dashboard: TestClient) -> None:
    first = create_scope(dashboard, "Preview scope Alpha")["scope_id"]
    second = create_scope(dashboard, "Preview scope Beta")["scope_id"]
    remember(dashboard, first, SHORT)
    expect = playwright.expect
    with opened(dashboard, HOLD_RESPONSES) as preview:
        preview.open(first)
        preview.choose("memory")
        preview.run(budget=600)
        preview.page.wait_for_function("window.held.length === 1")
        _switch(preview.page, "Preview scope Beta", second)
        preview.page.wait_for_url(f"**scope={second}*")
        expect(preview.question).to_have_value("")
        expect(preview.budget).to_have_value("8000")
        assert preview.page.locator('[data-preview-field="families"]:checked').count() == 4
        preview.release(0)
        expect(preview.output).to_be_empty()
        expect(preview.status).to_be_empty()

        # The replacement page previews its own Scope.
        preview.run()
        preview.release(1)
        expect(preview.output.locator('[data-preview-empty="no_matches"]')).to_be_visible()
        assert [json.loads(request.post_data)["scope_id"] for request in preview.posts] == [first, second]


def test_a_failed_scope_change_leaves_a_usable_form_without_the_old_result(dashboard: TestClient) -> None:
    first = create_scope(dashboard, "Preview scope Gamma")["scope_id"]
    second = create_scope(dashboard, "Preview scope Delta")["scope_id"]
    remember(dashboard, first, SHORT)
    with opened(dashboard) as preview:
        preview.open(first)
        preview.run()
        playwright.expect(preview.output.locator("[data-preview-text]")).to_be_visible()
        preview.page.route(f"**/dashboard/context-preview?*scope={second}*", lambda route: route.abort())
        _switch(preview.page, "Preview scope Delta", second)
        playwright.expect(preview.page.locator("[data-scope-switch-error]")).to_be_visible()
        playwright.expect(preview.output).to_be_empty()
        preview.submit.click()
        playwright.expect(preview.output.locator("[data-preview-text]")).to_be_visible()
        assert [json.loads(request.post_data)["scope_id"] for request in preview.posts] == [first, first]


def test_leaving_the_page_ignores_the_late_response(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Preview browser leave")["scope_id"]
    remember(dashboard, scope, SHORT)
    with opened(dashboard, HOLD_RESPONSES) as preview:
        preview.open(scope)
        preview.run()
        preview.page.wait_for_function("window.held.length === 1")
        preview.page.locator('.navbar a[href*="/dashboard/context-diagnostics"]').click()
        preview.page.wait_for_url("**/dashboard/context-diagnostics**")
        preview.release(0)
        assert preview.page.locator("[data-preview-result]").count() == 0
        preview.page.go_back()
        playwright.expect(preview.question).to_have_value("")
        playwright.expect(preview.output).to_be_empty()
        assert len(preview.posts) == 1


@pytest.mark.parametrize(
    ("response", "kind"),
    [
        ({}, "failed"),
        ({"status": 502, "body": "<h1>proxy page</h1>"}, "failed"),
        ({"status": 200, "body": "<h1>proxy page</h1>"}, "failed"),
        ({"status": 401, "body": "<main id='workspace'>login page</main>"}, "signed_out"),
    ],
)
def test_unreadable_answers_are_reported_as_failures(dashboard: TestClient, response, kind: str) -> None:
    scope = create_scope(dashboard, "Preview browser failures")["scope_id"]
    with opened(dashboard) as preview:
        preview.open(scope)
        preview.answer(**response)
        preview.run()
        playwright.expect(preview.output.locator(f'[data-preview-error="{kind}"]')).to_be_visible()
        assert preview.output.locator("[data-preview-empty]").count() == 0
        assert "page" not in preview.output.inner_text().replace("Preview", "")
        playwright.expect(preview.question).to_have_value(QUESTION)
        assert len(preview.posts) == 1
