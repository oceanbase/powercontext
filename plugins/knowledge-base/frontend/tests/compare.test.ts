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
import { describe, expect, it } from "vitest";
import { analyzeComparison, canRunRetrieval, hitIdentityKey } from "../src/compare";
import type { Hit } from "../src/types";

function makeHit(overrides: Partial<Hit> & { artifact_id?: string; revision?: number } = {}): Hit {
  const scope_id = overrides.scope_id ?? "kb-1";
  const artifact_id = overrides.artifact_id ?? overrides.document?.artifact_id ?? "doc-1";
  const revision = overrides.revision ?? overrides.document?.revision ?? 1;
  return {
    scope_id,
    document: overrides.document ?? { artifact_id, revision, scope_id },
    chunk_id: overrides.chunk_id ?? "chunk-1",
    text: overrides.text ?? "Sample snippet",
    heading_path: overrides.heading_path ?? ["Section"],
    locator: overrides.locator ?? { line_start: 1, line_end: 3 },
    manually_modified: overrides.manually_modified ?? false,
    score: overrides.score ?? 0.5,
  };
}

describe("canRunRetrieval", () => {
  it("blocks blank queries, empty scope selections, and >20 selected scopes", () => {
    expect(canRunRetrieval("", ["kb-1"])).toBe(false);
    expect(canRunRetrieval("   \t\n ", ["kb-1"])).toBe(false);
    expect(canRunRetrieval("backup", [])).toBe(false);
    expect(canRunRetrieval("backup", Array.from({ length: 21 }, (_, i) => `kb-${i}`))).toBe(false);
  });

  it("allows non-blank queries with 1 to 20 scopes", () => {
    expect(canRunRetrieval("backup", ["kb-1"])).toBe(true);
    expect(canRunRetrieval("backup", Array.from({ length: 20 }, (_, i) => `kb-${i}`))).toBe(true);
  });
});

describe("hitIdentityKey", () => {
  it("distinguishes hits across any of the four identity tuple fields", () => {
    const base = makeHit({ scope_id: "kb-1", artifact_id: "doc-1", revision: 1, chunk_id: "c-1", score: 0.9 });
    const sameWithDifferentScore = makeHit({
      scope_id: "kb-1",
      artifact_id: "doc-1",
      revision: 1,
      chunk_id: "c-1",
      score: 0.1,
    });
    const diffScope = makeHit({ scope_id: "kb-2", artifact_id: "doc-1", revision: 1, chunk_id: "c-1" });
    const diffDoc = makeHit({ scope_id: "kb-1", artifact_id: "doc-2", revision: 1, chunk_id: "c-1" });
    const diffRev = makeHit({ scope_id: "kb-1", artifact_id: "doc-1", revision: 2, chunk_id: "c-1" });
    const diffChunk = makeHit({ scope_id: "kb-1", artifact_id: "doc-1", revision: 1, chunk_id: "c-2" });

    expect(hitIdentityKey(base)).toBe(hitIdentityKey(sameWithDifferentScore));
    expect(new Set([base, diffScope, diffDoc, diffRev, diffChunk].map(hitIdentityKey)).size).toBe(5);
  });
});

describe("analyzeComparison", () => {
  it("computes ranks and shared vs exclusive labels for [A, B] / [B, C] / [B, A]", () => {
    const A = makeHit({ artifact_id: "doc-a", revision: 1, chunk_id: "c-a", text: "Chunk A", score: 12.4 });
    const B = makeHit({ artifact_id: "doc-b", revision: 2, chunk_id: "c-b", text: "Chunk B", score: 0.87 });
    const C = makeHit({ artifact_id: "doc-c", revision: 1, chunk_id: "c-c", text: "Chunk C", score: 0.65 });

    const analysis = analyzeComparison({
      fts: { status: "success", hits: [A, B] },
      vector: { status: "success", hits: [B, C] },
      hybrid: { status: "success", hits: [B, A] },
    });

    expect(analysis.allSucceeded).toBe(true);
    expect(analysis.anyLoading).toBe(false);
    expect(analysis.anyError).toBe(false);

    // fts: [A (#1), B (#2)]
    expect(analysis.entriesByMode.fts.map((e) => [e.hit.chunk_id, e.rank])).toEqual([
      ["c-a", 1],
      ["c-b", 2],
    ]);
    // vector: [B (#1), C (#2)]
    expect(analysis.entriesByMode.vector.map((e) => [e.hit.chunk_id, e.rank])).toEqual([
      ["c-b", 1],
      ["c-c", 2],
    ]);
    // hybrid: [B (#1), A (#2)]
    expect(analysis.entriesByMode.hybrid.map((e) => [e.hit.chunk_id, e.rank])).toEqual([
      ["c-b", 1],
      ["c-a", 2],
    ]);

    // B is present in all 3 modes at ranks 2, 1, 1
    const matchB = analysis.entriesByMode.fts[1].match;
    expect(matchB.kind).toBe("all");
    expect(matchB.ranksByMode).toEqual({ fts: 2, vector: 1, hybrid: 1 });
    expect(matchB.badgeLabel).toBe("三路命中");
    expect(matchB.rankSummary).toBe("全文 #2 · 向量 #1 · 混合 #1");

    // A is present in fts (#1) + hybrid (#2)
    const matchA = analysis.entriesByMode.fts[0].match;
    expect(matchA.kind).toBe("shared");
    expect(matchA.ranksByMode).toEqual({ fts: 1, hybrid: 2 });
    expect(matchA.badgeLabel).toBe("两路命中（全文 + 混合）");
    expect(matchA.rankSummary).toBe("全文 #1 · 混合 #2");

    // C is only in vector (#2)
    const matchC = analysis.entriesByMode.vector[1].match;
    expect(matchC.kind).toBe("exclusive");
    expect(matchC.ranksByMode).toEqual({ vector: 2 });
    expect(matchC.badgeLabel).toBe("仅向量检索");
    expect(matchC.rankSummary).toBeNull();
  });

  it("keeps chunks from different revisions separate even with identical titles and chunk IDs", () => {
    const rev1 = makeHit({ artifact_id: "doc-same", revision: 1, chunk_id: "chunk-1", heading_path: ["Guide"] });
    const rev2 = makeHit({ artifact_id: "doc-same", revision: 2, chunk_id: "chunk-1", heading_path: ["Guide"] });

    const analysis = analyzeComparison({
      fts: { status: "success", hits: [rev1] },
      vector: { status: "success", hits: [rev2] },
      hybrid: { status: "success", hits: [] },
    });

    expect(analysis.entriesByMode.fts[0].match.kind).toBe("exclusive");
    expect(analysis.entriesByMode.fts[0].match.badgeLabel).toBe("仅全文检索");
    expect(analysis.entriesByMode.vector[0].match.kind).toBe("exclusive");
    expect(analysis.entriesByMode.vector[0].match.badgeLabel).toBe("仅向量检索");
  });

  it("withholds exclusive-match labels whenever any mode is loading or failed", () => {
    const A = makeHit({ artifact_id: "doc-a", chunk_id: "c-a" });
    const D = makeHit({ artifact_id: "doc-d", chunk_id: "c-d" });

    for (const vectorState of [{ status: "loading" as const }, { status: "error" as const, error: new Error("500") }]) {
      const analysis = analyzeComparison({
        fts: { status: "success", hits: [A, D] },
        vector: vectorState,
        hybrid: { status: "success", hits: [A] },
      });
      expect(analysis.allSucceeded).toBe(false);
      // Shared hit across fts + hybrid still shows shared ranks without claiming absence from vector
      expect(analysis.entriesByMode.fts[0].match.kind).toBe("shared");
      expect(analysis.entriesByMode.fts[0].match.badgeLabel).toBe("共同命中（全文 + 混合）");
      // Single-mode hit has its exclusive label strictly withheld
      expect(analysis.entriesByMode.fts[1].match.kind).toBe("pending");
      expect(analysis.entriesByMode.fts[1].match.badgeLabel).toBeNull();
    }
  });

  it("caps each mode to top 5 hits in returned order", () => {
    const sixHits = Array.from({ length: 6 }, (_, i) => makeHit({ chunk_id: `c-${i + 1}`, text: `Hit ${i + 1}` }));
    const analysis = analyzeComparison({
      fts: { status: "success", hits: sixHits },
      vector: { status: "success", hits: [] },
      hybrid: { status: "success", hits: [] },
    });
    expect(analysis.entriesByMode.fts).toHaveLength(5);
    expect(analysis.entriesByMode.fts.map((e) => e.rank)).toEqual([1, 2, 3, 4, 5]);
    expect(analysis.entriesByMode.fts.map((e) => e.hit.chunk_id)).toEqual(["c-1", "c-2", "c-3", "c-4", "c-5"]);
  });
});
