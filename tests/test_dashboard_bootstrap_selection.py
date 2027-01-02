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

"""Verify Dashboard selection of active Atomic Memories for session startup context."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from secrets import token_urlsafe
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    MetricsConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant

ORIGIN = "http://testserver"


@dataclass
class _BootstrapForm:
    action: str
    inputs: dict[str, str] = field(default_factory=dict)
    has_cancel_button: bool = False
    cancel_button_type: str | None = None
    submit_button_count: int = 0


class _BootstrapFormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_BootstrapForm] = []
        self._current: _BootstrapForm | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "form" and "data-bootstrap-form" in attr_map:
            self._current = _BootstrapForm(action=attr_map.get("action") or "")
            return
        if self._current is None:
            return
        if tag == "input" and attr_map.get("name"):
            self._current.inputs[attr_map["name"] or ""] = attr_map.get("value") or ""
        elif tag == "button":
            if "data-bootstrap-cancel" in attr_map:
                self._current.has_cancel_button = True
                self._current.cancel_button_type = attr_map.get("type")
            if (attr_map.get("type") or "").lower() == "submit":
                self._current.submit_button_count += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def _extract_bootstrap_forms(html: str) -> list[_BootstrapForm]:
    parser = _BootstrapFormParser()
    parser.feed(html)
    parser.close()
    return parser.forms


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href is not None:
                self._href = href
                self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None
            self._text = []


def _find_link_href(html: str, label: str) -> str:
    parser = _AnchorParser()
    parser.feed(html)
    parser.close()
    for href, text in parser.links:
        if label in text:
            return href
    pytest.fail(f"Expected anchor containing {label!r}; found {parser.links!r}")


def _reading_section(html: str) -> str:
    match = re.search(r'<section[^>]*id="note-reading"[^>]*>(.*?)</section>\s*</div>', html, re.S)
    assert match is not None, "Expected #note-reading section in /dashboard/notes response"
    return match.group(1)


def _create_memory(client: TestClient, scope_id: str, text: str, *, kind: str = "decision") -> dict[str, Any]:
    created = client.post(
        "/v1/memory/remember",
        json={"scope_id": scope_id, "kind": kind, "text": text},
    )
    assert created.status_code == 200, created.text
    records = created.json()["records"]
    assert len(records) == 1
    return records[0]


def _get_tags(client: TestClient, scope_id: str, artifact_id: str) -> tuple[list[str], str]:
    response = client.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/tags")
    assert response.status_code == 200, response.text
    return list(response.json()["tags"]), response.headers["ETag"]


def _set_tags(client: TestClient, scope_id: str, artifact_id: str, tags: list[str]) -> tuple[list[str], str]:
    _, etag = _get_tags(client, scope_id, artifact_id)
    updated = client.put(
        f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/tags",
        json={"tags": tags},
        headers={"If-Match": etag},
    )
    assert updated.status_code == 200, updated.text
    return list(updated.json()["tags"]), updated.headers["ETag"]


def _revise_memory(
    client: TestClient, scope_id: str, artifact_id: str, text: str, *, kind: str = "decision"
) -> dict[str, Any]:
    path = f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}"
    current = client.get(path)
    assert current.status_code == 200, current.text
    revised = client.put(
        path,
        json={"content": {"kind": kind, "text": text}},
        headers={"If-Match": current.headers["ETag"]},
    )
    assert revised.status_code == 200, revised.text
    return revised.json()


def _create_enforced_app(tmp_path: Path) -> tuple[FastAPI, str]:
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'bootstrap-select.db'}"),
            mcp=McpConfig(enabled=False),
            metrics=MetricsConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    return app, token


def test_session_login_add_verify_refresh_and_remove_preserves_ordinary_tags_and_revision(tmp_path: Path) -> None:
    app, token = _create_enforced_app(tmp_path)
    with TestClient(app) as admin, TestClient(app) as browser:
        admin.headers["Authorization"] = f"Bearer {token}"
        scope = create_scope(admin, "Project Test Conventions")
        scope_id = scope["scope_id"]
        memory = _create_memory(admin, scope_id, "Run tests in this project with make test.")
        artifact_id = memory["artifact"]["artifact_id"]
        initial_tags, initial_etag = _set_tags(admin, scope_id, artifact_id, ["testing", "repo-convention"])
        assert set(initial_tags) == {"testing", "repo-convention"}

        # Browser starts unauthenticated and must sign in through the Dashboard session alone.
        unauthenticated = browser.get("/dashboard/notes", params={"scope": scope_id, "lang": "en"})
        assert unauthenticated.status_code == 401
        assert "Run tests in this project with make test." not in unauthenticated.text

        signed_in = browser.post(
            "/dashboard/session",
            data={
                "token": token,
                "next": f"/dashboard/notes?scope={scope_id}&artifact={artifact_id}&revision=1&lang=en",
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        assert "Authorization" not in browser.headers

        # Open the active memory detail view using the signed-in browser session cookie alone.
        page = browser.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
        )
        assert page.status_code == 200, page.text
        reading = _reading_section(page.text)
        labels = CATALOGS["en"]

        # Unselected state, ordinary tags, explanation copy, and non-submitting cancel control.
        reading_text = unescape(reading)
        assert 'data-bootstrap-state="unselected"' in reading
        assert labels["bootstrap_status_not_selected"] in reading_text
        assert "testing" in reading_text and "repo-convention" in reading_text
        assert labels["bootstrap_candidate_notice"] in reading_text
        assert labels["bootstrap_confirm_scope"].format(scope="Project Test Conventions") in reading_text
        assert labels["bootstrap_confirm_revisions_add"] in reading_text
        assert labels["bootstrap_confirm_host_opt_in"] in reading_text
        # Credentials must never leak into rendered HTML or Dashboard JS.
        assert token not in page.text
        script_response = browser.get("/dashboard/static/bootstrap-selection.js")
        assert script_response.status_code == 200
        assert token not in script_response.text
        assert "Authorization" not in script_response.text
        assert "powercontext_dashboard_token" not in script_response.text

        forms = _extract_bootstrap_forms(reading)
        assert len(forms) == 1
        form = forms[0]
        assert form.action.startswith("/dashboard/notes/bootstrap-selection")
        assert form.inputs["scope"] == scope_id
        assert form.inputs["artifact_id"] == artifact_id
        assert form.inputs["revision"] == "1"
        assert form.inputs["action"] == "add"
        assert form.inputs["expected_etag"] == initial_etag
        assert form.has_cancel_button is True
        assert form.cancel_button_type == "button"
        assert form.submit_button_count == 1

        # Confirm adding bootstrap-context via the Dashboard session alone.
        added_redirect = browser.post(
            form.action,
            data=form.inputs,
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        assert added_redirect.status_code == 303, added_redirect.text
        assert "bootstrap_status=added" in added_redirect.headers["location"]

        after_add = browser.get(added_redirect.headers["location"])
        assert after_add.status_code == 200, after_add.text
        after_add_reading = _reading_section(after_add.text)
        assert 'data-bootstrap-state="selected"' in after_add_reading
        assert labels["bootstrap_status_selected"] in after_add_reading
        assert labels["bootstrap_feedback_added"] in after_add_reading
        assert "bootstrap-context" in after_add_reading
        assert "testing" in after_add_reading and "repo-convention" in after_add_reading

        # Re-read tags and revision directly through the Server API to verify exact persistence.
        tags_after_add, etag_after_add = _get_tags(admin, scope_id, artifact_id)
        assert set(tags_after_add) == {"bootstrap-context", "testing", "repo-convention"}
        assert etag_after_add != initial_etag
        head_after_add = admin.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}")
        assert head_after_add.status_code == 200
        assert head_after_add.json()["revision"] == 1

        # Plain page refresh (no bootstrap_status query) reflects persisted selected state.
        refreshed = browser.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
        )
        assert refreshed.status_code == 200
        refreshed_reading = _reading_section(refreshed.text)
        assert 'data-bootstrap-state="selected"' in refreshed_reading
        assert labels["bootstrap_feedback_added"] not in refreshed_reading

        # Create a later content revision; startup selection follows the logical memory identity.
        revised = _revise_memory(admin, scope_id, artifact_id, "Run tests with make test or uv run pytest.")
        assert revised["revision"] == 2
        rev2_page = browser.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "2", "lang": "en"},
        )
        assert rev2_page.status_code == 200, rev2_page.text
        rev2_reading = _reading_section(rev2_page.text)
        assert 'data-bootstrap-state="selected"' in rev2_reading
        assert labels["bootstrap_confirm_revisions_remove"] in unescape(rev2_reading)

        remove_forms = _extract_bootstrap_forms(rev2_reading)
        assert len(remove_forms) == 1
        remove_form = remove_forms[0]
        assert remove_form.inputs["action"] == "remove"
        assert remove_form.inputs["revision"] == "2"
        assert remove_form.inputs["expected_etag"] == etag_after_add

        removed_redirect = browser.post(
            remove_form.action,
            data=remove_form.inputs,
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        assert removed_redirect.status_code == 303, removed_redirect.text
        assert "bootstrap_status=removed" in removed_redirect.headers["location"]

        after_remove = browser.get(removed_redirect.headers["location"])
        assert after_remove.status_code == 200
        after_remove_reading = _reading_section(after_remove.text)
        assert 'data-bootstrap-state="unselected"' in after_remove_reading
        assert labels["bootstrap_feedback_removed"] in after_remove_reading

        # Removal cleared only bootstrap-context, preserved ordinary tags, and created no new revision.
        tags_after_remove, _ = _get_tags(admin, scope_id, artifact_id)
        assert set(tags_after_remove) == {"testing", "repo-convention"}
        head_after_remove = admin.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}")
        assert head_after_remove.json()["revision"] == 2

        refreshed_after_remove = browser.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "2", "lang": "en"},
        )
        assert 'data-bootstrap-state="unselected"' in _reading_section(refreshed_after_remove.text)


def test_historical_revision_and_inactive_memories_cannot_be_edited(dashboard: TestClient) -> None:
    scope_id = create_scope(dashboard, "Lifecycle and Revision Guards")["scope_id"]

    # 1. Historical revision of an active memory.
    revised_mem = _create_memory(dashboard, scope_id, "Original build command.")
    revised_id = revised_mem["artifact"]["artifact_id"]
    _set_tags(dashboard, scope_id, revised_id, ["build"])
    _revise_memory(dashboard, scope_id, revised_id, "Updated build command: make test.")
    _, rev_etag = _get_tags(dashboard, scope_id, revised_id)

    historical_page = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope_id, "artifact": revised_id, "revision": "1", "lang": "en"},
    )
    assert historical_page.status_code == 200, historical_page.text
    historical_reading = _reading_section(historical_page.text)
    assert 'data-bootstrap-state="historical"' in historical_reading
    assert CATALOGS["en"]["bootstrap_historical_notice"] in historical_reading
    assert _extract_bootstrap_forms(historical_reading) == []

    forged_historical = dashboard.post(
        "/dashboard/notes/bootstrap-selection",
        data={
            "scope": scope_id,
            "artifact_id": revised_id,
            "revision": "1",
            "action": "add",
            "expected_etag": rev_etag,
        },
        headers={"Origin": ORIGIN},
    )
    assert forged_historical.status_code == 409, forged_historical.text
    assert CATALOGS["en"]["bootstrap_error_historical_revision"] in _reading_section(
        dashboard.post(
            "/dashboard/notes/bootstrap-selection?lang=en",
            data={
                "scope": scope_id,
                "artifact_id": revised_id,
                "revision": "1",
                "action": "add",
                "expected_etag": rev_etag,
            },
            headers={"Origin": ORIGIN},
        ).text
    )
    assert _get_tags(dashboard, scope_id, revised_id)[0] == ["build"]

    # 2. Forgotten (deprecated) inactive memory.
    forgotten_mem = _create_memory(dashboard, scope_id, "Outdated command to forget.")
    forgotten_id = forgotten_mem["artifact"]["artifact_id"]
    _set_tags(dashboard, scope_id, forgotten_id, ["legacy"])
    forget_resp = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope_id,
            "target": {"artifact": forgotten_mem["artifact"], "state_version": forgotten_mem["state_version"]},
            "state": "forgotten",
        },
    )
    assert forget_resp.status_code == 200, forget_resp.text

    # 3. Merged and Retired inactive memories.
    merge_a = _create_memory(dashboard, scope_id, "Convention part A.")
    merge_b = _create_memory(dashboard, scope_id, "Convention part B.")
    merged_resp = dashboard.post(
        "/v1/atomic-memory/merges",
        json={
            "scope_id": scope_id,
            "inputs": [
                {"artifact": merge_a["artifact"], "state_version": merge_a["state_version"]},
                {"artifact": merge_b["artifact"], "state_version": merge_b["state_version"]},
            ],
            "content": {"kind": "decision", "text": "Merged convention A+B."},
        },
    )
    assert merged_resp.status_code == 200, merged_resp.text
    merged_result_id = next(
        record["artifact"]["artifact_id"] for record in merged_resp.json()["records"] if record["state"] == "active"
    )

    # Create a second merge so we can test both merged inputs AND a retired undo-merge result.
    retire_a = _create_memory(dashboard, scope_id, "Retire input A.")
    retire_b = _create_memory(dashboard, scope_id, "Retire input B.")
    retire_merge = dashboard.post(
        "/v1/atomic-memory/merges",
        json={
            "scope_id": scope_id,
            "inputs": [
                {"artifact": retire_a["artifact"], "state_version": retire_a["state_version"]},
                {"artifact": retire_b["artifact"], "state_version": retire_b["state_version"]},
            ],
            "content": {"kind": "decision", "text": "Merged note to retire."},
        },
    )
    assert retire_merge.status_code == 200, retire_merge.text
    retired_id = next(
        record["artifact"]["artifact_id"] for record in retire_merge.json()["records"] if record["state"] == "active"
    )
    runtime = cast(FastAPI, dashboard.app).state.application
    assert dashboard.portal is not None
    dashboard.portal.call(lambda: runtime.atomic_memory.for_scope(scope_id).restore(retired_id, operation="undo_merge"))
    assert merged_result_id != retired_id

    for inactive_id, note_state in (
        (forgotten_id, "forgotten"),
        (merge_a["artifact"]["artifact_id"], "merged"),
        (retired_id, "retired"),
    ):
        _, inactive_etag = _get_tags(dashboard, scope_id, inactive_id)
        inactive_page = dashboard.get(
            "/dashboard/notes",
            params={
                "scope": scope_id,
                "artifact": inactive_id,
                "revision": "1",
                "note_state": note_state,
                "lang": "en",
            },
        )
        assert inactive_page.status_code == 200, inactive_page.text
        reading = _reading_section(inactive_page.text)
        assert 'data-bootstrap-state="inactive"' in reading
        assert CATALOGS["en"]["bootstrap_inactive_notice"] in reading
        assert _extract_bootstrap_forms(reading) == []

        forged = dashboard.post(
            "/dashboard/notes/bootstrap-selection?lang=en",
            data={
                "scope": scope_id,
                "artifact_id": inactive_id,
                "revision": "1",
                "action": "add",
                "expected_etag": inactive_etag,
                "note_state": note_state,
            },
            headers={"Origin": ORIGIN},
        )
        assert forged.status_code == 409, forged.text
        assert CATALOGS["en"]["bootstrap_error_not_active"] in _reading_section(forged.text)
        assert "bootstrap-context" not in _get_tags(dashboard, scope_id, inactive_id)[0]


def test_concurrent_window_edit_returns_412_conflict_and_preserves_other_window_tags(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_id = create_scope(dashboard, "Concurrent Tag Edits")["scope_id"]
    memory = _create_memory(dashboard, scope_id, "Run make test before opening a PR.")
    artifact_id = memory["artifact"]["artifact_id"]
    _, initial_etag = _set_tags(dashboard, scope_id, artifact_id, ["testing"])

    # Window A opens the memory and receives the initial ETag.
    window_a = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
    )
    assert window_a.status_code == 200
    form_a = _extract_bootstrap_forms(_reading_section(window_a.text))[0]
    assert form_a.inputs["expected_etag"] == initial_etag

    # Window B modifies the memory's tags first.
    updated_tags, etag_b = _set_tags(dashboard, scope_id, artifact_id, ["testing", "from-window-b"])
    assert etag_b != initial_etag
    assert set(updated_tags) == {"testing", "from-window-b"}

    # Window A confirms with its stale ETag -> 412 conflict, reload prompt, Window B's tags preserved.
    conflict = dashboard.post(
        form_a.action,
        data=form_a.inputs,
        headers={"Origin": ORIGIN},
    )
    assert conflict.status_code == 412, conflict.text
    assert conflict.headers.get("X-Dashboard-HTML") == "1"
    assert conflict.headers.get("HX-Push-Url", "").startswith("/dashboard/notes?")
    conflict_reading = _reading_section(conflict.text)
    assert 'data-bootstrap-feedback="conflict"' in conflict_reading
    assert CATALOGS["en"]["bootstrap_conflict"] in unescape(conflict_reading)
    assert CATALOGS["en"]["bootstrap_reload"] in unescape(conflict_reading)
    assert "from-window-b" in conflict_reading
    # Require reload before submitting again.
    assert _extract_bootstrap_forms(conflict_reading) == []

    # Verify Window B's tags were preserved untouched on the Server.
    tags_now, etag_now = _get_tags(dashboard, scope_id, artifact_id)
    assert set(tags_now) == {"testing", "from-window-b"}
    assert etag_now == etag_b

    # Missing ETag precondition is rejected with 428 and performs no write.
    missing_etag = dashboard.post(
        "/dashboard/notes/bootstrap-selection?lang=en",
        data={
            "scope": scope_id,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": "",
        },
        headers={"Origin": ORIGIN},
    )
    assert missing_etag.status_code == 428, missing_etag.text
    assert CATALOGS["en"]["bootstrap_error_missing_precondition"] in _reading_section(missing_etag.text)
    assert set(_get_tags(dashboard, scope_id, artifact_id)[0]) == {"testing", "from-window-b"}

    # Also verify a true race between the pre-read GET and conditional PUT carrying If-Match.
    reloaded = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
    )
    form_race = _extract_bootstrap_forms(_reading_section(reloaded.text))[0]
    assert form_race.inputs["expected_etag"] == etag_b

    original_send = DashboardAPI.send
    interleaved = {"done": False}

    async def racing_send(self: DashboardAPI, method: str, path: str, payload=None, headers=None):
        if method == "PUT" and path.endswith("/tags") and not interleaved["done"]:
            interleaved["done"] = True
            # Verify the Dashboard sends If-Match with the exact ETag from the tag read.
            assert headers is not None and headers.get("If-Match") == etag_b
            concurrent = await original_send(
                self,
                "PUT",
                path,
                {"tags": ["testing", "from-window-b", "raced-window-c"]},
                headers={"If-Match": etag_b},
            )
            assert concurrent.status_code == 200
        return await original_send(self, method, path, payload, headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", racing_send)
        raced = dashboard.post(
            form_race.action,
            data=form_race.inputs,
            headers={"Origin": ORIGIN},
        )
    assert raced.status_code == 412, raced.text
    assert interleaved["done"] is True
    assert CATALOGS["en"]["bootstrap_conflict"] in unescape(_reading_section(raced.text))
    assert set(_get_tags(dashboard, scope_id, artifact_id)[0]) == {"testing", "from-window-b", "raced-window-c"}


def test_read_only_user_cannot_update_tags_and_csrf_is_enforced(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast(FastAPI, dashboard.app)
    access = app.state.access_control
    scope_id = create_scope(dashboard, "Read-Only Tag Protection")["scope_id"]
    memory = _create_memory(dashboard, scope_id, "Always run make check before pushing.")
    artifact_id = memory["artifact"]["artifact_id"]
    _, current_etag = _set_tags(dashboard, scope_id, artifact_id, ["workflow"])

    viewer = {"type": "user", "id": "readonly-reviewer"}
    _grant(dashboard, viewer, {"type": "server", "deployment_id": access.deployment_id}, "server.observer")
    _grant(dashboard, viewer, {"type": "scope", "scope_id": scope_id}, "scope.viewer")

    # Cross-origin POST is rejected with 403 even for a privileged caller.
    cross_origin = dashboard.post(
        "/dashboard/notes/bootstrap-selection",
        data={
            "scope": scope_id,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": current_etag,
        },
        headers={"Origin": "https://attacker.example"},
    )
    assert cross_origin.status_code == 403
    assert _get_tags(dashboard, scope_id, artifact_id)[0] == ["workflow"]

    # Missing Origin header is also rejected.
    missing_origin = dashboard.post(
        "/dashboard/notes/bootstrap-selection",
        data={
            "scope": scope_id,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": current_etag,
        },
    )
    assert missing_origin.status_code == 403
    assert _get_tags(dashboard, scope_id, artifact_id)[0] == ["workflow"]

    # Switch authenticated principal to the read-only viewer.
    authentication = app.state.authentication_provider
    with monkeypatch.context() as patch:
        patch.setattr(authentication, "_principal", PrincipalRef(**viewer))
        viewer_page = dashboard.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
        )
        assert viewer_page.status_code == 200, viewer_page.text
        reading = _reading_section(viewer_page.text)
        assert 'data-bootstrap-state="unselected"' in reading
        assert "workflow" in reading
        assert "data-bootstrap-readonly" in reading
        assert CATALOGS["en"]["bootstrap_read_only_notice"] in reading
        assert _extract_bootstrap_forms(reading) == []

        # Even if the read-only user crafts a direct POST with a valid ETag and Origin, it is denied.
        denied = dashboard.post(
            "/dashboard/notes/bootstrap-selection?lang=en",
            data={
                "scope": scope_id,
                "artifact_id": artifact_id,
                "revision": "1",
                "action": "add",
                "expected_etag": current_etag,
            },
            headers={"Origin": ORIGIN},
        )
        assert denied.status_code == 403, denied.text
        assert CATALOGS["en"]["bootstrap_error_forbidden"] in _reading_section(denied.text)

    assert _get_tags(dashboard, scope_id, artifact_id)[0] == ["workflow"]


def test_failed_tag_read_is_distinguished_from_unselected_memory(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_id = create_scope(dashboard, "Tag Read Failure Distinction")["scope_id"]
    memory = _create_memory(dashboard, scope_id, "Use uv sync to update local dependencies.")
    artifact_id = memory["artifact"]["artifact_id"]
    _, current_etag = _set_tags(dashboard, scope_id, artifact_id, ["bootstrap-context", "deps"])

    original_send = DashboardAPI.send

    async def failing_tag_get(self: DashboardAPI, method: str, path: str, payload=None, headers=None):
        if method == "GET" and path.endswith("/tags"):
            return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
        return await original_send(self, method, path, payload, headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", failing_tag_get)
        page = dashboard.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
        )
    assert page.status_code == 200, page.text
    reading = _reading_section(page.text)
    # The memory text remains readable, while tag status clearly reports a failed read (NOT unselected).
    assert "Use uv sync to update local dependencies." in reading
    assert 'data-bootstrap-state="read-failed"' in reading
    assert CATALOGS["en"]["bootstrap_status_read_failed"] in unescape(reading)
    assert CATALOGS["en"]["bootstrap_read_failed_notice"] in unescape(reading)
    assert CATALOGS["en"]["bootstrap_status_not_selected"] not in unescape(reading)
    assert _extract_bootstrap_forms(reading) == []

    # Simulate post-write readback failure: must report readback_failed instead of claiming success.
    get_count = {"n": 0}

    async def failing_readback(self: DashboardAPI, method: str, path: str, payload=None, headers=None):
        if method == "GET" and path.endswith("/tags"):
            get_count["n"] += 1
            if get_count["n"] == 2:
                return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
        return await original_send(self, method, path, payload, headers)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "send", failing_readback)
        result = dashboard.post(
            "/dashboard/notes/bootstrap-selection?lang=en",
            data={
                "scope": scope_id,
                "artifact_id": artifact_id,
                "revision": "1",
                "action": "remove",
                "expected_etag": current_etag,
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
    assert result.status_code == 503, result.text
    assert CATALOGS["en"]["bootstrap_error_readback_failed"] in _reading_section(result.text)


def test_isolated_scope_bootstrap_three_independent_requests_before_after_add_and_after_remove(tmp_path: Path) -> None:
    app, token = _create_enforced_app(tmp_path)
    with TestClient(app) as api_client, TestClient(app) as browser:
        api_client.headers["Authorization"] = f"Bearer {token}"
        scope_id = create_scope(api_client, "Isolated Bootstrap Acceptance")["scope_id"]
        memory_text = "Use make test to run the isolated project test suite."
        memory = _create_memory(api_client, scope_id, memory_text)
        artifact_id = memory["artifact"]["artifact_id"]
        _set_tags(api_client, scope_id, artifact_id, ["testing"])

        # Sign into Dashboard via cookie session alone.
        signed_in = browser.post(
            "/dashboard/session",
            data={"token": token},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303

        def bootstrap_request(event_id: str, *, enabled: bool = True) -> dict[str, Any]:
            response = api_client.post(
                "/v1/context/bootstrap",
                json={
                    "scope_id": scope_id,
                    "enabled": enabled,
                    "profile": "powercontext.scope-bootstrap.v1",
                    "lifecycle": "startup",
                    "integration": "codex",
                    "event_id": event_id,
                    "max_bytes": 4096,
                },
            )
            assert response.status_code == 200, response.text
            return response.json()

        # Request 1: before selecting the memory in Dashboard -> absent.
        before = bootstrap_request("evt-startup-before-1")
        assert before["status"] == "empty"
        assert before["items"] == []
        assert memory_text not in (before.get("content") or "")

        # Select the memory for startup via the Dashboard.
        page_before = browser.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "en"},
        )
        add_form = _extract_bootstrap_forms(_reading_section(page_before.text))[0]
        assert add_form.inputs["action"] == "add"
        added = browser.post(add_form.action, data=add_form.inputs, headers={"Origin": ORIGIN})
        assert added.status_code == 200
        assert 'data-bootstrap-state="selected"' in _reading_section(added.text)

        # Request 2: after adding via Dashboard (fresh event_id) -> present!
        after_add = bootstrap_request("evt-startup-after-add-2")
        assert after_add["status"] == "ready"
        assert any(item["artifact"]["artifact_id"] == artifact_id for item in after_add["items"])
        assert memory_text in (after_add.get("content") or "")

        # Host opt-in is preserved: a disabled bootstrap call stays skipped even after selecting a memory.
        disabled = bootstrap_request("evt-startup-disabled-check", enabled=False)
        assert disabled["status"] == "skipped"
        assert disabled["items"] == []

        # Remove the memory from startup via the Dashboard.
        remove_form = _extract_bootstrap_forms(_reading_section(added.text))[0]
        assert remove_form.inputs["action"] == "remove"
        removed = browser.post(remove_form.action, data=remove_form.inputs, headers={"Origin": ORIGIN})
        assert removed.status_code == 200
        assert 'data-bootstrap-state="unselected"' in _reading_section(removed.text)

        # Request 3: after removing via Dashboard (fresh event_id) -> absent again!
        after_remove = bootstrap_request("evt-startup-after-remove-3")
        assert after_remove["status"] == "empty"
        assert after_remove["items"] == []
        assert memory_text not in (after_remove.get("content") or "")


def test_bilingual_labels_casefolded_startup_tag_and_tag_limit_handling(dashboard: TestClient) -> None:
    # Verify label JSON files contain literal UTF-8 Chinese (no Unicode escapes) and matching keys.
    dashboard_dir = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard"
    zh_raw = (dashboard_dir / "labels.json").read_text(encoding="utf-8")
    en_raw = (dashboard_dir / "labels.en.json").read_text(encoding="utf-8")
    assert "\\u" not in zh_raw
    assert set(json.loads(zh_raw)) == set(json.loads(en_raw))

    scope_id = create_scope(dashboard, "双语与大小写标签")["scope_id"]
    memory = _create_memory(dashboard, scope_id, "运行测试请使用 make test。")
    artifact_id = memory["artifact"]["artifact_id"]

    # Mixed-case Bootstrap-Context tag is recognized as selected and removed cleanly while keeping ordinary tags.
    _set_tags(dashboard, scope_id, artifact_id, ["Bootstrap-Context", "ops"])
    for lang in ("zh", "en"):
        page = dashboard.get(
            "/dashboard/notes",
            params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": lang},
        )
        assert page.status_code == 200, page.text
        reading = _reading_section(page.text)
        assert 'data-bootstrap-state="selected"' in reading
        assert CATALOGS[lang]["bootstrap_status_selected"] in reading
        assert CATALOGS[lang]["bootstrap_candidate_notice"] in reading
        assert "Bootstrap-Context" in reading and "ops" in reading

    zh_page = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope_id, "artifact": artifact_id, "revision": "1", "lang": "zh"},
    )
    remove_form = _extract_bootstrap_forms(_reading_section(zh_page.text))[0]
    removed = dashboard.post(remove_form.action, data=remove_form.inputs, headers={"Origin": ORIGIN})
    assert removed.status_code == 200, removed.text
    assert CATALOGS["zh"]["bootstrap_feedback_removed"] in _reading_section(removed.text)
    assert _get_tags(dashboard, scope_id, artifact_id)[0] == ["ops"]

    # Filling to the deployment's 32-tag limit surfaces a clear 422 error without losing tags.
    max_tags = [f"tag-{index:02d}" for index in range(32)]
    _, full_etag = _set_tags(dashboard, scope_id, artifact_id, max_tags)
    at_limit = dashboard.post(
        "/dashboard/notes/bootstrap-selection?lang=en",
        data={
            "scope": scope_id,
            "artifact_id": artifact_id,
            "revision": "1",
            "action": "add",
            "expected_etag": full_etag,
        },
        headers={"Origin": ORIGIN},
    )
    assert at_limit.status_code == 422, at_limit.text
    at_limit_reading = _reading_section(at_limit.text)
    assert 'data-bootstrap-feedback="tag_limit"' in at_limit_reading
    assert CATALOGS["en"]["bootstrap_error_tag_limit"] in unescape(at_limit_reading)
    assert len(_get_tags(dashboard, scope_id, artifact_id)[0]) == 32


def test_search_pagination_and_reload_preserved_after_tag_conflict(dashboard: TestClient) -> None:
    scope_id = create_scope(dashboard, "Release Search Conflict Navigation")["scope_id"]
    for index in range(1, 9):
        _create_memory(dashboard, scope_id, f"Release checklist item {index}: verify changelog and tags.")
    _create_memory(dashboard, scope_id, "Unrelated lunch menu note for Friday.")

    labels = CATALOGS["en"]

    # Search for "Release" with >= 7 matches (PAGE_SIZE=6 -> 2 pages).
    search_page_1 = dashboard.get(
        "/dashboard/notes",
        params={"scope": scope_id, "q": "Release", "mode": "auto", "lang": "en"},
    )
    assert search_page_1.status_code == 200, search_page_1.text
    assert "Unrelated lunch menu note" not in search_page_1.text
    form_p1 = _extract_bootstrap_forms(_reading_section(search_page_1.text))[0]
    assert form_p1.inputs["q"] == "Release"
    assert form_p1.inputs["mode"] == "auto"
    selected_p1 = form_p1.inputs["artifact_id"]

    # Concurrently modify the selected memory's tags in another tab.
    _, updated_etag_p1 = _set_tags(dashboard, scope_id, selected_p1, ["release-ops", "tab-b-edit"])

    # Confirm the stale selection -> 412 conflict, preserving the other tab's tags AND search state.
    conflict_p1 = dashboard.post(
        form_p1.action,
        data=form_p1.inputs,
        headers={"Origin": ORIGIN},
    )
    assert conflict_p1.status_code == 412, conflict_p1.text
    assert "Unrelated lunch menu note" not in conflict_p1.text
    conflict_p1_reading = _reading_section(conflict_p1.text)
    assert 'data-bootstrap-feedback="conflict"' in conflict_p1_reading
    assert "tab-b-edit" in conflict_p1_reading
    assert set(_get_tags(dashboard, scope_id, selected_p1)[0]) == {"release-ops", "tab-b-edit"}

    # Following Next from the 412 HTML must keep q=Release and return 200 (not 422).
    next_href = _find_link_href(conflict_p1.text, labels["next_page"])
    next_query = parse_qs(urlsplit(next_href).query)
    assert next_query.get("q") == ["Release"]
    assert next_query.get("mode") == ["auto"]
    assert next_query.get("notes_page") == ["2"]

    search_page_2 = dashboard.get(next_href)
    assert search_page_2.status_code == 200, search_page_2.text
    assert "Unrelated lunch menu note" not in search_page_2.text
    assert 'value="Release"' in search_page_2.text

    # Following Reload from the 412 HTML must also preserve the search query and refresh tags/ETag.
    reload_p1_href = _find_link_href(conflict_p1_reading, labels["bootstrap_reload"])
    reload_p1_query = parse_qs(urlsplit(reload_p1_href).query)
    assert reload_p1_query.get("q") == ["Release"]
    assert reload_p1_query.get("mode") == ["auto"]
    assert reload_p1_query.get("artifact") == [selected_p1]

    reloaded_p1 = dashboard.get(reload_p1_href)
    assert reloaded_p1.status_code == 200, reloaded_p1.text
    assert "Unrelated lunch menu note" not in reloaded_p1.text
    reloaded_p1_reading = _reading_section(reloaded_p1.text)
    assert "tab-b-edit" in reloaded_p1_reading
    assert _extract_bootstrap_forms(reloaded_p1_reading)[0].inputs["expected_etag"] == updated_etag_p1

    # Also verify conflict while already on page 2 keeps Previous and Reload working cleanly.
    form_p2 = _extract_bootstrap_forms(_reading_section(search_page_2.text))[0]
    assert form_p2.inputs["q"] == "Release"
    assert form_p2.inputs["notes_page"] == "2"
    selected_p2 = form_p2.inputs["artifact_id"]
    _, updated_etag_p2 = _set_tags(dashboard, scope_id, selected_p2, ["page2-tab-b"])

    conflict_p2 = dashboard.post(
        form_p2.action,
        data=form_p2.inputs,
        headers={"Origin": ORIGIN},
    )
    assert conflict_p2.status_code == 412, conflict_p2.text
    conflict_p2_reading = _reading_section(conflict_p2.text)
    assert "page2-tab-b" in conflict_p2_reading

    prev_href = _find_link_href(conflict_p2.text, labels["previous_page"])
    prev_query = parse_qs(urlsplit(prev_href).query)
    assert prev_query.get("q") == ["Release"]
    assert prev_query.get("notes_page") == ["1"]
    assert dashboard.get(prev_href).status_code == 200

    reload_p2_href = _find_link_href(conflict_p2_reading, labels["bootstrap_reload"])
    reload_p2_query = parse_qs(urlsplit(reload_p2_href).query)
    assert reload_p2_query.get("q") == ["Release"]
    assert reload_p2_query.get("notes_page") == ["2"]
    reloaded_p2 = dashboard.get(reload_p2_href)
    assert reloaded_p2.status_code == 200, reloaded_p2.text
    assert _extract_bootstrap_forms(_reading_section(reloaded_p2.text))[0].inputs["expected_etag"] == updated_etag_p2

    # Also verify cursor-based browse pagination (without q) survives a 412 conflict on page 2.
    browse_page_1 = dashboard.get("/dashboard/notes", params={"scope": scope_id, "lang": "en"})
    assert browse_page_1.status_code == 200
    browse_next = _find_link_href(browse_page_1.text, labels["next_page"])
    browse_page_2 = dashboard.get(browse_next)
    assert browse_page_2.status_code == 200, browse_page_2.text

    browse_form_p2 = _extract_bootstrap_forms(_reading_section(browse_page_2.text))[0]
    assert browse_form_p2.inputs.get("notes_cursor")
    assert browse_form_p2.inputs.get("notes_history")
    browse_selected_p2 = browse_form_p2.inputs["artifact_id"]
    _set_tags(dashboard, scope_id, browse_selected_p2, ["browse-tab-b"])

    browse_conflict_p2 = dashboard.post(
        browse_form_p2.action,
        data=browse_form_p2.inputs,
        headers={"Origin": ORIGIN},
    )
    assert browse_conflict_p2.status_code == 412, browse_conflict_p2.text
    browse_prev_href = _find_link_href(browse_conflict_p2.text, labels["previous_page"])
    assert dashboard.get(browse_prev_href).status_code == 200
    browse_reload_href = _find_link_href(_reading_section(browse_conflict_p2.text), labels["bootstrap_reload"])
    browse_reload_query = parse_qs(urlsplit(browse_reload_href).query)
    assert browse_reload_query.get("notes_cursor") == [browse_form_p2.inputs["notes_cursor"]]
    assert browse_reload_query.get("notes_history") == [browse_form_p2.inputs["notes_history"]]
    assert dashboard.get(browse_reload_href).status_code == 200
