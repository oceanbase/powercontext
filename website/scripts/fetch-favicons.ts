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

/**
 * Vendor the favicons of sites the documentation links to, so builds and
 * readers make no third-party requests. Run `pnpm favicons` after linking to
 * a new site. Existing files are kept; delete one to fetch it again.
 */
import { mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { fromMarkdown } from 'mdast-util-from-markdown';
import type { Nodes } from 'mdast';
import sharp from 'sharp';
import { faviconHost } from '../src/lib/favicons';

const websiteDir = fileURLToPath(new URL('..', import.meta.url));
const docsDir = path.resolve(websiteDir, '../docs');
const outputDir = path.join(websiteDir, 'public', 'icons', 'favicons');
const ICON_LIMIT = 800_000;

async function get(url: string) {
  const response = await fetch(url, {
    headers: { 'User-Agent': 'Mozilla/5.0 (compatible; docs-favicon-fetcher)' },
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw new Error(`${response.status} ${url}`);
  return response;
}

function iconLinks(html: string, base: string) {
  return [...html.matchAll(/<link\b[^>]*>/gi)].flatMap(([tag]) => {
    const attribute = (name: string) => new RegExp(`\\s${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, 'i')
      .exec(tag)?.slice(1).find((value) => value !== undefined)?.replaceAll('&amp;', '&');
    const rel = attribute('rel')?.toLowerCase().split(/\s+/) ?? [];
    const href = attribute('href');
    if (!href || !URL.canParse(href, base) || !(rel.includes('icon') || rel.includes('apple-touch-icon'))) return [];
    const size = Number(/\d+/.exec(attribute('sizes') ?? '')?.[0] ?? 0);
    const score = Math.min(size, 192) + (/\.(?:png|svg)(?:$|\?)/.test(href) ? 100 : 0) + (rel.includes('icon') ? 0 : 60);
    return [{ url: new URL(href, base).href, score }];
  }).sort((a, b) => b.score - a.score).map(({ url }) => url);
}

/** The largest PNG frame of an ICO file, which sharp cannot read itself. */
function icoPng(bytes: Buffer) {
  let best: Buffer | undefined;
  for (let entry = 6; entry < 6 + bytes.readUInt16LE(4) * 16 && entry + 16 <= bytes.length; entry += 16) {
    const offset = bytes.readUInt32LE(entry + 12);
    const frame = bytes.subarray(offset, offset + bytes.readUInt32LE(entry + 8));
    if (frame.readUInt32BE(0) === 0x89504e47 && frame.length > (best?.length ?? 0)) best = frame;
  }
  return best;
}

async function rasterize(url: string) {
  const bytes = Buffer.from(await (await get(url)).arrayBuffer());
  if (bytes.length < 8 || bytes.length > ICON_LIMIT) throw new Error(`Unusable icon ${url}`);
  const image = bytes.readUInt32LE(0) === 0x00010000 ? icoPng(bytes) : bytes;
  if (!image) throw new Error(`No PNG frame in ${url}`);
  return sharp(image, { density: 384 })
    .resize(64, 64, { fit: 'contain', background: { r: 0, g: 0, b: 0, alpha: 0 } })
    .png({ compressionLevel: 9 })
    .toBuffer();
}

async function download(href: string) {
  const candidates: string[] = [];
  let origin = new URL(href).origin;
  for (const page of [href, origin]) {
    try {
      const response = await get(page);
      candidates.push(...iconLinks(await response.text(), response.url));
      origin = new URL(response.url).origin;
    } catch {
      // Fall through to the conventional location.
    }
  }
  candidates.push(`${origin}/favicon.ico`);
  for (const url of new Set(candidates)) {
    try {
      return await rasterize(url);
    } catch {
      // Try the next candidate.
    }
  }
  return undefined;
}

const links = new Map<string, string>();
function collect(node: Nodes) {
  if (node.type === 'link' || node.type === 'definition') {
    const host = faviconHost(node.url);
    const reserved = /^[\d.]+$|(?:^|\.)(?:example(?:\.com|\.org)?|invalid|internal|localhost|test)$/;
    if (host?.includes('.') && !reserved.test(host) && !links.has(host)) links.set(host, node.url);
  }
  if ('children' in node) node.children.forEach(collect);
}

for (const locale of ['en', 'zh']) {
  for (const section of ['docs', 'development', 'rfcs']) {
    const dir = path.join(docsDir, locale, section);
    for (const file of await readdir(dir, { recursive: true })) {
      if (/\.mdx?$/.test(file)) collect(fromMarkdown(await readFile(path.join(dir, file), 'utf8')));
    }
  }
}

await mkdir(outputDir, { recursive: true });
const present = new Set(await readdir(outputDir));
await Promise.all([...links].map(async ([host, href]) => {
  const file = `${host}.png`;
  if (present.has(file)) return;
  const image = await download(href);
  if (image) await writeFile(path.join(outputDir, file), image);
  else console.warn(`No favicon for ${host}`);
}));

const hosts = (await readdir(outputDir)).filter((file) => file.endsWith('.png')).map((file) => file.slice(0, -4)).sort();
await writeFile(path.join(websiteDir, 'src', 'lib', 'favicons.json'), `${JSON.stringify(hosts, null, 2)}\n`);
console.log(`${hosts.length} favicons for ${links.size} linked sites.`);
