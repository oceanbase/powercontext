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
import type { Nodes } from 'mdast';
import { fromMarkdown } from 'mdast-util-from-markdown';

for (const locale of ['en', 'zh']) {
  test(`${locale} integration overview links to Gateway installation`, async () => {
    const source = await readFile(new URL(`../../docs/${locale}/docs/integrations/index.md`, import.meta.url), 'utf8');
    const nodes: Nodes[] = [];
    function visit(node: Nodes): void {
      nodes.push(node);
      if ('children' in node) node.children.forEach(visit);
    }
    visit(fromMarkdown(source));
    const definitions = new Map(nodes.filter((node) => node.type === 'definition')
      .map((node) => [node.identifier, node.url]));
    const links = nodes.flatMap((node) => {
      const url = node.type === 'link' ? node.url
        : node.type === 'linkReference' ? definitions.get(node.identifier) : undefined;
      return url ? [url.split('#')[0]] : [];
    });
    assert.ok(links.includes('../operate/install-gateway.md'), 'Gateway installation must be discoverable');
  });

  for (const page of ['get-started/agent-install', 'integrations/index', 'integrations/minimax']) {
    test(`${locale}/${page} renders prose emphasis without literal bold markers`, async () => {
      const source = await readFile(new URL(`../../docs/${locale}/docs/${page}.md`, import.meta.url), 'utf8');
      const unresolved: string[] = [];
      function visit(node: Nodes): void {
        if (node.type === 'text' && node.value.includes('**')) {
          unresolved.push(`line ${node.position?.start.line}: ${node.value}`);
        }
        if ('children' in node) node.children.forEach(visit);
      }
      // Code spans and fenced examples remain code nodes, not prose to be emphasized.
      visit(fromMarkdown(source));
      assert.deepEqual(unresolved, []);
    });
  }
}
