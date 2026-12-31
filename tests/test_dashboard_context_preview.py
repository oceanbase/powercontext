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

"""Preview requests, exact returned text and evidence-bound explanations."""

import copy
import json
import logging
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.preferences import CATALOGS
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

ORIGIN = {"Origin": "http://testserver"}
QUESTION = "How do we release this project?"
FAMILIES = ["memory", "experience", "profile", "topic-memory"]
SHORT = "Release rollback convention: redeploy the previous tag. 发布失败时回滚。🚀"
LONG = "Release steps for this project: " + " ".join(f"Release step {i}: check and record it." for i in range(1, 40))


class PrepareBoundary:
    """Observe Dashboard calls to prepare, optionally replacing what the service answers."""

    def __init__(self):
        self.payloads = []
        self.respond = None


@pytest.fixture
def prepare(monkeypatch):
    boundary = PrepareBoundary()
    original = httpx.ASGITransport.handle_async_request

    async def handle(self, request):
        if request.url.path != "/v1/context/prepare":
            return await original(self, request)
        boundary.payloads.append(json.loads(await request.aread()))
        if boundary.respond is None:
            return await original(self, request)
        answer = boundary.respond
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", handle)
    return boundary


def remember(client, scope, *texts):
    for text in texts:
        saved = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
        assert saved.status_code == 200, saved.text


def submit(client, scope, *, query=QUESTION, families=FAMILIES, max_bytes=4096, language="en", headers=ORIGIN):
    return client.post(
        "/dashboard/context-preview",
        params={"lang": language},
        json={"scope_id": scope, "query": query, "families": families, "max_bytes": max_bytes},
        headers=headers,
    )


def direct(client, scope, *, families=("memory",), max_bytes=4096):
    response = client.post(
        "/v1/context/prepare",
        json={
            "scope_id": scope,
            "query": QUESTION,
            "max_bytes": max_bytes,
            "include_receipt": True,
            "assembly": {"sections": [{"family": family, "limit": 1} for family in families]},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def returned_text(page):
    found = re.search(r'<script type="application/json" data-preview-content>(.*?)</script>', page, re.DOTALL)
    return None if found is None else json.loads(found[1])


def text_of(page):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<!--.*?-->", "", page, flags=re.DOTALL))).split())


@pytest.mark.parametrize("language", ["en", "zh"])
def test_opening_the_page_explains_the_request_without_preparing(dashboard, prepare, language):
    scope = create_scope(dashboard, "Preview page")["scope_id"]
    page = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": language})
    assert page.status_code == 200, page.text
    assert CATALOGS[language]["preview_notice"] in page.text
    assert re.findall(r'type="checkbox" value="([^"]+)"', page.text) == FAMILIES
    assert dashboard.headers["Authorization"].removeprefix("Bearer ") not in page.text
    assert prepare.payloads == []


@pytest.mark.parametrize(
    ("chosen", "sections"),
    [
        (["memory"], [("memory", 3)]),
        (["topic-memory", "profile"], [("profile", 1), ("topic-memory", 2)]),
        (["experience", "memory", "experience"], [("memory", 3), ("experience", 2)]),
        (FAMILIES, [("memory", 3), ("experience", 2), ("profile", 1), ("topic-memory", 2)]),
    ],
)
def test_choices_become_ordered_sections_in_one_receipt_request(dashboard, prepare, chosen, sections):
    scope = create_scope(dashboard, "Preview sections")["scope_id"]
    question = "  How do we release?\n多字节 🚀  "
    assert submit(dashboard, scope, query=question, families=chosen, max_bytes=512).status_code == 200
    assert prepare.payloads == [
        {
            "scope_id": scope,
            "query": question,
            "max_bytes": 512,
            "include_receipt": True,
            "assembly": {"sections": [{"family": family, "limit": limit} for family, limit in sections]},
        }
    ]


def test_a_lower_deployment_entry_limit_keeps_every_selected_type(dashboard, prepare, monkeypatch):
    scope = create_scope(dashboard, "Preview entry limit")["scope_id"]
    remember(dashboard, scope, SHORT)
    monkeypatch.setattr(dashboard.app.state.application, "context_assembly_max_entries", 5)
    page = submit(dashboard, scope)
    assert page.status_code == 200, page.text
    sections = prepare.payloads[0]["assembly"]["sections"]
    assert [section["family"] for section in sections] == FAMILIES
    assert sum(section["limit"] for section in sections) == 5


def test_budgets_show_what_the_service_returns_for_the_same_question(dashboard, prepare):
    scope = create_scope(dashboard, "Preview budgets")["scope_id"]
    remember(dashboard, scope, LONG, SHORT)

    large = submit(dashboard, scope, families=["memory"], max_bytes=4096)
    content = returned_text(large.text)
    assert content is not None and "🚀" in content and "Release step 39" in content
    size = len(content.encode())
    assert size > len(content)
    assert f'data-preview-bytes="{size}"' in large.text and f"{size:,} of 4,096 UTF-8 bytes" in large.text
    assert large.text.count('data-truncated="false"') == 2
    assert "The receipt reports no omissions." in large.text

    medium = submit(dashboard, scope, families=["memory"], max_bytes=900)
    shortened = returned_text(medium.text)
    assert shortened is not None and len(shortened.encode()) <= 900
    assert 'data-truncated="true"' in medium.text and "Shortened" in medium.text
    assert 'data-reason="no_fitting_truncation"' in medium.text

    small = submit(dashboard, scope, families=["memory"], max_bytes=512)
    assert returned_text(small.text) is None
    assert 'data-preview-empty="budget"' in small.text and 'data-preview-bytes="0"' in small.text
    assert "none of it fit within 512 bytes" in small.text
    assert re.search(r'data-reason="no_fitting_truncation">.*?<td>2</td>', small.text, re.DOTALL)
    assert [payload["max_bytes"] for payload in prepare.payloads] == [4096, 900, 512]


def test_selected_items_link_to_the_exact_revision_used(dashboard):
    scope = create_scope(dashboard, "Preview revision")["scope_id"]
    remember(dashboard, scope, "The release rollback convention is owned by Alpha.")
    ref = direct(dashboard, scope)["receipt"]["selected"][0]["artifact_address"]["artifact"]
    artifact = f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"
    replaced = dashboard.put(
        artifact,
        json={"content": {"kind": "fact", "text": "The release rollback convention is owned by Beta."}},
        headers={"If-Match": dashboard.get(artifact).headers["etag"]},
    )
    assert replaced.status_code == 200, replaced.text

    page = submit(dashboard, scope)
    text = text_of(page.text)
    revision = replaced.json()["revision"]
    assert f"Atomic Memory {ref['artifact_id']} Scope: {scope} {revision} " in text
    link = re.search(rf'<a href="([^"]+)"[^>]*>{ref["artifact_id"]}</a>', page.text)
    assert link is not None
    assert parse_qs(urlsplit(unescape(link[1])).query)["revision"] == [str(revision)]
    opened = dashboard.get(unescape(link[1]))
    assert opened.status_code == 200 and "owned by Beta" in opened.text


@pytest.mark.parametrize("damage", ["missing", "digest", "shape"])
def test_text_survives_without_a_usable_receipt_and_omissions_stay_unknown(dashboard, prepare, damage):
    scope = create_scope(dashboard, "Preview receipt")["scope_id"]
    remember(dashboard, scope, SHORT)
    value = direct(dashboard, scope)
    if damage == "missing":
        del value["receipt"]
    elif damage == "digest":
        value["receipt"]["content_digest"] = "sha256:" + "0" * 64
    else:
        value["receipt"] = ["unexpected"]
    prepare.respond = httpx.Response(200, json=value)
    page = submit(dashboard, scope)
    assert page.status_code == 200
    assert returned_text(page.text) == value["content"]
    assert f'data-preview-receipt="{"missing" if damage == "missing" else "invalid"}"' in page.text
    assert "data-preview-selected" not in page.text and "data-preview-omitted" not in page.text


def test_returned_text_is_data_and_never_markup(dashboard, prepare):
    scope = create_scope(dashboard, "Preview markup")["scope_id"]
    content = "\r\n</script><img src=x onerror=alert(1)>\t多字节 🚀\u2028\r\n<!-- <script> &amp; \n\n"
    prepare.respond = httpx.Response(
        200,
        json={
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": content,
            "content_bytes": len(content.encode()),
        },
    )
    page = submit(dashboard, scope)
    assert returned_text(page.text) == content
    assert f'data-preview-bytes="{len(content.encode())}"' in page.text
    assert "<img" not in page.text


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda receipt: None, "no_matches"),
        (lambda receipt: receipt["retrieval"]["searches"][0].update(outcome="failed"), "unknown"),
        (lambda receipt: receipt["retrieval"]["searches"][0].update(outcome="not_run"), "unknown"),
        (
            lambda receipt: receipt["retrieval"]["searches"][0].update(fallback_reason="inference_unavailable"),
            "unknown",
        ),
        (lambda receipt: receipt["retrieval"]["searches"].pop(), "unknown"),
        (lambda receipt: receipt["omitted"][0].update(reason="rerank_not_selected", count=4), "unknown"),
        (lambda receipt: receipt["omitted"].clear(), "unknown"),
        (lambda receipt: receipt["omitted"][0].update(reason="below_min_bytes"), "budget"),
        (lambda receipt: receipt["omitted"][0].update(reason="no_fitting_truncation"), "budget"),
    ],
)
def test_an_empty_response_names_only_a_reported_cause(dashboard, prepare, change, reason):
    scope = create_scope(dashboard, "Preview empty")["scope_id"]
    value = copy.deepcopy(direct(dashboard, scope, families=FAMILIES))
    assert value["status"] == "empty"
    change(value["receipt"])
    prepare.respond = httpx.Response(200, json=value)
    page = submit(dashboard, scope)
    assert page.status_code == 200
    assert "No context was returned." in page.text
    assert f'data-preview-empty="{reason}"' in page.text
    assert ("No matching content was found" in page.text) is (reason == "no_matches")
    assert ("none of it fit" in page.text) is (reason == "budget")


def test_an_empty_response_without_a_receipt_has_no_stated_cause(dashboard, prepare):
    scope = create_scope(dashboard, "Preview empty unknown")["scope_id"]
    value = direct(dashboard, scope)
    del value["receipt"]
    prepare.respond = httpx.Response(200, json=value)
    page = submit(dashboard, scope)
    assert 'data-preview-empty="unknown"' in page.text and 'data-preview-receipt="missing"' in page.text
    assert "No matching content" not in page.text


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("private connection detail"),
        TimeoutError("private connection detail"),
        httpx.Response(500, json={"error": {"code": "internal", "message": "private connection detail"}}),
        httpx.Response(502, text="<html>private connection detail</html>"),
        httpx.Response(200, text="private connection detail"),
        httpx.Response(200, json={"status": "ready", "content": None, "content_bytes": 0}),
        httpx.Response(200, json={"status": "empty", "content": "private connection detail"}),
        httpx.Response(200, json=["private connection detail"]),
    ],
)
def test_service_failure_is_not_an_empty_result(dashboard, prepare, answer):
    scope = create_scope(dashboard, "Preview failure")["scope_id"]
    prepare.respond = answer
    page = submit(dashboard, scope)
    assert page.status_code >= 500
    assert 'data-preview-error="failed"' in page.text and "not an empty result" in page.text
    assert "data-preview-empty" not in page.text and "private connection detail" not in page.text
    assert len(prepare.payloads) == 1


def test_denied_and_missing_scopes_are_not_empty_results(dashboard, prepare, monkeypatch):
    scope = create_scope(dashboard, "Preview denied")["scope_id"]
    remember(dashboard, scope, SHORT)
    missing = submit(dashboard, "scp_does_not_exist")
    assert missing.status_code == 404 and 'data-preview-error="missing_scope"' in missing.text

    monkeypatch.setattr(
        dashboard.app.state.authentication_provider, "_principal", PrincipalRef(type="user", id="outsider")
    )
    denied = submit(dashboard, scope)
    assert denied.status_code == 403
    assert 'data-preview-error="denied"' in denied.text and "Access denied" in denied.text
    assert "data-preview-empty" not in denied.text and "rollback convention" not in denied.text


@pytest.mark.parametrize(
    "body",
    [
        {"query": " \n\t\u3000"},
        {"query": ""},
        {"query": "x" * 8193},
        {"families": []},
        {"families": ["atomic-memory"]},
        {"families": ["code"]},
        {"max_bytes": 511},
        {"max_bytes": 32769},
        {"max_bytes": 4096.5},
        {"max_bytes": "4096"},
        {"max_bytes": True},
        {"scope_id": ""},
        {"include_reuse": True},
    ],
)
def test_invalid_submissions_never_reach_prepare(dashboard, prepare, body):
    scope = create_scope(dashboard, "Preview invalid")["scope_id"]
    valid = {"scope_id": scope, "query": QUESTION, "families": ["memory"], "max_bytes": 4096}
    response = dashboard.post("/dashboard/context-preview", json={**valid, **body}, headers=ORIGIN)
    assert response.status_code == 422
    assert 'data-preview-error="rejected"' in response.text
    assert prepare.payloads == []


@pytest.mark.parametrize("body", [b"", b"[]", b"{", b"\xff", b'{"query": "\\ud800"}'])
def test_unreadable_submissions_never_reach_prepare(dashboard, prepare, body):
    response = dashboard.post("/dashboard/context-preview", content=body, headers=ORIGIN)
    assert response.status_code == 422
    assert prepare.payloads == []


@pytest.mark.parametrize("budget", [512, 32768])
def test_question_and_budget_limits_are_inclusive(dashboard, prepare, budget):
    scope = create_scope(dashboard, "Preview limits")["scope_id"]
    page = submit(dashboard, scope, query="🚀" * 8192, max_bytes=budget)
    assert page.status_code == 200, page.text
    assert len(prepare.payloads) == 1


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://attacker.example"}, {"Origin": "null"}])
def test_other_origins_cannot_spend_a_preparation(dashboard, prepare, headers):
    scope = create_scope(dashboard, "Preview origin")["scope_id"]
    assert submit(dashboard, scope, headers=headers).status_code == 403
    assert prepare.payloads == []


def test_dashboard_sign_in_alone_completes_the_preview(dashboard, prepare):
    scope = create_scope(dashboard, "Preview session")["scope_id"]
    remember(dashboard, scope, SHORT)
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")
    browser = TestClient(dashboard.app)
    destination = f"/dashboard/context-preview?scope={scope}&lang=en"

    login = browser.get(destination)
    assert login.status_code == 401
    following = re.search(r'name="next" value="([^"]+)"', login.text)
    assert following is not None
    assert submit(browser, scope).status_code == 401
    assert prepare.payloads == []

    opened = browser.post("/dashboard/session", data={"token": token, "next": unescape(following[1])}, headers=ORIGIN)
    assert opened.status_code == 200 and str(opened.url).endswith(destination)
    page = submit(browser, scope)
    assert page.status_code == 200 and "🚀" in (returned_text(page.text) or "")
    assert token not in opened.text + page.text


def test_question_and_text_stay_out_of_logs_and_urls(dashboard, caplog):
    scope = create_scope(dashboard, "Preview privacy")["scope_id"]
    remember(dashboard, scope, "Release evidence quokkamarker.")
    question = "release evidence wombatmarker"
    with caplog.at_level(logging.INFO):
        page = submit(dashboard, scope, query=question)
    assert "quokkamarker" in (returned_text(page.text) or "")
    assert "wombatmarker" not in str(page.url) and page.headers["Cache-Control"] == "no-store"
    logged = caplog.text + "".join(str(vars(record)) for record in caplog.records)
    assert "wombatmarker" not in logged and "quokkamarker" not in logged
