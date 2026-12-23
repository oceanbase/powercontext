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
import { readFileSync } from 'node:fs';
import { contributors, getContributor } from '../src/lib/contributors';
import { evidenceUrl, profilePath } from '../src/lib/contributor-types';

test('published identities have stable, distinct cards and attributed records', () => {
  for (const values of [
    contributors.map((p) => p.login),
    contributors.map((p) => p.serial),
    contributors.map((p) => p.motif),
    ...(['en', 'zh'] as const).map((lang) => contributors.map((p) => p.nickname[lang])),
  ]) {
    assert.equal(new Set(values).size, values.length);
  }
  for (const person of contributors) {
    const { history } = getContributor(person.login)!;
    assert.ok(history.length);
    assert.equal(person.since, history.at(-1)!.date.slice(0, 10));
    assert.deepEqual(
      history.map((r) => r.date),
      history
        .map((r) => r.date)
        .sort()
        .reverse(),
    );
    assert.equal(new Set(history.map((r) => r.kind + r.id)).size, history.length);
    assert.ok(person.highlights.length <= 4);
    for (const record of person.highlights) assert.ok(history.includes(record));
  }
});

test('card numbers follow the date of the first contribution across all profiles', () => {
  const dates = [...contributors]
    .sort((left, right) => Number(left.serial) - Number(right.serial))
    .map((person) => getContributor(person.login)!.history.at(-1)!.date);
  assert.deepEqual(dates, [...dates].sort());
});

test('cards preserve issue attribution, representative work and Unicode URLs', () => {
  assert.equal(
    evidenceUrl(getContributor('jackie-cqz')!.summary.highlights[0]),
    'https://github.com/oceanbase/powercontext/pull/1752',
  );
  // The original reports must remain attributed even if this person later opens a PR.
  const reports = getContributor('jingtu666')!.history.filter((r) => r.kind === 'issue');
  for (const id of [1946, 1886, 1885, 1794, 1766, 1761, 1757, 1732, 1713]) {
    assert.ok(reports.some((report) => report.id === String(id)));
  }
  assert.equal(getContributor('伊修')?.summary.github, false);
  assert.equal(profilePath('zh', '伊修'), '/zh/contributor/%E4%BC%8A%E4%BF%AE/');
  assert.equal(getContributor('no-such-login'), undefined);
});

test('published roles match formal appointments, with PMC and Maintainer taking precedence over module ownership', () => {
  const governance = readFileSync(new URL('../../GOVERNANCE.md', import.meta.url), 'utf8');
  const register = readFileSync(new URL('../../MAINTAINERS.md', import.meta.url), 'utf8');
  const handles = (text: string) => [...text.matchAll(/\[@([^\]]+)\]/g)].map((match) => match[1].toLowerCase());
  const pmc = handles(governance.split('### PMC members\n')[1].split('### Maintainers\n')[0]);
  const maintainers = handles(governance.split('### Maintainers\n')[1].split('### Maintaining')[0]);
  const owners = register.split('\n')
    .filter((line) => line.startsWith('| ') && line.includes('`module:'))
    .flatMap((line) => handles(line.split('|')[3]));
  assert.ok(pmc.length && maintainers.length && owners.length, 'appointment rosters must not be empty');
  for (const person of contributors) {
    const login = person.login.toLowerCase();
    const expected = pmc.includes(login) ? 'PMC' : maintainers.includes(login) ? 'Maintainer'
      : owners.includes(login) ? 'Active Committer' : 'Contributor';
    assert.equal(person.role, expected, person.login);
  }
  assert.equal(getContributor('AlexStocks')?.summary.role, 'PMC');
  assert.equal(getContributor('PsiACE')?.summary.role, 'Maintainer');
  assert.equal(getContributor('beatenevo')?.summary.role, 'Active Committer');
  assert.equal(getContributor('jackie-cqz')?.summary.role, 'Contributor');
});
