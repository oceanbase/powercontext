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
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { TopBar } from "../src/app/TopBar";
import type {
  DesktopState,
  ExactScopeStatistics,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

// The switcher's keyboard contract depends on real Radix menu behavior, so this
// file opts out of the lightweight menu doubles from the shared setup.
vi.unmock("radix-ui");

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    state: vi.fn(),
    check: vi.fn(),
    disconnect: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    retryConnection: vi.fn(),
    defaultScope: vi.fn(),
    selectScope: vi.fn(),
    createScope: vi.fn(),
    updateScope: vi.fn(),
    scopes: vi.fn(),
    stats: vi.fn(),
    cancelStats: vi.fn(async () => undefined),
    remember: vi.fn(),
    search: vi.fn(),
    atomicEntry: vi.fn(),
    setMenuLanguage: vi.fn(async () => undefined),
  },
}));

beforeAll(() => {
  // Radix measures floating content; jsdom does not provide ResizeObserver.
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

afterEach(() => {
  cleanup();
  globalThis.localStorage?.clear();
  vi.resetAllMocks();
});

function space(scope_id: string, title: string): ScopeDescriptor {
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

const corePlatform = space("core-platform", "Core Platform");
const releaseFirst = space("release-assistant-web", "Release Assistant");
const releaseTarget = space("release-assistant-mobile", "Release Assistant");
/** Fifty spaces fill the first page; the target sits on the second page. */
const firstPage = [
  corePlatform,
  releaseFirst,
  ...Array.from({ length: 48 }, (_, index) =>
    space(`team-${index + 1}`, `Team space ${index + 1}`),
  ),
];

function connected({
  generation = 1,
  connectionId = "memory-service",
  scope = corePlatform,
  operations = ["list_scopes", "get_scope", "get_stats"],
}: {
  generation?: number;
  connectionId?: string;
  scope?: ScopeDescriptor | null;
  operations?: string[];
} = {}): DesktopState {
  const profile = {
    id: connectionId,
    revision: 1,
    name: connectionId === "memory-service" ? "Memory service" : "Other",
    endpoint: `https://${connectionId}.example.com`,
    authentication: "bearer" as const,
    caPem: null,
    credentialState: "stored" as const,
  };
  const noFact = { value: null, error: null };
  const report = {
    connectionId,
    revision: 1,
    checkedAt: 1,
    liveness: { value: { status: "ok" }, error: null },
    readiness: noFact,
    identity: noFact,
    capabilities: noFact,
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations: operations,
  };
  return {
    profiles: [profile],
    reports: [report],
    generation,
    active: { connectionId, generation, scope, report },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

function statistics(scopeId: string, total: number): ExactScopeStatistics {
  const period = {
    preset: "30d",
    start_date: "2026-11-01",
    end_date: "2026-11-30",
    timezone: "UTC",
  } as const;
  const usage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  return {
    selection: { mode: "exact", scope_ids: [scopeId] },
    scope_ids: [scopeId],
    as_of: "2026-11-30T00:00:00Z",
    inventory: {
      sources: { total: 0, memory_processed: 0, memory_pending: 0 },
      artifacts: { total, by_family: [] },
      candidates: {
        total: 0,
        pending: 0,
        approved: 0,
        rejected: 0,
        by_family: [],
      },
      memory: { entries: { total, active: total, inactive: 0, by_kind: [] } },
    },
    usage: {
      period,
      totals: { generation: usage, embedding: usage },
      by_purpose: [],
      daily: [],
    },
    recall: {
      period,
      estimator: null,
      daily: [],
      totals: {
        preparations: 0,
        ready_preparations: 0,
        comparable_preparations: 0,
        baseline_tokens: 0,
        recalled_tokens: 0,
        token_reduction: 0,
      },
    },
    by_scope: [],
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

/** A Server double that answers title searches by contiguous substring. */
function serveSpaces(spaces: ScopeDescriptor[], pageSize = 50) {
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_generation, query, cursor) => {
      const matches = query
        ? spaces.filter((scope) =>
            scope.title.toLowerCase().includes(query.toLowerCase()),
          )
        : spaces;
      const start = cursor ? Number(cursor.split(":")[1]) : 0;
      const end = start + pageSize;
      return {
        items: matches.slice(start, end),
        next_cursor: end < matches.length ? `${query}:${end}` : null,
      };
    },
  );
}

function scopeCalls() {
  return vi.mocked(desktopApi.scopes).mock.calls;
}

async function openSwitcher(
  user: ReturnType<typeof userEvent.setup>,
  title = "Core Platform",
) {
  const trigger = await screen.findByRole("button", {
    name: `Current memory space: ${title}`,
  });
  trigger.focus();
  await user.keyboard("{Enter}");
  const menu = await screen.findByRole("menu");
  return { trigger, menu };
}

function searchBox() {
  return screen.getByRole("searchbox", {
    name: "Search memory spaces by name",
  });
}

function option(name: string | RegExp) {
  return screen.getByRole("menuitemradio", { name });
}

function renderApp(state: DesktopState = connected()) {
  globalThis.localStorage.setItem("desktop-language", "en");
  vi.mocked(desktopApi.state).mockResolvedValue(state);
  vi.mocked(desktopApi.stats).mockResolvedValue(
    statistics(corePlatform.scope_id, 12),
  );
  render(<App />);
}

test("finds a space beyond the first page by server-side title search and restores the list when cleared", async () => {
  serveSpaces([...firstPage, releaseTarget, space("late", "Late space")]);
  renderApp();
  const user = userEvent.setup();
  await openSwitcher(user);

  expect(
    await screen.findByRole("menuitemradio", { name: /Team space 48/ }),
  ).toBeTruthy();
  expect(screen.queryByText(releaseTarget.scope_id)).toBeNull();
  expect(document.activeElement).toBe(searchBox());

  await user.keyboard("assistant");
  expect(
    await screen.findByRole("menuitemradio", {
      name: /release-assistant-mobile/,
    }),
  ).toBeTruthy();
  expect(scopeCalls()[0]).toEqual([1, "", null]);
  expect(scopeCalls().at(-1)).toEqual([1, "assistant", null]);
  expect(
    screen.queryByRole("menuitemradio", { name: /Team space/ }),
  ).toBeNull();
  expect(screen.getByRole("status").textContent).toBe(
    "2 matching spaces found.",
  );

  await user.clear(searchBox());
  expect(
    await screen.findByRole("menuitemradio", { name: /Team space 48/ }),
  ).toBeTruthy();
  expect(scopeCalls().at(-1)).toEqual([1, "", null]);
  expect(screen.queryByText(releaseTarget.scope_id)).toBeNull();
  expect(
    screen.getByRole("menuitem", { name: "Load more spaces" }),
  ).toBeTruthy();
});

test("distinguishes same-name spaces by ID and switches to the chosen one with the keyboard", async () => {
  const longTitle = `Release Assistant ${"long title ".repeat(12)}end`;
  const longId = `release-assistant-${"x".repeat(80)}-tail`;
  serveSpaces([...firstPage, releaseTarget, space(longId, longTitle)]);
  const selected = connected({ generation: 2, scope: releaseTarget });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(selected);
  renderApp();
  vi.mocked(desktopApi.stats).mockImplementation(async (generation) =>
    generation === 2
      ? statistics(releaseTarget.scope_id, 34)
      : statistics(corePlatform.scope_id, 12),
  );
  const user = userEvent.setup();
  expect(await screen.findByText("12")).toBeTruthy();
  const { trigger } = await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });

  await user.keyboard("Release Assistant");
  await screen.findByRole("menuitemradio", {
    name: /release-assistant-mobile/,
  });

  // The active space stays visible in its own group and is not a match.
  const current = screen.getByRole("group", { name: "Current space" });
  expect(within(current).getByRole("menuitemradio").textContent).toContain(
    corePlatform.scope_id,
  );
  expect(
    within(current).getByRole("menuitemradio").getAttribute("aria-checked"),
  ).toBe("true");
  const matches = screen.getByRole("group", { name: "Matching spaces" });
  const matchOptions = within(matches).getAllByRole("menuitemradio");
  expect(matchOptions.map((item) => item.textContent)).toEqual([
    `Release Assistant${releaseFirst.scope_id}`,
    `Release Assistant${releaseTarget.scope_id}`,
    `${longTitle}${longId}`,
  ]);
  expect(screen.getByRole("status").textContent).toBe(
    "3 matching spaces found.",
  );

  // Arrow keys move a visible highlight through the current space and matches.
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(
    within(current).getByRole("menuitemradio"),
  );
  await user.keyboard("{ArrowDown}{ArrowDown}");
  expect(document.activeElement).toBe(matchOptions[1]);
  expect(matchOptions[1].hasAttribute("data-highlighted")).toBe(true);
  await user.keyboard("{Enter}");

  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
    1,
    releaseTarget.scope_id,
  );
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Release Assistant",
    }),
  ).toBeTruthy();
  expect(await screen.findByText("34")).toBeTruthy();
  expect(screen.queryByText("12")).toBeNull();
  expect(trigger.isConnected).toBe(true);

  await openSwitcher(user, "Release Assistant");
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });
  expect(
    option(new RegExp(releaseTarget.scope_id)).getAttribute("aria-checked"),
  ).toBe("true");
  expect(
    option(new RegExp(releaseFirst.scope_id)).getAttribute("aria-checked"),
  ).toBe("false");
});

test("Enter selects only an unambiguous match and Escape cancels without switching", async () => {
  serveSpaces([...firstPage, releaseTarget, space("unique", "Unique space")]);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(
    connected({ generation: 2, scope: space("unique", "Unique space") }),
  );
  renderApp();
  const user = userEvent.setup();
  const { trigger } = await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });

  await user.keyboard("Release Assistant");
  await screen.findByRole("menuitemradio", {
    name: /release-assistant-mobile/,
  });
  await user.keyboard("{Enter}");
  // Two spaces share the name, so Enter moves to the first match instead.
  expect(document.activeElement).toBe(option(/release-assistant-web/));
  expect(desktopApi.selectScope).not.toHaveBeenCalled();

  await user.keyboard("{ArrowDown}{Escape}");
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(document.activeElement).toBe(trigger);
  expect(trigger.getAttribute("aria-label")).toBe(
    "Current memory space: Core Platform",
  );
  expect(desktopApi.selectScope).not.toHaveBeenCalled();

  // Reopening starts a fresh, unfiltered search.
  await openSwitcher(user);
  expect((searchBox() as HTMLInputElement).value).toBe("");
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });
  await user.keyboard("unique");
  await screen.findByRole("menuitemradio", { name: /Unique space/ });
  await user.keyboard("{Enter}");
  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(1, "unique");
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Unique space",
    }),
  ).toBeTruthy();
});

test("pages one query without duplicates and resets the cursor when the query changes", async () => {
  const many = Array.from({ length: 5 }, (_, index) =>
    space(`release-${index}`, `Release ${index}`),
  );
  // The second page repeats an item the Server already returned.
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_generation, query, cursor): Promise<ScopePage> => {
      if (query === "") return { items: firstPage, next_cursor: "list:50" };
      if (!cursor) return { items: many.slice(0, 3), next_cursor: "r:3" };
      return { items: many.slice(2), next_cursor: null };
    },
  );
  renderApp();
  const user = userEvent.setup();
  await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });

  await user.keyboard("Release");
  await screen.findByRole("menuitemradio", { name: /release-2/ });
  expect(screen.getByRole("status").textContent).toBe(
    "Showing 3 matching spaces. More results are available.",
  );
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  await screen.findByRole("menuitemradio", { name: /release-4/ });
  expect(scopeCalls().at(-1)).toEqual([1, "Release", "r:3"]);
  const matches = screen.getByRole("group", { name: "Matching spaces" });
  expect(
    within(matches)
      .getAllByRole("menuitemradio")
      .map((item) => item.textContent),
  ).toEqual(many.map((scope) => `${scope.title}${scope.scope_id}`));
  expect(
    screen.queryByRole("menuitem", { name: "Load more spaces" }),
  ).toBeNull();

  await user.type(searchBox(), " 1");
  await waitFor(() =>
    expect(scopeCalls().at(-1)).toEqual([1, "Release 1", null]),
  );
  await user.clear(searchBox());
  await waitFor(() => expect(scopeCalls().at(-1)).toEqual([1, "", null]));
  expect(
    scopeCalls().filter(([, query, cursor]) => query !== "Release" && cursor),
  ).toEqual([]);
});

test("ignores a late response from an older query", async () => {
  const older = deferred<ScopePage>();
  const newer = deferred<ScopePage>();
  vi.mocked(desktopApi.scopes).mockImplementation(async (_g, query) => {
    if (query === "") return { items: firstPage, next_cursor: null };
    if (query === "Rel") return older.promise;
    return newer.promise;
  });
  renderApp();
  const user = userEvent.setup();
  await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });

  await user.keyboard("Rel");
  await waitFor(() => expect(scopeCalls().at(-1)).toEqual([1, "Rel", null]));
  await user.keyboard("ease Assistant");
  await waitFor(() =>
    expect(scopeCalls().at(-1)).toEqual([1, "Release Assistant", null]),
  );
  await act(async () => newer.resolve({ items: [releaseTarget] }));
  await act(async () =>
    older.resolve({ items: [space("relay", "Relay"), releaseFirst] }),
  );

  expect(option(/release-assistant-mobile/)).toBeTruthy();
  expect(screen.queryByRole("menuitemradio", { name: /Relay/ })).toBeNull();
  expect(
    screen.queryByRole("menuitemradio", { name: /release-assistant-web/ }),
  ).toBeNull();
  expect(screen.getByRole("status").textContent).toBe(
    "1 matching space found.",
  );
});

test("ignores a late response from a previous server connection", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const previous = deferred<ScopePage>();
  vi.mocked(desktopApi.scopes).mockImplementation(async (generation, query) => {
    if (generation === 1 && query === "") return { items: firstPage };
    if (generation === 1) return previous.promise;
    return query
      ? { items: [space("new-release", "Release Assistant")] }
      : { items: [space("new-home", "New server home")] };
  });
  const props = {
    language: "en" as const,
    onManageConnections: vi.fn(),
    onSelectScope: vi.fn(async () => undefined),
  };
  const { rerender } = render(<TopBar state={connected()} {...props} />);
  const user = userEvent.setup();
  await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });
  await user.keyboard("Release");
  await waitFor(() =>
    expect(scopeCalls().at(-1)).toEqual([1, "Release", null]),
  );

  const replacement = connected({
    generation: 2,
    connectionId: "other-service",
    scope: space("new-home", "New server home"),
  });
  rerender(<TopBar state={replacement} {...props} />);
  await screen.findByRole("menuitemradio", { name: /New server home/ });
  await act(async () => previous.resolve({ items: [releaseFirst] }));
  expect(
    screen.queryByRole("menuitemradio", { name: /release-assistant-web/ }),
  ).toBeNull();

  await user.type(searchBox(), "Release");
  expect(
    await screen.findByRole("menuitemradio", { name: /new-release/ }),
  ).toBeTruthy();
  expect(scopeCalls().at(-1)).toEqual([2, "Release", null]);
  expect(
    screen.queryByRole("menuitemradio", { name: /release-assistant-web/ }),
  ).toBeNull();
  expect(props.onSelectScope).not.toHaveBeenCalled();
});

test("separates empty results from a failed search and retries without changing the active space", async () => {
  let fail = true;
  vi.mocked(desktopApi.scopes).mockImplementation(async (_g, query) => {
    if (query === "") return { items: firstPage };
    if (query === "missing") return { items: [] };
    if (fail) {
      fail = false;
      throw { code: "network" };
    }
    return { items: [releaseTarget] };
  });
  renderApp();
  const user = userEvent.setup();
  const { trigger } = await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });

  await user.keyboard("missing");
  expect(
    await screen.findByRole("menuitem", {
      name: "No space names contain “missing”.",
    }),
  ).toBeTruthy();
  expect(screen.queryByRole("menuitem", { name: "Try again" })).toBeNull();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  // The current space is still listed, but the search has no matches.
  expect(
    within(screen.getByRole("group", { name: "Current space" })).getByRole(
      "menuitemradio",
    ),
  ).toBeTruthy();
  expect(screen.queryByRole("group", { name: "Matching spaces" })).toBeNull();

  await user.clear(searchBox());
  await user.type(searchBox(), "Release");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  expect(
    screen.queryByRole("menuitem", { name: /No space names contain/ }),
  ).toBeNull();
  await user.click(screen.getByRole("menuitem", { name: "Try again" }));
  expect(
    await screen.findByRole("menuitemradio", {
      name: /release-assistant-mobile/,
    }),
  ).toBeTruthy();
  expect(scopeCalls().slice(-2)).toEqual([
    [1, "Release", null],
    [1, "Release", null],
  ]);
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  expect(trigger.getAttribute("aria-label")).toBe(
    "Current memory space: Core Platform",
  );
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
});

test("without list permission sends no list request and keeps exact-ID switching", async () => {
  const exact = space("exact-space", "Exact space");
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(
    connected({
      generation: 2,
      scope: exact,
      operations: ["get_scope", "get_stats"],
    }),
  );
  renderApp(connected({ operations: ["get_scope", "get_stats"] }));
  const user = userEvent.setup();
  await openSwitcher(user);

  expect(
    screen.getByRole("menuitem", {
      name: "Your permissions do not include listing spaces.",
    }),
  ).toBeTruthy();
  expect(screen.queryByRole("searchbox")).toBeNull();
  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = await screen.findByRole("dialog", {
    name: "Select space by ID",
  });
  await user.type(
    within(dialog).getByRole("textbox", { name: "Space ID" }),
    "exact-space{Enter}",
  );
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Exact space",
    }),
  ).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
    1,
    "exact-space",
  );
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

test("labels the space search in Chinese", async () => {
  serveSpaces([...firstPage, releaseTarget]);
  vi.mocked(desktopApi.state).mockResolvedValue(connected());
  vi.mocked(desktopApi.stats).mockResolvedValue(
    statistics(corePlatform.scope_id, 12),
  );
  globalThis.localStorage.setItem("desktop-language", "zh");
  render(<App />);
  const user = userEvent.setup();
  const trigger = await screen.findByRole("button", {
    name: "当前记忆空间: Core Platform",
  });
  trigger.focus();
  await user.keyboard("{Enter}");
  const search = await screen.findByRole("searchbox", {
    name: "按名称搜索记忆空间",
  });
  expect(search.getAttribute("placeholder")).toBe("输入空间名称的一部分");
  await user.keyboard("nothing");
  expect(
    await screen.findByRole("menuitem", {
      name: "没有名称包含“nothing”的空间。",
    }),
  ).toBeTruthy();
  expect(screen.getByRole("group", { name: "当前空间" })).toBeTruthy();
});

test("an IME composition neither searches, selects nor closes the menu until it is committed", async () => {
  const unique = space("unique-zh", "发布助手");
  serveSpaces([...firstPage, unique]);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(
    connected({ generation: 2, scope: unique }),
  );
  renderApp();
  const user = userEvent.setup();
  await openSwitcher(user);
  await screen.findByRole("menuitemradio", { name: /Team space 1\b/ });
  const input = searchBox() as HTMLInputElement;

  // Type pinyin inside a composition.
  fireEvent.compositionStart(input);
  fireEvent.change(input, { target: { value: "fabu" } });
  fireEvent.keyDown(input, { key: "Enter", isComposing: true });
  // WebKit reports the committing keydown as keyCode 229, not isComposing.
  fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
  fireEvent.keyDown(input, { key: "ArrowDown", isComposing: true });
  fireEvent.keyDown(input, { key: "Escape", isComposing: true });
  await new Promise((resolve) => setTimeout(resolve, 300));
  expect(screen.getByRole("menu")).toBeTruthy();
  expect(document.activeElement).toBe(input);
  expect(input.value).toBe("fabu");
  expect(scopeCalls().map(([, query]) => query)).toEqual([""]);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();

  // Committing the composition searches the committed text.
  fireEvent.change(input, { target: { value: "发布" } });
  fireEvent.compositionEnd(input);
  await screen.findByRole("menuitemradio", { name: /unique-zh/ });
  expect(scopeCalls().at(-1)).toEqual([1, "发布", null]);
  expect(scopeCalls().some(([, query]) => query === "fabu")).toBe(false);

  // WebKit can deliver the committing Enter after compositionend with
  // isComposing false; its keyCode 229 must still not select.
  fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(input);

  // A plain Enter after the composition selects the single match.
  fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
  await waitFor(() =>
    expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
      1,
      "unique-zh",
    ),
  );
});

test("hovering the list keeps focus in the search field and a click still selects", async () => {
  serveSpaces([...firstPage, releaseTarget]);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(
    connected({ generation: 2, scope: releaseTarget }),
  );
  renderApp();
  const user = userEvent.setup();
  await openSwitcher(user);
  const hovered = await screen.findByRole("menuitemradio", {
    name: /Team space 2\b/,
  });
  const input = searchBox() as HTMLInputElement;

  // A pointer resting on or leaving an item must not take focus.
  await user.hover(hovered);
  expect(document.activeElement).toBe(input);
  // Moving to the next item leaves the first one.
  await user.hover(option(/Team space 3\b/));
  expect(document.activeElement).toBe(input);
  await user.hover(hovered);
  await user.keyboard("release");
  expect(input.value).toBe("release");
  expect(document.activeElement).toBe(input);

  await user.click(
    await screen.findByRole("menuitemradio", {
      name: /release-assistant-mobile/,
    }),
  );
  await waitFor(() =>
    expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
      1,
      releaseTarget.scope_id,
    ),
  );
});
