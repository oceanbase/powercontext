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

import { access, readdir, readFile, stat } from 'node:fs/promises';
import path from 'node:path';
import { contributors } from '../src/lib/contributors';
import { getHomeContent } from '../src/lib/home-content';
import { absoluteSiteUrl, basePath, withBasePath } from '../src/lib/urls';

const websiteDirectory = path.resolve('.');
const repositoryDirectory = path.resolve(websiteDirectory, '..');
const outputDirectory = path.join(websiteDirectory, 'out');
const docsDirectory = path.join(repositoryDirectory, 'docs');
const locales = ['en', 'zh'] as const;

async function collectHtmlFiles(directory: string): Promise<string[]> {
  const entries = await readdir(directory, { withFileTypes: true });
  const files = await Promise.all(
    entries.map((entry) => {
      const entryPath = path.join(directory, entry.name);
      return entry.isDirectory() ? collectHtmlFiles(entryPath) : [entryPath];
    }),
  );

  return files.flat().filter((file) => file.endsWith('.html'));
}

function routeFromOutputFile(file: string) {
  const relativePath = path.relative(outputDirectory, file).split(path.sep).join('/');
  const routeDirectory = path.posix.dirname(relativePath);
  return routeDirectory === '.' ? '/' : `/${routeDirectory}`;
}

function normalizeRoute(pathname: string) {
  if (pathname === '/') return pathname;
  return pathname.replace(/\/$/, '');
}

function renderedMarkup(document: string) {
  return document.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '');
}

const rfcRoutes = new Set<string>();
const developmentRoutes = new Set<string>();
for (const locale of locales) {
  const rfcDirectory = path.join(docsDirectory, locale, 'rfcs');
  const rfcFiles = (await readdir(rfcDirectory)).filter((file) => file.endsWith('.md'));
  const developmentDirectory = path.join(docsDirectory, locale, 'development');
  const developmentFiles = (await readdir(developmentDirectory)).filter((file) => file.endsWith('.md'));

  for (const file of rfcFiles) {
    const slug = file === 'README.md' ? '' : `/${file.slice(0, -'.md'.length)}`;
    rfcRoutes.add(`/${locale}/rfcs${slug}`);
  }
  for (const file of developmentFiles) {
    developmentRoutes.add(`/${locale}/development/${file.slice(0, -'.md'.length)}`);
  }
}

const htmlFiles = await collectHtmlFiles(outputDirectory);
const exportedDocuments = new Map(
  await Promise.all(
    htmlFiles.map(async (file) => [routeFromOutputFile(file), await readFile(file, 'utf8')] as const),
  ),
);
for (const locale of locales) {
  const directory = renderedMarkup(exportedDocuments.get(`/${locale}/contributor`) ?? '').replaceAll('<!-- -->', '');
  const label = locale === 'zh' ? '位贡献者' : 'contributors';
  if (!directory.includes(`>${contributors.length} ${label}<`)) {
    throw new Error(`Incorrect contributor count in ${locale}`);
  }
  for (const { login, serial } of contributors) {
    const route = `/${locale}/contributor/${login}`;
    const markup = renderedMarkup(exportedDocuments.get(route) ?? '');
    const imagePath = `/contributor-art/social/${locale}/${serial}.webp`;
    await access(path.join(outputDirectory, imagePath));
    if (!markup.includes(`property="og:image" content="${absoluteSiteUrl(imagePath)}"`)) {
      throw new Error(`Missing localized share image metadata: ${route}`);
    }
    if (!markup.includes('id="history"') || !markup.includes(`<h1>${login}</h1>`)) {
      throw new Error(`Contributor profile missing from static HTML: ${route}`);
    }
  }
}
const requiredRoutes = ['/', '/en', '/zh', '/en/docs', '/zh/docs', '/api', '/en/modules', '/zh/modules'];
const missingRequiredRoutes = requiredRoutes.filter((route) => !exportedDocuments.has(route));
const missingRfcRoutes = [...rfcRoutes].filter((route) => !exportedDocuments.has(route));
const missingDevelopmentRoutes = [...developmentRoutes].filter((route) => !exportedDocuments.has(route));

// Verify the published markup, not serialized RSC data that may never be visible.
for (const locale of locales) {
  const markup = renderedMarkup(exportedDocuments.get(`/${locale}/benchmarks`) ?? '');
  const positions = ['locomo', 'locomo-plus', 'swe-bench'].map((id) => markup.indexOf(`id="${id}"`));
  if (positions.some((position) => position < 0) || positions[0] >= positions[1] || positions[1] >= positions[2]) {
    throw new Error(`LoCoMo Plus must appear between LoCoMo and SWE-bench in ${locale}`);
  }
  const plus = markup.slice(positions[1], positions[2]);
  for (const value of ['40.855%', '60.37%', '65.082%', '49.78%', '68.947%', '69.28%', '+8.925', '+8.577', '+4.198', 'qwen3.7-text-embedding', '1024']) {
    if (!plus.includes(value)) throw new Error(`LoCoMo Plus is missing ${value} in ${locale}`);
  }
  for (const stale of ['55.611%', '61.374%', '9.51', 'v7', 'Top-8']) {
    if (plus.includes(stale)) throw new Error(`LoCoMo Plus mixes old experiment data ${stale} in ${locale}`);
  }
  if (!markup.includes('href="#locomo-plus"')) {
    throw new Error(`LoCoMo Plus navigation is missing in ${locale}`);
  }
  const publicPlus = markup.split('id="locomo-plus-results-panel"')[1]?.split('id="swe-results-panel"')[0];
  if (!publicPlus || !markup.includes('aria-controls="locomo-plus-results-panel"')) {
    throw new Error(`LoCoMo Plus public-results tab is missing in ${locale}`);
  }
  for (const value of ['T-Mem', '74.81%', 'Mem0', '15.80%', 'Cognitive']) {
    if (!publicPlus.includes(value)) throw new Error(`LoCoMo Plus public results are missing ${value} in ${locale}`);
  }
}

if (missingRequiredRoutes.length > 0 || missingRfcRoutes.length > 0 || missingDevelopmentRoutes.length > 0) {
  const missingRoutes = [...missingRequiredRoutes, ...missingRfcRoutes, ...missingDevelopmentRoutes].sort();
  throw new Error(`Public pages are missing from the static site:\n${missingRoutes.join('\n')}`);
}

const brokenLinks = new Set<string>();
const missingAssets = new Set<string>();
for (const [route, document] of exportedDocuments) {
  const pageUrl = new URL(absoluteSiteUrl(route === '/' ? '/' : `${route}/`));
  const markup = renderedMarkup(document);

  for (const match of markup.matchAll(/<a\b[^>]*\bhref="([^"]+)"/g)) {
    const href = match[1].replaceAll('&amp;', '&');
    const target = new URL(href, pageUrl);
    if (target.origin !== pageUrl.origin) continue;

    const targetPath = decodeURIComponent(target.pathname);
    if (basePath && targetPath !== basePath && !targetPath.startsWith(`${basePath}/`)) {
      brokenLinks.add(`${route} -> ${targetPath} (outside deployment base path)`);
      continue;
    }
    const targetRoute = normalizeRoute(targetPath.slice(basePath.length) || '/');
    if (/\.(?:avif|gif|jpe?g|png|svg|webp|md|txt)$/i.test(targetRoute)) {
      const assetFile = path.resolve(outputDirectory, `.${targetRoute}`);
      try {
        if (!assetFile.startsWith(`${outputDirectory}${path.sep}`) || !(await stat(assetFile)).isFile()) {
          missingAssets.add(`${route} -> ${targetRoute}`);
        }
      } catch {
        missingAssets.add(`${route} -> ${targetRoute}`);
      }
      continue;
    }
    if (!exportedDocuments.has(targetRoute)) brokenLinks.add(`${route} -> ${targetRoute}`);
  }

  for (const match of document.matchAll(/<(?:img|script)\b[^>]*\bsrc="([^"]+)"|<link\b[^>]*\bhref="([^"]+)"/g)) {
    const href = (match[1] || match[2]).replaceAll('&amp;', '&');
    const target = new URL(href, pageUrl);
    if (target.origin === pageUrl.origin && target.pathname.endsWith('/_next/image')) {
      missingAssets.add(`${route} -> ${target.pathname} (image optimizer is unavailable on a static host)`);
      continue;
    }
    if (target.origin !== pageUrl.origin || !/\.(?:png|svg|webp|ico|jpg|jpeg|css|js)$/.test(target.pathname)) continue;
    const targetPath = decodeURIComponent(target.pathname);
    if (basePath && !targetPath.startsWith(`${basePath}/`)) {
      missingAssets.add(`${route} -> ${targetPath} (outside deployment base path)`);
      continue;
    }
    try {
      await access(path.join(outputDirectory, targetPath.slice(basePath.length)));
    } catch {
      missingAssets.add(`${route} -> ${targetPath}`);
    }
  }
}

if (brokenLinks.size > 0) {
  throw new Error(`Public pages contain broken internal links:\n${[...brokenLinks].sort().join('\n')}`);
}

if (missingAssets.size > 0) {
  throw new Error(`Public pages contain missing local assets:\n${[...missingAssets].sort().join('\n')}`);
}

const rootDocument = exportedDocuments.get('/')!;
const englishDocument = exportedDocuments.get('/en')!;
const chineseDocument = exportedDocuments.get('/zh')!;
const docsDocuments = {
  en: exportedDocuments.get('/en/docs')!,
  zh: exportedDocuments.get('/zh/docs')!,
};
const homeAlternates = [
  `<link rel="alternate" hrefLang="en" href="${absoluteSiteUrl('/')}"`,
  `<link rel="alternate" hrefLang="zh" href="${absoluteSiteUrl('/zh/')}"`,
  `<link rel="alternate" hrefLang="x-default" href="${absoluteSiteUrl('/')}"`,
];

// The root serves the English home itself; read its headline from the content, not a copy of it.
const [englishHeadline] = (await getHomeContent('en')).hero.title;
const escapeHtml = (text: string) => text.replace(/[&<>"']/g, (character) => `&${{
  '&': 'amp', '<': 'lt', '>': 'gt', '"': 'quot', "'": '#x27',
}[character]};`);

if (/http-equiv="refresh"/i.test(rootDocument) || !rootDocument.includes(escapeHtml(englishHeadline))) {
  throw new Error('Static root page does not render the default English site.');
}

if (
  !rootDocument.includes('<html lang="en"')
  || !englishDocument.includes('<html lang="en"')
  || !chineseDocument.includes('<html lang="zh"')
) {
  throw new Error('Static localized pages do not declare the expected document language.');
}

if (
  !rootDocument.includes(`<link rel="canonical" href="${absoluteSiteUrl('/')}"`)
  || !englishDocument.includes(`<link rel="canonical" href="${absoluteSiteUrl('/')}"`)
  || !chineseDocument.includes(`<link rel="canonical" href="${absoluteSiteUrl('/zh/')}"`)
  || homeAlternates.some(
    (alternate) =>
      !rootDocument.includes(alternate)
      || !englishDocument.includes(alternate)
      || !chineseDocument.includes(alternate),
  )
) {
  throw new Error('Static home pages do not declare the expected canonical and language alternate URLs.');
}

if (rootDocument.includes(`href="${withBasePath('/en/')}"`)) {
  throw new Error('Static root page links to the duplicate English home URL.');
}

for (const [locale, document] of Object.entries(docsDocuments)) {
  const markup = renderedMarkup(document);
  const apiReferenceLabel = locale === 'en' ? 'API Reference' : 'API 参考';
  const developerLabel = locale === 'en' ? 'Developer' : '开发者';
  const productLabel = locale === 'en' ? 'Product' : '产品';
  const journeyLabels = locale === 'en'
    ? ['Get started', 'Connect Agents', 'Manage context', 'Deploy and operate', 'Develop with APIs']
    : ['开始使用', '接入 Agent', '管理上下文', '部署与运维', '开发与 API'];
  const developmentLabel = locale === 'en' ? 'Development' : '开发';
  const productIndex = markup.indexOf(`>${productLabel}</p>`);
  let journeyIndex = productIndex;
  for (const label of journeyLabels) {
    const index = markup.indexOf(`>${label}<`, journeyIndex);
    if (index < journeyIndex) throw new Error(`Static ${locale} documentation is missing journey category ${label}.`);
    journeyIndex = index;
  }
  const integrationMarkup = renderedMarkup(exportedDocuments.get(`/${locale}/docs/integrations/codex`)!);
  for (const status of ['official', 'community', 'evaluation']) {
    if (!integrationMarkup.includes(`data-status="${status}"`)) {
      throw new Error(`Static ${locale} documentation is missing the ${status} integration badge.`);
    }
  }
  const apiReferenceIndex = markup.indexOf(`>${apiReferenceLabel}</p>`);
  const pythonApiIndex = markup.indexOf('>Python API</a>');
  const developerIndex = markup.indexOf(`>${developerLabel}</p>`);
  const rfcIndex = markup.indexOf('>RFCs<', developerIndex);
  const developmentIndex = markup.indexOf(`>${developmentLabel}<`, rfcIndex);
  const developerSection = markup.slice(developerIndex, apiReferenceIndex);
  const collapsedFolders = developerSection.match(/aria-expanded="false"/g)?.length ?? 0;

  if (
    productIndex === -1
    || developerIndex < journeyIndex
    || rfcIndex < developerIndex
    || developmentIndex < rfcIndex
    || apiReferenceIndex < developmentIndex
    || pythonApiIndex < apiReferenceIndex
    || collapsedFolders < 2
  ) {
    throw new Error(
      `Static ${locale} documentation does not show the expected Product, Developer, and API Reference sections.`,
    );
  }
}

const exportedRoutes = [...exportedDocuments.keys()];
const httpApiPageCount = exportedRoutes.filter((route) => route === '/api' || route.startsWith('/api/')).length;
const pythonApiPageCount = exportedRoutes.filter((route) => /^\/(en|zh)\/modules(?:\/|$)/.test(route)).length;
const rfcPageCount = exportedRoutes.filter((route) => /^\/(en|zh)\/rfcs(?:\/|$)/.test(route)).length;
const developmentPageCount = exportedRoutes.filter(
  (route) => /^\/(en|zh)\/development(?:\/|$)/.test(route),
).length;

console.log(
  `Verified ${exportedDocuments.size} public pages and their internal links `
  + `(${httpApiPageCount} HTTP API, ${pythonApiPageCount} Python API, ${rfcPageCount} RFC, `
  + `${developmentPageCount} development).`,
);
