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

import { useId } from 'react';
import { evidenceLabel, profilePath, type Contributor, type LanguageKey } from '@/lib/contributor-types';
import { siteUrl, withBasePath } from '@/lib/urls';

export function CardFace({
  person: p,
  lang,
  back = false,
}: {
  person: Contributor;
  lang: LanguageKey;
  back?: boolean;
}) {
  const id = useId().replace(/:/g, '');
  const zh = lang === 'zh';
  const title = p.nickname[lang];
  const mono = 'ui-monospace, monospace';
  const iris = withBasePath('/backdrops/iris-motion-960.webp');
  const logo = withBasePath('/powercontext-color.png');
  const n = Number(p.serial);
  const lines = Array.from({ length: 26 }, (_, i) => {
    const angle = (2 * Math.PI * i) / 26 + n * 0.01;
    return (
      <ellipse key={i} rx={24 + (n % 4)} ry={10 + (n % 5)} transform={`rotate(${(angle * 180) / Math.PI})`} />
    );
  });
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 690 390"
      width="690"
      height="390"
      role="img"
      aria-label={
        back ? (zh ? '代表贡献' : 'Selected contributions') : `${p.login} · ${title} · No. ${p.serial}`
      }
      style={{ display: 'block', width: '100%', height: '100%' }}
      fontFamily="system-ui,sans-serif"
      fill="#262c38"
    >
      <defs>
        <clipPath id={id + 'card'}>
          <rect width="690" height="390" rx="17" />
        </clipPath>
        <clipPath id={id + 'avatar'}>
          <rect x="41" y="97" width="60" height="60" rx="12" />
        </clipPath>
        <linearGradient id={id + 'silver'}>
          <stop stopColor="#dce1e7" />
          <stop offset=".54" stopColor="#f4f4ee" />
          <stop offset="1" stopColor="#d0d8df" />
        </linearGradient>
      </defs>
      <g clipPath={`url(#${id}card)`}>
        <image href={iris} width="690" height="390" preserveAspectRatio="xMidYMid slice" />
        {back ? (
          <>
            <rect width="690" height="390" fill={`url(#${id}silver)`} />
            <image href={iris} y="22" width="690" height="52" preserveAspectRatio="xMidYMid slice" />
            <text x="34" y="107" fontSize="16" fontWeight="600">
              {zh ? '我为 PowerContext 做的' : 'My contributions to PowerContext'}
            </text>
            <path d="M34 121H656" stroke="#abb4c1" />
            {p.highlights.map((r, i) => (
              <g key={r.id}>
                <text x="34" y={154 + 38 * i} fontFamily={mono} fontSize="12">
                  {evidenceLabel(r)}
                </text>
                <svg x="133" y={132 + 38 * i} width="519" height="34" overflow="hidden">
                  <text y="22" fontSize="14">
                    {r.title}
                  </text>
                </svg>
              </g>
            ))}
            {p.total > p.highlights.length && (
              <text x="34" y="310" fontSize="13">
                {zh ? `还有 ${p.total - p.highlights.length} 项` : `${p.total - p.highlights.length} more`}
              </text>
            )}
            <text x="34" y="360" fontSize="11" fontFamily={mono}>
              {new URL(siteUrl).host}
              {profilePath(lang, p.login)}
            </text>
            <text x="655" y="360" textAnchor="end" fontFamily={mono} fontSize="12">
              NO. {p.serial}
            </text>
          </>
        ) : (
          <>
            <rect x="13" y="15" width="435" height="360" rx="11" fill="#fffefa" />
            <image href={logo} x="41" y="37" width="110" height="18" />
            <text x="421" y="49" textAnchor="end" fontWeight="600" fontSize="10" fill="#354e76">
              {p.role}
            </text>
            <rect x="41" y="97" width="60" height="60" rx="12" fill="#e5e9ef" />
            {p.github ? (
              <image
                href={withBasePath(`/contributor-art/avatars/${p.serial}.webp`)}
                x="41"
                y="97"
                width="60"
                height="60"
                clipPath={`url(#${id}avatar)`}
              />
            ) : (
              <text x="71" y="136" textAnchor="middle" fontSize="22">
                {p.login.slice(0, 2)}
              </text>
            )}
            <text
              x="41"
              y="199"
              fontFamily={mono}
              fontWeight="600"
              fontSize="21"
              letterSpacing="2"
              fill="#46546d"
            >
              NO. {p.serial}
            </text>
            <text
              x="41"
              y="258"
              fontFamily="Georgia,serif"
              fontWeight="bold"
              fontSize={Math.min(36, 560 / p.login.length)}
            >
              {p.login}
            </text>
            <text x="41" y="281" fontFamily={zh ? 'serif' : 'system-ui,sans-serif'} fontSize="16">
              {title}
            </text>
            <text x="41" y="355" fontFamily={mono} fontSize="11">
              {zh ? '首次贡献' : 'Since'} {p.since}
            </text>
            <g transform="translate(388 124)" fill="none" stroke="#6a8197">
              <circle r="31" fill="#fafbfa" />
              <g strokeWidth=".35">{lines}</g>
              <circle r="11" fill="#fbfcfa" strokeWidth=".5" />
              <text y="3" textAnchor="middle" fill="#465971" stroke="none" fontFamily={mono} fontSize="7">
                PC
              </text>
            </g>
            <image
              className="contributor-ink"
              href={withBasePath(`/contributor-art/${p.motif}.svg`)}
              x="490"
              y="114"
              width="158"
              height="158"
            />
            <text
              x="655"
              y="355"
              textAnchor="end"
              fill="white"
              fontWeight="600"
              fontFamily={mono}
              letterSpacing="1.4"
              fontSize="10"
            >
              IRIS / 2026
            </text>
          </>
        )}
      </g>
      <rect x="1" y="1" width="688" height="388" rx="17" fill="none" stroke="#a8b3b8" strokeWidth="1.5" />
    </svg>
  );
}
