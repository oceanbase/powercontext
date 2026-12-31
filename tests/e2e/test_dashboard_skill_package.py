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

"""Read and download exact Skill revisions across the Dashboard and public API boundaries."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import zipfile
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard import mount_dashboard
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.session import COOKIE_NAME
from tests.e2e.test_access_control_regressions import _grant, _resource, _scope, _server
from tests.e2e.test_standard_skill_lifecycle import _approve, _propose_package
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

DOWNLOAD = "/dashboard/skill/package/download"
REFERENCE = "references/发布/检查清单.md"
SCRIPT = "scripts/发布/检查.sh"


def _publish(client, scope, marker, previous=None):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "SKILL.md",
            "---\nname: release-check\ndescription: Check a release\n---\n\nRead the checklist before release.\n",
        )
        package.writestr(REFERENCE, "Reference body should stay out of the preview.")
        if previous:
            script = zipfile.ZipInfo(SCRIPT)
            script.external_attr = 0o100755 << 16
            package.writestr(script, f"#!/bin/sh\ncommand touch '{marker}'\n")
    candidate = _propose_package(client, scope, archive.getvalue(), target=previous)
    return _approve(client, scope, candidate)["result_artifact"]


def _sign_in(dashboard):
    token = dashboard.headers.pop("authorization").removeprefix("Bearer ")
    signed_in = dashboard.post(
        "/dashboard/session", headers={"Origin": "http://testserver"}, data={"token": token}, follow_redirects=False
    )
    assert signed_in.status_code == 303
    assert "httponly" in signed_in.headers["set-cookie"].lower()
    return token


def test_session_reads_only_the_reviewed_revision_and_downloads_its_stored_bytes(dashboard: TestClient, tmp_path: Path):
    scope = create_scope(dashboard, "Reviewed releases")["scope_id"]
    other = create_scope(dashboard, "Other releases")["scope_id"]
    marker = tmp_path / "script-ran"
    first = _publish(dashboard, scope, marker)
    second = _publish(dashboard, scope, marker, first)
    expected = {}
    for ref in (first, second):
        body = {"scope_id": scope, "artifact": ref}
        manifest = dashboard.post("/v1/skill/package/manifest", json=body).raise_for_status().json()
        download = dashboard.post("/v1/skill/package/download", json=body).raise_for_status().json()
        expected[ref["revision"]] = manifest, base64.b64decode(download["archive_base64"], validate=True)

    token = _sign_in(dashboard)
    selection = {"scope": scope, "artifact": first["artifact_id"], "revision": 1}
    for revision in (2, 1):
        query = {**selection, "revision": revision}
        manifest, stored = expected[revision]
        package = manifest["package"]
        detail = dashboard.get("/dashboard/skill", params={**query, "lang": "en", "compare": 3 - revision})
        assert detail.status_code == 200, detail.text
        assert token not in detail.text and "authorization" not in detail.request.headers
        assert "Reference body should stay out" not in detail.text and "command touch" not in detail.text
        assert REFERENCE in unescape(detail.text)
        assert (SCRIPT in unescape(detail.text)) == (revision == 2)
        assert f"{package['file_count']} files" in detail.text
        assert f"{package['archive_size']:,} B" in detail.text
        assert f"{package['uncompressed_size']:,} B" in detail.text

        response = dashboard.get(DOWNLOAD, params=query)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["cache-control"] == "no-store"
        assert f"-r{revision}.zip" in response.headers["content-disposition"]
        assert response.content == stored and len(stored) == package["archive_size"]
        assert hashlib.sha256(stored).hexdigest() == package["archive_digest"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == {"SKILL.md", REFERENCE} | ({SCRIPT} if revision == 2 else set())
            assert len(archive.namelist()) == package["file_count"] == len(manifest["files"])
            assert sum(info.file_size for info in archive.infolist()) == package["uncompressed_size"]
            for item in manifest["files"]:
                info = archive.getinfo(item["path"])
                assert info.file_size == item["size"]
                assert bool(info.external_attr >> 16 & 0o111) == item["executable"] == (info.filename == SCRIPT)
                assert hashlib.sha256(archive.read(info)).hexdigest() == item["digest"]
    assert not marker.exists()
    for params in ({**selection, "scope": other}, {**selection, "revision": 3}, {**selection, "revision": ""}):
        unavailable = dashboard.get(DOWNLOAD, params=params)
        assert unavailable.status_code in {403, 404, 422}
        assert "content-disposition" not in unavailable.headers
    dashboard.cookies.clear()
    assert dashboard.get(DOWNLOAD, params=selection).status_code == 401


@pytest.mark.parametrize("fault", ["wrong_digest", "wrong_size", "changed_bytes", "invalid_base64"])
def test_invalid_transfer_never_returns_an_attachment(dashboard, monkeypatch, tmp_path, fault):
    scope = create_scope(dashboard, "Integrity checks")["scope_id"]
    ref = _publish(dashboard, scope, tmp_path / "unused")
    read = DashboardAPI.read

    async def damaged(api, path, payload=None):
        value = await read(api, path, payload)
        if path.startswith("/v1/skill/package/") and fault == "wrong_size":
            # Even agreeing metadata and a correct digest cannot excuse the wrong byte count.
            value["package"]["archive_size"] += 1
        if path == "/v1/skill/package/download":
            if fault == "wrong_digest":
                value["package"]["archive_digest"] = "0" * 64
            elif fault == "changed_bytes":
                archive = bytearray(base64.b64decode(value["archive_base64"], validate=True))
                archive[-1] ^= 1
                value["archive_base64"] = base64.b64encode(archive).decode()
            elif fault == "invalid_base64":
                value["archive_base64"] = "x"
        return value

    monkeypatch.setattr(DashboardAPI, "read", damaged)
    query = {"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"]}
    response = dashboard.get(DOWNLOAD, params=query)
    assert response.status_code == 502
    assert "content-disposition" not in response.headers and not response.content


def test_revoking_an_exact_skill_share_blocks_both_package_reads(tmp_path):
    async def scenario():
        async with _server(tmp_path) as (app, client, _):
            mount_dashboard(app)
            scope = await _scope(client)
            created = await client.post(
                f"/v1/scopes/{scope}/artifacts",
                json={
                    "family": "skill",
                    "content": {
                        "name": "shared-check",
                        "description": "Review a shared release",
                        "instructions": "Read this shared checklist.",
                        "validation": ["Check the release."],
                    },
                },
            )
            artifact = created.raise_for_status().json()["artifact_id"]
            grant = await _grant(client, scope, "reader", "artifact.viewer", _resource(scope, "skill", artifact))
            reader = {"Authorization": "Bearer reader"}
            query = {"scope": scope, "artifact": artifact, "revision": 1, "lang": "en"}
            detail = await client.get("/dashboard/skill", headers=reader, params=query)
            assert detail.status_code == 200 and "SKILL.md" in detail.text
            assert (await client.get(DOWNLOAD, headers=reader, params=query)).status_code == 200

            revoked = await client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": grant["binding_id"],
                    "expected_version": grant["version"],
                    "idempotency_key": "revoke-skill-reader",
                },
            )
            assert revoked.status_code == 200
            for url in ("/dashboard/skill", DOWNLOAD):
                denied = await client.get(url, headers=reader, params=query)
                assert denied.status_code == 403
                assert "SKILL.md" not in denied.text and "content-disposition" not in denied.headers

    asyncio.run(scenario())


@pytest.fixture
def skill_page(dashboard, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Published skills")["scope_id"]
    other = create_scope(dashboard, "Unrelated project")["scope_id"]
    marker = tmp_path / "script-ran"
    first = _publish(dashboard, scope, marker)
    second = _publish(dashboard, scope, marker, first)
    query = {"scope": scope, "artifact": first["artifact_id"], "revision": second["revision"], "lang": "en"}
    _sign_in(dashboard)
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            # Keep the Dashboard session alongside the browser's language cookie on subsequent navigations.
            page.context.add_cookies([
                {
                    "name": COOKIE_NAME,
                    "value": dashboard.cookies[COOKIE_NAME],
                    "domain": "testserver",
                    "path": "/dashboard",
                    "httpOnly": True,
                }
            ])
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)
            yield page, playwright.expect, f"http://testserver/dashboard/skill?{urlencode(query)}", other
            assert not errors and not marker.exists()
        finally:
            browser.close()


def test_package_browser_ignores_late_revisions_and_downloads_on_navigation(skill_page):
    page, expect, url, other = skill_page
    downloads = []
    page.on("download", lambda download: downloads.append(download.suggested_filename))
    page.goto(url)
    panel = page.locator("#skill-package")
    history = page.locator("#revision-history")
    files = panel.get_by_role("table")
    expect(files.get_by_role("row").filter(has_text="检查.sh")).to_contain_text("Yes")
    expect(files.get_by_role("row").filter(has_text="检查清单.md")).to_contain_text("No")
    expect(files).to_contain_text("scripts/发布/")

    # Hold the first revision's complete HTML (including its manifest) while reselecting revision 2.
    held = []

    def hold(route):
        held.append(route)

    page.route("**/dashboard/skill?*", hold, times=1)
    history.locator("summary").click()
    history.get_by_role("link", name="View files · Revision 1").click()
    expect(files).to_have_count(0)
    history.get_by_role("link", name="Revision 2", exact=True).click()
    expect(files).to_contain_text("检查.sh")
    held.pop().fallback()
    expect(panel.get_by_role("heading")).to_contain_text("Revision 2")

    page.route(f"**{DOWNLOAD}?*", hold, times=1)
    button = panel.get_by_role("button", name="Download ZIP")
    button.click()
    expect(button).to_be_disabled()
    history.locator("summary").click()
    history.get_by_role("link", name="View files · Revision 1").click()
    expect(panel.get_by_role("heading")).to_contain_text("Revision 1")
    held.pop().fallback()
    expect(files).not_to_contain_text("检查.sh")
    with page.expect_download() as event:
        button.press("Enter")
    with zipfile.ZipFile(event.value.path()) as archive:
        assert set(archive.namelist()) == {"SKILL.md", REFERENCE}
    assert downloads == ["release-check-r1.zip"]

    # No old files or pending ZIP may survive even while the new Scope is loading.
    page.route(f"**{DOWNLOAD}?*", hold, times=1)
    page.route("**/dashboard/methods?*", hold, times=1)
    button.click()
    expect(button).to_be_disabled()
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Unrelated project")
    page.locator(f'.scope-picker .option[data-value="{other}"]').click()
    expect(files).to_have_count(0)
    for route in held:
        route.fallback()
    page.wait_for_url(f"**/dashboard/methods?*scope={other}*")
    expect(panel).to_have_count(0)
    assert downloads == ["release-check-r1.zip"]


def test_package_browser_recovers_from_failures_and_clears_unavailable_files(skill_page, monkeypatch):
    page, expect, url, _ = skill_page
    downloads = []
    page.on("download", lambda download: downloads.append(download))
    read = DashboardAPI.read
    failure = "manifest"

    async def interrupted(api, path, payload=None):
        if failure == "manifest" and path == "/v1/skill/package/manifest":
            raise ReadError(503, "unavailable")
        if failure == "other_revision" and path == "/v1/skill/package/manifest":
            assert payload is not None
            return await read(api, path, {**payload, "artifact": {**payload["artifact"], "revision": 1}})
        if path == "/v1/skill/package/download" and isinstance(failure, int):
            raise ReadError(failure, "unavailable")
        result = await read(api, path, payload)
        if path == "/v1/skill/package/download" and failure == "digest":
            result["package"]["archive_digest"] = "f" * 64
        return result

    monkeypatch.setattr(DashboardAPI, "read", interrupted)
    page.goto(url)
    panel = page.locator("#skill-package")
    button = panel.get_by_role("button", name="Download ZIP")
    reload_files = panel.get_by_role("link", name="Reload")
    expect(panel).to_contain_text("Could not load the file list")
    expect(button).to_have_count(0)
    expect(page.locator(".document-body")).to_contain_text("Read the checklist")
    failure = "other_revision"
    page.reload()
    expect(panel).to_contain_text("Could not load the file list")
    expect(panel).not_to_contain_text("检查清单.md")
    expect(button).to_have_count(0)
    failure = "digest"
    reload_files.click()
    button.click()
    status = panel.get_by_role("status")
    expect(status).to_contain_text("did not match")
    failure = 503
    button.click()
    expect(status).to_contain_text("transfer failed")
    for code, message in ((404, "unavailable"), (403, "do not have access")):
        failure = code
        button.click()
        expect(status).to_contain_text(message)
        expect(panel).not_to_contain_text("检查.sh")
        expect(button).to_have_count(0)
        if code == 403:
            expect(page.locator(".document-body")).to_have_count(0)
        reload_files.click()
        expect(panel).to_contain_text("检查.sh")
    assert downloads == []
    failure = None
    with page.expect_download() as event:
        button.click()
    assert event.value.suggested_filename == "release-check-r2.zip"
