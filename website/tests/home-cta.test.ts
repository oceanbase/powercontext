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
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { HomeHero } from '../src/components/home/home-hero';
import { getHomeContent } from '../src/lib/home-content';

const expected = {
  en: { label: 'Quickstart', href: '/en/docs/get-started/quickstart' },
  zh: { label: '快速开始', href: '/zh/docs/get-started/quickstart' },
} as const;

for (const lang of ['en', 'zh'] as const) {
  test(`Home (${lang}) primary call to action uses the concise Quickstart label`, async () => {
    const home = await getHomeContent(lang);
    assert.equal(home.hero.action.label, expected[lang].label);
    assert.equal(home.hero.action.href, `${lang}/docs/get-started/quickstart/`);

    const markup = renderToStaticMarkup(createElement(HomeHero, {
      home, lang, contributors: [], stars: null,
    }));
    const href = expected[lang].href;
    const start = markup.indexOf(`href="${href}"`);
    assert.notEqual(start, -1, `The primary call to action must link to ${href}`);
    const anchor = markup.slice(markup.lastIndexOf('<a', start), markup.indexOf('</a>', start));
    assert.ok(anchor.includes(`>${expected[lang].label} <`),
      `The primary call to action must be labeled ${expected[lang].label}`);
  });
}
