/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { readPeople, readRecords } from '../data/contributors/snapshot';
import type { Contributor } from './contributor-types';

const people = readPeople();
const records = new Map(readRecords().map((record) => [record.id, record]));

function read(id: string | number) {
  const record = records.get(String(id));
  if (!record) throw new Error(`Unknown contribution: ${id}`);
  return record;
}

const profiles = people.map(({ featured, records: ids, ...person }) => {
  const history = ids.map(read).sort((a, b) => b.date.localeCompare(a.date));
  const highlights = [read(featured)];
  const seen = new Set([highlights[0].title.trim().toLowerCase()]);
  for (const item of history) {
    const title = item.title.trim().toLowerCase();
    if (seen.has(title) || (item.kind === 'commit' && /^merge (branch|pull request|remote-tracking branch)\b/.test(title))) continue;
    highlights.push(item);
    seen.add(title);
    if (highlights.length === 4) break;
  }
  const summary: Contributor = { ...person, seal: '', total: history.length, latest: history.slice(0, 3), highlights };
  return { summary, history };
});

// Each seal is seeded by the contributor's first commit, or by their first issue
// or pull request when they have no commit. Where profiles share that record,
// the lowest card number keeps the plain seed and the others add their login,
// so every seal is unique yet still names the true first contribution.
const claimed = new Set<string>();
for (const { summary, history } of [...profiles].sort((a, b) => Number(a.summary.serial) - Number(b.summary.serial))) {
  const first = history.findLast((r) => r.kind === 'commit') ?? history.at(-1)!;
  const seed = `${first.kind}:${first.id}`;
  summary.seal = claimed.has(seed) ? `${seed}:${summary.login}` : seed;
  claimed.add(seed);
}

export const contributors = profiles.map((profile) => profile.summary);
const profilesBySegment = new Map(profiles.flatMap((profile) =>
  [profile.summary.login, encodeURIComponent(profile.summary.login)].map((key) => [key, profile] as const)
));
export const getContributor = (segment: string) => profilesBySegment.get(segment);
