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
import { matchRanks, hitKey } from "../src/compare.ts";

const hit = (chunk, revision = 1, scope = "kb") => ({
  scope_id: scope,
  document: { artifact_id: "doc", revision, scope_id: scope },
  chunk_id: chunk,
});

test("ranks each chunk by its position in every mode that returned it", () => {
  const [a, b, c] = [hit("A"), hit("B"), hit("C")];
  const ranks = matchRanks({ fts: [a, b], vector: [b, c], hybrid: [b, a] });
  assert.deepEqual(ranks.get(hitKey(b)), { fts: 2, vector: 1, hybrid: 1 });
  assert.deepEqual(ranks.get(hitKey(c)), { vector: 2 });
  assert.deepEqual(ranks.get(hitKey(a)), { fts: 1, hybrid: 2 });
});

test("keeps revisions and knowledge bases apart for the same chunk ID", () => {
  const ranks = matchRanks({ fts: [hit("A", 1)], vector: [hit("A", 2)], hybrid: [hit("A", 1, "other")] });
  assert.equal(ranks.size, 3);
  assert.deepEqual(ranks.get(hitKey(hit("A", 2))), { vector: 1 });
});

test("ignores modes that have no result", () => {
  assert.deepEqual(matchRanks({ fts: [hit("A")], vector: undefined }).get(hitKey(hit("A"))), { fts: 1 });
});
