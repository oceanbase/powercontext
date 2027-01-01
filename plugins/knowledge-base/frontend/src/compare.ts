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

export const COMPARE_MODE_LABELS: Record<CompareMode, string> = {
  fts: "全文检索",
  vector: "向量检索",
  hybrid: "混合检索",
};

export const COMPARE_MODE_SHORT_LABELS: Record<CompareMode, string> = {
  fts: "全文",
  vector: "向量",
  hybrid: "混合",
};

export type ModeColumnState =
  | { status: "loading"; hits?: undefined; error?: undefined }
  | { status: "success"; hits: Hit[]; error?: undefined }
  | { status: "error"; hits?: undefined; error: unknown };

export type CompareColumns = Record<CompareMode, ModeColumnState>;

export function canRunRetrieval(query: string, scopes: string[]): boolean {
  return query.trim().length > 0 && scopes.length > 0 && scopes.length <= MAX_COMPARE_SCOPES;
}

export function hitIdentityKey(hit: Hit): string {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export type MatchBadgeKind = "all" | "shared" | "exclusive" | "pending";

export type HitMatchInfo = {
  key: string;
  ranksByMode: Partial<Record<CompareMode, number>>;
  matchedModes: CompareMode[];
  kind: MatchBadgeKind;
  badgeLabel: string | null;
  rankSummary: string | null;
};

export type ModeHitEntry = {
  hit: Hit;
  rank: number;
  match: HitMatchInfo;
};

export type ComparisonAnalysis = {
  allSucceeded: boolean;
  anyLoading: boolean;
  anyError: boolean;
  entriesByMode: Record<CompareMode, ModeHitEntry[]>;
};

export function analyzeComparison(columns: CompareColumns): ComparisonAnalysis {
  const allSucceeded = COMPARE_MODES.every((mode) => columns[mode].status === "success");
  const anyLoading = COMPARE_MODES.some((mode) => columns[mode].status === "loading");
  const anyError = COMPARE_MODES.some((mode) => columns[mode].status === "error");

  const topHitsByMode: Record<CompareMode, Hit[]> = {
    fts: columns.fts.status === "success" ? columns.fts.hits.slice(0, COMPARE_LIMIT) : [],
    vector: columns.vector.status === "success" ? columns.vector.hits.slice(0, COMPARE_LIMIT) : [],
    hybrid: columns.hybrid.status === "success" ? columns.hybrid.hits.slice(0, COMPARE_LIMIT) : [],
  };

  const ranksMap = new Map<string, Partial<Record<CompareMode, number>>>();
  for (const mode of COMPARE_MODES) {
    topHitsByMode[mode].forEach((hit, index) => {
      const key = hitIdentityKey(hit);
      let ranks = ranksMap.get(key);
      if (!ranks) {
        ranks = {};
        ranksMap.set(key, ranks);
      }
      if (ranks[mode] === undefined) {
        ranks[mode] = index + 1;
      }
    });
  }

  const matchInfoByKey = new Map<string, HitMatchInfo>();
  for (const [key, ranksByMode] of ranksMap.entries()) {
    const matchedModes = COMPARE_MODES.filter((mode) => ranksByMode[mode] !== undefined);
    const rankSummary =
      matchedModes.length >= 2
        ? matchedModes.map((mode) => `${COMPARE_MODE_SHORT_LABELS[mode]} #${ranksByMode[mode]}`).join(" · ")
        : null;

    let kind: MatchBadgeKind;
    let badgeLabel: string | null;
    if (matchedModes.length === COMPARE_MODES.length) {
      kind = "all";
      badgeLabel = "三路命中";
    } else if (matchedModes.length >= 2) {
      kind = "shared";
      const pair = matchedModes.map((mode) => COMPARE_MODE_SHORT_LABELS[mode]).join(" + ");
      badgeLabel = allSucceeded ? `两路命中（${pair}）` : `共同命中（${pair}）`;
    } else if (allSucceeded) {
      kind = "exclusive";
      badgeLabel = `仅${COMPARE_MODE_LABELS[matchedModes[0]]}`;
    } else {
      // Withhold exclusive-match labels until all three modes have succeeded.
      kind = "pending";
      badgeLabel = null;
    }

    matchInfoByKey.set(key, {
      key,
      ranksByMode,
      matchedModes,
      kind,
      badgeLabel,
      rankSummary,
    });
  }

  const entriesByMode: Record<CompareMode, ModeHitEntry[]> = {
    fts: [],
    vector: [],
    hybrid: [],
  };
  for (const mode of COMPARE_MODES) {
    entriesByMode[mode] = topHitsByMode[mode].map((hit, index) => ({
      hit,
      rank: index + 1,
      match: matchInfoByKey.get(hitIdentityKey(hit))!,
    }));
  }

  return {
    allSucceeded,
    anyLoading,
    anyError,
    entriesByMode,
  };
}
