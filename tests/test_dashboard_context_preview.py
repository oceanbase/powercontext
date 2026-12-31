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

"""Check the signed-in preview at the public prepare boundary."""

import json
from contextlib import closing

import httpx
import pytest

from powercontext.server.dashboard.api import DashboardAPI
from tests.test_dashboard import _DashboardHarness, capture_source, create_experience, create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _bindings, _revoke

ORIGIN = {"Origin": "http://testserver"}
PREVIEW = "/dashboard/context-preview?lang=en"
QUESTION = "How do we release this project?"


def _inputs(scope):
    return {"scope_id": scope, "query": QUESTION, "families": ["memory"], "max_bytes": 4096}


@pytest.fixture
def limited_dashboard(request, monkeypatch):
    """Start a fresh Server so the entry policy applies without changing the shared Dashboard."""
    monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES", str(request.param))
    with closing(_DashboardHarness()) as server:
        yield server.client


@pytest.fixture
def preparations(monkeypatch):
    """Observe public POSTs, leaving authentication, retrieval and receipt construction intact."""
    calls = []
    send = httpx.AsyncClient.send

    async def observe(self, request, **kwargs):
        response = await send(self, request, **kwargs)
        if request.url.path == "/v1/context/prepare":
            assert request.method == "POST"
            calls.append((json.loads(request.content), response.json()))
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", observe)
    return calls


@pytest.mark.parametrize("limited_dashboard", [1], indirect=True)
def test_one_entry_server_rejects_extra_types_before_preparation(limited_dashboard, preparations):
    client = limited_dashboard
    scope = create_scope(client, "Limited release policy")["scope_id"]
    for text in ("Project release steps.", "Project release rollback."):
        client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text}).raise_for_status()
    payload = _inputs(scope)
    page = client.get("/dashboard/context-preview", params={"scope": scope, "lang": "zh"})
    assert page.status_code == 200
    assert "只能选择一类内容。" in page.text and "每类最多一条。" in page.text
    invalid = client.post(PREVIEW, headers=ORIGIN, json=payload | {"families": ["memory", "profile"]})
    assert invalid.status_code == 422
    assert not preparations

    for count, budget in enumerate((4096, 32768), start=1):
        result = client.post(PREVIEW, headers=ORIGIN, json=payload | {"max_bytes": budget})
        assert result.status_code == 200 and len(preparations) == count
        request, prepared = preparations[-1]
        assert request["max_bytes"] == budget
        assert request["assembly"]["sections"] == [{"family": "memory", "limit": 1}]
        assert prepared["status"] == "ready" and len(prepared["receipt"]["selected"]) == 1


@pytest.mark.parametrize("limited_dashboard", [4], indirect=True)
def test_preview_keeps_two_per_type_only_when_the_selection_fits(limited_dashboard, preparations):
    client = limited_dashboard
    scope = create_scope(client, "Release policy")["scope_id"]
    families = ["memory", "experience", "profile", "topic-memory"]
    for count, (selected, limit) in enumerate(((families, 1), (["experience", "topic-memory"], 2)), start=1):
        result = client.post(PREVIEW, headers=ORIGIN, json=_inputs(scope) | {"families": selected})
        assert result.status_code == 200 and len(preparations) == count
        request, _ = preparations[-1]
        assert request["include_receipt"] is True
        assert request["assembly"]["sections"] == [{"family": family, "limit": limit} for family in selected]


def test_preview_uses_one_dashboard_login_and_rechecks_scope_access(dashboard, preparations):
    scope = create_scope(dashboard, "Private release policy")["scope_id"]
    default = dashboard.get("/v1/scopes/default").json()["scope_id"]
    auth = dashboard.headers.pop("Authorization")
    token = auth.removeprefix("Bearer ")
    target = f"{PREVIEW}&scope={scope}"
    assert dashboard.get(target).status_code == 401
    assert dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope)).status_code == 401
    resumed = dashboard.post("/dashboard/session", headers=ORIGIN, data={"token": token, "next": target})
    assert resumed.status_code == 200 and resumed.url.path == "/dashboard/context-preview"
    assert "Private release policy" in resumed.text and token not in resumed.text
    assert dashboard.post("/v1/context/prepare", json={"scope_id": scope, "query": QUESTION}).status_code == 401
    assert not preparations

    for headers in ({}, {"Origin": "https://other.example"}):
        assert dashboard.post(PREVIEW, headers=headers, json=_inputs(scope)).status_code == 403
    for invalid in (
        {"query": " \n\t"},
        {"families": []},
        {"families": ["atomic-memory"]},
        {"families": ["profile", "profile"]},
        {"max_bytes": 511},
        {"max_bytes": 32769},
        {"max_bytes": 512.5},
        {"include_code": True},
    ):
        assert dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope) | invalid).status_code == 422
    assert not preparations

    families = ["memory", "experience", "profile", "topic-memory"]
    result = dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope) | {"families": families, "max_bytes": 32768})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert "No matches" in result.text and token not in result.text
    assert len(preparations) == 1
    assert preparations[0][0] == {
        "scope_id": scope,
        "query": QUESTION,
        "max_bytes": 32768,
        "include_receipt": True,
        "assembly": {"sections": [{"family": family, "limit": 2} for family in families]},
    }

    dashboard.headers["Authorization"] = auth
    assert dashboard.get("/v1/scopes/default").json()["scope_id"] == default
    for binding in _bindings(dashboard, {"type": "scope", "scope_id": scope}):
        if binding["resource"]["type"] == "scope":
            _revoke(dashboard, binding)
    dashboard.headers.pop("Authorization")
    denied = dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope))
    assert denied.status_code == 403
    assert "Private release policy" not in denied.text and "No matches" not in denied.text


def test_release_preview_shows_the_actual_budget_outcome_and_exact_revisions(dashboard, preparations):
    scope = create_scope(dashboard, "Release engineering")["scope_id"]
    memories = (
        "To release this project, run make test on the release branch. Tag the commit, sign the build and deploy to staging.",
        "Project release rollback conventions. Keep the last green build and its migration manifest. "
        "If the error rate exceeds 1% for five minutes, freeze the rollout and restore that build. "
        "Run a smoke test, verify queue depth and compare the schema version against the manifest. "
        "Record the rollback in the release log and notify the on-call engineer. 回滚后核对版本。",
    )
    for text in memories:
        saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert saved.status_code == 200
    assert dashboard.get(PREVIEW, params={"scope": scope}).status_code == 200
    assert not preparations

    for count, budget in enumerate((4096, 512, 1024), start=1):
        result = dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope) | {"max_bytes": budget})
        assert result.status_code == 200 and len(preparations) == count
        request, prepared = preparations[-1]
        assert request["query"] == QUESTION and request["max_bytes"] == budget
        content = prepared["content"] or ""
        used = len(content.encode("utf-8"))
        assert used <= budget
        assert f"{used:,} / {budget:,} UTF-8 bytes" in result.text
        if budget == 4096:
            assert all(text in content for text in memories)
        elif budget == 512:
            assert prepared["status"] == "empty"
            assert "could not fit the byte budget" in result.text and "No matches" not in result.text
        else:
            assert any(item["truncated"] for item in prepared["receipt"]["selected"])
        for item in prepared["receipt"]["selected"]:
            address = item["artifact_address"]
            ref = address["artifact"]
            assert f"{address['scope_id']} / {ref['family']} / {ref['artifact_id']}" in result.text
            assert f"Revision {ref['revision']}" in result.text
            assert ("Truncated" if item["truncated"] else "Complete") in result.text
        for omission in prepared["receipt"]["omitted"]:
            assert omission["reason"] in result.text and f"Count {omission['count']}" in result.text


def test_preview_preserves_source_scope_and_revision_across_families(dashboard):
    shared = create_scope(dashboard, "Shared profile")["scope_id"]
    scope = (
        dashboard
        .post(
            "/v1/scopes",
            json={
                "title": "Release engineering",
                "summary": "Release policies",
                "context_references": [shared],
                "idempotency_key": "release",
            },
        )
        .raise_for_status()
        .json()["scope_id"]
    )
    source = capture_source(dashboard, scope, "Project release review")
    experience = create_experience(dashboard, scope, source, "Project release", "Verify the release tag.")
    topic = (
        dashboard
        .post(
            f"/v1/scopes/{scope}/artifacts",
            json={
                "family": "topic-memory",
                "content": {"title": "Project release", "summary": "Deployment", "detail": "Verify rollback."},
            },
        )
        .raise_for_status()
        .json()["artifact_id"]
    )
    profile = f"/v1/scopes/{shared}/artifacts/profile/profile"
    dashboard.post(
        f"/v1/scopes/{shared}/artifacts", json={"family": "profile", "content": {"content": "Initial preference."}}
    ).raise_for_status()
    dashboard.put(
        profile,
        headers={"If-Match": dashboard.get(profile).headers["etag"]},
        json={"content": {"content": "Use release checklists."}},
    ).raise_for_status()

    response = dashboard.post(
        PREVIEW, headers=ORIGIN, json=_inputs(scope) | {"families": ["experience", "profile", "topic-memory"]}
    )
    assert response.status_code == 200
    assert f"{scope} / experience / {experience}" in response.text
    assert f"{shared} / profile / profile" in response.text and "Revision 2" in response.text
    assert f"{scope} / topic-memory / {topic}" in response.text
    assert "Initial preference." not in response.text

    for binding in _bindings(dashboard, {"type": "scope", "scope_id": shared}):
        if binding["resource"]["type"] == "scope":
            _revoke(dashboard, binding)
    assert dashboard.get(PREVIEW, params={"scope": scope}).status_code == 200
    denied = dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope) | {"families": ["profile"]})
    assert denied.status_code == 403 and "Use release checklists." not in denied.text


@pytest.mark.parametrize("reason", [None, "blank", "below_min_bytes", "not_retrieved"])
def test_empty_preview_only_attributes_a_cause_when_supported(dashboard, monkeypatch, reason):
    scope = create_scope(dashboard, "Uncertain results")["scope_id"]
    result = {"status": "empty", "content": None, "content_bytes": 0}
    if reason:
        result["receipt"] = {
            "selected": [],
            "omitted": [{"family": "atomic-memory", "reason": reason, "count": 3}],
            "retrieval": {"searches": [{"family": "atomic-memory", "outcome": "not_run"}]},
        }

    async def no_context(self, path, payload):
        return result

    monkeypatch.setattr(DashboardAPI, "read", no_context)
    preview = dashboard.post(PREVIEW, headers=ORIGIN, json=_inputs(scope))
    assert preview.status_code == 200
    assert "No context was returned." in preview.text and "No matches" not in preview.text
    assert ("could not fit" in preview.text) == (reason == "below_min_bytes")
    if reason:
        assert reason in preview.text and "Count 3" in preview.text
    else:
        assert "No receipt was returned" in preview.text and "Reported omissions" not in preview.text
