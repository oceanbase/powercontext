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

"""Browser E2E tests for Dashboard Skill package preview, verified download, and HTMX history invariants."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import sqlite3
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_urlsafe
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser
from tests.test_dashboard_skill_package import build_skill_zip, publish_skill_package


@contextmanager
def _live_enforced_dashboard(
    tmp_path: Path,
    token: str,
    *,
    wrap_app: Callable[[Any], Any] | None = None,
) -> Iterator[tuple[str, httpx.Client]]:
    """Run an enforced Dashboard server on localhost so real HttpOnly cookies and history back/forward work."""

    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'live-skill-dashboard.db'}"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    asgi_app = wrap_app(app) if wrap_app is not None else app
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(64)
    config = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15.0
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn server failed to start"
        time.sleep(0.05)
    base_url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"}) as api_client:
            yield base_url, api_client
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
        sock.close()


def _screenshot_dir() -> Path | None:
    raw = os.environ.get("POWERCONTEXT_SKILL_PACKAGE_SCREENSHOTS")
    if not raw:
        return None
    target = Path(raw)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _maybe_screenshot(page: Any, name: str) -> None:
    directory = _screenshot_dir()
    if directory is None:
        return
    page.screenshot(path=str(directory / name), full_page=True)


def test_skill_package_preview_revision_race_download_tamper_errors_and_scope_clear(
    dashboard: TestClient,
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope_a = create_scope(dashboard, "Release Engineering")["scope_id"]
    scope_b = create_scope(dashboard, "Platform Operations")["scope_id"]

    r1_zip = build_skill_zip(
        name="release-verification",
        description="Verify release artifacts before rollout",
        instructions="Check the release checklist and references before shipping.",
        extra_files={
            "references/发布说明/检查清单.md": ("# 发布检查清单\n确认所有检查通过。\n".encode(), 0o100644),
            "references/runbook.md": (b"Runbook v1 steps.\n", 0o100644),
            "assets/配置模板.json": (b'{"env":"staging"}\n', 0o100644),
        },
    )
    r2_zip = build_skill_zip(
        name="release-verification",
        description="Verify release artifacts with automated script",
        instructions="Inspect the script metadata and runbook before rollout.",
        extra_files={
            "references/发布说明/检查清单.md": ("# 发布检查清单 v2\n包含脚本校验。\n".encode(), 0o100644),
            "scripts/部署/检查脚本.sh": (b"#!/bin/sh\necho verify-release\n", 0o100755),
        },
    )
    r1 = publish_skill_package(dashboard, scope_a, r1_zip, reason="Initial release checklist package")
    r2 = publish_skill_package(dashboard, scope_a, r2_zip, target=r1, reason="Add deployment verification script")

    # Seed an instruction-only legacy skill as well.
    legacy = {
        "name": "legacy-manual-review",
        "description": "Legacy manual release review",
        "instructions": "Review the release notes manually.",
        "validation": ["Release notes reviewed"],
    }
    legacy_created = dashboard.post(f"/v1/scopes/{scope_a}/artifacts", json={"family": "skill", "content": legacy})
    assert legacy_created.status_code == 201, legacy_created.text
    legacy_id = legacy_created.json()["artifact_id"]
    database = Path(str(cast(Any, dashboard.app).state.application.primary_database.engine.url.database))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE pc_artifacts SET content = ? WHERE scope_id = ? AND family = 'skill' AND artifact_id = ? "
            "AND revision = 1",
            (json.dumps(legacy).encode(), scope_a, legacy_id),
        )

    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
            page = context.new_page()
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))

            mode: dict[str, Any] = {"delay_r2_manifest": False, "tamper_digest": False, "manifest_status": None}

            def serve(route: Any) -> None:
                request = route.request
                url = request.url
                if "/dashboard/skill-package/manifest?" in url:
                    if mode["manifest_status"] is not None:
                        status_code = mode["manifest_status"]
                        route.fulfill(
                            status=status_code,
                            headers={"content-type": "application/json", "cache-control": "no-store"},
                            body=json.dumps({"error": {"code": f"err_{status_code}"}}).encode(),
                        )
                        return
                    if mode["delay_r2_manifest"] and "revision=2" in url:
                        time.sleep(0.5)
                req_headers = {
                    key: value
                    for key, value in request.headers.items()
                    if key.lower() not in {"host", "content-length"}
                }
                response = dashboard.request(
                    request.method,
                    url,
                    content=request.post_data_buffer,
                    headers=req_headers,
                )
                body = response.content
                headers = {
                    key: value
                    for key, value in response.headers.items()
                    if key.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
                }
                if (
                    "/dashboard/skill-package/manifest?" in url
                    and mode["tamper_digest"]
                    and response.status_code == 200
                ):
                    payload = json.loads(body.decode("utf-8"))
                    payload["package"]["archive_digest"] = "0" * 64
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                route.fulfill(status=response.status_code, headers=headers, body=body)

            page.route("http://testserver/**", serve)

            # 1. Open r2 in EN: verify grouped nested Unicode paths, executable script badge, metrics.
            page.goto(
                f"http://testserver/dashboard/skill?scope={scope_a}&artifact={r2['artifact_id']}&revision=2&lang=en"
            )
            card = page.locator("[data-skill-package]")
            playwright.expect(card.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 2")
            playwright.expect(card.locator('[data-skill-package-metric="file-count"]')).to_contain_text("3")
            playwright.expect(card.locator('[data-skill-package-group="."]')).to_be_visible()
            playwright.expect(card.locator('[data-skill-package-group="references/发布说明/"]')).to_be_visible()
            playwright.expect(card.locator('[data-skill-package-group="scripts/部署/"]')).to_be_visible()
            script_row = card.locator('tr[data-file-path="scripts/部署/检查脚本.sh"]')
            playwright.expect(script_row).to_have_attribute("data-file-category", "scripts")
            playwright.expect(script_row).to_have_attribute("data-file-executable", "true")
            playwright.expect(script_row).to_contain_text(CATALOGS["en"]["skill_package_executable_yes"])
            ref_row = card.locator('tr[data-file-path="references/发布说明/检查清单.md"]')
            playwright.expect(ref_row).to_have_attribute("data-file-category", "references")
            playwright.expect(ref_row).to_have_attribute("data-file-executable", "false")
            _maybe_screenshot(page, "en-r2-preview.png")

            # 2. Switch to ZH on r2 and verify bilingual rendering & screenshot.
            page.goto(
                f"http://testserver/dashboard/skill?scope={scope_a}&artifact={r2['artifact_id']}&revision=2&lang=zh"
            )
            playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("版本 2")
            playwright.expect(page.locator('tr[data-file-path="scripts/部署/检查脚本.sh"]')).to_contain_text(
                CATALOGS["zh"]["skill_package_executable_yes"]
            )
            _maybe_screenshot(page, "zh-r2-preview.png")

            # 3. Race test: delay r2 manifest, open r2, immediately click Revision 1 in revision history.
            # Late r2 response must NOT overwrite r1; downloading r1 saves release-verification-r1.zip without r2 script.
            mode["delay_r2_manifest"] = True
            page.goto(
                f"http://testserver/dashboard/skill?scope={scope_a}&artifact={r2['artifact_id']}&revision=2&lang=en",
                wait_until="domcontentloaded",
            )
            page.locator("#revision-history a.btn", has_text="Revision 1").first.click()
            page.wait_for_url("**/dashboard/skill?**revision=1**")
            playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 1")
            # Wait longer than the delayed r2 manifest to prove the late response did not overwrite r1.
            page.wait_for_timeout(700)
            mode["delay_r2_manifest"] = False
            playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 1")
            playwright.expect(page.locator('tr[data-file-path="assets/配置模板.json"]')).to_have_attribute(
                "data-file-category", "other"
            )
            playwright.expect(page.locator('tr[data-file-path="scripts/部署/检查脚本.sh"]')).to_have_count(0)
            _maybe_screenshot(page, "en-r1-preview.png")

            # Verify exact r1 ZIP download & SHA-256 verification (even on non-secure http://testserver).
            with page.expect_download() as download_info:
                page.locator("[data-skill-package-download]").click()
            download = download_info.value
            assert download.suggested_filename == "release-verification-r1.zip"
            downloaded_bytes = Path(download.path()).read_bytes()
            expected_manifest_r1 = dashboard.get(
                "/dashboard/skill-package/manifest",
                params={"scope": scope_a, "artifact": r1["artifact_id"], "revision": "1"},
            ).json()
            assert len(downloaded_bytes) == expected_manifest_r1["package"]["archive_size"]
            assert hashlib.sha256(downloaded_bytes).hexdigest() == expected_manifest_r1["package"]["archive_digest"]
            with zipfile.ZipFile(io.BytesIO(downloaded_bytes), "r") as zf:
                assert set(zf.namelist()) == {
                    "SKILL.md",
                    "assets/配置模板.json",
                    "references/runbook.md",
                    "references/发布说明/检查清单.md",
                }
                assert "scripts/部署/检查脚本.sh" not in zf.namelist()
            playwright.expect(page.locator("[data-skill-package-feedback]")).to_contain_text(
                "release-verification-r1.zip"
            )

            # 4. Tampered digest blocks download and surfaces clear integrity error.
            mode["tamper_digest"] = True
            page.goto(
                f"http://testserver/dashboard/skill?scope={scope_a}&artifact={r1['artifact_id']}&revision=1&lang=en"
            )
            playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()
            downloads_triggered: list[Any] = []
            page.on("download", lambda item: downloads_triggered.append(item))
            page.locator("[data-skill-package-download]").click()
            playwright.expect(page.locator('[data-skill-package-error="integrity"]')).to_be_visible()
            playwright.expect(page.locator('[data-skill-package-error="integrity"]')).to_contain_text(
                CATALOGS["en"]["skill_package_integrity_failed"]
            )
            assert downloads_triggered == []
            _maybe_screenshot(page, "en-tampered-digest-error.png")
            mode["tamper_digest"] = False

            # 5. Instruction-only revision stays readable with clear explanation and no download button.
            page.goto(f"http://testserver/dashboard/skill?scope={scope_a}&artifact={legacy_id}&revision=1&lang=en")
            playwright.expect(page.locator("[data-skill-package-instruction-only]")).to_contain_text(
                CATALOGS["en"]["skill_package_instruction_only"]
            )
            playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
            playwright.expect(page.locator(".reading-body")).to_contain_text("Review the release notes manually.")
            _maybe_screenshot(page, "en-instruction-only.png")

            # 6. Distinct 401 / 403 / 404 / 503 errors + retry recovery.
            for status_code, expected_code, label_key in (
                (401, "unauthorized", "skill_package_error_401"),
                (403, "forbidden", "skill_package_error_403"),
                (404, "not_found", "skill_package_error_404"),
                (503, "transfer", "skill_package_error_transfer"),
            ):
                mode["manifest_status"] = status_code
                page.goto(
                    f"http://testserver/dashboard/skill?scope={scope_a}&artifact={r1['artifact_id']}&revision=1&lang=en"
                )
                error_box = page.locator(f'[data-skill-package-error="{expected_code}"]')
                playwright.expect(error_box).to_be_visible()
                playwright.expect(error_box).to_contain_text(CATALOGS["en"][label_key])
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)

            # Retry after 503 recovers cleanly.
            mode["manifest_status"] = None
            page.locator("[data-skill-package-retry]").click()
            playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()
            playwright.expect(page.locator('tr[data-file-path="references/runbook.md"]')).to_be_visible()

            # 7. Scope switch clears old package data immediately.
            page.locator(".scope-picker .ts-control").click()
            search = page.locator(".scope-picker .dropdown-input")
            search.fill("Platform Operations")
            option = page.locator(f'.scope-picker .option[data-value="{scope_b}"]')
            option.wait_for(state="visible")
            option.click()
            page.wait_for_url(f"**scope={scope_b}**")
            playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
            playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)

            assert errors == []
        finally:
            browser.close()


def test_browser_history_back_failure_401_and_503_clears_old_revision_and_download(tmp_path: Path) -> None:
    """Verify the critical HTMX htmx:historyCacheMiss invariant on real session expiry (401) and 503."""

    playwright = pytest.importorskip("playwright.sync_api")
    token = token_urlsafe(24)

    with _live_enforced_dashboard(tmp_path, token) as (base_url, api_client):
        scope = api_client.post(
            "/v1/scopes",
            json={"title": "History Invariant Scope", "summary": "History back/forward", "idempotency_key": "hist"},
        ).json()["scope_id"]
        r1 = publish_skill_package(
            api_client,
            scope,
            build_skill_zip(
                name="deploy-guard",
                instructions="Revision 1 instructions.",
                extra_files={"references/r1-only.md": (b"R1 only file\n", 0o100644)},
            ),
            reason="Rev 1",
        )
        r2 = publish_skill_package(
            api_client,
            scope,
            build_skill_zip(
                name="deploy-guard",
                instructions="Revision 2 instructions.",
                extra_files={"scripts/r2-only.sh": (b"#!/bin/sh\necho r2\n", 0o100755)},
            ),
            target=r1,
            reason="Rev 2",
        )
        r2_url = f"{base_url}/dashboard/skill?scope={scope}&artifact={r2['artifact_id']}&revision=2&lang=en"

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
                page = context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))

                # Sign in through the real Dashboard login form to obtain the HttpOnly session cookie.
                page.goto(r2_url)
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                playwright.expect(page.locator('tr[data-file-path="scripts/r2-only.sh"]')).to_be_visible()

                # Navigate via HTMX revision history link from r2 -> r1.
                page.locator("#revision-history a.btn", has_text="Revision 1").first.click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('tr[data-file-path="references/r1-only.md"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_contain_text(
                    "Revision 1", ignore_case=True
                )

                # Case A: Expire/clear the real session cookie -> Browser Back triggers htmx:historyCacheMiss -> HTTP 401.
                context.clear_cookies()
                page.go_back()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                # Old r1 file list and download button MUST be immediately gone and stay gone.
                playwright.expect(page.locator('tr[data-file-path="references/r1-only.md"]')).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                unauth_alert = page.locator('[data-skill-package-error="unauthorized"]')
                playwright.expect(unauth_alert).to_be_visible()
                sign_in_link = unauth_alert.locator("a", has_text=CATALOGS["en"]["login"])
                playwright.expect(sign_in_link).to_be_visible()
                _maybe_screenshot(page, "en-history-back-401-cleared.png")

                # Clicking the Sign-in link takes us to login and back to r2 cleanly.
                sign_in_link.click()
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                playwright.expect(page.locator('tr[data-file-path="scripts/r2-only.sh"]')).to_be_visible()

                # Case B: Navigate r2 -> r1, simulate 503 on history restore of r2 -> Browser Back.
                page.locator("#revision-history a.btn", has_text="Revision 1").first.click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('tr[data-file-path="references/r1-only.md"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()

                fail_r2 = {"active": True}

                def fail_history_503(route: Any) -> None:
                    if fail_r2["active"] and "revision=2" in route.request.url:
                        route.fulfill(status=503, content_type="text/plain", body="Service Unavailable")
                        return
                    route.continue_()

                page.route(f"{base_url}/dashboard/skill**", fail_history_503)
                page.go_back()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                # Old r1 file list and download button MUST be gone; reload link must be offered without reactivating r1.
                playwright.expect(page.locator('tr[data-file-path="references/r1-only.md"]')).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                transfer_alert = page.locator('[data-skill-package-error="transfer"]')
                playwright.expect(transfer_alert).to_be_visible()
                reload_link = transfer_alert.locator("a", has_text=CATALOGS["en"]["skill_package_reload"])
                playwright.expect(reload_link).to_be_visible()

                # Recover from 503 via the reload link -> r2 loads cleanly.
                fail_r2["active"] = False
                reload_link.click()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                playwright.expect(page.locator('tr[data-file-path="scripts/r2-only.sh"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()

                assert errors == []
            finally:
                browser.close()


def test_out_of_order_history_back_then_forward_cannot_overwrite_revision_or_download(tmp_path: Path) -> None:
    """Cancelling a held Back history restore prevents late r2 HTML from overwriting Forward's r1 view & ZIP."""

    playwright = pytest.importorskip("playwright.sync_api")
    token = token_urlsafe(24)
    hold_r2_history = threading.Event()
    r2_history_arrived = threading.Event()
    release_r2_history = threading.Event()

    def wrap_with_history_gate(inner: Any) -> Any:
        async def gated_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] == "http" and scope.get("path") == "/dashboard/skill" and hold_r2_history.is_set():
                headers = dict(scope.get("headers") or ())
                query = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                if headers.get(b"hx-history-restore-request") == b"true" and query.get("revision") == ["2"]:
                    r2_history_arrived.set()
                    await asyncio.to_thread(release_r2_history.wait)
            await inner(scope, receive, send)

        return gated_asgi

    with _live_enforced_dashboard(tmp_path, token, wrap_app=wrap_with_history_gate) as (base_url, api_client):
        scope = api_client.post(
            "/v1/scopes",
            json={"title": "Out of Order History", "summary": "Back/Forward race", "idempotency_key": "oof-hist"},
        ).json()["scope_id"]
        r1 = publish_skill_package(
            api_client,
            scope,
            build_skill_zip(
                name="release-check",
                instructions="Revision 1 instructions.",
                extra_files={"references/runbook.md": (b"R1 runbook\n", 0o100644)},
            ),
            reason="Initial r1 package (2 files)",
        )
        r2 = publish_skill_package(
            api_client,
            scope,
            build_skill_zip(
                name="release-check",
                instructions="Revision 2 instructions with new script.",
                extra_files={
                    "references/runbook.md": (b"R2 runbook\n", 0o100644),
                    "references/checklist.md": (b"R2 checklist\n", 0o100644),
                    "scripts/deploy-new.sh": (b"#!/bin/sh\necho r2-new-script\n", 0o100755),
                },
            ),
            target=r1,
            reason="Updated r2 package (4 files with script)",
        )
        expected_r1_manifest = api_client.get(
            "/dashboard/skill-package/manifest",
            params={"scope": scope, "artifact": r1["artifact_id"], "revision": "1"},
        ).json()
        r2_url = f"{base_url}/dashboard/skill?scope={scope}&artifact={r2['artifact_id']}&revision=2&lang=en"

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
                page = context.new_page()
                errors: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))

                # Sign in and open r2 (4 files including scripts/deploy-new.sh).
                page.goto(r2_url)
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                playwright.expect(page.locator('[data-skill-package-metric="file-count"]')).to_contain_text("4")
                playwright.expect(page.locator('tr[data-file-path="scripts/deploy-new.sh"]')).to_be_visible()

                # Select r1 (2 files).
                page.locator("#revision-history a.btn", has_text="Revision 1").first.click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 1")
                playwright.expect(page.locator('[data-skill-package-metric="file-count"]')).to_contain_text("2")

                # Press Back while holding the /dashboard/skill history response for r2.
                hold_r2_history.set()
                page.go_back()
                page.wait_for_url("**/dashboard/skill?**revision=2**")
                assert r2_history_arrived.wait(timeout=5.0), "Back history restore request for r2 did not arrive"

                # Press Forward to r1 and wait for r1's 2-file manifest to render.
                page.go_forward()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 1")
                playwright.expect(page.locator('[data-skill-package-metric="file-count"]')).to_contain_text("2")
                playwright.expect(page.locator('tr[data-file-path="references/runbook.md"]')).to_be_visible()

                # Release the delayed r2 response and allow any late response handling to settle.
                release_r2_history.set()
                page.wait_for_timeout(400)

                # URL, manifest card, and file list must ALL still belong to r1 (never overwritten by r2).
                assert parse_qs(urlsplit(page.url).query)["revision"] == ["1"]
                playwright.expect(page.locator('[data-skill-package-metric="revision"]')).to_contain_text("Revision 1")
                playwright.expect(page.locator('[data-skill-package-metric="file-count"]')).to_contain_text("2")
                playwright.expect(page.locator('tr[data-file-path="scripts/deploy-new.sh"]')).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_contain_text(
                    "revision 1", ignore_case=True
                )

                # Clicking Download must save release-check-r1.zip with exact r1 bytes and contents (no r2 script).
                with page.expect_download() as download_info:
                    page.locator("[data-skill-package-download]").click()
                download = download_info.value
                assert download.suggested_filename == "release-check-r1.zip"
                downloaded_bytes = Path(download.path()).read_bytes()
                assert len(downloaded_bytes) == expected_r1_manifest["package"]["archive_size"]
                assert hashlib.sha256(downloaded_bytes).hexdigest() == expected_r1_manifest["package"]["archive_digest"]
                with zipfile.ZipFile(io.BytesIO(downloaded_bytes), "r") as zf:
                    assert set(zf.namelist()) == {"SKILL.md", "references/runbook.md"}
                    assert "scripts/deploy-new.sh" not in zf.namelist()

                assert errors == []
            finally:
                release_r2_history.set()
                browser.close()


def _download_gate_wrapper(
    hold_download: threading.Event,
    download_arrived: threading.Event,
    release_download: threading.Event,
) -> Callable[[Any], Any]:
    def wrap_with_download_gate(inner: Any) -> Any:
        async def gated_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
            if (
                scope["type"] == "http"
                and scope.get("path") == "/dashboard/skill-package/download"
                and hold_download.is_set()
            ):
                download_arrived.set()
                await asyncio.to_thread(release_download.wait)
            await inner(scope, receive, send)

        return gated_asgi

    return wrap_with_download_gate


def test_scope_picker_401_clears_card_and_cancels_pending_download_while_503_keeps_card_intact(
    tmp_path: Path,
) -> None:
    """Scope discovery 503 preserves the package card; real session 401 clears it and aborts in-flight downloads."""

    playwright = pytest.importorskip("playwright.sync_api")
    token = token_urlsafe(24)
    hold_download = threading.Event()
    download_arrived = threading.Event()
    release_download = threading.Event()

    with _live_enforced_dashboard(
        tmp_path,
        token,
        wrap_app=_download_gate_wrapper(hold_download, download_arrived, release_download),
    ) as (base_url, api_client):
        scope = api_client.post(
            "/v1/scopes",
            json={"title": "Session Expiry Scope", "summary": "Scope picker 401", "idempotency_key": "exp-scope"},
        ).json()["scope_id"]
        skill_ref = publish_skill_package(
            api_client,
            scope,
            build_skill_zip(
                name="deploy-guard",
                instructions="Inspect scripts before deploying.",
                extra_files={
                    "references/runbook.md": (b"Runbook steps\n", 0o100644),
                    "scripts/deploy-verify.sh": (b"#!/bin/sh\necho verify\n", 0o100755),
                },
            ),
            reason="Packaged skill with executable script",
        )
        skill_url = f"{base_url}/dashboard/skill?scope={scope}&artifact={skill_ref['artifact_id']}&revision=1&lang=en"

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
                page = context.new_page()
                errors: list[Any] = []
                downloads_triggered: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))
                page.on("download", lambda item: downloads_triggered.append(item))

                # Sign in via the real Dashboard login form and open the packaged Skill.
                page.goto(skill_url)
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('tr[data-file-path="scripts/deploy-verify.sh"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-digest]")).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()

                # 1. Transient 503 on /dashboard/scope-options must NOT clear the package card.
                fail_scope_503 = {"active": True}

                def scope_503_once(route: Any) -> None:
                    if fail_scope_503["active"] and "Transient" in route.request.url:
                        route.fulfill(
                            status=503,
                            headers={"content-type": "application/json", "cache-control": "no-store"},
                            body=json.dumps({"error": {"code": "service_unavailable"}}).encode(),
                        )
                        return
                    route.continue_()

                page.route(f"{base_url}/dashboard/scope-options**", scope_503_once)
                page.locator(".scope-picker .ts-control").click()
                search = page.locator(".scope-picker .dropdown-input")
                with page.expect_response(lambda resp: "/dashboard/scope-options" in resp.url and resp.status == 503):
                    search.fill("Transient")
                playwright.expect(page.locator("[data-scope-error]")).to_be_visible()
                playwright.expect(page.locator('tr[data-file-path="scripts/deploy-verify.sh"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-digest]")).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()
                playwright.expect(page.locator('[data-skill-package-error="unauthorized"]')).to_have_count(0)
                fail_scope_503["active"] = False
                page.unroute(f"{base_url}/dashboard/scope-options**", scope_503_once)

                # 2. Start a ZIP download (held in flight), clear session cookie, then search Scope picker -> real 401.
                hold_download.set()
                page.locator("[data-skill-package-download]").click()
                assert download_arrived.wait(timeout=5.0), "In-flight package download did not reach server"

                context.clear_cookies()
                page.locator(".scope-picker .ts-control").click()
                with page.expect_response(lambda resp: "/dashboard/scope-options" in resp.url and resp.status == 401):
                    search.fill("ExpiredSession")

                # BEFORE any further download or navigation, script paths, digest, and Download action MUST be cleared.
                playwright.expect(page.locator('tr[data-file-path="scripts/deploy-verify.sh"]')).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-digest]")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                unauth_alert = page.locator('[data-skill-package-error="unauthorized"]')
                playwright.expect(unauth_alert).to_be_visible()
                playwright.expect(unauth_alert.locator("a", has_text=CATALOGS["en"]["login"])).to_be_visible()

                # Release the held download response; the cancelled transfer must NEVER save a ZIP or restore the card.
                release_download.set()
                page.wait_for_timeout(300)
                assert downloads_triggered == []
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                playwright.expect(unauth_alert).to_be_visible()

                assert errors == []
            finally:
                release_download.set()
                browser.close()


def test_linked_source_401_dialog_clears_package_card_before_dismissal_and_after(tmp_path: Path) -> None:
    """Opening a linked source after session expiry (401 modal) clears the card and aborts pending downloads."""

    playwright = pytest.importorskip("playwright.sync_api")
    token = token_urlsafe(24)
    hold_download = threading.Event()
    download_arrived = threading.Event()
    release_download = threading.Event()

    with _live_enforced_dashboard(
        tmp_path,
        token,
        wrap_app=_download_gate_wrapper(hold_download, download_arrived, release_download),
    ) as (base_url, api_client):
        scope = api_client.post(
            "/v1/scopes",
            json={"title": "Linked Source Expiry", "summary": "Evidence 401 modal", "idempotency_key": "exp-src"},
        ).json()["scope_id"]
        captured = api_client.post(
            "/v1/sources/content",
            json={
                "scope_id": scope,
                "source_id": "release-checklist-source",
                "content": "Verify deployment script and package digest before rollout.",
            },
        )
        assert captured.status_code == 202, captured.text
        proposed = api_client.post(
            "/v1/skill/propose",
            json={
                "scope_id": scope,
                "proposal": {
                    "name": "release-source-check",
                    "description": "Verify release source and package metadata.",
                    "instructions": "Confirm the linked source evidence before running deployment.",
                    "validation": ["Linked source verified"],
                },
                "source_refs": [{"name": "content", "source_id": "release-checklist-source"}],
                "artifact_refs": [],
            },
        )
        assert proposed.status_code == 201, proposed.text
        candidate = proposed.json()
        approved = api_client.post(
            "/v1/candidates/approve",
            json={
                "scope_id": scope,
                "candidate_id": candidate["candidate_id"],
                "expected_version": candidate["version"],
            },
        )
        assert approved.status_code == 200, approved.text
        skill_ref = approved.json()["result_artifact"]
        skill_url = f"{base_url}/dashboard/skill?scope={scope}&artifact={skill_ref['artifact_id']}&revision=1&lang=en"

        with playwright.sync_playwright() as runtime:
            browser = _launch_playwright_browser(playwright, runtime)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
                page = context.new_page()
                errors: list[Any] = []
                downloads_triggered: list[Any] = []
                page.on("pageerror", lambda error: errors.append(error))
                page.on("download", lambda item: downloads_triggered.append(item))

                # Sign in and open the packaged Skill with a linked source.
                page.goto(skill_url)
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('tr[data-file-path="SKILL.md"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-digest]")).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()

                # Expand source references so the linked source button is visible.
                page.locator("details.supporting-details summary", has_text=CATALOGS["en"]["source_references"]).click()
                evidence_link = page.locator("a.evidence-link").first
                playwright.expect(evidence_link).to_be_visible()

                # Hold a download in flight, clear the session cookie, and open the linked source -> real 401 modal.
                hold_download.set()
                page.locator("[data-skill-package-download]").click()
                assert download_arrived.wait(timeout=5.0), "In-flight package download did not reach server"

                context.clear_cookies()
                with page.expect_response(lambda resp: "/dashboard/evidence/" in resp.url and resp.status == 401):
                    evidence_link.click()

                # The 401 sign-in dialog renders inside the evidence modal.
                modal = page.locator("#evidence")
                playwright.expect(modal).to_be_visible()
                modal_token_input = modal.locator('form[action="/dashboard/session"] input[name="token"]')
                playwright.expect(modal_token_input).to_be_visible()

                # Focus inside the shown modal (after fade transition settles) and dismiss via Escape.
                modal_token_input.click()
                page.keyboard.press("Escape")
                playwright.expect(modal).to_be_hidden()

                # BEFORE any further download or navigation, the package card MUST already be cleared.
                playwright.expect(page.locator('tr[data-file-path="SKILL.md"]')).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-digest]")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                unauth_alert = page.locator('[data-skill-package-error="unauthorized"]')
                playwright.expect(unauth_alert).to_be_visible()
                sign_in_link = unauth_alert.locator("a", has_text=CATALOGS["en"]["login"])
                playwright.expect(sign_in_link).to_be_visible()

                # Release the held download response; the cancelled transfer must NEVER save a ZIP.
                release_download.set()
                hold_download.clear()
                page.wait_for_timeout(300)
                assert downloads_triggered == []
                playwright.expect(page.locator("[data-skill-package-files] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-skill-package-download]")).to_have_count(0)
                playwright.expect(unauth_alert).to_be_visible()

                # Signing back in via the card action restores the package card cleanly.
                sign_in_link.click()
                page.locator('input[name="token"]').fill(token)
                page.locator('button[type="submit"]').click()
                page.wait_for_url("**/dashboard/skill?**revision=1**")
                playwright.expect(page.locator('tr[data-file-path="SKILL.md"]')).to_be_visible()
                playwright.expect(page.locator("[data-skill-package-download]")).to_be_visible()

                assert errors == []
            finally:
                release_download.set()
                browser.close()
