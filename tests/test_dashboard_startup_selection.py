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

"""Session-authenticated selection against real tag and bootstrap endpoints."""

from html import unescape
from uuid import uuid4

import pytest

from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def setup_memory(client, kind="fact"):
    scope = create_scope(client, "Startup selection")["scope_id"]
    result = client.post(
        "/v1/memory/remember", json={"scope_id": scope, "kind": kind, "text": "Run tests with make test"}
    )
    assert result.status_code == 200, result.text
    ref = result.json()["records"][0]["artifact"]
    base = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    current = client.get(base + "/tags")
    assert (
        client.put(
            base + "/tags", json={"tags": ["Testing"]}, headers={"If-Match": current.headers["ETag"]}
        ).status_code
        == 200
    )
    return scope, ref, base


def fields(client, scope, ref, base, action="add"):
    state = client.get(base + "/state").json()
    return {
        "scope": scope,
        "artifact": ref["artifact_id"],
        "revision": str(ref["revision"]),
        "state_version": str(state["state_version"]),
        "action": action,
        "etag": client.get(base + "/tags").headers["ETag"],
    }


def submit(client, data):
    return client.post("/dashboard/notes/startup?lang=en", data=data, headers={"Origin": "http://testserver"})


def bootstrap(client, scope):
    response = client.post(
        "/v1/context/bootstrap",
        json={
            "scope_id": scope,
            "enabled": True,
            "lifecycle": "startup",
            "integration": "acceptance",
            "event_id": str(uuid4()),
            "max_bytes": 4096,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_session_add_remove_and_three_bootstrap_events(dashboard):
    scope, ref, base = setup_memory(dashboard)
    before = bootstrap(dashboard, scope)
    assert not before["items"]
    data = fields(dashboard, scope, ref, base)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    login = dashboard.post(
        "/dashboard/session", data={"token": token}, headers={"Origin": "http://testserver"}, follow_redirects=False
    )
    assert login.status_code == 303, login.text
    url = "/dashboard/notes/startup"
    view = dashboard.get(
        url, params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"}
    )
    assert view.status_code == 200, view.text
    assert "Not selected for startup" in view.text
    assert unescape(data["etag"]) in unescape(view.text)
    added = submit(dashboard, data)
    assert added.status_code == 200, added.text
    assert "readback verified" in added.text
    # Observer credentials remain outside page scripts and browser operations.
    dashboard.headers["Authorization"] = "Bearer " + token
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]
    pending_payload = {
        "scope_id": scope,
        "enabled": True,
        "lifecycle": "startup",
        "integration": "acceptance",
        "event_id": "pending",
        "max_bytes": 4096,
    }
    during = dashboard.post("/v1/context/bootstrap", json=pending_payload).json()
    assert during["items"][0]["artifact"] == ref
    removal = fields(dashboard, scope, ref, base, "remove")
    dashboard.headers.pop("Authorization")
    assert submit(dashboard, removal).status_code == 200
    dashboard.headers["Authorization"] = "Bearer " + token
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]
    assert not bootstrap(dashboard, scope)["items"]
    assert dashboard.get(base).json()["revision"] == ref["revision"]
    # Existing pending events retain their original exact references.
    repeated = dashboard.post("/v1/context/bootstrap", json=pending_payload)
    assert repeated.status_code == 200
    assert repeated.json()["items"] == during["items"]


def test_conflict_preserves_ordinary_labels_and_requires_reload(dashboard):
    scope, ref, base = setup_memory(dashboard)
    old = fields(dashboard, scope, ref, base)
    assert (
        dashboard.put(
            base + "/tags", json={"tags": ["Testing", "Other"]}, headers={"If-Match": old["etag"]}
        ).status_code
        == 200
    )
    response = submit(dashboard, old)
    assert response.status_code == 412, response.text
    assert "data-startup-form" not in response.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["Other", "Testing"]


@pytest.mark.parametrize("kind", ["access-key", "Private_Key", "secret"])
def test_secret_add_rejected_but_existing_selection_removable(dashboard, kind):
    scope, ref, base = setup_memory(dashboard, kind)
    data = fields(dashboard, scope, ref, base)
    assert submit(dashboard, data).status_code == 422
    assert (
        dashboard.put(
            base + "/tags", json={"tags": ["Testing", "Bootstrap-Context"]}, headers={"If-Match": data["etag"]}
        ).status_code
        == 200
    )
    assert submit(dashboard, fields(dashboard, scope, ref, base, "remove")).status_code == 200
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_missing_precondition_origin_and_state_version(dashboard):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    assert dashboard.post("/dashboard/notes/startup", data=data).status_code == 403
    assert submit(dashboard, {**data, "state_version": "999"}).status_code == 409
    del data["etag"]
    assert submit(dashboard, data).status_code == 428
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_lost_write_response_never_reports_success_or_retries(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def lost(self, method, path, payload=None, headers=None):
        response = await original(self, method, path, payload, headers)
        if method == "PUT" and path.endswith("/tags"):
            from powercontext.server.dashboard.errors import ReadError

            raise ReadError(503, "service_unavailable")
        return response

    monkeypatch.setattr(DashboardAPI, "send", lost)
    result = submit(dashboard, data)
    assert result.status_code == 503
    assert "operation outcome is unknown" in result.text
    assert "readback verified" not in result.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]


def test_permission_check_failure_preserves_known_selection(dashboard, monkeypatch):
    from powercontext.server.dashboard import startup_selection
    from powercontext.server.dashboard.errors import ReadError

    scope, ref, base = setup_memory(dashboard)
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 200

    async def unavailable(*args):
        raise ReadError(503, "service_unavailable")

    monkeypatch.setattr(startup_selection, "replace_allowed", unavailable)
    result = dashboard.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"},
    )
    assert "Selected for startup" in result.text
    assert "Unable to check editing permission" in result.text
    assert "data-startup-form" not in result.text


def test_tag_read_failure_is_not_unselected(dashboard, monkeypatch):
    import httpx

    scope, ref, _base = setup_memory(dashboard)
    original = DashboardAPI.send

    async def unavailable(self, method, path, payload=None, headers=None):
        if method == "GET" and path.endswith("/tags"):
            return httpx.Response(503)
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", unavailable)
    result = dashboard.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"},
    )
    assert result.status_code == 503
    assert "Startup selection could not be read" in result.text
    assert "Not selected for startup" not in result.text


def test_historical_revision_submission_rejected(dashboard):
    scope, ref, base = setup_memory(dashboard)
    old = fields(dashboard, scope, ref, base)
    head = dashboard.get(base)
    update = dashboard.put(
        base,
        json={"content": {"kind": "fact", "text": "Run all tests with make test"}},
        headers={"If-Match": head.headers["ETag"]},
    )
    assert update.status_code == 200, update.text
    assert submit(dashboard, old).status_code == 409
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_successful_write_with_failed_readback_is_accepted_unknown(dashboard, monkeypatch):
    import httpx

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send
    accepted = False

    async def broken(self, method, path, payload=None, headers=None):
        nonlocal accepted
        if accepted and method == "GET" and path.endswith("/tags"):
            return httpx.Response(503)
        result = await original(self, method, path, payload, headers)
        if method == "PUT" and path.endswith("/tags"):
            accepted = True
        return result

    monkeypatch.setattr(DashboardAPI, "send", broken)
    result = submit(dashboard, data)
    assert result.status_code == 503
    assert "service accepted the change" in result.text
    assert "readback verified" not in result.text


def test_read_only_principal_can_read_but_cannot_submit(dashboard, monkeypatch):
    from powercontext.builtin.authz import PrincipalRef
    from tests.test_dashboard_generation import _grant

    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    reader = {"type": "user", "id": "startup-reader"}
    _grant(dashboard, reader, {"type": "scope", "scope_id": scope}, "scope.viewer")
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
    result = dashboard.get(
        "/dashboard/notes/startup",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"], "lang": "en"},
    )
    assert result.status_code == 200
    assert "Not selected for startup" in result.text
    assert "read-only access" in result.text
    assert "data-startup-form" not in result.text
    assert submit(dashboard, data).status_code == 403
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_lifecycle_round_trip_rejects_old_selection(dashboard):
    scope, ref, base = setup_memory(dashboard)
    old = fields(dashboard, scope, ref, base)
    current = dashboard.get(base + "/state").json()
    forgotten = dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {"artifact": ref, "state_version": current["state_version"]},
            "state": "forgotten",
        },
    )
    assert forgotten.status_code == 200, forgotten.text
    restored = dashboard.post(
        "/v1/atomic-memory/restorations",
        json={"scope_id": scope, "target": {"artifact_id": ref["artifact_id"], "revision": ref["revision"]}},
    )
    assert restored.status_code == 200, restored.text
    current = dashboard.get(base + "/state").json()
    assert current["state"] == "active"
    assert current["state_version"] > int(old["state_version"])
    assert submit(dashboard, old).status_code == 409
    assert dashboard.get(base + "/tags").json()["tags"] == ["Testing"]


def test_tag_change_during_put_is_not_overwritten(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def competing(self, method, path, payload=None, headers=None):
        if method == "PUT" and path.endswith("/tags"):
            other = await original(self, "PUT", path, {"tags": ["Testing", "Concurrent"]}, headers)
            assert other.status_code == 200
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", competing)
    assert submit(dashboard, data).status_code == 412
    assert dashboard.get(base + "/tags").json()["tags"] == ["Concurrent", "Testing"]


def test_capacity_rejects_add_without_dropping_ordinary_tags(dashboard):
    scope, ref, base = setup_memory(dashboard)
    ordinary = [f"tag-{index:02}" for index in range(32)]
    tags = dashboard.get(base + "/tags")
    result = dashboard.put(base + "/tags", json={"tags": ordinary}, headers={"If-Match": tags.headers["ETag"]})
    assert result.status_code == 200, result.text
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 422
    assert dashboard.get(base + "/tags").json()["tags"] == ordinary


def test_content_change_between_check_and_write_is_reported_without_rollback(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def changing(self, method, path, payload=None, headers=None):
        if method == "PUT" and path.endswith("/tags"):
            updated = await original(
                self,
                "PUT",
                path.removesuffix("/tags"),
                {"content": {"kind": "fact", "text": "Use make test for all checks"}},
                {"If-Match": '"revision:1"'},
            )
            assert updated.status_code == 200, updated.text
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", changing)
    result = submit(dashboard, data)
    assert result.status_code == 409
    assert "Nothing was rolled back" in result.text
    assert "readback verified" not in result.text
    assert dashboard.get(base + "/tags").json()["tags"] == ["bootstrap-context", "Testing"]


def test_existing_target_state_sends_no_tag_write(dashboard, monkeypatch):
    scope, ref, base = setup_memory(dashboard)
    assert submit(dashboard, fields(dashboard, scope, ref, base)).status_code == 200
    data = fields(dashboard, scope, ref, base)
    original = DashboardAPI.send

    async def no_write(self, method, path, payload=None, headers=None):
        assert method != "PUT", "An already satisfied action must send zero writes"
        return await original(self, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", no_write)
    result = submit(dashboard, data)
    assert result.status_code == 200
    assert "No write was sent" in result.text
