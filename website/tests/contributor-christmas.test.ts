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
import { runInNewContext } from 'node:vm';
import { renderToStaticMarkup } from 'react-dom/server';
import { createElement } from 'react';
import { CardFace } from '../src/components/contributors/card-face';
import { festiveStore, setFestive } from '../src/components/contributors/festive/use-festive';
import { ANNUAL_YEAR, KEYWORD_LIMIT, annualKeyword } from '../src/lib/contributor-annual';
import type { Evidence } from '../src/lib/contributor-types';
import { contributors, getContributor } from '../src/lib/contributors';
import { FESTIVE_CHRISTMAS_ENABLED, FESTIVE_STORAGE_KEY, festiveScript, resolveFestive, withoutFestiveParameters } from '../src/lib/festive';

const keywordOf = (login: string) => annualKeyword(getContributor(login)!.summary, getContributor(login)!.history);
const record = (title: string, kind: Evidence['kind'] = 'pull', date = '2026-08-01T00:00:00Z'): Evidence => ({ id: title, kind, title, date });
const newcomer = { serial: '9999', since: '2026-08-01' };

test('every contributor has a bilingual keyword that fits the card', () => {
  for (const { login } of contributors) {
    const { zh, en, icon } = keywordOf(login);
    assert.ok(zh && [...zh].length <= KEYWORD_LIMIT.zh, `${login}: ${zh}`);
    assert.ok(en && en.length <= KEYWORD_LIMIT.en, `${login}: ${en}`);
    assert.ok(['snowflake', 'pine', 'sparkle'].includes(icon));
  }
});

test('a keyword follows from the history alone, whatever its order', () => {
  for (const { login } of contributors) {
    const { summary, history } = getContributor(login)!;
    assert.deepEqual(annualKeyword(summary, [...history].reverse()), keywordOf(login));
  }
});

test('contributors who were only here before this year are credited for the year they came', () => {
  const early = contributors.filter(({ login }) => getContributor(login)!.history.every((r) => r.date < String(ANNUAL_YEAR)));
  assert.ok(early.length);
  for (const { login, since } of early) {
    assert.deepEqual(keywordOf(login), { year: Number(since.slice(0, 4)), zh: '最早点亮炉火', en: 'First Spark', icon: 'sparkle' });
  }
});

test('a keyword names a year its contributor was active in', () => {
  for (const { login, since } of contributors) {
    const active = getContributor(login)!.history.some((r) => r.date.startsWith(String(ANNUAL_YEAR)));
    assert.equal(keywordOf(login).year, active ? ANNUAL_YEAR : Number(since.slice(0, 4)), login);
  }
  // A later refresh also brings people who joined after the year the keywords were made for.
  const later = annualKeyword({ serial: '9999', since: '2027-03-01' }, [record('feat(desktop): add a tray menu', 'pull', '2027-03-01T00:00:00Z')]);
  assert.deepEqual([later.year, later.en], [2027, 'Right on the Desk']);
});

test('only a fix that answers their own report credits someone with both', () => {
  const report = record('bug(sqlite): avoid N+1 probes during vector completeness checks', 'issue', '2026-08-01T00:00:00Z');
  const both = (...history: Evidence[]) => annualKeyword(newcomer, history).en === 'Found It, Fixed It';
  assert.ok(both(report, record('fix(sqlite): batch vector completeness checks', 'pull', '2026-08-02T00:00:00Z')));
  assert.ok(both({ ...report, id: '1631' }, record('fix: batch the probes (closes #1631)', 'pull', '2026-08-02T00:00:00Z')));
  // An unrelated fix, new work, or a fix that came before the report.
  assert.ok(!both(report, record('fix(cli): keep the exit code', 'pull', '2026-08-02T00:00:00Z')));
  assert.ok(!both(report, record('feat: add vector completeness checks', 'pull', '2026-08-02T00:00:00Z')));
  assert.ok(!both(report, record('fix(sqlite): batch vector completeness checks', 'pull', '2026-07-01T00:00:00Z')));
});

test('a rarer field outweighs one that everybody touches', () => {
  const history = [
    ...Array.from({ length: 12 }, (_, i) => record(`feat(memory): change ${i}`)),
    ...Array.from({ length: 10 }, (_, i) => record(`feat(knowledge-base): change ${i}`)),
  ];
  assert.equal(annualKeyword(newcomer, history).en, 'Sharp Page Finder');
});

test('work done this year decides the keyword', () => {
  const words = (...history: Evidence[]) => annualKeyword(newcomer, history).en;
  assert.equal(words(record('feat(desktop): add a tray menu')), 'Right on the Desk');
  assert.equal(words(record('fix(desktop): keep the window size')), 'Window Edge Polisher');
  assert.equal(words(record('bug: desktop window flickers', 'issue')), 'Desktop Test Pilot');
  // Last year's work does not count towards this year's keyword.
  assert.equal(words(record('feat(desktop): add a tray menu', 'pull', '2025-12-30T00:00:00Z'), record('feat(gateway): retry')), 'Steady Signal Relay');
});

test('a newly added profile gets a keyword even when its titles say little', () => {
  assert.equal(annualKeyword(newcomer, [record('update')]).zh, '亲手添上一笔');
  assert.equal(annualKeyword(newcomer, [record('a question', 'issue')]).zh, '给社区递张纸条');
  const december = { serial: '9999', since: '2026-12-20' };
  assert.equal(annualKeyword(december, [record('feat(cli): add a flag', 'pull', '2026-12-20T00:00:00Z')]).zh, '岁末添把新柴');
});

test('without a known field, only a bug report or a fix is called one', () => {
  // Only the records named here count, so later contributions by the same people cannot change the outcome.
  const from = (login: string, ...ids: string[]) => {
    const { summary, history } = getContributor(login)!;
    const records = history.filter(({ id }) => ids.includes(String(id)));
    assert.equal(records.length, ids.length, login);
    return annualKeyword(summary, records).en;
  };
  // A sponsorship inquiry, a feature request and a question are not bug reports; new skills are not fixes.
  assert.equal(from('LeoYeAI', '939'), 'Left a Good Note');
  assert.equal(from('lovejones2914-spec', '1474'), 'Left a Good Note');
  assert.equal(from('kwinHou', '389'), 'Left a Good Note');
  assert.equal(from('Sure6666666', '2319', '2320'), 'Made Their Mark');
  assert.equal(from('stakeswky', '261'), 'Hands-On Fixer');

  const issue = (title: string) => annualKeyword(newcomer, [record(title, 'issue')]).en;
  assert.equal(issue('[Bug]: the button does nothing'), 'Early Bug Lantern');
  assert.equal(issue('Startup crashes on a fresh laptop'), 'Early Bug Lantern');
  assert.equal(issue('Error when opening the settings page'), 'Early Bug Lantern');
  assert.equal(issue('TypeError after pressing the button'), 'Early Bug Lantern');
  assert.equal(issue('[Question]: what does this error mean?'), 'Left a Good Note');
  assert.equal(issue('How can I translate error messages?'), 'Left a Good Note');
  assert.equal(issue('Friendlier error messages'), 'Left a Good Note');
  assert.equal(annualKeyword(newcomer, [record('fix: keep the button in view')]).en, 'Hands-On Fixer');
  assert.equal(annualKeyword(newcomer, [record('Fixed the button on small screens')]).en, 'Hands-On Fixer');
  assert.equal(annualKeyword(newcomer, [record('feat: support fixed-size chunks')]).en, 'Made Their Mark');
  assert.equal(annualKeyword(newcomer, [record('feat: add a button'), record('fix: align it')]).en, 'Made Their Mark');
});

test('the look follows the site flag, then the address, then the saved choice, then the default', () => {
  // The flag is passed in, so these hold after the season too, when the site's own flag is off.
  const inSeason = (visit: { search?: string; stored?: string }) => resolveFestive({ enabled: true, ...visit });
  assert.equal(inSeason({}), true);
  assert.equal(inSeason({ stored: 'off' }), false);
  assert.equal(inSeason({ stored: 'off', search: '?xmas=1' }), true);
  assert.equal(inSeason({ stored: 'on', search: '?christmas=0' }), false);
  assert.equal(inSeason({ search: '?xmas=0&christmas=1' }), false);
  assert.equal(inSeason({ stored: 'off', search: '?xmas=maybe' }), false);
  assert.equal(resolveFestive({ enabled: false, stored: 'on', search: '?xmas=1' }), false);
});

test('a choice made on the page removes only the parameter that would override it', () => {
  assert.equal(withoutFestiveParameters('https://example.com/zh/contributor/?q=a&xmas=0&christmas=1#deck'), '/zh/contributor/?q=a#deck');
});

test('Forward onto an address with ?xmas=1 turns the look back on', { skip: !FESTIVE_CHRISTMAS_ENABLED }, () => {
  // A session history like the browser's: replacing keeps the entries ahead, and moving fires `popstate`.
  const entries = ['/en/contributor/LeoYeAI/?xmas=1'];
  let at = 0;
  const events = new EventTarget();
  const saved = new Map<string, string>();
  const url = () => new URL(entries[at], 'https://example.com');
  const go = (by: number) => {
    at += by;
    events.dispatchEvent(new Event('popstate'));
  };
  const browser = {
    window: events,
    location: {
      get href() { return url().href; },
      get pathname() { return url().pathname; },
      get search() { return url().search; },
      get hash() { return url().hash; },
    },
    history: { state: null, replaceState: (_: unknown, __: string, to: string) => void (entries[at] = to) },
    localStorage: { getItem: (key: string) => saved.get(key) ?? null, setItem: (key: string, value: string) => void saved.set(key, value) },
  };
  const before = Object.keys(browser).map((name) => [name, Object.getOwnPropertyDescriptor(globalThis, name)] as const);
  for (const [name, value] of Object.entries(browser)) Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  try {
    let changes = 0;
    const unsubscribe = festiveStore.subscribe(() => changes++);
    assert.equal(festiveStore.snapshot(), true);
    entries.push('/en/contributor/LeoYeAI/?xmas=1#history');
    go(1);
    go(-1);
    setFestive(false);
    assert.equal(entries[at], '/en/contributor/LeoYeAI/');
    assert.equal(festiveStore.snapshot(), false);
    go(1);
    assert.equal(url().search + url().hash, '?xmas=1#history');
    assert.equal(festiveStore.snapshot(), true);
    assert.equal(changes, 2);
    // Back at the clean address the saved choice holds, and nothing listens once the page is gone.
    go(-1);
    assert.equal(festiveStore.snapshot(), false);
    unsubscribe();
    go(1);
    assert.equal(changes, 3);
  } finally {
    for (const [name, descriptor] of before) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else Reflect.deleteProperty(globalThis, name);
    }
  }
});

test('the script that runs before the first paint reaches the same decision as the page', () => {
  for (const search of ['', '?xmas=1', '?xmas=0', '?christmas=0', '?xmas=2&christmas=1', '?xmas=0&christmas=1']) {
    for (const stored of [null, 'on', 'off']) {
      const dataset: Record<string, string> = {};
      runInNewContext(festiveScript, {
        URLSearchParams,
        location: { search },
        localStorage: { getItem: (key: string) => (key === FESTIVE_STORAGE_KEY ? stored : null) },
        document: { documentElement: { dataset } },
      });
      assert.equal(dataset.xmas, resolveFestive({ enabled: true, search, stored }) ? 'on' : 'off', `${search} ${stored}`);
    }
  }
});

test('the Christmas card is self-contained and the everyday card carries none of it', () => {
  const person = { ...getContributor('PsiACE')!.summary, annual: keywordOf('PsiACE') };
  const draw = (festive: boolean) => renderToStaticMarkup(createElement(CardFace, { person, lang: 'zh', festive }));
  const festive = draw(true);
  assert.ok(festive.includes(person.annual.zh));
  // A saved card is one SVG on its own: it cannot reach symbols defined elsewhere on the page.
  assert.doesNotMatch(festive, /<use\b/);
  assert.doesNotMatch(draw(false), new RegExp(`festive-only|${person.annual.zh}`));
});
