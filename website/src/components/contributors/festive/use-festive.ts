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

import { useSyncExternalStore } from 'react';
import {
  FESTIVE_CHRISTMAS_ENABLED,
  FESTIVE_STORAGE_KEY,
  resolveFestive,
  withoutFestiveParameters,
} from '@/lib/festive';

// One state for every switch and decoration on the page. The server and the first client render agree
// on the default; a different choice is applied right after hydration, and until then the inline script's
// `data-xmas` attribute keeps the decoration out of sight.
let current: boolean | undefined;
const listeners = new Set<() => void>();

function read() {
  let stored: string | null = null;
  try {
    stored = localStorage.getItem(FESTIVE_STORAGE_KEY);
  } catch {
    // Without storage the page still follows its address and the default.
  }
  return resolveFestive({ search: location.search, stored });
}

function publish(next: boolean) {
  current = next;
  for (const listener of listeners) listener();
}

const refresh = () => {
  const next = read();
  if (next !== current) publish(next);
};
const onStorage = (event: StorageEvent) => {
  if (event.key === FESTIVE_STORAGE_KEY || event.key === null) refresh();
};

function subscribe(listener: () => void) {
  if (!listeners.size) {
    window.addEventListener('storage', onStorage);
    window.addEventListener('popstate', refresh);
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size) return;
    window.removeEventListener('storage', onStorage);
    window.removeEventListener('popstate', refresh);
    // The next contributor page starts from the address and the saved choice again.
    current = undefined;
  };
}

const snapshot = () => (current ??= read());
const serverSnapshot = () => FESTIVE_CHRISTMAS_ENABLED;

export const useFestive = () => useSyncExternalStore(subscribe, snapshot, serverSnapshot);

/** Turns the look on or off and remembers it, over any `?xmas=` the page was opened with. */
export function setFestive(next: boolean) {
  try {
    localStorage.setItem(FESTIVE_STORAGE_KEY, next ? 'on' : 'off');
  } catch {
    // The choice still holds for this visit.
  }
  const address = withoutFestiveParameters(location.href);
  if (address !== location.pathname + location.search + location.hash) history.replaceState(history.state, '', address);
  publish(next);
}
