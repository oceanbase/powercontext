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

/** A paragraph holding only statuses, such as `community` · `experimental`. */
function isBadgeLine(node: HastNode | undefined) {
  const children = node?.tagName === 'p' ? node.children ?? [] : [];
  return children.some((child) => child.tagName === 'code')
    && children.every((child) => child.tagName === 'code' || (child.type === 'text' && /^[\s·]*$/.test(child.value ?? '')));
}

/** Set the status line that follows a page's title beside it. */
export function rehypeTitleBadges() {
  return (tree: HastNode) => {
    const children = tree.children ?? [];
    const title = children.findIndex((node) => node.tagName === 'h1');
    if (title === -1) return;
    const next = children.findIndex((node, index) => index > title && node.type !== 'text');
    const badges = children[next];
    if (!isBadgeLine(badges)) return;
    badges.children = badges.children?.filter((child) => child.tagName === 'code');
    children.splice(title, next - title + 1, {
      type: 'element',
      tagName: 'div',
      properties: { className: ['pc-title-row'] },
      children: [children[title], badges],
    });
  };
}
