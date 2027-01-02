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

"""Compare exact Atomic Memory revisions through the current Dashboard session."""

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def _save(client, scope, text):
    result = (
        client
        .post(
            f"/v1/scopes/{scope}/artifacts", json={"family": "atomic-memory", "content": {"kind": "fact", "text": text}}
        )
        .raise_for_status()
        .json()
    )
    return result["artifact_id"]


def _request(client, scope, artifact, other=None):
    data = {"scope": scope, "artifact": artifact, "revision": "1"}
    if other is not None:
        data.update(other=other, other_revision="1")
    action = "related" if other is None else "compare"
    return client.post(
        f"/dashboard/notes/{action}",
        data=data,
        headers={"Origin": str(client.base_url).rstrip("/")},
    )


def _text(side):
    return "".join(text for _, text in side["changes"])


def test_session_only_text_search_and_comparison_keep_the_selected_revisions(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Interpreters")["scope_id"]
    unrelated = create_scope(dashboard, "Different project")["scope_id"]
    text = "Project requires Python 3.11.\n仅限 Linux。使用 pyproject.toml。"
    changed = text.replace("3.11", "3.12")
    source = _save(dashboard, scope, text)
    match = _save(dashboard, scope, changed)
    same = _save(dashboard, scope, text)
    foreign = _save(dashboard, unrelated, text)
    calls = []
    read = DashboardAPI.read

    async def record(api, path, payload=None):
        if path == "/v1/atomic-memory/search":
            calls.append(payload)
        return await read(api, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", record)
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{source}"
    before = [dashboard.get(path + suffix).headers["etag"] for suffix in ("", "/state", "/tags")]
    authorization = dashboard.headers.pop("Authorization")
    try:
        dashboard.post(
            "/dashboard/session",
            data={"token": authorization.removeprefix("Bearer ")},
            headers={"Origin": str(dashboard.base_url).rstrip("/")},
            follow_redirects=False,
        )
        page = dashboard.get(
            "/dashboard/notes", params={"scope": scope, "artifact": source, "revision": 1, "lang": "en"}
        )
        assert "Find similar memories" in page.text and authorization[7:] not in page.text and not calls
        matches = _request(dashboard, scope, source).raise_for_status().json()["matches"]
        assert {m["id"] for m in matches} == {match, same}
        assert all(m["revision"] == 1 and m["preview"] for m in matches)
        other_path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{match}"
        head = dashboard.get(other_path, headers={"Authorization": authorization})
        dashboard.put(
            other_path,
            headers={"Authorization": authorization, "If-Match": head.headers["etag"]},
            json={"content": {"kind": "fact", "text": "Newer Python 3.13"}},
        ).raise_for_status()
        result = _request(dashboard, scope, source, match).raise_for_status().json()
        assert not result["identical"]
        left, right = result["sides"]
        assert _text(left) == text and _text(right) == changed
        assert left["id"] == source and right["id"] == match and right["revision"] == 1
        assert [True, "3.11"] in left["changes"] and [True, "3.12"] in right["changes"]
        assert _request(dashboard, scope, source, same).json()["identical"]
        assert _request(dashboard, scope, source, foreign).status_code in {403, 404}
        assert _request(dashboard, scope, source, source).status_code == 422
        assert calls == [{"scope_id": scope, "mode": "text", "query": text, "limit": 6}]
    finally:
        dashboard.headers["Authorization"] = authorization
    assert before == [dashboard.get(path + suffix).headers["etag"] for suffix in ("", "/state", "/tags")]


def test_query_bound_and_stable_active_deduplication(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Deduplication")["scope_id"]
    artifact = _save(dashboard, scope, "A readable memory.")
    read = DashboardAPI.read
    queries = []

    def hit(key, revision, state="active"):
        ref = {"artifact_id": key, "family": "atomic-memory", "revision": revision}
        return {
            "memory": {
                "artifact": ref,
                "kind": "fact",
                "text": key,
                "state": state,
                "state_version": 0,
                "merged_into_id": None,
            },
            "score": 1.0,
            "matched_by": ["text"],
        }

    async def fixture(api, path, payload=None):
        if path == "/v1/atomic-memory/search":
            queries.append(payload)
            hits = [
                hit(artifact, 3),
                hit("first", 4),
                hit("first", 2),
                hit("inactive", 1, "forgotten"),
                hit("next", 1),
                hit("last", 1),
            ]
            return {"mode": "text", "hits": hits}
        result = await read(api, path, payload)
        if path.endswith("/revisions/1"):
            result["content"]["text"] = "问" * 8192 + "tail"
        return result

    monkeypatch.setattr(DashboardAPI, "read", fixture)
    result = _request(dashboard, scope, artifact).raise_for_status().json()
    assert result["shortened"] and len(queries) == 1 and queries[0]["query"] == "问" * 8192
    assert [(m["id"], m["revision"]) for m in result["matches"]] == [("first", 4), ("next", 1), ("last", 1)]


def test_five_suggestions_empty_failure_and_denial_are_distinct(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Suggestions")["scope_id"]
    original = _save(dashboard, scope, "Release convention")
    assert _request(dashboard, scope, original).json()["matches"] == []
    for n in range(7):
        _save(dashboard, scope, f"Release convention {n}")
    result = _request(dashboard, scope, original)
    assert result.status_code == 200 and len(result.json()["matches"]) == 5
    assert "no-store" in result.headers["cache-control"]
    read = DashboardAPI.read
    errors = iter([503, 403])

    async def fail(api, path, payload=None):
        if path == "/v1/atomic-memory/search":
            raise ReadError(next(errors), "unavailable")
        return await read(api, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", fail)
    assert _request(dashboard, scope, original).status_code == 503
    assert _request(dashboard, scope, original).status_code == 403
    assert dashboard.post("/dashboard/notes/related").status_code == 403


def test_large_comparison_retains_shared_lines_and_exact_markup(dashboard, monkeypatch):
    scope = create_scope(dashboard, "Large comparison")["scope_id"]
    before, after = (_save(dashboard, scope, text) for text in ("Old", "New"))
    shared = "说明。\n" * 6000
    values = {before: shared + "<old> & rollback", after: shared + "<new> & rollback"}
    get = DashboardAPI.atomic_memory_get

    async def larger(api, scope_id, artifact, revision):
        note = await get(api, scope_id, artifact, revision)
        return {**note, "text": values[artifact]}

    monkeypatch.setattr(DashboardAPI, "atomic_memory_get", larger)
    result = _request(dashboard, scope, before, after).raise_for_status().json()
    for side in result["sides"]:
        assert _text(side) == values[side["id"]]
        assert side["changes"][0] == [False, shared + "<"]
        assert side["changes"][-1] == [False, "> & rollback"]


def test_scope_picker_access_loss_hook_wired_to_related_memories(dashboard):
    scope = create_scope(dashboard, "Access")["scope_id"]
    artifact = _save(dashboard, scope, "Release convention")
    page = dashboard.get("/dashboard/notes", params={"scope": scope, "artifact": artifact, "revision": "1", "lang": "en"})
    assert page.status_code == 200
    assert "powercontext:access-lost" in page.text
    script = dashboard.get("/dashboard/static/related-memories.js").text
    assert "powercontext:access-lost" in script
