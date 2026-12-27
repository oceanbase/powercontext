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
import path from 'node:path';
import { test } from 'node:test';
import { rewriteDocumentationAssetImages } from '../src/lib/documentation-assets';

const docsRoot = path.resolve('content/docs');
const assetsDirectory = path.join(docsRoot, 'assets');

for (const [page, relativeImage] of [
  ['en/docs/index.md', '../../assets/integrations/example.png'],
  ['zh/docs/integrations/example.md', '../../../assets/integrations/example.png'],
  ['en/docs/integrations/nested/index.md', '../../../../assets/integrations/example.png'],
  ['en/rfcs/0000_example.md', '../../assets/integrations/example.png'],
  ['zh/development/example.md', '../../assets/integrations/example.png'],
]) {
  test(`shared images in ${page} resolve to the published asset URL`, () => {
    const source = `---\ntitle: Example\n---\n\n# Example\n\n![图](${relativeImage} "Example")\n`;
    const generated = rewriteDocumentationAssetImages(source, path.join(docsRoot, page), assetsDirectory);
    assert.equal(generated, '---\ntitle: Example\n---\n\n# Example\n\n![图](/docs-assets/integrations/example.png "Example")\n');
  });
}

test('images outside the shared assets directory and ordinary links stay unchanged', () => {
  const source = [
    '![Local](./assets/icon.png)',
    '![Other directory](../../other/icon.png)',
    '![Similar name](../../assets-other/icon.png)',
    '![Outside assets](../../assets/../private/icon.png)',
    '![Remote](https://example.com/assets/icon.png)',
    '![Public](/docs-diagrams/example.svg)',
    '[Download](../../assets/example.png)',
  ].join('\n\n');
  assert.equal(rewriteDocumentationAssetImages(source, path.join(docsRoot, 'en/docs/index.md'), assetsDirectory), source);
});

test('image examples in code stay unchanged while the rendered image is rewritten', () => {
  const example = '![Example](../../assets/example.png)';
  const source = `# Example\n\n\`${example}\`\n\n\`\`\`markdown\n${example}\n\`\`\`\n\n${example}\n`;
  const generated = rewriteDocumentationAssetImages(source, path.join(docsRoot, 'en/docs/index.md'), assetsDirectory);
  assert.equal(generated, `# Example\n\n\`${example}\`\n\n\`\`\`markdown\n${example}\n\`\`\`\n\n![Example](/docs-assets/example.png)\n`);
});

test('shared image query strings and fragments survive generation', () => {
  const source = '![Detail](../../../assets/integrations/example.png?v=2#detail)';
  assert.equal(
    rewriteDocumentationAssetImages(source, path.join(docsRoot, 'en/docs/integrations/example.md'), assetsDirectory),
    '![Detail](/docs-assets/integrations/example.png?v=2#detail)',
  );
});
