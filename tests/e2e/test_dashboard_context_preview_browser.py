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

"""Real live-server Playwright Chromium E2E tests for Dashboard context preview."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_urlsafe
from typing import Any

import httpx
import pytest
import uvicorn
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _launch_chromium(playwright_api: Any, runtime: Any) -> Any:
    channel = os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL")
    try:
        return runtime.chromium.launch(channel=channel)
    except playwright_api.Error as error:
        if "Executable doesn't exist" in str(error) and not channel:
            for fallback in ("chrome", "msedge"):
                try:
                    return runtime.chromium.launch(channel=fallback)
                except playwright_api.Error:
                    continue
        if "Executable doesn't exist" in str(error):
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
        raise


class _BackgroundServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@contextmanager
def _live_dashboard_server(tmp_path: Path) -> Iterator[tuple[str, str]]:
    """Run one real uvicorn server (single lifespan) with enforced Dashboard auth."""
    port = _free_port()
    token = token_urlsafe(24)
    db_path = tmp_path / "preview-e2e.db"
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = _BackgroundServer(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        try:
            health = httpx.get(f"{base_url}/health/live", timeout=1.0)
            if health.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("Live PowerContext server did not become ready in time")

    try:
        yield base_url, token
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _seed_scope_and_memories(base_url: str, token: str) -> tuple[str, str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=base_url, headers=headers, timeout=15.0) as client:
        scope_a = client.post(
            "/v1/scopes",
            json={
                "title": "Release Engineering",
                "summary": "Primary scope for preview E2E",
                "idempotency_key": "preview-e2e-scope-a",
            },
        )
        assert scope_a.status_code == 201, scope_a.text
        scope_a_id = scope_a.json()["scope_id"]

        scope_b = client.post(
            "/v1/scopes",
            json={
                "title": "Billing Archive",
                "summary": "Secondary scope for switch isolation",
                "idempotency_key": "preview-e2e-scope-b",
            },
        )
        assert scope_b.status_code == 201, scope_b.text
        scope_b_id = scope_b.json()["scope_id"]

        short_mem = (
            "Deploy checklist: confirm schema migration (检查迁移 🚀) and literal <script>window.__xss=1</script>."
        )
        long_mem = (
            "Deploy checklist full runbook: "
            + "verify canary latency, database locks, cache warm-up, rollback command, and alert silence window; " * 10
            + "sign off with release lead."
        )
        for text in (short_mem, long_mem):
            saved = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_a_id, "kind": "fact", "text": text},
            )
            assert saved.status_code == 200, saved.text

        saved_b = client.post(
            "/v1/memory/remember",
            json={"scope_id": scope_b_id, "kind": "fact", "text": "Billing invoices settle on the first Monday."},
        )
        assert saved_b.status_code == 200, saved_b.text

    return scope_a_id, scope_b_id, short_mem


def _verify_inline_validation(playwright: Any, page: Any, run_requests: list[dict[str, Any]]) -> None:
    query_box = page.locator("[data-preview-query]")
    budget_box = page.locator("[data-preview-budget]")
    submit_btn = page.locator("[data-preview-submit]")

    query_box.fill("   ")
    submit_btn.click()
    playwright.expect(page.locator('[data-error-for="query"]')).to_be_visible()
    assert len(run_requests) == 0

    query_box.fill("deploy checklist")
    page.locator('[data-preview-family][value="memory"]').uncheck()
    submit_btn.click()
    playwright.expect(page.locator('[data-error-for="families"]')).to_be_visible()
    assert len(run_requests) == 0

    page.locator('[data-preview-family][value="memory"]').check()
    for bad_budget in ("", "abc", "-512", "511", "32769", "1024.5"):
        budget_box.fill(bad_budget)
        submit_btn.click()
        playwright.expect(page.locator('[data-error-for="max_bytes"]')).to_be_visible()
    assert len(run_requests) == 0


def _verify_budget_comparison_and_copy(
    playwright: Any, page: Any, run_requests: list[dict[str, Any]], short_mem: str
) -> None:
    budget_box = page.locator("[data-preview-budget]")
    submit_btn = page.locator("[data-preview-submit]")

    budget_box.fill("4096")
    held_active = True
    held_release = threading.Event()
    held_entered = threading.Event()

    def hold_first_submit(route: Any) -> None:
        nonlocal held_active
        if held_active:
            held_active = False
            held_entered.set()
            held_release.wait(timeout=5.0)
        route.continue_()

    page.route("**/dashboard/context-preview/run", hold_first_submit)
    submit_btn.click()
    assert held_entered.wait(timeout=5.0)
    page.evaluate("""() => {
        document.querySelector('[data-context-preview-form]').dispatchEvent(
            new Event('submit', {bubbles: true, cancelable: true})
        );
    }""")
    assert len(run_requests) == 1
    held_release.set()
    page.unroute("**/dashboard/context-preview/run", hold_first_submit)

    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-status]")).to_have_attribute("data-result-status", "ready")
    rendered_text = page.locator("[data-preview-content]").text_content()
    assert rendered_text is not None
    assert short_mem in rendered_text
    assert "Deploy checklist full runbook:" in rendered_text
    assert page.evaluate("window.__xss") is None

    actual_utf8 = len(rendered_text.encode("utf-8"))
    assert actual_utf8 > len(rendered_text)
    playwright.expect(page.locator("[data-preview-bytes]")).to_have_attribute("data-actual-bytes", str(actual_utf8))
    playwright.expect(page.locator("[data-preview-bytes]")).to_have_attribute("data-budget-bytes", "4096")

    first_body = json.loads(run_requests[0]["body"])
    assert first_body["families"] == ["memory"]
    playwright.expect(
        page.locator('[data-preview-selected-body] tr[data-selected-kind="atomic-memory"]')
    ).to_have_count(2)
    playwright.expect(page.locator('[data-selected-revision="1"]').first).to_be_visible()

    page.locator("[data-preview-copy]").click()
    assert page.evaluate("window.__copiedText") == rendered_text
    assert page.evaluate("window.__copiedText").encode("utf-8") == rendered_text.encode("utf-8")

    # Editing budget marks existing result stale without issuing a request.
    budget_box.fill("512")
    playwright.expect(page.locator("[data-preview-stale]")).to_be_visible()
    assert len(run_requests) == 1

    submit_btn.click()
    playwright.expect(page.locator("[data-preview-stale]")).to_be_hidden()
    assert len(run_requests) == 2
    playwright.expect(page.locator("[data-preview-bytes]")).to_have_attribute("data-budget-bytes", "512")
    small_status = page.locator("[data-preview-status]").get_attribute("data-result-status")
    assert small_status in {"empty", "ready"}
    if small_status == "empty":
        playwright.expect(page.locator("[data-preview-empty-explanation]")).to_be_visible()
        playwright.expect(page.locator("[data-preview-empty-explanation]")).to_have_attribute(
            "data-empty-kind", "budget_omitted"
        )
        assert "no_fitting_truncation" in (page.locator("[data-preview-empty-explanation]").text_content() or "")
        playwright.expect(
            page.locator('[data-preview-omitted-body] tr[data-omission-reason="no_fitting_truncation"]')
        ).to_have_count(1)


def _read_meta_ids(page: Any) -> list[str]:
    codes = page.locator("[data-preview-meta] code")
    return [codes.nth(i).text_content() or "" for i in range(codes.count())]


def _assert_result_scrubbed(playwright: Any, page: Any, prior_ids: list[str]) -> None:
    playwright.expect(page.locator("[data-preview-result]")).to_be_hidden()
    playwright.expect(page.locator("[data-preview-meta]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-meta] code")).to_have_count(0)
    playwright.expect(page.locator("[data-preview-status]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-bytes]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-receipt-status]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-selected-count]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-text-bytes]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-empty-explanation]")).to_be_hidden()
    playwright.expect(page.locator("[data-preview-empty-explanation]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-text-card]")).to_be_hidden()
    playwright.expect(page.locator("[data-preview-receipt-notice]")).to_be_hidden()
    playwright.expect(page.locator("[data-preview-receipt-notice]")).to_have_text("")
    playwright.expect(page.locator("[data-preview-receipt-details]")).to_be_hidden()
    attrs = page.evaluate("""() => ({
        status: document.querySelector('[data-preview-status]')?.hasAttribute('data-result-status'),
        actual: document.querySelector('[data-preview-bytes]')?.hasAttribute('data-actual-bytes'),
        budget: document.querySelector('[data-preview-bytes]')?.hasAttribute('data-budget-bytes'),
        receipt: document.querySelector('[data-preview-receipt-status]')?.hasAttribute('data-receipt-status'),
        emptyKind: document.querySelector('[data-preview-empty-explanation]')?.hasAttribute('data-empty-kind'),
    })""")
    assert attrs == {"status": False, "actual": False, "budget": False, "receipt": False, "emptyKind": False}
    html = page.content()
    for prior_id in prior_ids:
        assert prior_id and prior_id not in html


def _verify_no_receipt_and_service_failure(playwright: Any, page: Any, scope_a: str) -> None:
    budget_box = page.locator("[data-preview-budget]")
    submit_btn = page.locator("[data-preview-submit]")
    no_receipt_text = "No-receipt verbatim 上下文 🚀\nLine 2  "

    def strip_receipt(route: Any) -> None:
        route.fulfill(
            status=200,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
            body=json.dumps({
                "scope_id": scope_a,
                "status": "ready",
                "content": no_receipt_text,
                "actual_utf8_bytes": len(no_receipt_text.encode("utf-8")),
                "reported_content_bytes": len(no_receipt_text.encode("utf-8")),
                "requested_max_bytes": 4096,
                "requested_sections": [{"family": "memory", "limit": 3}],
                "receipt_status": "unavailable",
                "receipt": None,
                "empty_explanation": None,
                "request_id": "req-no-receipt-e2e",
            }),
        )

    page.route("**/dashboard/context-preview/run", strip_receipt)
    budget_box.fill("4096")
    submit_btn.click()
    page.unroute("**/dashboard/context-preview/run", strip_receipt)

    playwright.expect(page.locator("[data-preview-content]")).to_have_text(no_receipt_text)
    playwright.expect(page.locator("[data-preview-receipt-notice]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-receipt-details]")).to_be_hidden()
    playwright.expect(page.locator("[data-preview-selected-body] tr")).to_have_count(0)
    playwright.expect(page.locator("[data-preview-omitted-body] tr")).to_have_count(0)
    page.locator("[data-preview-copy]").click()
    assert page.evaluate("window.__copiedText") == no_receipt_text

    # Empty result with invalid receipt must not show contradictory "no receipt was included" copy.
    def invalid_receipt_empty(route: Any) -> None:
        route.fulfill(
            status=200,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
            body=json.dumps({
                "scope_id": scope_a,
                "status": "empty",
                "content": None,
                "actual_utf8_bytes": 0,
                "reported_content_bytes": 0,
                "requested_max_bytes": 4096,
                "requested_sections": [{"family": "memory", "limit": 3}],
                "receipt_status": "invalid",
                "receipt": None,
                "empty_explanation": {"kind": "unknown", "reasons": []},
                "request_id": "req-invalid-receipt-e2e",
            }),
        )

    page.route("**/dashboard/context-preview/run", invalid_receipt_empty)
    submit_btn.click()
    page.unroute("**/dashboard/context-preview/run", invalid_receipt_empty)
    playwright.expect(page.locator("[data-preview-receipt-notice]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-empty-explanation]")).to_be_visible()
    empty_text = page.locator("[data-preview-empty-explanation]").text_content() or ""
    assert "no receipt was included" not in empty_text.lower()

    # Upstream HTTP 422 without error.fields must clear prior results and render a visible error banner.
    classified = page.evaluate("""() => {
        const S = window.PowerContextPreviewState;
        return {
            noFields: S.classifyHttpOutcome({status: 422, body: {error: {code: 'invalid_request', request_id: 'r1'}}, networkError: false, aborted: false}).kind,
            nullFields: S.classifyHttpOutcome({status: 422, body: {error: {code: 'invalid_request', fields: null}}, networkError: false, aborted: false}).kind,
            emptyFields: S.classifyHttpOutcome({status: 422, body: {error: {code: 'invalid_request', fields: {}}}, networkError: false, aborted: false}).kind,
            withFields: S.classifyHttpOutcome({status: 422, body: {error: {code: 'invalid_request', fields: {query: 'query_required'}}}, networkError: false, aborted: false}).kind,
        };
    }""")
    assert classified == {
        "noFields": "invalid_request",
        "nullFields": "invalid_request",
        "emptyFields": "invalid_request",
        "withFields": "validation",
    }

    def fail_422_no_fields(route: Any) -> None:
        route.fulfill(
            status=422,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
            body=json.dumps({"error": {"code": "invalid_request", "request_id": "req-422-e2e"}}),
        )

    page.route("**/dashboard/context-preview/run", fail_422_no_fields)
    submit_btn.click()
    page.unroute("**/dashboard/context-preview/run", fail_422_no_fields)
    playwright.expect(page.locator("[data-preview-error]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-kind", "invalid_request")
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-status", "422")
    assert "req-422-e2e" in (page.locator("[data-preview-error]").text_content() or "")
    _assert_result_scrubbed(playwright, page, ["req-invalid-receipt-e2e"])

    def fail_503(route: Any) -> None:
        route.fulfill(
            status=503,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
            body=json.dumps({"error": {"code": "service_unavailable", "request_id": "req-503-e2e"}}),
        )

    page.route("**/dashboard/context-preview/run", fail_503)
    submit_btn.click()
    page.unroute("**/dashboard/context-preview/run", fail_503)
    playwright.expect(page.locator("[data-preview-error]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-kind", "service_failure")
    playwright.expect(page.locator("[data-preview-result]")).to_be_hidden()


def _make_held_late_handler(scope_id: str, marker: str, entered: threading.Event, release: threading.Event) -> Any:
    def handler(route: Any) -> None:
        entered.set()
        release.wait(timeout=5.0)
        with suppress(Exception):
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
                body=json.dumps({
                    "scope_id": scope_id,
                    "status": "ready",
                    "content": marker,
                    "actual_utf8_bytes": len(marker.encode("utf-8")),
                    "reported_content_bytes": len(marker.encode("utf-8")),
                    "requested_max_bytes": 4096,
                    "requested_sections": [{"family": "memory", "limit": 3}],
                    "receipt_status": "unavailable",
                    "receipt": None,
                    "empty_explanation": None,
                    "request_id": "req-late",
                }),
            )

    return handler


def _verify_scope_switch_history_and_access_loss(
    playwright: Any, context: Any, page: Any, scope_a: str, scope_b: str, short_mem: str, base_url: str, token: str
) -> None:
    # Populate a real result on Scope A first so we can verify Scope switch scrubs its Receipt ID & Request ID.
    page.locator("[data-preview-query]").fill("deploy checklist")
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    scope_a_ids = _read_meta_ids(page)
    assert len(scope_a_ids) >= 2

    late_release = threading.Event()
    late_entered = threading.Event()
    hold_a = _make_held_late_handler(scope_a, "LATE RESPONSE FROM SCOPE A MUST NOT APPEAR", late_entered, late_release)

    page.route("**/dashboard/context-preview/run", hold_a)
    page.locator("[data-preview-submit]").click()
    assert late_entered.wait(timeout=5.0)

    # Switch Scope via the real sidebar Scope selector while Scope A request is still held.
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .ts-dropdown .option", has_text="Billing Archive").click()
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_b!r}")
    late_release.set()
    page.wait_for_timeout(150)
    page.unroute("**/dashboard/context-preview/run", hold_a)

    playwright.expect(page.locator("[data-preview-query]")).to_have_value("")
    playwright.expect(page.locator("[data-preview-budget]")).to_have_value("4096")
    _assert_result_scrubbed(playwright, page, scope_a_ids)
    assert "LATE RESPONSE FROM SCOPE A" not in page.content()

    # Superseded historyCacheMiss XHR race: Scope A -> Scope B -> Back (held) -> Forward -> release.
    held_history_routes: list[Any] = []
    aborted_history_urls: list[str] = []

    def on_request_failed(req: Any) -> None:
        if req.headers.get("hx-history-restore-request") == "true" and f"scope={scope_a}" in req.url:
            aborted_history_urls.append(req.url)

    def hold_scope_a_history(route: Any) -> None:
        req = route.request
        if req.headers.get("hx-history-restore-request") == "true" and f"scope={scope_a}" in req.url:
            held_history_routes.append(route)
            return
        route.continue_()

    page.on("requestfailed", on_request_failed)
    page.route("**/dashboard/context-preview*", hold_scope_a_history)
    try:
        page.go_back()
        deadline = time.monotonic() + 5.0
        while not held_history_routes and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert len(held_history_routes) == 1

        page.go_forward()
        page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_b!r}")
        for held_route in held_history_routes:
            with suppress(Exception):
                held_route.continue_()
        page.wait_for_timeout(200)
        assert page.evaluate("document.querySelector('[data-context-preview]')?.dataset.scope") == scope_b
        assert "Release Engineering" not in (page.locator(".context-preview-view").text_content() or "")
        assert aborted_history_urls
    finally:
        page.unroute("**/dashboard/context-preview*", hold_scope_a_history)
        page.remove_listener("requestfailed", on_request_failed)

    # Run a preview on Scope B, then hold a second request and trigger Back/Forward.
    page.locator("[data-preview-query]").fill("billing invoices")
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    assert "Billing invoices settle" in (page.locator("[data-preview-content]").text_content() or "")
    scope_b_ids = _read_meta_ids(page)
    assert len(scope_b_ids) >= 2

    back_release = threading.Event()
    back_entered = threading.Event()
    hold_b = _make_held_late_handler(scope_b, "LATE RESPONSE FROM SCOPE B MUST NOT APPEAR", back_entered, back_release)
    page.route("**/dashboard/context-preview/run", hold_b)
    page.locator("[data-preview-submit]").click()
    assert back_entered.wait(timeout=5.0)

    page.go_back()
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_a!r}")
    back_release.set()
    page.wait_for_timeout(150)
    page.unroute("**/dashboard/context-preview/run", hold_b)

    playwright.expect(page.locator("[data-preview-query]")).to_have_value("")
    _assert_result_scrubbed(playwright, page, scope_b_ids)
    assert "Billing invoices settle" not in page.content()
    assert "LATE RESPONSE FROM SCOPE B" not in page.content()

    page.go_forward()
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_b!r}")
    playwright.expect(page.locator("[data-preview-query]")).to_have_value("")
    playwright.expect(page.locator("[data-preview-result]")).to_be_hidden()
    page.go_back()
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_a!r}")

    # Access loss (401 on submit) clears protected preview text & Receipt/Request IDs and offers sign-in recovery.
    page.locator("[data-preview-query]").fill("deploy checklist")
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    assert short_mem in (page.locator("[data-preview-content]").text_content() or "")
    pre_401_ids = _read_meta_ids(page)
    assert len(pre_401_ids) >= 2

    context.clear_cookies()
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-error]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-kind", "denied")
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-status", "401")
    _assert_result_scrubbed(playwright, page, pre_401_ids)
    assert short_mem not in page.content()

    # Access loss (401 on Back-navigation history restore): clearing cookies on Scope B and pressing Back to Scope A
    # must leave zero stale Scope B UI, content, or IDs.
    page.goto(f"{base_url}/dashboard/context-preview?scope={scope_a}&lang=en")
    page.locator('input[name="token"]').fill(token)
    page.locator('button[type="submit"]').click()
    page.wait_for_url("**/dashboard/**")
    resp_reauth = page.goto(f"{base_url}/dashboard/context-preview?scope={scope_a}&lang=en")
    assert resp_reauth is not None and resp_reauth.status == 200
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_a!r}")

    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .ts-dropdown .option", has_text="Billing Archive").click()
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_b!r}")

    page.locator("[data-preview-query]").fill("billing invoices")
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    back_401_ids = _read_meta_ids(page)
    assert len(back_401_ids) >= 2

    context.clear_cookies()
    page.go_back()
    playwright.expect(page.locator('input[name="token"]')).to_be_visible()
    playwright.expect(page.locator("[data-context-preview]")).to_have_count(0)
    login_html = page.content()
    assert scope_b not in login_html
    assert "Billing Archive" not in login_html
    assert "Billing invoices settle" not in login_html
    for prior_id in back_401_ids:
        assert prior_id not in login_html


def _sign_in_to_preview(page: Any, base_url: str, scope_id: str, token: str) -> None:
    page.goto(f"{base_url}/dashboard/context-preview?scope={scope_id}&lang=en")
    page.locator('input[name="token"]').fill(token)
    page.locator('button[type="submit"]').click()
    page.wait_for_url("**/dashboard/**")
    resp = page.goto(f"{base_url}/dashboard/context-preview?scope={scope_id}&lang=en")
    assert resp is not None and resp.status == 200
    page.wait_for_function(f"document.querySelector('[data-context-preview]')?.dataset.scope === {scope_id!r}")


def _verify_scope_discovery_session_expiry(
    playwright: Any,
    context: Any,
    page: Any,
    run_requests: list[dict[str, Any]],
    scope_a: str,
    short_mem: str,
    base_url: str,
    token: str,
) -> None:
    _sign_in_to_preview(page, base_url, scope_a, token)

    page.locator("[data-preview-query]").fill("deploy checklist")
    page.locator("[data-preview-submit]").click()
    playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
    assert short_mem in (page.locator("[data-preview-content]").text_content() or "")
    prior_ids = _read_meta_ids(page)
    assert len(prior_ids) >= 2

    # Transient 503 on /dashboard/scope-options must leave the rendered preview intact.
    def fail_scope_options_503(route: Any) -> None:
        route.fulfill(
            status=503,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
            body=json.dumps({"error": {"code": "service_unavailable"}}),
        )

    page.route("**/dashboard/scope-options*", fail_scope_options_503)
    try:
        page.locator(".scope-picker .ts-control").click()
        search = page.locator(".scope-picker .dropdown-input")
        with page.expect_response(
            lambda resp: "/dashboard/scope-options" in resp.url and "TransientOutageCheck" in resp.url
        ) as resp_503_info:
            search.fill("TransientOutageCheck")
        assert resp_503_info.value.status == 503
        playwright.expect(page.locator("[data-scope-error]")).to_be_visible()
        playwright.expect(page.locator("[data-preview-result]")).to_be_visible()
        playwright.expect(page.locator("[data-preview-error]")).to_be_hidden()
        assert short_mem in (page.locator("[data-preview-content]").text_content() or "")
        assert _read_meta_ids(page) == prior_ids
        search.press("Escape")
    finally:
        page.unroute("**/dashboard/scope-options*", fail_scope_options_503)

    # Real 401 on /dashboard/scope-options must immediately scrub preview text, Receipt ID,
    # and Request ID from page.content() BEFORE any further submit or navigation.
    runs_before = len(run_requests)
    context.clear_cookies()
    page.locator(".scope-picker .ts-control").click()
    search = page.locator(".scope-picker .dropdown-input")
    with page.expect_response(
        lambda resp: "/dashboard/scope-options" in resp.url and "SessionExpiredCheck" in resp.url
    ) as resp_401_info:
        search.fill("SessionExpiredCheck")
    assert resp_401_info.value.status == 401
    assert len(run_requests) == runs_before
    playwright.expect(page.locator("[data-preview-error]")).to_be_visible()
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-kind", "denied")
    playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-status", "401")
    _assert_result_scrubbed(playwright, page, prior_ids)
    assert short_mem not in page.content()

    # An in-flight preview fetch must also be aborted immediately when /dashboard/scope-options returns 401.
    _sign_in_to_preview(page, base_url, scope_a, token)
    page.locator("[data-preview-query]").fill("deploy checklist")

    held_run_routes: list[Any] = []
    aborted_run_urls: list[str] = []

    def on_run_failed(req: Any) -> None:
        if req.url.endswith("/dashboard/context-preview/run"):
            aborted_run_urls.append(req.url)

    def hold_run(route: Any) -> None:
        held_run_routes.append(route)

    page.on("requestfailed", on_run_failed)
    page.route("**/dashboard/context-preview/run", hold_run)
    try:
        page.locator("[data-preview-submit]").click()
        deadline = time.monotonic() + 5.0
        while not held_run_routes and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert len(held_run_routes) == 1
        playwright.expect(page.locator("[data-preview-submit]")).to_be_disabled()

        context.clear_cookies()
        page.locator(".scope-picker .ts-control").click()
        search = page.locator(".scope-picker .dropdown-input")
        with page.expect_response(
            lambda resp: "/dashboard/scope-options" in resp.url and "InFlightAbortCheck" in resp.url
        ) as resp_abort_401:
            search.fill("InFlightAbortCheck")
        assert resp_abort_401.value.status == 401

        playwright.expect(page.locator("[data-preview-submit]")).to_be_enabled()
        playwright.expect(page.locator("[data-preview-error]")).to_be_visible()
        playwright.expect(page.locator("[data-preview-error]")).to_have_attribute("data-error-status", "401")
        for held_route in held_run_routes:
            with suppress(Exception):
                held_route.fulfill(
                    status=200,
                    headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
                    body=json.dumps({
                        "scope_id": scope_a,
                        "status": "ready",
                        "content": "LATE RESPONSE AFTER SCOPE 401 MUST NOT APPEAR",
                        "actual_utf8_bytes": 46,
                        "reported_content_bytes": 46,
                        "requested_max_bytes": 4096,
                        "requested_sections": [{"family": "memory", "limit": 3}],
                        "receipt_status": "unavailable",
                        "receipt": None,
                        "empty_explanation": None,
                        "request_id": "req-late-after-scope-401",
                    }),
                )
        page.wait_for_timeout(150)
        assert aborted_run_urls
        playwright.expect(page.locator("[data-preview-result]")).to_be_hidden()
        assert "LATE RESPONSE AFTER SCOPE 401 MUST NOT APPEAR" not in page.content()
        assert "req-late-after-scope-401" not in page.content()
    finally:
        page.unroute("**/dashboard/context-preview/run", hold_run)
        page.remove_listener("requestfailed", on_run_failed)


def test_context_preview_end_to_end_in_real_chromium(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")

    with _live_dashboard_server(tmp_path) as (base_url, token):
        scope_a, scope_b, short_mem = _seed_scope_and_memories(base_url, token)

        with playwright.sync_playwright() as runtime:
            browser = _launch_chromium(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1366, "height": 900})
                page = context.new_page()
                page_errors: list[Any] = []
                page.on("pageerror", lambda err: page_errors.append(err))

                run_requests: list[dict[str, Any]] = []
                page.on(
                    "request",
                    lambda req: (
                        run_requests.append({"url": req.url, "method": req.method, "body": req.post_data})
                        if req.url.endswith("/dashboard/context-preview/run")
                        else None
                    ),
                )

                unauth_resp = page.goto(f"{base_url}/dashboard/context-preview?scope={scope_a}&lang=en")
                assert unauth_resp is not None and unauth_resp.status == 401
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/**")

                resp = page.goto(f"{base_url}/dashboard/context-preview?scope={scope_a}&lang=en")
                assert resp is not None and resp.status == 200
                assert token not in page.content()
                assert len(run_requests) == 0

                page.evaluate("""() => {
                    window.__copiedText = null;
                    Object.defineProperty(navigator, 'clipboard', {
                        configurable: true,
                        value: {
                            writeText: async text => { window.__copiedText = text; },
                        },
                    });
                }""")

                _verify_inline_validation(playwright, page, run_requests)
                _verify_budget_comparison_and_copy(playwright, page, run_requests, short_mem)
                _verify_no_receipt_and_service_failure(playwright, page, scope_a)
                _verify_scope_switch_history_and_access_loss(
                    playwright, context, page, scope_a, scope_b, short_mem, base_url, token
                )
                _verify_scope_discovery_session_expiry(
                    playwright, context, page, run_requests, scope_a, short_mem, base_url, token
                )
                assert page_errors == []
            finally:
                browser.close()
