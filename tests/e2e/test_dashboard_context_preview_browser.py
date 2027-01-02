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

"""Real signed-in browser preparation, plus explicitly simulated response races."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, create_scope, running_server

QUESTION = "How do we release this project?"
RUN = "**/dashboard/context-preview/run*"
REQUIRED = os.environ.get("POWERCONTEXT_TEST_CONTEXT_PREVIEW_BROWSER") == "1"


def load_playwright():
    if REQUIRED:
        return import_module("playwright.async_api")
    return pytest.importorskip("playwright.async_api")


async def launch_browser(playwright, runtime):
    try:
        return await runtime.chromium.launch(channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"))
    except playwright.Error as error:
        if "Executable doesn't exist" in str(error) and not REQUIRED:
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
        raise


@asynccontextmanager
async def signed_in_preview(directory: Path, *, extra_env: dict[str, str] | None = None):
    playwright = load_playwright()
    async with running_server(
        directory,
        extra_env={"POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true", **(extra_env or {})},
    ) as client:
        scope = await create_scope(client, "Release preview")
        second = await create_scope(client, "Other preview")
        async with playwright.async_playwright() as runtime:
            browser = await launch_browser(playwright, runtime)
            try:
                context = await browser.new_context(permissions=["clipboard-read", "clipboard-write"])
                page = await context.new_page()
                page.set_default_timeout(10_000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en")
                await page.locator('input[name="token"]').fill(ADMIN_AUTHORIZATION_VALUE)
                await page.locator('form[action="/dashboard/session"] button[type="submit"]').click()
                await playwright.expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
                await playwright.expect(page.locator("[data-preview-submit]")).to_be_enabled()
                yield client, page, playwright.expect, scope, second
                assert errors == []
            finally:
                await browser.close()


def response_text(text: str) -> dict[str, Any]:
    return {
        "schema": "powercontext.prepared-context.v1",
        "status": "ready",
        "content": text,
        "content_bytes": len(text.encode()),
        "receipt_status": "missing",
        "receipt": None,
    }


async def copy_text(page, expect, text):
    await expect(page.locator("[data-preview-content]")).to_have_js_property("textContent", text)
    await page.locator("[data-preview-copy]").click()
    assert await page.evaluate("navigator.clipboard.readText()") == text


async def choose_scope(page, scope):
    # Use the actual picker and HTMX navigation; never set an internal preview identity.
    await page.locator(".scope-form .ts-control").click()
    await page.locator(f'.scope-form .ts-dropdown [data-value="{scope}"]').click()


def test_preview_real_server_session_budget_and_clipboard(tmp_path):
    asyncio.run(_real_preview(tmp_path))


async def _real_preview(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, _second):
        for text in (
            "Project release steps: run make test, build the release artifact and publish a signed tag.",
            "Project release rollback conventions: restore the stable release and check metrics. "
            + "Before resuming the project release, verify rollback checks and record release evidence. " * 15,
        ):
            saved = await client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
            assert saved.status_code == 200, saved.text
        requests = []
        page.on(
            "request",
            lambda request: (
                requests.append(request) if urlsplit(request.url).path.endswith("/context-preview/run") else None
            ),
        )
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator('[data-preview-validation="query"]')).not_to_be_empty()
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator('[name="max_bytes"]').fill("511")
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator('[data-preview-validation="max_bytes"]')).not_to_be_empty()
        await page.locator('[name="max_bytes"]').fill("0000512")
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator('[data-preview-validation="max_bytes"]')).not_to_be_empty()
        await page.locator('[name="families"][value="memory"]').uncheck()
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator('[data-preview-validation="families"]')).not_to_be_empty()
        await page.locator('[name="families"][value="memory"]').check()
        await page.locator('[name="query"]').dispatch_event("compositionstart")
        await page.locator("[data-preview-submit]").click()
        await page.locator('[name="query"]').dispatch_event("compositionend")
        await page.locator('[data-preview-budget="512"]').click()
        await page.locator('[data-preview-budget="4096"]').click()
        assert requests == []
        artifacts = Path(".artifacts/3607-browser")
        await asyncio.to_thread(artifacts.mkdir, parents=True, exist_ok=True)
        for index, budget in enumerate((4096, 512), start=1):
            await page.locator('[name="max_bytes"]').fill(str(budget))
            async with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await page.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.status == 200, await response.text()
            result = await response.json()
            assert result["content_bytes"] <= budget
            assert result["receipt_status"] == "available"
            receipt = result["receipt"]
            assert receipt["requested_max_bytes"] == budget
            assert receipt["used_bytes"] == result["content_bytes"]
            assert len(requests) == index
            if budget == 4096:
                assert result["status"] == "ready" and len(receipt["selected"]) == 2
            if result["status"] == "ready":
                assert len(result["content"].encode()) == result["content_bytes"]
                await copy_text(page, expect, result["content"])
                for index, selected in enumerate(receipt["selected"]):
                    ref = selected["artifact_address"]["artifact"]
                    row = page.locator("[data-preview-selected] tbody tr").nth(index)
                    link = row.locator("a")
                    await expect(link).to_contain_text(ref["artifact_id"])
                    href = await link.get_attribute("href")
                    assert href is not None and href.startswith("/dashboard/notes?")
                    query = parse_qs(urlsplit(href).query)
                    assert query["scope"] == [selected["artifact_address"]["scope_id"]]
                    assert query["artifact"] == [ref["artifact_id"]]
                    assert query["revision"] == [str(ref["revision"])]
            else:
                assert result["content"] is None and result["content_bytes"] == 0
                await expect(page.locator("[data-preview-content]")).to_have_text("")
            await page.screenshot(path=str(artifacts / f"budget-{budget}.png"), full_page=True)
            (artifacts / f"budget-{budget}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        assert parse_qs(urlsplit(page.url).query)["scope"] == [scope]


def test_preview_simulated_receipt_fallback_and_failed_refresh(tmp_path):
    asyncio.run(_receipt_fallback(tmp_path))


async def _receipt_fallback(directory):
    async with signed_in_preview(directory) as (_client, page, expect, _scope, _second):
        text = "  发布 😀\r\n\t<em>literal</em>\n\n"
        result = response_text(text)
        count = 0

        async def respond(route):
            nonlocal count
            count += 1
            if count == 3:
                await route.fulfill(status=503, json={"error": {"code": "service_unavailable"}})
            else:
                await route.fulfill(json=result)

        await page.route(RUN, respond)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await copy_text(page, expect, text)
        await expect(page.locator("[data-preview-receipt-status]")).to_have_attribute("data-state", "missing")
        result["receipt_status"] = "invalid"
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await copy_text(page, expect, text)
        await expect(page.locator("[data-preview-receipt-status]")).to_have_attribute("data-state", "invalid")
        await page.locator('[name="max_bytes"]').fill("512")
        await expect(page.locator("[data-preview-stale]")).to_be_visible()
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator("[data-preview-error]")).to_be_visible()
        await copy_text(page, expect, text)
        await expect(page.locator("[data-preview-snapshot]")).to_contain_text("4096")
        assert count == 3
        assert QUESTION not in page.url
        # Simulate the browser refusing the clipboard capability, not a Server failure.
        await page.evaluate("""() => {
            navigator.clipboard.writeText = async () => {
                throw new DOMException('Clipboard denied', 'NotAllowedError');
            };
        }""")
        await page.locator("[data-preview-copy]").click()
        await expect(page.locator("[data-preview-copy-status]")).to_contain_text("Copy failed")


@pytest.mark.parametrize("status", [200, 403])
def test_preview_simulated_stale_response_and_repeat_submit(tmp_path, status):
    asyncio.run(_stale_response(tmp_path, status))


async def _stale_response(directory, status):
    async with signed_in_preview(directory) as (_client, page, expect, _scope, _second):
        started, release = asyncio.Event(), asyncio.Event()
        count = 0

        async def respond(route):
            nonlocal count
            count += 1
            started.set()
            await release.wait()
            await route.fulfill(
                status=status, json=response_text("Old response") if status == 200 else {"error": {"code": "denied"}}
            )

        await page.route(RUN, respond)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").dblclick()
        await started.wait()
        await page.locator('[name="query"]').fill("Another question")
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator('[name="query"]').press("Enter")
        await expect(page.locator("[data-preview-submit]")).to_be_disabled()
        release.set()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        await expect(page.locator("[data-preview-error]")).to_be_hidden()
        assert count == 1


def test_preview_simulated_failed_scope_navigation_recovers(tmp_path):
    asyncio.run(_navigation_recovery(tmp_path))


async def _navigation_recovery(directory):
    async with signed_in_preview(directory) as (_client, page, expect, scope, second):
        started, release = asyncio.Event(), asyncio.Event()

        async def pending_prepare(route):
            started.set()
            await release.wait()
            await route.fulfill(status=403, json={"error": {"code": "denied"}})

        await page.route(RUN, pending_prepare)

        async def reject_navigation(route):
            requested = parse_qs(urlsplit(route.request.url).query).get("scope")
            if requested == [second]:
                await route.fulfill(status=503, json={"error": {"code": "service_unavailable"}})
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", reject_navigation)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await started.wait()
        await choose_scope(page, second)
        await expect(page.locator("[data-scope-switch-error]")).to_be_visible()
        await expect(page.locator("[data-preview-status]")).to_contain_text("Navigation did not complete")
        await expect(page.locator(".scope-form #scope")).to_have_value(scope)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator('[name="query"]')).to_have_value("")
        await expect(page.locator("[data-preview-submit]")).to_be_disabled()
        release.set()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator("[data-preview-status]")).to_contain_text("Navigation did not complete")
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        await expect(page.locator("[data-preview-error]")).to_be_hidden()
        await page.unroute("**/dashboard/context-preview?**", reject_navigation)
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator('[name="query"]')).to_have_value("")


def test_preview_simulated_replaced_scope_navigation_preserves_latest_choice(tmp_path):
    asyncio.run(_replaced_scope_navigation(tmp_path))


async def _replaced_scope_navigation(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, second):
        third = await create_scope(client, "Latest preview")
        text = "Project release steps for the latest Scope: run make test and publish a signed tag."
        saved = await client.post("/v1/memory/remember", json={"scope_id": third, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text
        # Reload so the real picker's discovery includes all three Scopes.
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        navigations = []

        async def hold_navigation(route):
            requested = parse_qs(urlsplit(route.request.url).query).get("scope")
            navigations.append(requested)
            if requested == [second]:
                # Delay a real B response while the user selects C through the shared picker.
                response = await route.fetch()
                started.set()
                await release.wait()
                try:
                    await route.fulfill(response=response)
                finally:
                    finished.set()
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", hold_navigation)
        try:
            await choose_scope(page, second)
            await asyncio.wait_for(started.wait(), 10)
            async with page.expect_event(
                "requestfailed",
                predicate=lambda request: parse_qs(urlsplit(request.url).query).get("scope") == [second],
            ):
                await choose_scope(page, third)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", third)
            await expect(page.locator(".scope-form #scope")).to_have_value(third)
            assert navigations == [[second], [third]]
            await expect(page.locator("[data-preview-result]")).to_be_hidden()
            await expect(page.locator('[name="query"]')).to_have_value("")
            await page.locator('[name="query"]').fill(QUESTION)
            async with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await page.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.request.post_data is not None
            assert parse_qs(response.request.post_data)["scope"] == [third]
            assert response.status == 200, await response.text()
            prepared = await response.json()
            assert text in prepared["content"]
            await expect(page.locator("[data-preview-content]")).to_have_js_property("textContent", prepared["content"])
        finally:
            release.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), 10)
        # Delivering B late must leave C and its newly prepared result intact.
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", third)
        await expect(page.locator(".scope-form #scope")).to_have_value(third)
        await expect(page.locator("[data-preview-content]")).to_have_js_property("textContent", prepared["content"])


def test_preview_simulated_history_restore_retains_latest_scope_and_draft(tmp_path):
    asyncio.run(_history_restore_latest(tmp_path))


async def _history_restore_latest(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, second):
        text = "Project release steps for the latest Scope after history navigation: run make test and publish a tag."
        saved = await client.post("/v1/memory/remember", json={"scope_id": second, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold_history_restore(route):
            request = route.request
            url = urlsplit(request.url)
            requested = parse_qs(url.query).get("scope")
            if (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") == "true"
                and requested == [scope]
            ):
                response = await route.fetch()
                started.set()
                await release.wait()
                try:
                    await route.fulfill(response=response)
                finally:
                    finished.set()
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", hold_history_restore)
        try:
            await page.evaluate("history.back()")
            await asyncio.wait_for(started.wait(), 10)
            await expect(page.locator('[name="query"]')).to_be_disabled()
            async with (
                page.expect_event(
                    "requestfailed",
                    predicate=lambda request: (
                        urlsplit(request.url).path == "/dashboard/context-preview"
                        and parse_qs(urlsplit(request.url).query).get("scope") == [scope]
                        and request.headers.get("hx-history-restore-request") == "true"
                    ),
                ),
                page.expect_response(
                    lambda response: (
                        urlsplit(response.url).path == "/dashboard/context-preview"
                        and parse_qs(urlsplit(response.url).query).get("scope") == [second]
                        and response.request.headers.get("hx-history-restore-request") == "true"
                    )
                ),
            ):
                await page.evaluate("history.forward()")
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
            await page.locator('[name="query"]').fill(QUESTION)
            await page.locator('[name="max_bytes"]').fill("2048")
            release.set()
            await asyncio.wait_for(finished.wait(), 10)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
            await expect(page.locator(".scope-form #scope")).to_have_value(second)
            assert parse_qs(urlsplit(page.url).query)["scope"] == [second]
            await expect(page.locator('[name="query"]')).to_have_value(QUESTION)
            await expect(page.locator('[name="max_bytes"]')).to_have_value("2048")
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
            await expect(page.locator("[data-preview-result]")).to_be_hidden()
            async with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await page.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.status == 200, await response.text()
            assert response.request.post_data is not None
            assert parse_qs(response.request.post_data)["scope"] == [second]
            prepared = await response.json()
            assert prepared["status"] == "ready"
            assert text in prepared["content"]
            assert prepared["receipt"]["selected"][0]["artifact_address"]["scope_id"] == second
        finally:
            release.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), 10)


def test_preview_simulated_history_restore_replaces_pending_workspace_request(tmp_path):
    asyncio.run(_history_restore_replaces_workspace_request(tmp_path))


async def _history_restore_replaces_workspace_request(directory):
    async with signed_in_preview(directory) as (_client, page, expect, scope, second):
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold_workspace_request(route):
            request = route.request
            url = urlsplit(request.url)
            if (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") != "true"
                and parse_qs(url.query).get("scope") == [scope]
            ):
                response = await route.fetch()
                started.set()
                await release.wait()
                try:
                    await route.fulfill(response=response)
                finally:
                    finished.set()
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", hold_workspace_request)
        try:
            await choose_scope(page, scope)
            await asyncio.wait_for(started.wait(), 10)
            async with page.expect_event(
                "requestfailed",
                predicate=lambda request: (
                    urlsplit(request.url).path == "/dashboard/context-preview"
                    and request.headers.get("hx-history-restore-request") != "true"
                ),
            ):
                await page.evaluate("history.back()")
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
            await expect(page.locator(".scope-form #scope")).to_have_value(scope)
            assert parse_qs(urlsplit(page.url).query)["scope"] == [scope]
            await page.locator('[name="query"]').fill(QUESTION)
            release.set()
            await asyncio.wait_for(finished.wait(), 10)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
            await expect(page.locator(".scope-form #scope")).to_have_value(scope)
            await expect(page.locator('[name="query"]')).to_have_value(QUESTION)
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        finally:
            release.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), 10)


def test_preview_simulated_history_restore_retires_pending_restore_on_scope_change(tmp_path):
    asyncio.run(_history_restore_retires_pending_restore(tmp_path))


async def _history_restore_retires_pending_restore(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, second):
        third = await create_scope(client, "History restore replacement")
        text = (
            "Project release steps for the Scope that replaced a held history restore: run make test and publish a tag."
        )
        saved = await client.post("/v1/memory/remember", json={"scope_id": third, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold_history_restore(route):
            request = route.request
            url = urlsplit(request.url)
            if (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") == "true"
                and parse_qs(url.query).get("scope") == [scope]
            ):
                response = await route.fetch()
                started.set()
                await release.wait()
                try:
                    await route.fulfill(response=response)
                finally:
                    finished.set()
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", hold_history_restore)
        try:
            await page.evaluate("history.back()")
            await asyncio.wait_for(started.wait(), 10)
            await expect(page.locator('[name="query"]')).to_be_disabled()
            async with page.expect_event(
                "requestfailed",
                predicate=lambda request: (
                    urlsplit(request.url).path == "/dashboard/context-preview"
                    and request.headers.get("hx-history-restore-request") == "true"
                    and parse_qs(urlsplit(request.url).query).get("scope") == [scope]
                ),
            ):
                await choose_scope(page, third)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", third)
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
            release.set()
            await asyncio.wait_for(finished.wait(), 10)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", third)
            await expect(page.locator(".scope-form #scope")).to_have_value(third)
            assert parse_qs(urlsplit(page.url).query)["scope"] == [third]
            await page.locator('[name="query"]').fill(QUESTION)
            await expect(page.locator('[name="query"]')).to_have_value(QUESTION)
            async with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await page.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.status == 200, await response.text()
            assert response.request.post_data is not None
            assert parse_qs(response.request.post_data)["scope"] == [third]
            assert text in (await response.json())["content"]
        finally:
            release.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), 10)


@pytest.mark.parametrize("failure", ["http", "network"])
def test_preview_simulated_history_restore_failure_recovers(tmp_path, failure):
    asyncio.run(_history_restore_failure(tmp_path, failure))


async def _history_restore_failure(directory, failure):
    async with signed_in_preview(directory) as (_client, page, expect, scope, second):
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()

        async def fail_history_restore(route):
            request = route.request
            url = urlsplit(request.url)
            if (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") == "true"
                and parse_qs(url.query).get("scope") == [scope]
            ):
                if failure == "http":
                    await route.fulfill(
                        status=503,
                        content_type="application/json",
                        body='{"error":{"code":"service_unavailable"}}',
                    )
                else:
                    await route.abort("failed")
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", fail_history_restore)
        await page.evaluate("history.back()")
        await expect(page.locator("[data-preview-status]")).to_contain_text("Navigation did not complete")
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator('[name="query"]')).to_be_enabled()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator(".scope-form #scope")).to_have_value(second)
        assert parse_qs(urlsplit(page.url).query)["scope"] == [second]
        await page.locator('[name="query"]').fill(QUESTION)
        async with page.expect_response(
            lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
        ) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        assert response.request.post_data is not None
        assert parse_qs(response.request.post_data)["scope"] == [second]


def test_preview_simulated_failed_workspace_request_restores_url_after_back(tmp_path):
    asyncio.run(_failed_workspace_request_after_back(tmp_path))


async def _failed_workspace_request_after_back(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, second):
        third = await create_scope(client, "Failed replacement")
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handle_navigation(route):
            request = route.request
            url = urlsplit(request.url)
            if (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") == "true"
                and parse_qs(url.query).get("scope") == [scope]
            ):
                response = await route.fetch()
                started.set()
                await release.wait()
                try:
                    await route.fulfill(response=response)
                finally:
                    finished.set()
            elif (
                url.path == "/dashboard/context-preview"
                and request.headers.get("hx-history-restore-request") != "true"
                and parse_qs(url.query).get("scope") == [third]
            ):
                await route.fulfill(status=503, json={"error": {"code": "service_unavailable"}})
            else:
                await route.continue_()

        await page.route("**/dashboard/context-preview?**", handle_navigation)
        try:
            await page.evaluate("history.back()")
            await asyncio.wait_for(started.wait(), 10)
            await expect(page.locator('[name="query"]')).to_be_disabled()
            async with page.expect_event(
                "requestfailed",
                predicate=lambda request: (
                    urlsplit(request.url).path == "/dashboard/context-preview"
                    and request.headers.get("hx-history-restore-request") == "true"
                    and parse_qs(urlsplit(request.url).query).get("scope") == [scope]
                ),
            ):
                await choose_scope(page, third)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
            await expect(page.locator(".scope-form #scope")).to_have_value(second)
            await expect(page.locator("[data-preview-status]")).to_contain_text("Navigation did not complete")
            await expect(page.locator("[data-preview-submit]")).to_be_enabled()
            assert parse_qs(urlsplit(page.url).query)["scope"] == [second]
            release.set()
            await asyncio.wait_for(finished.wait(), 10)
            await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
            await expect(page.locator(".scope-form #scope")).to_have_value(second)
            assert parse_qs(urlsplit(page.url).query)["scope"] == [second]
            await page.locator('[name="query"]').fill(QUESTION)
            async with page.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await page.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.status == 200, await response.text()
            assert response.request.post_data is not None
            assert parse_qs(response.request.post_data)["scope"] == [second]
        finally:
            release.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), 10)


def test_preview_simulated_late_response_after_scope_change_and_return(tmp_path):
    asyncio.run(_late_navigation(tmp_path))


async def _late_navigation(directory):
    async with signed_in_preview(directory) as (_client, page, expect, scope, second):
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delayed(route):
            started.set()
            await release.wait()
            try:
                await route.fulfill(json=response_text("Response from the previous view"))
            finally:
                finished.set()

        await page.route(RUN, delayed)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await started.wait()
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await choose_scope(page, scope)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        release.set()
        await finished.wait()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        await expect(page.locator('[name="query"]')).to_have_value("")


def test_preview_login_html_recovery_and_no_script_form(tmp_path):
    asyncio.run(_login_and_no_script(tmp_path))


def test_preview_unsupported_theme_is_not_forwarded(tmp_path):
    asyncio.run(_unsupported_theme(tmp_path))


async def _unsupported_theme(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, _second):
        await page.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en&period=30d&theme=other")
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()

        async def expired(route):
            await route.fulfill(status=401, content_type="text/html", body="<h1>Sign in</h1>")

        await page.route(RUN, expired)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        login = page.locator("[data-preview-login]")
        await expect(login).to_be_visible()
        login_url = await login.get_attribute("href")
        assert login_url is not None
        login_params = parse_qs(urlsplit(login_url).query)
        assert login_params["scope"] == [scope]
        assert login_params["lang"] == ["en"]
        assert login_params["period"] == ["30d"]
        assert "theme" not in login_params

        await page.unroute(RUN, expired)
        async with page.expect_response(
            lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
        ) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        submitted = parse_qs(urlsplit(response.url).query)
        assert submitted["lang"] == ["en"]
        assert submitted["period"] == ["30d"]
        assert "theme" not in submitted
        assert (await response.json())["status"] == "empty"


async def _login_and_no_script(directory):
    async with signed_in_preview(directory) as (client, page, expect, scope, _second):

        async def expired(route):
            await route.fulfill(status=401, content_type="text/html", body="<h1>Sign in</h1>")

        await page.route(RUN, expired)
        await page.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en&period=30d&theme=dark")
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator("[data-preview-login]")).to_be_visible()
        await page.context.clear_cookies()
        await page.locator("[data-preview-login]").click()
        await page.locator('input[name="token"]').fill(ADMIN_AUTHORIZATION_VALUE)
        await page.locator('form[action="/dashboard/session"] button[type="submit"]').click()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        returned = parse_qs(urlsplit(page.url).query)
        assert returned["lang"] == ["en"]
        assert returned["period"] == ["30d"]
        assert returned["theme"] == ["dark"]
        await expect(page.locator('[name="query"]')).to_have_value("")
        assert QUESTION not in page.url

        # With JavaScript disabled, the form cannot fall back to a question-bearing GET.
        context = await page.context.browser.new_context(java_script_enabled=False)
        try:
            no_script = await context.new_page()
            await no_script.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en")
            await no_script.locator('input[name="token"]').fill(ADMIN_AUTHORIZATION_VALUE)
            await no_script.locator('form[action="/dashboard/session"] button[type="submit"]').click()
            await expect(no_script.locator("[data-preview-submit]")).to_be_disabled()
            await expect(no_script.locator('[name="query"]')).to_be_disabled()
            assert QUESTION not in no_script.url
        finally:
            await context.close()


def test_preview_respects_single_entry_limit_default_and_pre_submit_hint(tmp_path):
    asyncio.run(_single_entry_limit_browser(tmp_path))


def test_preview_single_concurrency_login_and_historical_source(tmp_path):
    asyncio.run(_single_concurrency_history(tmp_path))


async def _single_concurrency_history(directory):
    async with signed_in_preview(directory, extra_env={"POWERCONTEXT_SERVER_HTTP_MAX_CONCURRENT_REQUESTS": "1"}) as (
        client,
        page,
        expect,
        scope,
        _second,
    ):
        await page.wait_for_load_state("networkidle")
        old_text = "Project release originally required an archived review."
        saved = await client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": old_text})
        assert saved.status_code == 200, saved.text
        asset_failures = []
        page.on(
            "response",
            lambda response: (
                asset_failures.append(response.url)
                if "/dashboard/static/" in urlsplit(response.url).path and response.status >= 400
                else None
            ),
        )
        # Pass through real asset requests; enabling routing disables Playwright's HTTP cache.
        await page.context.route("**/dashboard/static/**", lambda route: route.continue_())
        fresh = await page.context.new_page()
        try:
            fresh.on(
                "response",
                lambda response: (
                    asset_failures.append(response.url)
                    if "/dashboard/static/" in urlsplit(response.url).path and response.status >= 400
                    else None
                ),
            )
            await fresh.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en&period=30d&theme=dark")
            await fresh.wait_for_load_state("networkidle")
            await expect(fresh.locator("[data-preview-submit]")).to_be_enabled()
            # Simulate another tab changing the shared language cookie through a real page load.
            await page.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=zh")
            await page.wait_for_load_state("networkidle")
            await fresh.locator('[name="query"]').fill(QUESTION)
            async with fresh.expect_response(
                lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
            ) as pending:
                await fresh.locator("[data-preview-submit]").click()
            response = await pending.value
            assert response.status == 200, await response.text()
            result = await response.json()
            assert result["status"] == "ready"
            ref = result["receipt"]["selected"][0]["artifact_address"]["artifact"]
            link = fresh.locator("[data-preview-selected] tbody a").first
            await expect(link).to_be_visible()
            artifact_url = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
            current = await client.get(artifact_url)
            updated = await client.put(
                artifact_url,
                headers={"If-Match": current.headers["etag"]},
                json={"content": {"kind": "fact", "text": "Project release now uses a different procedure."}},
            )
            assert updated.status_code == 200, updated.text
            await link.click()
            await expect(fresh.locator("#note-reading .note-body")).to_have_text(old_text)
            params = parse_qs(urlsplit(fresh.url).query)
            assert params["revision"] == [str(ref["revision"])]
            assert params["period"] == ["30d"]
            assert params["lang"] == ["en"]
            assert params["theme"] == ["dark"]
            assert asset_failures == []
        finally:
            await fresh.close()


async def _single_entry_limit_browser(directory):
    playwright = load_playwright()
    async with running_server(
        directory,
        extra_env={
            "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
            "POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES": "1",
        },
    ) as client:
        scope = await create_scope(client, "Single entry preview")
        saved = await client.post(
            "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Project release uses make test."}
        )
        assert saved.status_code == 200, saved.text
        async with playwright.async_playwright() as runtime:
            browser = await launch_browser(playwright, runtime)
            try:
                context = await browser.new_context()
                page = await context.new_page()
                page.set_default_timeout(10_000)
                requests = []
                page.on(
                    "request",
                    lambda request: (
                        requests.append(request)
                        if urlsplit(request.url).path.endswith("/context-preview/run")
                        else None
                    ),
                )
                await page.goto(f"{client.base_url}/dashboard/context-preview?scope={scope}&lang=en")
                await page.locator('input[name="token"]').fill(ADMIN_AUTHORIZATION_VALUE)
                await page.locator('form[action="/dashboard/session"] button[type="submit"]').click()
                await playwright.expect(page.locator("[data-context-preview]")).to_have_attribute(
                    "data-max-entries", "1"
                )
                await playwright.expect(page.locator('[name="limit_memory"]')).to_have_value("1")
                await page.locator('[name="query"]').fill(QUESTION)
                async with page.expect_response(
                    lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
                ) as pending:
                    await page.locator("[data-preview-submit]").click()
                response = await pending.value
                assert response.status == 200, await response.text()
                assert (await response.json())["status"] == "ready"
                await playwright.expect(page.locator("[data-preview-selected] tbody a")).to_have_count(1)
                await page.locator('[name="families"][value="profile"]').check()
                await page.locator("[data-preview-submit]").click()
                await playwright.expect(page.locator('[data-preview-validation="limits"]')).to_contain_text(
                    "item limit of 1"
                )
                assert len(requests) == 1
                await playwright.expect(page.locator("[data-preview-adapt]")).to_have_text("Fit to deployment limit")
                await page.locator("[data-preview-adapt]").click()
                await playwright.expect(page.locator('[name="families"][value="profile"]')).not_to_be_checked()
                await playwright.expect(page.locator('[name="limit_memory"]')).to_have_value("1")
                async with page.expect_response(
                    lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
                ) as pending:
                    await page.locator("[data-preview-submit]").click()
                response = await pending.value
                assert response.status == 200, await response.text()
                assert len(requests) == 2
            finally:
                await browser.close()


def test_preview_fill_and_fit_keep_visible_request(tmp_path):
    asyncio.run(_fill_and_fit(tmp_path))


async def _fill_and_fit(directory):
    async with signed_in_preview(directory) as (_client, page, expect, _scope, _second):
        requests = []
        page.on(
            "request",
            lambda request: (
                requests.append(request) if urlsplit(request.url).path.endswith("/context-preview/run") else None
            ),
        )
        await expect(page.locator('[name="limit_memory"]')).to_have_value("2")
        await expect(page.locator("[data-preview-policy]")).to_contain_text("2 of 8 allowed")
        await expect(page.locator("[data-preview-adapt]")).to_have_text("Fill in order")
        await page.locator("[data-preview-adapt]").click()
        await expect(page.locator('[name="limit_memory"]')).to_have_value("8")
        await expect(page.locator("[data-preview-policy]")).to_contain_text("8 of 8 allowed")
        for family in ("experience", "profile", "topic-memory"):
            await page.locator(f'[name="families"][value="{family}"]').check()
        await expect(page.locator("[data-preview-policy]")).to_contain_text("11")
        await expect(page.locator("[data-preview-adapt]")).to_have_text("Fit to deployment limit")
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await expect(page.locator('[data-preview-validation="limits"]')).to_contain_text(
            "exceeding this deployment's limit of 8"
        )
        assert requests == []
        await page.locator("[data-preview-adapt]").click()
        await expect(page.locator('[name="limit_memory"]')).to_have_value("5")
        for family in ("experience", "profile", "topic-memory"):
            await expect(page.locator(f'[name="limit_{family}"]')).to_have_value("1")
        await expect(page.locator("[data-preview-policy]")).to_contain_text("8 of 8 allowed")
        async with page.expect_response(
            lambda response: urlsplit(response.url).path.endswith("/context-preview/run")
        ) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        assert len(requests) == 1
        body = parse_qs(requests[0].post_data)
        assert body["families"] == ["memory", "experience", "profile", "topic-memory"]
        assert body["limit_memory"] == ["5"]
        assert body["limit_experience"] == ["1"]
        assert body["limit_profile"] == ["1"]
        assert body["limit_topic-memory"] == ["1"]
        assert body["max_bytes"] == ["4096"]
        await expect(page.locator("[data-preview-snapshot]")).to_contain_text("Atomic Memory × 5")  # noqa: RUF001
        await expect(page.locator("[data-preview-snapshot]")).to_contain_text("Topic Memory × 1")  # noqa: RUF001


@pytest.mark.parametrize("ignore_abort,old_status", [(False, 200), (True, 200), (True, 403)])
def test_stop_waiting_preserves_result_and_rejects_late_completion(tmp_path, ignore_abort, old_status):
    asyncio.run(_stop_waiting(tmp_path, ignore_abort, old_status))


async def _stop_waiting(directory, ignore_abort, old_status):
    async with signed_in_preview(directory) as (_client, page, expect, _scope, _second):
        if ignore_abort:
            # Simulate a transport that still delivers after abort; request identity must reject it.
            await page.evaluate("""() => {
                const original = window.fetch;
                window.fetch = (url, options) => original(url, {...options, signal: undefined});
            }""")
        old_started, old_release, old_delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        new_started, new_release = asyncio.Event(), asyncio.Event()
        count = 0

        async def respond(route):
            nonlocal count
            count += 1
            if count == 1:
                await route.fulfill(json=response_text("Previous result"))
            elif count == 2:
                old_started.set()
                await old_release.wait()
                await route.fulfill(
                    status=old_status,
                    json=response_text("Stopped result") if old_status == 200 else {"error": {"code": "denied"}},
                )
                old_delivered.set()
            else:
                new_started.set()
                await new_release.wait()
                await route.fulfill(json=response_text("New result"))

        await page.route(RUN, respond)
        await expect(page.locator("[data-preview-stop]")).to_be_hidden()
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-submit]").click()
        await copy_text(page, expect, "Previous result")
        await page.locator("[data-preview-submit]").click()
        await asyncio.wait_for(old_started.wait(), 10)
        await expect(page.locator("[data-preview-stop]")).to_be_visible()
        await expect(page.locator("[data-preview-stop-hint]")).to_contain_text("may continue")
        await page.locator("[data-preview-stop]").click()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator("[data-preview-form]")).not_to_have_attribute("aria-busy", "true")
        await expect(page.locator("[data-preview-stop]")).to_be_hidden()
        await expect(page.locator("[data-preview-status]")).to_contain_text("Background completion is unknown")
        await copy_text(page, expect, "Previous result")
        assert count == 2  # Stopping never sends a retry.
        await page.locator("[data-preview-submit]").click()
        await asyncio.wait_for(new_started.wait(), 10)
        old_release.set()
        await asyncio.wait_for(old_delivered.wait(), 10)
        # A later fetch forms a browser event-loop barrier after the stopped response is delivered.
        await page.evaluate("fetch('/dashboard/static/context-preview.js').then(r => r.text())")
        await expect(page.locator("[data-preview-submit]")).to_be_disabled()
        await expect(page.locator("[data-preview-error]")).to_be_hidden()
        await expect(page.locator("[data-preview-content]")).to_have_text("Previous result")
        new_release.set()
        await copy_text(page, expect, "New result")
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        await expect(page.locator("[data-preview-stop]")).to_be_hidden()
        assert count == 3


@pytest.mark.parametrize(
    "cap,selected,expected",
    [
        (4, ["memory", "experience", "profile", "topic-memory"], [1, 1, 1, 1]),
        (2, ["memory", "experience", "profile", "topic-memory"], [1, 1, 0, 0]),
        (4, ["experience", "profile"], [0, 2, 2, 0]),
        (26, ["memory", "experience", "profile", "topic-memory"], [8, 2, 8, 8]),
        (32, ["memory", "experience", "profile", "topic-memory"], [8, 2, 8, 8]),
    ],
)
def test_preview_allocation_boundaries_send_visible_limits(tmp_path, cap, selected, expected):
    asyncio.run(_allocation_boundaries(tmp_path, cap, selected, expected))


async def _allocation_boundaries(directory, cap, selected, expected):
    async with signed_in_preview(
        directory, extra_env={"POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES": str(cap)}
    ) as (_client, page, expect, _scope, _second):
        families = ("memory", "experience", "profile", "topic-memory")
        requests = []
        page.on("request", lambda request: requests.append(request) if "/context-preview/run" in request.url else None)
        for family in families:
            await page.locator(f'[name="families"][value="{family}"]').set_checked(family in selected)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator("[data-preview-adapt]").click()
        assert requests == []
        for family, limit in zip(families, expected, strict=True):
            checkbox = page.locator(f'[name="families"][value="{family}"]')
            assert await checkbox.is_checked() == bool(limit)
            if limit:
                await expect(page.locator(f'[name="limit_{family}"]')).to_have_value(str(limit))
        await expect(page.locator("[data-preview-policy]")).to_contain_text(f"{sum(expected)} of {cap} allowed")
        await expect(page.locator("[data-preview-adapt]")).to_be_disabled()
        async with page.expect_response(lambda response: "/context-preview/run" in response.url) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        assert len(requests) == 1
        body = parse_qs(requests[0].post_data)
        assert body["families"] == [family for family, limit in zip(families, expected, strict=True) if limit]
        assert {key: values for key, values in body.items() if key.startswith("limit_")} == {
            f"limit_{family}": [str(limit)] for family, limit in zip(families, expected, strict=True) if limit
        }


def test_preview_unknown_limit_browser_uses_authoritative_rejection(tmp_path):
    asyncio.run(_unknown_limit(tmp_path))


async def _unknown_limit(directory):
    async with signed_in_preview(
        directory, extra_env={"POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES": "1"}
    ) as (_client, page, expect, _scope, _second):
        # Simulate unavailable page metadata; the real Server still enforces its one-entry limit.
        async def unavailable_metadata(route):
            response = await route.fetch()
            await route.fulfill(
                response=response, body=(await response.text()).replace('data-max-entries="1"', 'data-max-entries=""')
            )

        await page.route("**/dashboard/context-preview?**", unavailable_metadata)
        await page.reload()
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-max-entries", "")
        await expect(page.locator("[data-preview-adapt]")).to_be_hidden()
        await expect(page.locator("[data-preview-policy-hint]")).to_be_hidden()
        requests = []
        page.on("request", lambda request: requests.append(request) if "/context-preview/run" in request.url else None)
        await page.locator('[name="query"]').fill(QUESTION)
        await page.locator('[name="limit_memory"]').select_option("2")
        async with page.expect_response(lambda response: "/context-preview/run" in response.url) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 422, await response.text()
        await expect(page.locator("[data-preview-error]")).to_be_visible()
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        assert len(requests) == 1
        await page.locator('[name="limit_memory"]').select_option("1")
        async with page.expect_response(lambda response: "/context-preview/run" in response.url) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        assert len(requests) == 2


def family_content(family: str, marker: str) -> dict[str, str]:
    if family == "experience":
        return {
            "situation": "How do we release this project?",
            "action": "Run the project release checks before publishing.",
            "outcome": "The project release is verified.",
            "lesson": marker,
        }
    if family == "profile":
        return {"content": marker}
    return {"title": "Project release conventions", "summary": marker, "detail": marker}


@pytest.mark.parametrize("family", ["experience", "profile", "topic-memory"])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_non_memory_preview_retrieves_and_opens_exact_historical_source(tmp_path, family, language):
    asyncio.run(_non_memory_history(tmp_path, family, language))


async def _non_memory_history(directory, family, language):
    async with signed_in_preview(directory) as (client, page, expect, scope, second):
        old_text = f"Project release archived {family} convention: require original evidence."
        new_text = f"Project release updated {family} convention: require current evidence."
        created = await client.post(
            f"/v1/scopes/{scope}/artifacts", json={"family": family, "content": family_content(family, old_text)}
        )
        assert created.status_code == 201, created.text
        artifact = created.json()["artifact_id"]
        artifact_url = f"/v1/scopes/{scope}/artifacts/{family}/{artifact}"
        preview_url = f"{client.base_url}/dashboard/context-preview?scope={scope}&lang={language}&period=30d&theme=dark"
        await page.goto(preview_url)
        await expect(page.locator("[data-preview-submit]")).to_be_enabled()
        requests = []
        page.on(
            "request",
            lambda request: (
                requests.append(request) if urlsplit(request.url).path.endswith("/context-preview/run") else None
            ),
        )
        await page.locator('[name="families"][value="memory"]').uncheck()
        await page.locator(f'[name="families"][value="{family}"]').check()
        await page.locator('[name="query"]').fill(QUESTION)
        assert requests == []
        async with page.expect_response(lambda response: "/context-preview/run" in response.url) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        result = await response.json()
        assert result["status"] == "ready", result
        assert old_text in result["content"]
        assert result["receipt_status"] == "available"
        selected = result["receipt"]["selected"]
        assert len(selected) == 1, selected
        address = selected[0]["artifact_address"]
        ref = address["artifact"]
        assert address["scope_id"] == scope
        assert ref == {"family": family, "artifact_id": artifact, "revision": created.json()["revision"]}
        assert len(requests) == 1
        body = parse_qs(requests[0].post_data)
        assert body["families"] == [family] and body[f"limit_{family}"] == ["1"]
        await copy_text(page, expect, result["content"])
        row = page.locator("[data-preview-selected] tbody tr")
        await expect(row).to_have_count(1)
        await expect(row.locator("td").nth(2)).to_have_text(str(ref["revision"]))
        link = row.locator("a")
        await expect(link).to_be_visible()
        href = await link.get_attribute("href")
        assert href is not None and href == result["selected_urls"][0]
        params = parse_qs(urlsplit(href).query)
        revision_key = "topic_revision" if family == "topic-memory" else "revision"
        assert params[revision_key] == [str(ref["revision"])]
        assert params["scope"] == [scope]
        assert params["lang"] == [language]
        assert params["period"] == ["30d"]
        assert params["theme"] == ["dark"]
        current = await client.get(artifact_url)
        changed = await client.put(
            artifact_url,
            headers={"If-Match": current.headers["etag"]},
            json={"content": family_content(family, new_text)},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["revision"] > ref["revision"]
        await link.click()
        reader = "#main .reading-heading h1" if family == "experience" else "#main article.document-body"
        await expect(page.locator(reader)).to_have_text(old_text)
        assert parse_qs(urlsplit(page.url).query)[revision_key] == [str(ref["revision"])]
        await page.reload()
        await expect(page.locator(reader)).to_have_text(old_text)
        current_params = {**params, revision_key: [str(changed.json()["revision"])]}
        await page.goto(f"{client.base_url}{urlsplit(href).path}?{urlencode(current_params, doseq=True)}")
        await expect(page.locator(reader)).to_have_text(new_text)
        assert len(requests) == 1  # Source navigation and reload never prepare again.
        await page.goto(preview_url)
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        await expect(page.locator('[name="query"]')).to_have_value("")
        await page.locator('[name="families"][value="memory"]').uncheck()
        await page.locator(f'[name="families"][value="{family}"]').check()
        await page.locator('[name="query"]').fill(QUESTION)
        async with page.expect_response(lambda response: "/context-preview/run" in response.url) as pending:
            await page.locator("[data-preview-submit]").click()
        response = await pending.value
        assert response.status == 200, await response.text()
        latest = await response.json()
        assert new_text in latest["content"] and old_text not in latest["content"]
        assert (
            latest["receipt"]["selected"][0]["artifact_address"]["artifact"]["revision"] == changed.json()["revision"]
        )
        await choose_scope(page, second)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", second)
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        await expect(page.locator('[name="query"]')).to_have_value("")
        await choose_scope(page, scope)
        await expect(page.locator("[data-context-preview]")).to_have_attribute("data-scope", scope)
        await expect(page.locator("[data-preview-result]")).to_be_hidden()
        assert len(requests) == 2
