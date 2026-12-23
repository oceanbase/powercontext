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

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fetchActivity, mergeActivity, type Activity } from '../scripts/contributor-activity';
import { readPeople, reviewedDirectory, type Person } from '../src/data/contributors/snapshot';
import type { Evidence } from '../src/lib/contributor-types';

const user = { id: 123, login: 'new-user', type: 'User' };
const date = '2026-12-20T10:00:00Z';

test('weekly replay preserves curated cards and credits each GitHub account once per record', () => {
  const original = readPeople(reviewedDirectory)[0];
  const people = [structuredClone(original)];
  const records: Evidence[] = [];
  const shared: Activity = {
    id: 'a'.repeat(40), kind: 'commit', title: 'Shared change', date,
    authors: [user, user, { ...user, login: 'renamed', id: original.avatarId! }, null],
  };
  const activity: Activity[] = [
    shared,
    { id: '4000', kind: 'issue', title: 'Earlier issue', date: '2026-12-18T00:00:00Z', authors: [user] },
    { id: '4001', kind: 'pull', title: 'Bot', date, authors: [{ ...user, id: 456, type: 'Bot' }] },
  ];
  mergeActivity(people, records, activity);
  mergeActivity(people, records, activity);
  assert.equal(people.length, 2);
  assert.deepEqual(people[0], { ...original, records: [...original.records, shared.id] });
  assert.deepEqual(people[1].records, ['4000', shared.id]);
  assert.equal(people[1].since, '2026-12-18');
  assert.equal(people[1].featured, '4000');
  assert.equal(people[1].serial, String(Number(original.serial) + 1).padStart(4, '0'));
  assert.equal(records.length, 2);
});

test('a clean build follows pagination, includes closed PRs and resolves linked co-authors', async (t) => {
  const sha = 'b'.repeat(40);
  const next = { headers: { link: '<https://api.github.com/>; rel="next"' } };
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    assert.equal(new Headers(options.headers).get('Authorization'), 'Bearer test');
    const { pathname, searchParams } = new URL(url);
    const first = searchParams.get('page') === '1';
    if (pathname.endsWith('/issues')) {
      assert.equal(searchParams.get('state'), 'all');
      const issue = { number: 4001, created_at: date, title: 'Report', user };
      if (first) return Response.json([{ ...issue, number: 4002, pull_request: {} }], next);
      return Response.json([issue, { ...issue, number: 3274 }]);
    }
    if (pathname.endsWith('/commits')) {
      if (first) return Response.json([{ sha: 'c'.repeat(40), author: null, commit: { message: 'Unlinked', committer: { date } } }], next);
      const message = 'Change\n\nCo-authored-by: Example <example@example.com>';
      return Response.json([{ sha, node_id: 'node', author: user, commit: { message, committer: { date } } }]);
    }
    assert.equal(pathname, '/graphql');
    const nodes = [
      { name: 'Example', user: { login: 'coauthor', databaseId: 456 } },
      { name: 'Claude Opus', user: { login: 'assistant', databaseId: 789 } },
      { user: null },
    ];
    return Response.json({ data: { nodes: [{ id: 'node', authors: { nodes, pageInfo: { hasNextPage: false } } }] } });
  });
  const people: Person[] = [];
  const records: Evidence[] = [];
  mergeActivity(people, records, await fetchActivity('test'));
  assert.deepEqual(people.map((person) => person.login), ['new-user', 'coauthor']);
  assert.deepEqual(people[1].records, [sha]);
  assert.deepEqual(records.map((record) => record.kind), ['issue', 'pull', 'commit']);
  assert.equal(records[2].title, 'Change');
});

test('a failed page aborts the refresh instead of publishing a partial directory', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 403 }));
  await assert.rejects(fetchActivity(), /GitHub HTTP 403/);
});

test('a truncated response cannot silently revert the site to the reviewed snapshot', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]));
  await assert.rejects(fetchActivity(), /Incomplete GitHub issue history/);
});
