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
import type { Hit, Location } from "./types";

export const COMPARE_MODES = ["fts", "vector", "hybrid"] as const;
export type CompareMode = (typeof COMPARE_MODES)[number];
export const COMPARE_LIMIT = 5;
export const MAX_COMPARE_SCOPES = 20;

export const COMPARE_MODE_LABELS: Record<CompareMode, string> = {
  fts: "全文检索",
  vector: "向量检索",
  hybrid: "混合检索",
};

export type CompareSnapshot = {
  space: string;
  scopes: string[];
  query: string;
  scopeKey: string;
};

export type CompareModeState = {
  status: "idle" | "loading" | "success" | "error";
  hits: Hit[];
  error: unknown;
  attemptId: number;
};

export type CompareRunState = {
  runId: number;
  snapshot: CompareSnapshot;
  modes: Record<CompareMode, CompareModeState>;
  accessDeniedError: unknown;
};

export type MatchEntry = {
  key: string;
  ranks: Partial<Record<CompareMode, number>>;
  modes: CompareMode[];
  exclusiveMode: CompareMode | null;
};

export type ComparisonAnalysis = {
  allSucceeded: boolean;
  byKey: Record<string, MatchEntry>;
};

export type RetrieveFn = (
  space: string,
  scopes: string[],
  query: string,
  mode: CompareMode,
  limit: number,
) => Promise<{ hits: Hit[] }>;

export function canRunComparison(query: string, scopes: readonly string[]): boolean {
  return query.trim().length > 0 && scopes.length > 0 && scopes.length <= MAX_COMPARE_SCOPES;
}

export function buildScopeKey(
  space: string,
  scopes: readonly string[],
  query: string,
  changes: readonly unknown[],
): string {
  return JSON.stringify({
    space,
    scopes: [...scopes].sort(),
    query,
    changes,
  });
}

/**
 * Collision-free match key scoped to (knowledge base scope, document ID, revision, chunk ID).
 * Raw scores are never used or compared across modes.
 */
export function hitMatchKey(hit: Hit): string {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export function hitLocation(hit: Hit): Location {
  return {
    scope: hit.scope_id,
    id: hit.document.artifact_id,
    revision: hit.document.revision,
    chunk: hit.chunk_id,
  };
}

export function isForbiddenStatus(error: unknown): boolean {
  return typeof error === "object" && error !== null && "status" in error && (error as { status?: unknown }).status === 403;
}

export function unavailableRevisionMessage(revision: number, kind: "revision" | "chunk"): {
  message: string;
  description: string;
} {
  if (kind === "chunk") {
    return {
      message: `所请求的文档版本 v${revision} 中的分块不可用，未自动打开最新版本。`,
      description: "该分块可能已被移除或不可访问。请返回检索结果重试，或手动选择其他分块或版本。",
    };
  }
  return {
    message: `所请求的文档版本 v${revision} 不可用，未自动打开最新版本。`,
    description: "请返回检索结果重试，或在上方手动选择其他可用版本。",
  };
}

export function createInitialModes(status: "idle" | "loading", attemptId = 0): Record<CompareMode, CompareModeState> {
  return {
    fts: { status, hits: [], error: null, attemptId },
    vector: { status, hits: [], error: null, attemptId },
    hybrid: { status, hits: [], error: null, attemptId },
  };
}

/**
 * Analyze three ranked mode lists purely by order and (scope, doc, revision, chunk) identity.
 * Exclusive-match labels are withheld until all three modes succeed.
 */
export function analyzeComparison(modes: Record<CompareMode, CompareModeState>): ComparisonAnalysis {
  const allSucceeded = COMPARE_MODES.every((mode) => modes[mode].status === "success");
  const byKey: Record<string, MatchEntry> = {};

  for (const mode of COMPARE_MODES) {
    if (modes[mode].status !== "success") continue;
    const hits = modes[mode].hits;
    for (let index = 0; index < hits.length; index += 1) {
      const hit = hits[index];
      const key = hitMatchKey(hit);
      let entry = byKey[key];
      if (!entry) {
        entry = { key, ranks: {}, modes: [], exclusiveMode: null };
        byKey[key] = entry;
      }
      if (entry.ranks[mode] === undefined) {
        entry.ranks[mode] = index + 1;
        entry.modes.push(mode);
      }
    }
  }

  if (allSucceeded) {
    for (const entry of Object.values(byKey)) {
      if (entry.modes.length === 1) {
        entry.exclusiveMode = entry.modes[0];
      }
    }
  }

  return { allSucceeded, byKey };
}

export function formatRankSummary(entry: MatchEntry): string {
  return entry.modes.map((mode) => `${COMPARE_MODE_LABELS[mode]} #${entry.ranks[mode]}`).join(" · ");
}

export function formatMatchBadge(entry: MatchEntry, allSucceeded: boolean): {
  label: string;
  color: string;
} {
  if (allSucceeded) {
    if (entry.modes.length === COMPARE_MODES.length) {
      return { label: "3 种模式均命中", color: "green" };
    }
    if (entry.modes.length === 2) {
      return { label: "2 种模式命中", color: "blue" };
    }
    const mode = entry.exclusiveMode ?? entry.modes[0];
    return { label: `仅${COMPARE_MODE_LABELS[mode]}命中`, color: "gold" };
  }
  if (entry.modes.length >= 2) {
    return { label: `已成功模式中命中 ${entry.modes.length} 种`, color: "blue" };
  }
  return { label: "待全部模式成功后判断独占", color: "default" };
}

export function createCompareController(options: {
  retrieve: RetrieveFn;
  onChange: (state: CompareRunState | null) => void;
  onAccessDenied?: (error: unknown) => void;
  isForbidden?: (error: unknown) => boolean;
}) {
  const isForbidden = options.isForbidden ?? isForbiddenStatus;
  let state: CompareRunState | null = null;
  let nextRunId = 0;

  const emit = (next: CompareRunState | null) => {
    state = next;
    options.onChange(next);
  };

  const runMode = (runId: number, snapshot: CompareSnapshot, mode: CompareMode, attemptId: number) => {
    void options
      .retrieve(snapshot.space, snapshot.scopes, snapshot.query, mode, COMPARE_LIMIT)
      .then((response) => {
        if (!state || state.runId !== runId || state.modes[mode].attemptId !== attemptId) return;
        const hits = Array.isArray(response?.hits) ? response.hits.slice(0, COMPARE_LIMIT) : [];
        emit({
          ...state,
          modes: {
            ...state.modes,
            [mode]: {
              status: "success",
              hits,
              error: null,
              attemptId,
            },
          },
        });
      })
      .catch((error: unknown) => {
        if (!state || state.runId !== runId || state.modes[mode].attemptId !== attemptId) return;
        if (isForbidden(error)) {
          nextRunId += 1;
          emit({
            runId: nextRunId,
            snapshot,
            modes: createInitialModes("idle"),
            accessDeniedError: error,
          });
          options.onAccessDenied?.(error);
          return;
        }
        emit({
          ...state,
          modes: {
            ...state.modes,
            [mode]: {
              status: "error",
              hits: [],
              error,
              attemptId,
            },
          },
        });
      });
  };

  return {
    getState: () => state,
    start(snapshot: CompareSnapshot): boolean {
      if (!canRunComparison(snapshot.query, snapshot.scopes)) {
        return false;
      }
      const frozenSnapshot: CompareSnapshot = {
        space: snapshot.space,
        scopes: [...snapshot.scopes],
        query: snapshot.query,
        scopeKey: snapshot.scopeKey,
      };
      nextRunId += 1;
      const runId = nextRunId;
      emit({
        runId,
        snapshot: frozenSnapshot,
        modes: createInitialModes("loading", 1),
        accessDeniedError: null,
      });
      for (const mode of COMPARE_MODES) {
        runMode(runId, frozenSnapshot, mode, 1);
      }
      return true;
    },
    retry(mode: CompareMode): boolean {
      if (!state || state.accessDeniedError) return false;
      const current = state.modes[mode];
      if (current.status !== "error") return false;
      const attemptId = current.attemptId + 1;
      const runId = state.runId;
      const snapshot = state.snapshot;
      emit({
        ...state,
        modes: {
          ...state.modes,
          [mode]: {
            status: "loading",
            hits: [],
            error: null,
            attemptId,
          },
        },
      });
      runMode(runId, snapshot, mode, attemptId);
      return true;
    },
    clear() {
      nextRunId += 1;
      if (state !== null) {
        emit(null);
      }
    },
    clearOnAccessDenied(snapshot: CompareSnapshot, error: unknown) {
      nextRunId += 1;
      emit({
        runId: nextRunId,
        snapshot: {
          space: snapshot.space,
          scopes: [...snapshot.scopes],
          query: snapshot.query,
          scopeKey: snapshot.scopeKey,
        },
        modes: createInitialModes("idle"),
        accessDeniedError: error,
      });
    },
    dispose() {
      nextRunId += 1;
      state = null;
    },
  };
}
