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

import type { BaseLayoutProps } from 'fumadocs-ui/layouts/shared';
import type { ReactNode } from 'react';
import { BrandLogo } from '@/components/brand-logo';
import { GitHubStars } from '@/components/github-stars';
import { ThemeSwitch } from '@/components/theme-switch';
import { defaultLanguage, type Language } from './i18n';
import { repositoryUrl } from './urls';
import { githubRepository } from './github-stars';
import githubStars from '../../.generated/github-stars.json';

const labels = {
  en: {
    docs: 'Docs',
    blog: 'Blog',
    contributors: 'Contributors',
    benchmarks: 'Benchmarks',
  },
  zh: {
    docs: '文档',
    blog: '博客',
    contributors: '贡献者',
    benchmarks: '基准测试',
  },
} as const;

/** `control` joins the theme and language controls in the header, for a page that has one of its own. */
export function baseOptions(lang: Language, control?: ReactNode): BaseLayoutProps {
  const label = labels[lang];

  return {
    slots: {
      themeSwitch: ThemeSwitch,
    },
    nav: {
      title: <BrandLogo className="w-36" priority />,
      url: lang === defaultLanguage ? '/' : `/${lang}`,
    },
    links: [
      { text: label.docs, url: `/${lang}/docs`, active: 'nested-url' },
      { text: label.benchmarks, url: `/${lang}/benchmarks`, active: 'nested-url' },
      { text: label.blog, url: `/${lang}/blog`, active: 'nested-url' },
      { text: label.contributors, url: `/${lang}/contributor`, active: 'nested-url' },
      ...(control ? [{ type: 'custom' as const, secondary: true, children: control }] : []),
      {
        type: 'custom',
        secondary: true,
        children: <GitHubStars
          lang={lang}
          url={repositoryUrl}
          initialCount={githubStars.repository === githubRepository(repositoryUrl) ? githubStars.count : null}
        />,
      },
    ],
  };
}
