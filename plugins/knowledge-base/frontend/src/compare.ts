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
export const compareModes = ["fts", "vector", "hybrid"] as const;
export type CompareMode = (typeof compareModes)[number];
export const hitKey = (hit: Hit) =>
  JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
// Ranks are compared by exact chunk identity; scores from different modes are not comparable.
export function matchRanks(results: Partial<Record<CompareMode, Hit[]>>) {
  const ranks = new Map<string, Partial<Record<CompareMode, number>>>();
  for (const mode of compareModes)
    results[mode]?.forEach((hit, index) => ranks.set(hitKey(hit), { ...ranks.get(hitKey(hit)), [mode]: index + 1 }));
  return ranks;
}
