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

"""Select an active Atomic Memory for session startup from its Dashboard details."""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.runtime.application import ScopedRecordApplication
from powercontext.limits import MAX_TARGET_TAGS
from powercontext.server.app import _RuntimeNotReadyError
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant

EN = CATALOGS["en"]
ACTION = "/dashboard/notes/startup-context"


class _Form(dict[str, str]):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[_Form] = []
        self._current: _Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag == "form" and urlsplit(values.get("action", "")).path == ACTION:
            self._current = _Form(values["action"])
            self.forms.append(self._current)
        elif tag == "input" and self._current is not None and values.get("type") == "hidden":
            self._current[values["name"]] = values.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None


def _forms(html: str) -> list[_Form]:
    parser = _Forms()
    parser.feed(html)
    return parser.forms


def _form(html: str) -> _Form:
    forms = _forms(html)
    # The details render for both the desktop and the mobile reader.
    assert forms and all(form == forms[0] for form in forms), forms
    return forms[0]


def _memory(client: TestClient, scope: str, text: str, tags: list[str] | None = None, *, kind="convention") -> str:
    created = client.post(
        f"/v1/scopes/{scope}/artifacts",
        json={"family": "atomic-memory", "content": {"kind": kind, "text": text}},
    )
    assert created.status_code == 201, created.text
    artifact = created.json()["artifact_id"]
    if tags is not None:
        _, etag = _tags(client, scope, artifact)
        _put_tags(client, scope, artifact, tags, etag)
    return artifact


def _tags(client: TestClient, scope: str, artifact: str) -> tuple[list[str], str]:
    response = client.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/tags")
    assert response.status_code == 200, response.text
    return response.json()["tags"], response.headers["ETag"]


def _put_tags(client: TestClient, scope: str, artifact: str, tags: list[str], etag: str) -> None:
    response = client.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/tags", json={"tags": tags}, headers={"If-Match": etag}
    )
    assert response.status_code == 200, response.text


def _page(client: TestClient, scope: str, artifact: str, revision: int = 1, **params: Any):
    response = client.get(
        "/dashboard/notes", params={"scope": scope, "artifact": artifact, "revision": revision, "lang": "en", **params}
    )
    assert response.status_code == 200, response.text
    return response


def _post(client: TestClient, fields: dict[str, str], *, origin: str = "http://testserver"):
    url = fields.url if isinstance(fields, _Form) else ACTION
    return client.post(url, data=fields, headers={"Origin": origin}, follow_redirects=False)


def _outcome(response) -> dict[str, list[str]]:
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    assert location.path == "/dashboard/notes"
    return parse_qs(location.query)


def _follow(client: TestClient, response):
    followed = client.get(response.headers["location"])
    assert followed.status_code == 200, followed.text
    return followed


def _head_revision(client: TestClient, scope: str, artifact: str) -> int:
    head = client.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}")
    assert head.status_code == 200, head.text
    return head.json()["revision"]


def test_active_memory_offers_selection_with_scope_and_revision_explanation(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup offer")
    artifact = _memory(dashboard, scope["scope_id"], "Run tests with `make test`", ["team-rule", "release"])
    tags, etag = _tags(dashboard, scope["scope_id"], artifact)

    page = _page(dashboard, scope["scope_id"], artifact)

    assert EN["startup_context_unselected"] in page.text
    form = _form(page.text)
    assert form["action"] == "add"
    assert form["expected_etag"] == etag
    assert (form["scope"], form["artifact_id"], form["revision"]) == (scope["scope_id"], artifact, "1")
    assert EN["startup_context_scope_explain"].format(scope=scope["title"]) in page.text
    assert EN["startup_context_candidate"] in page.text
    assert 'type="button" data-startup-cancel' in page.text
    assert "<code>team-rule</code>" in page.text and "<code>release</code>" in page.text
    assert EN["historical_revision"] not in page.text
    assert _tags(dashboard, scope["scope_id"], artifact) == (tags, etag)


def test_add_then_remove_keeps_ordinary_tags_and_creates_no_revision(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup add remove")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule", "release"])

    added = _post(dashboard, _form(_page(dashboard, scope, artifact).text))
    assert _outcome(added)["startup_result"] == ["added"]
    page = _follow(dashboard, added)
    assert EN["startup_context_selected"] in page.text
    assert EN["startup_context_added"] in page.text
    tags, _ = _tags(dashboard, scope, artifact)
    assert set(tags) == {"team-rule", "release", "bootstrap-context"}
    assert _head_revision(dashboard, scope, artifact) == 1
    revisions = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/revisions")
    assert [item["revision"] for item in revisions.json()["items"]] == [1]

    form = _form(page.text)
    assert form["action"] == "remove"
    removed = _post(dashboard, form)
    assert _outcome(removed)["startup_result"] == ["removed"]
    assert EN["startup_context_removed"] in _follow(dashboard, removed).text
    assert set(_tags(dashboard, scope, artifact)[0]) == {"team-rule", "release"}
    assert _head_revision(dashboard, scope, artifact) == 1

    refreshed = _page(dashboard, scope, artifact)
    assert refreshed.headers["Cache-Control"] == "no-store"
    assert EN["startup_context_unselected"] in refreshed.text
    assert EN["startup_context_removed"] not in refreshed.text
    assert _form(refreshed.text)["action"] == "add"


def test_directly_referencing_scope_can_receive_a_selected_memory(dashboard: TestClient) -> None:
    owner = create_scope(dashboard, "Shared conventions")["scope_id"]
    artifact = _memory(dashboard, owner, "Run tests", ["testing"])
    project = dashboard.post(
        "/v1/scopes",
        json={
            "title": "Project",
            "summary": "Uses conventions",
            "idempotency_key": "project",
            "context_references": [owner],
        },
    )
    assert project.status_code == 201, project.text
    page = _page(dashboard, owner, artifact)
    assert "Scopes that directly reference it" in page.text
    assert _outcome(_post(dashboard, _form(page.text)))["startup_result"] == ["added"]
    response = dashboard.post(
        "/v1/context/bootstrap",
        json={"scope_id": project.json()["scope_id"], "enabled": True, "lifecycle": "startup", "integration": "test"},
    )
    assert response.status_code == 200, response.text
    assert [(item["scope_id"], item["artifact"]["artifact_id"]) for item in response.json()["items"]] == [
        (owner, artifact)
    ]


def test_case_variant_startup_tag_is_recognized_and_removed(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup case variant")["scope_id"]
    artifact = _memory(dashboard, scope, "Use the release checklist", ["Bootstrap-Context", "ops"])

    page = _page(dashboard, scope, artifact)
    assert EN["startup_context_selected"] in page.text
    form = _form(page.text)
    assert form["action"] == "remove"

    assert _outcome(_post(dashboard, form))["startup_result"] == ["removed"]
    assert _tags(dashboard, scope, artifact)[0] == ["ops"]


def test_readback_detects_an_ordinary_tag_removed_after_confirmation(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup readback")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests", ["testing"])
    added = _post(dashboard, _form(_page(dashboard, scope, artifact).text))
    tags, etag = _tags(dashboard, scope, artifact)
    assert tags == ["bootstrap-context", "testing"]
    _put_tags(dashboard, scope, artifact, ["bootstrap-context"], etag)

    page = _follow(dashboard, added)
    assert EN["startup_context_added"] not in page.text
    assert EN["startup_context_error_changed"] in page.text
    assert EN["startup_context_selected"] in page.text


def test_long_search_survives_confirmation_without_inflating_the_form(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup search")["scope_id"]
    query = "테스트" * 500
    artifact = _memory(dashboard, scope, query, ["testing"])
    form = _form(_page(dashboard, scope, artifact, q=query, mode="fts").text)
    response = _post(dashboard, form)
    assert _outcome(response)["q"] == [query]
    assert EN["startup_context_added"] in _follow(dashboard, response).text


def test_confirmation_from_another_page_does_not_depend_on_its_cursor(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup pagination")["scope_id"]
    for i in range(2):
        _memory(dashboard, scope, f"Run test {i}")
    page = dashboard.post("/v1/atomic-memory/list", json={"scope_id": scope, "states": ["active"], "limit": 1})
    cursor = page.json()["next_cursor"]
    assert cursor
    second = dashboard.get("/dashboard/notes", params={"scope": scope, "notes_cursor": cursor, "lang": "en"})
    assert second.status_code == 200, second.text
    form = _form(second.text)
    saved = _post(dashboard, form)
    assert "notes_cursor" not in _outcome(saved)
    assert _outcome(saved)["artifact"] == [form["artifact_id"]]
    assert EN["startup_context_added"] in _follow(dashboard, saved).text
    assert EN["startup_context_error_conflict"] in _follow(dashboard, _post(dashboard, form)).text


def test_excluded_kind_prevents_selection_but_allows_removal(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup exclusion")["scope_id"]
    artifact = _memory(dashboard, scope, "Review the budget", ["team"], kind="token-budget")
    page = _page(dashboard, scope, artifact)
    assert EN["startup_context_excluded"] in page.text
    assert _forms(page.text) == []
    _, etag = _tags(dashboard, scope, artifact)
    forged = {"scope": scope, "artifact_id": artifact, "revision": "1", "action": "add", "expected_etag": etag}
    assert _outcome(_post(dashboard, forged))["startup_error"] == ["excluded"]
    assert _tags(dashboard, scope, artifact) == (["team"], etag)

    _put_tags(dashboard, scope, artifact, ["team", "bootstrap-context"], etag)
    tagged = _page(dashboard, scope, artifact)
    assert EN["startup_context_excluded"] in tagged.text
    form = _form(tagged.text)
    assert form["action"] == "remove"
    assert EN["startup_context_removed"] in _follow(dashboard, _post(dashboard, form)).text
    assert _tags(dashboard, scope, artifact)[0] == ["team"]


def test_tag_limit_leaves_ordinary_tags_intact(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup label limit")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests", [f"tag-{i}" for i in range(MAX_TARGET_TAGS)])
    before = _tags(dashboard, scope, artifact)
    page = _follow(dashboard, _post(dashboard, _form(_page(dashboard, scope, artifact).text)))
    assert EN["startup_context_error_tag_limit"] in page.text
    assert _tags(dashboard, scope, artifact) == before


def test_stale_etag_conflict_preserves_other_window_change(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup conflict")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule"])
    stale = _form(_page(dashboard, scope, artifact).text)
    _, etag = _tags(dashboard, scope, artifact)
    _put_tags(dashboard, scope, artifact, ["team-rule", "ops"], etag)

    conflict = _post(dashboard, stale)
    assert _outcome(conflict)["startup_error"] == ["conflict"]
    assert set(_tags(dashboard, scope, artifact)[0]) == {"ops", "team-rule"}
    page = _follow(dashboard, conflict)
    assert 'role="alert"' in page.text
    assert EN["startup_context_error_conflict"] in page.text
    assert _forms(page.text) == []
    reload_url = page.text.split("data-startup-reload", 1)[0].rsplit('href="', 1)[1].split('"', 1)[0]
    assert "startup_" not in reload_url
    assert artifact in reload_url

    first_window = _form(_page(dashboard, scope, artifact).text)
    second_window = dict(first_window, action="remove")
    assert _outcome(_post(dashboard, first_window))["startup_result"] == ["added"]
    assert _outcome(_post(dashboard, second_window))["startup_error"] == ["conflict"]
    assert "bootstrap-context" in _tags(dashboard, scope, artifact)[0]


def test_tag_change_just_before_conditional_write_preserves_other_window_update(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Startup race")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests", ["testing"])
    form = _form(_page(dashboard, scope, artifact).text)
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/tags"
    send = DashboardAPI.send

    async def interleave(api, method, url, *args, **kwargs):
        if method == "PUT" and url == path:
            other = await api.client.put(
                url, headers={"If-Match": form["expected_etag"]}, json={"tags": ["testing", "ops"]}
            )
            assert other.status_code == 200, other.text
        return await send(api, method, url, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", interleave)
    conflict = _post(dashboard, form)
    assert _outcome(conflict)["startup_error"] == ["conflict"]
    assert EN["startup_context_error_conflict"] in _follow(dashboard, conflict).text
    assert _tags(dashboard, scope, artifact)[0] == ["ops", "testing"]


# scope.admin grants no read, so the admin case also holds scope.viewer: it can read but does not own the memory.
@pytest.mark.parametrize("roles", [("scope.viewer",), ("scope.contributor",), ("scope.admin", "scope.viewer")])
def test_read_only_principals_cannot_update_startup_selection(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, roles: tuple[str, ...]
) -> None:
    scope = create_scope(dashboard, f"Startup read only {roles[0]}")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule"])
    owner_form = _form(_page(dashboard, scope, artifact).text)
    tags, etag = _tags(dashboard, scope, artifact)
    principal = PrincipalRef(type="user", id=f"startup-{roles[0]}")
    for role in roles:
        _grant(dashboard, {"type": principal.type, "id": principal.id}, {"type": "scope", "scope_id": scope}, role)
    authentication = cast(FastAPI, dashboard.app).state.authentication_provider

    with monkeypatch.context() as patch:
        patch.setattr(authentication, "_principal", principal)
        page = _page(dashboard, scope, artifact)
        assert EN["startup_context_unselected"] in page.text
        assert EN["startup_context_read_only"] in page.text
        assert _forms(page.text) == []
        assert _outcome(_post(dashboard, owner_form))["startup_error"] == ["forbidden"]

    assert _tags(dashboard, scope, artifact) == (tags, etag)


def test_failed_tag_read_is_not_reported_as_unselected(dashboard: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    scope = create_scope(dashboard, "Startup read failure")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule"])
    added = _post(dashboard, _form(_page(dashboard, scope, artifact).text))
    assert _tags(dashboard, scope, artifact)[0] == ["bootstrap-context", "team-rule"]

    async def unavailable(self, target):
        raise _RuntimeNotReadyError

    monkeypatch.setattr(ScopedRecordApplication, "get_tags", unavailable)
    for page in (_follow(dashboard, added), _page(dashboard, scope, artifact)):
        assert "Run tests with `make test`" in page.text
        assert EN["startup_context_read_error"] in page.text
        assert EN["startup_context_added"] not in page.text
        assert EN["startup_context_unselected"] not in page.text
        assert EN["startup_context_selected"] not in page.text
        assert _forms(page.text) == []


def test_permission_check_outage_is_distinct_from_denial(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Startup permission check")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests", ["testing"])
    form = _form(_page(dashboard, scope, artifact).text)
    send = DashboardAPI.send

    async def unavailable(api, method, path, *args, **kwargs):
        if path == "/v1/access/check":
            return httpx.Response(503)
        return await send(api, method, path, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", unavailable)
    page = _page(dashboard, scope, artifact)
    assert EN["startup_context_read_only"] not in page.text
    assert EN["startup_context_access_error"] in page.text
    assert EN["startup_context_unselected"] in page.text
    assert _forms(page.text) == []
    assert _outcome(_post(dashboard, form))["startup_error"] == ["unavailable"]
    assert _tags(dashboard, scope, artifact)[0] == ["testing"]


def test_historical_revision_and_inactive_memory_are_not_editable(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup history")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule"])
    first_form = _form(_page(dashboard, scope, artifact).text)
    assert _outcome(_post(dashboard, first_form))["startup_result"] == ["added"]
    first_form = _form(_page(dashboard, scope, artifact).text)
    revised = dashboard.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}",
        headers={"If-Match": '"revision:1"'},
        json={"content": {"kind": "convention", "text": "Run tests with `make test -j4`"}},
    )
    assert revised.status_code == 200, revised.text
    tags = _tags(dashboard, scope, artifact)

    historical = _page(dashboard, scope, artifact, 1)
    assert EN["startup_context_historical"] in historical.text
    assert f"artifact={artifact}&amp;revision=2" in historical.text
    assert _forms(historical.text) == []
    assert _outcome(_post(dashboard, first_form))["startup_error"] == ["not_current"]

    current_form = _form(_page(dashboard, scope, artifact, 2).text)
    assert current_form["revision"] == "2"
    assert current_form["action"] == "remove"

    state = dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/state").json()
    forgotten = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {"artifact": state["artifact"], "state_version": state["state_version"]},
            "state": "forgotten",
        },
    )
    assert forgotten.status_code == 200, forgotten.text
    inactive = _page(dashboard, scope, artifact, 2, note_state="forgotten")
    assert EN["startup_context_inactive"] in inactive.text
    assert _forms(inactive.text) == []
    assert _outcome(_post(dashboard, current_form))["startup_error"] == ["inactive"]
    assert _tags(dashboard, scope, artifact) == tags


def test_startup_selection_rejects_cross_origin_oversized_and_malformed_posts(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Startup rejected posts")["scope_id"]
    artifact = _memory(dashboard, scope, "Run tests with `make test`", ["team-rule"])
    form = _form(_page(dashboard, scope, artifact).text)
    tags = _tags(dashboard, scope, artifact)

    assert _post(dashboard, form, origin="https://foreign.example").status_code == 403
    assert _post(dashboard, dict(form, return_query="x" * (17 * 1024))).status_code == 413
    assert _post(dashboard, {key: value for key, value in form.items() if key != "expected_etag"}).status_code == 422
    assert _post(dashboard, dict(form, action="toggle")).status_code == 422
    assert _tags(dashboard, scope, artifact) == tags
