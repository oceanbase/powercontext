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

"""Find similar memories and compare exact revisions through the Dashboard's HTTP boundary."""

import random
import time
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lxml import html

from powercontext.builtin.authz import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.text_comparison import compare_texts
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_scope_selection import _grant, _revoke

SEARCH = "/v1/atomic-memory/search"
T = CATALOGS["en"]


def save(client: TestClient, scope: str, text: str, kind: str = "constraint") -> str:
    created = client.post(
        f"/v1/scopes/{scope}/artifacts",
        json={"family": "atomic-memory", "content": {"kind": kind, "text": text, "description": "Synthetic"}},
    )
    assert created.status_code == 201, created.text
    return created.json()["artifact_id"]


def revise(client: TestClient, scope: str, artifact: str, text: str, revision: int = 1) -> None:
    revised = client.put(
        f"/v1/scopes/{scope}/artifacts/atomic-memory/{artifact}",
        headers={"If-Match": f'"revision:{revision}"'},
        json={"content": {"kind": "constraint", "text": text, "description": "Synthetic"}},
    )
    assert revised.status_code == 200, revised.text


def forget(client: TestClient, scope: str, artifact: str, revision: int = 1) -> None:
    forgotten = client.post(
        "/v1/atomic-memory/lifecycle",
        json={
            "scope_id": scope,
            "target": {
                "artifact": {"family": "atomic-memory", "artifact_id": artifact, "revision": revision},
                "state_version": 0,
            },
            "state": "forgotten",
        },
    )
    assert forgotten.status_code == 200, forgotten.text


def similar(client: TestClient, scope: str, artifact: str, revision: int = 1, **params):
    query = {"scope": scope, "artifact": artifact, "revision": revision, "lang": "en", **params}
    return client.get("/dashboard/notes/similar", params=query)


def compare(client: TestClient, scope: str, left: tuple[str, int], right: tuple[str, int], lang: str = "en"):
    query = {
        "scope": scope,
        "artifact": left[0],
        "revision": left[1],
        "other": right[0],
        "other_revision": right[1],
        "lang": lang,
    }
    return client.get("/dashboard/notes/similar/compare", params=query)


def parse(response) -> Any:
    return html.fromstring(response.text)


def suggested(response) -> list[str]:
    assert response.status_code == 200, response.text
    return parse(response).xpath("//@data-similar-suggestion")


def side_text(tree, side: int) -> str:
    """Rebuild one side from its lines, without the break symbols that only annotate a mark."""
    for symbol in tree.xpath('//*[@class="similar-break"]'):
        symbol.text = ""
    return "\n".join(cell.text_content() for cell in tree.xpath(f'//*[@data-similar-side="{side}"]'))


@pytest.fixture
def searches(monkeypatch) -> list[Any]:
    """Record the search requests the Dashboard sends to the public API."""
    sent: list[Any] = []
    read = DashboardAPI.read

    async def record(self, path, payload=None):
        if path == SEARCH:
            sent.append(payload)
        return await read(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", record)
    return sent


def answer_search(monkeypatch, hits=None, error: ReadError | None = None) -> None:
    read = DashboardAPI.read

    async def answer(self, path, payload=None):
        if path != SEARCH:
            return await read(self, path, payload)
        if error is not None:
            raise error
        return {"mode": "text", "hits": hits}

    monkeypatch.setattr(DashboardAPI, "read", answer)


def hit(artifact: str, revision: int = 1, state: str = "active", text: str = "Candidate") -> dict[str, Any]:
    ref = {"family": "atomic-memory", "artifact_id": artifact, "revision": revision}
    memory = {"artifact": ref, "kind": "fact", "text": text, "state": state, "state_version": 0, "merged_into_id": None}
    return {"memory": memory, "score": 0.01, "matched_by": ["text"]}


def test_python_versions_identical_copy_and_foreign_scope(dashboard: TestClient, searches) -> None:
    scope = create_scope(dashboard, "Release project")["scope_id"]
    foreign = create_scope(dashboard, "Unrelated project")["scope_id"]
    text = "The release project requires Python 3.11.\n部署环境：Linux（x86_64）。"  # noqa: RUF001 - Fullwidth punctuation must survive.
    source = save(dashboard, scope, text)
    newer = save(dashboard, scope, text.replace("3.11", "3.12"), kind="decision")
    copy = save(dashboard, scope, text, kind="fact")
    outside = save(dashboard, foreign, text)

    detail = dashboard.get("/dashboard/notes", params={"scope": scope, "artifact": source, "revision": 1, "lang": "en"})
    assert T["similar_find"] in detail.text
    assert searches == []

    response = similar(dashboard, scope, source)
    assert set(suggested(response)) == {newer, copy}
    assert searches == [{"scope_id": scope, "query": text, "mode": "text", "limit": 6}]
    assert outside not in response.text
    tree = parse(response)
    links = [urlsplit(href) for href in tree.xpath("//a/@href")]
    assert {
        (link.path, *(parse_qs(link.query)[key][0] for key in ("scope", "artifact", "revision"))) for link in links
    } == {("/dashboard/notes", scope, artifact, "1") for artifact in (newer, copy)}
    (exact,) = tree.xpath(f'//*[@data-similar-suggestion="{copy}"]')
    assert T["similar_same_text"] in exact.text_content()
    (different,) = tree.xpath(f'//*[@data-similar-suggestion="{newer}"]')
    assert T["similar_same_text"] not in different.text_content()
    assert "Python 3.12" in different.text_content()

    response = compare(dashboard, scope, (source, 1), (newer, 1))
    assert response.status_code == 200, response.text
    tree = parse(response)
    assert tree.xpath("//del/text()") == ["3.11"]
    assert tree.xpath("//ins/text()") == ["3.12"]
    assert tree.xpath('//*[@class="similar-sign"]/text()') == ["\N{MINUS SIGN}", "+"]
    assert side_text(tree, 0) == text
    assert side_text(tree, 1) == text.replace("3.11", "3.12")
    heads = [head.text_content() for head in tree.xpath("//th")]
    assert source in heads[0] and f"{T['revision']} 1" in heads[0] and T["constraint"] in heads[0]
    assert newer in heads[1] and f"{T['revision']} 1" in heads[1] and T["decision"] in heads[1]
    assert T["similar_identical"] not in response.text

    identical = compare(dashboard, scope, (source, 1), (copy, 1))
    assert T["similar_identical"] in identical.text
    assert not parse(identical).xpath('//del | //ins | //*[@class="similar-sign"]')
    assert len(searches) == 1

    # An identity from another Scope is never read through this one.
    crossed = compare(dashboard, scope, (source, 1), (outside, 1))
    assert crossed.status_code == 404
    assert "Python" not in crossed.text


def test_suggestions_exclude_the_start_and_repeat_no_memory(dashboard: TestClient, monkeypatch) -> None:
    scope = create_scope(dashboard, "Repeated matches")["scope_id"]
    source = save(dashboard, scope, "Starting memory")
    hits = [
        hit("second", 4),
        hit(source, 2),
        hit("gone", state="forgotten"),
        hit("first", 1),
        hit("second", 3),
        hit(source, 1),
        *(hit(f"more-{index}") for index in range(4)),
    ]
    with monkeypatch.context() as patch:
        answer_search(patch, hits)
        response = similar(dashboard, scope, source)
        assert suggested(response) == ["second", "first", "more-0", "more-1", "more-2"]
        assert "revision=4" in response.text and "revision=3" not in response.text
        answer_search(patch, hits[:2])
        assert suggested(similar(dashboard, scope, source)) == ["second"]


def test_empty_result_differs_from_a_failed_search(dashboard: TestClient, searches, monkeypatch) -> None:
    scope = create_scope(dashboard, "Only one memory")["scope_id"]
    source = save(dashboard, scope, "Nothing else resembles this sentence.")
    empty = similar(dashboard, scope, source)
    assert suggested(empty) == []
    assert T["similar_empty"] in empty.text
    with monkeypatch.context() as patch:
        answer_search(patch, error=ReadError(503, "service_unavailable"))
        failed = similar(dashboard, scope, source)
        assert failed.status_code == 503
        assert failed.text == ""
    assert similar(dashboard, scope, source).status_code == 200
    assert len(searches) == 2


@pytest.mark.parametrize("language", ["en", "zh"])
def test_long_text_is_shortened_visibly(dashboard: TestClient, monkeypatch, language: str) -> None:
    scope = create_scope(dashboard, "Long memory")["scope_id"]
    source = save(dashboard, scope, "Stored before the current length limit")
    read = DashboardAPI.artifact_revision
    queries = []

    async def long_text(self, *args):
        value = await read(self, *args)
        return {**value, "content": {**value["content"], "text": "部署" * 4_096 + "末尾"}}

    original = DashboardAPI.read

    async def record(self, path, payload=None):
        if path == SEARCH:
            queries.append((payload or {})["query"])
        return await original(self, path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "artifact_revision", long_text)
        patch.setattr(DashboardAPI, "read", record)
        response = similar(dashboard, scope, source, lang=language)
    assert response.status_code == 200, response.text
    assert queries == ["部署" * 4_096]
    assert CATALOGS[language]["similar_shortened"].format(used="8,192", total="8,194") in response.text
    assert "data-similar-shortened" not in similar(dashboard, scope, source).text


def test_comparison_stays_on_the_selected_revisions(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Changing memories")["scope_id"]
    source = save(dashboard, scope, "The release project requires Python 3.11.")
    other = save(dashboard, scope, "The release project requires Python 3.12.")
    assert suggested(similar(dashboard, scope, source)) == [other]
    revise(dashboard, scope, other, "The release project requires Python 3.13.")
    forget(dashboard, scope, other, revision=2)

    response = compare(dashboard, scope, (source, 1), (other, 1))
    assert response.status_code == 200, response.text
    assert parse(response).xpath("//ins/text()") == ["3.12"]
    assert "3.13" not in response.text
    assert T["similar_not_current"].format(artifact=other, revision=1, current=2) in response.text
    assert T["memory_state_forgotten"] in response.text

    missing = compare(dashboard, scope, (source, 1), (other, 9))
    assert missing.status_code == 404
    assert T["similar_unavailable"] in missing.text
    assert other in missing.text and source not in missing.text
    assert "Python" not in missing.text


def test_only_active_memories_offer_or_run_the_search(dashboard: TestClient, searches) -> None:
    scope = create_scope(dashboard, "Inactive start")["scope_id"]
    source = save(dashboard, scope, "The release project requires Python 3.11.")
    save(dashboard, scope, "The release project requires Python 3.12.")
    # A historical revision of an active memory can start a search with its own text.
    revise(dashboard, scope, source, "The release project requires Python 3.14.")
    assert len(suggested(similar(dashboard, scope, source, revision=1))) == 1
    assert searches[0]["query"].endswith("3.11.")
    forget(dashboard, scope, source, revision=2)
    query = {"scope": scope, "artifact": source, "revision": 2, "lang": "en"}
    assert T["similar_find"] not in dashboard.get("/dashboard/notes", params=query).text
    stopped = similar(dashboard, scope, source, revision=2)
    assert stopped.status_code == 409
    assert T["similar_inactive"] in stopped.text
    assert len(searches) == 1


def test_searching_and_comparing_change_nothing(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Unchanged memories")["scope_id"]
    artifacts = [save(dashboard, scope, f"The release project requires Python {version}.") for version in ("3.11", "4")]
    base = f"/v1/scopes/{scope}/artifacts/atomic-memory"

    def stored():
        paths = [f"{base}/{item}{part}" for item in artifacts for part in ("", "/state", "/tags", "/revisions")]
        responses = [dashboard.get(path) for path in paths]
        assert {response.status_code for response in responses} == {200}
        return [(response.json(), response.headers.get("ETag")) for response in responses]

    before = stored()
    assert suggested(similar(dashboard, scope, artifacts[0])) == [artifacts[1]]
    assert compare(dashboard, scope, (artifacts[0], 1), (artifacts[1], 1)).status_code == 200
    assert stored() == before


def test_session_alone_authorizes_and_lost_access_reveals_nothing(dashboard: TestClient, monkeypatch) -> None:
    scope = create_scope(dashboard, "Shared project")["scope_id"]
    source = save(dashboard, scope, "The release project requires Python 3.11.")
    other = save(dashboard, scope, "The release project requires Python 3.12.")
    reader = {"type": "user", "id": "similar-reader"}
    scope_grant = _grant(dashboard, reader, {"type": "scope", "scope_id": scope}, "scope.viewer")
    resource = {
        "type": "artifact",
        "scope_id": scope,
        "identity": {"family": "atomic-memory", "artifact_id": source},
    }
    _grant(dashboard, reader, resource, "artifact.viewer")
    authentication = cast(FastAPI, dashboard.app).state.authentication_provider
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")

    def read_all():
        return similar(dashboard, scope, source), compare(dashboard, scope, (source, 1), (other, 1))

    with monkeypatch.context() as patch:
        patch.setattr(authentication, "_principal", PrincipalRef(**reader))
        del dashboard.headers["Authorization"]
        assert [response.status_code for response in read_all()] == [401, 401]
        dashboard.post("/dashboard/session", data={"token": token}, headers={"Origin": "http://testserver"})
        granted = read_all()
        assert [response.status_code for response in granted] == [200, 200]
        assert not any(token in response.text for response in granted)
        assert all(response.headers["Cache-Control"] == "no-store" for response in granted)

    dashboard.headers["Authorization"] = f"Bearer {token}"
    _revoke(dashboard, scope_grant)
    with monkeypatch.context() as patch:
        patch.setattr(authentication, "_principal", PrincipalRef(**reader))
        for denied in read_all():
            assert denied.status_code == 403
            assert "Python" not in denied.text and other not in denied.text
        # The memory itself is still shared, but a Scope search is not part of that grant.
        query = {"scope": scope, "artifact": source, "revision": 1, "lang": "en"}
        shared = dashboard.get("/dashboard/notes", params=query)
        assert "Python 3.11" in shared.text
        assert T["similar_find"] not in shared.text


def test_memory_markup_is_shown_as_text(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Markup in memories")["scope_id"]
    source = save(dashboard, scope, 'Render <img src=x onerror="alert(1)"> safely')
    other = save(dashboard, scope, "Render <script>alert(2)</script> safely", kind="<b>custom</b>")
    for response in (similar(dashboard, scope, source), compare(dashboard, scope, (source, 1), (other, 1))):
        tree = parse(response)
        assert not tree.xpath("//img | //script | //b")
        assert "<script>alert(2)</script>" in tree.text_content().replace("↵", "")
        assert "<b>custom</b>" in tree.text_content()


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_a_changed_line_end_is_shown_as_one_break(dashboard: TestClient, line_end: str) -> None:
    scope = create_scope(dashboard, "Line ends")["scope_id"]
    source = save(dashboard, scope, f"one{line_end}two{line_end}{line_end}three")
    other = save(dashboard, scope, "one two three")
    page = compare(dashboard, scope, (source, 1), (other, 1)).text
    # An HTML parser reads CRLF, and a CR on its own, as one line break.
    left = html.fromstring(page.replace("\r\n", "\n").replace("\r", "\n")).xpath("//*[@data-similar-side='0']")
    assert [cell.text_content() for cell in left] == ["one↵\ntwo↵\n↵\nthree"]


@pytest.mark.parametrize(
    "change",
    [{"scope": " "}, {"artifact": ""}, {"revision": 0}, {"revision": "latest"}, {"revision": 10**20}],
)
def test_invalid_selection_is_rejected(dashboard: TestClient, change) -> None:
    query = {"scope": "s", "artifact": "a", "revision": 1, **change}
    assert dashboard.get("/dashboard/notes/similar", params=query).status_code == 422


def test_a_memory_is_not_compared_with_itself(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Own revisions")["scope_id"]
    source = save(dashboard, scope, "Original")
    revise(dashboard, scope, source, "Revised")
    assert compare(dashboard, scope, (source, 1), (source, 2)).status_code == 422


def marked(left: str, right: str) -> list[tuple[str | None, str | None]]:
    def line(cell):
        return None if cell is None else "".join(f"[{text}]" if changed else text for changed, text in cell)

    return [(line(a), line(b)) for a, b in compare_texts(left, right).rows]


@pytest.mark.parametrize(
    ("left", "right", "rows"),
    [
        ("Use v1.2.3, not v1.2.", "Use v1.2.4, not v1.2.", [("Use [v1.2.3], not v1.2.", "Use [v1.2.4], not v1.2.")]),
        ("Ready.", "Ready!", [("Ready[.]", "Ready[!]")]),
        ("仅在测试环境升级。", "仅在发布环境升级。", [("仅在[测试]环境升级。", "仅在[发布]环境升级。")]),
        (
            "Python 3.11\nLinux",
            "Requirements:\nPython 3.12\nLinux",
            [(None, "[Requirements:]"), ("Python [3.11]", "Python [3.12]"), ("Linux", "Linux")],
        ),
        ("one\n\ntwo", "one\ntwo", [("one", "one"), ("[]", None), ("two", "two")]),
        ("one two", "one\ntwo", [("one[ ]two", "one[\n]two")]),
    ],
)
def test_marks_name_the_exact_difference(left: str, right: str, rows) -> None:
    assert marked(left, right) == rows


def test_every_comparison_restores_both_texts() -> None:
    rng = random.Random(11)  # noqa: S311 - Reproducible sample, not a secret.
    for _ in range(2_000):
        left, right = ("".join(rng.choices("ab \n中。", k=rng.randint(1, 14))) for _ in range(2))
        rows = compare_texts(left, right).rows
        for side, text in enumerate((left, right)):
            lines = [cell for cell in (row[side] for row in rows) if cell is not None]
            assert "\n".join("".join(part for _, part in cell) for cell in lines) == text


def test_largest_texts_are_compared_within_a_bounded_time() -> None:
    rng = random.Random(11)  # noqa: S311 - Reproducible sample, not a secret.
    left, right = ("Shared start\n" + "".join(rng.choices(".,;", k=8_192)) for _ in range(2))
    started = time.process_time()
    comparison = compare_texts(left, right)
    assert time.process_time() - started < 5
    assert not comparison.detailed
    assert comparison.rows[0] == ([(False, "Shared start")], [(False, "Shared start")])
    appended = compare_texts("Start", "Start" + "\nline" * 2_000)
    assert appended.detailed
    assert appended.rows[0] == ([(False, "Start")], [(False, "Start")])
    # A small edit in an equally long text keeps its precise mark.
    edited = compare_texts(left + " 3.11", left + " 3.12")
    assert edited.detailed
    assert [text for cell in edited.rows[-1] for changed, text in cell or [] if changed] == ["3.11", "3.12"]
