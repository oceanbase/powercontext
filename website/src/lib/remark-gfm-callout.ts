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

type MdastNode = {
  type: string;
  value?: string;
  children?: MdastNode[];
  name?: string;
  attributes?: Array<{ type: string; name: string; value: string }>;
};

const ALERT_MARKER = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:[ \t]*\r?\n|[ \t]+|$)/i;

const ALERT_TYPE_MAP: Record<string, string> = {
  NOTE: 'info',
  TIP: 'idea',
  IMPORTANT: 'info',
  WARNING: 'warn',
  CAUTION: 'error',
};

function transformChildren(parent: MdastNode) {
  if (!Array.isArray(parent.children)) return;

  for (let i = 0; i < parent.children.length; i += 1) {
    const node = parent.children[i];
    if (node.type === 'blockquote' && Array.isArray(node.children) && node.children.length > 0) {
      const first = node.children[0];
      if (first.type === 'paragraph' && Array.isArray(first.children) && first.children.length > 0) {
        const firstChild = first.children[0];
        if (firstChild.type === 'text' && typeof firstChild.value === 'string') {
          const match = ALERT_MARKER.exec(firstChild.value);
          if (match) {
            const kind = match[1].toUpperCase();
            const calloutType = ALERT_TYPE_MAP[kind] ?? 'info';
            const remaining = firstChild.value.slice(match[0].length);
            if (remaining.length > 0) {
              firstChild.value = remaining;
            } else {
              first.children.shift();
              if (first.children[0]?.type === 'break') {
                first.children.shift();
              }
            }
            const children = first.children.length > 0 ? node.children : node.children.slice(1);
            parent.children[i] = {
              type: 'mdxJsxFlowElement',
              name: 'Callout',
              attributes: [{ type: 'mdxJsxAttribute', name: 'type', value: calloutType }],
              children,
            };
          }
        }
      }
    }
    transformChildren(parent.children[i]);
  }
}

/**
 * Convert GitHub-style alert blockquotes (`> [!NOTE]`, `> [!TIP]`, `> [!WARNING]`, `> [!CAUTION]`)
 * into Fumadocs `<Callout>` MDX components while preserving standard Markdown compatibility.
 */
export function remarkGfmCallout() {
  return (tree: MdastNode) => {
    transformChildren(tree);
  };
}
