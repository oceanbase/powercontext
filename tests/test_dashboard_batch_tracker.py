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

"""Tests for fixed-batch tracking in the Dashboard Atomic Memory processing panel."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.sources.journal import SourceCursor
from powercontext.server.app import create_app
from powercontext.server.dashboard.routes import router
from tests.builtin.test_processing_status import _runtime

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard/static/artifact-processing.js"
_LABELS_DIR = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard"


def test_atomic_memory_labels_include_batch_tracker_strings() -> None:
    en = json.loads((_LABELS_DIR / "labels.en.json").read_text(encoding="utf-8"))
    zh = json.loads((_LABELS_DIR / "labels.json").read_text(encoding="utf-8"))
    required = (
        "ps_batch_track",
        "ps_batch_reset",
        "ps_batch_cancel",
        "ps_batch_cursor",
        "ps_batch_target",
        "ps_batch_head",
        "ps_batch_state_tracking",
        "ps_batch_state_complete",
        "ps_batch_state_complete_newer",
        "ps_batch_last_known",
        "ps_batch_note",
    )
    for key in required:
        assert key in en and en[key].strip()
        assert key in zh and zh[key].strip()


def test_processing_panel_renders_batch_tracker_only_for_atomic_memory(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _runtime(tmp_path) as (runtime, scopes):
            app = create_app(application=runtime)
            app.include_router(router, prefix="/dashboard")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                notes_en = await client.get("/dashboard/notes", params={"scope": scopes[0], "lang": "en"})
                assert notes_en.status_code == 200
                assert "data-batch-tracker" in notes_en.text
                assert "Track up to here" in notes_en.text
                assert "Reset" in notes_en.text
                assert "Cancel" in notes_en.text

                notes_zh = await client.get("/dashboard/notes", params={"scope": scopes[0], "lang": "zh"})
                assert notes_zh.status_code == 200
                assert "追踪到此处" in notes_zh.text

                topics = await client.get("/dashboard/topics", params={"scope": scopes[0], "lang": "en"})
                assert topics.status_code == 200
                assert "data-batch-tracker" not in topics.text

    asyncio.run(scenario())


def test_processing_snapshot_exposes_progress_attributes_and_hides_inconsistent_positions(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _runtime(tmp_path) as (runtime, scopes):
            app = create_app(application=runtime)
            app.include_router(router, prefix="/dashboard")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                valid = await client.get(
                    "/dashboard/artifact-processing-status",
                    params={"scope": scopes[0], "family": "atomic-memory", "lang": "en"},
                )
                assert valid.status_code == 200
                assert 'data-progress-availability="available"' in valid.text
                assert 'data-source-cursor="0"' in valid.text
                assert 'data-source-head="0"' in valid.text

            async with runtime.primary_database.transaction() as connection:
                await SourceCursorRepository().save(
                    connection,
                    scopes[0],
                    FAMILY_BINDINGS["memory"],
                    SourceCursor(sequence=5),
                    expected_generation=None,
                )
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                invalid = await client.get(
                    "/dashboard/artifact-processing-status",
                    params={"scope": scopes[0], "family": "atomic-memory", "lang": "en"},
                )
                assert invalid.status_code == 200
                assert 'data-progress-availability="unavailable"' in invalid.text
                assert "data-source-cursor=" not in invalid.text
                assert "data-source-head=" not in invalid.text

    asyncio.run(scenario())


def test_batch_tracker_js_state_machine_behaviors() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute artifact-processing.js behavior checks")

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
    attributes: new Map(),
    hidden: Boolean(attrs.hidden),
    disabled: Boolean(attrs.disabled),
    textContent: '',
    isConnected: true,
    innerHTML: '',
    get childElementCount() { return children.length; },
    setAttribute(k, v) { this.attributes.set(k, String(v)); },
    getAttribute(k) { return this.attributes.get(k) ?? null; },
    hasAttribute(k) { return this.attributes.has(k); },
    removeAttribute(k) { this.attributes.delete(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of listeners.get(event.type) || []) fn(event);
    },
    click() { this.dispatchEvent({type: 'click'}); },
    replaceChildren(...nodes) { children.length = 0; children.push(...nodes); },
    contains(other) { return other === this || this._descendants?.includes(other); },
    focus() {},
    _descendants: [],
    _selectors: {},
    querySelector(sel) { return this._selectors[sel] || null; },
    querySelectorAll(sel) { return this._all?.[sel] || []; },
  };
}

function makePanel(scope) {
  const trackBtn = makeNode({disabled: true});
  const resetBtn = makeNode({hidden: true, disabled: true});
  const cancelBtn = makeNode({hidden: true});
  const statusBox = makeNode({hidden: true});
  const cursorNode = makeNode();
  const targetNode = makeNode();
  const headNode = makeNode();
  const stateNode = makeNode();
  const lastKnownNode = makeNode({hidden: true});
  const tracker = makeNode({
    stateTracking: 'TRACKING',
    stateComplete: 'COMPLETE',
    stateCompleteNewer: 'COMPLETE_NEWER',
    stateLastKnown: 'LAST_KNOWN',
  });
  tracker._selectors = {
    '[data-batch-track]': trackBtn,
    '[data-batch-reset]': resetBtn,
    '[data-batch-cancel]': cancelBtn,
    '[data-batch-status]': statusBox,
    '[data-batch-cursor]': cursorNode,
    '[data-batch-target]': targetNode,
    '[data-batch-head]': headNode,
    '[data-batch-state]': stateNode,
    '[data-batch-last-known]': lastKnownNode,
  };
  const refreshBtn = makeNode();
  const feedback = makeNode();
  const result = makeNode();
  const root = makeNode({
    scope,
    family: 'atomic-memory',
    url: `/dashboard/artifact-processing-status?scope=${scope}&family=atomic-memory`,
    error: 'ERR',
    denied: 'DENIED',
    stale: 'STALE',
    previous: 'PREV',
  });
  root._selectors = {
    '[data-batch-tracker]': tracker,
    '[data-processing-refresh]': refreshBtn,
    '[data-processing-feedback]': feedback,
    '[data-processing-result]': result,
    '[data-processing-details]': makeNode(),
    '[data-processing-drawer]': makeNode(),
    '[data-processing-snapshot]': null,
  };
  root._descendants = [tracker, refreshBtn, feedback, result];
  return {root, tracker, trackBtn, resetBtn, cancelBtn, statusBox, cursorNode, targetNode, headNode, stateNode, lastKnownNode, refreshBtn, feedback, result};
}

function makeSnapshotHtml(scope, availability, cursor, head, extra = '') {
  return JSON.stringify({scope, availability, cursor, head, extra});
}

function loadContext(panels, fetchImpl) {
  const docListeners = new Map();
  const document = {
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatchEvent(event) { this.dispatch(event.type, event.detail); },
    dispatch(type, detail = {}) {
      for (const fn of docListeners.get(type) || []) fn({type, detail});
    },
    querySelectorAll(sel) {
      return sel === '[data-artifact-processing]' ? panels.map(p => p.root) : [];
    },
    createElement(tag) {
      assert.equal(tag, 'template');
      let parsed = null;
      return {
        set innerHTML(val) { parsed = JSON.parse(val); },
        get content() {
          const snapshot = {
            dataset: {
              scope: parsed.scope,
              family: 'atomic-memory',
              progressAvailability: parsed.availability,
              ...(parsed.cursor !== undefined ? {sourceCursor: String(parsed.cursor)} : {}),
              ...(parsed.head !== undefined ? {sourceHead: String(parsed.head)} : {}),
            },
            extra: parsed.extra,
          };
          return {
            querySelector(sel) { return sel === '[data-processing-snapshot]' ? snapshot : null; },
          };
        },
      };
    },
  };
  const ctx = {
    document,
    location: {href: 'http://test/dashboard/notes', pathname: '/dashboard/notes'},
    URL,
    AbortController,
    Event,
    Map,
    WeakMap,
    Set,
    Number,
    String,
    Date,
    performance: {now: () => 0},
    setTimeout: () => 1,
    clearTimeout: () => {},
    tabler: {Offcanvas: {getInstance: () => null, getOrCreateInstance: () => ({show() {}, hide() {}, dispose() {}})}},
    fetch: fetchImpl,
  };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
  return {document};
}

const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  // 1. Two independent tabs/panels + 40/60 -> 50/70 -> 60/70 -> Reset 70 -> caught-up start
  const tab1 = makePanel('S1');
  const tab2 = makePanel('S1');
  const queue = [];
  const {document} = loadContext([tab1, tab2], (url) => {
    const next = queue.shift();
    if (typeof next === 'function') return next(url);
    return Promise.resolve(next);
  });

  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 40, 60)});
  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 10, 20)});
  document.dispatch('DOMContentLoaded');
  await flush(); await flush();

  tab1.trackBtn.click();
  assert.equal(tab1.cursorNode.textContent, '40');
  assert.equal(tab1.targetNode.textContent, '60');
  assert.equal(tab1.headNode.textContent, '60');
  assert.equal(tab1.stateNode.textContent, 'TRACKING');

  // Tab 2 tracks independently
  tab2.trackBtn.click();
  assert.equal(tab2.targetNode.textContent, '20');

  // Refresh tab 1 -> 50/70 (target stays 60)
  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 50, 70, 'retry_wait')});
  tab1.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab1.cursorNode.textContent, '50');
  assert.equal(tab1.targetNode.textContent, '60');
  assert.equal(tab1.headNode.textContent, '70');
  assert.equal(tab1.stateNode.textContent, 'TRACKING');
  assert.equal(tab1.lastKnownNode.hidden, true);
  assert.equal(tab2.targetNode.textContent, '20');

  // Refresh tab 1 -> 60/70 (complete + newer inputs arrived)
  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 60, 70)});
  tab1.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab1.cursorNode.textContent, '60');
  assert.equal(tab1.targetNode.textContent, '60');
  assert.equal(tab1.headNode.textContent, '70');
  assert.equal(tab1.stateNode.textContent, 'COMPLETE_NEWER');

  // Reset moves target to latest valid head (70)
  tab1.resetBtn.click();
  assert.equal(tab1.targetNode.textContent, '70');
  assert.equal(tab1.stateNode.textContent, 'TRACKING');

  // Failed refresh marks retained values as last known, never triggers completion
  queue.push({ok: false, status: 500, text: async () => ''});
  tab1.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab1.cursorNode.textContent, '60');
  assert.equal(tab1.targetNode.textContent, '70');
  assert.equal(tab1.headNode.textContent, '70');
  assert.equal(tab1.stateNode.textContent, 'TRACKING');
  assert.equal(tab1.lastKnownNode.hidden, false);
  assert.equal(tab1.lastKnownNode.textContent, 'LAST_KNOWN');
  assert.equal(tab1.feedback.textContent, 'ERR PREV');

  // Inconsistent progress (cursor > head) keeps last known and does not complete
  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 80, 70)});
  tab1.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab1.cursorNode.textContent, '60');
  assert.equal(tab1.stateNode.textContent, 'TRACKING');
  assert.equal(tab1.lastKnownNode.hidden, false);

  // Recovery completes at 70/70
  queue.push({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 70, 70)});
  tab1.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab1.lastKnownNode.hidden, true);
  assert.equal(tab1.stateNode.textContent, 'COMPLETE');

  // Cancel restores panel; late response does not restart tracking
  let resolveLate;
  queue.push(() => new Promise(res => { resolveLate = res; }));
  tab1.refreshBtn.click();
  tab1.cancelBtn.click();
  assert.equal(tab1.statusBox.hidden, true);
  resolveLate({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 75, 75)});
  await flush(); await flush();
  assert.equal(tab1.statusBox.hidden, true);

  // Start when already caught up shows completion immediately
  tab1.trackBtn.click();
  assert.equal(tab1.statusBox.hidden, false);
  assert.equal(tab1.stateNode.textContent, 'COMPLETE');

  // Scope switch clears target and ignores late response
  let resolveStaleScope;
  queue.push(() => new Promise(res => { resolveStaleScope = res; }));
  tab1.refreshBtn.click();
  document.dispatch('htmx:beforeRequest', {
    target: tab1.root,
    pathInfo: {requestPath: '/dashboard/notes?scope=S2'},
    xhr: {},
  });
  assert.equal(tab1.statusBox.hidden, true);
  resolveStaleScope({ok: true, status: 200, text: async () => makeSnapshotHtml('S1', 'available', 90, 90)});
  await flush(); await flush();
  assert.equal(tab1.statusBox.hidden, true);

  // Access loss clears progress and target
  tab2.refreshBtn.disabled = false;
  queue.push({ok: false, status: 403, text: async () => ''});
  tab2.refreshBtn.click();
  await flush(); await flush();
  assert.equal(tab2.statusBox.hidden, true);
  assert.equal(tab2.trackBtn.disabled, true);
  assert.equal(tab2.feedback.textContent, 'DENIED');
  // A failed read before Track or followed by Cancel cannot produce a new completion.
  const first = makePanel('S1');
  const panels = [first];
  const ok = (cursor, head, scope = 'S1') => ({
    ok: true, status: 200, text: async () => makeSnapshotHtml(scope, 'available', cursor, head),
  });
  const reads = [ok(60, 60), {ok: false, status: 503}, ok(40, 60), {ok: false, status: 503}, ok(40, 60)];
  const page = loadContext(panels, async () => reads.shift()).document;
  page.dispatch('DOMContentLoaded');
  await flush();
  first.refreshBtn.click();
  await flush();
  assert.equal(first.trackBtn.disabled, true, 'failed refresh must block Track');
  first.trackBtn.click();
  assert.equal(first.statusBox.hidden, true);
  first.refreshBtn.click();
  await flush();
  first.trackBtn.click();
  first.refreshBtn.click();
  await flush();
  assert.equal(first.resetBtn.disabled, true);
  first.cancelBtn.click();
  assert.equal(first.trackBtn.disabled, true);
  first.refreshBtn.click();
  await flush();
  assert.equal(first.trackBtn.disabled, false);
  first.trackBtn.click();

  // Both record selection and list filters use outerHTML swaps with HTMX history cleanup.
  function swap(scope, id = 'notes-browser', query = '', status = 200) {
    const previous = panels[0];
    const target = {id, contains: el => el === previous.root};
    const xhr = {status};
    const pathInfo = {finalRequestPath: '/dashboard/notes?scope=' + scope + query};
    if (query) page.dispatch('htmx:beforeRequest', {xhr, target, pathInfo});
    page.dispatch('htmx:beforeSwap', {xhr, target, shouldSwap: true});
    page.dispatch('htmx:beforeHistorySave');
    page.dispatch('htmx:beforeCleanupElement', {elt: target});
    previous.root.isConnected = false;
    const next = panels[0] = makePanel(scope);
    const elt = {id, contains: el => el === next.root};
    page.dispatch('htmx:afterSwap', {xhr, elt});
    page.dispatch('htmx:load');
    return next;
  }
  reads.push(ok(50, 70));
  const same = swap('S1');
  assert.equal(same.targetNode.textContent, '60', 'target must survive same-Scope selection');
  assert.equal(same.resetBtn.disabled, true);
  await flush();
  assert.equal(same.cursorNode.textContent, '50');
  assert.equal(same.headNode.textContent, '70');
  assert.equal(same.targetNode.textContent, '60');
  assert.equal(same.stateNode.textContent, 'TRACKING');
  reads.push(ok(60, 75));
  const search = swap('S1', 'workspace', '&q=python');
  assert.equal(search.targetNode.textContent, '60', 'search must keep the fixed target');
  assert.equal(search.cursorNode.textContent, '—');
  assert.equal(search.headNode.textContent, '—');
  assert.equal(search.resetBtn.disabled, true);
  await flush();
  assert.equal(search.cursorNode.textContent, '60');
  assert.equal(search.headNode.textContent, '75');
  assert.equal(search.targetNode.textContent, '60');
  assert.equal(search.stateNode.textContent, 'COMPLETE_NEWER');

  reads.push(ok(65, 80));
  const forgotten = swap('S1', 'workspace', '&note_state=forgotten');
  assert.equal(forgotten.stateNode.textContent, 'TRACKING', 'do not carry over completion');
  await flush();
  assert.equal(forgotten.targetNode.textContent, '60');
  assert.equal(forgotten.cursorNode.textContent, '65');
  assert.equal(forgotten.headNode.textContent, '80');
  reads.push(ok(80, 80, 'S2'));
  const other = swap('S2');
  await flush();
  assert.equal(other.statusBox.hidden, true);
  other.trackBtn.click();
  reads.push({ok: false, status: 401});
  other.refreshBtn.click();
  await flush();
  reads.push(ok(85, 90, 'S2'));
  const restored = swap('S2');
  await flush();
  assert.equal(restored.statusBox.hidden, true);
  restored.trackBtn.click();
  assert.equal(restored.statusBox.hidden, false);
  // Session expiry elsewhere must invalidate even a response whose headers have arrived.
  let finishBody;
  reads.push({ok: true, status: 200, text: () => new Promise(resolve => { finishBody = resolve; })});
  restored.refreshBtn.click();
  await flush();
  page.dispatchEvent(new Event('powercontext:access-denied'));
  finishBody(makeSnapshotHtml('S2', 'available', 90, 95));
  await flush();
  assert.equal(restored.statusBox.hidden, true);
  assert.equal(restored.feedback.textContent, 'DENIED');
  assert.equal(restored.result.childElementCount, 0);
  assert.equal(restored.targetNode.textContent, '');
  assert.equal(restored.trackBtn.disabled, true);
  assert.equal(restored.refreshBtn.disabled, false);
  reads.push(ok(85, 90, 'S2'));
  restored.refreshBtn.click();
  await flush();
  assert.equal(restored.statusBox.hidden, true);
  restored.trackBtn.click();
  assert.equal(restored.targetNode.textContent, '90');

  reads.push(ok(90, 95, 'S2'));
  const denied = swap('S2', 'workspace', '&q=private', 403);
  await flush();
  assert.equal(denied.statusBox.hidden, true, 'a denied workspace swap must clear tracking');
  console.log('ALL_BATCH_TRACKER_JS_ASSERTIONS_PASSED');
})().catch(err => { console.error(err); process.exit(1); });
"""

    result = subprocess.run([node, "-e", harness, str(_SCRIPT_PATH)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "ALL_BATCH_TRACKER_JS_ASSERTIONS_PASSED" in result.stdout
