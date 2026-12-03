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

'use client';

import Link from 'next/link';
import { useEffect, useRef, useState } from 'react';
import { Card } from './card';
import { CardFace } from './card-face';
import {
  evidenceLabel,
  evidenceUrl,
  profilePath,
  type Contributor,
  type LanguageKey,
} from '@/lib/contributor-types';
import { withBasePath } from '@/lib/urls';
import styles from './contributors.module.css';

export function Directory({ people, lang }: { people: Contributor[]; lang: LanguageKey }) {
  const zh = lang === 'zh';
  const lastMove = useRef(0);
  const [query, setQuery] = useState('');
  const [position, setPosition] = useState(0);
  const [deckBack, setDeckBack] = useState(false);
  const found = people.filter((p) =>
    [p.login, ...p.aliases, p.nickname[lang]].join(' ').toLowerCase().includes(query.trim().toLowerCase()),
  );
  useEffect(() => {
    setPosition(Math.floor(Math.random() * people.length));
  }, [people.length]);
  const count = found.length;
  const index = count ? position % count : 0;
  const center = found[index];
  const move = (next: number) => {
    setPosition((next + count) % count);
    setDeckBack(false);
  };
  return (
    <>
      <div className={styles.toolbar}>
        <input
          type="search"
          aria-label={zh ? '搜索贡献者' : 'Find a contributor'}
          placeholder={zh ? '搜索贡献者…' : 'Find a contributor…'}
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setPosition(0);
            setDeckBack(false);
          }}
        />
        <span aria-live="polite">{zh ? `${count} 位贡献者` : `${count} contributors`}</span>
      </div>
      {center && (
        <section className={styles.deck} aria-label={zh ? '贡献者卡组' : 'Contributor deck'}>
          <div
            className={styles.fan}
            onWheel={(e) => {
              if (
                Math.abs(e.deltaX) > 24 &&
                Math.abs(e.deltaX) > Math.abs(e.deltaY) &&
                performance.now() - lastMove.current > 240
              ) {
                lastMove.current = performance.now();
                move(index + Math.sign(e.deltaX));
              }
            }}
          >
            {[-2, -1, 1, 2].map((offset) => {
              const neighbor = found[index + offset];
              return (
                neighbor && (
                  <button
                    type="button"
                    key={offset}
                    className={styles.neighbor}
                    data-offset={offset}
                    onPointerEnter={(event) => {
                      if (
                        event.pointerType === 'mouse' &&
                        (event.movementX || event.movementY) &&
                        performance.now() - lastMove.current > 280
                      ) {
                        lastMove.current = performance.now();
                        move(index + offset);
                      }
                    }}
                    aria-label={neighbor.login}
                    onClick={() => move(index + offset)}
                  >
                    <CardFace person={neighbor} lang={lang} />
                  </button>
                )
              );
            })}
            <div className={styles.center}>
              <Card
                key={center.login}
                person={center}
                lang={lang}
                backOverride={deckBack}
                onFlip={() => setDeckBack(!deckBack)}
              />
            </div>
          </div>
          {count > 1 && (
            <input
              type="range"
              aria-label={zh ? '浏览卡组' : 'Browse deck'}
              min="0"
              max={count - 1}
              value={index}
              onChange={(e) => move(Number(e.target.value))}
            />
          )}
          <div className={styles.actions}>
            <div className={styles.actionGroup}>
              <button
                type="button"
                disabled={count < 2}
                onClick={() => move(index - 1)}
                aria-label={zh ? '上一张' : 'Previous card'}
              >
                ←
              </button>
              <button type="button" aria-pressed={deckBack} onClick={() => setDeckBack(!deckBack)}>
                {zh ? '翻面' : 'Flip card'}
              </button>
              <button
                type="button"
                disabled={count < 2}
                onClick={() => move(index + 1)}
                aria-label={zh ? '下一张' : 'Next card'}
              >
                →
              </button>
            </div>
            <div className={styles.actionGroup}>
              <button
                type="button"
                disabled={count < 2}
                onClick={() => move(index + 1 + Math.floor(Math.random() * (count - 1)))}
              >
                {zh ? '抽一张卡' : 'Draw a card'}
              </button>
              <Link href={profilePath(lang, center.login)}>{zh ? '查看个人页' : 'Open profile'}</Link>
            </div>
          </div>
        </section>
      )}
      <div className={styles.directory}>
        {found.map((p) => (
          <article key={p.login}>
            <div className={styles.identity}>
              {p.github ? (
                <img
                  src={withBasePath('/contributor-art/avatars/' + p.serial + '.webp')}
                  alt=""
                  loading="lazy"
                  width="36"
                  height="36"
                />
              ) : (
                <span>{p.login.slice(0, 1)}</span>
              )}
              <div>
                <strong>{p.login}</strong>
                <p>{p.nickname[lang]}</p>
                {p.role !== 'Contributor' && <small>{p.role}</small>}
                <p>
                  {p.github && (
                    <>
                      <a href={'https://github.com/' + encodeURIComponent(p.login)}>GitHub</a> ·{' '}
                    </>
                  )}
                  <Link href={profilePath(lang, p.login)}>{zh ? '卡片' : 'Card'}</Link>
                </p>
              </div>
            </div>
            <div>
              {p.latest.map((r) => (
                <p key={r.id}>
                  <a href={evidenceUrl(r)}>
                    <code>{evidenceLabel(r)}</code> {r.title}
                  </a>
                </p>
              ))}
              {p.total > 3 && (
                <Link href={profilePath(lang, p.login) + '#history'}>
                  {zh ? `还有 ${p.total - 3} 项` : `${p.total - 3} more`}
                </Link>
              )}
            </div>
          </article>
        ))}
      </div>
      {!count && <p>{zh ? '没有匹配的贡献者' : 'No matching contributors'}</p>}
    </>
  );
}
