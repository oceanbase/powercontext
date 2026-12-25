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

import type { Language } from './i18n';
export type LanguageKey = Language;
export type Evidence = { id: string; kind: 'issue' | 'pull' | 'commit'; title: string; date: string };
export const CONTRIBUTOR_ROLES = ['PMC', 'Maintainer', 'Active Committer', 'Contributor'] as const;
export type ContributorRole = (typeof CONTRIBUTOR_ROLES)[number];
/** The keyword a card carries for one year; `icon` names the small mark drawn beside it. */
export type AnnualKeyword = { year: number; zh: string; en: string; icon: 'snowflake' | 'pine' | 'sparkle' };
export type Contributor = {
  login: string; serial: string; nickname: Record<LanguageKey, string>; role: ContributorRole;
  github: boolean; since: string; motif: string; aliases: string[];
  /** Seed of the card seal: `commit:<sha>` of the first commit, else the first `issue:<id>` / `pull:<id>`; `:<login>` is appended when shared. */
  seal: string;
  total: number; latest: Evidence[]; highlights: Evidence[];
  /** Present only where the page asks for it; derived, never part of the snapshot. */
  annual?: AnnualKeyword;
};
export function profilePath(lang: LanguageKey, login: string) {
  return `/${lang}/contributor/${encodeURIComponent(login)}/`;
}
export function evidenceUrl(record: Evidence) {
  const section = record.kind === 'issue' ? 'issues' : record.kind;
  return `https://github.com/oceanbase/powercontext/${section}/${record.id}`;
}
export function evidenceLabel(record: Evidence) {
  if (record.kind === 'commit') return record.id.slice(0, 7);
  return (record.kind === 'pull' ? 'PR #' : 'Issue #') + record.id;
}
