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

import type { AnnualKeyword, LanguageKey } from '@/lib/contributor-types';
import { FESTIVE_ONLY, KeywordMark } from './card-details';
import styles from './festive.module.css';

/** The yearly keyword as it appears beside a contributor's title, outside the metal card. */
export function AnnualBadge({ annual, lang }: { annual: AnnualKeyword; lang: LanguageKey }) {
  return (
    <span className={`${styles.badge} ${FESTIVE_ONLY}`} data-icon={annual.icon} title={lang === 'zh' ? '年度关键词' : 'Keyword of the year'}>
      <svg viewBox="0 0 14 14" width="13" height="13" aria-hidden="true">
        <KeywordMark icon={annual.icon} />
      </svg>
      <small>{annual.year}</small>
      <b>{annual[lang]}</b>
    </span>
  );
}
