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

"""Explicit preview requests must preserve the prepared payload and its optional evidence."""

import pytest

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def _submit(client, scope, **overrides):
    return client.post(
        "/dashboard/context-preview",
        data={"scope": scope, "question": "release", "family": ["memory"], "budget": "4096", **overrides},
        headers={"Origin": str(client.base_url).rstrip("/")},
    )


def test_session_preview_uses_one_preparation_per_budget(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Release")["scope_id"]
    for text in ("Release steps: read 发布说明.", "Release rollback: " + "restore the previous build. " * 52):
        dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text}).raise_for_status()
    read = DashboardAPI.read
    calls = []

    async def observe(api, path, payload=None):
        result = await read(api, path, payload)
        if path == "/v1/context/prepare":
            calls.append((payload, result))
        return result

    monkeypatch.setattr(DashboardAPI, "read", observe)
    authorization = dashboard.headers.pop("Authorization")
    try:
        session = dashboard.post(
            "/dashboard/session",
            data={"token": authorization.removeprefix("Bearer ")},
            headers={"Origin": str(dashboard.base_url).rstrip("/")},
            follow_redirects=False,
        )
        assert session.status_code == 303
        for lang in ("en", "zh"):
            page = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": lang})
            assert page.status_code == 200 and "data-context-preview" in page.text
            assert 'action="/dashboard/context-preview" method="get"' in page.text
            assert authorization[7:] not in page.text
        assert not calls
        for index, budget in enumerate([4096, 512], start=1):
            response = _submit(dashboard, scope, budget=str(budget))
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            assert len(calls) == index
            sent, server = calls[-1]
            assert sent["include_receipt"] and sent["scope_id"] == scope
            assert sent["assembly"]["sections"] == [{"family": "memory", "limit": 2}]
            result = response.json()
            assert result["content"] == (server["content"] or "")
            assert result["budget"] == budget and result["bytes"] == len(result["content"].encode()) <= budget
            assert result["receipt"] == {key: server["receipt"][key] for key in ("selected", "omitted")}
        assert len(calls[0][1]["receipt"]["selected"]) == 2
        assert calls[0][1]["content"] != calls[1][1]["content"]
    finally:
        dashboard.headers["Authorization"] = authorization


@pytest.mark.parametrize(
    "fields",
    [
        {"question": "  \n "},
        {"question": "a" * 8193},
        {"family": []},
        {"family": ["atomic-memory"]},
        {"family": ["memory", "memory"]},
        {"budget": "511"},
        {"budget": "32769"},
        {"budget": "1024.5"},
    ],
)
def test_no_prepare_on_invalid_input_or_origin(dashboard, monkeypatch, fields):
    scope = create_scope(dashboard, "Validation")["scope_id"]

    async def unexpected(*args, **kwargs):
        pytest.fail("invalid preview called a service")

    monkeypatch.setattr(DashboardAPI, "read", unexpected)
    assert _submit(dashboard, scope, **fields).status_code == 422
    assert dashboard.post("/dashboard/context-preview", headers={"Origin": "https://other.test"}).status_code == 403


def test_family_order_and_exact_text_without_receipt(dashboard, monkeypatch):
    scope = create_scope(dashboard, "All sources")["scope_id"]
    content = "\n# Release <script> & 回滚\n  keep whitespace  \n"
    requests = []

    async def prepare(api, path, payload):
        assert path == "/v1/context/prepare"
        requests.append(payload)
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": content,
            "content_bytes": len(content.encode()),
            "receipt": None,
        }

    monkeypatch.setattr(DashboardAPI, "read", prepare)
    result = _submit(dashboard, scope, family=["topic-memory", "experience", "profile", "memory"], budget="32768")
    assert len(requests) == 1
    assert [s["family"] for s in requests[0]["assembly"]["sections"]] == [
        "memory",
        "experience",
        "profile",
        "topic-memory",
    ]
    assert result.json() == {"content": content, "bytes": len(content.encode()), "budget": 32768, "receipt": None}


@pytest.mark.parametrize(("upstream", "status"), [(401, 403), (403, 403), (503, 503)])
def test_denial_and_failure_do_not_look_like_empty_content(dashboard, monkeypatch, upstream, status):
    scope = create_scope(dashboard, "Unavailable")["scope_id"]

    async def prepare(api, path, payload):
        raise ReadError(upstream, "unavailable")

    monkeypatch.setattr(DashboardAPI, "read", prepare)
    response = _submit(dashboard, scope)
    assert response.status_code == status and not response.content


def test_respects_server_context_assembly_max_entries(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Capped")["scope_id"]
    runtime = getattr(dashboard.app.state.application, "_runtime", dashboard.app.state.application)
    monkeypatch.setattr(runtime, "context_assembly_max_entries", 1, raising=False)
    requests = []

    async def prepare(api, path, payload):
        requests.append(payload)
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": "one",
            "content_bytes": 3,
            "receipt": None,
        }

    monkeypatch.setattr(DashboardAPI, "read", prepare)
    # Default two-source submission exceeds max_entries=1 and returns an actionable 422 before recall.
    over_limit = _submit(dashboard, scope, family=["memory", "experience"], budget="4096")
    assert over_limit.status_code == 422
    assert over_limit.json() == {"error": "context-assembly-entry-limit", "max_entries": 1}
    assert requests == []
    # Retrying with one source succeeds and caps memory limit to 1.
    response = _submit(dashboard, scope, family=["memory"], budget="4096")
    assert response.status_code == 200
    assert requests[0]["assembly"]["sections"] == [{"family": "memory", "limit": 1}]
    # Page exposes localized entry-limit copy and client omits multiplier for not_retrieved.
    page = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
    assert "data-entry-limit=" in page.text and "at most {limit} entries" in page.text
