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

"""End-to-end and JS behavior tests for Dashboard similar-memory search and comparison (#1942 Task 11)."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.routes import router as dashboard_router
from powercontext.server.dashboard.similar_memories import compute_line_diff, filter_suggestions, prepare_query
from tests.e2e.test_access_control_regressions import _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

_ORIGIN = "http://test"
_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard/static/similar-memories.js"


def test_query_truncation_suggestion_filtering_and_non_color_diff() -> None:
    shortened, was_truncated = prepare_query("a" * 9000)
    assert len(shortened) == 8192 and was_truncated is True
    unchanged, not_truncated = prepare_query("Python 3.11")
    assert unchanged == "Python 3.11" and not_truncated is False

    hits = [
        {
            "memory": {
                "artifact": {"artifact_id": "self", "revision": 2},
                "state": "active",
                "kind": "fact",
                "text": "x",
            }
        },
        {
            "memory": {
                "artifact": {"artifact_id": "self", "revision": 1},
                "state": "active",
                "kind": "fact",
                "text": "x",
            }
        },
        {
            "memory": {
                "artifact": {"artifact_id": "old", "revision": 1},
                "state": "forgotten",
                "kind": "fact",
                "text": "x",
            }
        },
        *[
            {
                "memory": {
                    "artifact": {"artifact_id": f"m{i}", "revision": i},
                    "state": "active",
                    "kind": "fact",
                    "text": f"row {i}",
                }
            }
            for i in (1, 1, 2, 3, 4, 5, 6)
        ],
    ]
    filtered = filter_suggestions(hits, scope="S1", self_artifact_id="self", self_revision=2, lang="en")
    assert [item["artifact_id"] for item in filtered] == ["m1", "m2", "m3", "m4", "m5"]
    assert "artifact=m1&revision=1" in filtered[0]["detail_url"]

    diff = compute_line_diff("Requires Python 3.11\n用于本地测试。", "Requires Python 3.12\n用于本地测试。")
    assert diff["identical"] is False
    assert [(r["marker"], r["left"], r["right"]) for r in diff["rows"]] == [
        ("-", "Requires Python 3.11", ""),
        ("+", "", "Requires Python 3.12"),
        ("=", "用于本地测试。", "用于本地测试。"),
    ]
    same = compute_line_diff("Requires Python 3.11\n用于本地测试。", "Requires Python 3.11\n用于本地测试。")
    assert same["identical"] is True
    assert all(r["marker"] == "=" for r in same["rows"])


@pytest.mark.parametrize(
    ("left", "right", "endings"),
    [("a\r\nb", "a\nb", ["CRLF", "LF"]), ("a\r", "a", ["CR", "EOF"]), ("a", "a\n", ["EOF", "LF"])],
)
def test_diff_exposes_changed_line_endings(left: str, right: str, endings: list[str]) -> None:
    diff = compute_line_diff(left, right)
    assert diff["identical"] is False
    changed = [row for row in diff["rows"] if row["marker"] != "="]
    assert [row["marker"] for row in changed] == ["-", "+"]
    assert [row["ending"] for row in changed] == endings
    assert changed[0]["left"] == changed[1]["right"] == "a"


def test_similar_memories_end_to_end_scope_isolation_revision_pin_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, api_client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            api_client.headers["Authorization"] = "Bearer admin"
            scope_a = await _scope(api_client)
            scope_b = (
                await api_client.post(
                    "/v1/scopes",
                    json={"title": "Other Scope", "summary": "Isolated", "idempotency_key": "other-scope-1942"},
                )
            ).json()["scope_id"]

            text_311 = "This project requires Python 3.11.\n用于本地测试。"
            text_312 = "This project requires Python 3.12.\n用于本地测试。"
            mem_a = (
                await api_client.post(
                    "/v1/memory/remember", json={"scope_id": scope_a, "kind": "constraint", "text": text_311}
                )
            ).json()["records"][0]["artifact"]["artifact_id"]
            mem_b = (
                await api_client.post(
                    "/v1/memory/remember", json={"scope_id": scope_a, "kind": "constraint", "text": text_312}
                )
            ).json()["records"][0]["artifact"]["artifact_id"]
            mem_c = (
                await api_client.post(
                    "/v1/memory/remember", json={"scope_id": scope_a, "kind": "fact", "text": text_311}
                )
            ).json()["records"][0]["artifact"]["artifact_id"]
            mem_other = (
                await api_client.post(
                    "/v1/memory/remember", json={"scope_id": scope_b, "kind": "constraint", "text": text_311}
                )
            ).json()["records"][0]["artifact"]["artifact_id"]

            tags_path_a = f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{mem_a}/tags"
            tags_before = (await api_client.get(tags_path_a)).json()["tags"]

            search_calls: list[dict[str, object]] = []
            original_send = DashboardAPI.send

            async def spy_send(self, method, path, payload=None, headers=None):
                if path == "/v1/atomic-memory/search":
                    assert isinstance(payload, dict)
                    search_calls.append(payload)
                return await original_send(self, method, path, payload, headers)

            monkeypatch.setattr(DashboardAPI, "send", spy_send)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                # 1. Opening detail view performs NO similarity search.
                page = await browser.get(
                    "/dashboard/notes",
                    params={"scope": scope_a, "artifact": mem_a, "revision": "1", "lang": "en"},
                )
                assert page.status_code == 200
                assert "data-similar-memories" in page.text
                assert search_calls == []

                # 2. Explicit search uses mode="text", limit=6, excludes self and other Scope.
                sim = await browser.get(
                    "/dashboard/notes/similar",
                    params={"scope": scope_a, "artifact": mem_a, "revision": "1", "lang": "en"},
                )
                assert sim.status_code == 200, sim.text
                assert len(search_calls) == 1
                assert search_calls[0]["mode"] == "text"
                assert search_calls[0]["limit"] == 6
                sim_data = sim.json()
                assert sim_data["outcome"] == "ok"
                assert sim_data["query_truncated"] is False
                ids = [item["artifact_id"] for item in sim_data["suggestions"]]
                assert mem_a not in ids
                assert mem_other not in ids
                assert mem_b in ids and mem_c in ids

                # 3. Compare Python 3.11 vs Python 3.12 (exact revisions, Chinese + line breaks preserved).
                cmp_diff = await browser.get(
                    "/dashboard/notes/compare",
                    params={
                        "scope": scope_a,
                        "left_artifact": mem_a,
                        "left_revision": "1",
                        "right_artifact": mem_b,
                        "right_revision": "1",
                    },
                )
                assert cmp_diff.status_code == 200, cmp_diff.text
                diff_data = cmp_diff.json()
                assert diff_data["identical"] is False
                assert diff_data["left"]["artifact_id"] == mem_a and diff_data["left"]["revision"] == 1
                assert diff_data["right"]["artifact_id"] == mem_b and diff_data["right"]["revision"] == 1
                assert any(r["marker"] == "-" and "3.11" in r["left"] for r in diff_data["rows"])
                assert any(r["marker"] == "+" and "3.12" in r["right"] for r in diff_data["rows"])
                assert any(r["marker"] == "=" and "用于本地测试。" in r["left"] for r in diff_data["rows"])

                # 4. Identical text under a different ID is recognized as identical.
                cmp_same = await browser.get(
                    "/dashboard/notes/compare",
                    params={
                        "scope": scope_a,
                        "left_artifact": mem_a,
                        "left_revision": "1",
                        "right_artifact": mem_c,
                        "right_revision": "1",
                    },
                )
                assert cmp_same.status_code == 200
                assert cmp_same.json()["identical"] is True

                crlf_text = text_311.replace("\n", "\r\n")
                crlf_id = (
                    await api_client.post(
                        "/v1/memory/remember", json={"scope_id": scope_a, "kind": "fact", "text": crlf_text}
                    )
                ).json()["records"][0]["artifact"]["artifact_id"]
                endings = await browser.get(
                    "/dashboard/notes/compare",
                    params={
                        "scope": scope_a,
                        "left_artifact": mem_a,
                        "left_revision": "1",
                        "right_artifact": crlf_id,
                        "right_revision": "1",
                    },
                )
                assert endings.status_code == 200
                data = endings.json()
                assert data["left"]["text"] == text_311 and data["right"]["text"] == crlf_text
                assert data["identical"] is False
                assert [(r["marker"], r.get("ending")) for r in data["rows"]] == [
                    ("-", "LF"),
                    ("+", "CRLF"),
                    ("=", None),
                ]

                # 5. Updating mem_b to rev 2 after search still compares selected rev 1.
                head_b = await api_client.get(f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{mem_b}")
                updated = await api_client.put(
                    f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{mem_b}",
                    json={"content": {"kind": "constraint", "text": "This project requires Python 3.13."}},
                    headers={"If-Match": head_b.headers["ETag"]},
                )
                assert updated.status_code == 200, updated.text
                cmp_pinned = await browser.get(
                    "/dashboard/notes/compare",
                    params={
                        "scope": scope_a,
                        "left_artifact": mem_a,
                        "left_revision": "1",
                        "right_artifact": mem_b,
                        "right_revision": "1",
                    },
                )
                assert cmp_pinned.status_code == 200
                assert "3.12" in cmp_pinned.json()["right"]["text"]
                assert "3.13" not in cmp_pinned.json()["right"]["text"]

                for lang, badge, heading in (
                    ("en", "Historical revision", "Selected revision"),
                    ("zh", "历史版本", "所选修订"),
                ):
                    history = await browser.get(
                        "/dashboard/notes",
                        params={"scope": scope_a, "artifact": mem_b, "revision": "1", "lang": lang},
                    )
                    assert history.status_code == 200
                    assert badge in history.text
                    assert 'data-revision="1"' in history.text
                    assert f"<th>{heading}</th>" in history.text

                # 6. Unavailable revision returns 404 without substituting another revision.
                missing = await browser.get(
                    "/dashboard/notes/compare",
                    params={
                        "scope": scope_a,
                        "left_artifact": mem_a,
                        "left_revision": "1",
                        "right_artifact": mem_b,
                        "right_revision": "99",
                    },
                )
                assert missing.status_code == 404
                assert missing.json()["outcome"] == "unavailable"

                # 7. Failed search returns error distinct from empty.
                async def fail_search(self, method, path, payload=None, headers=None):
                    if path == "/v1/atomic-memory/search":
                        return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
                    return await original_send(self, method, path, payload, headers)

                monkeypatch.setattr(DashboardAPI, "send", fail_search)
                err = await browser.get(
                    "/dashboard/notes/similar",
                    params={"scope": scope_a, "artifact": mem_a, "revision": "1", "lang": "en"},
                )
                assert err.status_code == 502
                assert err.json()["outcome"] == "error"

                # 8. Content, tags, and lifecycle state remain unchanged.
                assert (await api_client.get(tags_path_a)).json()["tags"] == tags_before
                head_a = await api_client.get(f"/v1/scopes/{scope_a}/artifacts/atomic-memory/{mem_a}")
                assert head_a.json()["revision"] == 1
                assert head_a.json()["content"]["text"] == text_311

            # 9. Denied access returns 403.
            monkeypatch.setattr(DashboardAPI, "send", original_send)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "outsider"},
            ) as denied_browser:
                denied = await denied_browser.get(
                    "/dashboard/notes/similar",
                    params={"scope": scope_a, "artifact": mem_a, "revision": "1", "lang": "en"},
                )
                assert denied.status_code == 403

    asyncio.run(scenario())


def test_similar_memories_js_lazy_retry_scope_clear_and_late_response() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute similar-memories.js behavior checks")

    harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeNode(attrs = {}) {
  const listeners = new Map();
  const children = [];
  return {
    nodeType: 1,
    dataset: {...attrs},
    hidden: Boolean(attrs.hidden),
    disabled: Boolean(attrs.disabled),
    textContent: '',
    href: '',
    className: '',
    style: {},
    isConnected: true,
    children,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of listeners.get(event.type) || []) fn(event);
    },
    click() { this.dispatchEvent({type: 'click'}); },
    appendChild(child) { children.push(child); },
    replaceChildren(...nodes) { children.length = 0; children.push(...nodes); },
    contains(other) { return other === this || this._descendants?.includes(other); },
    _descendants: [],
    _selectors: {},
    querySelector(sel) { return this._selectors[sel] || null; },
  };
}

const findBtn = makeNode();
const retryBtn = makeNode({hidden: true});
const closeBtn = makeNode();
const truncated = makeNode({hidden: true});
const feedback = makeNode();
const list = makeNode();
const compareBox = makeNode({hidden: true});
const compareMeta = makeNode();
const compareStatus = makeNode();
const diffBody = makeNode();
const root = makeNode({
  scope: 'S1',
  artifact: 'A1',
  revision: '1',
  lang: 'en',
  loading: 'LOADING',
  empty: 'EMPTY',
  error: 'ERROR',
  denied: 'DENIED',
  unavailable: 'UNAVAILABLE',
  suggestionNote: 'SUGGESTIONS',
  compareBtn: 'COMPARE',
  openRevision: 'OPEN',
  identical: 'IDENTICAL',
  diffNote: 'DIFF_NOTE',
});
root._selectors = {
  '[data-similar-find]': findBtn,
  '[data-similar-retry]': retryBtn,
  '[data-similar-close]': closeBtn,
  '[data-similar-truncated]': truncated,
  '[data-similar-feedback]': feedback,
  '[data-similar-list]': list,
  '[data-similar-compare]': compareBox,
  '[data-similar-compare-meta]': compareMeta,
  '[data-similar-compare-status]': compareStatus,
  '[data-similar-diff-body]': diffBody,
};
root._descendants = [findBtn, retryBtn, closeBtn, list, compareBox];

const mobile = makeNode({...root.dataset});
for (const key of Object.keys(root._selectors)) mobile._selectors[key] = makeNode();
const mobileFind = mobile.querySelector('[data-similar-find]');
const docListeners = new Map();
const fetchQueue = [];
let fetchCalls = 0;

const document = {
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  dispatch(type, detail = {}) {
    for (const fn of docListeners.get(type) || []) fn({type, detail});
  },
  dispatchEvent(event) { this.dispatch(event.type); },
  querySelectorAll(sel) { return sel === '[data-similar-memories]' ? [root, mobile] : []; },
  createElement(tag) { return makeNode({tag}); },
};

const ctx = {
  document,
  location: {href: 'http://test/dashboard/notes?scope=S1'},
  URL,
  URLSearchParams,
  AbortController, Event, performance, setTimeout, clearTimeout,
  Map,
  String,
  fetch: (url, opts) => {
    fetchCalls += 1;
    const next = fetchQueue.shift();
    return typeof next === 'function' ? next(url, opts) : Promise.resolve(next);
  },
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  document.dispatch('DOMContentLoaded');
  assert.equal(fetchCalls, 0);

  // Failed search shows retry
  fetchQueue.push({ok: false, status: 502, json: async () => ({outcome: 'error'})});
  findBtn.click();
  await flush(); await flush();
  assert.equal(fetchCalls, 1);
  assert.equal(feedback.textContent, 'ERROR');
  assert.equal(retryBtn.hidden, false);

  // Retry succeeds and renders non-color compare button
  const suggestions = {
    ok: true,
    status: 200,
    json: async () => ({
      outcome: 'ok',
      query_truncated: true,
      suggestions: [{artifact_id: 'B1', revision: 1, kind: 'fact', text_preview: 'Python 3.12', detail_url: '/dashboard/notes?scope=S1&artifact=B1&revision=1#note-reading'}],
    }),
  };
  fetchQueue.push(suggestions);
  retryBtn.click();
  await flush(); await flush();
  assert.equal(fetchCalls, 2);
  assert.equal(truncated.hidden, false);
  assert.equal(list.children.length, 1);

  // A denial in the other responsive layout invalidates even a delayed comparison.
  const compare = (view = root) => {
    view.querySelector('[data-similar-list]').children[0].children[2].children[0].click();
  };
  const diff = {
    ok: true, status: 200, json: async () => ({
      left: {artifact_id: 'A1', revision: 1}, right: {artifact_id: 'B1', revision: 1},
      rows: [{marker: '+', left: '', right: 'after', ending: 'CRLF'}],
    }),
  };
  fetchQueue.push(diff);
  compare();
  await flush();
  assert.equal(diffBody.children.length, 1);
  assert.equal(diffBody.children[0].children[0].textContent, '+ CRLF');
  let finish;
  fetchQueue.push(() => new Promise(resolve => { finish = resolve; }));
  compare();
  fetchQueue.push({ok: false, status: 401});
  mobileFind.click();
  await flush();
  finish(diff);
  await flush();
  assert.equal(list.children.length, 0, 'denial must clear the other view');
  assert.equal(compareBox.hidden, true);
  assert.equal(diffBody.children.length, 0);
  assert.equal(compareMeta.textContent, '');
  assert.equal(feedback.textContent, 'DENIED');
  assert.equal(mobileFind.disabled, false);

  // Independent processing refresh denies access while a new search is pending.
  fetchQueue.push(() => new Promise(resolve => { finish = resolve; }));
  mobileFind.click();
  const processing = makeNode({url: '/dashboard/artifact-processing-status'});
  const refresh = makeNode();
  processing._selectors = {
    '[data-processing-feedback]': makeNode(),
    '[data-processing-result]': makeNode(),
    '[data-processing-refresh]': refresh,
  };
  processing.setAttribute = processing.removeAttribute = () => {};
  document.querySelectorAll = sel => sel === '[data-artifact-processing]' ? [processing] : [root, mobile];
  vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
  fetchQueue.push({ok: false, status: 404});
  document.dispatch('htmx:load');
  await flush();
  assert.equal(mobileFind.disabled, true, '404 is local to the processing panel');
  fetchQueue.push({ok: false, status: 403});
  refresh.click();
  await flush();
  finish({ok: true, status: 200, json: async () => ({suggestions: [{artifact_id: 'B2'}]})});
  await flush();
  assert.equal(mobile.querySelector('[data-similar-list]').children.length, 0);
  assert.equal(mobile.querySelector('[data-similar-feedback]').textContent, 'DENIED');
  assert.equal(mobileFind.disabled, false);

  // A processing refresh must clear populated comparisons in both layouts.
  for (const view of [root, mobile]) {
    fetchQueue.push(suggestions, diff);
    view.querySelector('[data-similar-find]').click();
    await flush();
    compare(view);
    await flush();
    assert.equal(view.querySelector('[data-similar-diff-body]').children.length, 1);
  }
  fetchQueue.push({ok: false, status: 401});
  refresh.click();
  await flush();
  function assertCleared() {
    for (const view of [root, mobile]) {
      assert.equal(view.querySelector('[data-similar-list]').children.length, 0);
      assert.equal(view.querySelector('[data-similar-diff-body]').children.length, 0);
      assert.equal(view.querySelector('[data-similar-compare]').hidden, true);
      assert.equal(view.querySelector('[data-similar-compare-meta]').textContent, '');
      assert.equal(view.querySelector('[data-similar-feedback]').textContent, 'DENIED');
    }
  }
  assertCleared();

  // The headers arrived before access loss, but neither JSON body was ready.
  for (const deny of [
    () => document.dispatch('htmx:responseError', {xhr: {status: 403}}),
    () => document.dispatch('powercontext:access-denied'),
  ]) {
    fetchQueue.push(suggestions);
    mobileFind.click();
    await flush();
    let finishSearch, finishCompare;
    fetchQueue.push(
      {...suggestions, json: () => new Promise(resolve => { finishSearch = resolve; })},
      {...diff, json: () => new Promise(resolve => { finishCompare = resolve; })},
    );
    findBtn.click();
    compare(mobile);
    await flush();
    deny();
    finishSearch(await suggestions.json());
    finishCompare(await diff.json());
    await flush();
    assertCleared();
  }

  // Late response ignored after Scope switch clears results
  let resolveLate;
  fetchQueue.push(() => new Promise(res => { resolveLate = res; }));
  findBtn.click();
  document.dispatch('htmx:beforeRequest', {
    target: root,
    pathInfo: {requestPath: '/dashboard/notes?scope=S2'},
  });
  assert.equal(list.children.length, 0);
  resolveLate({
    ok: true,
    status: 200,
    json: async () => ({outcome: 'ok', query_truncated: false, suggestions: [{artifact_id: 'STALE', revision: 1, kind: 'fact', text_preview: 'x', detail_url: '/x'}]}),
  });
  await flush(); await flush();
  assert.equal(list.children.length, 0);
  console.log('ALL_SIMILAR_MEMORIES_JS_ASSERTIONS_PASSED');
})().catch(err => { console.error(err); process.exit(1); });
"""

    processing = _SCRIPT_PATH.with_name("artifact-processing.js")
    result = subprocess.run(
        [node, "-e", harness, str(_SCRIPT_PATH), str(processing)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "ALL_SIMILAR_MEMORIES_JS_ASSERTIONS_PASSED" in result.stdout


@pytest.mark.parametrize("origin", ["notes", "topics"])
def test_picker_session_expiry_clears_similar_results_and_cancels_pending_note(
    dashboard: TestClient, origin: str
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Session expiry")["scope_id"]

    def remember(version: str) -> str:
        response = dashboard.post(
            "/v1/memory/remember",
            json={"scope_id": scope, "kind": "constraint", "text": f"This project requires Python {version}."},
        )
        assert response.status_code == 200
        return response.json()["records"][0]["artifact"]["artifact_id"]

    current = remember("3.11")
    other = remember("3.12")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page()
            _route_dashboard_browser(page, dashboard)
            links = page.locator("[data-similar-list] a")
            if origin == "notes":
                page.goto(f"http://testserver/dashboard/notes?scope={scope}&artifact={current}&revision=1&lang=en")
                for width in (390, 1440):
                    page.set_viewport_size({"width": width, "height": 1000})
                    page.locator("[data-similar-find]:visible").click()
                    page.locator("[data-similar-list]:visible button").first.click()
                    playwright.expect(page.locator("[data-similar-diff-body]:visible tr").first).to_be_visible()
                playwright.expect(links).to_have_count(2)
                navigate = page.locator(f'a.note-selector[href*="artifact={other}"]:visible').first
            else:
                page.goto(f"http://testserver/dashboard/topics?scope={scope}&lang=en")
                playwright.expect(page.locator("[data-similar-memories]")).to_have_count(0)
                navigate = page.locator('a.nav-link[href*="/dashboard/notes"]:visible').first

            # The old session has already authorized a note read, but the result is still in flight.
            original_url = page.url
            pending = []

            def capture_route(route) -> None:
                pending.append(route)

            page.route("**/dashboard/notes?*", capture_route)
            with page.expect_request("**/dashboard/notes?*") as read:
                navigate.click()
            response = dashboard.get(read.value.url)
            assert response.status_code == 200
            page.route("**/dashboard/scope-options?*query=expired*", lambda route: route.fulfill(status=401))
            with page.expect_event("requestfailed", predicate=lambda request: request == read.value, timeout=5000):
                page.locator(".scope-picker .ts-control").click()
                page.locator(".scope-picker .dropdown-input").fill("expired")
                playwright.expect(page.locator("[data-scope-error]")).to_be_visible()
                playwright.expect(links).to_have_count(0)
                playwright.expect(page.locator("[data-similar-diff-body] tr")).to_have_count(0)
                playwright.expect(page.locator("[data-similar-compare]:not([hidden])")).to_have_count(0)
                pending[0].fulfill(status=200, content_type="text/html", body=response.content)
            playwright.expect(page).to_have_url(original_url)
        finally:
            browser.close()
