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

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import * as lucide from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import sharp from 'sharp';
import { readPeople } from '../src/data/contributors/snapshot';

const people = readPeople();

const tools: Record<string, string> = {
  join: 'M87 23 C104 20 98 40 100 49 Q100 56 109 60 Q99 65 100 72 C104 87 103 96 90 96',
  inspect: 'M81 64 L97 78 M84 47 C86 69 49 77 44 52 C39 27 80 20 84 47Z M51 46 Q53 38 61 37',
  write: 'M64 73 L88 32 Q91 28 96 33 L100 37 L76 76 L62 81Z M85 38 L96 45',
  type: 'M39 60 L46 54 L39 49 M73 64 L83 63',
  wire: 'M70 50 L78 49 L78 44 L91 44 L92 62 L79 62 L79 57 L70 57 M92 53 Q114 52 108 72',
  print: 'M53 39 L82 30 Q87 31 88 40 L57 49Z M86 35 L93 33 L98 46 L88 55 L92 65',
  measure: 'M68 65 L87 43 M76 43 L88 40 L90 51',
  file: 'M47 53 L43 34 L74 25 L84 54 M53 40 L68 36',
};
const eyes = [
  'M-8 0l2 -1 M5 -1l2 -1',
  'M-9 0q2 -4 5 -2 M5 -2q2 -4 5 -2',
  'M-9 -2l3 1 M5 -3l2 -1',
  'M-9 -1l1 1 M5 -3q3 -2 5 0',
];
const mouths = ['M-3 7q4 4 9 -2', 'M-3 6q5 6 10 -2', 'M-1 7q4 1 6 -2'];
const folder = 'public/contributor-art';

async function illustration(person: (typeof people)[number]) {
  if (person.motif === 'braces') return readFile('scripts/contributor-art/braces.svg', 'utf8');
  const motif = person.motif.replace(/^auto-(.+)-[0-9]+$/, '$1');
  const name = motif
    .split('-')
    .map((word) => word[0].toUpperCase() + word.slice(1))
    .join('');
  const icon = lucide[name as keyof typeof lucide] as LucideIcon | undefined;
  if (!icon || !tools[person.gesture ?? '']) throw new Error('Unknown illustration for ' + person.login);
  const shape = renderToStaticMarkup(createElement(icon)).replace(/^<svg[^>]*>|<\/svg>$/g, '');
  const serial = Number(person.serial);
  const stroke = (d: string, width: number) =>
    `<path d="${d}" stroke="#fff5de" stroke-width="${width + 4}"/><path d="${d}" stroke="${person.ink}" stroke-width="${width}"/>`;
  return `<svg viewBox="0 0 128 128" xmlns="http://www.w3.org/2000/svg"><g transform="rotate(${((serial * 7) % 17) - 8} 64 64)" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <g transform="translate(24 21) scale(3.25)" stroke="#fff5de" stroke-width="2.05">${shape}</g><g transform="translate(24 21) scale(3.25)" stroke="${person.ink}" stroke-width=".88">${shape}</g>
  <g transform="translate(65 88)">${stroke(eyes[serial % 4] + ' ' + mouths[serial % 3], 1.9)}</g><g transform="translate(51 54) scale(.5)"><g class="ink-action">${stroke(tools[person.gesture!], 3.5)}</g></g>
  <path d="M100 23 q0 5 5 5 q-5 0 -5 5 q0 -5 -5 -5 q5 0 5 -5" stroke="${person.accent}" stroke-width="1.7"/></g>
  <style>@media(prefers-reduced-motion:no-preference){.ink-action{transform-box:fill-box;transform-origin:center;animation:work 3s ease-in-out infinite}}@keyframes work{50%{transform:translate(-3px,2px) rotate(-4deg)}}</style></svg>`;
}

async function fetchAvatar(id: number) {
  const url = `https://avatars.githubusercontent.com/u/${id}?s=144`;
  for (let attempt = 1; ; attempt++) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(20000) });
      if (!response.ok) throw new Error(`GitHub avatar ${id}: HTTP ${response.status}`);
      return await sharp(Buffer.from(await response.arrayBuffer()))
        .resize(144, 144)
        .webp({ quality: 84 })
        .toBuffer();
    } catch (error) {
      if (attempt === 3) throw error;
      await new Promise((resolve) => setTimeout(resolve, 500 * attempt));
    }
  }
}

async function generate(person: (typeof people)[number]) {
  await writeFile(path.join(folder, person.motif + '.svg'), await illustration(person));
  if (!person.avatarId) return;
  const output = path.join(folder, 'avatars', person.serial + '.webp');
  // Reuse a verified identity's cached thumbnail across local builds.
  const cache = path.join('.generated', 'contributor-avatars', person.avatarId + '.webp');
  let thumbnail: Buffer;
  try {
    thumbnail = await readFile(cache);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    thumbnail = await fetchAvatar(person.avatarId);
    await writeFile(cache, thumbnail);
  }
  await writeFile(output, thumbnail);
}

await mkdir(path.join(folder, 'avatars'), { recursive: true });
await copyFile('node_modules/lucide-react/LICENSE', path.join(folder, 'lucide-LICENSE.txt'));
await mkdir('.generated/contributor-avatars', { recursive: true });
for (let start = 0; start < people.length; start += 8) {
  await Promise.all(people.slice(start, start + 8).map(generate));
}
