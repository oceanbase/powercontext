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

import people from '../data/contributors/people.json';
import source from '../data/contributors/records.json';
import type { Contributor, Evidence } from './contributor-types';

const records = new Map(Object.entries(source).map(([id, [kind, title, date]]) =>
  [id, { id, kind: kind as Evidence['kind'], title, date }] as const));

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
  const summary: Contributor = { ...person, total: history.length, latest: history.slice(0, 3), highlights };
  return { summary, history };
});

export const contributors = profiles.map((profile) => profile.summary);
const profilesBySegment = new Map(profiles.flatMap((profile) =>
  [profile.summary.login, encodeURIComponent(profile.summary.login)].map((key) => [key, profile] as const)
));
export const getContributor = (segment: string) => profilesBySegment.get(segment);
