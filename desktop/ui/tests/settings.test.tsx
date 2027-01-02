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

import { useState } from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { openUrl } from "@tauri-apps/plugin-opener";
import {
  defaultDesktopPreferences,
  loadDesktopPreferences,
  saveDesktopPreferences,
  type DesktopPreferences,
} from "../src/app/desktop-preferences";
import { ServerConfiguration } from "../src/app/ServerConfiguration";
import { SettingsPage } from "../src/app/SettingsPage";

vi.mock("@tauri-apps/api/core", () => ({
  invoke: vi.fn(),
  isTauri: vi.fn(() => false),
}));
vi.mock("@tauri-apps/plugin-opener", () => ({
  openUrl: vi.fn().mockResolvedValue(undefined),
}));

afterEach(() => {
  cleanup();
  globalThis.localStorage.clear();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.mocked(isTauri).mockReturnValue(false);
});

test("shows the operating system login setting on open and after a rejected change", async () => {
  vi.mocked(isTauri).mockReturnValue(true);
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Macintosh");
  vi.mocked(invoke)
    .mockResolvedValueOnce(true)
    .mockRejectedValueOnce(new Error("registration unavailable"));
  const user = userEvent.setup();
  render(
    <SettingsPage
      preferences={{
        ...defaultDesktopPreferences,
        language: "en",
        openDesktopAtLogin: false,
      }}
      onPreferenceChange={() => {}}
    />,
  );
  const launch = screen.getByRole("switch", { name: "Open Desktop at login" });
  await waitFor(() => expect(launch.getAttribute("aria-checked")).toBe("true"));
  await user.click(launch);
  expect(
    await screen.findByText("Could not verify the system login setting"),
  ).toBeTruthy();
  expect(launch.getAttribute("aria-checked")).toBe("true");
});

test("allows retrying the initial operating system login check after failure", async () => {
  vi.mocked(isTauri).mockReturnValue(true);
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Macintosh");
  vi.mocked(invoke)
    .mockRejectedValueOnce(new Error("transient read failure"))
    .mockRejectedValueOnce(new Error("still unavailable"))
    .mockResolvedValueOnce(true);
  const user = userEvent.setup();
  render(
    <SettingsPage
      preferences={{
        ...defaultDesktopPreferences,
        language: "en",
        openDesktopAtLogin: false,
      }}
      onPreferenceChange={() => {}}
    />,
  );

  const launch = screen.getByRole<HTMLButtonElement>("switch", {
    name: "Open Desktop at login",
  });
  expect(
    await screen.findByText("Could not verify the system login setting"),
  ).toBeTruthy();
  expect(launch.disabled).toBe(true);

  const retry = screen.getByRole("button", { name: "Retry read" });
  await user.click(retry);
  expect(
    await screen.findByText("Could not verify the system login setting"),
  ).toBeTruthy();
  expect(launch.disabled).toBe(true);

  await user.click(screen.getByRole("button", { name: "Retry read" }));
  await waitFor(() => expect(launch.disabled).toBe(false));
  expect(launch.getAttribute("aria-checked")).toBe("true");
  expect(screen.queryByText("Could not verify the system login setting")).toBe(
    null,
  );
  expect(invoke).toHaveBeenCalledTimes(3);
  expect(invoke).toHaveBeenNthCalledWith(3, "desktop_login", {
    enabled: null,
  });
});

test("guides the user to System Settings when login startup requires approval", async () => {
  vi.mocked(isTauri).mockReturnValue(true);
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Macintosh");
  vi.mocked(invoke)
    .mockResolvedValueOnce(false)
    .mockRejectedValueOnce("forbidden");
  const user = userEvent.setup();
  render(
    <SettingsPage
      preferences={{
        ...defaultDesktopPreferences,
        language: "en",
        openDesktopAtLogin: false,
      }}
      onPreferenceChange={() => {}}
    />,
  );

  const launch = screen.getByRole<HTMLButtonElement>("switch", {
    name: "Open Desktop at login",
  });
  await waitFor(() => expect(launch.disabled).toBe(false));
  expect(launch.getAttribute("aria-checked")).toBe("false");

  await user.click(launch);
  expect(
    await screen.findByText("Allow login startup in System Settings"),
  ).toBeTruthy();
  expect(
    screen.getByText(
      "Enable PowerContext Desktop in System Settings → General → Login Items & Extensions.",
    ),
  ).toBeTruthy();
  expect(launch.getAttribute("aria-checked")).toBe("false");
});

function SettingsHarness({ initial = defaultDesktopPreferences }) {
  const [preferences, setPreferences] = useState(initial);
  return (
    <SettingsPage
      preferences={preferences}
      preview
      onPreferenceChange={(key, value) =>
        setPreferences((current) => ({ ...current, [key]: value }))
      }
    />
  );
}

test("loads valid preferences and falls back safely for malformed values", () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  globalThis.localStorage.setItem("desktop-theme", "dark");
  globalThis.localStorage.setItem("desktop-zoom", "500");
  globalThis.localStorage.setItem("desktop-notifications-enabled", "false");
  globalThis.localStorage.setItem("desktop-launch-at-login", "invalid");

  expect(loadDesktopPreferences()).toEqual({
    language: "en",
    theme: "dark",
    zoom: "100",
    notificationsEnabled: false,
    openDesktopAtLogin: true,
  });
});

test("persists the complete preference model and tolerates unavailable storage", () => {
  const preferences: DesktopPreferences = {
    language: "en",
    theme: "light",
    zoom: "200",
    notificationsEnabled: false,
    openDesktopAtLogin: false,
  };
  saveDesktopPreferences(preferences);
  expect(loadDesktopPreferences()).toEqual(preferences);

  const unavailableStorage = {
    getItem: () => {
      throw new Error("unavailable");
    },
    setItem: () => {
      throw new Error("unavailable");
    },
  };
  expect(loadDesktopPreferences(unavailableStorage)).toEqual(
    defaultDesktopPreferences,
  );
  expect(() =>
    saveDesktopPreferences(preferences, unavailableStorage),
  ).not.toThrow();
});

test("all preview settings update through one controlled preference model", async () => {
  const user = userEvent.setup();
  render(<SettingsHarness />);

  await user.selectOptions(
    screen.getByRole("combobox", { name: "语言" }),
    "en",
  );
  expect(screen.getByRole("heading", { name: "Settings" })).toBeTruthy();

  await user.selectOptions(
    screen.getByRole("combobox", { name: "Theme" }),
    "dark",
  );
  expect(
    (screen.getByRole("combobox", { name: "Theme" }) as HTMLSelectElement)
      .value,
  ).toBe("dark");

  const zoom = screen.getByRole<HTMLSelectElement>("combobox", {
    name: "Interface zoom",
  });
  await user.selectOptions(zoom, "200");
  expect(zoom.value).toBe("200");
  await user.selectOptions(zoom, "100");
  expect(zoom.value).toBe("100");

  const notifications = screen.getByRole("switch", {
    name: "System notifications",
  });
  const launch = screen.getByRole("switch", {
    name: "Open Desktop at login",
  });
  await user.click(notifications);
  await user.click(launch);
  expect(notifications.getAttribute("aria-checked")).toBe("false");
  expect(launch.getAttribute("aria-checked")).toBe("false");
});

test("opens desktop support links in the system browser", async () => {
  vi.mocked(isTauri).mockReturnValue(true);
  const user = userEvent.setup();
  render(
    <SettingsHarness
      initial={{ ...defaultDesktopPreferences, language: "en" }}
    />,
  );

  await user.click(screen.getByRole("link", { name: /Usage help/ }));
  await user.click(screen.getByRole("link", { name: /Report an issue/ }));

  expect(openUrl).toHaveBeenCalledWith(
    "https://github.com/oceanbase/powercontext/blob/master/desktop/README.md",
  );
  expect(openUrl).toHaveBeenCalledWith(
    "https://github.com/oceanbase/powercontext/issues",
  );
});

test("saves only edited parameters on the selected connection and leaves local endpoints to Ops", async () => {
  const user = userEvent.setup();
  const items = [
    {
      name: "memory_max_workers",
      value: 3,
      level: "server",
      config_id: "worker",
      edit_level: "dynamic",
    },
    {
      name: "generation_base_url",
      value: null,
      level: "global",
      edit_level: "static",
    },
    {
      name: "database_kind",
      value: "sqlite",
      level: "global",
      edit_level: "readonly",
    },
  ];
  const request = {
    items: [
      {
        name: "memory_max_workers",
        config_id: "worker",
        value: 5,
        level: "server",
      },
    ],
  };
  vi.mocked(invoke)
    .mockResolvedValueOnce({ items })
    .mockResolvedValueOnce(request);
  render(
    <ServerConfiguration
      generation={7}
      endpoint="http://127.0.0.1:8000"
      zh={false}
    />,
  );
  await user.click(screen.getByText("Load settings"));
  expect(
    screen
      .getByLabelText("global · generation_base_url")
      .hasAttribute("readonly"),
  ).toBe(true);
  expect(
    screen.getByLabelText("global · database_kind").hasAttribute("readonly"),
  ).toBe(true);
  const field = screen.getByLabelText("worker · memory_max_workers");
  await user.clear(field);
  await user.type(field, "5");
  await user.click(screen.getByText("Save (1)"));
  expect(invoke).toHaveBeenCalledWith("update_server_configuration", {
    generation: 7,
    request,
  });
  expect(await screen.findByText(/Saved\. Restart/)).toBeTruthy();
});

test("retries loading settings after both saving and reloading fail", async () => {
  const user = userEvent.setup();
  const item = {
    name: "recall_vector_weight",
    level: "global",
    edit_level: "dynamic",
    value: 1,
  };
  vi.mocked(invoke)
    .mockResolvedValueOnce({ items: [item] })
    .mockRejectedValueOnce(new Error("save unconfirmed"))
    .mockRejectedValueOnce(new Error("server unavailable"))
    .mockResolvedValueOnce({ items: [{ ...item, value: 3 }] });
  render(<ServerConfiguration generation={7} zh={false} />);
  const load = screen.getByRole<HTMLButtonElement>("button", {
    name: "Load settings",
  });
  await user.click(load);
  const label = "global · recall_vector_weight";
  const field = screen.getByLabelText(label);
  await user.clear(field);
  await user.type(field, "2");
  expect(load.disabled).toBe(true);

  await user.click(screen.getByText("Save (1)"));
  expect(await screen.findByText(/Save unconfirmed/)).toBeTruthy();
  await user.click(load);
  expect(await screen.findByText(/Check the Server version/)).toBeTruthy();
  expect(load.disabled).toBe(false);
  await user.click(load);
  expect((await screen.findByLabelText<HTMLInputElement>(label)).value).toBe(
    "3",
  );
  expect(screen.getByText("Save (0)")).toBeTruthy();
});
