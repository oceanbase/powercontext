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

"""Browser behavior tests for Atomic Memory fixed-batch processing tracking."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.sources.journal import SourceCursor
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser


def _rewrite_snapshot(
    body: str,
    *,
    cursor: int | None,
    head: int | None,
    availability: str = "available",
    executor_text: str | None = None,
) -> str:
    """Adjust rendered snapshot progress attributes and text for controlled browser scenarios."""
    updated = re.sub(r' data-progress-availability="[^"]*"', "", body)
    updated = re.sub(r' data-source-cursor="[^"]*"', "", updated)
    updated = re.sub(r' data-source-head="[^"]*"', "", updated)
    if cursor is not None and head is not None:
        attrs = f' data-progress-availability="{availability}" data-source-cursor="{cursor}" data-source-head="{head}"'
        updated = updated.replace("data-processing-snapshot", f"data-processing-snapshot{attrs}", 1)
        updated = re.sub(
            r"Consumed through \d+; input head is \d+\.",
            f"Consumed through {cursor}; input head is {head}.",
            updated,
        )
        updated = re.sub(
            r"已消费至 \d+\uff1b输入头部为 \d+。",
            f"已消费至 {cursor}\uff1b输入头部为 {head}。",
            updated,
        )
    if executor_text is not None:
        updated = re.sub(
            r"(data-processing-executor>)[^<]*(</span>)",
            rf"\1{executor_text}\2",
            updated,
        )
    return updated


def _wait_settled(page: Any) -> None:
    page.wait_for_function(
        """() => {
            const root = document.querySelector('[data-artifact-processing]');
            return Boolean(root && !root.hasAttribute('aria-busy'));
        }"""
    )


def _refresh(page: Any) -> None:
    page.locator("[data-processing-refresh]").click()
    _wait_settled(page)


def test_fixed_batch_tracking_progression_reset_failure_recovery_and_cancel(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Batch tracking demo")["scope_id"]
    responses: list[dict[str, Any]] = [
        {"cursor": 40, "head": 60},
        {"cursor": 50, "head": 70},
        {"cursor": 50, "head": 70},  # Brief pause — must not claim a block.
        {"cursor": 60, "head": 70},
        {"status": 503},
        {"cursor": 65, "head": 80},
        {"cursor": 72, "head": 80},
    ]
    index = 0

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)

            def handle_status(route: Any) -> None:
                nonlocal index
                spec = responses[min(index, len(responses) - 1)]
                index += 1
                if "status" in spec:
                    route.fulfill(status=spec["status"], body="")
                    return
                raw = dashboard.get(route.request.url)
                body = _rewrite_snapshot(
                    raw.text,
                    cursor=spec["cursor"],
                    head=spec["head"],
                    executor_text="Waiting for retry backoff when observed.",
                )
                route.fulfill(
                    status=raw.status_code,
                    headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
                    body=body,
                )

            page.route("http://testserver/dashboard/artifact-processing-status?*", handle_status)
            page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
            _wait_settled(page)

            # Ordinary panel before tracking.
            playwright.expect(page.locator("[data-batch-tracker]")).to_be_hidden()
            playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
            playwright.expect(page.locator("[data-processing-result]")).to_contain_text(
                "Waiting for retry backoff when observed."
            )

            # 1. Start tracking at 40/60 -> shows cursor 40, target 60, latest head 60 separately.
            page.locator("[data-batch-start]").click()
            tracker = page.locator("[data-batch-tracker]")
            playwright.expect(tracker).to_be_visible()
            playwright.expect(page.locator("[data-batch-start]")).to_be_hidden()
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("40")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("60")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")
            playwright.expect(tracker).to_contain_text("not the number of memories created")

            # 2. Refresh at 50/70 -> target stays at 60, newer inputs noted, existing retry-wait preserved.
            _refresh(page)
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("50")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("70")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("Newer inputs have arrived")
            playwright.expect(page.locator("[data-processing-result]")).to_contain_text(
                "Waiting for retry backoff when observed."
            )

            # 3. Brief pause (50/70 again) -> still in-progress, never claims a block.
            _refresh(page)
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")
            playwright.expect(tracker.locator("[data-batch-status]")).not_to_contain_text("blocked")

            # 4. Refresh at 60/70 -> original batch complete AND newer inputs arrived.
            _refresh(page)
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("70")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("Original batch complete")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("Newer inputs have arrived")

            # 5. Reset target to most recent valid head (70).
            tracker.locator("[data-batch-reset]").click()
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("70")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("70")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")

            # 6. Failed refresh (503) -> retains 60/70/70 marked as Last known result, no completion notice.
            _refresh(page)
            playwright.expect(tracker).to_have_attribute("data-batch-state", "retained")
            playwright.expect(tracker.locator("[data-batch-retained-badge]")).to_be_visible()
            playwright.expect(tracker.locator("[data-batch-retained-badge]")).to_have_text("Last known result")
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("70")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("70")
            playwright.expect(tracker.locator("[data-batch-status]")).not_to_contain_text("Original batch complete")
            playwright.expect(page.locator("[data-processing-feedback]")).to_contain_text("previous observation")

            # 7. Recovery at 65/80 -> clears retained badge; target remains fixed at 70 despite head moving to 80.
            _refresh(page)
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")
            playwright.expect(tracker.locator("[data-batch-retained-badge]")).to_be_hidden()
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("65")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("70")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("80")

            # 8. Pass target at 72/80 -> original batch (70) complete + newer inputs (80).
            _refresh(page)
            playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("72")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("70")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("80")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("Original batch complete")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("Newer inputs have arrived")

            # 9. Cancel restores ordinary panel without persistent storage.
            tracker.locator("[data-batch-cancel]").click()
            playwright.expect(tracker).to_be_hidden()
            playwright.expect(page.locator("[data-batch-start]")).to_be_visible()
            playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
            assert page.evaluate("() => localStorage.length + sessionStorage.length") == 0
            assert errors == []
        finally:
            browser.close()


def test_missing_inconsistent_already_caught_up_and_access_loss(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Edge states")["scope_id"]
    responses: list[dict[str, Any]] = [
        {"cursor": 25, "head": 25},  # Already caught up on initial load
        {"cursor": 40, "head": 60},  # Valid pending
        {"cursor": None, "head": None},  # Missing progress
        {"cursor": 75, "head": 70, "availability": "unavailable"},  # Inconsistent (unavailable, cursor > head)
        {"cursor": 75, "head": 70, "availability": "available"},  # Inconsistent even when marked available
        {"status": 403},  # Access lost
        {"cursor": 60, "head": 60},  # Access restored later
    ]
    index = 0

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)

            def handle_status(route: Any) -> None:
                nonlocal index
                spec = responses[min(index, len(responses) - 1)]
                index += 1
                if "status" in spec:
                    route.fulfill(status=spec["status"], body="")
                    return
                raw = dashboard.get(route.request.url)
                body = _rewrite_snapshot(
                    raw.text,
                    cursor=spec["cursor"],
                    head=spec["head"],
                    availability=spec.get("availability", "available"),
                )
                route.fulfill(
                    status=raw.status_code,
                    headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
                    body=body,
                )

            page.route("http://testserver/dashboard/artifact-processing-status?*", handle_status)
            page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
            _wait_settled(page)

            # Starting tracking when already caught up shows completion immediately.
            page.locator("[data-batch-start]").click()
            tracker = page.locator("[data-batch-tracker]")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("25")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("25")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("25")
            tracker.locator("[data-batch-cancel]").click()

            # Load 40/60 and start tracking target 60.
            _refresh(page)
            page.locator("[data-batch-start]").click()
            playwright.expect(tracker).to_have_attribute("data-batch-state", "in-progress")

            # Missing progress keeps last known result (40/60/60) and cannot trigger completion.
            _refresh(page)
            playwright.expect(tracker).to_have_attribute("data-batch-state", "retained")
            playwright.expect(tracker.locator("[data-batch-retained-badge]")).to_be_visible()
            playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("40")
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("60")
            playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("omitted progress")

            # Inconsistent positions (75 > 70, even though 75 >= 60!) cannot trigger completion.
            for _ in range(2):
                _refresh(page)
                playwright.expect(tracker).to_have_attribute("data-batch-state", "retained")
                playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("40")
                playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
                playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("60")
                playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text("inconsistent positions")
            # Reset after inconsistent snapshot must use most recent valid head (60), not invalid 70.
            tracker.locator("[data-batch-reset]").click()
            playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tracker).to_have_attribute("data-batch-state", "retained")

            # Access loss (403) clears previous progress and target completely.
            _refresh(page)
            playwright.expect(tracker).to_be_hidden()
            playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(0)
            playwright.expect(page.locator("[data-batch-start]")).to_be_disabled()
            playwright.expect(page.locator("[data-processing-feedback]")).to_contain_text("cannot read")

            # Access restored later returns to ordinary panel (does not revive old target).
            _refresh(page)
            playwright.expect(tracker).to_be_hidden()
            playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
            assert errors == []
        finally:
            browser.close()


async def _launch_playwright_browser_async(playwright_api: Any, runtime: Any) -> Any:
    channel = os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL")
    try:
        return await runtime.chromium.launch(channel=channel)
    except playwright_api.Error as error:
        if "Executable doesn't exist" in str(error) and not channel:
            for fallback in ("chrome", "msedge"):
                try:
                    return await runtime.chromium.launch(channel=fallback)
                except playwright_api.Error:
                    continue
        if "Executable doesn't exist" in str(error):
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
        raise


async def _wait_settled_async(page: Any) -> None:
    await page.wait_for_function(
        """() => {
            const root = document.querySelector('[data-artifact-processing]');
            return Boolean(root && !root.hasAttribute('aria-busy'));
        }"""
    )


async def _route_dashboard_async(page: Any, dashboard: TestClient) -> None:
    async def serve(route: Any) -> None:
        request = route.request
        req_headers = {
            key: value for key, value in request.headers.items() if key.lower() not in {"host", "content-length"}
        }
        response = dashboard.request(
            request.method,
            request.url,
            content=request.post_data_buffer,
            headers=req_headers,
        )
        headers = {
            key: value
            for key, value in response.headers.items()
            if key.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
        }
        await route.fulfill(status=response.status_code, headers=headers, body=response.content)

    await page.route("http://testserver/**", serve)


def test_same_scope_memory_selection_retains_target_while_navigation_and_late_responses_isolate(
    dashboard: TestClient,
) -> None:
    playwright = pytest.importorskip("playwright.async_api")
    scope_a = create_scope(dashboard, "Scope Alpha")["scope_id"]
    scope_b = create_scope(dashboard, "Scope Beta")["scope_id"]
    for text in ("First saved memory", "Second saved memory"):
        saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope_a, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text

    readings: dict[str, tuple[int, int]] = {scope_a: (40, 60), scope_b: (10, 20)}

    async def scenario() -> None:
        hold_scope_a = asyncio.Event()
        release_scope_a = asyncio.Event()
        delay_next_scope_a = False

        async def handle_status(route: Any) -> None:
            nonlocal delay_next_scope_a
            url = route.request.url
            raw = dashboard.get(url)
            if f"scope={scope_a}" in url:
                if delay_next_scope_a:
                    delay_next_scope_a = False
                    hold_scope_a.set()
                    await asyncio.wait_for(release_scope_a.wait(), timeout=5)
                cursor, head = readings[scope_a]
            elif f"scope={scope_b}" in url:
                cursor, head = readings[scope_b]
            else:
                await route.fulfill(
                    status=raw.status_code,
                    headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
                    body=raw.text,
                )
                return
            body = _rewrite_snapshot(raw.text, cursor=cursor, head=head)
            with contextlib.suppress(playwright.Error):
                await route.fulfill(
                    status=raw.status_code,
                    headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
                    body=body,
                )

        async with playwright.async_playwright() as runtime:
            browser = await _launch_playwright_browser_async(playwright, runtime)
            try:
                page = await browser.new_page(viewport={"width": 1440, "height": 1000})
                errors: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))
                await _route_dashboard_async(page, dashboard)
                await page.route("http://testserver/dashboard/artifact-processing-status?*", handle_status)

                await page.goto(f"http://testserver/dashboard/notes?scope={scope_a}&lang=en")
                await _wait_settled_async(page)

                # Pin target 60 on Scope A, advance head to 70, and select another saved memory.
                await page.locator("[data-batch-start]").click()
                tracker = page.locator("[data-batch-tracker]")
                await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")

                readings[scope_a] = (50, 70)
                await page.locator(".note-selector").nth(1).click()
                await page.wait_for_function(
                    "() => document.querySelector('#note-reading')?.innerText.includes('First saved memory') || "
                    "document.querySelector('#note-reading')?.innerText.includes('Second saved memory')"
                )
                await _wait_settled_async(page)
                # Same-Scope memory selection MUST retain pinned target 60 and show updated 50 / 60 / 70.
                await playwright.expect(tracker).to_be_visible()
                await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("50")
                await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("60")
                await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("70")

                # Late response after Cancel cannot restart canceled tracking.
                readings[scope_a] = (60, 70)
                delay_next_scope_a = True
                hold_scope_a.clear()
                release_scope_a.clear()
                await page.locator("[data-processing-refresh]").click()
                await asyncio.wait_for(hold_scope_a.wait(), timeout=5)
                await tracker.locator("[data-batch-cancel]").click()
                await playwright.expect(tracker).to_be_hidden()
                release_scope_a.set()
                await _wait_settled_async(page)
                await playwright.expect(tracker).to_be_hidden()
                await playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()

                # Start tracking again (pins 70), start a delayed refresh, then switch Scope to Scope B.
                await page.locator("[data-batch-start]").click()
                await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("70")
                delay_next_scope_a = True
                hold_scope_a.clear()
                release_scope_a.clear()
                await page.locator("[data-processing-refresh]").click()
                await asyncio.wait_for(hold_scope_a.wait(), timeout=5)
                await page.evaluate(
                    """value => {
                        const picker = document.querySelector('#scope').tomselect;
                        picker.addOption({scope_id: value, display_title: value});
                        picker.setValue(value);
                    }""",
                    scope_b,
                )
                await page.wait_for_url(f"**scope={scope_b}**")
                await _wait_settled_async(page)
                release_scope_a.set()
                await page.wait_for_timeout(200)
                # Scope B must have ordinary panel (target cleared) and Scope B's own snapshot (10/20).
                await playwright.expect(tracker).to_be_hidden()
                await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_attribute(
                    "data-scope", scope_b
                )
                await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_attribute(
                    "data-source-head", "20"
                )

                # Leaving the Atomic Memory page (to Topics) and returning clears any target.
                await page.locator("[data-batch-start]").click()
                await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("20")
                await page.locator('.nav-link[href*="/dashboard/topics"]').first.click()
                await page.wait_for_url("**/dashboard/topics**")
                await _wait_settled_async(page)
                await page.locator('.nav-link[href*="/dashboard/notes"]').first.click()
                await page.wait_for_url("**/dashboard/notes**")
                await _wait_settled_async(page)
                await playwright.expect(tracker).to_be_hidden()
                await playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
                assert errors == []
            finally:
                await browser.close()

    asyncio.run(scenario())


def test_independent_browser_tabs_and_bilingual_mobile_layout(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Multi-tab & i18n")["scope_id"]

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            tab_one = context.new_page()
            tab_two = context.new_page()
            errors: list[Any] = []
            tab_one.on("pageerror", lambda error: errors.append(error))
            tab_two.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(tab_one, dashboard)
            _route_dashboard_browser(tab_two, dashboard)

            def serve_reading(cursor: int, head: int):
                def handler(route: Any) -> None:
                    raw = dashboard.get(route.request.url)
                    route.fulfill(
                        status=raw.status_code,
                        headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
                        body=_rewrite_snapshot(raw.text, cursor=cursor, head=head),
                    )

                return handler

            tab_one.route("http://testserver/dashboard/artifact-processing-status?*", serve_reading(40, 60))
            tab_two.route("http://testserver/dashboard/artifact-processing-status?*", serve_reading(50, 80))

            tab_one.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
            tab_two.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=zh")
            _wait_settled(tab_one)
            _wait_settled(tab_two)

            # Tab 1 pins 60; Tab 2 stays ordinary until it independently pins 80.
            tab_one.locator("[data-batch-start]").click()
            playwright.expect(tab_one.locator("[data-batch-target]")).to_have_text("60")
            playwright.expect(tab_two.locator("[data-batch-tracker]")).to_be_hidden()

            tab_two.locator("[data-batch-start]").click()
            playwright.expect(tab_two.locator("[data-batch-target]")).to_have_text("80")
            playwright.expect(tab_one.locator("[data-batch-target]")).to_have_text("60")

            # Verify Chinese labels and 390px dark-mode mobile viewport have zero horizontal overflow.
            tab_two.set_viewport_size({"width": 390, "height": 844})
            tab_two.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=zh&theme=dark")
            _wait_settled(tab_two)
            tab_two.locator("[data-batch-start]").click()
            playwright.expect(tab_two.locator("[data-batch-tracker]")).to_contain_text("固定批次追踪")
            playwright.expect(tab_two.locator("[data-batch-tracker]")).to_contain_text("固定目标")
            assert tab_two.evaluate("() => document.documentElement.scrollWidth > window.innerWidth") is False
            assert errors == []
            context.close()
        finally:
            browser.close()


def test_history_restore_access_loss_clears_tracker_and_invalidates_pending_reads(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.async_api")
    scope = create_scope(dashboard, "History restore access loss")["scope_id"]
    for text in ("First saved memory", "Second saved memory"):
        saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text

    auth_header = dashboard.headers["Authorization"]
    token = auth_header.removeprefix("Bearer ")

    async def scenario() -> None:
        hold_pending_status = asyncio.Event()
        release_pending_status = asyncio.Event()
        delay_next_status = False
        held_status_codes: list[int] = []
        history_restore_statuses: list[int] = []

        async with playwright.async_playwright() as runtime:
            browser = await _launch_playwright_browser_async(playwright, runtime)
            try:
                context = await browser.new_context(viewport={"width": 1440, "height": 1000})
                await context.add_cookies([
                    {"name": "powercontext_dashboard_token", "value": token, "url": "http://testserver"}
                ])
                page = await context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))

                async def serve_with_browser_cookies(route: Any) -> None:
                    nonlocal delay_next_status
                    request = route.request
                    is_status = "/dashboard/artifact-processing-status?" in request.url
                    is_history_restore = request.headers.get("hx-history-restore-request") == "true"
                    hold_this_status = is_status and delay_next_status
                    if hold_this_status:
                        delay_next_status = False
                    req_headers = {
                        key: value
                        for key, value in request.headers.items()
                        if key.lower() not in {"host", "content-length", "cookie", "authorization"}
                    }
                    browser_cookies = await context.cookies(request.url)
                    if browser_cookies:
                        req_headers["cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in browser_cookies)
                    dashboard.cookies.clear()
                    response = dashboard.request(
                        request.method,
                        request.url,
                        content=request.post_data_buffer,
                        headers=req_headers,
                    )
                    if is_history_restore:
                        history_restore_statuses.append(response.status_code)
                    if hold_this_status:
                        held_status_codes.append(response.status_code)
                        hold_pending_status.set()
                        await asyncio.wait_for(release_pending_status.wait(), timeout=5)
                    headers = {
                        key: value
                        for key, value in response.headers.items()
                        if key.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
                    }
                    with contextlib.suppress(playwright.Error):
                        await route.fulfill(status=response.status_code, headers=headers, body=response.content)

                dashboard.headers.pop("Authorization", None)
                try:
                    await page.route("http://testserver/**", serve_with_browser_cookies)
                    await page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
                    await _wait_settled_async(page)

                    # Track head 2 (cursor 0, target 2, head 2).
                    await page.locator("[data-batch-start]").click()
                    tracker = page.locator("[data-batch-tracker]")
                    await playwright.expect(tracker).to_be_visible()
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("0")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("2")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("2")

                    # Append a 3rd Source and refresh -> cursor 0, target 2, head 3.
                    third = dashboard.post(
                        f"/v1/scopes/{scope}/sources",
                        json={"content": "Newer source 3"},
                        headers={"Authorization": auth_header},
                    )
                    assert third.status_code == 201, third.text
                    await page.locator("[data-processing-refresh]").click()
                    await _wait_settled_async(page)
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("0")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("2")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("3")

                    # Select another note in this Scope -> pushes history entry and retains target 2.
                    await page.locator(".note-selector").nth(1).click()
                    await page.wait_for_url("**artifact=**")
                    await _wait_settled_async(page)
                    await playwright.expect(tracker).to_be_visible()
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("0")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("2")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("3")

                    # Start a pending panel refresh, then clear session cookie and press Back.
                    delay_next_status = True
                    await page.locator("[data-processing-refresh]").click()
                    await asyncio.wait_for(hold_pending_status.wait(), timeout=5)
                    assert held_status_codes == [200]
                    await context.clear_cookies()
                    await page.go_back()

                    # Wait for /dashboard/notes history restore request to return 401.
                    await page.wait_for_function(
                        "() => document.querySelector('[data-processing-feedback]')?.textContent.includes('cannot read')"
                    )
                    assert history_restore_statuses == [401]
                    await playwright.expect(tracker).to_be_hidden()
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("")
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(0)
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_disabled()

                    # Releasing the pending pre-Back read must NOT repopulate cleared progress or tracker.
                    release_pending_status.set()
                    await page.wait_for_timeout(200)
                    await playwright.expect(tracker).to_be_hidden()
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(0)
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_disabled()
                    assert errors == []
                finally:
                    dashboard.headers["Authorization"] = auth_header
                    await context.close()
            finally:
                await browser.close()

    asyncio.run(scenario())


def test_scope_discovery_401_clears_tracker_and_cached_reading_while_503_preserves_them(
    dashboard: TestClient,
) -> None:
    playwright = pytest.importorskip("playwright.async_api")
    scope = create_scope(dashboard, "Scope discovery session expiry")["scope_id"]
    captured = dashboard.post(f"/v1/scopes/{scope}/sources", json={"content": "Completed batch source"})
    assert captured.status_code == 201, captured.text

    application = cast(Any, dashboard.app).state.application

    async def mark_caught_up() -> None:
        async with application.primary_database.transaction() as connection:
            await SourceCursorRepository().save(
                connection,
                scope,
                FAMILY_BINDINGS["memory"],
                SourceCursor(sequence=1),
                expected_generation=None,
            )

    assert dashboard.portal is not None
    dashboard.portal.call(mark_caught_up)

    auth_header = dashboard.headers["Authorization"]
    token = auth_header.removeprefix("Bearer ")

    async def scenario() -> None:
        hold_pending_status = asyncio.Event()
        release_pending_status = asyncio.Event()
        delay_next_status = False
        held_status_codes: list[int] = []
        fail_next_scope_options_503 = False
        scope_options_503_seen = asyncio.Event()
        scope_options_401_seen = asyncio.Event()
        scope_options_statuses: list[int] = []

        async with playwright.async_playwright() as runtime:
            browser = await _launch_playwright_browser_async(playwright, runtime)
            try:
                context = await browser.new_context(viewport={"width": 1440, "height": 1000})
                cookie = {"name": "powercontext_dashboard_token", "value": token, "url": "http://testserver"}
                await context.add_cookies([cookie])
                page = await context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))

                async def serve_with_browser_cookies(route: Any) -> None:
                    nonlocal delay_next_status, fail_next_scope_options_503
                    request = route.request
                    is_status = "/dashboard/artifact-processing-status?" in request.url
                    is_scope_options = "/dashboard/scope-options?" in request.url
                    if is_scope_options and fail_next_scope_options_503:
                        fail_next_scope_options_503 = False
                        scope_options_statuses.append(503)
                        scope_options_503_seen.set()
                        with contextlib.suppress(playwright.Error):
                            await route.fulfill(
                                status=503,
                                headers={"content-type": "application/json", "cache-control": "no-store"},
                                body='{"error":{"code":"service_unavailable"}}',
                            )
                        return
                    hold_this_status = is_status and delay_next_status
                    if hold_this_status:
                        delay_next_status = False
                    req_headers = {
                        key: value
                        for key, value in request.headers.items()
                        if key.lower() not in {"host", "content-length", "cookie", "authorization"}
                    }
                    browser_cookies = await context.cookies(request.url)
                    if browser_cookies:
                        req_headers["cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in browser_cookies)
                    dashboard.cookies.clear()
                    response = dashboard.request(
                        request.method,
                        request.url,
                        content=request.post_data_buffer,
                        headers=req_headers,
                    )
                    if is_scope_options:
                        scope_options_statuses.append(response.status_code)
                        if response.status_code == 401:
                            scope_options_401_seen.set()
                    if hold_this_status:
                        held_status_codes.append(response.status_code)
                        hold_pending_status.set()
                        await asyncio.wait_for(release_pending_status.wait(), timeout=5)
                    headers = {
                        key: value
                        for key, value in response.headers.items()
                        if key.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
                    }
                    with contextlib.suppress(playwright.Error):
                        await route.fulfill(status=response.status_code, headers=headers, body=response.content)

                dashboard.headers.pop("Authorization", None)
                try:
                    await page.route("http://testserver/**", serve_with_browser_cookies)
                    await page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
                    await _wait_settled_async(page)
                    await page.wait_for_function("() => document.querySelector('#scope')?.tomselect?.loading === 0")

                    # Start tracking the completed 1/1 batch.
                    await page.locator("[data-batch-start]").click()
                    tracker = page.locator("[data-batch-tracker]")
                    await playwright.expect(tracker).to_be_visible()
                    await playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("1")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("1")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("1")
                    await playwright.expect(tracker.locator("[data-batch-status]")).to_contain_text(
                        "Original batch complete"
                    )

                    # Temporary 503 during Scope discovery leaves the active tracker and cached reading intact.
                    fail_next_scope_options_503 = True
                    await page.locator(".scope-picker .ts-control").click()
                    search = page.locator(".scope-picker .dropdown-input")
                    await search.fill("Transient outage")
                    await asyncio.wait_for(scope_options_503_seen.wait(), timeout=5)
                    await playwright.expect(page.locator("[data-scope-error]")).to_be_visible()
                    await playwright.expect(tracker).to_be_visible()
                    await playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("1")
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(1)
                    # Cancel -> Track up to here still works from the intact authorized reading.
                    await tracker.locator("[data-batch-cancel]").click()
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
                    await page.locator("[data-batch-start]").click()
                    await playwright.expect(tracker).to_be_visible()
                    await playwright.expect(tracker).to_have_attribute("data-batch-state", "complete")

                    # Start a pending authorized status read, then expire the session cookie and search in Scope picker.
                    delay_next_status = True
                    await page.locator("[data-processing-refresh]").click()
                    await asyncio.wait_for(hold_pending_status.wait(), timeout=5)
                    assert held_status_codes == [200]
                    await context.clear_cookies()
                    await page.locator(".scope-picker .ts-control").click()
                    await search.fill("Expired session")
                    await asyncio.wait_for(scope_options_401_seen.wait(), timeout=5)

                    # Real 401 from /dashboard/scope-options clears target, snapshot, and cached reading immediately.
                    await playwright.expect(page.locator("[data-processing-feedback]")).to_contain_text("cannot read")
                    await playwright.expect(tracker).to_be_hidden()
                    await playwright.expect(tracker.locator("[data-batch-cursor]")).to_have_text("")
                    await playwright.expect(tracker.locator("[data-batch-target]")).to_have_text("")
                    await playwright.expect(tracker.locator("[data-batch-head]")).to_have_text("")
                    await playwright.expect(tracker.locator("[data-batch-status]")).to_have_text("")
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(0)
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_visible()
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_disabled()
                    assert 503 in scope_options_statuses and 401 in scope_options_statuses

                    # Releasing the pre-expiry pending status read must NOT restore progress or re-enable tracking.
                    release_pending_status.set()
                    await page.wait_for_timeout(200)
                    await playwright.expect(tracker).to_be_hidden()
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(0)
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_disabled()

                    # A fresh authorized refresh re-enables tracking without reviving the cleared target.
                    await context.add_cookies([cookie])
                    await page.locator("[data-processing-refresh]").click()
                    await _wait_settled_async(page)
                    await playwright.expect(tracker).to_be_hidden()
                    await playwright.expect(page.locator("[data-processing-snapshot]")).to_have_count(1)
                    await playwright.expect(page.locator("[data-batch-start]")).to_be_enabled()
                    assert errors == []
                finally:
                    dashboard.headers["Authorization"] = auth_header
                    await context.close()
            finally:
                await browser.close()

    asyncio.run(scenario())
