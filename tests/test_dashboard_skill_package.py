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

"""Preview an exact Skill Revision's package files and download its verified archive."""

import base64
import hashlib
import io
import json
import re
import sqlite3
import zipfile
from contextlib import suppress
from html import unescape
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope, labelled_link
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant, _revoke

EN = CATALOGS["en"]
ENTRYPOINT = (
    b"---\n"
    b"name: release-verification\n"
    b"description: Verify a release from exact reviewed evidence.\n"
    b"---\n\n"
    b"Run the exact release checks.\n"
)
FIRST_FILES = {
    "SKILL.md": (ENTRYPOINT, 0o100644),
    "references/发布说明/上线检查清单.md": ("确认上线检查。\n".encode(), 0o100644),
    "references/深层/目录/附录.md": ("附录内容。\n".encode(), 0o100644),
    "references/foo bar.md": (b"first reference", 0o100644),
    "references/foo  bar.md": (b"second reference", 0o100644),
    "scripts/检查/预检脚本.sh": (b'#!/bin/sh\ntouch "$SENTINEL"\n', 0o100755),
}
SECOND_FILES = {
    **FIRST_FILES,
    "scripts/检查/新增脚本.py": (b"print('new check')\n", 0o100644),
    "assets/图示.txt": ("图示说明。\n".encode(), 0o100644),
}
NEW_SCRIPT = "scripts/检查/新增脚本.py"


def _archive(files: dict[str, tuple[bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, (content, mode) in files.items():
            entry = zipfile.ZipInfo(path)
            entry.external_attr = mode << 16
            archive.writestr(entry, content)
    return buffer.getvalue()


def _publish(client: TestClient, scope: str, files: dict[str, tuple[bytes, int]], target=None) -> dict[str, Any]:
    proposed = client.post(
        "/v1/skill/package/propose",
        json={
            "scope_id": scope,
            "archive_base64": base64.b64encode(_archive(files)).decode("ascii"),
            "reason": "Review the complete standard package.",
            "target": target,
        },
    )
    assert proposed.status_code == 201, proposed.text
    candidate = proposed.json()
    approved = client.post(
        "/v1/candidates/approve",
        json={"scope_id": scope, "candidate_id": candidate["candidate_id"], "expected_version": candidate["version"]},
    )
    assert approved.status_code == 200, approved.text
    return approved.json()["result_artifact"]


def _two_revisions(client: TestClient, title: str = "Skill package preview") -> tuple[str, str]:
    scope = create_scope(client, title)["scope_id"]
    first = _publish(client, scope, FIRST_FILES)
    second = _publish(client, scope, SECOND_FILES, target=first)
    assert second == {**first, "revision": first["revision"] + 1}
    return scope, first["artifact_id"]


def _manifest(client: TestClient, scope: str, artifact: str, revision: int) -> dict[str, Any]:
    response = client.post(
        "/v1/skill/package/manifest",
        json={"scope_id": scope, "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision}},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _page(client: TestClient, scope: str, artifact: str, revision: Any, **params: Any):
    return client.get(
        "/dashboard/skill", params={"scope": scope, "artifact": artifact, "revision": revision, "lang": "en", **params}
    )


def _download(client: TestClient, scope: str, artifact: str, revision: Any):
    return client.get(
        "/dashboard/skill-download",
        params={"scope": scope, "artifact": artifact, "revision": revision, "lang": "en"},
    )


def _rows(html: str) -> dict[str, str]:
    return {
        unescape(path): row
        for path, row in re.findall(r'<li [^>]*data-skill-package-path="([^"]+)">(.*?)</li>', html, re.DOTALL)
    }


def _hrefs(html: str, path: str) -> list[str]:
    return [unescape(href) for href in re.findall(r'href="([^"]+)"', html) if unescape(href).startswith(path)]


def _assert_no_attachment(response) -> None:
    assert "content-disposition" not in response.headers
    assert not response.headers["content-type"].startswith("application/zip")
    assert not response.content.startswith(b"PK")


def test_skill_page_lists_exact_revision_files_grouped_by_directory(dashboard: TestClient) -> None:
    scope, artifact = _two_revisions(dashboard)
    for revision, files in ((1, FIRST_FILES), (2, SECOND_FILES)):
        package = _manifest(dashboard, scope, artifact, revision)["package"]
        page = _page(dashboard, scope, artifact, revision)
        assert page.status_code == 200, page.text
        section = page.text[page.text.index('id="skill-package"') :]
        assert f'data-skill-package-revision="{revision}"' in page.text
        assert f'<dd class="col-sm-8">{revision}</dd>' in section
        assert f'<dd class="col-sm-8">{package["file_count"]}</dd>' in section
        for key in ("archive_size", "uncompressed_size"):
            assert f'{EN["skill_package_" + key]}</dt><dd class="col-sm-8">{package[key]} B' in section
        assert set(_rows(page.text)) == set(files)
        assert "确认上线检查。" not in page.text and "SENTINEL" not in page.text
        for heading in (EN["skill_package_root"], "references/发布说明/", "references/深层/目录/", "scripts/检查/"):
            assert f"<code>{heading}</code>" in section
        downloads = _hrefs(page.text, "/dashboard/skill-download")
        assert len(downloads) == 1
        query = parse_qs(urlsplit(downloads[0]).query)
        assert query["scope"] == [scope] and query["artifact"] == [artifact] and query["revision"] == [str(revision)]

    rows = _rows(_page(dashboard, scope, artifact, 2).text)
    expectations = {
        "SKILL.md": ("instructions", False),
        "references/发布说明/上线检查清单.md": ("references", False),
        "scripts/检查/预检脚本.sh": ("scripts", True),
        NEW_SCRIPT: ("scripts", False),
        "assets/图示.txt": ("other", False),
    }
    for path, (category, executable) in expectations.items():
        assert EN[f"skill_package_category_{category}"] in rows[path]
        assert (EN["skill_package_executable"] if executable else EN["skill_package_not_executable"]) in rows[path]
        assert f">{len(SECOND_FILES[path][0])} B<" in rows[path]
    assert NEW_SCRIPT not in unescape(_page(dashboard, scope, artifact, 1).text)
    zh = _page(dashboard, scope, artifact, 2, lang="zh")
    assert CATALOGS["zh"]["skill_package_download"] in zh.text
    assert CATALOGS["zh"]["skill_package_category_scripts"] in _rows(zh.text)[NEW_SCRIPT]


def test_skill_download_returns_the_selected_revision_archive(
    dashboard: TestClient, tmp_path: Path, monkeypatch
) -> None:
    sentinel = tmp_path / "executed"
    monkeypatch.setenv("SENTINEL", str(sentinel))
    scope, artifact = _two_revisions(dashboard)
    for revision, files in ((1, FIRST_FILES), (2, SECOND_FILES)):
        manifest = _manifest(dashboard, scope, artifact, revision)
        package = manifest["package"]
        assert _page(dashboard, scope, artifact, revision).status_code == 200
        response = _download(dashboard, scope, artifact, revision)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["content-disposition"] == f'attachment; filename="release-verification-r{revision}.zip"'
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert len(response.content) == package["archive_size"]
        assert hashlib.sha256(response.content).hexdigest() == package["archive_digest"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == set(files) == {entry["path"] for entry in manifest["files"]}
            for entry in manifest["files"]:
                info = archive.getinfo(entry["path"])
                assert info.file_size == entry["size"]
                assert bool((info.external_attr >> 16) & 0o111) == entry["executable"]
                assert hashlib.sha256(archive.read(info)).hexdigest() == entry["digest"]
    assert not sentinel.exists()


def _flip_byte(download: dict[str, Any]) -> dict[str, Any]:
    archive = bytearray(base64.b64decode(download["archive_base64"]))
    archive[len(archive) // 2] ^= 0xFF
    return {**download, "archive_base64": base64.b64encode(archive).decode()}


def _truncate(download: dict[str, Any]) -> dict[str, Any]:
    archive = base64.b64decode(download["archive_base64"])[:-1]
    return {**download, "archive_base64": base64.b64encode(archive).decode()}


@pytest.mark.parametrize(
    "tamper",
    [
        _flip_byte,
        _truncate,
        lambda download: {**download, "archive_base64": "not base64!"},
        lambda download: {**download, "package": {**download["package"], "archive_digest": "0" * 64}},
    ],
    ids=["wrong-digest", "truncated", "invalid-base64", "mismatched-reference"],
)
def test_skill_download_blocks_an_archive_that_fails_verification(dashboard: TestClient, monkeypatch, tamper) -> None:
    scope, artifact = _two_revisions(dashboard)
    original = DashboardAPI.read

    async def tampered(self, path, payload=None):
        result = await original(self, path, payload)
        return tamper(result) if path == "/v1/skill/package/download" else result

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "read", tampered)
        response = _download(dashboard, scope, artifact, 1)
    assert response.status_code == 502
    _assert_no_attachment(response)
    assert EN["skill_package_integrity_failed"] in response.text
    alert = response.text.split(EN["skill_package_integrity_failed"], 1)[1]
    retry = labelled_link(alert, EN["retry"])
    assert parse_qs(urlsplit(retry).query)["revision"] == ["1"]
    assert dashboard.get(retry).headers["content-type"] == "application/zip"
    back = labelled_link(alert, EN["return_skill"])
    assert set(_rows(dashboard.get(back).text)) == set(FIRST_FILES)


def test_foreign_manifest_cannot_supply_files_or_a_download(dashboard: TestClient, monkeypatch) -> None:
    scope, artifact = _two_revisions(dashboard)
    original = DashboardAPI.read

    async def wrong_revision(self, path, payload=None):
        if path in {"/v1/skill/package/manifest", "/v1/skill/package/download"}:
            assert payload is not None
            payload = {**payload, "artifact": {**payload["artifact"], "revision": 2}}
        return await original(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", wrong_revision)
    page = _page(dashboard, scope, artifact, 1)
    assert EN["skill_package_failed"] in page.text and not _rows(page.text)
    assert "/dashboard/skill-download" not in page.text
    response = _download(dashboard, scope, artifact, 1)
    assert response.status_code == 502
    _assert_no_attachment(response)


def test_instruction_only_revision_is_readable_without_a_download(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Instruction-only skill")["scope_id"]
    legacy = {
        "name": "compatibility-check",
        "description": "Check compatibility before release",
        "instructions": "Run the approved compatibility tests.",
        "validation": ["Compatibility tests pass"],
    }
    created = dashboard.post(f"/v1/scopes/{scope}/artifacts", json={"family": "skill", "content": legacy})
    assert created.status_code == 201, created.text
    artifact = created.json()["artifact_id"]
    database = Path(str(cast(Any, dashboard.app).state.application.primary_database.engine.url.database))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE pc_artifacts SET content = ? WHERE scope_id = ? AND family = 'skill' AND artifact_id = ?",
            (json.dumps(legacy).encode(), scope, artifact),
        )
    page = _page(dashboard, scope, artifact, 1)
    assert page.status_code == 200, page.text
    assert "Run the approved compatibility tests." in page.text
    assert EN["skill_package_instruction_only"] in page.text
    assert "/dashboard/skill-download" not in page.text
    assert not _rows(page.text)
    download = _download(dashboard, scope, artifact, 1)
    assert download.status_code == 409
    _assert_no_attachment(download)
    assert EN["skill_package_instruction_only"] in download.text


def test_skill_package_failures_are_distinguished_and_reloadable(dashboard: TestClient, monkeypatch) -> None:
    scope, artifact = _two_revisions(dashboard)
    for response in (_page(dashboard, scope, artifact, 99), _download(dashboard, scope, artifact, 99)):
        assert response.status_code == 404
        assert EN["error_404"] in response.text
        _assert_no_attachment(response)

    original = DashboardAPI.read

    async def unavailable(self, path, payload=None):
        if path == failed_endpoint:
            raise ReadError(503, "service_unavailable")
        return await original(self, path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "read", unavailable)
        failed_endpoint = "/v1/skill/package/manifest"
        failed = _page(dashboard, scope, artifact, 1)
        failed_endpoint = "/v1/skill/package/download"
        transfer = _download(dashboard, scope, artifact, 1)
    assert transfer.status_code == 503 and EN["error_503"] in transfer.text
    _assert_no_attachment(transfer)
    assert failed.status_code == 200, failed.text
    assert "Run the exact release checks." in failed.text
    assert EN["skill_package_failed"] in failed.text
    assert not _rows(failed.text)
    assert "/dashboard/skill-download" not in failed.text
    section = failed.text[failed.text.index('id="skill-package"') :]
    retry = _hrefs(section, "/dashboard/skill?")[0]
    query = parse_qs(urlsplit(retry).query)
    assert query["artifact"] == [artifact] and query["revision"] == ["1"] and query["scope"] == [scope]
    assert set(_rows(dashboard.get(retry).text)) == set(FIRST_FILES)


def test_skill_package_rejects_ambiguous_selection_even_on_retry(dashboard: TestClient) -> None:
    scope, artifact = _two_revisions(dashboard)
    for query in ("", "&revision=", "&revision=0", "&revision=abc"):
        response = dashboard.get(f"/dashboard/skill-download?scope={scope}&artifact={artifact}{query}")
        assert response.status_code == 422
        _assert_no_attachment(response)
    for path in ("/dashboard/skill-download", "/dashboard/skill"):
        repeated = dashboard.get(f"{path}?scope={scope}&artifact={artifact}&revision=1&revision=2&lang=en")
        assert repeated.status_code == 422
        _assert_no_attachment(repeated)
        assert not _rows(repeated.text)
        assert not _hrefs(repeated.text, "/dashboard/skill-download?")
        for href in _hrefs(repeated.text, "/dashboard/skill?"):
            assert parse_qs(urlsplit(href).query)["revision"] == ["1", "2"]


def test_skill_download_error_keeps_the_skill_collection_on_scope_change(dashboard: TestClient) -> None:
    scope, artifact = _two_revisions(dashboard)
    other = create_scope(dashboard, "Other collection")["scope_id"]
    response = _download(dashboard, scope, artifact, 99)
    assert response.status_code == 404
    form = re.search(r'<form action="([^"]+)"[^>]*class="scope-form .*?</form>', response.text, re.DOTALL)
    assert form is not None
    params = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form[0]))
    assert form[1] == "/dashboard/methods" and params["kind"] == "skill"
    assert dashboard.get(form[1], params={**params, "scope": other}).status_code == 200


def test_skill_package_requires_current_artifact_access(dashboard: TestClient, monkeypatch) -> None:
    scope, artifact = _two_revisions(dashboard)
    reader = {"type": "user", "id": "skill-reader"}
    binding = _grant(
        dashboard,
        reader,
        {"type": "artifact", "scope_id": scope, "identity": {"family": "skill", "artifact_id": artifact}},
        "artifact.viewer",
    )
    provider = cast(FastAPI, dashboard.app).state.authentication_provider
    with monkeypatch.context() as patch:
        patch.setattr(provider, "_principal", PrincipalRef(**reader))
        page = _page(dashboard, scope, artifact, 1)
        assert set(_rows(page.text)) == set(FIRST_FILES)
        url = labelled_link(page.text, EN["skill_package_download"])
        assert dashboard.get(url).headers["content-type"] == "application/zip"
    _revoke(dashboard, binding)
    monkeypatch.setattr(provider, "_principal", PrincipalRef(**reader))
    for response in (_page(dashboard, scope, artifact, 1), dashboard.get(url)):
        assert response.status_code == 403
        assert EN["error_403"] in response.text
        _assert_no_attachment(response)
        assert "预检脚本" not in unescape(response.text)


def test_skill_package_follows_the_selected_scope(dashboard: TestClient) -> None:
    _scope, artifact = _two_revisions(dashboard)
    other = create_scope(dashboard, "Unrelated scope")["scope_id"]
    for response in (_page(dashboard, other, artifact, 1), _download(dashboard, other, artifact, 1)):
        assert response.status_code in {403, 404}
        _assert_no_attachment(response)
        assert "预检脚本" not in unescape(response.text)


def test_signed_in_session_previews_and_downloads_without_a_bearer_header(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Signed-in Skill review")["scope_id"]
    references = {path: item for path, item in FIRST_FILES.items() if not path.startswith("scripts/")}
    first = _publish(dashboard, scope, references)
    artifact = first["artifact_id"]
    _publish(dashboard, scope, FIRST_FILES, target=first)
    package = _manifest(dashboard, scope, artifact, 1)["package"]
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    dashboard.cookies.clear()

    login = _download(dashboard, scope, artifact, 1)
    assert login.status_code == 401
    _assert_no_attachment(login)
    next_field = re.search(r'name="next" value="([^"]+)"', login.text)
    assert next_field is not None
    destination = unescape(next_field[1])
    assert urlsplit(destination).path == "/dashboard/skill"
    assert parse_qs(urlsplit(destination).query)["revision"] == ["1"]

    comparison = _page(dashboard, scope, artifact, 1, compare=2)
    assert comparison.status_code == 401
    next_field = re.search(r'name="next" value="([^"]+)"', comparison.text)
    assert next_field is not None
    destination = unescape(next_field[1])
    assert parse_qs(urlsplit(destination).query)["compare"] == ["2"]
    signed_in = dashboard.post(
        "/dashboard/session",
        data={"token": token, "next": destination},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == destination
    page = dashboard.get(destination)
    assert page.status_code == 200, page.text
    assert set(_rows(page.text)) == set(references)
    assert token not in page.text
    current = dashboard.get(labelled_link(page.text, "Revision 2"))
    assert set(_rows(current.text)) == set(FIRST_FILES)
    history = current.text.split('id="revision-history"', 1)[1]
    older = next(
        url
        for url in _hrefs(history, "/dashboard/skill?")
        if url.endswith("#skill-package") and parse_qs(urlsplit(url).query)["revision"] == ["1"]
    )
    reviewed = dashboard.get(older)
    assert set(_rows(reviewed.text)) == set(references)
    assert token not in current.text and token not in reviewed.text
    download = dashboard.get(labelled_link(reviewed.text, EN["skill_package_download"]))
    assert download.status_code == 200
    assert hashlib.sha256(download.content).hexdigest() == package["archive_digest"]
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        assert set(archive.namelist()) == set(references)
    assert token.encode() not in download.content
    manifest = dashboard.post(
        "/v1/skill/package/manifest",
        json={"scope_id": scope, "artifact": {"family": "skill", "artifact_id": artifact, "revision": 1}},
    )
    assert manifest.status_code == 401


@pytest.fixture
def skill_browser(dashboard: TestClient):
    playwright = pytest.importorskip("playwright.sync_api")
    from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

    scope, artifact = _two_revisions(dashboard)
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            _route_dashboard_browser(page, dashboard)
            page.goto(f"http://testserver/dashboard/skill?scope={scope}&artifact={artifact}&revision=1&lang=en")
            history = page.locator("#revision-history")
            history.locator("summary").click()
            history.get_by_role("link", name="Revision 2", exact=True).click()
            playwright.expect(page.locator("#skill-package")).to_have_attribute("data-skill-package-revision", "2")
            yield playwright, page
        finally:
            browser.close()


@pytest.mark.parametrize("navigation", ["links", "history"])
def test_late_revision_response_cannot_replace_the_newer_selection(dashboard, skill_browser, navigation) -> None:
    playwright, page = skill_browser
    held = []
    first = "**/dashboard/skill?**revision=1**"
    page.route(first, lambda route: held.append(route), times=1)
    history = page.locator("#revision-history")
    with page.expect_request(first):
        if navigation == "history":
            page.evaluate("history.back()")
        else:
            history.locator("summary").click()
            history.get_by_role("link", name=f"{EN['skill_package_heading']} · Revision 1", exact=True).click()
    playwright.expect(page.locator("#skill-package")).to_have_count(0)
    with page.expect_response("**/dashboard/skill?**revision=2**"):
        if navigation == "history":
            page.evaluate("history.forward()")
        else:
            history.get_by_role("link", name="Revision 2", exact=True).click()
    panel = page.locator("#skill-package")
    playwright.expect(panel).to_have_attribute("data-skill-package-revision", "2")
    stale = dashboard.get(held[0].request.url, headers=held[0].request.headers)
    with suppress(playwright.Error):
        held[0].fulfill(status=stale.status_code, headers=dict(stale.headers), body=stale.content)
    page.wait_for_timeout(200)
    assert parse_qs(urlsplit(page.url).query)["revision"] == ["2"]
    assert panel.locator(f'[data-skill-package-path="{NEW_SCRIPT}"]').count() == 1
    assert "revision=2" in panel.get_by_role("link").get_attribute("href")


def test_history_after_session_loss_clears_the_package(dashboard, skill_browser) -> None:
    playwright, page = skill_browser
    dashboard.headers.pop("Authorization")
    dashboard.cookies.clear()
    page.evaluate("history.back()")
    playwright.expect(page.locator("#token")).to_be_visible()
    assert page.locator("#skill-package").count() == 0
    assert "revision=1" in page.locator('input[name="next"]').input_value()


def test_pending_scope_change_removes_the_old_download(dashboard, skill_browser) -> None:
    playwright, page = skill_browser
    for name in ("foo bar.md", "foo  bar.md"):
        assert page.locator(f'[data-skill-package-path="references/{name}"] code').inner_text() == name
    other = create_scope(dashboard, "Other collection")["scope_id"]
    held = []
    page.route("**/dashboard/methods?**", lambda route: held.append(route), times=1)
    page.locator(".scope-picker .ts-control").click()
    page.locator(".scope-picker .dropdown-input").fill("Other collection")
    with page.expect_request("**/dashboard/methods?**"):
        page.locator(f'.scope-picker .option[data-value="{other}"]').click()
    playwright.expect(page.locator("#skill-package")).to_have_count(0)
    assert page.locator('a[href^="/dashboard/skill-download"]').count() == 0
    held[0].fallback()
    page.wait_for_url(f"**/dashboard/methods?**scope={other}**")
    assert page.locator("#skill-package").count() == 0
