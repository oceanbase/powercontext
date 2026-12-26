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
import { contributorSeal, sealMark, sealTitle, SEAL_CORE, SEAL_FAMILIES, SEAL_OUTER } from '../src/lib/contributor-seal';
import { contributors, getContributor } from '../src/lib/contributors';

const sha = (i: number) => `commit:${(BigInt(i + 1) * 0x9e3779b97f4a7c15n).toString(16).padStart(40, '0').slice(-40)}`;
const drawing = (seed: string) => JSON.stringify(contributorSeal(seed));
const radii = (d: string) => {
  const values = d.match(/-?[\d.]+/g)!.map(Number);
  return values.flatMap((x, i) => (i % 2 ? [] : [Math.hypot(x, values[i + 1])]));
};
const lines = (d: string) => d.split('M').length - 1;

test('a seed always engraves the same seal', () => {
  const seed = 'commit:97ef112ff09ec15b12b0143344cf1ff44121acd7';
  assert.deepEqual(contributorSeal(seed), contributorSeal(seed));
  assert.notEqual(drawing(seed), drawing('commit:97ef112ff09ec15b12b0143344cf1ff44121acd8'));
  assert.notEqual(drawing(seed), drawing(seed + ':zhengxiaofeng'));
});

test('a seal says where it comes from in both languages', () => {
  const seed = 'commit:97ef112ff09ec15b12b0143344cf1ff44121acd7';
  assert.equal(sealTitle(seed, 'en', 'a'), 'Seal seeded from commit 97ef112');
  assert.equal(sealTitle(seed + ':伊修', 'zh', '伊修'), '徽记种子：首个提交 97ef112');
  assert.equal(sealTitle('pull:2997', 'en', 'a'), 'Seal seeded from PR #2997');
  assert.equal(sealTitle('issue:12', 'zh', 'a'), '徽记种子：首次贡献 Issue #12');
  assert.equal(sealTitle('login:伊修', 'en', '伊修'), 'Contributor seal for 伊修');
  assert.equal(sealTitle('', 'zh', '伊修'), '专属贡献者徽记 · 伊修');
  assert.deepEqual([seed + ':伊修', 'pull:2997', 'issue:12', 'login:伊修'].map(sealMark), ['97ef112', 'PR #2997', 'ISSUE #12', '']);
});

test('different commits spread across every archetype, and no two seals are alike', () => {
  const seals = Array.from({ length: 600 }, (_, i) => contributorSeal(sha(i)));
  assert.equal(new Set(seals.map((seal) => JSON.stringify(seal.strokes))).size, seals.length);
  const counts = new Map<string, number>();
  for (const { family } of seals) counts.set(family, (counts.get(family) ?? 0) + 1);
  assert.deepEqual(new Set(counts.keys()), new Set(SEAL_FAMILIES));
  // Ten archetypes share the seals about evenly, and every archetype comes in several symmetries.
  assert.ok(Math.max(...counts.values()) <= seals.length / 6);
  for (const family of SEAL_FAMILIES) {
    assert.ok(new Set(seals.filter((seal) => seal.family === family).map((seal) => seal.fold)).size >= 3, family);
  }
  // Open figures and low symmetries are part of the range.
  assert.ok(seals.some((seal) => seal.fold === 2) && seals.some((seal) => seal.fold === 3));
  assert.ok(seals.some((seal) => seal.strokes.filter((s) => s.ink === 'main').every((s) => !s.d.includes('Z'))));
});

test('every seal stays on its stage and carries the same signature', () => {
  const seeds = [...Array.from({ length: 600 }, (_, i) => sha(i)), 'issue:12', 'pull:2997', 'login:伊修', ''];
  for (const seed of seeds) {
    const seal = contributorSeal(seed);
    for (const { d, width, ink } of seal.strokes) {
      assert.match(d, /^(M-?[\d.]+ -?[\d.]+(L-?[\d.]+ -?[\d.]+)+Z?)+$/);
      assert.ok(d.length < 40000);
      for (const radius of radii(d)) {
        assert.ok(radius + width / 2 <= SEAL_OUTER, `${seed} ${seal.family}: ${ink} at ${radius}`);
        // Nothing but the core comes near the center.
        if (ink !== 'core') assert.ok(radius - width / 2 > SEAL_CORE, `${seed} ${seal.family}: ${ink} at ${radius}`);
        else assert.ok(radius + width / 2 <= SEAL_CORE);
      }
    }
    for (const dot of seal.dots) {
      const radius = Math.hypot(dot.x, dot.y);
      assert.ok(radius - dot.r > SEAL_CORE && radius + dot.r <= SEAL_OUTER, `${seed}: ${radius}`);
    }
    // One core, and forty ticks for the forty hex digits of a commit hash.
    assert.equal(seal.strokes.filter((stroke) => stroke.ink === 'core').length, 1);
    const hash = seal.strokes.filter((stroke) => stroke.ink === 'hash');
    assert.equal(hash.length, 1);
    assert.equal(lines(hash[0].d), 40);
    // The hash ticks never run through the figure: they sit inside it on a dial or beyond it on a vernier.
    const ticks = radii(hash[0].d);
    const figure = seal.strokes.filter((s) => s.ink === 'main' || s.ink === 'second').flatMap((s) => radii(s.d));
    assert.ok(Math.max(...ticks) < Math.min(...figure) || Math.min(...ticks) > Math.max(...figure), `${seed} ${seal.family}`);
  }
});

test('a seal is a few clear lines rather than a mass of fine ones', () => {
  for (let i = 0; i < 600; i++) {
    const { strokes, family } = contributorSeal(sha(i));
    const figure = strokes.filter((stroke) => stroke.ink === 'main' || stroke.ink === 'second');
    assert.ok(figure.length >= 2 && figure.length <= 5, family);
    assert.ok(figure[0].ink === 'main' && figure[0].width >= 1.2, family);
    assert.ok(strokes.every((stroke) => stroke.width >= 0.5));
    assert.ok(figure.reduce((sum, stroke) => sum + lines(stroke.d), 0) <= 90, family);
  }
});

test('published seals come from first commits, fall back to first records and never repeat', () => {
  assert.equal(new Set(contributors.map((p) => p.seal)).size, contributors.length);
  assert.equal(new Set(contributors.map((p) => drawing(p.seal))).size, contributors.length);
  for (const person of contributors) {
    const { history } = getContributor(person.login)!;
    const first = history.findLast((r) => r.kind === 'commit') ?? history.at(-1)!;
    assert.ok([`${first.kind}:${first.id}`, `${first.kind}:${first.id}:${person.login}`].includes(person.seal));
  }
  const firstCommit = getContributor('yixius')!.history.findLast((r) => r.kind === 'commit')!.id;
  assert.equal(getContributor('yixius')!.summary.seal, `commit:${firstCommit}`);
  assert.equal(getContributor('伊修')!.summary.seal, `commit:${firstCommit}:伊修`);
  const reporter = contributors.find((person) => getContributor(person.login)!.history.every((item) => item.kind === 'issue'));
  assert.ok(reporter);
  assert.match(reporter.seal, /^issue:\d+$/);
});
