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
import type { Hit } from "./types";

export const COMPARE_MODES = ["fts", "vector", "hybrid"] as const;
export type CompareMode = (typeof COMPARE_MODES)[number];
export const COMPARE_LIMIT = 5;
export const MAX_COMPARE_SCOPES = 20;

export type CompareValidationError =
  | { code: "blank_query" }
  | { code: "empty_scopes" }
  | { code: "too_many_scopes"; count: number; max: number };

export type ModeStatus = "idle" | "loading" | "success" | "error";

export type ModeColumnState = {
  status: ModeStatus;
  hits: Hit[];
  error: unknown;
};

export type CompareModesState = Record<CompareMode, ModeColumnState>;

export type CompareMatchKind = "all" | "shared" | "exclusive" | "pending";

export type HitComparison = {
  key: string;
  hit: Hit;
  rank: number;
  ranks: Partial<Record<CompareMode, number>>;
  matchedModes: CompareMode[];
  otherModes: CompareMode[];
  kind: CompareMatchKind;
};

export type CompareSummary = {
  totalUnique: number;
  allThreeCount: number;
  twoModesCount: number;
  exclusiveCounts: Record<CompareMode, number> | null;
};

export type CompareAnalysis = {
  allSucceeded: boolean;
  hasAnySettled: boolean;
  isLoadingAny: boolean;
  columns: Record<CompareMode, HitComparison[]>;
  summary: CompareSummary;
};

/**
 * Exact 4-tuple composite identity: (knowledge base scope, document ID, revision, chunk ID).
 * Uses JSON serialization so delimiters inside IDs can never collide and revisions stay distinct.
 */
export function hitIdentityKey(
  hit: Pick<Hit, "scope_id" | "chunk_id"> & { document: Pick<Hit["document"], "artifact_id" | "revision"> },
): string {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export function validateCompareInput(query: string, scopes: readonly string[]): CompareValidationError | null {
  if (!query.trim()) return { code: "blank_query" };
  if (scopes.length === 0) return { code: "empty_scopes" };
  if (scopes.length > MAX_COMPARE_SCOPES) {
    return { code: "too_many_scopes", count: scopes.length, max: MAX_COMPARE_SCOPES };
  }
  return null;
}

export function createIdleCompareState(): CompareModesState {
  return {
    fts: { status: "idle", hits: [], error: null },
    vector: { status: "idle", hits: [], error: null },
    hybrid: { status: "idle", hits: [], error: null },
  };
}

export function createLoadingCompareState(): CompareModesState {
  return {
    fts: { status: "loading", hits: [], error: null },
    vector: { status: "loading", hits: [], error: null },
    hybrid: { status: "loading", hits: [], error: null },
  };
}

/**
 * Computes per-column 1-based rankings and cross-mode overlap strictly by 4-tuple identity.
 * Raw scores are never read or compared across modes.
 * Exclusive labels and counts are withheld until all three searches succeed.
 */
export function analyzeCompareModes(state: CompareModesState): CompareAnalysis {
  const allSucceeded = COMPARE_MODES.every((mode) => state[mode].status === "success");
  const hasAnySettled = COMPARE_MODES.some(
    (mode) => state[mode].status === "success" || state[mode].status === "error",
  );
  const isLoadingAny = COMPARE_MODES.some((mode) => state[mode].status === "loading");

  const ranksByKey = new Map<string, Partial<Record<CompareMode, number>>>();
  for (const mode of COMPARE_MODES) {
    if (state[mode].status !== "success") continue;
    state[mode].hits.forEach((hit, index) => {
      const key = hitIdentityKey(hit);
      let entry = ranksByKey.get(key);
      if (!entry) {
        entry = {};
        ranksByKey.set(key, entry);
      }
      if (entry[mode] === undefined) {
        entry[mode] = index + 1;
      }
    });
  }

  const columns: Record<CompareMode, HitComparison[]> = {
    fts: [],
    vector: [],
    hybrid: [],
  };

  for (const mode of COMPARE_MODES) {
    if (state[mode].status !== "success") continue;
    columns[mode] = state[mode].hits.map((hit, index) => {
      const key = hitIdentityKey(hit);
      const ranks = ranksByKey.get(key) ?? { [mode]: index + 1 };
      const matchedModes = COMPARE_MODES.filter((candidate) => ranks[candidate] !== undefined);
      const otherModes = matchedModes.filter((candidate) => candidate !== mode);
      let kind: CompareMatchKind;
      if (matchedModes.length === COMPARE_MODES.length) {
        kind = "all";
      } else if (matchedModes.length > 1) {
        kind = "shared";
      } else {
        kind = allSucceeded ? "exclusive" : "pending";
      }
      return {
        key,
        hit,
        rank: index + 1,
        ranks,
        matchedModes,
        otherModes,
        kind,
      };
    });
  }

  let allThreeCount = 0;
  let twoModesCount = 0;
  const exclusiveCounts: Record<CompareMode, number> = { fts: 0, vector: 0, hybrid: 0 };

  for (const ranks of ranksByKey.values()) {
    const matched = COMPARE_MODES.filter((mode) => ranks[mode] !== undefined);
    if (matched.length === 3) {
      allThreeCount += 1;
    } else if (matched.length === 2) {
      twoModesCount += 1;
    } else if (matched.length === 1 && allSucceeded) {
      exclusiveCounts[matched[0]] += 1;
    }
  }

  return {
    allSucceeded,
    hasAnySettled,
    isLoadingAny,
    columns,
    summary: {
      totalUnique: ranksByKey.size,
      allThreeCount,
      twoModesCount,
      exclusiveCounts: allSucceeded ? exclusiveCounts : null,
    },
  };
}

export function extractHitDocumentName(hit: Hit, headTitle: string | undefined, fallback: string): string {
  const title = headTitle?.trim();
  if (title) return title;
  const relativePath = hit.relative_path?.trim();
  if (relativePath) {
    const basename = relativePath.split(/[\\/]/).filter(Boolean).at(-1);
    if (basename) return basename;
  }
  const heading = hit.heading_path.at(-1)?.trim();
  if (heading) return heading;
  return fallback;
}
