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

"""End-to-end and JS behavior tests for Dashboard Context Preview (#3607)."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.context_preview import (
    _build_preview_result,
    _is_context_assembly_entry_limit,
)
from powercontext.server.dashboard.routes import router as dashboard_router
from tests.e2e.test_access_control_regressions import _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

_ORIGIN = "http://test"
_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard/static/context-preview.js"


def test_context_preview_end_to_end_budgets_permissions_and_receipt_fallback(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, api_client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            api_client.headers["Authorization"] = "Bearer admin"
            scope_id = await _scope(api_client)

            # Seed two memories of different lengths for the release question.
            long_body = (
                "Release steps for this project: verify CI checks, tag the release candidate, "
                "update release notes, run database backup checks, execute canary rollout, "
                "and monitor error budgets before promoting traffic to 100%. " * 8
            )
            short_body = "Rollback convention: revert the release tag and restore the previous deployment image."
            r1 = await api_client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "procedure", "text": long_body},
            )
            r2 = await api_client.post(
                "/v1/memory/remember",
                json={"scope_id": scope_id, "kind": "convention", "text": short_body},
            )
            assert r1.status_code == 200 and r2.status_code == 200

            prepare_calls: list[dict[str, object]] = []
            original_send = DashboardAPI.send

            async def spy_send(self, method, path, payload=None, headers=None):
                if method == "POST" and path == "/v1/context/prepare":
                    assert isinstance(payload, dict)
                    prepare_calls.append(payload)
                return await original_send(self, method, path, payload, headers)

            monkeypatch.setattr(DashboardAPI, "send", spy_send)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                # 1. Opening the page sends ZERO prepare calls.
                page_en = await browser.get("/dashboard/context-preview", params={"scope": scope_id, "lang": "en"})
                assert page_en.status_code == 200
                assert "data-context-preview" in page_en.text
                assert 'data-preview-form hx-boost="false"' in page_en.text
                assert "may run retrieval" in page_en.text
                assert prepare_calls == []

                page_zh = await browser.get("/dashboard/context-preview", params={"scope": scope_id, "lang": "zh"})
                assert page_zh.status_code == 200
                assert "上下文预览" in page_zh.text
                assert prepare_calls == []

                # 2. Cross-origin POST is rejected with 403 and sends no prepare call.
                csrf = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release?",
                        "families": ["memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": "http://evil.example"},
                )
                assert csrf.status_code == 403
                assert prepare_calls == []

                # 3. Validation errors reject before calling prepare.
                for bad_payload in (
                    {"scope_id": scope_id, "query": "   ", "families": ["memory"], "max_bytes": 4096},
                    {"scope_id": scope_id, "query": "How do we release?", "families": [], "max_bytes": 4096},
                    {"scope_id": scope_id, "query": "How do we release?", "families": ["memory"], "max_bytes": 511},
                    {"scope_id": scope_id, "query": "How do we release?", "families": ["memory"], "max_bytes": 32769},
                ):
                    bad = await browser.post(
                        "/dashboard/context-preview",
                        json=bad_payload,
                        headers={"Origin": _ORIGIN},
                    )
                    assert bad.status_code == 422
                assert prepare_calls == []

                # 4. 4,096 B vs 512 B for the same release question.
                res_4096 = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release this project?",
                        "families": ["topic-memory", "memory", "experience", "profile"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert res_4096.status_code == 200, res_4096.text
                data_4096 = res_4096.json()
                assert len(prepare_calls) == 1
                assert prepare_calls[0]["include_receipt"] is True
                assert prepare_calls[0]["assembly"] == {
                    "sections": [
                        {"family": "memory", "limit": 1},
                        {"family": "experience", "limit": 1},
                        {"family": "profile", "limit": 1},
                        {"family": "topic-memory", "limit": 1},
                    ]
                }
                assert data_4096["outcome"] == "ready"
                assert data_4096["receipt_available"] is True
                assert data_4096["content_bytes"] == len(data_4096["content"].encode("utf-8"))
                assert data_4096["requested_max_bytes"] == 4096
                assert any(item["kind"] == "atomic-memory" for item in data_4096["selected"])

                res_512 = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release this project?",
                        "families": ["memory", "experience", "profile", "topic-memory"],
                        "max_bytes": 512,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert res_512.status_code == 200, res_512.text
                data_512 = res_512.json()
                assert len(prepare_calls) == 2
                assert data_512["requested_max_bytes"] == 512
                assert data_512["content_bytes"] <= 512
                assert data_512["outcome"] in {"ready", "empty"}

                # 5. Core's actionable entry-limit envelope is mapped to a focused 422.
                async def entry_limit(self, method, path, payload=None, headers=None):
                    if method == "POST" and path == "/v1/context/prepare":
                        assert isinstance(payload, dict)
                        sections = payload.get("assembly", {}).get("sections", [])
                        if len(sections) == 4:
                            return httpx.Response(
                                422,
                                json={"error": {"details": {"reason": "context-assembly-entry-limit"}}},
                            )
                    return await original_send(self, method, path, payload, headers)

                monkeypatch.setattr(DashboardAPI, "send", entry_limit)
                limit = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release this project?",
                        "families": ["memory", "experience", "profile", "topic-memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert limit.status_code == 422
                assert limit.json() == {
                    "outcome": "validation_error",
                    "field": "families",
                    "code": "context_assembly_entry_limit",
                }

                memory_only = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release this project?",
                        "families": ["memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert memory_only.status_code == 200, memory_only.text

                # 6. Missing receipt still returns exact content without assuming omissions.
                async def drop_receipt(self, method, path, payload=None, headers=None):
                    response = await original_send(self, method, path, payload, headers)
                    if method == "POST" and path == "/v1/context/prepare" and response.status_code == 200:
                        body = response.json()
                        body.pop("receipt", None)
                        return httpx.Response(200, json=body)
                    return response

                monkeypatch.setattr(DashboardAPI, "send", drop_receipt)
                no_rcpt = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release this project?",
                        "families": ["memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert no_rcpt.status_code == 200
                data_no_rcpt = no_rcpt.json()
                assert data_no_rcpt["outcome"] == "ready"
                assert data_no_rcpt["receipt_available"] is False
                assert data_no_rcpt["omitted"] == []
                assert isinstance(data_no_rcpt["content"], str) and data_no_rcpt["content"]

                # 7. Service failure returns error distinct from empty.
                async def fail_prepare(self, method, path, payload=None, headers=None):
                    if method == "POST" and path == "/v1/context/prepare":
                        return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
                    return await original_send(self, method, path, payload, headers)

                monkeypatch.setattr(DashboardAPI, "send", fail_prepare)
                err = await browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release?",
                        "families": ["memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert err.status_code == 502
                assert err.json()["outcome"] == "error"

            # 7. Access denied is distinguished from empty and service error.
            monkeypatch.setattr(DashboardAPI, "send", original_send)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "outsider"},
            ) as denied_browser:
                denied = await denied_browser.post(
                    "/dashboard/context-preview",
                    json={
                        "scope_id": scope_id,
                        "query": "How do we release?",
                        "families": ["memory"],
                        "max_bytes": 4096,
                    },
                    headers={"Origin": _ORIGIN},
                )
                assert denied.status_code == 403
                assert denied.json()["outcome"] == "denied"

    asyncio.run(scenario())


def test_empty_reason_classification_rules() -> None:
    budget_empty = _build_preview_result(
        {
            "status": "empty",
            "content": None,
            "content_bytes": 0,
            "receipt": {
                "selected": [],
                "omitted": [{"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 1}],
                "retrieval": {
                    "searches": [
                        {
                            "round": 0,
                            "family": "atomic-memory",
                            "outcome": "completed",
                            "fallback_reason": "none",
                            "count": 1,
                        }
                    ]
                },
            },
        },
        requested_max_bytes=512,
        requested_families=["memory"],
    )
    assert budget_empty["empty_reason"] == "budget_omitted"

    no_matches = _build_preview_result(
        {
            "status": "empty",
            "content": None,
            "content_bytes": 0,
            "receipt": {
                "selected": [],
                "omitted": [],
                "retrieval": {
                    "searches": [
                        {
                            "round": 0,
                            "family": "atomic-memory",
                            "outcome": "completed",
                            "fallback_reason": "none",
                            "count": 1,
                        }
                    ]
                },
            },
        },
        requested_max_bytes=4096,
        requested_families=["memory"],
    )
    assert no_matches["empty_reason"] == "no_matches"

    unknown_empty = _build_preview_result(
        {"status": "empty", "content": None, "content_bytes": 0},
        requested_max_bytes=4096,
        requested_families=["memory"],
    )
    assert unknown_empty["empty_reason"] == "unknown"


def test_context_preview_js_copy_stale_scope_and_late_response() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute context-preview.js behavior checks")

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
    checked: attrs.checked ?? true,
    value: attrs.value ?? '',
    textContent: '',
    isConnected: true,
    children,
    setAttribute() {},
    removeAttribute() {},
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

const form = makeNode();
const query = makeNode({value: ''});
const budget = makeNode({value: '4096'});
const famMem = makeNode({checked: true});
const famExp = makeNode({checked: false});
const famProf = makeNode({checked: false});
const famTopic = makeNode({checked: false});
const validation = makeNode({hidden: true});
const submitBtn = makeNode();
const errorBox = makeNode({hidden: true});
const resultBox = makeNode({hidden: true});
const staleBox = makeNode({hidden: true});
const bytesNode = makeNode();
const copyBtn = makeNode({hidden: true});
const copyStatus = makeNode();
const emptyBox = makeNode({hidden: true});
const contentNode = makeNode();
const noReceiptBox = makeNode({hidden: true});
const receiptPanel = makeNode({hidden: true});
const selectedBody = makeNode();
const omittedBody = makeNode();

const root = makeNode({
  scope: 'S1',
  defaultBudget: '4096',
  errBlankQuery: 'BLANK',
  errNoFamily: 'NO_FAMILY',
  errInvalidBudget: 'BAD_BUDGET',
  errDenied: 'DENIED',
  errFailed: 'FAILED',
  emptyBudget: 'EMPTY_BUDGET',
  emptyNoMatches: 'EMPTY_NO_MATCHES',
  emptyOmitted: 'EMPTY_OMITTED',
  emptyUnknown: 'EMPTY_UNKNOWN',
  copied: 'COPIED',
  copyFailed: 'COPY_FAILED',
  yes: 'Yes',
  no: 'No',
});
root._selectors = {
  '[data-preview-form]': form,
  '[data-preview-query]': query,
  '[data-preview-budget]': budget,
  '[data-preview-family="memory"]': famMem,
  '[data-preview-family="experience"]': famExp,
  '[data-preview-family="profile"]': famProf,
  '[data-preview-family="topic-memory"]': famTopic,
  '[data-preview-validation]': validation,
  '[data-preview-submit]': submitBtn,
  '[data-preview-error-box]': errorBox,
  '[data-preview-result]': resultBox,
  '[data-preview-stale]': staleBox,
  '[data-preview-bytes]': bytesNode,
  '[data-preview-copy]': copyBtn,
  '[data-preview-copy-status]': copyStatus,
  '[data-preview-empty]': emptyBox,
  '[data-preview-content]': contentNode,
  '[data-preview-no-receipt]': noReceiptBox,
  '[data-preview-receipt-panel]': receiptPanel,
  '[data-preview-selected-body]': selectedBody,
  '[data-preview-omitted-body]': omittedBody,
};
root._descendants = [form, query, budget];

const picker = makeNode({value: 'S1'});
const docListeners = new Map();
const fetchQueue = [];
let fetchCalls = 0;
let copiedText = null;

const document = {
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  dispatch(type, detail = {}) {
    for (const fn of docListeners.get(type) || []) fn({type, detail});
  },
  querySelector(sel) { return sel === '#scope' ? picker : null; },
  querySelectorAll(sel) { return sel === '[data-context-preview]' ? [root] : []; },
  createElement(tag) { return makeNode({tag}); },
};

const ctx = {
  document,
  location: {href: 'http://test/dashboard/context-preview?scope=S1'},
  URL,
  AbortController,
  Map,
  Number,
  String,
  JSON,
  navigator: {clipboard: {writeText: async (text) => { copiedText = text; }}},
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

  // Blank query validation triggers no fetch
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  assert.equal(fetchCalls, 0);
  assert.equal(validation.hidden, false);
  assert.equal(validation.textContent, 'BLANK');

  // The visible picker may already have changed while its navigation is pending.
  picker.value = 'S2';
  query.value = 'Other scope question';
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  assert.equal(fetchCalls, 0);
  assert.equal(validation.hidden, false);
  picker.value = 'S1';

  // Exact copy preserves whitespace and Unicode even without receipt
  const exact = '  发布步骤: 先验证再发布。\n';
  query.value = 'How do we release?';
  fetchQueue.push({
    ok: true,
    status: 200,
    json: async () => ({
      outcome: 'ready',
      content: exact,
      content_bytes: Buffer.byteLength(exact, 'utf8'),
      requested_max_bytes: 4096,
      receipt_available: false,
      selected: [],
      omitted: [],
    }),
  });
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  await flush(); await flush();
  assert.equal(fetchCalls, 1);
  assert.equal(contentNode.textContent, exact);
  assert.equal(noReceiptBox.hidden, false);
  assert.equal(receiptPanel.hidden, true);
  copyBtn.click();
  await flush();
  assert.equal(copiedText, exact);
  assert.equal(copyStatus.textContent, 'COPIED');

  // Input change marks result stale
  query.dispatchEvent({type: 'input'});
  assert.equal(staleBox.hidden, false);

  // Edits invalidate a pending request even if the transport ignores abort.
  let finishOld;
  let oldSignal;
  fetchQueue.push((url, opts) => new Promise(resolve => {
    oldSignal = opts.signal;
    finishOld = resolve;
  }));
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  assert.equal(submitBtn.disabled, true);
  query.value = 'Edited question';
  query.dispatchEvent({type: 'input'});
  assert.equal(oldSignal.aborted, true);
  assert.equal(submitBtn.disabled, false);
  finishOld({ok: true, status: 200, json: async () => ({
    outcome: 'ready', content: 'OLD ANSWER', content_bytes: 10, requested_max_bytes: 4096
  })});
  await flush(); await flush();
  assert.equal(query.value, 'Edited question');
  assert.equal(staleBox.hidden, false);
  assert.equal(contentNode.textContent, exact);

  // A session error in the picker invalidates both the prior copy and the response being decoded.
  let finishJson;
  fetchQueue.push({ok: true, status: 200, json: () => new Promise(resolve => { finishJson = resolve; })});
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  await flush();
  document.dispatch('powercontext:access-denied');
  finishJson({outcome: 'ready', content: 'LATE', receipt_available: true, selected: [{kind: 'fact'}]});
  await flush();
  assert.equal(submitBtn.disabled, false);
  assert.equal(contentNode.textContent, '');
  assert.equal(copyBtn.hidden, true);
  assert.equal(selectedBody.children.length, 0);
  assert.equal(errorBox.textContent, 'DENIED');
  copiedText = null;
  copyBtn.click();
  await flush();
  assert.equal(copiedText, null);

  // Late response ignored after Scope change clears inputs and results
  let resolveLate;
  fetchQueue.push(() => new Promise(res => { resolveLate = res; }));
  form.dispatchEvent({type: 'submit', preventDefault() {}});
  document.dispatch('htmx:beforeRequest', {
    target: root,
    pathInfo: {requestPath: '/dashboard/context-preview?scope=S2'},
  });
  assert.equal(query.value, '');
  assert.equal(resultBox.hidden, true);
  resolveLate({
    ok: true,
    status: 200,
    json: async () => ({
      outcome: 'ready',
      content: 'STALE_SCOPE_DATA',
      content_bytes: 16,
      requested_max_bytes: 4096,
      receipt_available: false,
      selected: [],
      omitted: [],
    }),
  });
  await flush(); await flush();
  assert.equal(resultBox.hidden, true);
  assert.equal(contentNode.textContent, '');
  console.log('ALL_CONTEXT_PREVIEW_JS_ASSERTIONS_PASSED');
})().catch(err => { console.error(err); process.exit(1); });
"""

    result = subprocess.run([node, "-e", harness, str(_SCRIPT_PATH)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "ALL_CONTEXT_PREVIEW_JS_ASSERTIONS_PASSED" in result.stdout


def test_context_preview_preserves_actionable_assembly_limit_and_scope_guard() -> None:
    source = Path("src/powercontext/server/dashboard/context_preview.py").read_text(encoding="utf-8")
    assert "_is_context_assembly_entry_limit" in source
    assert "context_assembly_entry_limit" in source
    script = Path("src/powercontext/server/dashboard/static/context-preview.js").read_text(encoding="utf-8")
    assert "scopePicker.value !== root.dataset.scope" in script
    assert "data-err-assembly-limit" in Path(
        "src/powercontext/server/dashboard/templates/context-preview.html"
    ).read_text(encoding="utf-8")


def test_preview_clears_content_and_copy_on_picker_session_expiry(dashboard: TestClient) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Session expiry")["scope_id"]
    response = dashboard.post(
        "/v1/memory/remember",
        json={"scope_id": scope, "kind": "constraint", "text": "This project requires Python 3.11."},
    )
    assert response.status_code == 200
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            _route_dashboard_browser(page, dashboard)
            page.goto(f"http://testserver/dashboard/context-preview?scope={scope}&lang=en")
            page.locator("[data-preview-query]").fill("Python 3.11")
            page.locator("[data-preview-submit]").click()
            copy = page.locator("[data-preview-copy]")
            playwright.expect(copy).to_be_visible()
            page.route("**/dashboard/scope-options?*query=expired*", lambda route: route.fulfill(status=401))
            page.locator(".scope-picker .ts-control").click()
            page.locator(".scope-picker .dropdown-input").fill("expired")
            playwright.expect(copy).to_be_hidden()
            playwright.expect(page.locator("[data-preview-content]")).to_be_empty()
            playwright.expect(page.locator("[data-preview-selected-body] tr")).to_have_count(0)
            playwright.expect(page.locator("[data-preview-error-box]")).to_be_visible()
        finally:
            browser.close()


def test_context_assembly_entry_limit_accepts_core_error_envelope() -> None:
    assert _is_context_assembly_entry_limit(
        httpx.Response(422, json={"error": {"details": {"reason": "context-assembly-entry-limit"}}})
    )
    assert _is_context_assembly_entry_limit(
        httpx.Response(422, json={"details": {"reason": "context-assembly-entry-limit"}})
    )
    assert _is_context_assembly_entry_limit(
        httpx.Response(422, json={"reason": "context-assembly-entry-limit"})
    )
    assert not _is_context_assembly_entry_limit(
        httpx.Response(422, json={"error": {"details": {"reason": "other"}}})
    )
