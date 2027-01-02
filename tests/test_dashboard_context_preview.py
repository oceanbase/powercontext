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

"""Validate explicit preview preparation through the authenticated Dashboard boundary."""

import asyncio
import copy
import re
from html import unescape
from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.navigation import reading_return
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

URL = "/dashboard/context-preview/run"
SCHEMA = "powercontext.prepared-context.v1"


def post(client, fields=None, **kwargs):
    values = {
        "scope": "project:preview",
        "query": "How do we release this project?",
        "families": ["memory"],
        "max_bytes": "4096",
    }
    supplied = dict(fields or {})
    families = supplied.get("families", values["families"])
    if isinstance(families, list) and "memory" in families and "limit_memory" not in supplied:
        values["limit_memory"] = "2"
    values.update(supplied)
    values = {key: value for key, value in values.items() if value is not None}
    headers = {"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"}
    headers.update(kwargs.pop("headers", {}))
    return client.post(URL, content=urlencode(values, doseq=True), headers=headers, **kwargs)


def mock_prepare(monkeypatch, *, response=None, status=200, exception=None):
    original = DashboardAPI.send
    calls = []

    async def send(api, method, path, payload=None, headers=None):
        if path != "/v1/context/prepare":
            return await original(api, method, path, payload, headers)
        calls.append(copy.deepcopy(payload))
        if exception is not None:
            raise exception
        return httpx.Response(status, json=response)

    monkeypatch.setattr(DashboardAPI, "send", send)
    return calls


def test_explicit_real_prepare_preserves_text_and_receipt(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview release scope")["scope_id"]
    dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "fact", "text": "Project release: run make test before release."},
    ).raise_for_status()
    original = DashboardAPI.send
    calls = []
    returned = []

    async def capture(api, method, path, payload=None, headers=None):
        value = await original(api, method, path, payload, headers)
        if path == "/v1/context/prepare":
            calls.append(payload)
            returned.append(value.json())
        return value

    monkeypatch.setattr(DashboardAPI, "send", capture)
    response = post(dashboard, {"scope": scope})
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(calls) == 1
    assert result["status"] == "ready"
    assert result["content"] == returned[0]["content"]
    assert result["content_bytes"] == len(result["content"].encode("utf-8"))
    assert result["receipt_status"] == "available"
    ref = result["receipt"]["selected"][0]["artifact_address"]
    assert ref["scope_id"] == scope and ref["artifact"]["revision"] == 1
    assert len(result["selected_urls"]) == 1
    assert result["selected_urls"][0].startswith("/dashboard/notes?")
    assert f"artifact={ref['artifact']['artifact_id']}" in result["selected_urls"][0]
    assert "revision=1" in result["selected_urls"][0]
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_open_page_does_not_prepare(dashboard, monkeypatch, language):
    scope = create_scope(dashboard, "Preview opening")["scope_id"]
    calls = mock_prepare(monkeypatch)
    response = dashboard.get(f"/dashboard/context-preview?scope={scope}&lang={language}")
    assert response.status_code == 200, response.text
    assert "context-preview" in response.text
    assert calls == []
    for family, cap in {"memory": 8, "experience": 2, "profile": 8, "topic-memory": 8}.items():
        control = re.search(rf'<select[^>]*name="limit_{family}"[^>]*>(.*?)</select>', response.text, re.S)
        assert control is not None
        assert re.findall(r'<option value="(\d+)"', control[1]) == [str(value) for value in range(1, cap + 1)]


@pytest.mark.parametrize("period,language,theme", [("30d", "en", "dark"), ("today", "zh", "light")])
def test_source_link_keeps_page_preferences_and_historical_revision(dashboard, period, language, theme):
    scope = create_scope(dashboard, "Preview historical source")["scope_id"]
    old_text = "Project release originally required an archived review."
    saved = dashboard.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": old_text})
    saved.raise_for_status()
    # Another tab's language preference must not override this page's explicit language.
    dashboard.get(f"/dashboard/context-preview?scope={scope}&lang={'zh' if language == 'en' else 'en'}")
    response = post(dashboard, {"scope": scope}, params={"period": period, "lang": language, "theme": theme})
    assert response.status_code == 200, response.text
    result = response.json()
    ref = result["receipt"]["selected"][0]["artifact_address"]["artifact"]
    url = result["selected_urls"][0]
    params = parse_qs(urlsplit(url).query)
    assert params["period"] == [period]
    assert params["lang"] == [language]
    assert params["theme"] == [theme]
    artifact_url = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    current = dashboard.get(artifact_url)
    revised = dashboard.put(
        artifact_url,
        headers={"If-Match": current.headers["etag"]},
        json={"content": {"kind": "fact", "text": "Project release now uses a different procedure."}},
    )
    assert revised.status_code == 200, revised.text
    assert revised.json()["revision"] > ref["revision"]
    historical = dashboard.get(url)
    assert historical.status_code == 200, historical.text
    bodies = re.findall(r'<p class="note-text note-body">(.*?)</p>', historical.text, re.S)
    assert bodies
    assert {unescape(body) for body in bodies} == {old_text}


@pytest.mark.parametrize("query", ["lang=invalid", "period=all", "lang=en&lang=zh", "return_to=https://example.com"])
def test_invalid_link_preferences_do_not_prepare(dashboard, monkeypatch, query):
    calls = mock_prepare(monkeypatch)
    response = post(dashboard, params=query)
    assert response.status_code == 422
    assert calls == []


def test_unsupported_theme_is_ignored_for_links(dashboard):
    scope = create_scope(dashboard, "Preview unsupported theme")["scope_id"]
    saved = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "fact", "text": "Project release uses make test."},
    )
    saved.raise_for_status()
    response = post(dashboard, {"scope": scope}, params={"period": "30d", "lang": "en", "theme": "other"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["receipt_status"] == "available"
    url = result["selected_urls"][0]
    params = parse_qs(urlsplit(url).query)
    assert params["scope"] == [scope]
    assert params["period"] == ["30d"]
    assert params["lang"] == ["en"]
    assert "theme" not in params


def test_selection_order_and_question_are_preserved(dashboard, monkeypatch):
    calls = mock_prepare(
        monkeypatch, response={"schema": SCHEMA, "status": "empty", "content": None, "content_bytes": 0}
    )
    query = " \t发布🙂\r\nHow do we release?\n "
    response = post(
        dashboard,
        {
            "families": ["topic-memory", "profile", "memory", "experience"],
            "query": query,
            "limit_memory": "2",
            "limit_experience": "2",
            "limit_profile": "1",
            "limit_topic-memory": "3",
            "max_bytes": "512",
        },
    )
    assert response.status_code == 200, response.text
    assert calls == [
        {
            "scope_id": "project:preview",
            "query": query,
            "max_bytes": 512,
            "include_receipt": True,
            "assembly": {
                "sections": [
                    {"family": "memory", "limit": 2},
                    {"family": "experience", "limit": 2},
                    {"family": "profile", "limit": 1},
                    {"family": "topic-memory", "limit": 3},
                ]
            },
        }
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"query": " \t\n"},
        {"query": "🙂" * 8193},
        {"query": None},
        {"families": []},
        {"families": ["memory", "memory"]},
        {"families": ["atomic-memory"]},
        {"families": ["unknown"]},
        {"max_bytes": "511"},
        {"max_bytes": "32769"},
        {"max_bytes": "512.0"},
        {"max_bytes": "５１２"},  # noqa: RUF001 -- Reject non-ASCII digits.
        {"max_bytes": "true"},
        {"max_bytes": None},
        {"limit_memory": "0"},
        {"limit_memory": "9"},
        {"limit_memory": None},
        {"families": ["memory", "experience"]},
        {"families": ["experience"], "limit_memory": None, "limit_experience": "3"},
        {"families": ["profile"], "limit_memory": None, "limit_profile": "9"},
        {"families": ["topic-memory"], "limit_memory": None, "limit_topic-memory": "9"},
        {"families": ["profile"], "limit_memory": None, "limit_profile": "1", "limit_experience": "1"},
        {"limit_experience": "1"},
        {"memory_limit": "2"},
        {"scope": " "},
        {"scope": "x" * 257},
        {"include_code": "true"},
        {"assembly": "{}"},
        {"scope": ["one", "two"]},
        {"query": ["one", "two"]},
    ],
)
def test_invalid_submission_never_prepares(dashboard, monkeypatch, fields):
    calls = mock_prepare(monkeypatch)
    response = post(dashboard, fields)
    assert response.status_code == 422, response.text
    assert calls == []


def test_family_limits_accept_api_caps(dashboard, monkeypatch):
    calls = mock_prepare(
        monkeypatch, response={"schema": SCHEMA, "status": "empty", "content": None, "content_bytes": 0}
    )
    response = post(
        dashboard,
        {
            "families": ["memory", "experience", "profile", "topic-memory"],
            "limit_memory": "8",
            "limit_experience": "2",
            "limit_profile": "8",
            "limit_topic-memory": "8",
        },
    )
    assert response.status_code == 200, response.text
    assert calls[0]["assembly"]["sections"] == [
        {"family": "memory", "limit": 8},
        {"family": "experience", "limit": 2},
        {"family": "profile", "limit": 8},
        {"family": "topic-memory", "limit": 8},
    ]


def test_unicode_query_limit_for_profile_only(dashboard, monkeypatch):
    calls = mock_prepare(
        monkeypatch, response={"schema": SCHEMA, "status": "empty", "content": None, "content_bytes": 0}
    )
    response = post(
        dashboard,
        {"query": "🙂" * 8192, "families": ["profile"], "limit_memory": None, "limit_profile": "1"},
    )
    assert response.status_code == 200, response.text
    assert calls[0]["query"] == "🙂" * 8192
    assert calls[0]["assembly"]["sections"] == [{"family": "profile", "limit": 1}]


def test_cross_origin_and_oversized_body_do_not_prepare(dashboard, monkeypatch):
    calls = mock_prepare(monkeypatch)
    assert post(dashboard, headers={"Origin": "https://foreign.example"}).status_code == 403
    assert post(dashboard, {"query": "x" * (128 * 1024 + 1)}).status_code == 413
    assert calls == []


@pytest.mark.parametrize("missing", ["schema", "status", "content", "content_bytes"])
def test_response_requires_all_injection_fields(dashboard, monkeypatch, missing):
    raw = {"schema": SCHEMA, "status": "empty", "content": None, "content_bytes": 0}
    del raw[missing]
    mock_prepare(monkeypatch, response=raw)
    response = post(dashboard)
    assert response.status_code == 502
    assert response.json() == {"error": {"code": "invalid_response"}}


@pytest.mark.parametrize(
    "raw",
    [
        {"schema": "unknown", "status": "empty", "content": None, "content_bytes": 0},
        {"schema": SCHEMA, "status": "ready", "content": None, "content_bytes": 0},
        {"schema": SCHEMA, "status": "empty", "content": "x", "content_bytes": 1},
        {"schema": SCHEMA, "status": "unknown", "content": None, "content_bytes": 0},
        {"schema": SCHEMA, "status": "ready", "content": "中文", "content_bytes": 2},
        {"schema": SCHEMA, "status": "ready", "content": "x" * 4097, "content_bytes": 4097},
    ],
)
def test_invalid_response_is_not_empty(dashboard, monkeypatch, raw):
    mock_prepare(monkeypatch, response=raw)
    assert post(dashboard).status_code == 502


@pytest.mark.parametrize("receipt,expected", [(None, "missing"), ({"schema": "invalid"}, "invalid")])
def test_receipt_fallback_preserves_exact_unicode_body(dashboard, monkeypatch, receipt, expected):
    text = ' \t中文🙂\r\n<script>alert("x")</script>\n '
    mock_prepare(
        monkeypatch,
        response={
            "schema": SCHEMA,
            "status": "ready",
            "content": text,
            "content_bytes": len(text.encode()),
            "receipt": receipt,
        },
    )
    result = post(dashboard).json()
    assert result["content"] == text
    assert result["receipt"] is None and result["receipt_status"] == expected


def test_receipt_with_different_budget_is_unverified(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Preview receipt budget")["scope_id"]
    raw = dashboard.post(
        "/v1/context/prepare",
        json={
            "scope_id": scope,
            "query": "release",
            "max_bytes": 8000,
            "include_receipt": True,
        },
    ).json()
    assert "receipt" in raw
    mock_prepare(monkeypatch, response=raw)
    response = post(dashboard, {"scope": scope})
    assert response.status_code == 200, response.text
    assert response.json()["receipt_status"] == "invalid"


@pytest.mark.parametrize(
    "status,body,code",
    [
        (401, {}, "unauthorized"),
        (403, {}, "denied"),
        (404, {}, "not_found"),
        (503, {}, "service_unavailable"),
        (503, {"error": {"code": "server_overloaded"}}, "server_overloaded"),
        (
            422,
            {"error": {"code": "invalid_request", "details": {"reason": "context-assembly-entry-limit"}}},
            "entry_limit",
        ),
        (422, {"error": {"code": "other", "details": {"reason": "context-assembly-entry-limit"}}}, "invalid_request"),
        (422, {"error": {"code": "invalid_request", "details": {"reason": "other"}}}, "invalid_request"),
    ],
)
def test_errors_are_distinct_and_never_retried(dashboard, monkeypatch, status, body, code):
    calls = mock_prepare(monkeypatch, response=body, status=status)
    response = post(dashboard)
    assert response.status_code == status
    assert response.json() == {"error": {"code": code}}
    assert len(calls) == 1


def test_indeterminate_error_is_not_retried(dashboard, monkeypatch):
    calls = mock_prepare(monkeypatch, exception=ReadError(503, "service_unavailable"))
    assert post(dashboard).status_code == 503
    assert len(calls) == 1


def test_dashboard_cookie_alone_can_prepare(dashboard):
    scope = create_scope(dashboard, "Preview session scope")["scope_id"]
    authorization = dashboard.headers.pop("Authorization")
    try:
        login = dashboard.post(
            "/dashboard/session",
            data={"token": authorization.removeprefix("Bearer ")},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        response = post(dashboard, {"scope": scope})
        assert response.status_code == 200, response.text
    finally:
        dashboard.headers["Authorization"] = authorization
        dashboard.cookies.clear()


def test_login_return_never_carries_question_or_external_url():
    assert reading_return("/dashboard/context-preview?scope=example&lang=en") is not None
    assert reading_return("/dashboard/context-preview?scope=example&query=secret") is None
    assert reading_return("https://foreign.example/dashboard/context-preview?scope=example") is None


def test_low_entry_limit_rejects_without_retry_and_allows_explicit_reduction(tmp_path):
    from fastapi.testclient import TestClient

    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.builtin.runtime.config import RuntimeConfig
    from powercontext.server.factory import create_server_app
    from powercontext.server.settings import AccessControlConfig, DashboardConfig, McpConfig, ServerSettings

    app = create_server_app(
        settings=ServerSettings(
            workspace=tmp_path,
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'preview.db'}"),
            runtime=RuntimeConfig(context_assembly_max_entries=1, artifact_processing_families=()),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="disabled"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        scope = create_scope(client, "One preview entry")["scope_id"]
        page = client.get(f"/dashboard/context-preview?scope={scope}&lang=en")
        assert page.status_code == 200, page.text
        assert 'data-max-entries="1"' in page.text
        assert re.search(
            r'<select[^>]*id="preview-limit-memory"[^>]*>.*?<option value="1" selected>1</option>',
            page.text,
            re.S,
        )
        rejected = post(client, {"scope": scope, "limit_memory": "2"})
        assert rejected.status_code == 422, rejected.text
        assert rejected.json() == {"error": {"code": "entry_limit"}}
        allowed = post(client, {"scope": scope, "limit_memory": "1"})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["status"] == "empty"


def test_single_concurrent_request_limit_allows_dashboard_preview(tmp_path):
    from fastapi.testclient import TestClient
    from pydantic import SecretStr

    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.builtin.runtime.config import RuntimeConfig
    from powercontext.server.factory import create_server_app
    from powercontext.server.settings import (
        AccessControlConfig,
        BearerAuthConfig,
        DashboardConfig,
        HttpConfig,
        McpConfig,
        ServerSettings,
    )

    app = create_server_app(
        settings=ServerSettings(
            workspace=tmp_path,
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'single-slot.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            http=HttpConfig(max_concurrent_requests=1),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr("single-slot-test-token")),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        assert post(client).status_code == 401
        client.headers["Authorization"] = "Bearer single-slot-test-token"
        scope = create_scope(client, "Single slot preview")["scope_id"]
        client.headers.pop("Authorization")
        login = client.post(
            "/dashboard/session",
            data={"token": "single-slot-test-token"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        response = post(client, {"scope": scope})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "empty"
        # Revoke the signed-in subject's Scope read grant through the supported public API.
        bindings = client.post(
            "/v1/access/bindings/list",
            json={"management_resource": {"type": "scope", "scope_id": scope}},
            headers={"Authorization": "Bearer single-slot-test-token"},
        )
        assert bindings.status_code == 200, bindings.text
        for binding in bindings.json()["items"]:
            # Contributor, reviewer and delegator also grant Scope read access.
            if binding["role"] not in {"scope.viewer", "scope.contributor", "scope.reviewer", "scope.delegator"}:
                continue
            revoked = client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": binding["binding_id"],
                    "expected_version": binding["version"],
                    "idempotency_key": f"revoke-preview-{binding['role']}",
                },
                headers={"Authorization": "Bearer single-slot-test-token"},
            )
            assert revoked.status_code == 200, revoked.text
        denied = post(client, {"scope": scope})
        assert denied.status_code == 403, denied.text
        assert denied.json() == {"error": {"code": "denied"}}


def test_selected_urls_fallback_to_none_for_unknown_family():
    from powercontext.server.dashboard.context_preview import _selected_urls

    class _Artifact:
        def model_dump(self, mode="json"):
            return {"family": "custom-plugin", "artifact_id": "art_1", "revision": 1}

    class _Address:
        scope_id = "scp_1"
        artifact = _Artifact()

    class _Item:
        artifact_address = _Address()

    class _Receipt:
        selected = (_Item(),)

    ctx = {
        "scope": "scp_1",
        "language": "en",
        "link": lambda page, **params: f"/dashboard/{page}",
    }
    assert _selected_urls(_Receipt(), ctx) == [None]


def test_non_json_success_is_invalid_response(dashboard, monkeypatch):
    original = DashboardAPI.send

    async def send(api, method, path, payload=None, headers=None):
        if path == "/v1/context/prepare":
            return httpx.Response(200, text="<html>not a prepare result</html>")
        return await original(api, method, path, payload, headers)

    monkeypatch.setattr(DashboardAPI, "send", send)
    response = post(dashboard)
    assert response.status_code == 502
    assert response.json() == {"error": {"code": "invalid_response"}}


@pytest.mark.parametrize("raw", [[], None, "text"])
def test_non_object_json_success_is_invalid_response(dashboard, monkeypatch, raw):
    mock_prepare(monkeypatch, response=raw)
    response = post(dashboard)
    assert response.status_code == 502
    assert response.json() == {"error": {"code": "invalid_response"}}


def test_content_type_media_type_is_case_insensitive(dashboard, monkeypatch):
    calls = mock_prepare(
        monkeypatch, response={"schema": SCHEMA, "status": "empty", "content": None, "content_bytes": 0}
    )
    response = post(dashboard, headers={"Content-Type": "Application/X-WWW-Form-Urlencoded; charset=utf-8"})
    assert response.status_code == 200, response.text
    assert len(calls) == 1


def test_injected_runtime_without_exposed_entry_limit_keeps_authoritative_validation(tmp_path):
    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.builtin.runtime import BuiltinConfig
    from powercontext.builtin.runtime.composition import open_builtin_runtime
    from powercontext.builtin.runtime.config import RuntimeConfig
    from powercontext.server.app import ServerApplication, create_app
    from powercontext.server.dashboard import mount_dashboard

    async def scenario():
        async with open_builtin_runtime(
            BuiltinConfig(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'injected.db'}"),
                runtime=RuntimeConfig(context_assembly_max_entries=1, artifact_processing_families=()),
            ),
        ) as runtime:
            app = create_app(application=cast(ServerApplication, runtime))
            mount_dashboard(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                created = await client.post(
                    "/v1/scopes",
                    json={
                        "title": "Injected preview",
                        "summary": "Preview limits",
                        "idempotency_key": "injected-preview",
                    },
                )
                created.raise_for_status()
                scope = created.json()["scope_id"]
                page = await client.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
                assert page.status_code == 200, page.text
                assert 'data-max-entries=""' in page.text
                fields = {"scope": scope, "query": "release", "families": "memory", "max_bytes": "4096"}
                headers = {"Origin": "http://testserver", "Content-Type": "application/x-www-form-urlencoded"}
                rejected = await client.post(URL, content=urlencode({**fields, "limit_memory": "2"}), headers=headers)
                assert rejected.status_code == 422, rejected.text
                assert rejected.json() == {"error": {"code": "entry_limit"}}
                allowed = await client.post(URL, content=urlencode({**fields, "limit_memory": "1"}), headers=headers)
                assert allowed.status_code == 200, allowed.text
                assert allowed.json()["status"] == "empty"

    asyncio.run(scenario())
