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

import { useRef, useState, type PointerEvent } from 'react';
import { CardFace } from './card-face';
import { saveCard } from './save-card';
import type { Contributor, LanguageKey } from '@/lib/contributor-types';
import { absoluteSiteUrl } from '@/lib/urls';
import { profilePath } from '@/lib/contributor-types';
import styles from './contributors.module.css';

export function Card({
  person,
  lang,
  share = false,
  backOverride,
  onFlip,
}: {
  person: Contributor;
  lang: LanguageKey;
  share?: boolean;
  backOverride?: boolean;
  onFlip?: () => void;
}) {
  const [localBack, setBack] = useState(false);
  const back = backOverride ?? localBack;
  const toggle = onFlip ?? (() => setBack(!back));
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const card = useRef<HTMLButtonElement>(null);
  const zh = lang === 'zh';
  const flipFront = zh ? '翻面' : 'Flip card';
  const flipBack = zh ? '查看正面' : 'Show front';
  const flip = back ? flipBack : flipFront;
  const url = absoluteSiteUrl(profilePath(lang, person.login));
  const text = zh
    ? `我是 PowerContext 的第 ${Number(person.serial)} 号贡献者：${person.nickname.zh}。`
    : `I’m PowerContext contributor No. ${Number(person.serial)}: ${person.nickname.en}.`;
  function light(event: PointerEvent<HTMLButtonElement>) {
    if (event.pointerType !== 'mouse') return;
    const box = event.currentTarget.getBoundingClientRect();
    event.currentTarget.style.setProperty('--light-x', `${(100 * (event.clientX - box.left)) / box.width}%`);
    event.currentTarget.style.setProperty('--light-y', `${(100 * (event.clientY - box.top)) / box.height}%`);
  }
  async function download() {
    if (!card.current || busy) return;
    setBusy(true);
    setMessage('');
    try {
      await saveCard(card.current, person.login);
    } catch {
      setMessage(zh ? '图片保存失败，请重试。' : 'Image download failed. Please try again.');
    } finally {
      setBusy(false);
    }
  }
  return (
    <div>
      <button
        className={styles.stage}
        ref={card}
        onPointerMove={light}
        onClick={toggle}
        aria-pressed={back}
        aria-label={`${person.login} · ${flip}`}
        type="button"
      >
        <span className={styles.turn} data-back={back}>
          {[false, true].map((reverse) => (
            <span className={`card-face ${styles.face}`} key={String(reverse)} aria-hidden={back !== reverse}>
              <CardFace back={reverse} person={person} lang={lang} />
            </span>
          ))}
        </span>
      </button>
      {share && (
        <>
          <div className={styles.actions}>
            <button
              type="button"
              className={styles.flipButton}
              onClick={toggle}
              aria-pressed={back}
              aria-label={flip}
            >
              <span aria-hidden={back} data-hidden={back || undefined}>
                {flipFront}
              </span>
              <span aria-hidden={!back} data-hidden={!back || undefined}>
                {flipBack}
              </span>
            </button>
            <button
              type="button"
              onClick={async () => {
                try {
                  await navigator.clipboard.writeText(url);
                  setMessage(zh ? '链接已复制' : 'Link copied');
                } catch {
                  setMessage(url);
                }
              }}
            >
              {zh ? '复制链接' : 'Copy link'}
            </button>
            <button type="button" disabled={busy} onClick={download}>
              {zh ? '保存图片 ↓' : 'Save image ↓'}
            </button>
            <a
              href={'https://twitter.com/intent/tweet?' + new URLSearchParams({ text, url })}
              target="_blank"
              rel="noopener noreferrer"
            >
              {zh ? '分享到 X' : 'Share on X'}
            </a>
          </div>
          <p role="status" className={styles.status}>
            {message}
          </p>
        </>
      )}
    </div>
  );
}
