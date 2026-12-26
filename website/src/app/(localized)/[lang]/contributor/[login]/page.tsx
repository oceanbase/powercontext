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

import Link from 'next/link';
import { notFound } from 'next/navigation';
import { HomeLayout } from 'fumadocs-ui/layouts/home';
import { SiteFooter } from '@/components/site-footer';
import { Card } from '@/components/contributors/card';
import { AnnualBadge } from '@/components/contributors/festive/annual-badge';
import { FestiveBackdrop, FestiveOnly, FestiveScript } from '@/components/contributors/festive/festive-backdrop';
import { FestiveToggle } from '@/components/contributors/festive/festive-toggle';
import styles from '@/components/contributors/contributors.module.css';
import { annualKeyword } from '@/lib/contributor-annual';
import { evidenceLabel, evidenceUrl, profilePath } from '@/lib/contributor-types';
import { contributors, getContributor } from '@/lib/contributors';
import { FESTIVE_CHRISTMAS_ENABLED } from '@/lib/festive';
import { isLanguage } from '@/lib/i18n';
import { pageMetadata } from '@/lib/metadata';
import { baseOptions } from '@/lib/site';

type Props = { params: Promise<{ lang: string; login: string }> };
export function generateStaticParams() {
  return contributors.map(({ login }) => ({ login }));
}
export async function generateMetadata({ params }: Props) {
  const { lang, login } = await params;
  const profile = getContributor(login);
  if (!isLanguage(lang) || !profile) notFound();
  const p = profile.summary;
  return pageMetadata({
    lang,
    path: profilePath(lang, p.login),
    title: `${p.login} · ${p.nickname[lang]}`,
    description: `${p.role} · No. ${p.serial} · ${p.nickname[lang]}`,
    translations: { en: profilePath('en', p.login), zh: profilePath('zh', p.login) },
    image: { url: `/contributor-art/social/${lang}/${p.serial}.webp`, alt: p.login },
  });
}
export default async function Page({ params }: Props) {
  const { lang, login } = await params;
  const profile = getContributor(login);
  if (!isLanguage(lang) || !profile) notFound();
  const { summary, history } = profile;
  const p = { ...summary, annual: FESTIVE_CHRISTMAS_ENABLED ? annualKeyword(summary, history) : undefined };
  const counts = { issue: 0, pull: 0, commit: 0 };
  for (const record of history) counts[record.kind]++;
  const zh = lang === 'zh';
  return (
    <HomeLayout {...baseOptions(lang, FESTIVE_CHRISTMAS_ENABLED && <FestiveToggle lang={lang} />)}>
      <FestiveScript />
      <FestiveBackdrop />
      <main className={styles.profile}>
        {FESTIVE_CHRISTMAS_ENABLED && <FestiveToggle lang={lang} floating />}
        <Link className={styles.backlink} href={`/${lang}/contributor/`}>
          ← {zh ? '全部贡献者' : 'All contributors'}
        </Link>
        <div className={styles.cardBlock}>
          <Card person={p} lang={lang} share interactive3d />
        </div>
        <div className={styles.profileHead}>
          <div>
            <p className={styles.eyebrow}>
              No. {p.serial}
              {p.role !== 'Contributor' && <span className={styles.tag}>{p.role}</span>}
            </p>
            <h1>{p.login}</h1>
          </div>
          {p.github && <a href={'https://github.com/' + encodeURIComponent(p.login)}>GitHub ↗</a>}
        </div>
        <p className={styles.summary}>
          {p.nickname[lang]} · {zh ? '首次贡献' : 'Since'} {p.since}
          {p.annual && (
            <FestiveOnly>
              <AnnualBadge annual={p.annual} lang={lang} />
            </FestiveOnly>
          )}
        </p>
        <h2 id="history">{zh ? '贡献记录' : 'Contributions'}</h2>
        <p>
          {[
            counts.issue && `${counts.issue} Issues`,
            counts.pull && `${counts.pull} PRs`,
            counts.commit && `${counts.commit} Commits`,
          ]
            .filter(Boolean)
            .join(' · ')}
        </p>
        <ol className={styles.history}>
          {history.map((r) => (
            <li key={r.id}>
              <a href={evidenceUrl(r)}>
                <code>{evidenceLabel(r)}</code>
                <span>{r.title}</span>
                <time dateTime={r.date}>{r.date.slice(0, 10)}</time>
              </a>
            </li>
          ))}
        </ol>
      </main>
      <SiteFooter lang={lang} />
    </HomeLayout>
  );
}
