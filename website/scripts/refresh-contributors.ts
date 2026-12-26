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

import { mkdir, writeFile } from 'node:fs/promises';
import { readPeople, readRecords, refreshedDirectory, reviewedDirectory, type Person } from '../src/data/contributors/snapshot';
import type { Evidence } from '../src/lib/contributor-types';

type Account = { id: number; login: string; type: string };
type Activity = Evidence & { authors: (Account | null)[] };
type Issue = { number: number; title: string; created_at: string; user: Account | null; pull_request?: object };
type Commit = {
  sha: string;
  node_id: string;
  author: Account | null;
  commit: { message: string; committer: { date: string } };
};

// Replay from the reviewed snapshot even after a skipped week or a clean checkout.
const lastIssue = 3274;
const since = '2026-12-14T10:33:45Z';
const repo = 'https://api.github.com/repos/oceanbase/powercontext';

async function github(url: string, token?: string, body?: string) {
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET',
    headers: {
      ...(token && { Authorization: `Bearer ${token}` }),
      ...(body && { 'Content-Type': 'application/json' }),
    },
    body,
    signal: AbortSignal.timeout(30_000),
  });
  if (!response.ok) throw new Error(`Contributor sync failed: GitHub HTTP ${response.status}`);
  return response;
}

async function* pages<T>(path: string, token?: string) {
  for (let page = 1; ; page++) {
    const response = await github(`${repo}/${path}&per_page=100&page=${page}`, token);
    const items: T[] = await response.json();
    if (!Array.isArray(items)) throw new Error('Invalid GitHub activity page');
    yield items;
    if (!response.headers.get('link')?.includes('rel="next"')) break;
  }
}

// REST exposes only the primary author. Ask GitHub to resolve co-authors,
// never assign a profile from a name or email in a commit message.
async function addCoauthors(commits: Map<string, Activity>, token: string) {
  const query = `query ($ids: [ID!]!) {
    nodes(ids: $ids) {
      ... on Commit {
        id
        authors(first: 100) {
          nodes { name user { login databaseId } }
          pageInfo { hasNextPage }
        }
      }
    }
  }`;
  const body = JSON.stringify({ query, variables: { ids: [...commits.keys()] } });
  const response = await github('https://api.github.com/graphql', token, body);
  const { data, errors } = await response.json();
  if (errors || data.nodes.length !== commits.size) throw new Error('Could not resolve GitHub commit authors');
  for (const { id, authors } of data.nodes) {
    if (authors.pageInfo.hasNextPage) throw new Error('Incomplete GitHub commit authors');
    for (const { name, user } of authors.nodes) {
      if (!user || /^(claude (code|opus|sonnet|haiku)|copilot|codex|chatgpt|gemini)\b/i.test(name)) continue;
      commits.get(id)!.authors.push({ id: user.databaseId, login: user.login, type: 'User' });
    }
  }
}

async function fetchActivity(token?: string) {
  const activity: Activity[] = [];
  const issues = 'issues?state=all&sort=created&direction=desc';
  let reachedSnapshot = false;
  for await (const page of pages<Issue>(issues, token)) {
    for (const item of page) {
      if (item.number <= lastIssue) continue;
      activity.push({
        id: String(item.number), kind: item.pull_request ? 'pull' : 'issue',
        date: item.created_at, title: item.title, authors: [item.user],
      });
    }
    reachedSnapshot = page.some((item) => item.number <= lastIssue);
    if (reachedSnapshot) break;
  }
  if (!reachedSnapshot) throw new Error('Incomplete GitHub issue history');

  for await (const page of pages<Commit>(`commits?sha=master&since=${since}`, token)) {
    const shared = new Map<string, Activity>();
    for (const { sha, node_id, commit, author } of page) {
      const record: Activity = {
        id: sha, kind: 'commit', date: commit.committer.date,
        title: commit.message.split(/\r?\n/, 1)[0], authors: [author],
      };
      activity.push(record);
      if (/^co-authored-by:/im.test(commit.message)) shared.set(node_id, record);
    }
    if (token && shared.size) await addCoauthors(shared, token);
  }
  return activity;
}

const artwork = {
  issue: { en: 'Issue', zh: '问题反馈', icon: 'circle-dot', gesture: 'inspect' },
  pull: { en: 'Pull Request', zh: '拉取请求', icon: 'git-pull-request', gesture: 'join' },
  commit: { en: 'Commit', zh: '代码提交', icon: 'git-commit-horizontal', gesture: 'type' },
};

function newPerson(author: Account, record: Evidence, serial: string): Person {
  const { en, zh, icon, gesture } = artwork[record.kind];
  const label = record.kind === 'commit' ? record.id.slice(0, 7) : '#' + record.id;
  return {
    login: author.login, avatarId: author.id, github: true, serial,
    role: 'Contributor', since: record.date.slice(0, 10), aliases: [],
    nickname: { en: `${en} ${label} · ${serial}`, zh: `${zh} ${label} · ${serial}` },
    motif: `auto-${icon}-${serial}`, gesture, ink: '#344e59', accent: '#f2cf9f',
    featured: record.id, records: [],
  };
}

export async function refreshContributors(token?: string) {
  const people = readPeople(reviewedDirectory);
  const records = readRecords(reviewedDirectory);
  const activity = await fetchActivity(token);
  const byId = new Map(people.map((person) => [person.avatarId, person]));
  const logins = new Set(people.map((person) => person.login.toLowerCase()));
  const known = new Set(records.map((record) => record.id));
  let serial = Math.max(...people.map((person) => Number(person.serial)), 0);
  activity.sort((a, b) => a.date.localeCompare(b.date) || a.id.localeCompare(b.id));
  for (const { authors, ...record } of activity) {
    if (known.has(record.id)) continue;
    const credited = new Set<number>();
    for (const author of authors) {
      if (!author || author.type !== 'User' || !Number.isSafeInteger(author.id)
        || !/^[a-z0-9-]+$/i.test(author.login) || author.login === 'ghost' || credited.has(author.id)) continue;
      let person = byId.get(author.id);
      if (!person) {
        const login = author.login.toLowerCase();
        if (logins.has(login)) throw new Error(`Conflicting GitHub identity: ${login}`);
        person = newPerson(author, record, String(++serial).padStart(4, '0'));
        people.push(person);
        logins.add(login);
        byId.set(author.id, person);
      }
      person.records.push(record.id);
      credited.add(author.id);
    }
    if (credited.size) {
      records.push(record);
      known.add(record.id);
    }
  }
  return { people, records };
}

if (import.meta.main) {
  const snapshot = await refreshContributors(process.env.GITHUB_TOKEN);
  await mkdir(refreshedDirectory, { recursive: true });
  for (const [name, rows] of Object.entries(snapshot)) {
    await writeFile(`${refreshedDirectory}/${name}.jsonl`, rows.map((row) => JSON.stringify(row)).join('\n') + '\n');
  }
  console.log(`Contributors: ${snapshot.people.length} (${snapshot.records.length} records)`);
}
