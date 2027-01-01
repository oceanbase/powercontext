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

"""Inspect one exact Skill revision's files in the Dashboard and save its verified ZIP."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import re
import sqlite3
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.artifacts.skill.models import SkillContent
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.dashboard import mount_dashboard
from powercontext.server.dashboard.session import COOKIE_NAME
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.e2e.test_access_control_regressions import _grant, _resource, _server
from tests.e2e.test_standard_skill_lifecycle import _approve, _propose_package
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser

REFERENCE = "references/版本/检查清单.md"
SCRIPT = "scripts/发布/check.sh"
HOSTILE = 'references/<img src=x onerror="window.injected=1">.md'
DISGUISED = "references/guide\u202egpj.exe"


def _archive(files: dict[str, tuple[bytes, int]] | None = None) -> bytes:
    entries = {
        "SKILL.md": (b"---\nname: release-check\ndescription: Check a release.\n---\n\nRun the checks.\n", 0o644),
        REFERENCE: ("核对版本。body-must-stay-private\n".encode(), 0o644),
        **(files or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, (body, mode) in entries.items():
            entry = zipfile.ZipInfo(path)
            entry.external_attr = (0o100000 | mode) << 16
            archive.writestr(entry, body)
    return buffer.getvalue()


def _publish(client: TestClient, scope: str, *archives: bytes) -> list[dict[str, Any]]:
    """Publish successive revisions of one Skill through the public package review flow."""

    refs: list[dict[str, Any]] = []
    for archive in archives:
        candidate = _propose_package(client, scope, archive, target=refs[-1] if refs else None)
        refs.append(_approve(client, scope, candidate)["result_artifact"])
    return refs


def _two_revisions(client: TestClient, scope: str) -> list[dict[str, Any]]:
    return _publish(client, scope, _archive(), _archive({SCRIPT: (b"#!/bin/sh\nexit 0\n", 0o755)}))


def _query(scope: str, ref: dict[str, Any], **extra: str) -> str:
    return urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": ref["revision"],
        "lang": "en",
        **extra,
    })


def _stored_archive(client: TestClient, scope: str, ref: dict[str, Any]) -> bytes:
    response = client.post("/v1/skill/package/download", json={"scope_id": scope, "artifact": ref})
    return base64.b64decode(response.json()["archive_base64"], validate=True)


def _rows(html: str) -> list[str]:
    rows = re.findall(r"<tr data-package-file>(.*?)</tr>", html, re.DOTALL)
    return [" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in rows]


def test_each_revision_shows_its_own_files_and_returns_its_stored_zip(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill package files")["scope_id"]
    first, second = _two_revisions(dashboard, scope)

    pages = [dashboard.get(f"/dashboard/skill-package/manifest?{_query(scope, ref)}") for ref in (first, second)]
    archives = [dashboard.get(f"/dashboard/skill-package/archive?{_query(scope, ref)}") for ref in (first, second)]

    assert [page.status_code for page in pages] == [200, 200]
    assert _rows(pages[0].text) == [
        "SKILL.md Instructions 75 B No",
        "references/版本/ 检查清单.md Reference 38 B No",
    ]
    assert _rows(pages[1].text) == [
        "SKILL.md Instructions 75 B No",
        "references/版本/ 检查清单.md Reference 38 B No",
        "scripts/发布/ check.sh Script 17 B Yes",
    ]
    for ref, page, archive in zip((first, second), pages, archives, strict=True):
        package = dashboard.post("/v1/skill/package/manifest", json={"scope_id": scope, "artifact": ref}).json()[
            "package"
        ]
        assert f"<dt>Files</dt><dd>{package['file_count']}</dd>" in page.text
        assert f"<dt>ZIP size</dt><dd>{package['archive_size']} B</dd>" in page.text
        assert f"<dt>Unpacked size</dt><dd>{package['uncompressed_size']} B</dd>" in page.text
        assert f"<dt>Revision</dt><dd>{ref['revision']}</dd>" in page.text
        assert f'data-filename="release-check-r{ref["revision"]}.zip"' in page.text
        assert "body-must-stay-private" not in page.text
        assert archive.content == _stored_archive(dashboard, scope, ref)
        assert hashlib.sha256(archive.content).hexdigest() == package["archive_digest"]
        assert archive.headers["Cache-Control"] == page.headers["Cache-Control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(archives[0].content)) as saved:
        assert saved.namelist() == ["SKILL.md", REFERENCE]

    detail = dashboard.get(f"/dashboard/skill?{_query(scope, second)}").text
    for ref in (first, second):
        assert re.search(rf'revision={ref["revision"]}[^"]*#skill-files"', detail)


def test_file_roles_and_hostile_paths_stay_readable_text(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill package paths")["scope_id"]
    [ref] = _publish(
        dashboard,
        scope,
        _archive({
            HOSTILE: (b"x", 0o644),
            DISGUISED: (b"x", 0o755),
            "assets/logo.svg": (b"<svg/>", 0o644),
            "tools/run": (b"x", 0o755),
            "tools/build.py": (b"x", 0o644),
        }),
    )

    page = dashboard.get(f"/dashboard/skill-package/manifest?{_query(scope, ref)}").text

    assert "<img" not in page
    assert "\u202e" not in page
    assert _rows(page) == [
        "SKILL.md Instructions 75 B No",
        "assets/ logo.svg Other 6 B No",
        "references/ &lt;img src=x onerror=&#34;window.injected=1&#34;&gt;.md Reference 1 B No",
        "references/ guide\\u{202e}gpj.exe Reference 1 B Yes",
        "references/版本/ 检查清单.md Reference 38 B No",
        "tools/ build.py Script 1 B No",
        "tools/ run Script 1 B Yes",
    ]


def test_unavailable_revisions_and_invalid_requests_return_no_package(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill package failures")["scope_id"]
    other = create_scope(dashboard, "Unrelated Skill Scope")["scope_id"]
    [ref] = _publish(dashboard, scope, _archive())

    for view in ("manifest", "archive"):
        for query, status in (
            (_query(scope, {**ref, "revision": 2}), 404),
            (_query(other, ref), 404),
            (_query(scope, {**ref, "revision": "latest"}), 422),
            (urlencode({"scope": scope, "artifact": ref["artifact_id"]}), 422),
            (_query(scope, ref) + "&revision=2", 422),
        ):
            response = dashboard.get(f"/dashboard/skill-package/{view}?{query}")
            assert (response.status_code, response.content) == (status, b"")


def test_dashboard_session_reads_packages_and_older_instruction_only_revisions(tmp_path: Path) -> None:
    database = tmp_path / "session.db"
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr("skill-session")),
        )
    )
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer skill-session"
        scope = create_scope(client, "Session Skill")["scope_id"]
        [ref] = _publish(client, scope, _archive())
        stored = _stored_archive(client, scope, ref)
        del client.headers["Authorization"]
        manifest_url = f"/dashboard/skill-package/manifest?{_query(scope, ref)}"

        assert client.get(manifest_url).status_code == 401
        login = client.post(
            "/dashboard/session", data={"token": "skill-session"}, headers={"Origin": "http://testserver"}
        )
        assert login.status_code == 200
        assert client.get(manifest_url).status_code == 200
        assert client.get(f"/dashboard/skill-package/archive?{_query(scope, ref)}").content == stored
        page = client.get(f"/dashboard/skill?{_query(scope, ref)}").text
        assert "data-skill-package" in page
        assert "skill-session" not in page
        assert client.post("/v1/skill/package/manifest", json={"scope_id": scope, "artifact": ref}).status_code == 401

        # Skill revisions published before packages existed have no package reference.
        with sqlite3.connect(database) as connection:
            legacy = SkillContent(
                name="release-check",
                description="Check a release.",
                instructions="Run the checks.",
                validation=("The checks pass.",),
            ).model_dump_json()
            connection.execute("UPDATE pc_artifacts SET content = ? WHERE family = 'skill'", (legacy.encode(),))
        page = client.get(f"/dashboard/skill?{_query(scope, ref)}")
        assert page.status_code == 200
        assert "Run the checks." in page.text
        assert "There is no package to download." in page.text
        assert "data-skill-package" not in page.text


def test_package_reads_follow_the_current_grant_on_the_exact_skill(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, client, _access):
            mount_dashboard(app)

            async def approve(archive: bytes) -> dict[str, Any]:
                proposed = await client.post(
                    "/v1/skill/package/propose",
                    json={"scope_id": scope, "archive_base64": base64.b64encode(archive).decode()},
                )
                candidate = proposed.json()
                approved = await client.post(
                    "/v1/candidates/approve",
                    json={"scope_id": scope, "candidate_id": candidate["candidate_id"], "expected_version": 1},
                )
                return approved.json()["result_artifact"]

            created = await client.post(
                "/v1/scopes", json={"title": "Granted Skill", "summary": "Skill grants", "idempotency_key": "granted"}
            )
            scope = created.json()["scope_id"]
            shared, private = await approve(_archive()), await approve(_archive({"notes.md": (b"n", 0o644)}))
            binding = await _grant(
                client, scope, "reader", "artifact.viewer", _resource(scope, "skill", shared["artifact_id"])
            )

            async def statuses(ref: dict[str, Any]) -> list[int]:
                session = {"Cookie": f"{COOKIE_NAME}=reader"}
                return [
                    (
                        await client.get(f"/dashboard/skill-package/{view}?{_query(scope, ref)}", headers=session)
                    ).status_code
                    for view in ("manifest", "archive")
                ]

            assert await statuses(shared) == [200, 200]
            assert await statuses(private) == [403, 403]
            revoked = await client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": "revoke-skill-reader",
                },
            )
            assert revoked.status_code == 200, revoked.text
            assert await statuses(shared) == [403, 403]

    asyncio.run(scenario())


class _Browser:
    """Drive the real page against the in-process Server, optionally holding or replacing package responses."""

    def __init__(self, page: Any, client: TestClient, playwright: Any) -> None:
        self.page = page
        self.client = client
        self.expect = playwright.expect
        self.errors: list[Any] = []
        self.requests: list[str] = []
        self.downloads: list[Any] = []
        self.replies: dict[str, Any] = {}
        page.on("pageerror", lambda error: self.errors.append(error))
        page.on("download", lambda download: self.downloads.append(download))
        page.route("**/*", self._serve)

    def _serve(self, route: Any) -> None:
        url = route.request.url
        path = url.partition("?")[0].rpartition("/dashboard/")[2]
        if path.startswith("skill-package/"):
            self.requests.append(url)
        reply = self.replies.get(path)
        if reply is None:
            self.forward(route)
        else:
            reply(route)

    def forward(self, route: Any, **changes: Any) -> None:
        response = self.client.request(
            route.request.method, route.request.url, headers={"HX-Request": route.request.headers.get("hx-request", "")}
        )
        headers = {
            key: value for key, value in response.headers.items() if key not in {"content-length", "content-encoding"}
        }
        route.fulfill(**{"status": response.status_code, "headers": headers, "body": response.content, **changes})

    def open(self, scope: str, ref: dict[str, Any], origin: str = "http://testserver") -> None:
        self.page.goto(f"{origin}/dashboard/skill?{_query(scope, ref)}")

    @property
    def files(self) -> Any:
        return self.page.locator("[data-package-file]")

    @property
    def feedback(self) -> Any:
        return self.page.locator("[data-package-feedback]")

    @property
    def download(self) -> Any:
        return self.page.locator("[data-package-download]")

    @property
    def reload(self) -> Any:
        return self.page.locator("[data-package-reload]")

    def wait_until(self, condition: Callable[[], bool]) -> None:
        for _ in range(500):
            if condition():
                return
            self.page.wait_for_timeout(10)
        pytest.fail("The page did not send the expected request")

    def save(self) -> tuple[str, bytes]:
        with self.page.expect_download() as started:
            self.download.click()
        return started.value.suggested_filename, Path(started.value.path()).read_bytes()


@contextmanager
def _browser(client: TestClient) -> Iterator[_Browser]:
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            session = _Browser(browser.new_page(), client, playwright)
            yield session
            assert session.errors == []
        finally:
            browser.close()


# Browsers expose crypto.subtle on localhost, but not to a page served over plain HTTP from another host.
@pytest.mark.parametrize(("origin", "web_crypto"), [("http://testserver", False), ("http://localhost", True)])
def test_browser_saves_the_reviewed_revision_after_a_newer_one(
    dashboard: TestClient, origin: str, web_crypto: bool
) -> None:
    scope = create_scope(dashboard, "Browser Skill files")["scope_id"]
    first, second = _two_revisions(dashboard, scope)
    with _browser(dashboard) as session:
        session.page.add_init_script("""
            window.objectUrls = {created: 0, revoked: 0};
            const {createObjectURL, revokeObjectURL} = URL;
            URL.createObjectURL = blob => (objectUrls.created++, createObjectURL.call(URL, blob));
            URL.revokeObjectURL = url => (objectUrls.revoked++, revokeObjectURL.call(URL, url));
            const later = window.setTimeout;
            window.setTimeout = (work, delay, ...rest) => later(work, Math.min(delay || 0, 200), ...rest);
        """)
        session.open(scope, second, origin)
        session.expect(session.files).to_have_count(3)
        assert session.page.evaluate("Boolean(window.crypto.subtle)") is web_crypto

        session.page.locator("#revision-history > summary").click()
        session.page.locator(f'#revision-history a[href*="revision={first["revision"]}"][href$="#skill-files"]').click()
        session.expect(session.page.locator("#skill-files h2")).to_have_text("Package files · Revision 1")
        session.expect(session.files).to_have_count(2)
        filename, saved = session.save()

        assert filename == "release-check-r1.zip"
        assert saved == _stored_archive(dashboard, scope, first)
        session.expect(session.feedback).to_contain_text("The download has started.")
        session.page.wait_for_function("objectUrls.revoked === 1")
        assert session.page.evaluate("objectUrls.created") == 1
        assert [url.partition("/skill-package/")[2] for url in session.requests] == [
            f"manifest?{_query(scope, second)}",
            f"manifest?{_query(scope, first)}",
            f"archive?{_query(scope, first)}",
        ]


@pytest.mark.parametrize("view", ["archive", "manifest"])
@pytest.mark.parametrize("destination", ["revision", "skill", "scope"])
def test_browser_ignores_responses_from_an_earlier_selection(
    dashboard: TestClient, destination: str, view: str
) -> None:
    scope = create_scope(dashboard, "Late Skill responses")["scope_id"]
    first, second = _two_revisions(dashboard, scope)
    target, ref, files = scope, first, 2
    if destination == "skill":
        [ref] = _publish(dashboard, scope, _archive({f"assets/{name}.txt": (b"a", 0o644) for name in "ab"}))
        files = 4
    elif destination == "scope":
        target = create_scope(dashboard, "Next Skill Scope")["scope_id"]
        [ref] = _publish(dashboard, target, _archive({f"assets/{name}.txt": (b"a", 0o644) for name in "abcd"}))
        files = 6
    with _browser(dashboard) as session:
        # Deliver the earlier response late even though the page cancels its request.
        session.page.add_init_script("""
            const read = window.fetch;
            window.late = null;
            window.fetch = async (url, options) => {
                if (!window.hold || !url.includes("/skill-package/")) return read(url, options);
                window.hold = false;
                const response = await read(url, {...options, signal: undefined});
                await new Promise(resolve => { window.late = resolve; });
                return response;
            };
        """)
        session.open(scope, second)
        session.expect(session.files).to_have_count(3)
        session.page.evaluate("window.hold = true")
        (session.download if view == "archive" else session.reload).click()
        session.page.wait_for_function("Boolean(window.late)")
        # Hold the next page as well. Leaving must close the earlier selection before that page arrives.
        pages: list[Any] = []
        session.replies["skill"] = pages.append
        session.page.evaluate(
            "url => { htmx.ajax('GET', url, {source: '#workspace', target: '#workspace', swap: 'outerHTML'}); }",
            f"/dashboard/skill?{_query(target, ref)}",
        )
        session.wait_until(lambda: bool(pages))
        session.expect(session.files).to_have_count(0)
        session.page.evaluate("window.late()")
        session.page.wait_for_timeout(200)
        session.expect(session.files).to_have_count(0)
        session.forward(pages.pop())
        session.expect(session.files).to_have_count(files)
        assert session.page.locator("[data-package-manifest]").get_attribute("data-scope") == target
        assert session.downloads == []


def test_browser_restores_the_selected_files_when_navigation_fails(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Interrupted navigation")["scope_id"]
    first, second = _two_revisions(dashboard, scope)
    with _browser(dashboard) as session:
        session.open(scope, second)
        session.expect(session.files).to_have_count(3)
        session.replies["skill"] = lambda route: route.abort()
        session.page.locator("#revision-history > summary").click()
        session.page.locator(f'#revision-history a[href*="revision={first["revision"]}"][href$="#skill-files"]').click()
        session.wait_until(lambda: len(session.requests) == 2)
        assert session.requests[0] == session.requests[1]
        session.expect(session.files).to_have_count(3)
        assert session.save()[0] == "release-check-r2.zip"


def test_browser_saves_nothing_until_the_zip_matches_the_manifest(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Unverified Skill ZIP")["scope_id"]
    [ref] = _publish(dashboard, scope, _archive())
    stored = _stored_archive(dashboard, scope, ref)
    flipped = stored[:-1] + bytes([stored[-1] ^ 1])
    failures = [
        ({"body": flipped}, "does not match", 2),
        ({"body": stored[:-1]}, "does not match", 2),
        ({"body": b""}, "does not match", 2),
        ({"status": 503, "body": b""}, "could not be transferred", 2),
        (None, "could not be transferred", 2),
        ({"status": 401, "body": b""}, "Your session has ended", 0),
        ({"status": 403, "body": b""}, "do not have access", 0),
        ({"status": 404, "body": b""}, "This revision is unavailable", 0),
    ]
    with _browser(dashboard) as session:
        session.open(scope, ref)
        for changes, message, remaining in failures:
            session.expect(session.files).to_have_count(2)

            def reply(route: Any, changes: dict[str, Any] | None = changes) -> None:
                route.abort() if changes is None else session.forward(route, **changes)

            session.replies["skill-package/archive"] = reply
            session.download.click()
            session.expect(session.feedback).to_contain_text(message)
            session.expect(session.files).to_have_count(remaining)
            if not remaining:
                session.reload.click()
        session.page.wait_for_timeout(200)
        assert session.downloads == []

        session.replies.clear()
        session.expect(session.files).to_have_count(2)
        assert session.save()[1] == stored


def test_browser_distinguishes_manifest_failures_and_can_reload(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Unreadable Skill files")["scope_id"]
    first, second = _two_revisions(dashboard, scope)
    with _browser(dashboard) as session:
        session.open(scope, first)
        session.expect(session.files).to_have_count(2)
        foreign = dashboard.get(f"/dashboard/skill-package/manifest?{_query(scope, second)}").content
        for changes, message in (
            ({"status": 401}, "Your session has ended"),
            ({"status": 403}, "do not have access"),
            ({"status": 404}, "This revision is unavailable"),
            ({"status": 500}, "could not be transferred"),
            ({"body": foreign}, "could not be transferred"),
        ):
            session.replies["skill-package/manifest"] = lambda route, changes=changes: session.forward(route, **changes)
            session.reload.click()
            session.expect(session.feedback).to_contain_text(message)
            session.expect(session.files).to_have_count(0)
            session.expect(session.download).to_have_count(0)
        session.replies.clear()
        session.reload.click()
        session.expect(session.files).to_have_count(2)
        session.expect(session.feedback).to_have_text("")


def test_browser_downloads_once_for_repeated_clicks(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Repeated Skill clicks")["scope_id"]
    [ref] = _publish(dashboard, scope, _archive())
    with _browser(dashboard) as session:
        session.open(scope, ref)
        session.expect(session.files).to_have_count(2)
        with session.page.expect_download():
            session.download.evaluate("button => { button.click(); button.click(); }")
        session.expect(session.download).to_be_enabled()
        session.page.wait_for_timeout(200)
        assert len(session.downloads) == 1
        assert sum("/archive?" in url for url in session.requests) == 1


def test_browser_shows_hostile_names_without_running_them(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Hostile Skill names")["scope_id"]
    [ref] = _publish(dashboard, scope, _archive({HOSTILE: (b"x", 0o644)}))
    with _browser(dashboard) as session:
        session.open(scope, ref)
        session.expect(session.files).to_have_count(3)
        session.expect(session.files.nth(1).locator("bdi")).to_have_text(HOSTILE)
        assert session.page.locator("[data-skill-package] img").count() == 0
        assert session.page.evaluate("window.injected") is None


def test_browser_checks_a_large_package_without_blocking_the_page(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Large Skill package")["scope_id"]
    large = os.urandom(4 * 1024 * 1024 - 1024)
    [ref] = _publish(dashboard, scope, _archive({"assets/data.bin": (large, 0o644)}))
    stored = _stored_archive(dashboard, scope, ref)
    with _browser(dashboard) as session:
        session.open(scope, ref)
        session.expect(session.files).to_have_count(3)
        assert session.page.evaluate("window.crypto.subtle") is None
        # Count timers that run between the last archive byte and the finished check.
        session.page.evaluate("""() => {
            const read = Response.prototype.arrayBuffer;
            window.ticks = 0;
            Response.prototype.arrayBuffer = async function () {
                const body = await read.call(this);
                setInterval(() => { window.ticks += 1; }, 0);
                return body;
            };
        }""")
        assert session.save()[1] == stored
        assert session.page.evaluate("ticks") >= 4


def test_browser_digest_without_web_crypto_covers_every_padding_length(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill digest lengths")["scope_id"]
    [ref] = _publish(dashboard, scope, _archive())
    manifest = dashboard.get(f"/dashboard/skill-package/manifest?{_query(scope, ref)}").text
    with _browser(dashboard) as session:
        session.open(scope, ref)
        for size in (1, 55, 56, 63, 64, 65, 119, 120, 512 * 1024, 512 * 1024 + 60):
            body = os.urandom(size)
            described = re.sub(r'data-archive-size="\d+"', f'data-archive-size="{size}"', manifest)
            described = re.sub(
                r'data-archive-digest="\w+"', f'data-archive-digest="{hashlib.sha256(body).hexdigest()}"', described
            )
            session.replies = {
                "skill-package/manifest": lambda route, html=described: session.forward(route, body=html),
                "skill-package/archive": lambda route, body=body: session.forward(route, body=body),
            }
            session.reload.click()
            session.expect(session.page.locator(f'[data-archive-size="{size}"]')).to_have_count(1)
            assert session.save()[1] == body
