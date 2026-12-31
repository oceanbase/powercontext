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

"""Context preparation preview through the signed-in Dashboard and the real built-in prepare path."""

import hashlib
import json
import re
from html import unescape

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.builtin.runtime.application import ScopedContextApplication
from powercontext.builtin.runtime.models import PreparedContext
from powercontext.builtin.runtime.receipt import PreparedContextReceipt
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DashboardConfig, HttpConfig, McpConfig, ServerSettings
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_context_capture import records
from tests.test_dashboard_scope_selection import _grant

ORIGIN = {"Origin": "http://testserver"}
EN = CATALOGS["en"]
ALL_FAMILIES = ("memory", "experience", "profile", "topic-memory")
SECTIONS = {"memory": 2, "experience": 1, "profile": 1, "topic-memory": 1}


def run(client, scope, *, query="How do we release this project?", families=("memory",), max_bytes="4096", **extra):
    data = {"scope": scope, "query": query, "families": list(families), "max_bytes": max_bytes, **extra}
    return client.post("/dashboard/context-preview/run?lang=en", data=data, headers=ORIGIN)


def direct(client, scope, *, query="How do we release this project?", families=("memory",), max_bytes=4096):
    response = client.post(
        "/v1/context/prepare",
        json={
            "scope_id": scope,
            "query": query,
            "max_bytes": max_bytes,
            "include_receipt": True,
            "assembly": {
                "format": "markdown",
                "sections": [{"family": family, "limit": SECTIONS[family]} for family in families],
            },
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def remember(client, scope, text):
    response = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
    assert response.status_code == 200, response.text
    return response.json()["records"][0]["artifact"]


def raw_text(html):
    match = re.search(r'<script type="application/json" data-preview-raw-text>(.*?)</script>', html, re.DOTALL)
    return None if match is None else json.loads(match[1])


def state(html):
    match = re.search(r'data-preview-fragment data-preview-scope="[^"]*" data-preview-state="([a-z_]+)"', html)
    return None if match is None else match[1]


def forbid_prepare(monkeypatch):
    async def fail(*args, **kwargs):
        pytest.fail("the preview must not prepare context")

    monkeypatch.setattr(ScopedContextApplication, "prepare", fail)


def return_prepared(monkeypatch, prepared):
    async def prepare(self, request, /, **kwargs):
        return prepared

    monkeypatch.setattr(ScopedContextApplication, "prepare", prepare)


def token(client):
    return client.headers["Authorization"].removeprefix("Bearer ")


@pytest.mark.parametrize("language", ["en", "zh"])
def test_preview_page_opens_without_preparing(dashboard, monkeypatch, language):
    scope = create_scope(dashboard, "Preview opening")["scope_id"]
    forbid_prepare(monkeypatch)
    for params in ({}, {"query": "x", "max_bytes": "512"}):
        page = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": language, **params})
        assert page.status_code == 200, page.text
        text = unescape(page.text)
        assert "data-preview-form" in text
        assert re.findall(r'name="families" value="([a-z-]+)" checked', text) == list(ALL_FAMILIES)
        assert 'name="max_bytes" min="512" max="32768" step="1" value="4096"' in text
        assert "data-preview-submit disabled" in text
        assert CATALOGS[language]["context_preview_notice"] in text
        assert CATALOGS[language]["context_preview_memory"] in text
        assert re.search(r'href="/dashboard/context-preview\?[^"]*" class="nav-link active" aria-current="page"', text)
        assert token(dashboard) not in text
    assert not records(dashboard, scope)


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"query": ""}, "query"),
        ({"query": "  \n\t"}, "query"),
        ({"query": "x" * 8193}, "query"),
        ({"families": ()}, "families"),
        ({"families": ("atomic-memory",)}, "families"),
        ({"families": ("code",)}, "families"),
        ({"families": ("memory", "memory")}, "families"),
        ({"include_code": "true"}, "form"),
        ({"max_bytes": ""}, "max_bytes"),
        ({"max_bytes": "abc"}, "max_bytes"),
        ({"max_bytes": "1e3"}, "max_bytes"),
        ({"max_bytes": "1024.5"}, "max_bytes"),
        ({"max_bytes": "-512"}, "max_bytes"),
        ({"max_bytes": "512px"}, "max_bytes"),
        ({"max_bytes": "\uff15\uff11\uff12"}, "max_bytes"),
        ({"max_bytes": "511"}, "max_bytes"),
        ({"max_bytes": "32769"}, "max_bytes"),
    ],
)
def test_preview_run_validates_before_preparing(dashboard, monkeypatch, fields, field):
    scope = create_scope(dashboard, "Preview validation")["scope_id"]
    forbid_prepare(monkeypatch)
    response = run(dashboard, scope, **fields)
    assert response.status_code == 422
    assert state(response.text) == "validation_error"
    assert f'data-preview-field-error="{field}"' in response.text


def test_preview_run_rejects_repeated_fields(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview repeated")["scope_id"]
    forbid_prepare(monkeypatch)
    response = run(dashboard, [scope, scope])
    assert response.status_code == 422
    assert 'data-preview-field-error="form"' in response.text


def test_preview_run_rejects_cross_origin_and_oversized_bodies(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview origin")["scope_id"]
    data = {"scope": scope, "query": "release", "families": ["memory"], "max_bytes": "4096"}
    with monkeypatch.context() as patch:
        forbid_prepare(patch)
        missing = dashboard.post("/dashboard/context-preview/run", data=data)
        foreign = dashboard.post("/dashboard/context-preview/run", data=data, headers={"Origin": "http://evil.example"})
        oversized = run(dashboard, scope, query="x" * (130 * 1024))
    assert missing.status_code == foreign.status_code == 403
    assert state(missing.text) == state(foreign.text) == "denied"
    assert oversized.status_code == 413 and state(oversized.text) == "rejected"
    accepted = run(dashboard, scope, query="上" * 8192, max_bytes="32768")
    assert accepted.status_code == 200, accepted.text
    assert 'data-preview-budget="32768"' in accepted.text


def test_preview_run_prepares_once_with_mapped_sections(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview mapping")["scope_id"]
    remember(dashboard, scope, "Release steps: tag the version and publish the wheel.")
    original = ScopedContextApplication.prepare
    calls = []

    async def spy(self, request, /, **kwargs):
        calls.append(request)
        return await original(self, request, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ScopedContextApplication, "prepare", spy)
        response = run(dashboard, scope, families=tuple(reversed(ALL_FAMILIES)))
    assert response.status_code == 200, response.text
    assert len(calls) == 1
    assert calls[0].include_receipt is True and calls[0].max_bytes == 4096
    assert [(section.family, section.limit) for section in calls[0].assembly.sections] == list(SECTIONS.items())
    assert len(records(dashboard, scope)) == 1
    expected = direct(dashboard, scope, families=ALL_FAMILIES)
    content = raw_text(response.text)
    assert state(response.text) == "ready"
    assert content == expected["content"]
    assert f'data-preview-bytes="{len(content.encode())}" data-preview-budget="4096"' in response.text
    memory_only = run(dashboard, scope)
    assert raw_text(memory_only.text) == direct(dashboard, scope)["content"]


@pytest.mark.parametrize(("cap", "families"), [(1, ("memory",)), (4, ALL_FAMILIES)])
def test_preview_with_one_http_slot_and_one_entry_per_family(tmp_path, cap, families):
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'preview.db'}"),
        dashboard=DashboardConfig(enabled=True),
        mcp=McpConfig(enabled=False),
        http=HttpConfig(max_concurrent_requests=1),
        runtime=RuntimeConfig(context_assembly_max_entries=cap),
    )
    with TestClient(create_server_app(settings=settings)) as client:
        scope = create_scope(client, "Preview limits")["scope_id"]
        remember(client, scope, "Release steps: tag the version, then publish.")
        options = client.get("/dashboard/scope-options", params={"current": scope})
        assert options.json()["current"]["scope_id"] == scope
        response = run(client, scope, families=families)
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        assert state(response.text) == "ready"
        assert len(records(client, scope)) == 1


def test_preview_compares_4096_and_512_budgets_with_two_memories(dashboard):
    scope = create_scope(dashboard, "Preview budgets")["scope_id"]
    short = remember(dashboard, scope, "Release steps: tag the version, then publish.")
    long = remember(
        dashboard, scope, "Release rollback convention: " + "revert the tag and redeploy the last wheel. " * 34
    )
    artifacts = {short["artifact_id"], long["artifact_id"]}
    selected_counts = {}
    for budget in (4096, 1024, 512):
        response = run(dashboard, scope, max_bytes=str(budget))
        assert response.status_code == 200, response.text
        expected = direct(dashboard, scope, max_bytes=budget)
        assert state(response.text) == expected["status"]
        assert raw_text(response.text) == expected["content"]
        selected = expected["receipt"]["selected"]
        selected_counts[budget] = response.text.count("data-preview-reference")
        assert re.findall(r'data-preview-truncated="(true|false)"', response.text) == [
            str(item["truncated"]).lower() for item in selected
        ]
        for group in expected["receipt"]["omitted"]:
            row = response.text.split(f'data-omission-reason="{group["reason"]}"', 1)[1].split("</tr>", 1)[0]
            assert f"<td>{group['count']}</td>" in row
        if budget == 4096:
            for artifact in artifacts:
                assert re.search(rf'href="/dashboard/notes\?[^"]*artifact={artifact}&amp;revision=1', response.text)
        elif expected["status"] == "empty" and {"no_fitting_truncation", "below_min_bytes"} & {
            group["reason"] for group in expected["receipt"]["omitted"]
        }:
            assert EN["context_preview_empty_budget"] in unescape(response.text)
    assert selected_counts[4096] == 2
    assert selected_counts[512] < selected_counts[4096]


def test_preview_without_receipt_keeps_text_and_exact_copy_source(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview without receipt")["scope_id"]
    content = '\n<script>&"上下文" \r\n…  '
    return_prepared(monkeypatch, PreparedContext(status="ready", content=content, content_bytes=len(content.encode())))
    response = run(dashboard, scope)
    assert response.status_code == 200, response.text
    assert "&lt;script&gt;&amp;" in response.text and "<script>&" not in response.text
    assert raw_text(response.text) == content
    assert 'data-preview-receipt-state="missing"' in response.text
    assert EN["context_missing"] in response.text
    for absent in ("data-preview-selected", "data-preview-omitted", EN["context_no_omissions"]):
        assert absent not in response.text


@pytest.mark.parametrize("tamper", ["content_digest", "requested_max_bytes"])
def test_preview_rejects_mismatched_receipt(dashboard, monkeypatch, tamper):
    scope = create_scope(dashboard, "Preview invalid receipt")["scope_id"]
    remember(dashboard, scope, "Release steps: tag the version, then publish.")
    real = direct(dashboard, scope)
    receipt = dict(real["receipt"])
    if tamper == "content_digest":
        receipt["content_digest"] = "sha256:" + hashlib.sha256(b"other").hexdigest()
    else:
        receipt["requested_max_bytes"] = 8192
    prepared = PreparedContext(
        status="ready",
        content=real["content"],
        content_bytes=real["content_bytes"],
        receipt=PreparedContextReceipt.model_validate_json(json.dumps(receipt)),
    )
    return_prepared(monkeypatch, prepared)
    response = run(dashboard, scope)
    assert response.status_code == 200, response.text
    assert 'data-preview-receipt-state="invalid"' in response.text
    assert EN["context_invalid"] in response.text
    assert raw_text(response.text) == real["content"]
    assert "data-preview-selected" not in response.text


def _reference_scopes(client):
    shared = create_scope(client, "Preview shared")["scope_id"]
    created = client.post(
        "/v1/scopes",
        json={
            "title": "Preview caller",
            "summary": "Reference scope",
            "idempotency_key": "preview-caller",
            "context_references": [shared],
        },
    )
    assert created.status_code == 201, created.text
    remember(client, shared, "Release steps live in the shared private runbook.")
    return created.json()["scope_id"], shared


def test_preview_lists_referenced_scope_items_with_their_scope(dashboard):
    scope, shared = _reference_scopes(dashboard)
    response = run(dashboard, scope)
    assert response.status_code == 200, response.text
    assert f"<code>{shared}</code>" in response.text
    assert "data-preview-other-scope" in response.text
    assert re.search(rf'data-preview-reference><a href="/dashboard/notes\?scope={shared}&amp;', response.text)


def test_preview_denied_access_is_not_empty(dashboard, monkeypatch):
    scope, _shared = _reference_scopes(dashboard)
    reader = {"type": "user", "id": "preview-reader"}
    _grant(dashboard, reader, {"type": "scope", "scope_id": scope}, "scope.viewer")
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.app.state.authentication_provider, "_principal", PrincipalRef(**reader))
        response = run(dashboard, scope)
    assert response.status_code == 403, response.text
    assert state(response.text) == "denied"
    text = unescape(response.text)
    assert EN["context_preview_denied"] in text
    for absent in (EN["context_preview_empty_unknown"], "No matching records", "private runbook"):
        assert absent not in text
    assert not records(dashboard, scope)


def test_preview_service_failure_and_missing_scope_are_distinct(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview failure")["scope_id"]

    detail = "provider secret detail"

    async def broken(*args, **kwargs):
        raise RuntimeError(detail)

    with monkeypatch.context() as patch:
        patch.setattr(ScopedContextApplication, "prepare", broken)
        failed = run(dashboard, scope)
    assert failed.status_code == 500
    assert state(failed.text) == "service_error"
    assert detail not in failed.text
    assert EN["context_preview_empty_unknown"] not in failed.text
    missing = run(dashboard, "scp_preview_missing")
    assert missing.status_code == 404 and state(missing.text) == "not_found"
    dashboard.headers.pop("Authorization")
    dashboard.cookies.clear()
    signed_out = run(dashboard, scope)
    assert signed_out.status_code == 401
    assert 'name="token"' in signed_out.text and "data-preview-fragment" not in signed_out.text


@pytest.mark.parametrize(
    ("reason", "cause"),
    [
        ("no_fitting_truncation", "budget"),
        ("below_min_bytes", "budget"),
        ("rerank_not_selected", "filtered"),
        ("family_limit", "filtered"),
        (None, "unknown"),
    ],
)
def test_empty_preview_explains_only_reported_omissions(dashboard, monkeypatch, reason, cause):
    scope = create_scope(dashboard, "Preview omissions")["scope_id"]
    receipt = None
    if reason is not None:
        raw = direct(dashboard, scope)["receipt"]
        raw["omitted"] = [{"family": "atomic-memory", "reason": reason, "count": 2}]
        receipt = PreparedContextReceipt.model_validate_json(json.dumps(raw))
    return_prepared(monkeypatch, PreparedContext(status="empty", content=None, content_bytes=0, receipt=receipt))
    response = run(dashboard, scope)
    assert state(response.text) == "empty"
    assert EN[f"context_preview_empty_{cause}"] in unescape(response.text)
    if reason:
        assert EN[f"context_omit_{reason}"] in unescape(response.text)
        assert "<td>2</td>" in response.text
    else:
        assert "data-preview-omitted" not in response.text


@pytest.mark.parametrize("families", [("memory",), ("profile",)])
def test_preview_does_not_infer_zero_hits_from_not_retrieved(dashboard, families):
    scope = create_scope(dashboard, "Preview empty")["scope_id"]
    response = run(dashboard, scope, families=families)
    assert response.status_code == 200, response.text
    assert state(response.text) == "empty"
    assert 'data-omission-reason="not_retrieved"' in response.text
    assert EN["context_preview_family_count"].format(count=1) in response.text
    assert EN["context_preview_empty_unknown"] in response.text
    assert "No matching records" not in response.text


def test_preview_flow_uses_the_signed_in_session_only(dashboard):
    scope = create_scope(dashboard, "Preview session")["scope_id"]
    remember(dashboard, scope, "Release steps: tag the version, then publish.")
    secret = token(dashboard)
    dashboard.headers.pop("Authorization")
    target = f"/dashboard/context-preview?scope={scope}"
    login = dashboard.get(target)
    assert login.status_code == 401
    next_field = re.search(r'name="next" value="([^"]+)"', login.text)
    assert next_field is not None and unescape(next_field[1]) == target
    resumed = dashboard.post("/dashboard/session", data={"token": secret, "next": target}, headers=ORIGIN)
    assert resumed.status_code == 200
    assert resumed.url.path == "/dashboard/context-preview"
    response = run(dashboard, scope)
    assert response.status_code == 200 and state(response.text) == "ready"
    assert dashboard.post("/v1/context/prepare", json={"scope_id": scope, "query": "release"}).status_code == 401
    script = dashboard.get("/dashboard/static/context-preview.js")
    assert script.status_code == 200
    assert "Authorization" not in script.text
    for body in (login.text, resumed.text, response.text, script.text):
        assert secret not in body
