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

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { TopBar } from "../src/app/TopBar";
import { desktopApi } from "../src/shared/ipc";
import type { DesktopState, ScopeDescriptor } from "../src/generated/ipc";

// Exercise the real Radix DropdownMenu keyboard, focus, and dismiss behavior.
vi.unmock("radix-ui");

vi.mock("@tauri-apps/api/core", () => ({
  isTauri: () => true,
  invoke: vi.fn(),
}));
vi.mock("../src/shared/ipc", () => ({
  desktopApi: {
    scopes: vi.fn(),
    cancelScopes: vi.fn().mockResolvedValue(undefined),
    state: vi.fn(),
  },
}));

function makeScope(scope_id: string, title: string): ScopeDescriptor {
  return {
    scope_id,
    title,
    summary: "",
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
}

function makeState(activeScope: ScopeDescriptor): DesktopState {
  const report = {
    connectionId: "svc-kbd",
    revision: 1,
    checkedAt: 1700000000000,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready" as const, checks: {} }, error: null },
    identity: { value: null, error: null },
    connectionIdentity: {
      value: {
        server_id: "server-kbd",
        authentication: "disabled" as const,
        access_mode: "disabled" as const,
        principal: null,
      },
      error: null,
    },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: true,
    supportedOperations: ["list_scopes", "get_scope"],
  };
  return {
    generation: 1,
    profiles: [
      {
        id: "svc-kbd",
        revision: 1,
        name: "Keyboard Service",
        endpoint: "http://127.0.0.1:8000",
        authentication: "unauthenticated_loopback",
        caPem: null,
        credentialState: "not_required",
      },
    ],
    reports: [report],
    active: {
      connectionId: "svc-kbd",
      generation: 1,
      report,
      scope: activeScope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

test("supports keyboard-only search, arrow navigation between duplicate titles, Enter selection, and Esc cancellation with real Radix menu", async () => {
  const defaultSpace = makeScope("scope-default", "Default Space");
  const dupA = makeScope("scope-release-team-a", "Release Assistant");
  const dupB = makeScope("scope-release-team-b", "Release Assistant");
  const state = makeState(defaultSpace);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query.trim().toLowerCase().includes("release")) {
      return { items: [dupA, dupB], next_cursor: null };
    }
    return { items: [defaultSpace, dupA], next_cursor: null };
  });

  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  // Open switcher via keyboard only.
  const trigger = screen.getByRole("button", {
    name: "Current memory space: Default Space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");

  // Search input receives focus automatically on open.
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });
  await waitFor(() => expect(document.activeElement).toBe(input));

  // Typing characters that match menu item initials ("r", "s", space) never loses focus to Radix typeahead.
  await user.type(input, "Release Assistant");
  expect(document.activeElement).toBe(input);

  const optionA = await screen.findByRole("menuitemradio", {
    name: /scope-release-team-a/,
  });
  const optionB = screen.getByRole("menuitemradio", {
    name: /scope-release-team-b/,
  });

  // ArrowDown moves from input to optionA, then optionB; ArrowUp returns to optionA, then back to input.
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(optionA);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(optionB);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(optionA);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(input);

  // Escape cancels without changing the active space and restores focus to trigger.
  await user.keyboard("{Escape}");
  await waitFor(() =>
    expect(
      screen.queryByRole("textbox", { name: "Search memory spaces by name" }),
    ).toBeNull(),
  );
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(trigger);

  // Reopen via keyboard, search again, navigate to the second duplicate, and press Enter to select.
  await user.keyboard("{Enter}");
  const reopenedInput = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });
  await waitFor(() => expect(document.activeElement).toBe(reopenedInput));
  await user.type(reopenedInput, "Release");

  const secondA = await screen.findByRole("menuitemradio", {
    name: /scope-release-team-a/,
  });
  const secondB = screen.getByRole("menuitemradio", {
    name: /scope-release-team-b/,
  });

  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(secondA);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(secondB);
  await user.keyboard("{Enter}");

  await waitFor(() =>
    expect(onSelectScope).toHaveBeenCalledWith(1, "scope-release-team-b"),
  );
  await waitFor(() =>
    expect(
      screen.queryByRole("textbox", { name: "Search memory spaces by name" }),
    ).toBeNull(),
  );
});

test("leaves Arrow, Enter, and Escape keys to the IME during composition in real Radix menu", async () => {
  const defaultSpace = makeScope("scope-default", "默认空间");
  const cnTarget = makeScope("scope-cn-release", "发布助手");
  const state = makeState(defaultSpace);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query.includes("发布")) {
      return { items: [cnTarget], next_cursor: null };
    }
    return { items: [defaultSpace], next_cursor: null };
  });

  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "当前记忆空间: 默认空间",
  });
  trigger.focus();
  await user.keyboard("{Enter}");

  const input = await screen.findByRole("textbox", {
    name: "按名称搜索记忆空间",
  });
  await waitFor(() => expect(document.activeElement).toBe(input));

  // Simulate IME composition pausing longer than the debounce window:
  // pre-edit changes, Escape, ArrowDown, Enter, and WKWebView keyCode 229 must
  // not close the menu, steal focus, or issue pre-edit server queries.
  const callsBeforeCompose = vi.mocked(desktopApi.scopes).mock.calls.length;
  fireEvent.compositionStart(input);
  fireEvent.change(input, { target: { value: "fabu" } });
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Escape" });
  fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
  await new Promise((resolve) => setTimeout(resolve, 220));

  expect(document.activeElement).toBe(input);
  expect(screen.getByRole("textbox", { name: "按名称搜索记忆空间" })).toBe(
    input,
  );
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(vi.mocked(desktopApi.scopes).mock.calls.length).toBe(
    callsBeforeCompose,
  );

  fireEvent.change(input, { target: { value: "发布" } });
  fireEvent.compositionEnd(input, { data: "发布" });

  const match = await screen.findByRole("menuitemradio", {
    name: /scope-cn-release/,
  });
  expect(match).toBeTruthy();
  expect(onSelectScope).not.toHaveBeenCalled();
});

test("flushes search on Enter instead of selecting stale results and cancels cleanly with Esc from a highlighted item", async () => {
  const defaultSpace = makeScope("scope-default", "Default Space");
  const dupA = makeScope("scope-dup-a", "Release Assistant");
  const dupB = makeScope("scope-dup-b", "Release Assistant");
  const state = makeState(defaultSpace);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "Release") {
      return { items: [dupA, dupB], next_cursor: null };
    }
    return { items: [defaultSpace], next_cursor: null };
  });

  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Default Space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");

  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });
  await waitFor(() => expect(document.activeElement).toBe(input));

  // Typing and pressing Enter immediately flushes the server query rather than selecting Default Space.
  await user.type(input, "Release{Enter}");
  expect(onSelectScope).not.toHaveBeenCalled();
  const firstMatch = await screen.findByRole("menuitemradio", {
    name: /scope-dup-a/,
  });
  expect(firstMatch).toBeTruthy();

  // Pressing Enter in the input when multiple matches exist moves focus to the first match instead of guessing.
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(firstMatch);
  expect(onSelectScope).not.toHaveBeenCalled();

  // Pressing Esc from a highlighted item closes the menu, restores focus to trigger, and preserves active space.
  await user.keyboard("{Escape}");
  await waitFor(() =>
    expect(
      screen.queryByRole("textbox", { name: "Search memory spaces by name" }),
    ).toBeNull(),
  );
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(trigger);
});

test("supports Tab between search input and clear button in real Radix menu", async () => {
  const defaultSpace = makeScope("scope-default", "Default Space");
  const target = makeScope("scope-release", "Release Assistant");
  const state = makeState(defaultSpace);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query.trim().toLowerCase().includes("release")) {
      return { items: [target], next_cursor: null };
    }
    return { items: [defaultSpace, target], next_cursor: null };
  });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Default Space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");
  const input = await screen.findByRole<HTMLInputElement>("textbox", {
    name: "Search memory spaces by name",
  });
  await waitFor(() => expect(document.activeElement).toBe(input));

  await user.type(input, "Release");
  const clearBtn = screen.getByRole("button", { name: "Clear space search" });
  await user.tab();
  expect(document.activeElement).toBe(clearBtn);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(input);
  await user.tab();
  expect(document.activeElement).toBe(clearBtn);
  await user.keyboard("{Enter}");
  await waitFor(() => expect(input.value).toBe(""));
  expect(document.activeElement).toBe(input);
});
