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

"""验证会话启动选择的写入条件和权限。"""

import re
from html import unescape

import httpx
import pytest

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant

ORIGIN = "http://testserver"


@pytest.fixture
def memory(dashboard):
    scope = create_scope(dashboard, "Testing")["scope_id"]
    ref = dashboard.post(
        "/v1/memory/remember", json={"scope_id": scope, "kind": "constraint", "text": "Run tests with make test"}
    ).json()["records"][0]["artifact"]
    base = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    return {"scope": scope, "artifact": ref["artifact_id"], "revision": ref["revision"]}, base


def read(client, params):
    return client.get("/dashboard/notes", params={**params, "lang": "en"}).raise_for_status().text


def update(client, params, etag=None, action="add", origin=ORIGIN):
    headers = {"Origin": origin}
    if etag:
        headers["If-Match"] = etag
    return client.post("/dashboard/notes/startup?lang=en", headers=headers, data={**params, "action": action})


@pytest.mark.parametrize("public", [True, False])
def test_preserve_ordinary_tags_and_case_insensitive_startup_selection(dashboard, memory, public, monkeypatch):
    if public:
        monkeypatch.setattr("powercontext.server.dashboard.api._builtin_runtime", lambda request: None)
    params, base = memory
    path = base + "/tags"
    initial = dashboard.get(path)
    dashboard.put(
        path, headers={"If-Match": initial.headers["etag"]}, json={"tags": ["Tests", "BOOTSTRAP-context"]}
    ).raise_for_status()
    page = read(dashboard, params)
    assert "Remove from startup" in page and "Tests" in page
    match = re.search('data-etag="([^"]+)"', page)
    assert match
    etag = unescape(match[1])
    assert update(dashboard, params, etag, "remove", "https://foreign.example").status_code == 403
    assert update(dashboard, params, None, "remove").status_code == 428
    assert update(dashboard, params, etag, "remove").json() == {"verified": True}
    assert dashboard.get(path).json()["tags"] == ["Tests"]
    assert dashboard.get(base).json()["revision"] == 1
    assert "Select for startup" in read(dashboard, params)


@pytest.mark.parametrize("change", ["revise", "forget", "retag"])
def test_change_during_confirmation(dashboard, memory, change):
    params, base = memory
    etag = dashboard.get(base + "/tags").headers["etag"]
    if change == "retag":
        dashboard.put(base + "/tags", headers={"If-Match": etag}, json={"tags": ["Peer"]}).raise_for_status()
    elif change == "revise":
        dashboard.put(
            base,
            headers={"If-Match": dashboard.get(base).headers["etag"]},
            json={"content": {"kind": "constraint", "text": "Run the full suite"}},
        ).raise_for_status()
    else:
        state = dashboard.get(base + "/state").json()
        dashboard.post(
            "/v1/atomic-memory/lifecycle",
            json={
                "scope_id": params["scope"],
                "state": "forgotten",
                "target": {"artifact": state["artifact"], "state_version": state["state_version"]},
            },
        ).raise_for_status()
    response = update(dashboard, params, etag)
    assert response.status_code == (412 if change == "retag" else 409)
    assert dashboard.get(base + "/tags").json()["tags"] == (["Peer"] if change == "retag" else [])
    if change != "retag":
        assert "data-startup-form" not in read(dashboard, params)


def test_viewer_cannot_force_a_tag_update(dashboard, memory, monkeypatch):
    params, base = memory
    viewer = {"type": "user", "id": "startup-reader"}
    _grant(dashboard, viewer, {"type": "scope", "scope_id": params["scope"]}, "scope.viewer")
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**viewer))
    page = read(dashboard, params)
    assert "cannot edit" in page and "data-startup-form" not in page
    etag = dashboard.get(base + "/tags").headers["etag"]
    assert update(dashboard, params, etag).status_code == 403
    assert dashboard.get(base + "/tags").json()["tags"] == []


def test_failed_tag_read_and_unverified_commit_are_distinct(dashboard, memory, monkeypatch):
    params, base = memory
    etag = dashboard.get(base + "/tags").headers["etag"]
    send = DashboardAPI.send
    reads = 0

    async def fail_read(api, method, path, *args, **kwargs):
        nonlocal reads
        if method == "GET" and path == base + "/tags":
            reads += 1
            if reads in (1, 3):
                return httpx.Response(503)
        return await send(api, method, path, *args, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", fail_read)
    page = read(dashboard, params)
    assert "Selection status is unknown" in page
    assert "Not selected" not in page and "data-startup-form" not in page
    result = update(dashboard, params, etag)
    assert result.status_code == 503 and "could not be verified" in result.json()["message"]
    assert "Remove from startup" in read(dashboard, params)
