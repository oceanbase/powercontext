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

"""Live browser E2E tests for finding similar memories and comparing them side by side."""

from __future__ import annotations

import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_urlsafe
from typing import Any
from uuid import uuid4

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
from tests.e2e.server_startup import wait_for_server_startup
from tests.test_dashboard_profile_prompts import _launch_playwright_browser


@contextmanager
def _live_dashboard_server(tmp_path: Path) -> Iterator[tuple[str, str, httpx.Client]]:
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'dashboard-compare.db'}"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host, port = listener.getsockname()
    base_url = f"http://{host}:{port}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        wait_for_server_startup(server, thread)
        with httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=15.0) as client:
            yield base_url, token, client
    finally:
        server.should_exit = True
        thread.join(timeout=15.0)
        listener.close()


def _create_scope(client: httpx.Client, title: str) -> str:
    resp = client.post(
        "/v1/scopes",
        json={"title": title, "summary": f"Summary for {title}", "idempotency_key": uuid4().hex},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["scope_id"]


def _remember(client: httpx.Client, scope: str, text: str, *, kind: str = "constraint") -> dict[str, Any]:
    resp = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": kind, "text": text})
    assert resp.status_code == 200, resp.text
    return resp.json()["records"][0]


def _update(client: httpx.Client, scope: str, artifact_id: str, text: str, *, kind: str = "constraint") -> None:
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}"
    cur = client.get(path)
    assert cur.status_code == 200, cur.text
    upd = client.put(
        path,
        headers={"If-Match": cur.headers["etag"]},
        json={"content": {"kind": kind, "text": text}},
    )
    assert upd.status_code == 200, upd.text


def _login_browser(page: Any, base_url: str, token: str, destination: str) -> None:
    page.goto(f"{base_url}{destination}")
    page.locator('input[name="token"]').fill(token)
    with page.expect_navigation():
        page.locator('button[type="submit"]').click()
    page.locator("#notes-browser").wait_for(state="visible")


def _capture_dir() -> Path | None:
    raw = os.environ.get("POWERCONTEXT_COMPARE_SCREENSHOT_DIR")
    if not raw:
        return None
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _verify_zh_ui(
    playwright: Any,
    page: Any,
    base_url: str,
    scope_a: str,
    id_311: str,
    zh_peer_id: str,
    shots: Path | None,
) -> None:
    page.goto(f"{base_url}/dashboard/notes?scope={scope_a}&artifact={id_311}&revision=1&lang=zh")
    wide_zh = page.locator("#note-reading [data-memory-similar]")
    playwright.expect(wide_zh.locator("[data-similar-search]")).to_have_text("查找相似记忆")
    wide_zh.locator("[data-similar-search]").click()
    playwright.expect(wide_zh.locator("[data-similar-results]")).to_be_visible()
    zh_target = wide_zh.locator(f'[data-similar-candidate="{zh_peer_id}@1"] [data-compare-candidate]')
    if zh_target.count() == 0:
        zh_target = wide_zh.locator("[data-similar-candidate] [data-compare-candidate]").first
    zh_target.click()
    playwright.expect(wide_zh.locator(".memory-compare-table")).to_be_visible()
    assert "对比记忆正文" in (wide_zh.text_content() or "")
    if shots:
        page.screenshot(path=str(shots / "zh-compare-311-vs-312.png"), full_page=True)


def test_browser_similar_search_side_by_side_diff_exact_revision_and_retry(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    shots = _capture_dir()

    with _live_dashboard_server(tmp_path) as (base_url, token, client):
        scope_a = _create_scope(client, "Python Env Scope A")
        scope_b = _create_scope(client, "Python Env Scope B")

        text_311 = "Project requires Python 3.11 for CI builds.\n中文检查\uff1a依赖通过 uv 锁定\uff0c部署在杭州。"
        text_312 = "Project requires Python 3.12 for CI builds!\n中文检查\uff1a依赖通过 uv 锁定\uff0c部署在上海。"
        mem_311 = _remember(client, scope_a, text_311, kind="constraint")
        mem_312 = _remember(client, scope_a, text_312, kind="fact")
        mem_dup = _remember(client, scope_a, text_311, kind="constraint")
        # Add 4 more matching memories so total active peers > 5, proving max 5 display cap.
        for ver in ("3.10", "3.13", "3.14", "3.15"):
            _remember(client, scope_a, f"Project requires Python {ver} for CI builds.", kind="fact")
        foreign = _remember(client, scope_b, text_311, kind="constraint")

        id_311 = mem_311["artifact"]["artifact_id"]
        id_312 = mem_312["artifact"]["artifact_id"]
        id_dup = mem_dup["artifact"]["artifact_id"]
        id_foreign = foreign["artifact"]["artifact_id"]

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page_errors: list[Any] = []
                page.on("pageerror", lambda err: page_errors.append(err))

                similar_requests: list[str] = []
                page.on(
                    "request",
                    lambda req: similar_requests.append(req.url) if "/dashboard/notes/similar" in req.url else None,
                )

                dest_en = f"/dashboard/notes?scope={scope_a}&artifact={id_311}&revision=1&lang=en"
                _login_browser(page, base_url, token, dest_en)

                wide = page.locator("#note-reading [data-memory-similar]")
                playwright.expect(wide).to_be_visible()
                # Criterion 1: Zero automatic search on page load.
                assert similar_requests == []

                # Criterion 5: Simulated 503 failure -> distinct error + Retry recovery.
                failed_once = {"done": False}

                def fail_first_search(route: Any) -> None:
                    if not failed_once["done"]:
                        failed_once["done"] = True
                        route.fulfill(
                            status=503, content_type="application/json", body='{"error":{"code":"service_unavailable"}}'
                        )
                        return
                    route.continue_()

                page.route("**/dashboard/notes/similar**", fail_first_search)
                wide.locator("[data-similar-search]").click()
                playwright.expect(wide.locator('[data-similar-feedback] [role="alert"]')).to_be_visible()
                playwright.expect(wide.locator("[data-similar-retry]")).to_be_visible()

                # Retry succeeds with ONE bounded search.
                wide.locator("[data-similar-retry]").click()
                playwright.expect(wide.locator("[data-similar-results]")).to_be_visible()
                page.unroute("**/dashboard/notes/similar**")

                # Verify candidates: max 5, self excluded, foreign Scope excluded, exact revision links, exact lowercase IDs.
                items = wide.locator("[data-similar-candidate]")
                count = items.count()
                assert 2 <= count <= 5
                candidate_ids = [
                    wide.locator("[data-candidate-artifact-id]").nth(i).text_content() for i in range(count)
                ]
                assert id_311 not in candidate_ids
                assert id_foreign not in candidate_ids
                assert id_312 in candidate_ids
                assert id_dup in candidate_ids

                # Verify exact case preservation (text-transform: none) on candidate artifact IDs.
                cand_transform = wide.locator("[data-candidate-artifact-id]").first.evaluate(
                    "el => getComputedStyle(el).textTransform"
                )
                assert cand_transform == "none"

                # Verify exact revision link on candidate.
                href_312 = wide.locator(f'[data-similar-candidate="{id_312}@1"] [data-open-candidate]').get_attribute(
                    "href"
                )
                assert href_312 is not None
                assert f"scope={scope_a}" in href_312
                assert f"artifact={id_312}" in href_312
                assert "revision=1" in href_312

                if shots:
                    page.screenshot(path=str(shots / "en-suggestions.png"), full_page=True)

                # Criterion 4: Update mem_312 to rev 2 AFTER searching; comparing must still read exact rev 1!
                _update(client, scope_a, id_312, "Project requires Python 3.19 in revision 2.", kind="fact")

                wide.locator(f'[data-similar-candidate="{id_312}@1"] [data-compare-candidate]').click()
                compare = wide.locator("[data-similar-compare]")
                playwright.expect(compare.locator(".memory-compare-table")).to_be_visible()

                # Exact case preservation in table header (Tabler normally sets text-transform: uppercase on thead th!).
                header_ids = compare.locator("[data-compare-artifact-id]")
                playwright.expect(header_ids).to_have_count(2)
                assert header_ids.nth(0).text_content() == id_311
                assert header_ids.nth(1).text_content() == id_312
                for idx in range(2):
                    assert header_ids.nth(idx).evaluate("el => getComputedStyle(el).textTransform") == "none"

                # Non-color-only markers, <del>/<ins>, preserved version tokens, punctuation, line breaks, Chinese/Unicode.
                playwright.expect(compare.locator("del", has_text="3.11")).to_be_visible()
                playwright.expect(compare.locator("ins", has_text="3.12")).to_be_visible()
                playwright.expect(compare.locator("del", has_text="杭州")).to_be_visible()
                playwright.expect(compare.locator("ins", has_text="上海")).to_be_visible()
                assert "3.19" not in (compare.text_content() or "")
                assert compare.locator(".memory-diff-marker", has_text="-").count() >= 1
                assert compare.locator(".memory-diff-marker", has_text="+").count() >= 1
                playwright.expect(compare.locator('[data-compare-status="different"]')).to_be_visible()

                if shots:
                    page.screenshot(path=str(shots / "en-compare-311-vs-312.png"), full_page=True)

                # Close comparison leaves other detail actions usable.
                compare.locator("[data-compare-close]").click()
                playwright.expect(compare).to_be_hidden()
                identity_details = page.locator("#note-reading details.supporting-details").last
                identity_details.locator("summary").click()
                playwright.expect(identity_details).to_have_attribute("open", "")

                # Identical text comparison under different artifact ID.
                wide.locator(f'[data-similar-candidate="{id_dup}@1"] [data-compare-candidate]').click()
                playwright.expect(compare.locator('[data-compare-status="identical"]')).to_be_visible()
                assert "Texts are identical" in (compare.text_content() or "")
                if shots:
                    page.screenshot(path=str(shots / "en-compare-identical.png"), full_page=True)

                # Truncated query notice rendered visibly when API reports query_truncated=True.
                def force_truncated(route: Any) -> None:
                    resp = route.fetch()
                    data = resp.json()
                    data["query_truncated"] = True
                    data["query_limit"] = 8192
                    route.fulfill(response=resp, json=data)

                page.route("**/dashboard/notes/similar**", force_truncated)
                wide.locator("[data-similar-search]").click()
                playwright.expect(wide.locator("[data-similar-notice]")).to_be_visible()
                assert "8192" in (wide.locator("[data-similar-notice]").text_content() or "")
                page.unroute("**/dashboard/notes/similar**")

                # Unavailable revision reports cleanly without substituting another revision.
                page.route(
                    "**/dashboard/notes/compare**",
                    lambda route: route.fulfill(
                        status=404,
                        content_type="application/json",
                        body='{"error":{"code":"revision_unavailable","status":404}}',
                    ),
                )
                wide.locator("[data-similar-candidate] [data-compare-candidate]").first.click()
                playwright.expect(compare.locator('[role="alert"]')).to_be_visible()
                assert "no longer available" in (compare.text_content() or "")
                page.unroute("**/dashboard/notes/compare**")

                # Verify ZH UI cleanly renders Chinese copy & captures ZH screenshot.
                zh_peer = _remember(client, scope_a, text_312, kind="fact")
                _verify_zh_ui(playwright, page, base_url, scope_a, id_311, zh_peer["artifact"]["artifact_id"], shots)

                assert page_errors == []
            finally:
                browser.close()


def test_browser_access_loss_clears_both_layouts_external_refresh_and_history_back(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")

    with _live_dashboard_server(tmp_path) as (base_url, token, client):
        scope_a = _create_scope(client, "Lifecycle Scope A")
        scope_b = _create_scope(client, "Lifecycle Scope B")
        mem_a1 = _remember(client, scope_a, "Deployment target uses Python 3.11 runtime.")
        mem_a2 = _remember(client, scope_a, "Deployment target uses Python 3.12 runtime.")
        mem_b1 = _remember(client, scope_b, "Scope B memory for back navigation.")
        id_a1 = mem_a1["artifact"]["artifact_id"]
        id_a2 = mem_a2["artifact"]["artifact_id"]
        id_b1 = mem_b1["artifact"]["artifact_id"]

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                # 1. Dual Mounted Layouts (1000px <-> 1280px): 401 in narrow clears BOTH layouts!
                ctx1 = browser.new_context(viewport={"width": 1280, "height": 900})
                page = ctx1.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda err: errors.append(err))
                dest_a = f"/dashboard/notes?scope={scope_a}&artifact={id_a1}&revision=1&lang=en"
                _login_browser(page, base_url, token, dest_a)

                wide = page.locator("#note-reading [data-memory-similar]")
                narrow = page.locator("#memory-accordion [data-memory-similar]")

                # Populate wide layout (1280px) with suggestions + comparison.
                wide.locator("[data-similar-search]").click()
                playwright.expect(wide.locator("[data-similar-results]")).to_be_visible()
                wide.locator(f'[data-similar-candidate="{id_a2}@1"] [data-compare-candidate]').click()
                playwright.expect(wide.locator(".memory-compare-table")).to_be_visible()

                # Resize to narrow (1000px), populate narrow layout too, then expire session cookie and trigger 401.
                page.set_viewport_size({"width": 1000, "height": 900})
                playwright.expect(narrow).to_be_visible()
                narrow.locator("[data-similar-search]").click()
                playwright.expect(narrow.locator("[data-similar-results]")).to_be_visible()
                narrow.locator(f'[data-similar-candidate="{id_a2}@1"] [data-compare-candidate]').click()
                playwright.expect(narrow.locator(".memory-compare-table")).to_be_visible()

                ctx1.clear_cookies()
                narrow.locator("[data-similar-search]").click()
                playwright.expect(narrow.locator('[data-similar-feedback] [role="alert"]')).to_be_visible()
                assert narrow.locator("[data-similar-results]").inner_text() == ""
                assert narrow.locator("[data-similar-compare]").inner_text() == ""

                # Resize back to 1280px -> wide layout MUST also be completely cleared!
                page.set_viewport_size({"width": 1280, "height": 900})
                playwright.expect(wide).to_be_visible()
                assert wide.locator("[data-similar-results]").inner_text() == ""
                assert wide.locator("[data-similar-compare]").inner_text() == ""
                assert "3.12" not in (wide.text_content() or "")
                assert errors == []
                ctx1.close()

                # 2. External 401/403 from sibling Processing status refresh clears comparison & suggestions!
                ctx2 = browser.new_context(viewport={"width": 1280, "height": 900})
                page2 = ctx2.new_page()
                errors2: list[Any] = []
                page2.on("pageerror", lambda err: errors2.append(err))
                _login_browser(page2, base_url, token, dest_a)

                wide2 = page2.locator("#note-reading [data-memory-similar]")
                wide2.locator("[data-similar-search]").click()
                playwright.expect(wide2.locator("[data-similar-results]")).to_be_visible()
                wide2.locator(f'[data-similar-candidate="{id_a2}@1"] [data-compare-candidate]').click()
                playwright.expect(wide2.locator(".memory-compare-table")).to_be_visible()

                # Clear session cookie and click Refresh on Processing status -> 401 dispatches powercontext:access-denied.
                ctx2.clear_cookies()
                page2.locator("[data-processing-refresh]").click()
                playwright.expect(page2.locator("[data-processing-feedback]")).not_to_have_text("")
                playwright.expect(wide2.locator("[data-similar-results]")).to_be_hidden()
                playwright.expect(wide2.locator("[data-similar-compare]")).to_be_hidden()
                assert wide2.locator("[data-similar-results]").inner_text() == ""
                assert wide2.locator("[data-similar-compare]").inner_text() == ""
                assert errors2 == []
                ctx2.close()

                # 3. Browser Back from Scope A to Scope B after session expiry clears comparison & suggestions!
                ctx3 = browser.new_context(viewport={"width": 1280, "height": 900})
                page3 = ctx3.new_page()
                errors3: list[Any] = []
                page3.on("pageerror", lambda err: errors3.append(err))
                _login_browser(
                    page3, base_url, token, f"/dashboard/notes?scope={scope_b}&artifact={id_b1}&revision=1&lang=en"
                )

                # Navigate via HTMX boosted link from Scope B -> Scope A so HTMX owns the history entry.
                page3.evaluate(
                    """(href) => {
                        const a = document.createElement('a');
                        a.id = 'test-goto-scope-a';
                        a.href = href;
                        a.textContent = 'Go Scope A';
                        document.querySelector('#main').append(a);
                        htmx.process(a);
                    }""",
                    dest_a,
                )
                page3.locator("#test-goto-scope-a").click()
                page3.wait_for_url(f"**scope={scope_a}**")

                wide3 = page3.locator("#note-reading [data-memory-similar]")
                wide3.locator("[data-similar-search]").click()
                playwright.expect(wide3.locator("[data-similar-results]")).to_be_visible()
                wide3.locator(f'[data-similar-candidate="{id_a2}@1"] [data-compare-candidate]').click()
                playwright.expect(wide3.locator(".memory-compare-table")).to_be_visible()

                # Expire session cookie and press browser Back -> history cache miss returns 401!
                ctx3.clear_cookies()
                with page3.expect_response(lambda r: f"scope={scope_b}" in r.url and r.status == 401):
                    page3.go_back()

                # Even though HTMX leaves old DOM on 401 historyCacheMissLoadError, ALL mounted comparison panels MUST be empty!
                for idx in range(page3.locator("[data-memory-similar]").count()):
                    panel = page3.locator("[data-memory-similar]").nth(idx)
                    assert panel.locator("[data-similar-results]").inner_text() == ""
                    assert panel.locator("[data-similar-compare]").inner_text() == ""
                    assert "3.12" not in (panel.text_content() or "")
                assert errors3 == []
                ctx3.close()
            finally:
                browser.close()


def test_browser_scope_options_403_keeps_comparison_and_htmx_send_error_resets_state(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")

    with _live_dashboard_server(tmp_path) as (base_url, token, client):
        scope = _create_scope(client, "Scope Options Guard")
        mem_1 = _remember(client, scope, "Runtime needs Python 3.11.")
        mem_2 = _remember(client, scope, "Runtime needs Python 3.12.")
        id_1 = mem_1["artifact"]["artifact_id"]
        id_2 = mem_2["artifact"]["artifact_id"]

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda err: errors.append(err))
                dest = f"/dashboard/notes?scope={scope}&artifact={id_1}&revision=1&lang=en"
                _login_browser(page, base_url, token, dest)

                wide = page.locator("#note-reading [data-memory-similar]")
                wide.locator("[data-similar-search]").click()
                playwright.expect(wide.locator("[data-similar-results]")).to_be_visible()
                wide.locator(f'[data-similar-candidate="{id_2}@1"] [data-compare-candidate]').click()
                playwright.expect(wide.locator(".memory-compare-table")).to_be_visible()

                # 1. A 403 from /dashboard/scope-options (missing server.observe) must NOT wipe valid Scope comparison.
                page.route(
                    "**/dashboard/scope-options**",
                    lambda route: route.fulfill(
                        status=403, content_type="application/json", body='{"error":{"code":"forbidden"}}'
                    ),
                )
                with page.expect_response(lambda r: "/dashboard/scope-options" in r.url and r.status == 403):
                    page.locator(".ts-control").click()
                    dropdown_input = page.locator(".dropdown-input")
                    dropdown_input.wait_for(state="visible")
                    dropdown_input.fill("z")
                playwright.expect(wide.locator("[data-similar-results]")).to_be_visible()
                playwright.expect(wide.locator(".memory-compare-table")).to_be_visible()
                page.unroute("**/dashboard/scope-options**")

                # 2. A 401 from /dashboard/scope-options (session expired) MUST clear comparison and suggestions.
                page.route(
                    "**/dashboard/scope-options**",
                    lambda route: route.fulfill(
                        status=401, content_type="application/json", body='{"error":{"code":"unauthorized"}}'
                    ),
                )
                with page.expect_response(lambda r: "/dashboard/scope-options" in r.url and r.status == 401):
                    dropdown_input.fill("zx")
                playwright.expect(wide.locator("[data-similar-results]")).to_be_hidden()
                playwright.expect(wide.locator("[data-similar-compare]")).to_be_hidden()
                page.unroute("**/dashboard/scope-options**")

                # 3. htmx:sendError during an active search must reset button disabled, aria-busy, and loading feedback.
                held_routes: list[Any] = []
                page.route("**/dashboard/notes/similar**", lambda route: held_routes.append(route))
                wide.locator("[data-similar-search]").click()
                playwright.expect(wide.locator("[data-similar-search]")).to_be_disabled()
                playwright.expect(wide).to_have_attribute("aria-busy", "true")

                page.evaluate(
                    """() => {
                        const target = document.querySelector('#workspace');
                        document.dispatchEvent(new CustomEvent('htmx:sendError', { detail: { target } }));
                    }"""
                )
                playwright.expect(wide.locator("[data-similar-search]")).to_be_enabled()
                playwright.expect(wide).not_to_have_attribute("aria-busy", "true")
                playwright.expect(wide.locator("[data-similar-feedback]")).to_be_hidden()
                for route in held_routes:
                    route.abort()
                page.unroute("**/dashboard/notes/similar**")

                assert errors == []
                context.close()
            finally:
                browser.close()


def test_browser_narrow_390px_compare_headers_fit_full_artifact_ids(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    shots = _capture_dir()

    with _live_dashboard_server(tmp_path) as (base_url, token, client):
        scope = _create_scope(client, "Narrow Phone Compare")
        mem_1 = _remember(client, scope, "Project requires Python 3.11 for CI builds.", kind="constraint")
        mem_2 = _remember(client, scope, "Project requires Python 3.12 for CI builds.", kind="fact")
        id_1 = mem_1["artifact"]["artifact_id"]
        id_2 = mem_2["artifact"]["artifact_id"]
        assert id_1.startswith("art_") and len(id_1) == 36
        assert id_2.startswith("art_") and len(id_2) == 36

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                page = context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda err: errors.append(err))

                dest = f"/dashboard/notes?scope={scope}&artifact={id_1}&revision=1&lang=en"
                _login_browser(page, base_url, token, dest)

                narrow = page.locator("#memory-accordion [data-memory-similar]")
                playwright.expect(narrow).to_be_visible()
                narrow.locator("[data-similar-search]").click()
                playwright.expect(narrow.locator("[data-similar-results]")).to_be_visible()
                narrow.locator(f'[data-similar-candidate="{id_2}@1"] [data-compare-candidate]').click()

                table = narrow.locator(".memory-compare-table")
                playwright.expect(table).to_be_visible()

                header_ids = table.locator("thead th .memory-compare-id")
                playwright.expect(header_ids).to_have_count(2)
                playwright.expect(header_ids.nth(0)).to_be_visible()
                playwright.expect(header_ids.nth(1)).to_be_visible()
                assert header_ids.nth(0).text_content() == id_1
                assert header_ids.nth(1).text_content() == id_2

                boxes = table.evaluate(
                    """(tbl) => {
                        const ths = Array.from(tbl.querySelectorAll('thead th'));
                        const ids = Array.from(tbl.querySelectorAll('thead th .memory-compare-id'));
                        const rect = (el) => {
                            const r = el.getBoundingClientRect();
                            return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
                        };
                        return {
                            leftTh: rect(ths[0]),
                            rightTh: rect(ths[1]),
                            leftId: rect(ids[0]),
                            rightId: rect(ids[1]),
                            leftWhiteSpace: getComputedStyle(ids[0]).whiteSpace,
                            rightWhiteSpace: getComputedStyle(ids[1]).whiteSpace,
                            leftTransform: getComputedStyle(ids[0]).textTransform,
                            rightTransform: getComputedStyle(ids[1]).textTransform,
                        };
                    }"""
                )

                assert boxes["leftWhiteSpace"] == "normal", boxes
                assert boxes["rightWhiteSpace"] == "normal", boxes
                assert boxes["leftTransform"] == "none", boxes
                assert boxes["rightTransform"] == "none", boxes
                assert boxes["leftId"]["left"] >= boxes["leftTh"]["left"] - 0.5, boxes
                assert boxes["leftId"]["right"] <= boxes["leftTh"]["right"] + 0.5, boxes
                assert boxes["rightId"]["left"] >= boxes["rightTh"]["left"] - 0.5, boxes
                assert boxes["rightId"]["right"] <= boxes["rightTh"]["right"] + 0.5, boxes
                assert boxes["leftId"]["right"] <= boxes["rightId"]["left"] + 0.5, boxes

                if shots:
                    table.scroll_into_view_if_needed()
                    page.screenshot(path=str(shots / "narrow-390.png"), full_page=True)

                assert errors == []
                context.close()
            finally:
                browser.close()
