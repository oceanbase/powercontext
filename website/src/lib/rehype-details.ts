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

type HastNode = {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
};

const COMBINED_OPEN = /^<details>\s*<summary>([^<]*)<\/summary>\s*$/i;
const DETAILS_OPEN = /^<details>\s*$/i;
const SUMMARY_ONLY = /^<summary>([^<]*)<\/summary>\s*$/i;
const DETAILS_CLOSE = /^<\/details>\s*$/i;

function element(tagName: string, children: HastNode[]): HastNode {
  return { type: 'element', tagName, properties: {}, children };
}

function summaryText(value: string | undefined): string | undefined {
  const match = SUMMARY_ONLY.exec(value?.trim() ?? '');
  return match ? match[1].trim() : undefined;
}

/**
 * Markdown files compile with MDX's `md` format, which drops raw HTML.
 * A `<details>` block is therefore two raw tags around ordinary Markdown,
 * and both the disclosure and its summary title disappear. Rebuild those
 * two tags as elements so the title stays visible and the section can collapse.
 */
export function rehypeDetails() {
  return (tree: HastNode) => {
    wrap(tree);
  };
}

function wrap(parent: HastNode) {
  const children = parent.children;
  if (!children) return;
  const next: HastNode[] = [];
  for (let index = 0; index < children.length; index += 1) {
    const node = children[index];
    const opened = openDetails(children, index);
    if (!opened) {
      wrap(node);
      next.push(node);
      continue;
    }
    const body = children.slice(opened.contentStart, opened.closeAt);
    for (const child of body) wrap(child);
    next.push(element('details', [
      element('summary', [{ type: 'text', value: opened.summary }]),
      ...body,
    ]));
    index = opened.closeAt;
  }
  parent.children = next;
}

function openDetails(children: HastNode[], index: number) {
  const node = children[index];
  if (node.type !== 'raw') return undefined;
  const trimmed = node.value?.trim() ?? '';
  const combined = COMBINED_OPEN.exec(trimmed);
  let summary: string | undefined;
  let contentStart = index + 1;
  if (combined) {
    summary = combined[1].trim();
  } else if (DETAILS_OPEN.test(trimmed)) {
    while (contentStart < children.length && isBlank(children[contentStart])) contentStart += 1;
    summary = summaryText(children[contentStart]?.value);
    if (summary === undefined || children[contentStart]?.type !== 'raw') return undefined;
    contentStart += 1;
  } else {
    return undefined;
  }
  for (let cursor = contentStart; cursor < children.length; cursor += 1) {
    const child = children[cursor];
    if (child.type === 'raw' && DETAILS_CLOSE.test(child.value?.trim() ?? '')) {
      return { summary, contentStart, closeAt: cursor };
    }
  }
  return undefined;
}

function isBlank(node: HastNode) {
  return node.type === 'text' && /^\s*$/.test(node.value ?? '');
}
