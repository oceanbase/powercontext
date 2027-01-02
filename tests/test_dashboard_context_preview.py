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


"""验证上下文预览的请求约束和证据边界。"""

import pytest

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

URL = "/dashboard/context-preview"
ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def params(dashboard):
    scope = create_scope(dashboard, "Release engineering")["scope_id"]
    return {"scope_id": scope, "families": ["memory"], "query": "How do we release this project?", "max_bytes": 4096}


def test_preview_one_call_per_submit(dashboard, params, monkeypatch):
    calls = []
    send = DashboardAPI.send

    async def record(api, method, path, *args):
        if path == "/v1/context/prepare":
            calls.append((method, *args))
        return await send(api, method, path, *args)

    monkeypatch.setattr(DashboardAPI, "send", record)
    for lang in ["en", "zh"]:
        page = dashboard.get(URL, params={"scope": params["scope_id"], "lang": lang})
        assert page.status_code == 200 and "data-preview-form" in page.text
    assert dashboard.post(URL, headers={"Origin": "https://other.example"}, json=params).status_code == 403
    for invalid in [
        {"families": []},
        {"families": ["atomic-memory"]},
        {"families": ["profile", "profile"]},
        {"query": " \t"},
        {"max_bytes": 511},
        {"max_bytes": 32769},
        {"max_bytes": 512.1},
        {"include_receipt": False},
    ]:
        response = dashboard.post(URL, headers=ORIGIN, json={**params, **invalid})
        assert response.status_code == 422 and params["query"] not in response.text
    assert not calls
    response = dashboard.post(
        URL,
        headers=ORIGIN,
        json={**params, "families": ["topic-memory", "profile", "experience", "memory"], "max_bytes": 32768},
    )
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert calls == [
        (
            "POST",
            {
                "query": params["query"],
                "scope_id": params["scope_id"],
                "include_receipt": True,
                "max_bytes": 32768,
                "assembly": {
                    "sections": [
                        {"family": "memory", "limit": 2},
                        {"family": "experience", "limit": 1},
                        {"family": "profile", "limit": 1},
                        {"family": "topic-memory", "limit": 1},
                    ]
                },
            },
        )
    ]


def test_preview_requires_existing_scope_access(dashboard, params, monkeypatch):
    viewer = PrincipalRef(type="user", id="unrelated-viewer")
    monkeypatch.setattr(dashboard.app.state.authentication_provider, "_principal", viewer)
    result = dashboard.post(URL, headers=ORIGIN, json=params)
    assert result.status_code == 403 and not result.content


@pytest.mark.parametrize(("outcome", "no_matches"), [("completed", True), ("not_run", False), ("failed", False)])
def test_no_matches_requires_search_evidence(dashboard, params, monkeypatch, outcome, no_matches):
    async def read(_api, _url, _payload):
        return {
            "status": "empty",
            "content": None,
            "receipt": {
                "query_digest": "secret",
                "selected": [],
                "omitted": [{"family": "atomic-memory", "reason": "not_retrieved", "count": 1}],
                "retrieval": {"searches": [{"family": "atomic-memory", "outcome": outcome}]},
            },
        }

    monkeypatch.setattr(DashboardAPI, "read", read)
    result = dashboard.post(URL, headers=ORIGIN, json=params)
    assert result.json()["receipt"]["no_matches"] is no_matches
    assert "secret" not in result.text
    partial = dashboard.post(URL, headers=ORIGIN, json={**params, "families": ["memory", "profile"]})
    assert partial.json()["receipt"]["no_matches"] is False


def test_without_receipt_preserves_text(dashboard, params, monkeypatch):
    text = " \t发布说明 🌐 <script>\r\n\n "

    async def read(_api, _url, _payload):
        return {"status": "ready", "content": text}

    monkeypatch.setattr(DashboardAPI, "read", read)
    assert dashboard.post(URL, headers=ORIGIN, json=params).json() == {"content": text, "receipt": None}


@pytest.mark.parametrize(
    ("cap", "families"),
    [
        (1, ["memory"]),
        (4, ["memory", "experience", "profile", "topic-memory"]),
        (2, ["experience", "profile"]),
        (1, ["memory", "profile"]),
    ],
)
def test_preview_reserves_one_entry_per_family(dashboard, params, monkeypatch, cap, families):
    monkeypatch.setattr(dashboard.app.state.application, "context_assembly_max_entries", cap)
    calls = []
    send = DashboardAPI.send

    async def record(api, method, path, *args):
        if path == "/v1/context/prepare":
            calls.append(args[0]["assembly"]["sections"])
        return await send(api, method, path, *args)

    monkeypatch.setattr(DashboardAPI, "send", record)
    response = dashboard.post(URL, headers=ORIGIN, json={**params, "families": families})
    if len(families) > cap:
        assert response.status_code == 422
        assert not calls
    else:
        assert response.status_code == 200
        assert calls == [[{"family": family, "limit": 1} for family in families]]
