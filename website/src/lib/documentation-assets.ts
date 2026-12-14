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

import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import type { Nodes } from 'mdast';
import { fromMarkdown } from 'mdast-util-from-markdown';
import { toMarkdown } from 'mdast-util-to-markdown';

export function rewriteDocumentationAssetImages(markdown: string, filePath: string, assetsDirectory: string) {
  const edits: Array<{ start: number; end: number; value: string }> = [];

  function visit(node: Nodes): void {
    if ('children' in node) node.children.forEach(visit);
    if (node.type !== 'image' || /^(?:[a-z][a-z\d+.-]*:|\/|#|\?)/i.test(node.url)) return;

    let target: URL;
    let relative: string;
    try {
      target = new URL(node.url, pathToFileURL(filePath));
      relative = path.relative(assetsDirectory, fileURLToPath(target));
    } catch {
      return;
    }
    if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) return;

    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (start === undefined || end === undefined) return;
    const assetPath = relative.split(path.sep).map(encodeURIComponent).join('/');
    node.url = `/docs-assets/${assetPath}${target.search}${target.hash}`;
    edits.push({ start, end, value: toMarkdown(node).trimEnd() });
  }

  visit(fromMarkdown(markdown));
  // Preserve surrounding Markdown and code examples; only generated image nodes change.
  for (const edit of edits.reverse()) {
    markdown = markdown.slice(0, edit.start) + edit.value + markdown.slice(edit.end);
  }
  return markdown;
}
