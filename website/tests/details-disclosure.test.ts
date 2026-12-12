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
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { remarkMdxMermaid } from 'fumadocs-core/mdx-plugins';
import { applyMdxPreset } from 'fumadocs-mdx/config';
import { createElement, type ReactNode } from 'react';
import * as runtime from 'react/jsx-runtime';
import { renderToStaticMarkup } from 'react-dom/server';
import { rehypeDetails } from '../src/lib/rehype-details';
import { rehypePlatformIcons } from '../src/lib/rehype-platform-icons';
import { rehypeTitleBadges } from '../src/lib/rehype-title-badges';
import { remarkGfmCallout } from '../src/lib/remark-gfm-callout';

const require = createRequire(import.meta.resolve('fumadocs-mdx/package.json'));

type Evaluate = (file: string, options: Record<string, unknown>) => Promise<{
  default: (props: { components?: Record<string, unknown> }) => ReactNode;
}>;

const repositoryDir = fileURLToPath(new URL('../../', import.meta.url));

function passthrough({ children }: { children?: ReactNode }) {
  return createElement('div', null, children);
}

async function renderMarkdown(source: string) {
  const { evaluate } = await import(pathToFileURL(require.resolve('@mdx-js/mdx')).href) as { evaluate: Evaluate };
  const options = await applyMdxPreset({
    remarkImageOptions: { useImport: false },
    remarkPlugins: [remarkGfmCallout, remarkMdxMermaid],
    rehypePlugins: [rehypeDetails, rehypePlatformIcons, rehypeTitleBadges],
  })('bundler');
  const { default: Content } = await evaluate(source, {
    ...options,
    ...runtime,
    development: false,
    format: 'md',
    baseUrl: import.meta.url,
  });
  return renderToStaticMarkup(createElement(Content, {
    components: { Callout: passthrough, Mermaid: passthrough, PlatformMention: passthrough },
  }));
}

function disclosure(markup: string, summary: string) {
  const summaryMarkup = `<summary>${summary}</summary>`;
  const summaryAt = markup.indexOf(summaryMarkup);
  assert.notEqual(summaryAt, -1, summary);
  const openAt = markup.lastIndexOf('<details', summaryAt);
  const closeAt = markup.indexOf('</details>', summaryAt);
  assert.ok(openAt !== -1 && closeAt > summaryAt);
  const block = markup.slice(openAt, closeAt + '</details>'.length);
  assert.match(block, /^<details>/);
  assert.equal(block.indexOf(summaryMarkup), '<details>'.length);
  return block;
}

test('a disclosure title stays visible and its body stays inside a collapsed details element', async () => {
  const markup = await renderMarkdown(`
<details><summary>展开查看从 test 库迁移到新库的步骤</summary>

1. 保持使用 \`test\` 并完成完整备份。

</details>
`);
  const block = disclosure(markup, '展开查看从 test 库迁移到新库的步骤');
  assert.match(block, /保持使用/);
  assert.match(block, /<code>test<\/code>/);
  assert.doesNotMatch(block, /<details[^>]*\sopen[\s>]/);
});

test('the published migration guide keeps expandable disclosures', async () => {
  const source = await readFile(path.join(repositoryDir, 'docs/zh/docs/operate/database-migrations.md'), 'utf8');
  const body = source.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n/, '');
  const titles = [...body.matchAll(/<summary>([^<]*)<\/summary>/g)].map((match) => match[1]);
  assert.ok(titles.length >= 4);
  const markup = await renderMarkdown(body);
  const constraints = disclosure(markup, '展开查看扩展列约束、字符集、OceanBase 堆表与 CHECK 反射细节');
  assert.match(constraints, /额外必填列与生成列/);
  assert.match(constraints, /<li>/);
  const revisions = disclosure(markup, '展开查看 s1401 至 v1_5_0_006 的逐项 Revision 变更说明');
  assert.match(revisions, /<table>/);
  assert.match(revisions, /pc_memory_artifact_archive/);
  for (const title of titles) {
    const block = disclosure(markup, title);
    assert.doesNotMatch(block, /<details[^>]*\sopen[\s>]/);
  }
  assert.equal(markup.match(/<details>/g)?.length, titles.length);
});
