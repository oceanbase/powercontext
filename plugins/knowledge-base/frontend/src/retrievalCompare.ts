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
export type ModeColumnState = { status: "idle" | "loading" | "success" | "error"; hits: Hit[]; error: unknown };
export type CompareModesState = Record<CompareMode, ModeColumnState>;
type Ranks = Partial<Record<CompareMode, number>>;
export type HitComparison = {
  key: string;
  hit: Hit;
  rank: number;
  ranks: Ranks;
  matchedModes: CompareMode[];
  kind: "all" | "shared" | "exclusive" | "pending";
};
export type CompareAnalysis = ReturnType<typeof analyzeCompareModes>;

// Exact (scope, document, revision, chunk) identity; JSON keeps delimiters inside IDs from colliding.
export const hitIdentityKey = (hit: Hit) =>
  JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);

export function validateCompareInput(query: string, scopes: readonly string[]): CompareValidationError | null {
  if (!query.trim()) return { code: "blank_query" };
  if (!scopes.length) return { code: "empty_scopes" };
  if (scopes.length > MAX_COMPARE_SCOPES) return { code: "too_many_scopes", count: scopes.length, max: MAX_COMPARE_SCOPES };
  return null;
}

export const createCompareModes = (status: ModeColumnState["status"]): CompareModesState => ({
  fts: { status, hits: [], error: null },
  vector: { status, hits: [], error: null },
  hybrid: { status, hits: [], error: null },
});
export const createIdleCompareState = () => createCompareModes("idle");

// Ranks come only from each mode's own order; raw scores are never compared across modes.
// "Exclusive" needs all three modes to have succeeded, otherwise a single-mode hit stays "pending".
export function analyzeCompareModes(state: CompareModesState) {
  const allSucceeded = COMPARE_MODES.every((mode) => state[mode].status === "success");
  const succeeded = COMPARE_MODES.filter((mode) => state[mode].status === "success");
  const ranksByKey = new Map<string, Ranks>();
  for (const mode of succeeded)
    state[mode].hits.forEach((hit, index) => {
      const ranks = ranksByKey.get(hitIdentityKey(hit)) ?? {};
      ranks[mode] ??= index + 1;
      ranksByKey.set(hitIdentityKey(hit), ranks);
    });
  const matched = (ranks: Ranks) => COMPARE_MODES.filter((mode) => ranks[mode] !== undefined);
  const compare = (hit: Hit, index: number): HitComparison => {
    const key = hitIdentityKey(hit);
    const ranks = ranksByKey.get(key)!;
    const matchedModes = matched(ranks);
    const kind = matchedModes.length === 3 ? "all" : matchedModes.length > 1 ? "shared" : allSucceeded ? "exclusive" : "pending";
    return { key, hit, rank: index + 1, ranks, matchedModes, kind };
  };
  const columns = Object.fromEntries(
    COMPARE_MODES.map((mode) => [mode, succeeded.includes(mode) ? state[mode].hits.map(compare) : []]),
  ) as Record<CompareMode, HitComparison[]>;
  const groups = [...ranksByKey.values()].map(matched);
  const count = (predicate: (modes: CompareMode[]) => boolean) => groups.filter(predicate).length;
  const exclusiveCounts = Object.fromEntries(
    COMPARE_MODES.map((mode) => [mode, count((modes) => modes.length === 1 && modes[0] === mode)]),
  ) as Record<CompareMode, number>;
  return {
    allSucceeded,
    isLoadingAny: COMPARE_MODES.some((mode) => state[mode].status === "loading"),
    columns,
    summary: {
      totalUnique: groups.length,
      allThreeCount: count((modes) => modes.length === 3),
      twoModesCount: count((modes) => modes.length === 2),
      exclusiveCounts: allSucceeded ? exclusiveCounts : null,
    },
  };
}

export const extractHitDocumentName = (hit: Hit, headTitle: string | undefined, fallback: string) =>
  headTitle?.trim() ||
  hit.relative_path?.split(/[\\/]/).filter(Boolean).at(-1)?.trim() ||
  hit.heading_path.at(-1)?.trim() ||
  fallback;
