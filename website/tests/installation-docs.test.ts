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
import { test } from 'node:test';
import { getTableOfContents } from 'fumadocs-core/content/toc';
import type { Nodes } from 'mdast';
import { fromMarkdown } from 'mdast-util-from-markdown';
import { getPageMarkdownUrl } from '../src/lib/markdown';

function markdownNodes(source: string): Nodes[] {
  const nodes: Nodes[] = [];
  function visit(node: Nodes): void {
    nodes.push(node);
    if ('children' in node) node.children.forEach(visit);
  }
  visit(fromMarkdown(source));
  return nodes;
}

function linkTargets(nodes: Nodes[]): string[] {
  const definitions = new Map(nodes.filter((node) => node.type === 'definition')
    .map((node) => [node.identifier, node.url]));
  return nodes.flatMap((node) => {
    const url = node.type === 'link' ? node.url
      : node.type === 'linkReference' ? definitions.get(node.identifier) : undefined;
    return url ? [decodeURI(url)] : [];
  });
}

for (const locale of ['en', 'zh']) {
  const manualAnchor = locale === 'en' ? '#install-manually' : '#手动安装';
  const agentAnchor = locale === 'en' ? '#install-with-your-agent' : '#让-agent-安装';
  const agentMarkdownUrl = new URL(getPageMarkdownUrl({
    locale, slugs: ['docs', 'get-started', 'agent-install'],
  }).url, 'https://powercontext.oceanbase.io').href;

  test(`${locale} quickstart offers manual and Agent installation with a copyable Agent prompt`, async () => {
    const source = await readFile(new URL(`../../docs/${locale}/docs/get-started/quickstart.md`, import.meta.url), 'utf8');
    const nodes = markdownNodes(source);
    const links = linkTargets(nodes);
    const body = source.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '');
    const anchors = new Set(getTableOfContents(body).map((item) => decodeURI(item.url)));
    for (const anchor of [manualAnchor, agentAnchor]) {
      assert.ok(links.includes(anchor), `Quickstart must link to ${anchor}`);
      assert.ok(anchors.has(anchor), `Quickstart must provide the ${anchor} destination`);
    }
    assert.ok(links.includes('agent-install.md'), 'The Agent instructions must be discoverable');
    assert.ok(nodes.some((node) => node.type === 'code' && node.lang === 'text'
      && node.value.includes(agentMarkdownUrl)), 'The copyable prompt must use this locale’s Agent Markdown URL');
  });

  test(`${locale} Agent instructions use the manual steps without a recursive installation prompt`, async () => {
    const source = await readFile(new URL(`../../docs/${locale}/docs/get-started/agent-install.md`, import.meta.url), 'utf8');
    const nodes = markdownNodes(source);
    const manualMarkdownUrl = new URL(getPageMarkdownUrl({
      locale, slugs: ['docs', 'get-started', 'quickstart'],
    }).url, 'https://powercontext.oceanbase.io').href;
    assert.ok(linkTargets(nodes).includes(`${manualMarkdownUrl}${manualAnchor}`),
      'The Agent must follow the manual steps rather than return to the installation choice');
    assert.ok(!nodes.some((node) => node.type === 'code' && node.lang === 'text'
      && node.value.includes(agentMarkdownUrl)), 'The Agent instructions must not ask the Agent to read themselves');
  });

  test(`${locale} integration overview links to Gateway installation`, async () => {
    const source = await readFile(new URL(`../../docs/${locale}/docs/integrations/index.md`, import.meta.url), 'utf8');
    const links = linkTargets(markdownNodes(source)).map((url) => url.split('#')[0]);
    assert.ok(links.includes('../operate/install-gateway.md'), 'Gateway installation must be discoverable');
  });

  for (const page of ['get-started/quickstart', 'get-started/agent-install', 'integrations/index', 'integrations/minimax']) {
    test(`${locale}/${page} renders prose emphasis without literal bold markers`, async () => {
      const source = await readFile(new URL(`../../docs/${locale}/docs/${page}.md`, import.meta.url), 'utf8');
      const unresolved: string[] = [];
      for (const node of markdownNodes(source)) {
        if (node.type === 'text' && node.value.includes('**')) {
          unresolved.push(`line ${node.position?.start.line}: ${node.value}`);
        }
      }
      // Code spans and fenced examples remain code nodes, not prose to be emphasized.
      assert.deepEqual(unresolved, []);
    });
  }
}
