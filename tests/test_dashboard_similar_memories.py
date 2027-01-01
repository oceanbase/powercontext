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

"""Check Dashboard suggestions and exact comparisons through HTTP."""

import asyncio
import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from powercontext.server.dashboard import mount_dashboard
from tests.e2e.test_access_control_regressions import _grant, _resource, _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

SIMILAR = "/dashboard/notes/similar"


def _save(client, scope, text, kind="fact"):
    response = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": kind, "text": text})
    return response.raise_for_status().json()["records"][0]["artifact"]


def _links(html):
    return [unescape(url) for url in re.findall(r'href="(/dashboard/notes\?[^"]+)"', html)]


def _comparison_texts(html):
    texts = re.findall(r'<p class="similar-text[^"]*">(.*?)</p>', html, re.S)
    return [unescape(re.sub("<[^>]+>", "", text)) for text in texts]


def test_dashboard_session_compares_only_the_chosen_memories_and_revisions(dashboard):
    scope = create_scope(dashboard, "Builds")["scope_id"]
    other = create_scope(dashboard, "Other")["scope_id"]
    before = "Build with Python 3.11!\n部署环境 <Linux> & macOS。"
    after = before.replace("3.11!", "3.12?").replace("部署", "测试")
    source = _save(dashboard, scope, before, "constraint")["artifact_id"]
    target = _save(dashboard, scope, after, "decision")["artifact_id"]
    same = _save(dashboard, scope, before)["artifact_id"]
    foreign = _save(dashboard, other, after)["artifact_id"]
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/"
    tags = path + source + "/tags"
    dashboard.put(
        tags, json={"tags": ["release"]}, headers={"If-Match": dashboard.get(tags).headers["etag"]}
    ).raise_for_status()
    writer = {"Authorization": dashboard.headers.pop("Authorization")}

    def snapshot():
        return [
            dashboard.get(path + item + suffix, headers=writer).raise_for_status().json()
            for item in (source, target, same)
            for suffix in ("", "/tags", "/state")
        ]

    params = {"scope": scope, "artifact": source, "revision": 1, "lang": "en"}
    assert dashboard.get(SIMILAR, params=params).status_code == 401
    token = writer["Authorization"].removeprefix("Bearer ")
    dashboard.post(
        "/dashboard/session", data={"token": token}, headers={"Origin": "http://testserver"}
    ).raise_for_status()
    assert dashboard.get(path + source).status_code == 401
    page = dashboard.get("/dashboard/notes", params=params).raise_for_status()
    assert "Find similar memories" in page.text
    initial = snapshot()
    result = dashboard.get(SIMILAR, params=params).raise_for_status()
    assert result.headers["cache-control"] == "no-store"
    assert token not in page.text + result.text and foreign not in result.text
    links = {parse_qs(urlsplit(url).query)["artifact"][0]: url for url in _links(result.text)}
    assert set(links) == {source, target, same}
    for artifact, url in links.items():
        assert parse_qs(urlsplit(url).query) == {
            "scope": [scope],
            "lang": ["en"],
            "artifact": [artifact],
            "revision": ["1"],
        }
    assert snapshot() == initial

    # An independent writer advances both heads between search and comparison.
    for artifact in (source, target):
        etag = dashboard.get(path + artifact, headers=writer).headers["etag"]
        dashboard.put(
            path + artifact,
            headers={**writer, "If-Match": etag},
            json={"content": {"kind": "fact", "text": "Use Python 3.13."}},
        ).raise_for_status()
    changed = snapshot()
    pair = {**params, "other": target, "other_revision": 1}
    diff = dashboard.get(SIMILAR, params=pair).raise_for_status()
    assert _links(diff.text) == [links[source], links[target]]
    assert "Constraint" in diff.text and "Decision" in diff.text
    assert "<del>3.11!" in diff.text and "<ins>3.12?" in diff.text
    assert "<Linux>" not in diff.text and "3.13" not in diff.text
    assert _comparison_texts(diff.text) == [before, after]
    old = dashboard.get(links[target]).raise_for_status()
    assert "Historical revision" in old.text and after in unescape(old.text)
    identical = dashboard.get(SIMILAR, params={**pair, "other": same, "lang": "zh"}).raise_for_status()
    assert (
        "两个版本的正文完全相同" in identical.text and "<del>" not in identical.text and "<ins>" not in identical.text
    )
    for extra, status in [
        ({"other": source, "other_revision": 2}, 422),
        ({"other": target}, 422),
        ({"other_revision": 1}, 422),
        ({"other": target, "other_revision": 3}, 404),
        ({"other": foreign, "other_revision": 1}, 404),
    ]:
        failed = dashboard.get(SIMILAR, params={**params, **extra})
        assert failed.status_code == status
        assert "Python" not in failed.text
    assert snapshot() == changed


def test_repeated_interior_at_memory_byte_limit_preserves_text_and_highlights_only_edits(dashboard):
    scope = create_scope(dashboard, "Platform support")["scope_id"]
    platforms = "中文 <test> & 🚀 | " * 355
    before = f"Python version 3.11 {platforms}arm64"
    after = f"Python version 3.12 {platforms}riscv64"
    assert len(after.encode("utf-8")) == 8192
    source = _save(dashboard, scope, before)["artifact_id"]
    target = _save(dashboard, scope, after)["artifact_id"]

    pair = {"scope": scope, "artifact": source, "revision": 1, "other": target, "other_revision": 1}
    diff = dashboard.get(SIMILAR, params=pair).raise_for_status()
    assert _comparison_texts(diff.text) == [before, after]
    assert re.findall(r"<del\b[^>]*>(.*?)</del>", diff.text, re.S) == ["3.11", "arm64"]
    assert re.findall(r"<ins\b[^>]*>(.*?)</ins>", diff.text, re.S) == ["3.12", "riscv64"]


def test_line_break_only_changes_mark_the_changed_side(dashboard):
    scope = create_scope(dashboard, "Line breaks")["scope_id"]
    short = _save(dashboard, scope, "构建。部署。")["artifact_id"]
    split = _save(dashboard, scope, "构建。\n部署。")["artifact_id"]
    params = {"scope": scope, "revision": 1, "other_revision": 1, "lang": "en"}
    added = dashboard.get(SIMILAR, params={**params, "artifact": short, "other": split}).raise_for_status()
    removed = dashboard.get(SIMILAR, params={**params, "artifact": split, "other": short}).raise_for_status()
    assert "构建。<ins data-break>\n</ins>部署。" in added.text and "Removed" not in added.text
    assert "构建。<del data-break>\n</del>部署。" in removed.text and "Added" not in removed.text


def test_no_matches_and_inactive_memory_are_distinct(dashboard):
    scope = create_scope(dashboard, "One memory")["scope_id"]
    ref = _save(dashboard, scope, "Run a release build.")
    params = {"scope": scope, "artifact": ref["artifact_id"], "revision": 1, "lang": "en"}
    result = dashboard.get(SIMILAR, params=params).raise_for_status()
    assert "No other active memories matched" in result.text
    dashboard.post(
        "/v1/atomic-memory/lifecycle",
        json={"scope_id": scope, "target": {"artifact": ref, "state_version": 0}, "state": "forgotten"},
    ).raise_for_status()
    page = dashboard.get("/dashboard/notes", params=params).raise_for_status()
    assert "Find similar memories" not in page.text
    assert dashboard.get(SIMILAR, params=params).status_code == 409


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        (
            [("start", 2), ("first", 3), ("first", 4), ("inactive", 1), ("second", 1), ("start", 1)],
            [("first", 3), ("second", 1)],
        ),
        ([(name, 1) for name in "abcdef"], [(name, 1) for name in "abcde"]),
    ],
)
def test_one_bounded_text_request_preserves_order_and_marks_shortening(records, expected):
    # An HTTP fixture supplies older oversized content and repeated IDs absent from normal writes/search.
    app = FastAPI()
    mount_dashboard(app)
    text = "构建" + "🌏" * 8190 + "end"
    searches = []

    @app.get("/v1/scopes/S/artifacts/atomic-memory/start/revisions/1")
    def source():
        return {
            "scope_id": "S",
            "family": "atomic-memory",
            "artifact_id": "start",
            "revision": 1,
            "content": {"kind": "fact", "text": text},
            "sources": [],
            "artifacts": [],
        }

    @app.get("/v1/scopes/S/artifacts/atomic-memory/start/state")
    def state():
        return {"state": "active"}

    @app.post("/v1/atomic-memory/search")
    async def search(request: Request):
        searches.append(await request.json())
        return {
            "mode": "text",
            "hits": [
                {
                    "memory": {
                        "artifact": {"family": "atomic-memory", "artifact_id": name, "revision": revision},
                        "kind": "fact",
                        "text": f"{name} version {revision}",
                        "state": "forgotten" if name == "inactive" else "active",
                    }
                }
                for name, revision in records
            ],
        }

    with TestClient(app) as client:
        result = client.get(SIMILAR, params={"scope": "S", "artifact": "start", "revision": 1, "lang": "en"})
        result.raise_for_status()
    assert searches == [{"scope_id": "S", "query": text[:8192], "mode": "text", "limit": 6}]
    assert "first 8192 characters" in result.text
    refs = [parse_qs(urlsplit(url).query) for url in _links(result.text)]
    assert [(ref["artifact"][0], int(ref["revision"][0])) for ref in refs] == [("start", 1), *expected]
    assert "inactive" not in result.text and "first version 4" not in result.text


def test_scope_read_is_required_even_with_both_exact_artifact_shares(tmp_path):
    async def scenario():
        async with _server(tmp_path) as (app, client, _access):
            mount_dashboard(app)
            scope = await _scope(client)
            ids = []
            for version in ("3.11", "3.12"):
                saved = await client.post(
                    "/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": f"Use Python {version}."}
                )
                artifact = saved.raise_for_status().json()["records"][0]["artifact"]["artifact_id"]
                ids.append(artifact)
                share = await client.post(
                    "/v1/access/bindings/create",
                    json={
                        "subject": {"type": "user", "id": "reader"},
                        "role": "artifact.viewer",
                        "resource": _resource(scope, "atomic-memory", artifact),
                        "idempotency_key": f"read-{artifact}",
                    },
                )
                share.raise_for_status()
            grant = await _grant(client, scope, "reader", "scope.viewer")
            headers = {"Authorization": "Bearer reader"}
            params = {"scope": scope, "artifact": ids[0], "revision": 1, "lang": "en"}
            pair = {**params, "other": ids[1], "other_revision": 1}
            for query in (params, pair):
                allowed = await client.get(SIMILAR, params=query, headers=headers)
                assert allowed.status_code == 200 and ids[1] in allowed.text
            revoke = await client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": grant["binding_id"],
                    "expected_version": grant["version"],
                    "idempotency_key": "remove-read",
                },
            )
            revoke.raise_for_status()
            page = await client.get("/dashboard/notes", params=params, headers=headers)
            assert "Use Python 3.11." in page.text and "Find similar memories" not in page.text
            for query in (params, pair):
                denied = await client.get(SIMILAR, params=query, headers=headers)
                assert denied.status_code == 403 and "Python" not in denied.text

    asyncio.run(scenario())
