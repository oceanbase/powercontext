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
  name?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
  attributes?: Array<{ type: string; name: string; value: string }>;
};

// "Windows contain" and "Windows without" begin sentences about evidence windows, not the system.
const SYSTEM = /(?<![\w.-])(?:macOS|Linux|Windows(?!\s+(?:contain|without)\b))(?![\w-])/g;
const SKIPPED = new Set(['a', 'code', 'pre', 'svg', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'Mermaid']);
const BLOCKS = new Set(['p', 'li', 'td', 'th', 'dt', 'dd', 'summary']);

function mark(node: HastNode, seen: Set<string>) {
  node.children = node.children?.flatMap((child): HastNode[] => {
    if (child.type === 'text' && child.value) {
      const parts: HastNode[] = [];
      let end = 0;
      for (const { 0: value, index } of child.value.matchAll(SYSTEM)) {
        if (seen.has(value)) continue;
        seen.add(value);
        if (index > end) parts.push({ type: 'text', value: child.value.slice(end, index) });
        parts.push({
          type: 'mdxJsxTextElement',
          name: 'PlatformMention',
          attributes: [{ type: 'mdxJsxAttribute', name: 'name', value: value.toLowerCase() }],
          children: [{ type: 'text', value }],
        });
        end = index + value.length;
      }
      if (end === 0) return [child];
      if (end < child.value.length) parts.push({ type: 'text', value: child.value.slice(end) });
      return parts;
    }
    if (!SKIPPED.has(child.tagName ?? child.name ?? '')) {
      const block = BLOCKS.has(child.tagName ?? '') || child.type === 'mdxJsxFlowElement';
      mark(child, block ? new Set() : seen);
      // A tab lays its children out in a row; keep its label one item.
      if (child.name === 'CodeBlockTabsTrigger' && child.children) {
        child.children = [{ type: 'element', tagName: 'span', properties: {}, children: child.children }];
      }
    }
    return [child];
  });
}

/** Put an operating system's mark before its first mention in each block of text. */
export function rehypePlatformIcons() {
  return (tree: HastNode, file: { path?: string }) => {
    // RFCs are records of a decision; leave their text as written.
    if (!/[\\/]rfcs[\\/]/.test(file.path ?? '')) mark(tree, new Set());
  };
}
