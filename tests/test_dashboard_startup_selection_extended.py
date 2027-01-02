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

"""Extended selection acceptance: persistence, authorization and bounded failure handling."""

import asyncio
import json
import re
from contextlib import contextmanager
from html import unescape
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant, _revoke
from tests.test_dashboard_startup_selection import bootstrap, fields, setup_memory, submit


def view(client, scope, ref):
    return client.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"},
    )


@contextmanager
def configured_server(database, token, limit):
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            runtime=RuntimeConfig(tag_max_per_artifact=limit),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        yield client


def test_lowered_limit_preserves_labels_and_does_not_bypass_removal_limit(tmp_path):
    token = token_urlsafe(24)
    database = tmp_path / "capacity.db"
    with configured_server(database, token, 32) as client:
        scope, ref, base = setup_memory(client)
        current = client.get(base + "/tags")
        assert (
            client.put(
                base + "/tags",
                json={"tags": ["Testing", "Ordinary", "bootstrap-context"]},
                headers={"If-Match": current.headers["ETag"]},
            ).status_code
            == 200
        )
    with configured_server(database, token, 1) as client:
        assert "resulting tag count exceeds" in view(client, scope, ref).text
        response = submit(client, fields(client, scope, ref, base, "remove"))
        assert response.status_code == 422
        assert "resulting tag count exceeds" in response.text
        assert client.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Ordinary", "Testing"]
    with configured_server(database, token, 2) as client:
        response = submit(client, fields(client, scope, ref, base, "remove"))
        assert response.status_code == 200, response.text
        assert client.get(base + "/tags").json()["tags"] == ["Ordinary", "Testing"]


@pytest.mark.parametrize("state", ["forgotten", "merged", "retired"])
def test_inactive_current_memories_are_read_only_in_page_and_post(dashboard, state):
    scope, ref, base = setup_memory(dashboard)
    if state == "forgotten":
        result = dashboard.post(
            "/v1/atomic-memory/lifecycle",
            json={"scope_id": scope, "target": {"artifact": ref, "state_version": 0}, "state": "forgotten"},
        )
    else:
        other = dashboard.post(
            "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Other merge input"}
        ).json()["records"][0]
        result = dashboard.post(
            "/v1/atomic-memory/merges",
            json={
                "scope_id": scope,
                "inputs": [
                    {"artifact": ref, "state_version": 0},
                    {"artifact": other["artifact"], "state_version": other["state_version"]},
                ],
                "content": {"kind": "fact", "text": "Merged test conventions"},
            },
        )
        assert result.status_code == 200, result.text
        if state == "retired":
            ref = next(item["artifact"] for item in result.json()["records"] if item["state"] == "active")
            base = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
            result = dashboard.post(
                "/v1/atomic-memory/restorations",
                json={"scope_id": scope, "target": {"artifact_id": ref["artifact_id"]}, "operation": "undo_merge"},
            )
    assert result.status_code == 200, result.text
    current = dashboard.get(base + "/state").json()
    assert current["state"] == state
    before = dashboard.get(base + "/tags").json()["tags"]
    page = view(dashboard, scope, current["artifact"])
    assert "data-startup-form" not in page.text
    assert "read-only" in page.text
    assert submit(dashboard, fields(dashboard, scope, current["artifact"], base)).status_code == 409
    assert dashboard.get(base + "/tags").json()["tags"] == before


def test_selection_survives_later_revision_and_host_stays_opt_in(dashboard):
    scope, ref, base = setup_memory(dashboard)
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 200
    head = dashboard.get(base)
    result = dashboard.put(
        base,
        json={"content": {"kind": "fact", "text": "Run the supported test suite with make test"}},
        headers={"If-Match": head.headers["ETag"]},
    )
    assert result.status_code == 200, result.text
    current = dashboard.get(base + "/state").json()["artifact"]
    assert current["revision"] > ref["revision"]
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]
    assert bootstrap(dashboard, scope)["items"][0]["artifact"] == current
    disabled = dashboard.post(
        "/v1/context/bootstrap",
        json={
            "scope_id": scope,
            "enabled": False,
            "lifecycle": "startup",
            "integration": "acceptance",
            "event_id": "disabled-after-selection",
        },
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "skipped"
    assert not disabled.json()["items"]
    historical = view(dashboard, scope, ref)
    assert "Historical revision" in historical.text
    assert "data-startup-form" not in historical.text


def test_exact_artifact_share_needs_no_scope_permission(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    original = fields(dashboard, scope, ref, base)
    reader = {"type": "user", "id": "exact-startup-reader"}
    _grant(
        dashboard,
        reader,
        {
            "type": "artifact",
            "scope_id": scope,
            "identity": {"family": "atomic-memory", "artifact_id": ref["artifact_id"]},
        },
        "artifact.viewer",
    )
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
    assert dashboard.get(f"/v1/scopes/{scope}").status_code == 403
    page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"]}
    )
    assert page.status_code == 200, page.text
    selection = view(dashboard, scope, ref)
    assert selection.status_code == 200
    assert "Not selected for startup" in selection.text
    assert submit(dashboard, original).status_code == 403


def test_former_contributor_can_edit_own_memory_without_scope_access(dashboard, monkeypatch):
    scope, _ref, _base = setup_memory(dashboard)
    author = {"type": "user", "id": "former-startup-contributor"}
    binding = _grant(dashboard, author, {"type": "scope", "scope_id": scope}, "scope.contributor")
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**author))
        result = dashboard.post(
            "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Owned test convention"}
        )
        assert result.status_code == 200, result.text
        ref = result.json()["records"][0]["artifact"]
        base = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
        data = fields(dashboard, scope, ref, base)
    _revoke(dashboard, binding)
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**author))
    assert dashboard.get(f"/v1/scopes/{scope}").status_code == 403
    assert "data-startup-form" in view(dashboard, scope, ref).text
    assert submit(dashboard, data).status_code == 200
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context"]


def test_revoked_share_rejects_old_confirmation(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    reader = {"type": "user", "id": "former-startup-viewer"}
    binding = _grant(
        dashboard,
        reader,
        {
            "type": "artifact",
            "scope_id": scope,
            "identity": {"family": "atomic-memory", "artifact_id": ref["artifact_id"]},
        },
        "artifact.viewer",
    )
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
        assert view(dashboard, scope, ref).status_code == 200
    _revoke(dashboard, binding)
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
        assert view(dashboard, scope, ref).status_code == 403
        assert submit(dashboard, data).status_code == 403
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_changed_write_verdict_rejects_previously_opened_form(dashboard, monkeypatch):
    from powercontext.server.dashboard import startup_selection

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    assert "data-startup-form" in view(dashboard, scope, ref).text

    async def denied(*args):
        return False

    # Simulated changed permission verdict, not a claim that ownership is revocable by role binding.
    monkeypatch.setattr(startup_selection, "replace_allowed", denied)
    assert submit(dashboard, data).status_code == 403
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


@pytest.mark.parametrize("malformation", ["missing_etag", "invalid_labels", "not_a_list"])
def test_malformed_tag_read_is_handled_without_false_unselected(dashboard, monkeypatch, malformation):
    scope, ref, _base = setup_memory(dashboard)
    original = DashboardAPI.send

    async def malformed(self, method, path, payload=None, headers=None):
        if method == "GET" and path.endswith("/tags"):
            labels = {
                "missing_etag": ["Testing"],
                "invalid_labels": [" duplicate", "Testing"],
                "not_a_list": "xyz",
            }[malformation]
            return httpx.Response(
                200, json={"tags": labels}, headers={} if malformation == "missing_etag" else {"ETag": '"opaque"'}
            )
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", malformed)
    result = view(dashboard, scope, ref)
    assert result.status_code == 503, result.text
    assert "Not selected for startup" not in result.text
    assert "data-startup-form" not in result.text


@pytest.mark.parametrize("fault", ["timeout", "write_503", "readback_timeout"])
def test_failure_phase_is_reported_without_retry(dashboard, monkeypatch, fault):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send
    writes = []

    async def broken(self, method, path, payload=None, headers=None):
        if method == "PUT" and path.endswith("/tags"):
            writes.append(path)
            result = await original(self, method, path, payload, headers)
            if fault == "timeout":
                raise TimeoutError
            if fault == "write_503":
                return httpx.Response(503)
            return result
        if writes and method == "GET" and path.endswith("/tags") and fault == "readback_timeout":
            raise TimeoutError
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", broken)
    result = submit(dashboard, data)
    assert result.status_code == 503
    assert len(writes) == 1
    assert (
        "service accepted the change" if fault == "readback_timeout" else "operation outcome is unknown"
    ) in result.text
    assert "readback verified" not in result.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]


def test_slow_request_body_is_bounded_before_any_write(dashboard, monkeypatch):
    from powercontext.server.dashboard import startup_selection

    _scope, _ref, base = setup_memory(dashboard)
    monkeypatch.setattr(startup_selection, "READ_SECONDS", 0.01)

    async def scenario():
        async def body():
            yield b"scope="
            await asyncio.sleep(0.1)
            yield b"unfinished"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dashboard.app),
            base_url="http://testserver",
            headers=dict(dashboard.headers),
        ) as client:
            return await client.post(
                "/dashboard/notes/startup?lang=en",
                content=body(),
                headers={"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"},
            )

    response = dashboard.portal.call(scenario)
    assert response.status_code == 503
    assert "No tag write was sent" in response.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_response_order_and_spelling_are_verified_as_a_complete_set(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def reversed_labels(self, method, path, payload=None, headers=None):
        result = await original(self, method, path, payload, headers)
        if method == "GET" and path.endswith("/tags"):
            result = httpx.Response(
                200, json={**result.json(), "tags": list(reversed(result.json()["tags"]))}, headers=result.headers
            )
        return result

    monkeypatch.setattr(DashboardAPI, "send", reversed_labels)
    result = submit(dashboard, data)
    assert result.status_code == 200, result.text
    assert "readback verified" in result.text


def test_ordinary_display_spelling_changed_after_write_is_not_success(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def competing(self, method, path, payload=None, headers=None):
        result = await original(self, method, path, payload, headers)
        if method == "PUT" and path.endswith("/tags"):
            later = await original(
                self, "PUT", path, {"tags": ["bootstrap-context", "TESTING"]}, {"If-Match": result.headers["ETag"]}
            )
            assert later.status_code == 200
        return result

    monkeypatch.setattr(DashboardAPI, "send", competing)
    result = submit(dashboard, data)
    assert result.status_code == 409
    assert "Nothing was rolled back" in result.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "TESTING"]


@pytest.mark.parametrize(
    "case, status",
    [
        ("missing", 428),
        ("empty", 428),
        ("duplicate", 422),
        ("unknown", 422),
        ("control", 422),
        ("action", 422),
        ("negative_version", 422),
        ("huge_version", 422),
        ("oversized", 413),
        ("utf8", 422),
    ],
)
def test_form_admission_is_bounded_and_sends_no_write(dashboard, case, status):
    from urllib.parse import urlencode

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    if case == "missing":
        del data["etag"]
    else:
        data.update(
            {
                "empty": {"etag": ""},
                "control": {"etag": '"value\nheader"'},
                "action": {"action": "toggle"},
                "negative_version": {"state_version": "-1"},
                "huge_version": {"state_version": "9" * 20},
            }.get(case, {})
        )
    body = urlencode(data).encode()
    if case == "duplicate":
        body += b"&scope=duplicate"
    elif case == "unknown":
        body += b"&unexpected=1"
    elif case == "oversized":
        body += b"&padding=" + b"x" * 8192
    elif case == "utf8":
        body = b"\xff"
    response = dashboard.post(
        "/dashboard/notes/startup?lang=en",
        content=body,
        headers={"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == status, response.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_unicode_display_tags_and_case_equivalent_startup_survive_removal(dashboard):
    scope, ref, base = setup_memory(dashboard)
    current = dashboard.get(base + "/tags")
    ordinary = ["Straße", "Café"]
    result = dashboard.put(
        base + "/tags", json={"tags": [*ordinary, "Bootstrap-Context"]}, headers={"If-Match": current.headers["ETag"]}
    )
    assert result.status_code == 200
    assert submit(dashboard, fields(dashboard, scope, ref, base, "remove")).status_code == 200
    assert set(dashboard.get(base + "/tags").json()["tags"]) == set(ordinary)


def test_tag_content_aba_has_the_documented_etag_semantics(dashboard):
    scope, ref, base = setup_memory(dashboard)
    old = fields(dashboard, scope, ref, base)
    changed = dashboard.put(base + "/tags", json={"tags": ["Other"]}, headers={"If-Match": old["etag"]})
    assert changed.status_code == 200
    restored = dashboard.put(base + "/tags", json={"tags": ["Testing"]}, headers={"If-Match": changed.headers["ETag"]})
    assert restored.status_code == 200 and restored.headers["ETag"] == old["etag"]
    assert submit(dashboard, old).status_code == 200


@pytest.mark.parametrize("path", ["/dashboard/notes/startup", "/dashboard/notes/startup-page"])
def test_streamed_body_respects_the_deployment_ceiling(tmp_path, path):
    from powercontext.server.settings import HttpConfig

    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'small-body.db'}"),
            http=HttpConfig(max_request_body_bytes=1024),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        _scope, _ref, base = setup_memory(client)

        async def scenario():
            async def body():
                yield b"x" * 600
                yield b"x" * 600

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=dict(client.headers)
            ) as connection:
                return await connection.post(
                    path,
                    content=body(),
                    headers={"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"},
                )

        assert client.portal is not None
        response = client.portal.call(scenario)
        assert response.status_code == 413
        assert client.get(base + "/tags").json()["tags"] == ["Testing"]


def test_prewrite_deadline_cannot_send_a_tag_update(dashboard, monkeypatch):
    from powercontext.server.dashboard import startup_selection

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    monkeypatch.setattr(startup_selection, "WRITE_SECONDS", 0.02)
    original = DashboardAPI.send
    writes = []

    async def slow(self, method, path, payload=None, headers=None):
        if method == "GET" and path.endswith("/tags"):
            await asyncio.sleep(0.1)
        if method == "PUT":
            writes.append(path)
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", slow)
    response = submit(dashboard, data)
    assert response.status_code == 503
    assert "No tag write was sent" in response.text
    assert not writes


def test_return_navigation_rejects_unsafe_or_invalid_destinations(dashboard):
    from powercontext.server.dashboard.navigation import reading_return

    scope, ref, _base = setup_memory(dashboard)
    safe = f"/dashboard/notes?scope={scope}&artifact={ref['artifact_id']}&revision=1&q=Release&mode=fts&notes_page=2"
    assert reading_return(safe) == safe
    for destination in [
        "https://outside.example" + safe,
        "//outside.example" + safe,
        safe + "&q=duplicate",
        safe.replace("notes_page=2", "notes_page=0"),
        safe + "&unexpected=1",
    ]:
        assert reading_return(destination) is None


@pytest.mark.parametrize("action", ["add", "remove"])
@pytest.mark.parametrize("path", ["/dashboard/notes/startup", "/dashboard/notes/startup-page"])
def test_put_conflict_invalidates_selection_without_claiming_unknown_write(dashboard, monkeypatch, action, path):
    scope, ref, base = setup_memory(dashboard)
    if action == "remove":
        initial = dashboard.get(base + "/tags")
        assert (
            dashboard.put(
                base + "/tags",
                json={"tags": ["Testing", "bootstrap-context"]},
                headers={"If-Match": initial.headers["ETag"]},
            ).status_code
            == 200
        )
    data = fields(dashboard, scope, ref, base, action)
    wanted = ["Testing", "bootstrap-context"] if action == "add" else ["Testing"]
    original = DashboardAPI.send
    attempts = []

    async def competing(self, method, target, payload=None, headers=None):
        if method == "PUT" and target.endswith("/tags"):
            attempts.append(target)
            other = await original(self, method, target, {"tags": wanted}, headers)
            assert other.status_code == 200
        return await original(self, method, target, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", competing)
    response = dashboard.post(
        path,
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "lang": "en"},
        data=data,
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 412
    assert 'data-startup-state="unknown"' in response.text
    assert "This update was not written" in response.text
    assert "operation outcome is unknown" not in response.text
    assert "readback verified" not in response.text
    assert "data-startup-form" not in response.text
    assert len(attempts) == 1
    assert set(dashboard.get(base + "/tags").json()["tags"]) == set(wanted)


def test_notes_return_context_preserves_search_and_filters(dashboard):
    from powercontext.server.dashboard.navigation import (
        NOTES_STARTUP_PAGE_PATH,
        notes_browsing_return,
        reading_return,
        retarget_notes_return,
    )

    scope, ref, _base = setup_memory(dashboard)
    original = "/dashboard/notes?" + urlencode({
        "scope": scope,
        "period": "30d",
        "lang": "en",
        "theme": "dark",
        "artifact": ref["artifact_id"],
        "revision": str(ref["revision"]),
        "q": "Release",
        "mode": "fts",
        "note_state": "active",
        "notes_page": "2",
        "notes_cursor": "cursor-value",
        "notes_history": "[]",
        "compare": "1",
        "notes_revision_cursor": "old-revision-cursor",
    })
    canonical = reading_return(original)
    assert canonical is not None
    assert notes_browsing_return(original, scope=scope) == canonical
    assert notes_browsing_return(original, scope="other") is None
    target = retarget_notes_return(original, scope=scope, artifact=ref["artifact_id"], revision=ref["revision"] + 1)
    assert target is not None
    query = parse_qs(urlsplit(target).query)
    assert query["revision"] == [str(ref["revision"] + 1)]
    assert query["q"] == ["Release"]
    assert query["mode"] == ["fts"]
    assert query["note_state"] == ["active"]
    assert query["notes_page"] == ["2"]
    assert query["notes_cursor"] == ["cursor-value"]
    assert query["notes_history"] == ["[]"]
    assert query["period"] == ["30d"]
    assert query["theme"] == ["dark"]
    assert "compare" not in query
    assert "notes_revision_cursor" not in query
    assert notes_browsing_return(original, scope=scope) == canonical
    assert (
        retarget_notes_return(
            "https://outside.example" + original, scope=scope, artifact=ref["artifact_id"], revision=2
        )
        is None
    )
    assert (
        retarget_notes_return(
            original.replace(f"scope={scope}", "scope=other"), scope=scope, artifact=ref["artifact_id"], revision=2
        )
        is None
    )

    startup_page = (
        NOTES_STARTUP_PAGE_PATH
        + "?"
        + urlencode({
            "scope": scope,
            "artifact": ref["artifact_id"],
            "revision": str(ref["revision"]),
            "lang": "en",
            "return_to": canonical,
        })
    )
    validated = reading_return(startup_page)
    assert validated is not None
    nested = parse_qs(urlsplit(validated).query)["return_to"][0]
    assert parse_qs(urlsplit(nested).query)["q"] == ["Release"]
    invalid_nested = startup_page.replace(
        urlencode({"return_to": canonical}),
        urlencode({"return_to": "https://outside.example/dashboard/notes"}),
    )
    cleaned = reading_return(invalid_nested)
    assert cleaned is not None
    assert "return_to=" not in cleaned


def test_standalone_return_preserves_list_and_search_context(dashboard):
    from powercontext.server.dashboard.navigation import (
        NOTES_STARTUP_PAGE_PATH,
        notes_browsing_return,
        reading_return,
    )

    scope, ref, _base = setup_memory(dashboard)
    search = "/dashboard/notes?" + urlencode({
        "scope": scope,
        "period": "30d",
        "lang": "en",
        "q": "Release",
        "mode": "fts",
        "note_state": "active",
        "notes_page": "2",
        "notes_history": "[]",
    })
    assert notes_browsing_return(search, scope=scope) == search
    assert reading_return(search) == search
    params = {
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": "1",
        "lang": "en",
        "return_to": search,
    }
    target = NOTES_STARTUP_PAGE_PATH + "?" + urlencode(params)
    validated = reading_return(target)
    assert validated is not None
    assert parse_qs(urlsplit(validated).query)["return_to"] == [search]

    page = dashboard.get(target)
    assert page.status_code == 200, page.text
    hrefs = [unescape(href) for href in re.findall(r'href="([^"]+)"', page.text)]
    assert any(
        href.startswith("/dashboard/notes?")
        and parse_qs(urlsplit(href).query).get("q") == ["Release"]
        and parse_qs(urlsplit(href).query).get("mode") == ["fts"]
        for href in hrefs
    )


def test_standalone_list_return_survives_login_recovery(dashboard, monkeypatch):
    from powercontext.server.dashboard.api import ReadError

    scope, ref, _base = setup_memory(dashboard)
    search = "/dashboard/notes?" + urlencode({
        "scope": scope,
        "lang": "en",
        "q": "Release",
        "mode": "fts",
    })
    target = "/dashboard/notes/startup-page?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": "1",
        "lang": "en",
        "return_to": search,
    })
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    try:
        login = dashboard.get(target)
    finally:
        dashboard.headers["Authorization"] = "Bearer " + token
    assert login.status_code == 401
    next_match = re.search(r'name="next" value="([^"]*)"', login.text)
    assert next_match is not None
    next_url = unescape(next_match[1])
    assert urlsplit(next_url).path == "/dashboard/notes/startup-page"
    assert parse_qs(urlsplit(next_url).query)["return_to"] == [search]

    original = DashboardAPI.atomic_memory_get

    async def expired(*args, **kwargs):
        raise ReadError(401, "unauthorized")

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", expired)
    response = dashboard.get(target)
    assert response.status_code == 401
    next_match = re.search(r'name="next" value="([^"]*)"', response.text)
    assert next_match is not None
    next_url = unescape(next_match[1])
    assert urlsplit(next_url).path == "/dashboard/notes/startup-page"
    assert parse_qs(urlsplit(next_url).query)["return_to"] == [search]
    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", original)


@pytest.mark.parametrize("path", ["/dashboard/notes", "/dashboard/profile", "/dashboard/handoff-detail"])
@pytest.mark.parametrize("nested", ["https://outside.example/", "//outside.example/", "/dashboard/handoff?scope=other"])
def test_reading_destinations_remove_invalid_nested_returns(path, nested):
    from starlette.requests import Request

    from powercontext.server.dashboard.navigation import reading_return, request_reading_return

    params = {"scope": "review-scope", "revision": "1", "lang": "en", "return_to": nested}
    if path != "/dashboard/profile":
        params["artifact"] = "review-memory"
    query = urlencode(params)
    request = Request({"type": "http", "method": "GET", "path": path, "query_string": query.encode(), "headers": []})
    for destination in (reading_return(path + "?" + query), request_reading_return(request)):
        assert destination is not None
        assert "return_to" not in parse_qs(urlsplit(destination).query)
    valid_path = "/dashboard/profile" if path == "/dashboard/profile" else "/dashboard/handoff"
    valid = (
        valid_path
        + "?"
        + urlencode(
            {"scope": params["scope"], "view": "history"}
            if path == "/dashboard/profile"
            else {"scope": params["scope"], "cursor": "position"}
        )
    )
    kept = reading_return(path + "?" + urlencode(params | {"return_to": valid}))
    assert kept is not None
    assert parse_qs(urlsplit(kept).query)["return_to"] == [valid]


@pytest.mark.parametrize(
    "path,extra",
    [
        ("/dashboard/notes", "q=first&q=second"),
        ("/dashboard/notes", "scope=other"),
        ("/dashboard/notes/startup-page", "lang=zh"),
        ("/dashboard/profile", "revision=2"),
        ("/dashboard/handoff-download", "lang=zh"),
        ("/dashboard/evidence/sources", "origin=notes&lang=zh"),
    ],
)
def test_request_return_rejects_duplicates_before_projection(path, extra):
    from starlette.requests import Request

    from powercontext.server.dashboard.navigation import request_reading_return

    query = (
        urlencode({"scope": "review-scope", "artifact": "review-memory", "revision": "1", "lang": "en"}) + "&" + extra
    )
    request = Request({"type": "http", "method": "GET", "path": path, "query_string": query.encode(), "headers": []})
    assert request_reading_return(request) is None


def test_standalone_startup_page_flow_navigation_and_errors(dashboard):
    from powercontext.server.dashboard.navigation import NOTES_STARTUP_PAGE_PATH

    scope, ref, base = setup_memory(dashboard)
    safe_return = "/dashboard/notes?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": str(ref["revision"]),
        "lang": "en",
        "q": "Release",
        "mode": "fts",
    })
    page_params = {
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": str(ref["revision"]),
        "lang": "en",
        "return_to": safe_return,
    }
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    try:
        login = dashboard.get(NOTES_STARTUP_PAGE_PATH, params=page_params)
        assert login.status_code == 401
        next_match = re.search(r'name="next" value="([^"]*)"', login.text)
        assert next_match is not None
        next_url = unescape(next_match.group(1))
        next_parts = urlsplit(next_url)
        assert next_parts.path == NOTES_STARTUP_PAGE_PATH
        assert parse_qs(next_parts.query)["scope"] == [scope]
        assert parse_qs(parse_qs(next_parts.query)["return_to"][0].split("?", 1)[1])["q"] == ["Release"]
    finally:
        dashboard.headers["Authorization"] = "Bearer " + token

    page = dashboard.get(NOTES_STARTUP_PAGE_PATH, params=page_params)
    assert page.status_code == 200, page.text
    assert "<!doctype html>" in page.text.lower()
    assert "startup-selection.js" not in page.text
    assert "data-startup-panel" in page.text
    assert "data-startup-target" in page.text
    assert scope in page.text
    assert ref["artifact_id"] in page.text
    assert "Run tests with make test" in page.text
    assert "data-startup-confirm" in page.text
    action_match = re.search(r'<form[^>]*data-startup-form[^>]*action="([^"]+)"', page.text)
    assert action_match is not None
    action = unescape(action_match.group(1))
    assert urlsplit(action).path == NOTES_STARTUP_PAGE_PATH

    data = fields(dashboard, scope, ref, base)
    added = dashboard.post(action, data=data, headers={"Origin": "http://testserver"})
    assert added.status_code == 200, added.text
    assert "<!doctype html>" in added.text.lower()
    assert "readback verified" in added.text
    assert "data-startup-form" not in added.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]
    assert dashboard.get(base).json()["revision"] == ref["revision"]

    refreshed = dashboard.get(NOTES_STARTUP_PAGE_PATH, params=page_params)
    assert refreshed.status_code == 200
    assert "Selected for startup" in refreshed.text
    assert "data-startup-form" in refreshed.text

    conflict = dashboard.post(action, data=data, headers={"Origin": "http://testserver"})
    assert conflict.status_code == 412, conflict.text
    assert "Tags changed elsewhere" in conflict.text
    assert "data-startup-form" not in conflict.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]

    cross_origin = dashboard.post(action, data=data, headers={"Origin": "http://outside.example"})
    assert cross_origin.status_code == 403, cross_origin.text
    assert "<!doctype html>" in cross_origin.text.lower()
    missing = {key: value for key, value in data.items() if key != "etag"}
    precondition = dashboard.post(action, data=missing, headers={"Origin": "http://testserver"})
    assert precondition.status_code == 428, precondition.text
    assert "<!doctype html>" in precondition.text.lower()


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_standalone_handler_login_returns_to_settings_without_replaying(dashboard, monkeypatch, method):
    from powercontext.server.dashboard.api import ReadError

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    params = {"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "lang": "en"}
    detail = "/dashboard/notes?" + urlencode(params | {"q": "Release", "mode": "fts"})
    target = "/dashboard/notes/startup-page?" + urlencode(params | {"return_to": detail})
    original = DashboardAPI.atomic_memory_get

    async def expired(*args, **kwargs):
        raise ReadError(401, "unauthorized")

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", expired)
    response = dashboard.request(
        method, target, data=data if method == "POST" else None, headers={"Origin": "http://testserver"}
    )
    assert response.status_code == 401
    next_match = re.search(r'name="next" value="([^"]*)"', response.text)
    assert next_match is not None
    next_url = unescape(next_match[1])
    assert urlsplit(next_url).path == "/dashboard/notes/startup-page"
    assert parse_qs(urlsplit(next_url).query)["return_to"] == [detail]
    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", original)
    resumed = dashboard.get(next_url)
    assert resumed.status_code == 200
    assert "Not selected for startup" in resumed.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_long_nested_search_survives_login_and_retains_limits(dashboard):
    from powercontext.server.dashboard.navigation import reading_return

    scope, ref, _base = setup_memory(dashboard)
    params = {"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "lang": "en"}
    detail = "/dashboard/notes?" + urlencode(
        params | {"q": "测" * 1700, "mode": "fts", "notes_history": '[null,"cursor"]'}
    )
    assert reading_return(detail) is not None
    target = "/dashboard/notes/startup-page?" + urlencode(params | {"return_to": detail})
    assert len(target) > 16384
    validated = reading_return(target)
    assert validated is not None
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    try:
        login = dashboard.get(target)
        assert login.status_code == 401
        next_match = re.search(r'name="next" value="([^"]*)"', login.text)
        assert next_match is not None
        next_url = unescape(next_match[1])
        assert parse_qs(urlsplit(next_url).query)["return_to"] == [detail]
        # Include the maximum admitted credential length and escaping, not just a short fixture token.
        body = urlencode({"token": "/" * 4096, "next": next_url})
        assert len(body) > 32768
        saved = dashboard.post(
            "/dashboard/session", content=body, headers={"Origin": "http://testserver"}, follow_redirects=False
        )
        assert saved.status_code == 303
        assert urlsplit(saved.headers["location"]).path == urlsplit(validated).path
        assert parse_qs(urlsplit(saved.headers["location"]).query) == parse_qs(urlsplit(validated).query)
        resumed = dashboard.post(
            "/dashboard/session",
            data={"token": token, "next": next_url},
            headers={"Origin": "http://testserver"},
        )
        assert resumed.status_code == 200
        assert resumed.url.path == "/dashboard/notes/startup-page"
        assert parse_qs(resumed.url.query.decode())["return_to"] == [detail]
        assert "Run tests with make test" in resumed.text
        dashboard.cookies.clear()
    finally:
        dashboard.headers["Authorization"] = "Bearer " + token
    assert reading_return(detail + "&q=duplicate") is None
    assert reading_return("/dashboard/notes?" + urlencode(params | {"q": "测" * 2000})) is None
    assert reading_return(target + "&unexpected=" + "x" * 60000) is None


def test_long_notes_return_survives_login_within_its_envelope(dashboard):
    from powercontext.server.dashboard.navigation import reading_return

    scope, _ref, _base = setup_memory(dashboard)
    history = [" " * 3000 for _ in range(4)]
    detail = "/dashboard/notes?" + urlencode({
        "scope": scope,
        "lang": "en",
        "notes_history": json.dumps(history),
    })
    validated = reading_return(detail)
    assert validated is not None
    assert len(validated) > 12000
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    try:
        body = urlencode({"token": token, "next": validated})
        assert len(body) > 32768
        saved = dashboard.post(
            "/dashboard/session",
            content=body,
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert saved.status_code == 303, saved.text
        assert saved.headers["location"] == validated
    finally:
        dashboard.headers["Authorization"] = "Bearer " + token


@pytest.mark.parametrize(
    "next_url",
    ["", "https://outside.example/", "/dashboard/notes/startup-page?scope=bad", "/dashboard/notes?scope=test"],
)
def test_large_login_envelope_requires_valid_standalone_destination(dashboard, next_url):
    body = urlencode({"token": "x" * 32768, "next": next_url})
    response = dashboard.post("/dashboard/session", content=body, headers={"Origin": "http://testserver"})
    assert response.status_code == 413


@pytest.mark.parametrize("scope_id", ["scope-中文", "scope with space"])
def test_opaque_scope_ids_support_startup_selection(dashboard, monkeypatch, scope_id):
    monkeypatch.setattr(dashboard.app.state.application.scopes, "_id_factory", lambda: scope_id)
    scope, ref, base = setup_memory(dashboard)
    assert scope == scope_id
    page = view(dashboard, scope, ref)
    assert page.status_code == 200, page.text
    assert "data-startup-form" in page.text
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 200
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]
    standalone = dashboard.get(
        "/dashboard/notes/startup-page",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"},
    )
    assert standalone.status_code == 200, standalone.text
    assert "Selected for startup" in standalone.text


@pytest.mark.parametrize("scope_id", ["scope\nline", "scope\tline", "scope\x7fline"])
@pytest.mark.parametrize("path", ["/dashboard/notes/startup", "/dashboard/notes/startup-page"])
def test_control_characters_in_scope_ids_are_rejected(dashboard, scope_id, path):
    response = dashboard.get(
        path,
        params={"scope": scope_id, "artifact": "a" * 32, "revision": "1", "lang": "en"},
    )
    assert response.status_code == 422
    assert "data-startup-form" not in response.text


def test_standalone_old_post_can_be_accepted_again_after_tag_aba(dashboard):
    scope, ref, base = setup_memory(dashboard)
    old = fields(dashboard, scope, ref, base)
    target = "/dashboard/notes/startup-page?" + urlencode({
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": "1",
        "lang": "en",
    })
    response = dashboard.post(target, data=old, headers={"Origin": "http://testserver"})
    assert response.status_code == 200
    selected = dashboard.get(base + "/tags")
    reverted = dashboard.put(base + "/tags", json={"tags": ["Testing"]}, headers={"If-Match": selected.headers["ETag"]})
    assert reverted.status_code == 200
    assert reverted.headers["ETag"] == old["etag"]
    repeated = dashboard.post(target, data=old, headers={"Origin": "http://testserver"})
    assert repeated.status_code == 200
    assert "readback verified" in repeated.text
    assert set(dashboard.get(base + "/tags").json()["tags"]) == {"Testing", "bootstrap-context"}


def test_standalone_target_preview_is_escaped_and_hidden_after_read_denial(dashboard, monkeypatch):
    from powercontext.server.dashboard.api import ReadError

    scope, ref, _base = setup_memory(dashboard)
    original = DashboardAPI.atomic_memory_get

    async def marked(self, *args):
        note = await original(self, *args)
        return note | {"text": "<img src=x onerror=alert(1)>" + "x" * 3000}

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", marked)
    params = {"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "lang": "en"}
    page = dashboard.get("/dashboard/notes/startup-page", params=params)
    assert "&lt;img src=x onerror=alert(1)&gt;" in page.text
    assert "<img src=x" not in page.text
    assert "x" * 2001 not in page.text

    async def denied(*args):
        raise ReadError(403, "forbidden")

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", denied)
    page = dashboard.get("/dashboard/notes/startup-page", params=params)
    assert page.status_code == 403
    assert "data-startup-target" not in page.text
    assert "onerror" not in page.text


@pytest.mark.parametrize(
    "language, selected, confirm",
    [("en", "Selected for startup", "future revisions"), ("zh", "已选择为启动候选", "后续版本")],
)
def test_localized_selection_has_complete_confirmation(dashboard, language, selected, confirm):
    scope, ref, base = setup_memory(dashboard)
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 200
    response = dashboard.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": language},
    )
    assert response.status_code == 200
    assert selected in response.text
    ordinary = dashboard.get(base + "/tags")
    assert (
        dashboard.put(
            base + "/tags", json={"tags": ["Testing"]}, headers={"If-Match": ordinary.headers["ETag"]}
        ).status_code
        == 200
    )
    response = dashboard.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": language},
    )
    assert confirm in response.text


def test_write_permission_rejected_by_tag_api_has_specific_feedback(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def denied(self, method, path, payload=None, headers=None):
        if method == "PUT" and path.endswith("/tags"):
            return httpx.Response(403)
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", denied)
    result = submit(dashboard, data)
    assert result.status_code == 403
    assert "requested access is not authorized" in result.text
    assert "data-startup-form" not in result.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_cancelled_prewrite_request_propagates_without_writing(dashboard, monkeypatch):
    from urllib.parse import urlencode

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def scenario():
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def paused(self, method, path, payload=None, headers=None):
            if method == "GET" and path.endswith("/tags"):
                entered.set()
                await resume.wait()
            return await original(self, method, path, payload, headers)

        monkeypatch.setattr(DashboardAPI, "send", paused)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dashboard.app),
            base_url="http://testserver",
            headers=dict(dashboard.headers),
        ) as connection:
            task = asyncio.create_task(
                connection.post(
                    "/dashboard/notes/startup",
                    content=urlencode(data),
                    headers={"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"},
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    dashboard.portal.call(scenario)
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]
