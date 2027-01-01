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

"""Verify Dashboard session startup selection (`bootstrap-context` tag) end to end."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant


class _StartupFormParser(HTMLParser):
    """Extract the first startup-selection form from the desktop note-reading panel."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_reading = False
        self._reading_depth = 0
        self._in_form = False
        self.action: str | None = None
        self.inputs: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "section" and attr_map.get("id") == "note-reading":
            self._in_reading = True
            self._reading_depth = 1
            return
        if self._in_reading:
            self._reading_depth += 1
        if self._in_reading and tag == "form" and "data-startup-form" in attr_map and self.action is None:
            self._in_form = True
            self.action = attr_map.get("action") or ""
            return
        if self._in_form and tag == "input":
            name = attr_map.get("name")
            if name:
                self.inputs[name] = attr_map.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if self._in_form and tag == "form":
            self._in_form = False
        if self._in_reading:
            self._reading_depth -= 1
            if self._reading_depth == 0:
                self._in_reading = False


def _note_reading_html(html: str) -> str:
    marker = 'id="note-reading"'
    assert marker in html
    tail = html.split(marker, 1)[1]
    return tail.split("</article>", 1)[0]


def _extract_startup_form(html: str) -> tuple[str, dict[str, str]]:
    parser = _StartupFormParser()
    parser.feed(html)
    assert parser.action is not None, "Expected startup-selection form in #note-reading"
    return parser.action, parser.inputs


def _create_memory(
    client: TestClient,
    scope_id: str,
    text: str,
    *,
    kind: str = "convention",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    created = client.post(
        f"/v1/scopes/{scope_id}/artifacts",
        json={"family": "atomic-memory", "content": {"kind": kind, "text": text}},
    )
    assert created.status_code == 201, created.text
    record = created.json()
    if tags:
        current = client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{record['artifact_id']}/tags")
        assert current.status_code == 200, current.text
        updated = client.put(
            f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{record['artifact_id']}/tags",
            json={"tags": tags},
            headers={"If-Match": current.headers["ETag"]},
        )
        assert updated.status_code == 200, updated.text
    return record


def _dashboard_session_client(dashboard: TestClient) -> TestClient:
    """Create a browser-like TestClient signed in solely via the Dashboard session cookie."""
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")
    session = TestClient(cast(FastAPI, dashboard.app))
    login = session.post(
        "/dashboard/session",
        headers={"Origin": "http://testserver"},
        data={"token": token},
        follow_redirects=False,
    )
    assert login.status_code == 303, login.text
    assert "powercontext_dashboard_token" in session.cookies
    return session


def _prepare_bootstrap(client: TestClient, scope_id: str, event_id: str) -> dict[str, Any]:
    response = client.post(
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


def _extract_link(html: str, attr_name: str) -> str:
    match = re.search(
        rf'<a\b[^>]*{re.escape(attr_name)}[^>]*href="([^"]+)"|<a\b[^>]*href="([^"]+)"[^>]*{re.escape(attr_name)}', html
    )
    assert match is not None, f"Missing link with {attr_name}"
    return unescape(match.group(1) or match.group(2))


def test_startup_selection_bilingual_labels_aligned() -> None:
    root = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard"
    zh = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    en = json.loads((root / "labels.en.json").read_text(encoding="utf-8"))
    assert set(zh) == set(en) == set(CATALOGS["zh"]) == set(CATALOGS["en"])
    startup_keys = [key for key in en if key.startswith("startup_")]
    assert len(startup_keys) >= 20
    for key in startup_keys:
        assert zh[key].strip() and en[key].strip()


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_startup_selection_add_remove_preserves_ordinary_tags_and_bootstrap_lifecycle(
    dashboard: TestClient, lang: str
) -> None:
    labels = CATALOGS[lang]
    scope = create_scope(dashboard, "Startup selection scope")["scope_id"]
    memory = _create_memory(
        dashboard,
        scope,
        "Run tests with `make test`",
        kind="convention",
        tags=["testing", "ci"],
    )
    artifact_id = memory["artifact_id"]
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")

    # 1. Before selection: independent bootstrap request must exclude the memory.
    before_boot = _prepare_bootstrap(dashboard, scope, f"evt-before-{lang}")
    assert before_boot["status"] == "empty"
    assert all(item["artifact"]["artifact_id"] != artifact_id for item in before_boot["items"])

    # Sign in using only the Dashboard session cookie (without re-entering app lifespan).
    browser = _dashboard_session_client(dashboard)
    page = browser.get(
        "/dashboard/notes",
        params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": lang},
    )
    assert page.status_code == 200, page.text
    assert token not in page.text
    reading = _note_reading_html(page.text)
    assert labels["startup_status_unselected"] in reading
    assert labels["startup_candidate_notice"] in reading
    assert labels["startup_confirm_add_scope"] in reading
    assert labels["startup_confirm_add_revisions"] in reading
    assert labels["startup_confirm_candidate_only"] in reading
    assert 'data-memory-tag="testing"' in reading
    assert 'data-memory-tag="ci"' in reading

    # 2. Confirm adding `bootstrap-context`.
    action, inputs = _extract_startup_form(page.text)
    assert inputs["action"] == "add"
    assert inputs["expected_etag"]
    added = browser.post(
        action,
        headers={"Origin": "http://testserver"},
        data=inputs,
        follow_redirects=True,
    )
    assert added.status_code == 200, added.text
    added_reading = _note_reading_html(added.text)
    assert labels["startup_added_success"] in added_reading
    assert labels["startup_status_selected"] in added_reading
    assert 'data-memory-tag="bootstrap-context"' in added_reading
    assert 'data-memory-tag="testing"' in added_reading
    assert 'data-memory-tag="ci"' in added_reading

    # Verify authoritative tags & unchanged revision via public API.
    tags_after_add = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags")
    assert tags_after_add.status_code == 200
    assert set(tags_after_add.json()["tags"]) == {"bootstrap-context", "testing", "ci"}
    state_after_add = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/state")
    assert state_after_add.status_code == 200
    assert state_after_add.json()["artifact"]["revision"] == 1

    # Refreshing the page shows the persisted selected state.
    refreshed = browser.get(
        "/dashboard/notes",
        params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": lang},
    )
    assert refreshed.status_code == 200
    assert labels["startup_status_selected"] in _note_reading_html(refreshed.text)

    # 3. After selection: independent bootstrap request must include the memory.
    during_boot = _prepare_bootstrap(dashboard, scope, f"evt-during-{lang}")
    assert during_boot["status"] == "ready"
    assert [item["artifact"]["artifact_id"] for item in during_boot["items"]] == [artifact_id]
    assert "Run tests with `make test`" in (during_boot["content"] or "")

    # 4. Confirm removing `bootstrap-context`.
    remove_action, remove_inputs = _extract_startup_form(refreshed.text)
    assert remove_inputs["action"] == "remove"
    removed = browser.post(
        remove_action,
        headers={"Origin": "http://testserver"},
        data=remove_inputs,
        follow_redirects=True,
    )
    assert removed.status_code == 200, removed.text
    removed_reading = _note_reading_html(removed.text)
    assert labels["startup_removed_success"] in removed_reading
    assert labels["startup_status_unselected"] in removed_reading
    assert 'data-memory-tag="bootstrap-context"' not in removed_reading
    assert 'data-memory-tag="testing"' in removed_reading
    assert 'data-memory-tag="ci"' in removed_reading

    tags_after_remove = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags")
    assert tags_after_remove.status_code == 200
    assert set(tags_after_remove.json()["tags"]) == {"testing", "ci"}
    state_after_remove = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/state")
    assert state_after_remove.json()["artifact"]["revision"] == 1

    # Refreshing after removal shows the unselected state.
    refreshed_after_remove = browser.get(
        "/dashboard/notes",
        params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": lang},
    )
    assert refreshed_after_remove.status_code == 200
    assert labels["startup_status_unselected"] in _note_reading_html(refreshed_after_remove.text)

    # 5. After removal: independent bootstrap request must exclude the memory again.
    after_boot = _prepare_bootstrap(dashboard, scope, f"evt-after-{lang}")
    assert after_boot["status"] == "empty"
    assert all(item["artifact"]["artifact_id"] != artifact_id for item in after_boot["items"])


def test_startup_tag_follows_later_revisions_and_blocks_historical_and_inactive_edits(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Revision and lifecycle scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Initial convention", tags=["ops"])
    artifact_id = memory["artifact_id"]

    # Add bootstrap-context on revision 1.
    page_r1 = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    action, inputs = _extract_startup_form(page_r1.text)
    added = dashboard.post(action, headers={"Origin": "http://testserver"}, data=inputs, follow_redirects=True)
    assert added.status_code == 200

    # Publish revision 2: tag must follow revision 2.
    revised = dashboard.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}",
        headers={"If-Match": '"revision:1"'},
        json={"content": {"kind": "convention", "text": "Updated convention"}},
    )
    assert revised.status_code == 200, revised.text

    page_r2 = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "2", "lang": "en"}
    )
    assert page_r2.status_code == 200
    assert CATALOGS["en"]["startup_status_selected"] in _note_reading_html(page_r2.text)
    assert 'data-memory-tag="bootstrap-context"' in _note_reading_html(page_r2.text)
    assert 'data-memory-tag="ops"' in _note_reading_html(page_r2.text)

    # Historical revision 1 cannot be edited and links cleanly to revision 2.
    hist = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    assert hist.status_code == 200
    hist_reading = _note_reading_html(hist.text)
    assert CATALOGS["en"]["startup_status_historical"] in hist_reading
    assert "<form" not in hist_reading
    current_link = _extract_link(hist_reading, "data-startup-open-current")
    assert parse_qs(urlsplit(current_link).query)["revision"] == ["2"]
    followed = dashboard.get(current_link)
    assert followed.status_code == 200
    assert "Updated convention" in _note_reading_html(followed.text)

    # Stale POST targeting revision 1 returns 409 and preserves tags.
    stale_post = dashboard.post(
        action,
        headers={"Origin": "http://testserver"},
        data={**inputs, "action": "remove", "expected_etag": page_r2.headers.get("etag", inputs["expected_etag"])},
    )
    assert stale_post.status_code == 409
    assert CATALOGS["en"]["startup_error_stale_revision"] in _note_reading_html(stale_post.text)
    stale_link = _extract_link(_note_reading_html(stale_post.text), "data-startup-open-current")
    assert parse_qs(urlsplit(stale_link).query)["revision"] == ["2"]
    assert dashboard.get(stale_link).status_code == 200

    # Forget memory: inactive memory cannot be edited.
    forgot = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {
                "artifact": {"family": "atomic-memory", "artifact_id": artifact_id, "revision": 2},
                "state_version": 0,
            },
            "state": "forgotten",
        },
    )
    assert forgot.status_code == 200, forgot.text
    inactive_page = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope, "note_state": "forgotten", "artifact": artifact_id, "revision": "2", "lang": "en"},
    )
    assert inactive_page.status_code == 200
    inactive_reading = _note_reading_html(inactive_page.text)
    assert CATALOGS["en"]["startup_status_inactive"] in inactive_reading
    assert "<form" not in inactive_reading

    _, r2_inputs = _extract_startup_form(page_r2.text)
    inactive_post = dashboard.post(
        "/dashboard/notes/startup-selection",
        headers={"Origin": "http://testserver"},
        data=r2_inputs,
    )
    assert inactive_post.status_code == 409
    assert CATALOGS["en"]["startup_error_inactive_memory"] in _note_reading_html(inactive_post.text)
    # Tags remain untouched.
    tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").json()["tags"]
    assert "bootstrap-context" in tags


def test_etag_conflict_preserves_other_window_changes_and_search_pagination(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Conflict search scope")["scope_id"]
    memories = [
        _create_memory(dashboard, scope, f"Release checklist item {index}", tags=["release-ops"])
        for index in range(1, 9)
    ]
    target_id = memories[0]["artifact_id"]

    # Window 1 searches for "Release" (> PAGE_SIZE=6 hits) and opens the first memory.
    window1 = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope, "q": "Release", "mode": "auto", "artifact": target_id, "revision": "1", "lang": "en"},
    )
    assert window1.status_code == 200, window1.text
    action, inputs = _extract_startup_form(window1.text)
    assert inputs["q"] == "Release"

    # Window 2 modifies tags on the same memory first.
    current_tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{target_id}/tags")
    assert current_tags.status_code == 200
    window2_write = dashboard.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{target_id}/tags",
        json={"tags": ["release-ops", "from-window-2"]},
        headers={"If-Match": current_tags.headers["ETag"]},
    )
    assert window2_write.status_code == 200, window2_write.text

    # Window 1 submits its stale confirmation.
    conflict = dashboard.post(
        action,
        headers={"Origin": "http://testserver", "HX-Request": "true"},
        data=inputs,
    )
    assert conflict.status_code == 412, conflict.text
    assert "/dashboard/notes?" in conflict.headers.get("HX-Push-Url", "")
    assert "q=Release" in conflict.headers["HX-Push-Url"]
    reading = _note_reading_html(conflict.text)
    assert CATALOGS["en"]["startup_error_tag_conflict"] in unescape(reading)
    assert "<form" not in reading

    # Window 2's changes must be preserved; bootstrap-context must NOT have been added.
    after_tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{target_id}/tags").json()["tags"]
    assert set(after_tags) == {"release-ops", "from-window-2"}

    # Regression check (frf12 review on #3659): Next pagination link on 412 must preserve `q=Release` and return 200!
    next_label = re.escape(CATALOGS["en"]["next_page"])
    next_match = re.search(rf'<a\b[^>]*href="([^"]+)"[^>]*>{next_label}</a>', conflict.text)
    assert next_match is not None, "Expected Next pagination link on 412 search conflict page"
    next_url = unescape(next_match.group(1))
    next_query = parse_qs(urlsplit(next_url).query)
    assert next_query.get("q") == ["Release"]
    assert next_query.get("notes_page") == ["2"]
    next_page = dashboard.get(next_url)
    assert next_page.status_code == 200, next_page.text

    # Reload link on 412 must also preserve `q=Release` and refresh the latest tags/ETag!
    reload_url = _extract_link(reading, "data-startup-reload")
    reload_query = parse_qs(urlsplit(reload_url).query)
    assert reload_query.get("q") == ["Release"]
    reloaded = dashboard.get(reload_url)
    assert reloaded.status_code == 200, reloaded.text
    assert 'data-memory-tag="from-window-2"' in _note_reading_html(reloaded.text)


def test_readonly_user_cannot_see_controls_or_mutate_tags(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast(FastAPI, dashboard.app)
    access = app.state.access_control
    scope = create_scope(dashboard, "Read-only startup scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Run tests with `make test`", tags=["testing"])
    artifact_id = memory["artifact_id"]

    # Capture a valid ETag before switching principal.
    etag = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").headers["ETag"]

    reader = {"type": "user", "id": "readonly-startup-viewer"}
    _grant(dashboard, reader, {"type": "server", "deployment_id": access.deployment_id}, "server.observer")
    _grant(dashboard, reader, {"type": "scope", "scope_id": scope}, "scope.viewer")
    monkeypatch.setattr(
        app.state.authentication_provider,
        "_principal",
        PrincipalRef(type="user", id="readonly-startup-viewer"),
    )

    page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    assert page.status_code == 200, page.text
    reading = _note_reading_html(page.text)
    assert CATALOGS["en"]["startup_status_unselected"] in reading
    assert CATALOGS["en"]["startup_readonly_notice"] in reading
    assert "<form" not in reading
    assert "<button" not in reading

    # Even a crafted POST (with valid OR stale ETag) must return 403 and leave tags unchanged.
    for candidate_etag in (etag, '"tags:stale"'):
        denied = dashboard.post(
            "/dashboard/notes/startup-selection",
            headers={"Origin": "http://testserver"},
            data={
                "scope": scope,
                "artifact_id": artifact_id,
                "revision": "1",
                "action": "add",
                "expected_etag": candidate_etag,
            },
        )
        assert denied.status_code == 403, denied.text
        assert CATALOGS["en"]["startup_error_forbidden"] in _note_reading_html(denied.text)

    # Cross-origin POST is also rejected with 403.
    cross_origin = dashboard.post(
        "/dashboard/notes/startup-selection",
        headers={"Origin": "https://evil.example"},
        data={
            "scope": scope,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": etag,
        },
    )
    assert cross_origin.status_code == 403

    tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").json()["tags"]
    assert tags == ["testing"]


def test_failed_tag_read_is_distinguished_from_unselected_and_failed_readback_reports_error(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Tag failure scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Check error states", tags=["ops"])
    artifact_id = memory["artifact_id"]

    # 1. Failed tag read on GET must NOT show "Not selected" or write controls.
    original_send = DashboardAPI.send

    async def fail_tag_get(self, method: str, path: str, payload=None, headers=None):
        if method == "GET" and path.endswith(f"/artifacts/atomic-memory/{artifact_id}/tags"):
            return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
        return await original_send(self, method, path, payload=payload, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", fail_tag_get)
        page = dashboard.get(
            "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
        )
    assert page.status_code == 200, page.text
    reading = _note_reading_html(page.text)
    assert CATALOGS["en"]["startup_status_read_error"] in reading
    assert CATALOGS["en"]["startup_read_error_body"] in reading
    assert CATALOGS["en"]["startup_status_unselected"] not in reading
    assert "<form" not in reading

    # 2. Failed tag readback after PUT must report readback failure, never success.
    normal_page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    action, inputs = _extract_startup_form(normal_page.text)
    put_seen = False

    async def fail_readback_after_put(self, method: str, path: str, payload=None, headers=None):
        nonlocal put_seen
        if method == "PUT" and path.endswith(f"/artifacts/atomic-memory/{artifact_id}/tags"):
            put_seen = True
            return await original_send(self, method, path, payload=payload, headers=headers)
        if put_seen and method == "GET" and path.endswith(f"/artifacts/atomic-memory/{artifact_id}/tags"):
            return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
        return await original_send(self, method, path, payload=payload, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", fail_readback_after_put)
        result = dashboard.post(action, headers={"Origin": "http://testserver"}, data=inputs)
    assert result.status_code == 503
    result_reading = _note_reading_html(result.text)
    assert CATALOGS["en"]["startup_error_readback_failed"] in result_reading
    assert CATALOGS["en"]["startup_added_success"] not in result_reading


def test_secret_kind_memory_is_excluded_from_startup_selection(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Secret kind scope")["scope_id"]
    secret_memory = _create_memory(dashboard, scope, "Placeholder non-secret text", kind="api_key")
    artifact_id = secret_memory["artifact_id"]

    page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    assert page.status_code == 200
    reading = _note_reading_html(page.text)
    assert CATALOGS["en"]["startup_status_secret_excluded"] in reading
    assert "<form" not in reading

    etag = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").headers["ETag"]
    rejected = dashboard.post(
        "/dashboard/notes/startup-selection",
        headers={"Origin": "http://testserver"},
        data={
            "scope": scope,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": etag,
        },
    )
    assert rejected.status_code == 422
    assert CATALOGS["en"]["startup_error_secret_kind_excluded"] in _note_reading_html(rejected.text)


def test_tag_limit_exceeded_returns_422_and_preserves_existing_tags(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast(FastAPI, dashboard.app)
    scope = create_scope(dashboard, "Tag limit scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Already at tag limit", tags=["alpha", "beta"])
    artifact_id = memory["artifact_id"]

    page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"}
    )
    assert page.status_code == 200
    action, inputs = _extract_startup_form(page.text)

    monkeypatch.setattr(app.state, "tag_limits", replace(app.state.tag_limits, max_per_artifact=2))
    rejected = dashboard.post(action, headers={"Origin": "http://testserver"}, data=inputs)
    assert rejected.status_code == 422, rejected.text
    assert CATALOGS["en"]["startup_error_tag_limit_exceeded"] in unescape(_note_reading_html(rejected.text))

    tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags").json()["tags"]
    assert set(tags) == {"alpha", "beta"}


def test_post_write_readback_concurrent_inactive_and_revision_return_503_and_gate_success_banner(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Readback concurrency scope")["scope_id"]
    # Case 1: concurrent transition to forgotten after PUT /tags committed -> 503 readback_failed (not ok=True).
    mem_inactive = _create_memory(dashboard, scope, "Concurrent forget target", tags=["ops"])
    art_inactive = mem_inactive["artifact_id"]
    page_inactive = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": art_inactive, "revision": "1", "lang": "en"}
    )
    action_in, inputs_in = _extract_startup_form(page_inactive.text)

    original_send = DashboardAPI.send
    put_seen_in = False

    async def state_forgotten_after_put(self, method: str, path: str, payload=None, headers=None):
        nonlocal put_seen_in
        if method == "PUT" and path.endswith(f"/artifacts/atomic-memory/{art_inactive}/tags"):
            put_seen_in = True
            return await original_send(self, method, path, payload=payload, headers=headers)
        if put_seen_in and method == "GET" and path.endswith(f"/artifacts/atomic-memory/{art_inactive}/state"):
            return httpx.Response(
                200,
                json={
                    "state": "forgotten",
                    "state_version": 1,
                    "merged_into_id": None,
                    "artifact": {"family": "atomic-memory", "artifact_id": art_inactive, "revision": 1},
                },
            )
        return await original_send(self, method, path, payload=payload, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", state_forgotten_after_put)
        res_inactive = dashboard.post(action_in, headers={"Origin": "http://testserver"}, data=inputs_in)
    assert res_inactive.status_code == 503, res_inactive.text
    reading_in = _note_reading_html(res_inactive.text)
    assert CATALOGS["en"]["startup_error_readback_failed"] in reading_in
    assert CATALOGS["en"]["startup_added_success"] not in reading_in

    # Case 2: concurrent newer revision (2) after PUT /tags committed -> 503 readback_failed (NOT 409 "Nothing was saved").
    mem_rev = _create_memory(dashboard, scope, "Concurrent revision target", tags=["ops"])
    art_rev = mem_rev["artifact_id"]
    page_rev = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": art_rev, "revision": "1", "lang": "en"}
    )
    action_rev, inputs_rev = _extract_startup_form(page_rev.text)
    put_seen_rev = False

    async def state_rev2_after_put(self, method: str, path: str, payload=None, headers=None):
        nonlocal put_seen_rev
        if method == "PUT" and path.endswith(f"/artifacts/atomic-memory/{art_rev}/tags"):
            put_seen_rev = True
            return await original_send(self, method, path, payload=payload, headers=headers)
        if put_seen_rev and method == "GET" and path.endswith(f"/artifacts/atomic-memory/{art_rev}/state"):
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "state_version": 0,
                    "merged_into_id": None,
                    "artifact": {"family": "atomic-memory", "artifact_id": art_rev, "revision": 2},
                },
            )
        return await original_send(self, method, path, payload=payload, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", state_rev2_after_put)
        res_rev = dashboard.post(action_rev, headers={"Origin": "http://testserver"}, data=inputs_rev)
    assert res_rev.status_code == 503, res_rev.text
    reading_rev = _note_reading_html(res_rev.text)
    assert CATALOGS["en"]["startup_error_readback_failed"] in reading_rev
    assert CATALOGS["en"]["startup_error_stale_revision"] not in reading_rev
    assert CATALOGS["en"]["startup_added_success"] not in reading_rev

    # Case 3: ?startup_result=added on a historical or inactive view must NOT render a success banner.
    assert (
        dashboard.put(
            f"/v1/scopes/{scope}/artifacts/atomic-memory/{art_rev}",
            headers={"If-Match": '"revision:1"'},
            json={"content": {"kind": "convention", "text": "Concurrent revision target v2"}},
        ).status_code
        == 200
    )
    hist_banner = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope, "artifact": art_rev, "revision": "1", "lang": "en", "startup_result": "added"},
    )
    assert hist_banner.status_code == 200
    assert CATALOGS["en"]["startup_added_success"] not in _note_reading_html(hist_banner.text)

    assert (
        dashboard.post(
            "/v1/atomic-memory/lifecycle",
            json={
                "scope_id": scope,
                "target": {
                    "artifact": {"family": "atomic-memory", "artifact_id": art_inactive, "revision": 1},
                    "state_version": 0,
                },
                "state": "forgotten",
            },
        ).status_code
        == 200
    )
    inactive_banner = dashboard.get(
        "/dashboard/notes",
        params={
            "scope": scope,
            "note_state": "forgotten",
            "artifact": art_inactive,
            "revision": "1",
            "lang": "en",
            "startup_result": "added",
        },
    )
    assert inactive_banner.status_code == 200
    assert CATALOGS["en"]["startup_added_success"] not in _note_reading_html(inactive_banner.text)


def test_expired_session_401_on_post_preserves_notes_next_url(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Expired session scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Session expiry target", tags=["ops"])
    artifact_id = memory["artifact_id"]
    page = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope, "q": "expiry", "artifact": artifact_id, "revision": "1", "lang": "en"},
    )
    assert page.status_code == 200
    action, inputs = _extract_startup_form(page.text)

    # 1. Middleware-level 401 on an expired/missing session cookie preserves `/dashboard/notes?...` in `next`.
    anonymous = TestClient(cast(FastAPI, dashboard.app))
    expired = anonymous.post(
        action,
        headers={"Origin": "http://testserver"},
        data=inputs,
        follow_redirects=False,
    )
    assert expired.status_code == 401, expired.text
    next_match = re.search(r'<input\b[^>]*name="next"[^>]*value="([^"]+)"', expired.text)
    assert next_match is not None, f"Expected hidden next input in login response: {expired.text}"
    parsed = urlsplit(unescape(next_match.group(1)))
    assert parsed.path == "/dashboard/notes"
    query = parse_qs(parsed.query)
    assert query["scope"] == [scope]
    assert query["artifact"] == [artifact_id]
    assert query["revision"] == ["1"]

    # 2. Handler-level 401 (upstream API returns 401 mid-request) uses GET /dashboard/notes view_request for `next`.
    original_send = DashboardAPI.send

    async def fail_state_401(self, method: str, path: str, payload=None, headers=None):
        if method == "GET" and path.endswith(f"/artifacts/atomic-memory/{artifact_id}/state"):
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        return await original_send(self, method, path, payload=payload, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", fail_state_401)
        mid_expired = dashboard.post(
            action,
            headers={"Origin": "http://testserver"},
            data=inputs,
            follow_redirects=False,
        )
    assert mid_expired.status_code == 401, mid_expired.text
    mid_match = re.search(r'<input\b[^>]*name="next"[^>]*value="([^"]+)"', mid_expired.text)
    assert mid_match is not None, f"Expected hidden next input in handler 401 login response: {mid_expired.text}"
    mid_parsed = urlsplit(unescape(mid_match.group(1)))
    assert mid_parsed.path == "/dashboard/notes"
    mid_query = parse_qs(mid_parsed.query)
    assert mid_query["scope"] == [scope]
    assert mid_query["artifact"] == [artifact_id]
    assert mid_query["revision"] == ["1"]
    assert "/dashboard/notes/startup-selection" not in mid_expired.text


def _launch_browser(playwright_api: Any, runtime: Any) -> Any:
    channel = os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL")
    try:
        return runtime.chromium.launch(channel=channel)
    except playwright_api.Error as error:
        if "Executable doesn't exist" in str(error):
            if channel is None:
                for fallback in ("chrome", "msedge"):
                    try:
                        return runtime.chromium.launch(channel=fallback)
                    except playwright_api.Error:
                        continue
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
        raise


def _route_browser_to_client(
    page: Any, client: TestClient, *, recorded_requests: list[tuple[str, str]] | None = None
) -> None:
    def serve(route: Any) -> None:
        request = route.request
        if recorded_requests is not None:
            recorded_requests.append((request.method, request.url))
        headers = {k: v for k, v in request.headers.items() if k.lower() not in {"host", "content-length", "cookie"}}
        response = client.request(
            request.method,
            request.url,
            headers=headers,
            content=request.post_data_buffer,
        )
        resp_headers = {
            k: v
            for k, v in response.headers.items()
            if k.lower() not in {"content-length", "content-encoding", "transfer-encoding"}
        }
        if response.history and "hx-push-url" not in {k.lower() for k in resp_headers}:
            resp_headers["HX-Push-Url"] = str(response.url)
        route.fulfill(status=response.status_code, headers=resp_headers, body=response.content)

    page.route("http://testserver/**", serve)


def test_browser_startup_selection_cancel_add_remove_conflict_and_open_current_revision(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Browser startup scope")["scope_id"]
    memory = _create_memory(dashboard, scope, "Run tests with `make test`", tags=["testing"])
    artifact_id = memory["artifact_id"]
    # Extra memories for search pagination on 412 conflict.
    for i in range(7):
        _create_memory(dashboard, scope, f"Run tests with `make test` extra {i}", tags=["testing"])

    browser_client = _dashboard_session_client(dashboard)
    with playwright.sync_playwright() as runtime:
        browser = _launch_browser(playwright, runtime)
        try:
            recorded: list[tuple[str, str]] = []
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page_errors: list[Any] = []
            page.on("pageerror", lambda error: page_errors.append(error))
            _route_browser_to_client(page, browser_client, recorded_requests=recorded)

            # Open active memory in signed-in Dashboard session.
            page.goto(
                f"http://testserver/dashboard/notes?scope={scope}&q=make+test&artifact={artifact_id}&revision=1&lang=en"
            )
            section = page.locator("#note-reading [data-startup-selection]")
            playwright.expect(section.locator('[data-startup-status="unselected"]')).to_be_visible()

            # 1. Cancel sends ZERO write requests.
            before_count = len(recorded)
            section.locator("[data-startup-open]").click()
            playwright.expect(section.locator("[data-startup-confirm]")).to_be_visible()
            section.locator("[data-startup-cancel]").click()
            playwright.expect(section.locator("[data-startup-confirm]")).to_be_hidden()
            assert [req for req in recorded[before_count:] if req[0] in {"POST", "PUT"}] == []

            # 2. Confirm Add updates state, keeps confirmation collapsed afterwards, and persists across refresh.
            section.locator("[data-startup-open]").click()
            section.locator("[data-startup-submit]").click()
            playwright.expect(page.locator('#note-reading [data-startup-status="selected"]')).to_be_visible()
            playwright.expect(page.locator("#note-reading [data-startup-confirm]")).to_be_hidden()
            playwright.expect(page.locator('#note-reading [data-memory-tag="bootstrap-context"]')).to_be_visible()
            playwright.expect(page.locator('#note-reading [data-memory-tag="testing"]')).to_be_visible()

            page.reload()
            playwright.expect(page.locator('#note-reading [data-startup-status="selected"]')).to_be_visible()

            # 3. Two-window conflict: external edit happens before stale tab confirms removal.
            current_tags = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags")
            dashboard.put(
                f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}/tags",
                json={"tags": ["bootstrap-context", "testing", "other-tab"]},
                headers={"If-Match": current_tags.headers["ETag"]},
            )
            page.locator("#note-reading [data-startup-open]").click()
            page.locator("#note-reading [data-startup-submit]").click()
            playwright.expect(page.locator('#note-reading [data-startup-error="tag_conflict"]')).to_be_visible()

            # Clicking Next on the 412 search page must succeed (200) and keep `q=make test`!
            page.locator("a.page-link", has_text=CATALOGS["en"]["next_page"]).click()
            page.wait_for_url("**/dashboard/notes?**notes_page=2**")
            assert "q=make" in page.url

            # Navigate back to the target memory, reload, and verify Reload + Remove work.
            page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={artifact_id}&revision=1&lang=en")
            playwright.expect(page.locator('#note-reading [data-memory-tag="other-tab"]')).to_be_visible()
            page.locator("#note-reading [data-startup-open]").click()
            page.locator("#note-reading [data-startup-submit]").click()
            playwright.expect(page.locator('#note-reading [data-startup-status="unselected"]')).to_be_visible()
            playwright.expect(page.locator('#note-reading [data-memory-tag="other-tab"]')).to_be_visible()

            # 4. Regression check (frf12 review on #3701): "Open current revision" MUST navigate to revision 2
            #    both from a stale 409 confirmation AND when opening revision 1 directly!
            dashboard.put(
                f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact_id}",
                headers={"If-Match": '"revision:1"'},
                json={"content": {"kind": "convention", "text": "Run tests with `make test` (rev 2)"}},
            )
            # First: stale confirmation on rev 1 -> 409 -> click "Open current revision".
            page.locator("#note-reading [data-startup-open]").click()
            page.locator("#note-reading [data-startup-submit]").click()
            playwright.expect(page.locator('#note-reading [data-startup-error="stale_revision"]')).to_be_visible()
            page.locator("#note-reading [data-startup-open-current]").first.click()
            page.wait_for_url("**/dashboard/notes?**revision=2**")
            playwright.expect(page.locator("#note-reading")).to_contain_text("Run tests with `make test` (rev 2)")
            playwright.expect(page.locator("#note-reading [data-startup-open]")).to_be_visible()

            # Second: open revision 1 directly -> click "Open current revision".
            page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={artifact_id}&revision=1&lang=en")
            playwright.expect(page.locator('#note-reading [data-startup-status="historical"]')).to_be_visible()
            page.locator("#note-reading [data-startup-open-current]").click()
            page.wait_for_url("**/dashboard/notes?**revision=2**")
            playwright.expect(page.locator("#note-reading")).to_contain_text("Run tests with `make test` (rev 2)")
            playwright.expect(page.locator("#note-reading [data-startup-open]")).to_be_visible()

            assert not page_errors
        finally:
            browser.close()
