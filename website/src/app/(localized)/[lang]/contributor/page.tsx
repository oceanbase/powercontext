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

import { notFound } from 'next/navigation';
import { HomeLayout } from 'fumadocs-ui/layouts/home';
import { SiteFooter } from '@/components/site-footer';
import { Directory } from '@/components/contributors/directory';
import styles from '@/components/contributors/contributors.module.css';
import { contributors } from '@/lib/contributors';
import { isLanguage } from '@/lib/i18n';
import { pageMetadata } from '@/lib/metadata';
import { baseOptions } from '@/lib/site';

const copy = {
  zh: { title: '贡献者', people: '位贡献者', maintainers: '位 Maintainer', lead: '感谢 PowerContext 的贡献者，看看他们为项目带来了哪些改变。' },
  en: { title: 'Contributors', people: 'contributors', maintainers: 'maintainers', lead: 'Meet the people behind PowerContext and explore their contributions.' },
};
type Props = { params: Promise<{ lang: string }> };
export async function generateMetadata({ params }: Props) {
  const { lang } = await params;
  if (!isLanguage(lang)) notFound();
  return pageMetadata({
    lang,
    path: `/${lang}/contributor/`,
    title: copy[lang].title,
    description: copy[lang].lead,
    translations: { en: '/en/contributor/', zh: '/zh/contributor/' },
  });
}
export default async function Page({ params }: Props) {
  const { lang } = await params;
  if (!isLanguage(lang)) notFound();
  const maintainers = contributors.filter((p) => p.role === 'Maintainer').length;
  return (
    <HomeLayout {...baseOptions(lang)}>
      <main className={styles.main}>
        <p className={styles.eyebrow}>
          <span>IRIS / 2026</span>
          <span>
            {contributors.length} {copy[lang].people}
          </span>
          <span>
            {maintainers} {copy[lang].maintainers}
          </span>
        </p>
        <h1>{copy[lang].title}</h1>
        <p className={styles.lead}>{copy[lang].lead}</p>
        <Directory lang={lang} people={contributors} />
      </main>
      <SiteFooter lang={lang} />
    </HomeLayout>
  );
}
