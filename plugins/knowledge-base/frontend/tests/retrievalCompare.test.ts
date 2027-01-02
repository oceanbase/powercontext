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
import test from "node:test";
import { getRetrievalCopy, resolveLocale } from "../src/i18n";
import {
  COMPARE_LIMIT,
  MAX_COMPARE_SCOPES,
  analyzeCompareModes,
  createIdleCompareState,
  extractHitDocumentName,
  hitIdentityKey,
  validateCompareInput,
  type CompareMode,
  type CompareModesState,
} from "../src/retrievalCompare";
import { ApiError } from "../src/services";
import type { Hit } from "../src/types";
import { createCompareRunner, type CompareControllerState, type RetrieveFn } from "../src/useRetrievalCompare";

function makeHit(
  overrides: Partial<Omit<Hit, "document">> & {
    document?: Partial<Hit["document"]>;
  } = {},
): Hit {
  const scope = overrides.scope_id ?? "kb-1";
  return {
    scope_id: scope,
    document: {
      artifact_id: overrides.document?.artifact_id ?? "doc-1",
      revision: overrides.document?.revision ?? 1,
      scope_id: overrides.document?.scope_id ?? scope,
    },
    relative_path: overrides.relative_path ?? "runbooks/restart.md",
    chunk_id: overrides.chunk_id ?? "chunk-1",
    text: overrides.text ?? "Verify backup timestamp before restarting.",
    heading_path: overrides.heading_path ?? ["Checklist"],
    locator: overrides.locator ?? { line_start: 1, line_end: 3 },
    manually_modified: overrides.manually_modified ?? false,
    score: overrides.score ?? 0.5,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

test("validateCompareInput rejects blank queries, empty KBs, and >20 KBs", () => {
  assert.deepEqual(validateCompareInput("", ["kb-1"]), { code: "blank_query" });
  assert.deepEqual(validateCompareInput("   \n\t ", ["kb-1"]), { code: "blank_query" });
  assert.deepEqual(validateCompareInput("restart checklist", []), { code: "empty_scopes" });

  const twenty = Array.from({ length: MAX_COMPARE_SCOPES }, (_, i) => `kb-${i + 1}`);
  assert.equal(validateCompareInput("restart checklist", twenty), null);

  const twentyOne = [...twenty, "kb-21"];
  assert.deepEqual(validateCompareInput("restart checklist", twentyOne), {
    code: "too_many_scopes",
    count: 21,
    max: 20,
  });
});

test("analyzeCompareModes matches canonical [A,B] / [B,C] / [B,A] strictly by 4-tuple without comparing scores", () => {
  const A_fts = makeHit({ scope_id: "kb-1", document: { artifact_id: "doc-a", revision: 1 }, chunk_id: "c-a", score: 12.4 });
  const B_fts = makeHit({ scope_id: "kb-1", document: { artifact_id: "doc-b", revision: 1 }, chunk_id: "c-b", score: 9.1 });
  const B_vec = makeHit({ scope_id: "kb-1", document: { artifact_id: "doc-b", revision: 1 }, chunk_id: "c-b", score: 0.89 });
  const C_vec = makeHit({ scope_id: "kb-2", document: { artifact_id: "doc-c", revision: 1 }, chunk_id: "c-c", score: 0.72 });
  const B_hyb = makeHit({ scope_id: "kb-1", document: { artifact_id: "doc-b", revision: 1 }, chunk_id: "c-b", score: 0.031 });
  const A_hyb = makeHit({ scope_id: "kb-1", document: { artifact_id: "doc-a", revision: 1 }, chunk_id: "c-a", score: 0.025 });

  const state: CompareModesState = {
    fts: { status: "success", hits: [A_fts, B_fts], error: null },
    vector: { status: "success", hits: [B_vec, C_vec], error: null },
    hybrid: { status: "success", hits: [B_hyb, A_hyb], error: null },
  };

  const analysis = analyzeCompareModes(state);
  assert.equal(analysis.allSucceeded, true);
  assert.deepEqual(analysis.summary, {
    totalUnique: 3,
    allThreeCount: 1,
    twoModesCount: 1,
    exclusiveCounts: { fts: 0, vector: 1, hybrid: 0 },
  });

  // FTS column preserves exact returned order [A, B]
  assert.equal(analysis.columns.fts[0].rank, 1);
  assert.equal(analysis.columns.fts[0].kind, "shared");
  assert.deepEqual(analysis.columns.fts[0].ranks, { fts: 1, hybrid: 2 });
  assert.deepEqual(analysis.columns.fts[0].matchedModes, ["fts", "hybrid"]);

  assert.equal(analysis.columns.fts[1].rank, 2);
  assert.equal(analysis.columns.fts[1].kind, "all");
  assert.deepEqual(analysis.columns.fts[1].ranks, { fts: 2, vector: 1, hybrid: 1 });

  // Vector column preserves exact returned order [B, C]
  assert.equal(analysis.columns.vector[0].rank, 1);
  assert.equal(analysis.columns.vector[0].kind, "all");
  assert.deepEqual(analysis.columns.vector[0].ranks, { fts: 2, vector: 1, hybrid: 1 });

  assert.equal(analysis.columns.vector[1].rank, 2);
  assert.equal(analysis.columns.vector[1].kind, "exclusive");
  assert.deepEqual(analysis.columns.vector[1].ranks, { vector: 2 });
  assert.deepEqual(analysis.columns.vector[1].matchedModes, ["vector"]);

  // Hybrid column preserves exact returned order [B, A]
  assert.equal(analysis.columns.hybrid[0].rank, 1);
  assert.equal(analysis.columns.hybrid[0].kind, "all");
  assert.equal(analysis.columns.hybrid[1].rank, 2);
  assert.equal(analysis.columns.hybrid[1].kind, "shared");
  assert.deepEqual(analysis.columns.hybrid[1].ranks, { fts: 1, hybrid: 2 });
});

test("analyzeCompareModes keeps different revisions and different scopes separate even with identical titles and chunk IDs", () => {
  const rev1 = makeHit({
    scope_id: "kb-1",
    document: { artifact_id: "doc-1", revision: 1 },
    chunk_id: "c-1",
    relative_path: "ops/restart.md",
  });
  const rev2 = makeHit({
    scope_id: "kb-1",
    document: { artifact_id: "doc-1", revision: 2 },
    chunk_id: "c-1",
    relative_path: "ops/restart.md",
  });
  const otherScope = makeHit({
    scope_id: "kb-2",
    document: { artifact_id: "doc-1", revision: 1 },
    chunk_id: "c-1",
    relative_path: "ops/restart.md",
  });

  assert.notEqual(hitIdentityKey(rev1), hitIdentityKey(rev2));
  assert.notEqual(hitIdentityKey(rev1), hitIdentityKey(otherScope));

  // Colon delimiter injection must not collide
  const trickyA = makeHit({ scope_id: "a:b", document: { artifact_id: "c", revision: 1 }, chunk_id: "d" });
  const trickyB = makeHit({ scope_id: "a", document: { artifact_id: "b:c", revision: 1 }, chunk_id: "d" });
  assert.notEqual(hitIdentityKey(trickyA), hitIdentityKey(trickyB));

  const analysis = analyzeCompareModes({
    fts: { status: "success", hits: [rev1], error: null },
    vector: { status: "success", hits: [rev2], error: null },
    hybrid: { status: "success", hits: [otherScope], error: null },
  });

  assert.equal(analysis.summary.totalUnique, 3);
  assert.equal(analysis.summary.allThreeCount, 0);
  assert.equal(analysis.summary.twoModesCount, 0);
  assert.deepEqual(analysis.summary.exclusiveCounts, { fts: 1, vector: 1, hybrid: 1 });
  assert.equal(analysis.columns.fts[0].kind, "exclusive");
  assert.equal(analysis.columns.vector[0].kind, "exclusive");
  assert.equal(analysis.columns.hybrid[0].kind, "exclusive");
});

test("analyzeCompareModes withholds exclusive labels until all three searches succeed", () => {
  const A = makeHit({ document: { artifact_id: "doc-a", revision: 1 }, chunk_id: "c-a" });
  const B = makeHit({ document: { artifact_id: "doc-b", revision: 1 }, chunk_id: "c-b" });

  // While vector is still loading
  const whileLoading = analyzeCompareModes({
    fts: { status: "success", hits: [A, B], error: null },
    vector: { status: "loading", hits: [], error: null },
    hybrid: { status: "success", hits: [B], error: null },
  });
  assert.equal(whileLoading.allSucceeded, false);
  assert.equal(whileLoading.summary.exclusiveCounts, null);
  assert.equal(whileLoading.columns.fts[0].kind, "pending");
  assert.equal(whileLoading.columns.fts[1].kind, "shared");

  // While vector has failed
  const whileErrored = analyzeCompareModes({
    fts: { status: "success", hits: [A, B], error: null },
    vector: { status: "error", hits: [], error: new ApiError(504, "504：timeout") },
    hybrid: { status: "success", hits: [B], error: null },
  });
  assert.equal(whileErrored.allSucceeded, false);
  assert.equal(whileErrored.summary.exclusiveCounts, null);
  assert.equal(whileErrored.columns.fts[0].kind, "pending");
  assert.equal(whileErrored.columns.fts[1].kind, "shared");
});

test("createCompareRunner sends zero requests on invalid input and 3 limit=5 requests on valid compare", async () => {
  const calls: Array<{ space: string; scopes: string[]; query: string; mode: CompareMode; limit: number }> = [];
  let latest: CompareControllerState | undefined;

  const retrieve: RetrieveFn = async (space, scopes, query, mode, limit) => {
    calls.push({ space, scopes, query, mode, limit });
    return { hits: [] };
  };

  const runner = createCompareRunner(retrieve, (state) => {
    latest = state;
  });

  assert.equal(runner.runCompare("space-1", ["kb-1"], "   "), false);
  assert.equal(latest?.validationError?.code, "blank_query");
  assert.equal(calls.length, 0);

  assert.equal(runner.runCompare("space-1", [], "backup"), false);
  assert.equal(latest?.validationError?.code, "empty_scopes");
  assert.equal(calls.length, 0);

  const twentyOne = Array.from({ length: 21 }, (_, i) => `kb-${i}`);
  assert.equal(runner.runCompare("space-1", twentyOne, "backup"), false);
  assert.equal(latest?.validationError?.code, "too_many_scopes");
  assert.equal(calls.length, 0);

  assert.equal(runner.runCompare("space-1", ["kb-1", "kb-2"], "  backup check  "), true);
  await flushMicrotasks();

  assert.equal(calls.length, 3);
  assert.deepEqual(
    calls.map((c) => c.mode),
    ["fts", "vector", "hybrid"],
  );
  for (const call of calls) {
    assert.equal(call.space, "space-1");
    assert.deepEqual(call.scopes, ["kb-1", "kb-2"]);
    assert.equal(call.query, "backup check");
    assert.equal(call.limit, COMPARE_LIMIT);
  }
});

test("createCompareRunner keeps other two modes visible on partial failure and retries only the failed mode", async () => {
  const A = makeHit({ document: { artifact_id: "doc-a", revision: 1 }, chunk_id: "c-a" });
  const B = makeHit({ document: { artifact_id: "doc-b", revision: 1 }, chunk_id: "c-b" });
  const C = makeHit({ document: { artifact_id: "doc-c", revision: 1 }, chunk_id: "c-c" });

  const calls: CompareMode[] = [];
  let vectorAttempts = 0;

  const retrieve: RetrieveFn = async (_space, _scopes, _query, mode) => {
    calls.push(mode);
    if (mode === "fts") return { hits: [A, B] };
    if (mode === "hybrid") return { hits: [B, A] };
    vectorAttempts += 1;
    if (vectorAttempts === 1) throw new ApiError(504, "504：vector timeout");
    return { hits: [B, C] };
  };

  let state = createIdleCompareState();
  let controllerState: CompareControllerState | undefined;
  const runner = createCompareRunner(retrieve, (next) => {
    controllerState = next;
    state = next.modes;
  });

  runner.runCompare("space-1", ["kb-1"], "backup");
  await flushMicrotasks();

  assert.deepEqual(calls, ["fts", "vector", "hybrid"]);
  assert.equal(state.fts.status, "success");
  assert.equal(state.fts.hits.length, 2);
  assert.equal(state.hybrid.status, "success");
  assert.equal(state.hybrid.hits.length, 2);
  assert.equal(state.vector.status, "error");

  // Exclusive labels are withheld until vector succeeds
  const partialAnalysis = analyzeCompareModes(state);
  assert.equal(partialAnalysis.allSucceeded, false);
  assert.equal(partialAnalysis.summary.exclusiveCounts, null);

  // Retrying a succeeded mode is a no-op
  assert.equal(runner.retryMode("fts"), false);
  assert.equal(calls.length, 3);

  // Retry ONLY the failed vector mode -> sends exactly 1 request
  assert.equal(runner.retryMode("vector"), true);
  await flushMicrotasks();

  assert.deepEqual(calls, ["fts", "vector", "hybrid", "vector"]);
  assert.equal(controllerState?.active, true);
  assert.equal(state.vector.status, "success");
  assert.equal(state.fts.hits.length, 2);
  assert.equal(state.hybrid.hits.length, 2);

  const finalAnalysis = analyzeCompareModes(state);
  assert.equal(finalAnalysis.allSucceeded, true);
  assert.equal(finalAnalysis.columns.vector[1].kind, "exclusive");
  assert.equal(finalAnalysis.columns.vector[0].kind, "all");
});

test("createCompareRunner clears all results and aborts siblings on 401 or 403 access denial", async () => {
  for (const status of [401, 403] as const) {
    const ftsDeferred = deferred<{ hits: Hit[] }>();
    const hybridDeferred = deferred<{ hits: Hit[] }>();
    const signals: Partial<Record<CompareMode, AbortSignal>> = {};

    const retrieve: RetrieveFn = (_space, _scopes, _query, mode, _limit, options) => {
      signals[mode] = options?.signal;
      if (mode === "fts") return ftsDeferred.promise;
      if (mode === "hybrid") return hybridDeferred.promise;
      return Promise.reject(new ApiError(status, `${status}：denied`));
    };

    let latest: CompareControllerState | undefined;
    const runner = createCompareRunner(retrieve, (next) => {
      latest = next;
    });

    runner.runCompare("space-1", ["kb-1"], "secret");
    await flushMicrotasks();

    assert.equal(latest?.active, false);
    assert.equal(latest?.snapshot, null);
    assert.ok(latest?.accessDeniedError instanceof ApiError);
    assert.equal((latest?.accessDeniedError as ApiError).status, status);
    assert.equal(signals.fts?.aborted, true);
    assert.equal(signals.hybrid?.aborted, true);
    assert.equal(latest?.modes.fts.status, "idle");
    assert.equal(latest?.modes.vector.status, "idle");
    assert.equal(latest?.modes.hybrid.status, "idle");

    // Late resolution from aborted siblings must remain ignored
    ftsDeferred.resolve({ hits: [makeHit({ chunk_id: "stale" })] });
    hybridDeferred.resolve({ hits: [makeHit({ chunk_id: "stale-2" })] });
    await flushMicrotasks();
    assert.equal(latest?.active, false);
    assert.equal(latest?.modes.fts.hits.length, 0);
  }
});

test("createCompareRunner clears all columns when single-mode retryMode rejects with 401 or 403", async () => {
  for (const status of [401, 403] as const) {
    let vectorAttempts = 0;
    const hitA = makeHit({ chunk_id: "c-a" });
    const hitB = makeHit({ chunk_id: "c-b" });

    const retrieve: RetrieveFn = async (_space, _scopes, _query, mode) => {
      if (mode === "fts") return { hits: [hitA] };
      if (mode === "hybrid") return { hits: [hitB] };
      vectorAttempts += 1;
      if (vectorAttempts === 1) throw new ApiError(504, "504：vector timeout");
      throw new ApiError(status, `${status}：denied on retry`);
    };

    let latest: CompareControllerState | undefined;
    const runner = createCompareRunner(retrieve, (next) => {
      latest = next;
    });

    runner.runCompare("space-1", ["kb-1"], "backup");
    await flushMicrotasks();

    assert.equal(latest?.active, true);
    assert.equal(latest?.modes.fts.status, "success");
    assert.equal(latest?.modes.fts.hits.length, 1);
    assert.equal(latest?.modes.hybrid.status, "success");
    assert.equal(latest?.modes.hybrid.hits.length, 1);
    assert.equal(latest?.modes.vector.status, "error");

    assert.equal(runner.retryMode("vector"), true);
    await flushMicrotasks();

    assert.equal(latest?.active, false);
    assert.equal(latest?.snapshot, null);
    assert.ok(latest?.accessDeniedError instanceof ApiError);
    assert.equal((latest?.accessDeniedError as ApiError).status, status);
    for (const mode of ["fts", "vector", "hybrid"] as const) {
      assert.equal(latest?.modes[mode].status, "idle");
      assert.equal(latest?.modes[mode].hits.length, 0);
      assert.equal(latest?.modes[mode].error, null);
    }
  }
});

test("createCompareRunner ignores late responses from earlier runs and after scope clearing", async () => {
  const run1Fts = deferred<{ hits: Hit[] }>();
  const run1Vec = deferred<{ hits: Hit[] }>();
  const run1Hyb = deferred<{ hits: Hit[] }>();
  const run1Signals: AbortSignal[] = [];

  let runIndex = 0;
  const freshHit = makeHit({ chunk_id: "fresh-chunk", text: "Fresh result" });
  const staleHit = makeHit({ chunk_id: "stale-chunk", text: "Stale result" });

  const retrieve: RetrieveFn = (_space, _scopes, _query, mode, _limit, options) => {
    const currentRun = runIndex;
    if (currentRun === 1) {
      if (options?.signal) run1Signals.push(options.signal);
      if (mode === "fts") return run1Fts.promise;
      if (mode === "vector") return run1Vec.promise;
      return run1Hyb.promise;
    }
    return Promise.resolve({ hits: [freshHit] });
  };

  let latest: CompareControllerState | undefined;
  const runner = createCompareRunner(retrieve, (next) => {
    latest = next;
  });

  // Start Run #1 (slow)
  runIndex = 1;
  runner.runCompare("space-1", ["kb-1"], "old question");

  // Start Run #2 (fast) before Run #1 settles
  runIndex = 2;
  runner.runCompare("space-1", ["kb-1"], "new question");
  await flushMicrotasks();

  assert.equal(run1Signals.length, 3);
  assert.ok(run1Signals.every((signal) => signal.aborted));
  assert.equal(latest?.modes.fts.hits[0]?.chunk_id, "fresh-chunk");

  // Now Run #1 resolves late -> must be ignored!
  run1Fts.resolve({ hits: [staleHit] });
  run1Vec.resolve({ hits: [staleHit] });
  run1Hyb.reject(new ApiError(500, "late failure"));
  await flushMicrotasks();

  assert.equal(latest?.modes.fts.status, "success");
  assert.equal(latest?.modes.fts.hits[0]?.chunk_id, "fresh-chunk");
  assert.equal(latest?.modes.hybrid.status, "success");
  assert.equal(latest?.modes.hybrid.hits[0]?.chunk_id, "fresh-chunk");

  // Scope/space change clears old results immediately, and repeated stale clears preserve the notice
  runner.clear({ showStaleNotice: true });
  assert.equal(latest?.active, false);
  assert.equal(latest?.staleNotice, true);
  assert.equal(latest?.modes.fts.hits.length, 0);
  runner.clear({ showStaleNotice: true });
  assert.equal(latest?.staleNotice, true);
});

test("createCompareRunner ignores late retry responses and handles repeated retry recovery", async () => {
  const retry1 = deferred<{ hits: Hit[] }>();
  let vectorCalls = 0;
  const staleRetryHit = makeHit({ chunk_id: "stale-retry" });
  const freshHit = makeHit({ chunk_id: "fresh-hit" });

  const retrieve: RetrieveFn = (_space, _scopes, _query, mode) => {
    if (mode !== "vector") return Promise.resolve({ hits: [freshHit] });
    vectorCalls += 1;
    if (vectorCalls === 1) return Promise.reject(new ApiError(504, "504：timeout"));
    if (vectorCalls === 2) return retry1.promise;
    return Promise.resolve({ hits: [freshHit] });
  };

  let latest: CompareControllerState | undefined;
  const runner = createCompareRunner(retrieve, (next) => {
    latest = next;
  });

  runner.runCompare("space-1", ["kb-1"], "backup");
  await flushMicrotasks();
  assert.equal(latest?.modes.vector.status, "error");

  // Retry #1 stays pending while user clears due to scope change
  assert.equal(runner.retryMode("vector"), true);
  assert.equal(latest?.modes.vector.status, "loading");
  runner.clear({ showStaleNotice: true });

  // Late retry #1 resolves after clear -> must be ignored
  retry1.resolve({ hits: [staleRetryHit] });
  await flushMicrotasks();
  assert.equal(latest?.active, false);
  assert.equal(latest?.modes.vector.hits.length, 0);

  // Subsequent compare run succeeds cleanly
  runner.runCompare("space-1", ["kb-1"], "backup");
  await flushMicrotasks();
  assert.equal(latest?.modes.vector.status, "success");
  assert.equal(latest?.modes.vector.hits[0]?.chunk_id, "fresh-hit");
});

test("i18n helper supports EN and ZH parity and document name extraction", () => {
  assert.equal(resolveLocale("en"), "en");
  assert.equal(resolveLocale("en-US"), "en");
  assert.equal(resolveLocale("zh"), "zh");
  assert.equal(resolveLocale(undefined), "zh");

  const zh = getRetrievalCopy("zh");
  const en = getRetrievalCopy("en");
  assert.notEqual(zh.compareButton, en.compareButton);
  assert.notEqual(zh.compare.exclusiveBadge("vector"), en.compare.exclusiveBadge("vector"));
  assert.notEqual(zh.reader.revisionUnavailableTitle(2), en.reader.revisionUnavailableTitle(2));

  const hit = makeHit({ relative_path: "ops/sub/restart.md", heading_path: ["H1"] });
  assert.equal(extractHitDocumentName(hit, "Restart Guide", "Document"), "Restart Guide");
  assert.equal(extractHitDocumentName(hit, undefined, "Document"), "restart.md");
  assert.equal(
    extractHitDocumentName({ ...hit, relative_path: null }, undefined, "Document"),
    "H1",
  );
  assert.equal(
    extractHitDocumentName({ ...hit, relative_path: null, heading_path: [] }, undefined, "Document"),
    "Document",
  );
});
