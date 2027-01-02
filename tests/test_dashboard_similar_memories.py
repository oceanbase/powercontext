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

"""Find similar memories by text and compare exact revisions through the Dashboard."""

# ruff: noqa: RUF001 -- Fixtures and assertions use Chinese full-width punctuation.

from html import unescape
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard import similar_memories
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.similar_memories import (
    compare_texts,
    prepare_search_query,
    similar_candidates,
    tokenize,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _bindings, _grant, _revoke

S = "This project requires Python 3.11.\n本项目要求 Python 3.11，并使用 uv。"
P = "This project requires Python 3.12.\n本项目要求 Python 3.12，并改用 pip。"
U = "Deploy the documentation site every Friday."
SEARCH = "/v1/atomic-memory/search"


def _memory(client: TestClient, scope: str, text: str, kind: str = "fact") -> str:
    created = client.post(
        f"/v1/scopes/{scope}/artifacts", json={"family": "atomic-memory", "content": {"kind": kind, "text": text}}
    )
    assert created.status_code == 201, created.text
    return created.json()["artifact_id"]


def _revise(client: TestClient, scope: str, artifact: str, text: str) -> None:
    path = f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}"
    current = client.get(path)
    revised = client.put(
        path, headers={"If-Match": current.headers["etag"]}, json={"content": {"kind": "fact", "text": text}}
    )
    assert revised.status_code == 200, revised.text


def _fixture(client: TestClient) -> dict[str, str]:
    a = create_scope(client, "Similar memories A")["scope_id"]
    b = create_scope(client, "Similar memories B")["scope_id"]
    ids = {
        "A": a,
        "B": b,
        "S": _memory(client, a, S),
        "P": _memory(client, a, P),
        "D": _memory(client, a, S, "constraint"),
        "U": _memory(client, a, U),
        "X": _memory(client, b, S),
    }
    assert len({ids["S"], ids["D"], ids["X"]}) == 3
    return ids


def _spy(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    original = DashboardAPI.read

    async def read(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == SEARCH:
            assert payload is not None
            calls.append(payload)
            if fail:
                raise ReadError(503, "service_unavailable")
        return await original(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", read)
    return calls


def _similar(client: TestClient, scope: str, artifact: str, revision: int = 1, lang: str = "en"):
    return client.get(
        "/dashboard/notes/similar", params={"scope": scope, "artifact": artifact, "revision": revision, "lang": lang}
    )


def _compare(client: TestClient, scope: str, left: str, right: str, right_revision: int = 1, lang: str = "en"):
    return client.get(
        "/dashboard/notes/compare",
        params={
            "scope": scope,
            "left_artifact": left,
            "left_revision": 1,
            "right_artifact": right,
            "right_revision": right_revision,
            "lang": lang,
        },
    )


def _as_reader(client: TestClient, monkeypatch: pytest.MonkeyPatch, scope: str, artifact: str) -> None:
    """Switch to a principal that may read only one exact memory."""
    reader = {"type": "user", "id": "similar-memory-reader"}
    _grant(
        client,
        reader,
        {"type": "artifact", "scope_id": scope, "identity": {"family": "atomic-memory", "artifact_id": artifact}},
        "artifact.viewer",
    )
    authentication = cast(FastAPI, client.app).state.authentication_provider
    monkeypatch.setattr(authentication, "_principal", PrincipalRef(**reader))


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_similar_action_is_rendered_without_searching(dashboard: TestClient, monkeypatch, lang: str) -> None:
    ids = _fixture(dashboard)
    calls = _spy(monkeypatch)
    page = dashboard.get(
        "/dashboard/notes", params={"scope": ids["A"], "artifact": ids["S"], "revision": 1, "lang": lang}
    )
    assert page.status_code == 200, page.text
    assert f'data-scope="{ids["A"]}" data-artifact="{ids["S"]}" data-revision="1"' in page.text
    assert CATALOGS[lang]["similar_memories_action"] in page.text
    assert calls == []

    path = f"/v1/scopes/{ids['A']}/artifacts/atomic-memory/{ids['U']}"
    state = dashboard.get(f"{path}/state").json()
    forgotten = dashboard.post(f"{path}/forget", json={"revision": 1, "state_version": state["state_version"]})
    assert forgotten.status_code == 200, forgotten.text
    page = dashboard.get(
        "/dashboard/notes",
        params={"scope": ids["A"], "artifact": ids["U"], "revision": 1, "note_state": "forgotten", "lang": lang},
    )
    assert page.status_code == 200, page.text
    assert U in page.text
    assert "data-similar-memories" not in page.text
    inactive = _similar(dashboard, ids["A"], ids["U"], lang=lang)
    assert inactive.status_code == 409
    assert CATALOGS[lang]["similar_memories_not_active"] in inactive.text

    _as_reader(dashboard, monkeypatch, ids["A"], ids["S"])
    shared = dashboard.get("/dashboard/notes", params={"scope": ids["A"], "artifact": ids["S"], "revision": 1})
    assert shared.status_code == 200, shared.text
    assert "This project requires Python 3.11." in shared.text
    assert "data-similar-memories" not in shared.text
    assert calls == []


def test_similar_search_sends_one_bounded_text_query_in_scope(dashboard: TestClient, monkeypatch) -> None:
    ids = _fixture(dashboard)
    calls = _spy(monkeypatch)
    response = _similar(dashboard, ids["A"], ids["S"])
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert calls == [{"scope_id": ids["A"], "query": S, "mode": "text", "limit": 6}]
    html = unescape(response.text)
    assert CATALOGS["en"]["similar_memories_notice"] in html
    for name, kind in (("P", "Fact"), ("D", "Constraint")):
        assert f"/dashboard/notes?scope={ids['A']}&artifact={ids[name]}&revision=1&lang=en" in html
        assert f'data-right-artifact="{ids[name]}" data-right-revision="1"' in html
        assert f"<code>{ids[name]}</code>" in html
        assert kind in html
    assert "Revision 1" in html
    assert f'data-right-artifact="{ids["S"]}"' not in html
    assert f"artifact={ids['S']}" not in html
    assert ids["X"] not in html
    assert 'data-count="2"' in html
    candidates = html.split('<ol class="similar-candidates">', 1)[1]
    for hidden in ("score", "%", "matched_by"):
        assert hidden not in candidates


def _hit(artifact: str, revision: int = 1, state: str = "active") -> dict[str, Any]:
    return {
        "memory": {
            "artifact": {"family": "atomic-memory", "artifact_id": artifact, "revision": revision},
            "kind": "fact",
            "text": f"Text of {artifact}",
            "state": state,
        },
        "score": 0.5,
        "matched_by": ["text"],
    }


def test_similar_candidates_filter_order_and_bound() -> None:
    hits = [
        _hit("S"),
        _hit("S", 2),
        _hit("P"),
        _hit("P"),
        _hit("R", state="retired"),
        *(_hit(f"C{index}") for index in range(1, 5)),
    ]
    result = similar_candidates(hits, exclude_artifact_id="S")
    assert [item["artifact_id"] for item in result] == ["P", "C1", "C2", "C3", "C4"]
    assert all("score" not in item and "matched_by" not in item for item in result)
    assert similar_candidates([_hit("C5"), *hits], exclude_artifact_id="S")[-1]["artifact_id"] == "C3"
    assert similar_candidates([_hit("S"), _hit("S", 3)], exclude_artifact_id="S") == []
    long = {**_hit("L"), "memory": {**_hit("L")["memory"], "text": "x\n" * 200}}
    (preview,) = similar_candidates([long], exclude_artifact_id="S")
    assert preview["preview"] == ("x\n" * 200)[:280]
    assert preview["preview_cut"] is True


def test_similar_search_from_historical_revision_uses_that_text(dashboard: TestClient, monkeypatch) -> None:
    ids = _fixture(dashboard)
    _revise(dashboard, ids["A"], ids["S"], "This project requires Python 3.13.")
    calls = _spy(monkeypatch)
    response = _similar(dashboard, ids["A"], ids["S"], revision=1)
    assert response.status_code == 200, response.text
    assert [call["query"] for call in calls] == [S]
    assert f'data-right-artifact="{ids["S"]}"' not in response.text
    assert "Python 3.13" not in response.text


def test_unavailable_source_names_revision_without_retry(dashboard: TestClient, monkeypatch) -> None:
    scope = create_scope(dashboard, "Missing source")["scope_id"]
    source = _memory(dashboard, scope, S)
    calls = _spy(monkeypatch)
    response = _similar(dashboard, scope, source, revision=99)
    assert response.status_code == 404
    expected = CATALOGS["en"]["similar_memories_revision_unavailable"].format(artifact_id=source, revision=99)
    assert expected in response.text
    assert "data-similar-retry" not in response.text
    assert "Python" not in response.text
    assert calls == []


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_shortened_query_is_visible(dashboard: TestClient, monkeypatch, lang: str) -> None:
    ids = _fixture(dashboard)
    calls = _spy(monkeypatch)
    monkeypatch.setattr(similar_memories, "SEARCH_QUERY_MAX_CHARS", 20)
    response = _similar(dashboard, ids["A"], ids["S"], lang=lang)
    assert response.status_code == 200, response.text
    (call,) = calls
    assert len(call["query"]) <= 20
    assert S.startswith(call["query"])
    notice = CATALOGS[lang]["similar_memories_shortened"].format(used=len(call["query"]), original=len(S), limit=20)
    assert notice in unescape(response.text)
    assert 'data-query-shortened="true"' in response.text


def test_prepare_search_query_limits_characters() -> None:
    prepared = prepare_search_query("界" * 9000)
    assert prepared.shortened
    assert prepared.query == "界" * 8192
    assert (prepared.original_chars, prepared.used_chars) == (9000, 8192)
    short = prepare_search_query("  Python 3.11  ")
    assert (short.query, short.shortened, short.used_chars) == ("Python 3.11", False, 11)
    assert prepare_search_query("abc   def", limit=5).query == "abc"


def test_empty_result_differs_from_failed_search(dashboard: TestClient, monkeypatch) -> None:
    ids = _fixture(dashboard)
    empty = _similar(dashboard, ids["A"], ids["U"])
    assert empty.status_code == 200, empty.text
    assert 'data-count="0"' in empty.text
    assert CATALOGS["en"]["similar_memories_empty"] in empty.text
    assert "data-similar-retry" not in empty.text
    assert CATALOGS["en"]["similar_memories_failed"] not in empty.text

    _spy(monkeypatch, fail=True)
    failed = _similar(dashboard, ids["A"], ids["S"])
    assert failed.status_code == 503
    assert failed.headers["Cache-Control"] == "no-store"
    assert CATALOGS["en"]["similar_memories_failed"] in failed.text
    assert "data-similar-retry" in failed.text
    assert 'role="alert"' in failed.text
    assert "data-similar-compare" not in failed.text
    assert CATALOGS["en"]["similar_memories_empty"] not in failed.text
    assert "Python" not in failed.text


def test_compare_marks_changes_without_color(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    response = _compare(dashboard, ids["A"], ids["S"], ids["P"])
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    html = response.text
    assert "Python <del>3.11</del>." in html
    assert "Python <ins>3.12</ins>." in html
    assert "本项目要求 Python <del>3.11</del>，并<del>使</del>用 <del>uv</del>。" in html
    assert "本项目要求 Python <ins>3.12</ins>，并<ins>改</ins>用 <ins>pip</ins>。" in html
    assert '<span aria-hidden="true">-</span>' in html
    assert '<span aria-hidden="true">+</span>' in html
    assert CATALOGS["en"]["similar_memories_diff_legend"] in html
    assert html.count("<tr data-diff-row=") == 2
    assert 'data-identical="false"' in html
    for name in ("S", "P"):
        assert f"<code>{ids[name]}</code>" in html
    assert html.count("Revision 1 · Current revision") == 2
    assert html.count("Fact · ") == 2


def test_compare_identical_text_is_marked(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    response = _compare(dashboard, ids["A"], ids["S"], ids["D"], lang="zh")
    assert response.status_code == 200, response.text
    html = response.text
    assert 'data-identical="true"' in html
    assert CATALOGS["zh"]["similar_memories_identical"] in html
    assert f"{CATALOGS['zh']['fact']} · " in html
    assert f"{CATALOGS['zh']['constraint']} · " in html
    assert "<del>" not in html
    assert "<ins>" not in html


def test_custom_kinds_stay_distinct_in_suggestions_and_comparison(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Custom kinds")["scope_id"]
    left = _memory(dashboard, scope, S, "observation")
    right = _memory(dashboard, scope, P, "processing")
    results = _similar(dashboard, scope, left)
    assert results.status_code == 200
    assert f"<span>processing</span><code>{right}</code>" in results.text
    compared = _compare(dashboard, scope, left, right)
    assert compared.status_code == 200
    assert f"observation · <code>{left}</code>" in compared.text
    assert f"processing · <code>{right}</code>" in compared.text


def test_one_sided_edits_only_mark_the_changed_side(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "One-sided changes")["scope_id"]
    short = _memory(dashboard, scope, "Use Python.")
    long = _memory(dashboard, scope, "Use Python 3.11.")
    added = _compare(dashboard, scope, short, long)
    removed = _compare(dashboard, scope, long, short)
    assert "<ins> 3.11</ins>" in added.text
    assert '<span aria-hidden="true">-</span>' not in added.text
    assert "<del> 3.11</del>" in removed.text
    assert '<span aria-hidden="true">+</span>' not in removed.text


def test_compare_texts_marks_newline_and_line_ending_differences() -> None:
    trailing = compare_texts("a\n", "a")
    assert not trailing.identical
    assert [row.kind for row in trailing.rows] == ["same", "remove"]
    endings = compare_texts("a\r\nb", "a\nb")
    assert not endings.identical
    assert endings.line_endings_only
    assert compare_texts("a\nb", "a\nb").identical


def test_compare_texts_preserves_carriage_return_lines() -> None:
    diff = compare_texts("Target\rPython 3.11\rEnd", "Target\nPython 3.11\nEnd")
    assert diff.line_endings_only and not diff.identical
    assert [(row.left_lineno, row.right_lineno) for row in diff.rows] == [(1, 1), (2, 2), (3, 3)]
    assert [segment.text for row in diff.rows for segment in row.left if segment.kind == "remove"] == ["\r", "\r"]
    assert all(segment.kind == "same" for row in diff.rows for segment in row.right)


def test_compare_keeps_repeated_lines_aligned(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Repeated lines")["scope_id"]
    left = _memory(dashboard, scope, "Sample values\n" + "0\n1\n" * 1000)
    right = _memory(dashboard, scope, "Sample values\n" + "0\n2\n" * 1000)
    response = _compare(dashboard, scope, left, right)
    assert response.status_code == 200
    assert response.text.count('<tr data-diff-row="same">') == 1001
    assert response.text.count("<del>1</del>") == response.text.count("<ins>2</ins>") == 1000


def test_compare_stays_on_selected_revision_after_update(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    results = _similar(dashboard, ids["A"], ids["S"])
    link = f"/dashboard/notes?scope={ids['A']}&artifact={ids['P']}&revision=1&lang=en"
    assert link in unescape(results.text)
    _revise(dashboard, ids["A"], ids["P"], "This project now requires Python 3.14.")
    response = _compare(dashboard, ids["A"], ids["S"], ids["P"], right_revision=1)
    assert response.status_code == 200, response.text
    assert link in unescape(response.text)
    assert "Python <ins>3.12</ins>." in response.text
    assert "Revision 1 · Historical revision" in response.text
    assert "3.14" not in response.text
    exact = dashboard.get(link)
    assert exact.status_code == 200
    assert P in exact.text
    assert "Revision 1 · Historical revision" in exact.text


def test_compare_reports_unavailable_revision(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    response = _compare(dashboard, ids["A"], ids["S"], ids["P"], right_revision=99)
    assert response.status_code == 404, response.text
    assert response.headers["Cache-Control"] == "no-store"
    expected = CATALOGS["en"]["similar_memories_revision_unavailable"].format(artifact_id=ids["P"], revision=99)
    assert expected in response.text
    assert "Python" not in response.text
    assert "<table" not in response.text


def test_compare_never_crosses_scope_and_rejects_bad_input(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    crossed = _compare(dashboard, ids["A"], ids["S"], ids["X"])
    assert crossed.status_code == 404, crossed.text
    assert "Python" not in crossed.text
    assert _compare(dashboard, ids["A"], ids["S"], ids["S"]).status_code == 422
    duplicate = dashboard.get(
        "/dashboard/notes/compare?"
        f"scope={ids['A']}&scope={ids['B']}&left_artifact={ids['S']}&left_revision=1"
        f"&right_artifact={ids['P']}&right_revision=1"
    )
    assert duplicate.status_code == 422
    assert _compare(dashboard, ids["A"], ids["S"], "记忆").status_code == 422
    assert _compare(dashboard, ids["A"], ids["S"], ids["P"], right_revision=0).status_code == 422
    assert _similar(dashboard, ids["A"], "记忆").status_code == 422
    assert _similar(dashboard, " ", ids["S"]).status_code == 422
    for response in (crossed, duplicate):
        assert "Python" not in response.text


def test_similar_and_compare_require_scope_read(dashboard: TestClient, monkeypatch) -> None:
    ids = _fixture(dashboard)
    _as_reader(dashboard, monkeypatch, ids["A"], ids["S"])
    similar = _similar(dashboard, ids["A"], ids["S"])
    compared = _compare(dashboard, ids["A"], ids["S"], ids["P"])
    for response in (similar, compared):
        assert response.status_code == 403, response.text
        assert "Python" not in response.text
        assert "data-similar-compare " not in response.text
        assert "<code>" not in response.text
        assert ids["D"] not in response.text


def test_scope_revocation_blocks_comparison_even_for_artifact_owner(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    scope = ids["A"]
    assert ids["P"] in _similar(dashboard, scope, ids["S"]).text
    for binding in _bindings(dashboard, {"type": "scope", "scope_id": scope}):
        if binding["resource"]["type"] == "scope":
            _revoke(dashboard, binding)
    for artifact in (ids["S"], ids["P"]):
        assert dashboard.get(f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}/revisions/1").status_code == 200
    for response in (_similar(dashboard, scope, ids["S"]), _compare(dashboard, scope, ids["S"], ids["P"])):
        assert response.status_code == 403
        assert "Python" not in response.text
    status = dashboard.get("/dashboard/artifact-processing-status", params={"scope": scope, "family": "atomic-memory"})
    assert status.status_code == 403


def test_flow_completes_with_dashboard_session_only(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    token = dashboard.headers.pop("Authorization").removeprefix("Bearer ")
    denied = _similar(dashboard, ids["A"], ids["S"])
    assert denied.status_code == 401
    assert "Python" not in denied.text
    signed_in = dashboard.post(
        "/dashboard/session", data={"token": token}, headers={"Origin": "http://testserver"}, follow_redirects=False
    )
    assert signed_in.status_code == 303
    page = dashboard.get("/dashboard/notes", params={"scope": ids["A"], "artifact": ids["S"], "revision": 1})
    similar = _similar(dashboard, ids["A"], ids["S"])
    compared = _compare(dashboard, ids["A"], ids["S"], ids["P"])
    for response in (page, similar, compared):
        assert response.status_code == 200, response.text
        assert token not in response.text
    assert "data-similar-memories" in page.text
    assert f'data-right-artifact="{ids["P"]}"' in similar.text
    assert "<ins>3.12</ins>" in compared.text


def test_search_and_compare_leave_memories_unchanged(dashboard: TestClient) -> None:
    ids = _fixture(dashboard)
    tags = f"/v1/scopes/{ids['A']}/artifacts/atomic-memory/{ids['S']}/tags"
    tagged = dashboard.put(tags, headers={"If-Match": dashboard.get(tags).headers["etag"]}, json={"tags": ["project"]})
    assert tagged.status_code == 200, tagged.text

    def snapshot():
        result = {}
        for name in ("S", "P", "D"):
            path = f"/v1/scopes/{ids['A']}/artifacts/atomic-memory/{ids[name]}"
            result[name] = [
                dashboard.get(path + suffix).raise_for_status().json() for suffix in ("", "/state", "/tags")
            ]
        return result

    before = snapshot()
    assert _similar(dashboard, ids["A"], ids["S"]).status_code == 200
    assert _compare(dashboard, ids["A"], ids["S"], ids["P"]).status_code == 200
    assert _compare(dashboard, ids["A"], ids["S"], ids["D"]).status_code == 200
    assert snapshot() == before


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Python 3.11", "Python 3.12"),
        (S, P),
        ("本项目要求", "本项目需要"),
        ('<public> & "q"', '<private> & "q"'),
        ("a\n\nb", "a\nb\n"),
        ("    indented\n\t表格", "  indented\n\t表格"),
        ("carriage\r\nreturn", "carriage\nreturn"),
        pytest.param("0,1," * 350, "0,2," * 350, id="repeated-tokens"),
        ("", "new"),
    ],
)
def test_compare_texts_properties(left: str, right: str) -> None:
    diff = compare_texts(left, right)
    left_lines = ["".join(segment.text for segment in row.left) for row in diff.rows if row.left_lineno is not None]
    right_lines = ["".join(segment.text for segment in row.right) for row in diff.rows if row.right_lineno is not None]
    assert "\n".join(left_lines) == left
    assert "\n".join(right_lines) == right
    for row in diff.rows:
        assert {segment.kind for segment in row.left} <= {"same", "remove"}
        assert {segment.kind for segment in row.right} <= {"same", "add"}


def test_tokens_keep_versions_and_fall_back_over_budget() -> None:
    assert tokenize("Python 3.11.") == ["Python", " ", "3.11", "."]
    assert tokenize("v1.6.5 3.11.0-rc.1") == ["v1.6.5", " ", "3.11.0-rc.1"]
    assert tokenize("要求，uv。") == ["要", "求", "，", "uv", "。"]
    assert "".join(tokenize("a\r b")) == "a\r b"
    diff = compare_texts("one " * 750 + "three", "one " * 750 + "four")
    assert [row.kind for row in diff.rows] == ["remove", "add"]
    assert [segment.kind for segment in diff.rows[0].left] == ["remove"]
    assert [segment.kind for segment in diff.rows[1].right] == ["add"]
