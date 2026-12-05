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
import { useEffect, useState } from "react";
import { desktopApi } from "../shared/ipc";
import type { Language } from "./messages";

export type DesktopTheme = "light" | "dark" | "system";
export const desktopZoomLevels = ["100", "125", "150", "175", "200"] as const;
type DesktopZoom = (typeof desktopZoomLevels)[number];

export type DesktopPreferences = {
  language: Language;
  theme: DesktopTheme;
  zoom: DesktopZoom;
  notificationsEnabled: boolean;
  openDesktopAtLogin: boolean;
};

export const defaultDesktopPreferences: DesktopPreferences = {
  language: "zh",
  theme: "system",
  zoom: "100",
  notificationsEnabled: true,
  openDesktopAtLogin: true,
};

type PreferenceStorage = Pick<Storage, "getItem" | "setItem">;

const storageKeys: Record<keyof DesktopPreferences, string> = {
  language: "desktop-language",
  theme: "desktop-theme",
  zoom: "desktop-zoom",
  notificationsEnabled: "desktop-notifications-enabled",
  openDesktopAtLogin: "desktop-launch-at-login",
};

function resolveStorage(storage?: PreferenceStorage) {
  if (storage) return storage;
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

function readValue(storage: PreferenceStorage | undefined, key: string) {
  try {
    return storage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

export function loadDesktopPreferences(
  providedStorage?: PreferenceStorage,
): DesktopPreferences {
  const storage = resolveStorage(providedStorage);
  const language = readValue(storage, storageKeys.language);
  const theme = readValue(storage, storageKeys.theme);
  const zoom = readValue(storage, storageKeys.zoom);
  const notificationsEnabled = readValue(
    storage,
    storageKeys.notificationsEnabled,
  );
  const openDesktopAtLogin = readValue(storage, storageKeys.openDesktopAtLogin);

  return {
    language: language === "en" || language === "zh" ? language : "zh",
    theme:
      theme === "light" || theme === "dark" || theme === "system"
        ? theme
        : "system",
    zoom: desktopZoomLevels.find((level) => level === zoom) ?? "100",
    notificationsEnabled:
      notificationsEnabled === "true"
        ? true
        : notificationsEnabled === "false"
          ? false
          : true,
    openDesktopAtLogin:
      openDesktopAtLogin === "true"
        ? true
        : openDesktopAtLogin === "false"
          ? false
          : true,
  };
}

export function saveDesktopPreferences(
  preferences: DesktopPreferences,
  providedStorage?: PreferenceStorage,
) {
  const storage = resolveStorage(providedStorage);
  if (!storage) return;
  for (const key of Object.keys(storageKeys) as (keyof DesktopPreferences)[]) {
    try {
      storage.setItem(storageKeys[key], String(preferences[key]));
    } catch {
      // The current UI state remains valid when persistence is unavailable.
    }
  }
}

export function supportsNativeDesktopPreferences() {
  return isTauri() && /Windows|Macintosh/.test(navigator.userAgent);
}

export function useServiceNotifications(
  generation: number | undefined,
  language: Language,
) {
  const [enabled, setEnabled] = useState(
    () =>
      readValue(resolveStorage(), "native-service-notifications") === "true",
  );

  function updateEnabled(value: boolean) {
    setEnabled(value);
    try {
      resolveStorage()?.setItem("native-service-notifications", String(value));
    } catch {
      // The preference still applies to the current window.
    }
  }

  useEffect(() => {
    if (generation === undefined || !enabled) return;
    const currentGeneration = generation;
    let active = true;
    let pending = false;
    let wasReachable = false;

    async function check() {
      if (pending) return;
      pending = true;
      try {
        const { fact } =
          await desktopApi.observeRuntimeLiveness(currentGeneration);
        if (!active) return;
        if (fact.value != null) {
          wasReachable = true;
        } else if (
          wasReachable &&
          (fact.error?.code === "network" ||
            fact.error?.code === "timeout" ||
            fact.error?.code === "server" ||
            fact.error?.code === "runtime_not_ready")
        ) {
          wasReachable = false;
          await invoke("notify_connection_lost", { language });
        }
      } catch {
        // A replaced context or a busy observation cannot establish an outage.
      } finally {
        pending = false;
      }
    }

    void check();
    const timer = globalThis.setInterval(check, 30_000);
    globalThis.addEventListener("focus", check);
    return () => {
      active = false;
      globalThis.clearInterval(timer);
      globalThis.removeEventListener("focus", check);
    };
  }, [enabled, generation, language]);

  return { enabled, updateEnabled };
}
