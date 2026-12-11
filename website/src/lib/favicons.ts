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

import hosts from './favicons.json';

const known = new Set<string>(hosts);

export function faviconHost(href: string) {
  try {
    const url = new URL(href);
    return /^https?:$/.test(url.protocol) ? url.hostname.replace(/^www\./, '').toLowerCase() : undefined;
  } catch {
    return undefined;
  }
}

/** The vendored favicon of an external link, when its site has one. */
export function faviconPath(href: string) {
  const host = faviconHost(href);
  return host && known.has(host) ? `/icons/favicons/${host}.png` : undefined;
}
