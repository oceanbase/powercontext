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

"""End-to-end tests for Dashboard session-startup memory selection (#3606)."""

from __future__ import annotations

import asyncio
import html
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.routes import router as dashboard_router
from tests.e2e.test_access_control_regressions import _grant, _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

_ORIGIN = "http://test"
_ETAG_RE = re.compile(r'name="expected_etag" value="([^"]+)"')
_ACTION_RE = re.compile(r'name="action" value="([^"]+)"')


def _extract_form(page_html: str) -> tuple[str, str]:
    etag_match = _ETAG_RE.search(page_html)
    action_match = _ACTION_RE.search(page_html)
    assert etag_match is not None, "expected hidden expected_etag input"
    assert action_match is not None, "expected hidden action input"
    return html.unescape(etag_match.group(1)), action_match.group(1)


async def _bootstrap(client: httpx.AsyncClient, scope_id: str, event_id: str) -> dict[str, object]:
    response = await client.post(
        "/v1/context/bootstrap",
        json={
            "scope_id": scope_id,
            "enabled": True,
            "lifecycle": "startup",
            "integration": "codex",
            "event_id": event_id,
            "max_bytes": 4096,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _item_ids(payload: dict[str, Any]) -> list[str]:
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        if isinstance(item, dict):
            artifact = item.get("artifact")
            if isinstance(artifact, dict) and artifact.get("artifact_id") is not None:
                result.append(str(artifact["artifact_id"]))
    return result


def test_startup_selection_add_remove_conflict_permissions_and_bootstrap(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, api_client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            api_client.headers["Authorization"] = "Bearer admin"
            scope_id = await _scope(api_client)
            await _grant(api_client, scope_id, "reader", "scope.viewer")

            created = await api_client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "constraint", "text": "Run tests with `make test`."},
            )
            assert created.status_code == 200, created.text
            artifact_id = created.json()["records"][0]["artifact"]["artifact_id"]
            tags_path = f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/tags"

            initial_tags = await api_client.get(tags_path)
            assert initial_tags.status_code == 200
            put_tag = await api_client.put(
                tags_path,
                json={"tags": ["testing"]},
                headers={"If-Match": initial_tags.headers["ETag"]},
            )
            assert put_tag.status_code == 200, put_tag.text

            # 1. Before selection: bootstrap call 1 omits the memory.
            b1 = await _bootstrap(api_client, scope_id, "evt-before-001")
            assert artifact_id not in _item_ids(b1)

            # Signed-in Dashboard session (cookie only, no Authorization header on browser client).
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                # Cross-origin POST is rejected.
                csrf = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "1",
                        "expected_etag": put_tag.headers["ETag"],
                        "action": "add",
                    },
                    headers={"Origin": "http://evil.example"},
                )
                assert csrf.status_code == 403

                # View page: shows confirmation disclosure, ordinary tag, and candidate disclaimer.
                page = await browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
                )
                assert page.status_code == 200, page.text
                assert "Session startup context" in page.text
                assert "Add to session startup" in page.text
                assert "later revisions" in page.text
                assert "does not guarantee injection" in page.text
                assert "testing" in page.text
                etag_1, action_1 = _extract_form(page.text)
                assert action_1 == "add"

                # Cancel link is a safe GET and does not write tags.
                after_cancel = await api_client.get(tags_path)
                assert after_cancel.json()["tags"] == ["testing"]

                # Confirm add -> preserves ordinary tag, keeps revision 1, redirects with added status.
                added = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "1",
                        "expected_etag": etag_1,
                        "action": "add",
                        "lang": "en",
                        "note_state": "active",
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert added.status_code == 303
                assert "startup_result=added" in added.headers["location"]

                reloaded = await browser.get(added.headers["location"])
                assert reloaded.status_code == 200
                assert "Selected for session startup" in reloaded.text
                assert "Added to session startup" in reloaded.text
                assert "history.replaceState" in reloaded.text
                assert "testing" in reloaded.text
                etag_2, action_2 = _extract_form(reloaded.text)
                assert action_2 == "remove"

                verify_add = await api_client.get(tags_path)
                assert sorted(verify_add.json()["tags"]) == ["bootstrap-context", "testing"]
                head_after_add = await api_client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}")
                assert head_after_add.json()["revision"] == 1

                # 2. After adding tag: bootstrap call 2 includes the memory.
                b2 = await _bootstrap(api_client, scope_id, "evt-added-002")
                assert artifact_id in _item_ids(b2)

                # Conflicting update from a second window preserves the second window's tags.
                window2 = await api_client.put(
                    tags_path,
                    json={"tags": ["testing", "bootstrap-context", "from-window-2"]},
                    headers={"If-Match": verify_add.headers["ETag"]},
                )
                assert window2.status_code == 200, window2.text
                conflict = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "1",
                        "expected_etag": etag_2,
                        "action": "remove",
                        "lang": "en",
                        "note_state": "active",
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert conflict.status_code == 303
                assert "startup_result=conflict" in conflict.headers["location"]
                after_conflict = await api_client.get(tags_path)
                assert sorted(after_conflict.json()["tags"]) == ["bootstrap-context", "from-window-2", "testing"]

                # Reload with fresh ETag and remove -> removes ONLY bootstrap-context, preserves ordinary tags.
                fresh_page = await browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
                )
                etag_3, action_3 = _extract_form(fresh_page.text)
                assert action_3 == "remove"
                removed = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "1",
                        "expected_etag": etag_3,
                        "action": "remove",
                        "lang": "en",
                        "note_state": "active",
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert removed.status_code == 303
                assert "startup_result=removed" in removed.headers["location"]
                after_remove = await api_client.get(tags_path)
                assert sorted(after_remove.json()["tags"]) == ["from-window-2", "testing"]

                # 3. After removing tag: bootstrap call 3 omits the memory.
                b3 = await _bootstrap(api_client, scope_id, "evt-removed-003")
                assert artifact_id not in _item_ids(b3)

                # Historical revision cannot be edited after creating revision 2.
                head_now = await api_client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}")
                updated = await api_client.put(
                    f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}",
                    json={"content": {"kind": "constraint", "text": "Run tests with `make test` in CI."}},
                    headers={"If-Match": head_now.headers["ETag"]},
                )
                assert updated.status_code == 200, updated.text
                hist_page = await browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
                )
                assert hist_page.status_code == 200
                assert 'data-startup-status="not_eligible"' in hist_page.text
                assert "data-startup-submit" not in hist_page.text
                hist_post = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "1",
                        "expected_etag": after_remove.headers["ETag"],
                        "action": "add",
                        "lang": "en",
                        "note_state": "active",
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert "startup_result=not_active_current" in hist_post.headers["location"]

            # Read-only session sees status, has no edit form, and direct POST is forbidden.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "reader"},
            ) as reader_browser:
                ro_page = await reader_browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_id, "artifact": artifact_id, "revision": "2", "lang": "en"},
                )
                assert ro_page.status_code == 200
                assert "Read-only access" in ro_page.text
                assert "data-startup-submit" not in ro_page.text
                ro_post = await reader_browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope_id,
                        "artifact_id": artifact_id,
                        "revision": "2",
                        "expected_etag": after_remove.headers["ETag"],
                        "action": "add",
                        "lang": "en",
                        "note_state": "active",
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert "startup_result=forbidden" in ro_post.headers["location"]

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["drop_tag", "revise"])
@pytest.mark.parametrize("action", ["add", "remove"])
def test_startup_selection_detects_changes_before_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, change: str
) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            client.headers["Authorization"] = "Bearer admin"
            scope = await _scope(client)
            created = await client.post(
                "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Use make test."}
            )
            artifact = created.json()["records"][0]["artifact"]["artifact_id"]
            path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}"
            tags_path = f"{path}/tags"
            initial = ["testing"] if action == "add" else ["testing", "bootstrap-context"]
            seeded = await client.put(
                tags_path, json={"tags": initial}, headers={"If-Match": (await client.get(tags_path)).headers["etag"]}
            )
            assert seeded.status_code == 200
            original_send = DashboardAPI.send

            async def concurrent_edit(self, method, url, payload=None, headers=None):
                response = await original_send(self, method, url, payload, headers)
                if method == "PUT" and url == tags_path:
                    assert response.status_code == 200
                    if change == "drop_tag":
                        edited = await client.put(
                            tags_path,
                            json={"tags": ["bootstrap-context"] if action == "add" else []},
                            headers={"If-Match": response.headers["etag"]},
                        )
                    else:
                        edited = await client.put(
                            path,
                            json={"content": {"kind": "fact", "text": "Use make check."}},
                            headers={"If-Match": (await client.get(path)).headers["etag"]},
                        )
                    assert edited.status_code == 200
                return response

            monkeypatch.setattr(DashboardAPI, "send", concurrent_edit)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                result = await browser.post(
                    "/dashboard/notes/startup-selection",
                    data={
                        "scope": scope,
                        "artifact_id": artifact,
                        "revision": "1",
                        "expected_etag": seeded.headers["etag"],
                        "action": action,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert result.status_code == 303
                assert "startup_result=verify_failed" in result.headers["location"]

    asyncio.run(scenario())


def test_startup_selection_distinguishes_failed_tag_read(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, api_client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            api_client.headers["Authorization"] = "Bearer admin"
            scope_id = await _scope(api_client)
            created = await api_client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "fact", "text": "Use make test."},
            )
            artifact_id = created.json()["records"][0]["artifact"]["artifact_id"]

            original_send = DashboardAPI.send

            async def fail_tags(self, method, path, payload=None, headers=None):
                if path.endswith("/tags") and method == "GET":
                    return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
                return await original_send(self, method, path, payload, headers)

            monkeypatch.setattr(DashboardAPI, "send", fail_tags)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                page = await browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
                )
                assert page.status_code == 200
                assert 'data-startup-status="read_failed"' in page.text
                assert "does not mean unselected" in page.text
                assert "Add to session startup" not in page.text

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["picker", "processing", "history"])
def test_startup_controls_cleared_after_session_expiry(dashboard: TestClient, source: str) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Session expiry")["scope_id"]
    response = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "constraint", "text": "This project requires Python 3.11."},
    )
    assert response.status_code == 200
    artifact = response.json()["records"][0]["artifact"]["artifact_id"]
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            _route_dashboard_browser(page, dashboard)
            url = f"http://testserver/dashboard/notes?scope={scope}&artifact={artifact}&revision=1&lang=en"
            page.goto(url)
            buttons = page.locator("[data-startup-submit]")
            playwright.expect(buttons).to_have_count(2)
            if source == "history":
                page.locator('a.nav-link[href*="/dashboard/topics"]:visible').first.click()
                page.wait_for_url("**/dashboard/topics?*")
                page.locator('a.nav-link[href*="/dashboard/notes"]:visible').first.click()
                page.wait_for_url("**/dashboard/notes?*")
                playwright.expect(buttons).to_have_count(2)
                page.route("**/dashboard/topics?*", lambda route: route.fulfill(status=401))
                page.evaluate("history.back()")
            elif source == "processing":
                refresh = page.locator("[data-processing-refresh]")
                playwright.expect(refresh).to_be_enabled()
                page.route("**/dashboard/artifact-processing-status?*", lambda route: route.fulfill(status=401))
                refresh.click()
            else:
                page.route("**/dashboard/scope-options?*query=expired*", lambda route: route.fulfill(status=401))
                page.locator(".scope-picker .ts-control").click()
                page.locator(".scope-picker .dropdown-input").fill("expired")
            playwright.expect(buttons).to_have_count(0)
            playwright.expect(page.locator("[data-startup-selection] [name=expected_etag]")).to_have_count(0)
            playwright.expect(page.locator("[data-startup-selection] code")).to_have_count(0)
        finally:
            browser.close()


def test_startup_selection_handles_dashboard_html_session_swap() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "src/powercontext/server/dashboard/static/startup-selection.js"
    ).read_text(encoding="utf-8")
    assert "htmx:beforeSwap" in script
    assert "X-Dashboard-HTML" in script
    # The workspace template owns the dashboard login-page swap; this
    # listener must only clear stale startup controls.
    assert "detail.shouldSwap = false" not in script
    assert "detail.isError = false" not in script
    assert "clearSelection()" in script
