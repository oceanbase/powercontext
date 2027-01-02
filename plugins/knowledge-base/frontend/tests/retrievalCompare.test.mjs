/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  COMPARE_LIMIT,
  COMPARE_MODES,
  analyzeComparison,
  buildScopeKey,
  canRunComparison,
  createCompareController,
  formatMatchBadge,
  formatRankSummary,
  hitLocation,
  hitMatchKey,
  isForbiddenStatus,
  unavailableRevisionMessage,
} from "../src/retrievalCompare.ts";

function makeHit(id, { scope = "kb-1", revision = 1, chunk = "c1", score = 0.5, text = id } = {}) {
  return {
    scope_id: scope,
    document: { artifact_id: id, revision, scope_id: scope },
    chunk_id: chunk,
    text,
    heading_path: [`Title ${id}`],
    locator: { line_start: 1, line_end: 2 },
    manually_modified: false,
    score,
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

function makeSnapshot(overrides = {}) {
  const space = overrides.space ?? "space-1";
  const scopes = overrides.scopes ?? ["kb-1", "kb-2"];
  const query = overrides.query ?? "restart backup";
  const changes = overrides.changes ?? [0, 0, 0];
  return {
    space,
    scopes,
    query,
    scopeKey: buildScopeKey(space, scopes, query, changes),
  };
}

test("blocks blank query, empty scopes, and more than 20 scopes without sending requests", () => {
  const calls = [];
  const controller = createCompareController({
    retrieve: async (...args) => {
      calls.push(args);
      return { hits: [] };
    },
    onChange: () => {},
  });

  assert.equal(canRunComparison("", ["kb-1"]), false);
  assert.equal(canRunComparison("   ", ["kb-1"]), false);
  assert.equal(canRunComparison("backup", []), false);
  const tooMany = Array.from({ length: 21 }, (_, idx) => `kb-${idx}`);
  assert.equal(canRunComparison("backup", tooMany), false);
  assert.equal(canRunComparison("backup", tooMany.slice(0, 20)), true);

  assert.equal(controller.start(makeSnapshot({ query: "   " })), false);
  assert.equal(controller.start(makeSnapshot({ scopes: [] })), false);
  assert.equal(controller.start(makeSnapshot({ scopes: tooMany })), false);
  assert.equal(calls.length, 0);
});

test("matches [A,B] / [B,C] / [B,A] by rank and identity without comparing raw scores", async () => {
  const calls = [];
  let latest = null;
  const hitA = makeHit("doc-a", { chunk: "c-a", score: 999 });
  const hitB = makeHit("doc-b", { chunk: "c-b", score: 0.01 });
  const hitC = makeHit("doc-c", { chunk: "c-c", score: 500 });
  const payloads = {
    fts: [hitA, hitB],
    vector: [hitB, hitC],
    hybrid: [hitB, { ...hitA, score: 0.001 }],
  };

  const controller = createCompareController({
    retrieve: async (space, scopes, query, mode, limit) => {
      calls.push({ space, scopes, query, mode, limit });
      return { hits: payloads[mode] };
    },
    onChange: (next) => {
      latest = next;
    },
  });

  const snapshot = makeSnapshot();
  assert.equal(controller.start(snapshot), true);
  await flush();

  assert.equal(calls.length, 3);
  assert.deepEqual(
    calls.map((c) => c.mode),
    [...COMPARE_MODES],
  );
  for (const call of calls) {
    assert.equal(call.space, snapshot.space);
    assert.deepEqual(call.scopes, snapshot.scopes);
    assert.equal(call.query, snapshot.query);
    assert.equal(call.limit, COMPARE_LIMIT);
  }

  const analysis = analyzeComparison(latest.modes);
  assert.equal(analysis.allSucceeded, true);

  const entryA = analysis.byKey[hitMatchKey(hitA)];
  const entryB = analysis.byKey[hitMatchKey(hitB)];
  const entryC = analysis.byKey[hitMatchKey(hitC)];

  assert.deepEqual(entryB.ranks, { fts: 2, vector: 1, hybrid: 1 });
  assert.equal(entryB.exclusiveMode, null);
  assert.equal(formatMatchBadge(entryB, true).label, "3 种模式均命中");
  assert.equal(formatRankSummary(entryB), "全文检索 #2 · 向量检索 #1 · 混合检索 #1");

  assert.deepEqual(entryA.ranks, { fts: 1, hybrid: 2 });
  assert.equal(entryA.modes.length, 2);
  assert.equal(entryA.exclusiveMode, null);
  assert.equal(formatMatchBadge(entryA, true).label, "2 种模式命中");

  assert.deepEqual(entryC.ranks, { vector: 2 });
  assert.equal(entryC.exclusiveMode, "vector");
  assert.equal(formatMatchBadge(entryC, true).label, "仅向量检索命中");
});

test("keeps chunks from different revisions and scopes separate even with identical titles and chunk IDs", () => {
  const rev1 = makeHit("doc-same", { scope: "kb-1", revision: 1, chunk: "c1" });
  const rev2 = makeHit("doc-same", { scope: "kb-1", revision: 2, chunk: "c1" });
  const otherScope = makeHit("doc-same", { scope: "kb-2", revision: 1, chunk: "c1" });

  assert.notEqual(hitMatchKey(rev1), hitMatchKey(rev2));
  assert.notEqual(hitMatchKey(rev1), hitMatchKey(otherScope));
  assert.deepEqual(hitLocation(rev2), { scope: "kb-1", id: "doc-same", revision: 2, chunk: "c1" });

  const analysis = analyzeComparison({
    fts: { status: "success", hits: [rev1], error: null, attemptId: 1 },
    vector: { status: "success", hits: [rev2], error: null, attemptId: 1 },
    hybrid: { status: "success", hits: [otherScope], error: null, attemptId: 1 },
  });
  assert.equal(analysis.byKey[hitMatchKey(rev1)].exclusiveMode, "fts");
  assert.equal(analysis.byKey[hitMatchKey(rev2)].exclusiveMode, "vector");
  assert.equal(analysis.byKey[hitMatchKey(otherScope)].exclusiveMode, "hybrid");
});

test("keeps other columns visible on single-mode failure, withholds exclusive labels, and retries only failed mode", async () => {
  const calls = [];
  let vectorAttempt = 0;
  let latest = null;
  const hitA = makeHit("doc-a");
  const hitC = makeHit("doc-c");

  const controller = createCompareController({
    retrieve: async (_space, _scopes, _query, mode, limit) => {
      calls.push({ mode, limit });
      if (mode === "fts") return { hits: [hitA] };
      if (mode === "hybrid") return { hits: [] };
      vectorAttempt += 1;
      if (vectorAttempt === 1) {
        const err = new Error("timeout");
        err.status = 504;
        throw err;
      }
      return { hits: [hitC] };
    },
    onChange: (next) => {
      latest = next;
    },
  });

  controller.start(makeSnapshot());
  await flush();

  assert.equal(latest.modes.fts.status, "success");
  assert.equal(latest.modes.fts.hits.length, 1);
  assert.equal(latest.modes.hybrid.status, "success");
  assert.equal(latest.modes.hybrid.hits.length, 0);
  assert.equal(latest.modes.vector.status, "error");

  const partial = analyzeComparison(latest.modes);
  assert.equal(partial.allSucceeded, false);
  const partialEntryA = partial.byKey[hitMatchKey(hitA)];
  assert.equal(partialEntryA.exclusiveMode, null);
  assert.equal(formatMatchBadge(partialEntryA, false).label, "待全部模式成功后判断独占");

  assert.equal(controller.retry("fts"), false);
  assert.equal(controller.retry("vector"), true);
  assert.equal(controller.retry("vector"), false);
  assert.equal(calls.length, 4);
  assert.equal(calls[3].mode, "vector");
  assert.equal(latest.modes.fts.hits.length, 1);

  await flush();
  const complete = analyzeComparison(latest.modes);
  assert.equal(complete.allSucceeded, true);
  assert.equal(complete.byKey[hitMatchKey(hitA)].exclusiveMode, "fts");
  assert.equal(complete.byKey[hitMatchKey(hitC)].exclusiveMode, "vector");
});

test("clears all results on 403 access denial and ignores late responses", async () => {
  const pending = { fts: deferred(), vector: deferred(), hybrid: deferred() };
  let latest = null;
  let deniedCalls = 0;

  const controller = createCompareController({
    retrieve: (_space, _scopes, _query, mode) => pending[mode].promise,
    onChange: (next) => {
      latest = next;
    },
    onAccessDenied: () => {
      deniedCalls += 1;
    },
  });

  controller.start(makeSnapshot());
  pending.fts.resolve({ hits: [makeHit("doc-secret")] });
  await flush();
  assert.equal(latest.modes.fts.hits.length, 1);

  const forbidden = new Error("forbidden");
  forbidden.status = 403;
  pending.vector.reject(forbidden);
  await flush();

  assert.equal(deniedCalls, 1);
  assert.ok(latest.accessDeniedError);
  for (const mode of COMPARE_MODES) {
    assert.deepEqual(latest.modes[mode].hits, []);
    assert.equal(latest.modes[mode].status, "idle");
  }

  pending.hybrid.resolve({ hits: [makeHit("doc-late")] });
  await flush();
  assert.deepEqual(latest.modes.hybrid.hits, []);
});

test("document reads and comparisons distinguish access loss from unavailable revisions and transient errors", async () => {
  let status;
  const denied = async () => ({ ok: false, status, json: {} });
  globalThis.window = { powercontextPluginClient: () => ({ request: denied, artifacts: denied }) };
  try {
    const { service, isForbidden, isUnavailable } = await import("../src/services.ts");
    for (status of [401, 403, 404, 410, 503]) {
      const lostAccess = status === 401 || status === 403;
      for (const read of [() => service.head("kb", "doc"), () => service.chunk("kb", "doc", 1, "c1")]) {
        await assert.rejects(read(), (error) => {
          assert.equal(error.status, status);
          assert.equal(isForbidden(error), lostAccess, `document status ${status}`);
          assert.equal(isForbiddenStatus(error), lostAccess, `comparison status ${status}`);
          assert.equal(isUnavailable(error), status === 404 || status === 410);
          return true;
        });
      }
    }
  } finally {
    delete globalThis.window;
  }
});

test("a 401 during retry invalidates earlier hits and late results in all modes", async () => {
  const hybrid = deferred();
  let attempts = 0;
  const controller = createCompareController({
    retrieve: async (_space, _scopes, _query, mode) => {
      if (mode === "fts") return { hits: [makeHit("doc-before")] };
      if (mode === "hybrid") return hybrid.promise;
      throw Object.assign(new Error("request failed"), { status: ++attempts === 1 ? 503 : 401 });
    },
    onChange() {},
  });
  controller.start(makeSnapshot());
  await flush();
  assert.equal(controller.getState().modes.fts.hits.length, 1);
  assert.equal(controller.retry("vector"), true);
  await flush();
  assert.equal(controller.getState().accessDeniedError?.status, 401);
  assert.equal(controller.retry("vector"), false);
  hybrid.resolve({ hits: [makeHit("doc-late")] });
  await flush();
  for (const mode of COMPARE_MODES) {
    assert.deepEqual(controller.getState().modes[mode].hits, []);
    assert.equal(controller.getState().modes[mode].status, "idle");
  }
});

test("ignores late responses after scope change or a newer Compare run", async () => {
  const run1 = { fts: deferred(), vector: deferred(), hybrid: deferred() };
  const run2 = { fts: deferred(), vector: deferred(), hybrid: deferred() };
  let runIndex = 0;
  let latest = null;

  const controller = createCompareController({
    retrieve: (_space, _scopes, _query, mode) => (runIndex === 1 ? run1[mode].promise : run2[mode].promise),
    onChange: (next) => {
      latest = next;
    },
  });

  runIndex = 1;
  controller.start(makeSnapshot({ query: "first" }));
  runIndex = 2;
  controller.start(makeSnapshot({ query: "second" }));

  run1.fts.resolve({ hits: [makeHit("stale-from-run1")] });
  await flush();
  assert.equal(latest.modes.fts.status, "loading");
  assert.deepEqual(latest.modes.fts.hits, []);

  run2.fts.resolve({ hits: [makeHit("fresh-from-run2")] });
  await flush();
  assert.equal(latest.modes.fts.hits[0].document.artifact_id, "fresh-from-run2");

  controller.clear();
  run2.vector.resolve({ hits: [makeHit("after-clear")] });
  await flush();
  assert.equal(latest, null);
});

test("provides clear unavailable-revision message without falling back to latest", () => {
  const revisionMsg = unavailableRevisionMessage(3, "revision");
  assert.match(revisionMsg.message, /v3/);
  assert.match(revisionMsg.message, /未自动打开最新版本/);
  const chunkMsg = unavailableRevisionMessage(3, "chunk");
  assert.match(chunkMsg.message, /v3/);
  assert.match(chunkMsg.message, /分块不可用/);
});
