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

import { invoke, isTauri } from "@tauri-apps/api/core";

function legacyCopy(value: string): boolean {
  const textarea = document.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-1000px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  try {
    return document.execCommand("copy");
  } finally {
    textarea.remove();
  }
}

/** Copy text through the installed WebView's user-gesture-compatible path. */
export async function copyText(value: string): Promise<void> {
  if (isTauri() && /Linux/i.test(navigator.userAgent)) {
    await invoke<void>("copy_text", { text: value });
    return;
  }
  const userAgent = navigator.userAgent;
  const isLinuxWebKit =
    /Linux/i.test(userAgent) &&
    /AppleWebKit/i.test(userAgent) &&
    !/jsdom/i.test(userAgent);
  if (isLinuxWebKit && legacyCopy(value)) return;
  try {
    await navigator.clipboard.writeText(value);
    return;
  } catch (error) {
    if (legacyCopy(value)) return;
    throw error;
  }
}
