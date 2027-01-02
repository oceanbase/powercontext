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

"""Check session-only startup selection through the public HTTP boundary."""

from html import unescape
from uuid import uuid4

import pytest

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant, _revoke


def _fixture(client, kind="fact"):
    scope = create_scope(client, "Project")["scope_id"]
    saved = client.post(
        "/v1/memory/remember", json={"scope_id": scope, "kind": kind, "text": "Run tests with make test"}
    ).raise_for_status()
    ref = saved.json()["records"][0]["artifact"]
    fields = {"scope": scope, "artifact": ref["artifact_id"], "revision": str(ref["revision"])}
    return fields, f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"


def _post(client, fields, etag, action="add"):
    return client.post(
        "/dashboard/notes/startup?lang=en",
        data={**fields, "action": action, "etag": etag},
        headers={"Origin": str(client.base_url).rstrip("/")},
        follow_redirects=False,
    )


def _bootstrap(client, fields):
    response = client.post(
        "/v1/context/bootstrap",
        json={
            "scope_id": fields["scope"],
            "enabled": True,
            "integration": "dashboard-selection-test",
            "event_id": str(uuid4()),
            "lifecycle": "startup",
            "max_bytes": 4096,
        },
    ).raise_for_status()
    return [item["artifact"] for item in response.json()["items"]]


def test_session_add_verify_bootstrap_and_remove(dashboard):
    fields, artifact = _fixture(dashboard)
    path = artifact + "/tags"
    initial = dashboard.get(path).headers["etag"]
    tagged = dashboard.put(path, json={"tags": ["Build", "项目"]}, headers={"If-Match": initial}).raise_for_status()
    original = dashboard.get(artifact).headers["etag"]
    assert _bootstrap(dashboard, fields) == []
    authorization = dashboard.headers.pop("Authorization")
    try:
        login = dashboard.post(
            "/dashboard/session",
            data={"token": authorization.removeprefix("Bearer ")},
            headers={"Origin": str(dashboard.base_url).rstrip("/")},
            follow_redirects=False,
        )
        assert login.status_code == 303
        page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
        assert page.status_code == 200, page.text
        assert "Add to startup" in page.text and tagged.headers["etag"] in unescape(page.text)
        assert authorization[7:] not in page.text
        selected = _post(dashboard, fields, tagged.headers["etag"])
        assert selected.status_code == 303 and "startup_notice" not in selected.headers["location"]
        assert 'data-startup-selected="yes"' in dashboard.get(selected.headers["location"]).text
    finally:
        dashboard.headers["Authorization"] = authorization
    after = dashboard.get(path)
    assert set(after.json()["tags"]) == {"Build", "项目", "bootstrap-context"}
    assert dashboard.get(artifact).headers["etag"] == original
    assert _bootstrap(dashboard, fields) == [
        {"family": "atomic-memory", "artifact_id": fields["artifact"], "revision": 1}
    ]
    removed = _post(dashboard, fields, after.headers["etag"], "remove")
    assert 'data-startup-selected="no"' in dashboard.get(removed.headers["location"]).text
    assert set(dashboard.get(path).json()["tags"]) == {"Build", "项目"}
    assert dashboard.get(artifact).headers["etag"] == original
    assert _bootstrap(dashboard, fields) == []


@pytest.mark.parametrize("race", ["before", "during"])
def test_tags_from_another_window_survive(dashboard, monkeypatch, race):
    fields, artifact = _fixture(dashboard)
    path = artifact + "/tags"
    original = dashboard.get(path).headers["etag"]
    if race == "before":
        dashboard.put(path, json={"tags": ["concurrent"]}, headers={"If-Match": original}).raise_for_status()
    else:
        send = DashboardAPI.send

        async def concurrent(api, method, url, *args, **kwargs):
            if method == "PUT" and url == path:
                assert kwargs["headers"] == {"If-Match": original}
                response = await send(api, method, url, {"tags": ["concurrent"]}, headers={"If-Match": original})
                assert response.status_code == 200
            return await send(api, method, url, *args, **kwargs)

        monkeypatch.setattr(DashboardAPI, "send", concurrent)
    redirect = _post(dashboard, fields, original)
    assert "startup_notice=conflict" in redirect.headers["location"]
    page = dashboard.get(redirect.headers["location"])
    assert "another window" in page.text and "/dashboard/notes/startup?" not in page.text
    assert dashboard.get(path).json()["tags"] == ["concurrent"]


def test_no_action_on_historical_revision(dashboard):
    fields, artifact = _fixture(dashboard)
    etag = dashboard.get(artifact + "/tags").headers["etag"]
    revision = dashboard.get(artifact).headers["etag"]
    dashboard.put(
        artifact, json={"content": {"kind": "fact", "text": "Use make check"}}, headers={"If-Match": revision}
    ).raise_for_status()
    page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
    assert "Only the current active revision" in page.text and "/dashboard/notes/startup?" not in page.text
    assert "startup_notice=changed" in _post(dashboard, fields, etag).headers["location"]
    assert dashboard.get(artifact + "/tags").json()["tags"] == []


def test_failed_read_is_distinct_and_foreign_form_is_rejected(dashboard, monkeypatch):
    fields, artifact = _fixture(dashboard)
    path = artifact + "/tags"
    send = DashboardAPI.send

    async def unavailable(api, method, url, *args, **kwargs):
        if method == "GET" and url == path:
            raise ReadError(503, "service_unavailable")
        return await send(api, method, url, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", unavailable)
    page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
    assert "Could not read the startup selection" in page.text
    assert "data-startup-selected=" not in page.text and "/dashboard/notes/startup?" not in page.text
    assert (
        dashboard.post("/dashboard/notes/startup", data=fields, headers={"Origin": "https://other.test"}).status_code
        == 403
    )


def test_cannot_submit_a_stale_form_after_forget(dashboard):
    fields, artifact = _fixture(dashboard)
    etag = dashboard.get(artifact + "/tags").headers["etag"]
    state = dashboard.get(artifact + "/state").json()
    target = {"artifact": state["artifact"], "state_version": state["state_version"]}
    dashboard.post(
        "/v1/atomic-memory/lifecycle", json={"scope_id": fields["scope"], "target": target, "state": "forgotten"}
    ).raise_for_status()
    page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en", "note_state": "forgotten"})
    assert "Only the current active revision" in page.text and "/dashboard/notes/startup?" not in page.text
    assert "startup_notice=changed" in _post(dashboard, fields, etag).headers["location"]


def test_viewer_cannot_force_an_update(dashboard, monkeypatch):
    fields, artifact = _fixture(dashboard)
    path = artifact + "/tags"
    etag = dashboard.get(path).headers["etag"]
    reader = {"type": "user", "id": "startup-reader"}
    _grant(dashboard, reader, {"type": "scope", "scope_id": fields["scope"]}, "scope.viewer")
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
        page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
        assert "cannot change it" in page.text and "/dashboard/notes/startup?" not in page.text
        assert "startup_notice=denied" in _post(dashboard, fields, etag).headers["location"]
    assert dashboard.get(path).headers["etag"] == etag


def test_secret_kind_is_excluded_and_existing_label_uses_tag_normalization(dashboard):
    fields, artifact = _fixture(dashboard, kind="access-key")
    path = artifact + "/tags"
    etag = dashboard.get(path).headers["etag"]
    page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
    assert "excluded from startup" in page.text and "/dashboard/notes/startup?" not in page.text
    assert "startup_notice=changed" in _post(dashboard, fields, etag).headers["location"]
    labeled = dashboard.put(path, json={"tags": ["Bootstrap-Context", "Keep"]}, headers={"If-Match": etag})
    assert labeled.status_code == 200
    assert "Remove from startup" in dashboard.get("/dashboard/notes", params={**fields, "lang": "en"}).text
    _post(dashboard, fields, labeled.headers["etag"], "remove")
    assert dashboard.get(path).json()["tags"] == ["Keep"]


def test_lost_verification_never_replays_the_conditional_write(dashboard, monkeypatch):
    fields, artifact = _fixture(dashboard)
    path = artifact + "/tags"
    initial = dashboard.get(path).headers["etag"]
    send = DashboardAPI.send
    calls = []

    async def lose_confirmation(api, method, url, *args, **kwargs):
        if url == path:
            calls.append(method)
            if calls == ["GET", "PUT", "GET"]:
                raise ReadError(503, "service_unavailable")
        return await send(api, method, url, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", lose_confirmation)
    redirect = _post(dashboard, fields, initial)
    assert "startup_notice=failed" in redirect.headers["location"]
    assert calls == ["GET", "PUT", "GET"]
    assert dashboard.get(path).json()["tags"] == ["bootstrap-context"]


def test_owner_without_scope_grant_renders_record_only_without_scope_title(dashboard, monkeypatch):
    secret_title = "Confidential Scope Title"
    scope = create_scope(dashboard, secret_title)["scope_id"]
    owner = {"type": "user", "id": "startup-owner"}
    binding = _grant(dashboard, owner, {"type": "scope", "scope_id": scope}, "scope.contributor")
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**owner))
        saved = dashboard.post(
            "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": "Run tests with make test"}
        ).raise_for_status()
        ref = saved.json()["records"][0]["artifact"]
    _revoke(dashboard, binding)
    fields = {"scope": scope, "artifact": ref["artifact_id"], "revision": str(ref["revision"])}
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**owner))
        page = dashboard.get("/dashboard/notes", params={**fields, "lang": "en"})
        assert page.status_code == 200, page.text
        assert "Run tests with make test" in page.text
        assert secret_title not in page.text
        assert scope in page.text
