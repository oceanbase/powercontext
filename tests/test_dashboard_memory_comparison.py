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

"""Read similar Atomic Memories over the authenticated Dashboard HTTP boundary."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from lxml import html

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DashboardConfig, McpConfig, ServerSettings
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _bindings, _revoke

ORIGIN = {"Origin": "http://testserver"}
COMPARISON = "/dashboard/notes/comparison"


def _save(client, scope, text, kind="fact", *, headers=None):
    result = client.post(
        f"/v1/scopes/{scope}/artifacts",
        headers=headers,
        json={
            "family": "atomic-memory",
            "content": {
                "kind": kind,
                "text": text,
            },
        },
    )
    assert result.status_code == 201, result.text
    record = result.json()
    return {key: record[key] for key in ("family", "artifact_id", "revision")}


def _path(scope, ref):
    return f"/v1/scopes/{scope}/artifacts/atomic-memory/{ref['artifact_id']}"


def _sign_in(client):
    authorization = client.headers.pop("Authorization")
    token = authorization.removeprefix("Bearer ")
    response = client.post("/dashboard/session", data={"token": token}, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 303
    assert "HttpOnly" in response.headers["set-cookie"]
    assert client.get("/v1/scopes").status_code == 401
    return {"Authorization": authorization}


def _open(client, scope, ref, lang="en"):
    page = client.get(
        "/dashboard/notes",
        params={
            "scope": scope,
            "artifact": ref["artifact_id"],
            "revision": ref["revision"],
            "lang": lang,
        },
    )
    assert page.status_code == 200, page.text
    document = html.fromstring(page.text)
    assert document.xpath("//*[@id='note-reading']//*[@data-memory-search]")
    assert document.xpath("//*[@id='memory-accordion']//*[@data-memory-search]")
    assert document.xpath("//*[@id='revision-history']")
    panel = document.find(".//dialog[@id='memory-comparison']")
    assert panel is not None and panel.get("data-scope") == scope
    assert json.loads(panel.attrib["data-source"]) == ref
    return panel.attrib["data-url"]


def _submit(client, scope, source, candidate=None, *, url=COMPARISON + "?lang=en"):
    return client.post(url, headers=ORIGIN, json={"scope": scope, "source": source, "candidate": candidate})


def _choices(response):
    assert response.status_code == 200, response.text
    buttons = html.fromstring(response.text).findall(".//button[@data-memory-compare]")
    return [json.loads(button.attrib["data-memory-compare"]) for button in buttons]


def _links(response):
    links = [link.attrib["href"] for link in html.fromstring(response.text).iter("a")]
    assert all(urlsplit(link).path == "/dashboard/notes" for link in links)
    return [parse_qs(urlsplit(link).query) for link in links]


def test_session_search_and_exact_comparison_after_edits(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Runtime versions")["scope_id"]
    other = create_scope(dashboard, "Separate requirements")["scope_id"]
    original = "项目要求 Python 3.11.\nKeep <script> & punctuation!"
    changed = original.replace("要求", "建议").replace("3.11", "3.12").replace("!", "?")
    source = _save(dashboard, scope, original)
    different = _save(dashboard, scope, changed, "constraint")
    identical = _save(dashboard, scope, original)
    foreign = _save(dashboard, other, original)
    tag_path = _path(scope, different) + "/tags"
    version = dashboard.get(tag_path).headers["ETag"]
    dashboard.put(tag_path, json={"tags": ["runtime"]}, headers={"If-Match": version}).raise_for_status()

    def snapshot():
        return [
            dashboard.get(_path(scope, ref) + suffix, headers=admin).raise_for_status().json()
            for ref in (source, different, identical)
            for suffix in ("", "/state", "/tags")
        ]

    admin = _sign_in(dashboard)
    before = snapshot()
    url = _open(dashboard, scope, source)
    assert original not in url
    suggestions = _submit(dashboard, scope, source, url=url)
    assert snapshot() == before
    assert suggestions.headers["cache-control"] == "no-store"
    choices = _choices(suggestions)
    assert len(choices) == 2
    assert different in choices and identical in choices
    assert foreign["artifact_id"] not in suggestions.text
    assert "<script>" not in suggestions.text
    assert "3.12" in suggestions.text and "constraint" in suggestions.text.lower()
    for ref, link in zip([source, *choices], _links(suggestions), strict=True):
        assert link == {
            "scope": [scope],
            "artifact": [ref["artifact_id"]],
            "revision": [str(ref["revision"])],
            "lang": ["en"],
        }

    for ref in (source, different):
        path = _path(scope, ref)
        head = dashboard.get(path, headers=admin)
        edited = dashboard.put(
            path,
            headers={**admin, "If-Match": head.headers["ETag"]},
            json={"content": {"kind": "fact", "text": "The new head uses Python 3.13."}},
        )
        assert edited.status_code == 200 and edited.json()["revision"] == 2

    before = snapshot()
    comparison = _submit(dashboard, scope, source, different)
    assert comparison.status_code == 200, comparison.text
    assert _links(comparison) == [_links(suggestions)[0], _links(suggestions)[choices.index(different) + 1]]
    assert "3.13" not in comparison.text and "<script>" not in comparison.text
    diff = html.fromstring(comparison.text)
    assert diff.xpath("//del/text()") == ["要求", "3.11", "!"]
    assert diff.xpath("//ins/text()") == ["建议", "3.12", "?"]
    assert [p.xpath("string(.)") for p in diff.iter("p")] == [original, changed]
    assert "Constraint" in comparison.text
    same = _submit(dashboard, scope, source, identical)
    assert "data-memory-identical" in same.text and "<del>" not in same.text and "<ins>" not in same.text
    assert snapshot() == before

    for link, expected in zip(diff.iter("a"), (original, changed), strict=True):
        detail = dashboard.get(link.attrib["href"])
        assert detail.status_code == 200, detail.text
        assert html.fromstring(detail.text).xpath(
            "//*[@id='note-reading']//p[contains(@class, 'note-body')]/text()"
        ) == [expected]
    dashboard.cookies.clear()
    denied = _submit(dashboard, scope, source, different)
    assert denied.status_code == 401 and "3.12" not in denied.text


def _edits(dashboard, scope, source, target, texts):
    response = _submit(dashboard, scope, source, target)
    assert response.status_code == 200
    diff = html.fromstring(response.text)
    assert [p.xpath("string(.)") for p in diff.iter("p")] == texts
    return diff.xpath("//del/text()"), diff.xpath("//ins/text()")


def test_repeated_passages_between_edits_remain_unmarked_in_both_directions(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Platform requirements")["scope_id"]
    admin = _sign_in(dashboard)
    for line in ("检查磁盘空间并保留原始日志。", "Linux macOS Windows Ubuntu Debian Alpine"):
        middle = "\n" + (line + "\n") * 20
        before = f"Python 3.11{middle}x86"
        after = f"Python 3.12{middle}arm64"
        left = _save(dashboard, scope, before, headers=admin)
        right = _save(dashboard, scope, after, headers=admin)
        removed, added = ["3.11", "x86"], ["3.12", "arm64"]
        assert _edits(dashboard, scope, left, right, [before, after]) == (removed, added)
        assert _edits(dashboard, scope, right, left, [after, before]) == (added, removed)


def test_reversing_an_ambiguous_comparison_swaps_the_same_edits(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Repeated separators")["scope_id"]
    before, after = "!?" * 4096, "?!" * 4096
    left = _save(dashboard, scope, before)
    right = _save(dashboard, scope, after)
    _sign_in(dashboard)

    removed, added = _edits(dashboard, scope, left, right, [before, after])
    # Either alignment preserves 8,191 tokens. Reversing must preserve the same ones.
    assert removed == added and removed in (["!"], ["?"])
    assert _edits(dashboard, scope, right, left, [after, before]) == (added, removed)


def test_only_active_other_ids_in_search_order_and_same_scope(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Bounded suggestions")["scope_id"]
    source = _save(dashboard, scope, "Release checklist")
    path = _path(scope, source)
    updated = dashboard.put(
        path,
        headers={"If-Match": dashboard.get(path).headers["ETag"]},
        json={"content": {"kind": "fact", "text": "Release checklist updated."}},
    )
    assert updated.status_code == 200
    for index in range(9):
        _save(dashboard, scope, f"Release checklist item {index}.")
    hits = (
        dashboard
        .post(
            "/v1/atomic-memory/search",
            json={"scope_id": scope, "query": "Release checklist", "mode": "text", "limit": 6},
        )
        .raise_for_status()
        .json()["hits"]
    )
    expected = [
        hit["memory"]["artifact"] for hit in hits if hit["memory"]["artifact"]["artifact_id"] != source["artifact_id"]
    ][:5]
    assert len(expected) == 5
    _sign_in(dashboard)
    url = _open(dashboard, scope, source, lang="zh")
    found = _submit(dashboard, scope, source, url=url)
    assert _choices(found) == expected
    assert "选择一个版本对比正文" in found.text
    assert all(query["lang"] == ["zh"] for query in _links(found))
    duplicate = _submit(dashboard, scope, source, {**source, "revision": 2})
    assert duplicate.status_code == 422 and "Release" not in duplicate.text


def test_unavailable_inactive_and_foreign_revisions(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Isolated")["scope_id"]
    other = create_scope(dashboard, "Hidden")["scope_id"]
    source = _save(dashboard, scope, "Regional release plan")
    foreign = _save(dashboard, other, "Regional release plan private")
    admin = _sign_in(dashboard)
    empty = _submit(dashboard, scope, source)
    assert _choices(empty) == []
    assert "data-memory-empty" in empty.text and "private" not in empty.text
    candidate = _save(dashboard, scope, "Regional release plan for the new year.", headers=admin)
    assert _choices(_submit(dashboard, scope, source)) == [candidate]
    for ref in (foreign, {**candidate, "revision": 999}):
        unavailable = _submit(dashboard, scope, source, ref)
        assert unavailable.status_code in {403, 404}
        assert "Regional" not in unavailable.text
    state = dashboard.get(_path(scope, candidate) + "/state", headers=admin).raise_for_status().json()
    dashboard.post(
        "/v1/atomic-memory/lifecycle",
        headers=admin,
        json={
            "scope_id": scope,
            "target": {"artifact": candidate, "state_version": state["state_version"]},
            "state": "forgotten",
        },
    ).raise_for_status()
    assert _submit(dashboard, scope, source, candidate).status_code == 410
    assert _submit(dashboard, scope, candidate).status_code == 410
    assert _choices(_submit(dashboard, scope, source)) == []
    page = dashboard.get(
        "/dashboard/notes", params={"scope": scope, "artifact": candidate["artifact_id"], "revision": 1}
    )
    assert page.status_code == 200 and "data-memory-search" not in page.text


def test_same_origin_and_pinned_identity_are_required(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Selected record")["scope_id"]
    source = _save(dashboard, scope, "Isolated session text.")
    _sign_in(dashboard)
    data = {"scope": scope, "source": source}
    for headers in ({}, {"Origin": "https://unrelated.test"}):
        assert dashboard.post(COMPARISON, headers=headers, json=data).status_code == 403
    for invalid in (
        {"source": {"family": "atomic-memory", "artifact_id": source["artifact_id"]}},
        {"source": {**source, "revision": 0}},
        {"source": {**source, "family": "profile"}},
        {"candidate": source},
        {"candidate": {**source, "scope": "another"}},
        {"query": "untrusted query"},
    ):
        response = dashboard.post(COMPARISON, headers=ORIGIN, json={**data, **invalid})
        assert response.status_code == 422 and "Isolated session text." not in response.text


def test_revoking_scope_read_clears_access_to_both_actions(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Revocation")["scope_id"]
    source = _save(dashboard, scope, "Deployment uses a private container.")
    other = _save(dashboard, scope, "Deployment uses a private runner.")
    assert _choices(_submit(dashboard, scope, source)) == [other]
    for binding in _bindings(dashboard, {"type": "scope", "scope_id": scope}):
        if binding["resource"]["type"] == "scope":
            _revoke(dashboard, binding)
    _sign_in(dashboard)
    for ref in (None, other):
        denied = _submit(dashboard, scope, source, ref)
        assert denied.status_code == 403
        assert "private" not in denied.text and other["artifact_id"] not in denied.text


def test_one_text_search_per_explicit_attempt_and_none_on_compare(tmp_path: Path) -> None:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/memory.db"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
        )
    )
    searches = []
    replay = []

    @app.middleware("http")
    async def observe_search(request, call_next):
        if request.url.path == "/v1/atomic-memory/search":
            assert request.method == "POST" and not request.url.query
            searches.append(await request.json())
            if len(searches) == 1:
                return JSONResponse({"error": {"code": "service_unavailable"}}, status_code=503)
            if replay:
                return JSONResponse({"mode": "text", "hits": replay})
        return await call_next(request)

    with TestClient(app) as client:
        scope = create_scope(client, "On demand")["scope_id"]
        text = "release " * 1023 + "schedule"
        source = _save(client, scope, text)
        other = _save(client, scope, "release schedule")
        url = _open(client, scope, source)
        assert not searches
        failure = _submit(client, scope, source, url=url)
        assert failure.status_code == 503 and "data-memory-empty" not in failure.text
        expected = {"scope_id": scope, "query": text, "mode": "text", "limit": 6}
        assert searches == [expected]
        success = _submit(client, scope, source, url=url)
        assert _choices(success) == [other]
        assert "data-query-shortened" not in success.text
        assert _submit(client, scope, source, other, url=url).status_code == 200
        assert searches == [expected, expected]

        # Replay overlapping hits at the public search boundary. The first active revision wins.
        def hit(ref, state="active"):
            return {"memory": {"artifact": ref, "state": state, "kind": "fact", "text": "release schedule"}}

        later = _save(client, scope, "release schedule changes")
        replay.extend([
            hit({**source, "revision": 2}),
            hit(other),
            hit({**other, "revision": 2}),
            hit({**later, "artifact_id": "inactive"}, "forgotten"),
            hit(later),
            hit(source),
        ])
        assert _choices(_submit(client, scope, source, url=url)) == [other, later]
        assert searches == [expected] * 3
