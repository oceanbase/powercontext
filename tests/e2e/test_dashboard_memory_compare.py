# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.dashboard.memory_comparison import text_changes
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)

ENDPOINT = "/dashboard/memory-comparison"
TEXT = "Release environment requires Python 3.11.\n部署区域\uff1a杭州。"


@pytest.fixture
def dashboard(tmp_path: Path):
    token = "memory-compare-fixture"  # noqa: S105
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'compare.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(token)),
            mcp=McpConfig(enabled=False),
        )
    )
    searches = []
    responses = []
    revisions = {}

    @app.middleware("http")
    async def observe_search(request, call_next):
        if request.url.path in revisions:
            return JSONResponse(revisions[request.url.path])
        if request.url.path == "/v1/atomic-memory/search":
            assert request.method == "POST"
            searches.append(json.loads(await request.body()))
            if responses:
                return responses.pop(0)
        return await call_next(request)

    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        scope = client.get("/v1/scopes/default", headers=headers).json()["scope_id"]

        def write(text, *, where=scope):
            result = client.post(
                f"/v1/scopes/{where}/artifacts",
                headers=headers,
                json={"family": "atomic-memory", "content": {"kind": "fact", "text": text}},
            )
            assert result.status_code == 201, result.text
            return result.json()["artifact_id"]

        source = write(TEXT)
        params = {"scope": scope, "artifact": source, "revision": 1, "lang": "en"}
        assert client.get(ENDPOINT, params=params).status_code == 401
        signed_in = client.post("/dashboard/session", headers={"Origin": "http://testserver"}, data={"token": token})
        assert signed_in.status_code == 200
        detail = client.get("/dashboard/notes", params=params)
        assert "Find similar memories" in detail.text and token not in detail.text
        assert searches == []
        yield client, params, headers, write, searches, responses, revisions


def test_session_search_and_comparison_pin_both_revisions_in_one_scope(dashboard):
    client, params, headers, write, searches, _, _ = dashboard
    scope = params["scope"]
    candidate = write(TEXT.replace("3.11", "3.12"))
    identical = write(TEXT)
    other = client.post(
        "/v1/scopes", headers=headers, json={"title": "Other", "summary": "Other scope", "idempotency_key": "other"}
    ).json()["scope_id"]
    outside = write(TEXT, where=other)
    prefix = f"/v1/scopes/{scope}/artifacts/atomic-memory/"

    tags = prefix + params["artifact"] + "/tags"
    version = client.get(tags, headers=headers).headers["ETag"]
    client.put(tags, headers={**headers, "If-Match": version}, json={"tags": ["release"]}).raise_for_status()

    def snapshot():
        return [
            client.get(prefix + artifact + suffix, headers=headers).raise_for_status().json()
            for artifact in (params["artifact"], candidate, identical)
            for suffix in ("", "/state", "/tags")
        ]

    original = snapshot()
    results = client.get(ENDPOINT, params=params)
    assert results.status_code == 200
    assert results.headers["Cache-Control"] == "no-store"
    assert searches == [{"mode": "text", "query": TEXT, "scope_id": scope, "limit": 6}]
    assert outside not in results.text and params["artifact"] not in results.text
    assert candidate in results.text and identical in results.text
    assert "Python 3.12" in results.text and "revision=1" in results.text
    assert snapshot() == original

    # 另一位写入者在搜索后发布新版本。对比仍须使用搜索结果中的原始版本。
    update = client.put(
        prefix + candidate,
        headers={**headers, "If-Match": '"revision:1"'},
        json={"content": {"kind": "fact", "text": "Python 3.13"}},
    )
    assert update.status_code == 200
    before = snapshot()

    def compare(artifact, revision=1):
        return client.get(ENDPOINT, params={**params, "other": artifact, "other_revision": revision})

    comparison = compare(candidate)
    assert comparison.status_code == 200
    assert "<del>11</del>" in comparison.text and "<ins>12</ins>" in comparison.text
    assert comparison.text.count(".\n部署区域\uff1a杭州。") == 2
    assert "3.13" not in comparison.text
    assert "Identical text" in compare(identical).text
    assert compare(candidate, 42).status_code == 404
    assert compare(outside).status_code == 404
    assert compare(params["artifact"]).status_code == 422
    assert compare(candidate, 0).status_code == 422
    assert len(searches) == 1 and snapshot() == before
    client.cookies.clear()
    assert compare(candidate).status_code == 401


def test_search_budget_order_shortening_and_retry(dashboard):
    client, params, headers, _, searches, responses, revisions = dashboard
    text = "版本🌏" * 3000
    # 新写入限制为 8192 字节, 用模拟的超长修订记录验证搜索字符上限。
    path = f"/v1/scopes/{params['scope']}/artifacts/atomic-memory/{params['artifact']}/revisions/1"
    revisions[path] = client.get(path, headers=headers).json()
    revisions[path]["content"]["text"] = text

    def hit(artifact, revision=1, state="active"):
        return {
            "memory": {
                "artifact": {"family": "atomic-memory", "artifact_id": artifact, "revision": revision},
                "kind": "fact",
                "state": state,
                "text": "<img src=x>",
            }
        }

    # 模拟服务失败、空列表以及不同版本重复命中的边界情况。
    responses.extend([
        JSONResponse({}, status_code=503),
        JSONResponse({"hits": []}),
        JSONResponse({
            "hits": [
                hit(params["artifact"], 2),
                hit("entry-z", 3),
                hit("entry-z"),
                hit("entry-a"),
                hit("hidden-id", state="forgotten"),
                hit("entry-b"),
            ]
        }),
        JSONResponse({"hits": [hit(f"entry-{n}") for n in range(6)]}),
    ])
    assert client.get(ENDPOINT, params=params).status_code == 503
    empty = client.get(ENDPOINT, params=params)
    assert "No similar memories" in empty.text and "8,192" in empty.text
    results = client.get(ENDPOINT, params=params).text
    assert results.index("entry-z") < results.index("entry-a") < results.index("entry-b")
    assert results.count("revision=3") == 1 and results.count("revision=1") == 2
    assert params["artifact"] not in results and "hidden-id" not in results
    assert "&lt;img src=x&gt;" in results and "<img" not in results
    assert "entry-5" not in client.get(ENDPOINT, params=params).text
    assert searches == [{"mode": "text", "query": text[:8192], "scope_id": params["scope"], "limit": 6}] * 4


@pytest.mark.parametrize("separator", ["\n", "\r\n"])
def test_distant_edits_preserve_unchanged_multilingual_lines(separator):
    common = ("这里是无需修改的部署说明\uff0c含标点、路径 /opt/demo 与中文。" + separator) * 48
    left = "Python 3.11" + separator + common + "杭州\uff0c端口 8080"
    right = "Python 3.12" + separator + common + "上海\uff0c端口 8081"
    pieces = text_changes(left, right)
    assert "".join(a for a, _, _ in pieces) == left
    assert "".join(b for _, b, _ in pieces) == right
    assert common in "".join(a for a, _, changed in pieces if not changed)
    assert "部署说明" not in "".join(a for a, _, changed in pieces if changed)
    assert all(a == b for a, b, changed in pieces if not changed)


def test_many_repeated_lines_keep_the_bounded_fallback():
    shared = "数据\n" * 5000
    left, right = shared + "A", shared + "B"
    parts = text_changes(left, right)
    assert len(parts) <= 3
    assert parts[0] == (shared, shared, False)
