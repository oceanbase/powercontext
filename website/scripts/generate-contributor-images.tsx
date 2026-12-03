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

import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { renderToStaticMarkup } from 'react-dom/server';
import sharp from 'sharp';
import { CardFace } from '../src/components/contributors/card-face';
import { contributors } from '../src/lib/contributors';
import { basePath } from '../src/lib/urls';

const folder = path.resolve('public/contributor-art/social');
await mkdir(folder, { recursive: true });
const embedded = new Map<string, string>();
for (const person of contributors) {
  // One neutral-language image per identity for social clients. Both locales
  // have localized HTML titles and can download their own two-sided PNG.
  let svg = renderToStaticMarkup(<CardFace person={person} lang="en" />);
  for (const [, href] of svg.matchAll(/\bhref="([^"]+)"/g)) {
    if (!embedded.has(href)) {
      const asset = path.join('public', href.slice(basePath.length));
      const mime = asset.endsWith('.svg')
        ? 'image/svg+xml'
        : asset.endsWith('.webp')
          ? 'image/webp'
          : 'image/png';
      embedded.set(href, `data:${mime};base64,${(await readFile(asset)).toString('base64')}`);
    }
    svg = svg.replaceAll(`href="${href}"`, `href="${embedded.get(href)}"`);
  }
  const cover = await sharp(Buffer.from(svg)).webp({ quality: 82 }).toBuffer();
  await writeFile(path.join(folder, person.serial + '.webp'), cover);
}
