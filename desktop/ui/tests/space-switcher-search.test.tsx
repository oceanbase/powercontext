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
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { TopBar } from "../src/app/TopBar";
import type {
  CheckReport,
  DesktopState,
  ProfileView,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(),
  desktopApi: {
    setMenuLanguage: vi.fn().mockResolvedValue(undefined),
    observeRuntimeLiveness: vi.fn(),
    observeRuntimeCapabilities: vi.fn(),
    probeRuntimeReadiness: vi.fn(),
    cancelRuntime: vi.fn(),
    stats: vi.fn(),
    cancelStats: vi.fn(),
    sessionSummary: vi.fn(),
    resetSessionObservations: vi.fn(),
    previewSessionDiagnostics: vi.fn(),
    remember: vi.fn(),
    listMemories: vi.fn(),
    search: vi.fn(),
    atomicEntry: vi.fn(),
    atomicMemoryState: vi.fn(),
    replaceAtomicMemory: vi.fn(),
    forgetAtomicMemory: vi.fn(),
    cancelMemory: vi.fn(),
    state: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    check: vi.fn(),
    retryConnection: vi.fn(),
    probeReadiness: vi.fn(),
    disconnect: vi.fn(),
    invalidate: vi.fn(),
    scopes: vi.fn(),
    defaultScope: vi.fn(),
    cancelScopes: vi.fn(),
    selectScope: vi.fn(),
    createScope: vi.fn(),
    updateScope: vi.fn(),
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

function makeReport(
  connectionId: string,
  supportedOperations: string[],
): CheckReport {
  return {
    connectionId,
    revision: 1,
    checkedAt: 1700000000000,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: null, error: null },
    identity: { value: null, error: null },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: true,
    supportedOperations,
  };
}

function makeConnectedState({
  generation = 1,
  connectionId = "svc-1",
  connectionName = "Local service",
  scope = makeScope("scope-origin", "Original space"),
  supportedOperations = [
    "get_connection_identity",
    "list_scopes",
    "get_scope",
    "list_atomic_memories",
    "search_memory",
    "remember_memory",
    "get_artifact_revision",
  ],
}: {
  generation?: number;
  connectionId?: string;
  connectionName?: string;
  scope?: ScopeDescriptor | null;
  supportedOperations?: string[];
} = {}): DesktopState {
  const profile: ProfileView = {
    id: connectionId,
    revision: 1,
    name: connectionName,
    endpoint: "http://127.0.0.1:8000",
    authentication: "unauthenticated_loopback",
    caPem: null,
    credentialState: "not_required",
  };
  const report = makeReport(connectionId, supportedOperations);
  return {
    generation,
    profiles: [profile],
    reports: [report],
    active: {
      connectionId,
      generation,
      report,
      scope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.localStorage.clear();
  globalThis.localStorage.setItem("desktop-language", "en");
  vi.mocked(desktopApi.listMemories).mockResolvedValue({
    items: [],
    next_cursor: null,
  });
  vi.mocked(desktopApi.stats).mockRejectedValue({ code: "unsupported" });
});

afterEach(() => {
  cleanup();
});

test("finds a space beyond page 1 among 50+ spaces via server-side title search and restores normal list on clear", async () => {
  const catalog: ScopeDescriptor[] = [];
  for (let i = 1; i <= 55; i += 1) {
    catalog.push(
      makeScope(`scope-item-${String(i).padStart(2, "0")}`, `Project ${i}`),
    );
  }
  const pageTwoTarget = makeScope("scope-release-team-b", "Release Assistant");
  catalog.push(pageTwoTarget);

  const initial = makeConnectedState({ scope: catalog[0] });
  vi.mocked(desktopApi.state).mockResolvedValue(initial);
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, query, cursor) => {
      if (!query) {
        if (!cursor) {
          return { items: catalog.slice(0, 50), next_cursor: "cursor-page-2" };
        }
        return { items: catalog.slice(50), next_cursor: null };
      }
      const matches = catalog.filter((s) =>
        s.title.toLowerCase().includes(query.toLowerCase()),
      );
      return { items: matches, next_cursor: null };
    },
  );

  const user = userEvent.setup();
  render(<App />);

  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Project 1",
    }),
  );
  // Page 1 has 50 items; target on page 2 is not present yet.
  await screen.findByRole("menuitemradio", { name: /Project 50/ });
  expect(
    screen.queryByRole("menuitemradio", { name: /Release Assistant/ }),
  ).toBeNull();
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "", null);

  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  await user.type(searchInput, "Assistant");

  expect(
    await screen.findByRole("menuitemradio", {
      name: /Release Assistant.*scope-release-team-b/,
    }),
  ).toBeTruthy();
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Assistant", null);

  // Clearing restores the normal list immediately with cursor reset.
  await user.click(screen.getByRole("button", { name: "Clear space search" }));
  await screen.findByRole("menuitemradio", { name: /Project 50/ });
  expect(
    screen.queryByRole("menuitemradio", { name: /Release Assistant/ }),
  ).toBeNull();
  expect(vi.mocked(desktopApi.scopes).mock.lastCall).toEqual([1, "", null]);
});

test("distinguishes identically named spaces by ID, isolates nonmatching active space, and updates title, indicator, and content on select", async () => {
  const activeScope = makeScope("scope-alpha", "Alpha Workspace");
  const dupA = makeScope("scope-release-team-a", "Release Assistant");
  const dupB = makeScope("scope-release-team-b", "Release Assistant");

  const initial = makeConnectedState({ generation: 1, scope: activeScope });
  const switched = makeConnectedState({ generation: 2, scope: dupB });

  vi.mocked(desktopApi.state).mockResolvedValue(initial);
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "Release Assistant") {
      return { items: [dupA, dupB], next_cursor: null };
    }
    if (query === "NoSuchSpace") {
      return { items: [], next_cursor: null };
    }
    return { items: [activeScope, dupA], next_cursor: "cursor-2" };
  });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(switched);
  vi.mocked(desktopApi.listMemories)
    .mockResolvedValueOnce({
      items: [
        {
          artifact: {
            family: "atomic-memory",
            artifact_id: "mem-alpha",
            revision: 1,
          },
          kind: "note",
          text: "Alpha memory item",
          state: "active",
          state_version: 1,
          merged_into_id: null,
        },
      ],
      next_cursor: null,
    })
    .mockResolvedValueOnce({
      items: [
        {
          artifact: {
            family: "atomic-memory",
            artifact_id: "mem-team-b",
            revision: 1,
          },
          kind: "note",
          text: "Team B release checklist",
          state: "active",
          state_version: 1,
          merged_into_id: null,
        },
      ],
      next_cursor: null,
    });

  const user = userEvent.setup();
  render(<App />);

  await user.click(await screen.findByRole("button", { name: "Memories" }));
  expect(await screen.findByText("Alpha memory item")).toBeTruthy();

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Alpha Workspace",
    }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });

  // Nonmatching active space appears separately and never counts as a match.
  await user.type(searchInput, "NoSuchSpace");
  expect(
    await screen.findByRole("menuitem", {
      name: 'No spaces match "NoSuchSpace".',
    }),
  ).toBeTruthy();
  expect(screen.getByText("Current space")).toBeTruthy();
  const activeOnlyOption = screen.getByRole("menuitemradio", {
    name: /Alpha Workspace.*scope-alpha/,
  });
  expect(activeOnlyOption.getAttribute("aria-checked")).toBe("true");
  expect(activeOnlyOption.getAttribute("data-scope-match")).toBeNull();

  // Search for duplicate title: both IDs are shown distinctly; active space is separate.
  await user.clear(searchInput);
  await user.type(searchInput, "Release Assistant");

  const optionA = await screen.findByRole("menuitemradio", {
    name: /Release Assistant.*scope-release-team-a/,
  });
  const optionB = screen.getByRole("menuitemradio", {
    name: /Release Assistant.*scope-release-team-b/,
  });
  expect(optionA.getAttribute("aria-checked")).toBe("false");
  expect(optionB.getAttribute("aria-checked")).toBe("false");

  // Select Team B's space.
  await user.click(optionB);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    1,
    "scope-release-team-b",
  );

  // Top-bar title and displayed content update to Team B's space.
  const updatedTrigger = await screen.findByRole("button", {
    name: "Current memory space: Release Assistant",
  });
  expect(await screen.findByText("Team B release checklist")).toBeTruthy();

  // Reopen and confirm selection indicator points to scope-release-team-b.
  await user.click(updatedTrigger);
  const reopenSearch = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  await user.type(reopenSearch, "Release Assistant");
  const optionAAfterSwitch = await screen.findByRole("menuitemradio", {
    name: /Release Assistant.*scope-release-team-a/,
  });
  const selectedB = screen.getByRole("menuitemradio", {
    name: /Release Assistant.*scope-release-team-b/,
  });
  expect(selectedB.getAttribute("aria-checked")).toBe("true");
  expect(optionAAfterSwitch.getAttribute("aria-checked")).toBe("false");
  expect(screen.queryByText("Current space")).toBeNull();
});

test("deduplicates paginated search results and resets cursor on query edit or clear", async () => {
  const rel1 = makeScope("scope-rel-1", "Release One");
  const relShared = makeScope("scope-rel-shared", "Release Shared");
  const rel2 = makeScope("scope-rel-2", "Release Two");
  const other = makeScope("scope-v2", "Release v2");

  const state = makeConnectedState({ scope: rel1 });
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [rel1], next_cursor: null })
    .mockResolvedValueOnce({
      items: [rel1, relShared],
      next_cursor: "rel-page-2",
    })
    .mockResolvedValueOnce({ items: [relShared, rel2], next_cursor: null })
    .mockResolvedValueOnce({ items: [other], next_cursor: null })
    .mockResolvedValueOnce({ items: [rel1], next_cursor: null });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Release One" }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  await user.type(searchInput, "Release");

  await screen.findByRole("menuitemradio", { name: /Release Shared/ });
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  await screen.findByRole("menuitemradio", { name: /Release Two/ });

  // Deduplicated: Release Shared appears once even though returned on both pages.
  expect(
    screen.getAllByRole("menuitemradio", { name: /Release Shared/ }),
  ).toHaveLength(1);
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [1, "", null],
    [1, "Release", null],
    [1, "Release", "rel-page-2"],
  ]);

  // Editing query resets cursor to null.
  await user.type(searchInput, " v2");
  await screen.findByRole("menuitemradio", { name: /Release v2/ });
  expect(vi.mocked(desktopApi.scopes).mock.lastCall).toEqual([
    1,
    "Release v2",
    null,
  ]);
  expect(
    screen.queryByRole("menuitemradio", { name: /Release Two/ }),
  ).toBeNull();

  // Clearing query resets cursor to null.
  await user.clear(searchInput);
  await waitFor(() =>
    expect(vi.mocked(desktopApi.scopes).mock.lastCall).toEqual([1, "", null]),
  );
});

test("ignores late responses from an older query and from a previous server connection", async () => {
  const activeScope = makeScope("scope-origin", "Original space");
  const alphaScope = makeScope("scope-alpha", "Alpha match");
  const betaScope = makeScope("scope-beta", "Beta match");
  const oldConnScope = makeScope("scope-old-conn", "Old connection space");
  const newConnScope = makeScope("scope-new-conn", "New connection space");

  const alphaDeferred = deferred<ScopePage>();
  const betaDeferred = deferred<ScopePage>();
  const oldConnDeferred = deferred<ScopePage>();

  vi.mocked(desktopApi.scopes).mockImplementation((gen, query) => {
    if (gen === 1 && query === "") {
      return Promise.resolve({ items: [activeScope], next_cursor: null });
    }
    if (gen === 1 && query === "Alpha") return alphaDeferred.promise;
    if (gen === 1 && query === "Beta") return betaDeferred.promise;
    if (gen === 1 && query === "StaleConn") return oldConnDeferred.promise;
    if (gen === 2 && query === "") {
      return Promise.resolve({ items: [newConnScope], next_cursor: null });
    }
    return Promise.resolve({ items: [], next_cursor: null });
  });

  const user = userEvent.setup();
  const stateGen1 = makeConnectedState({
    generation: 1,
    connectionId: "svc-1",
    connectionName: "Server A",
    scope: activeScope,
  });
  const onSelectScope = vi.fn().mockResolvedValue(undefined);

  const { rerender } = render(
    <TopBar
      state={stateGen1}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });

  // Trigger query "Alpha", wait until request is dispatched.
  await user.type(searchInput, "Alpha");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Alpha", null),
  );

  // Rapidly switch query to "Beta" before "Alpha" resolves.
  await user.clear(searchInput);
  await user.type(searchInput, "Beta");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Beta", null),
  );

  // Resolve "Beta" first.
  await act(async () => {
    betaDeferred.resolve({ items: [betaScope], next_cursor: null });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Beta match/ }),
  ).toBeTruthy();

  // Now resolve the older "Alpha" query late — must NOT overwrite "Beta".
  await act(async () => {
    alphaDeferred.resolve({ items: [alphaScope], next_cursor: null });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Beta match/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Alpha match/ }),
  ).toBeNull();

  // Now trigger a search on server connection generation 1, then switch to generation 2.
  await user.clear(searchInput);
  await user.type(searchInput, "StaleConn");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "StaleConn", null),
  );

  const stateGen2 = makeConnectedState({
    generation: 2,
    connectionId: "svc-2",
    connectionName: "Server B",
    scope: newConnScope,
  });
  rerender(
    <TopBar
      state={stateGen2}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  expect(
    await screen.findByRole("menuitemradio", { name: /New connection space/ }),
  ).toBeTruthy();

  // Late response from generation 1 must NOT overwrite generation 2 results.
  await act(async () => {
    oldConnDeferred.resolve({ items: [oldConnScope], next_cursor: null });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /New connection space/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Old connection space/ }),
  ).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();
});

test("supports full keyboard-only navigation, Enter selection, Esc cancellation, and distinguishable long titles/IDs", async () => {
  const activeScope = makeScope("scope-current-default", "Default workspace");
  const longTitle =
    "Enterprise Release Assistant — Global Operations Workspace";
  const longIdA = "scope-enterprise-release-assistant-prod-ap-southeast-0001";
  const longIdB = "scope-enterprise-release-assistant-prod-ap-southeast-0002";
  const matchA = makeScope(longIdA, longTitle);
  const matchB = makeScope(longIdB, longTitle);

  const state = makeConnectedState({ generation: 1, scope: activeScope });
  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "Enterprise Release") {
      return { items: [matchA, matchB], next_cursor: null };
    }
    return { items: [activeScope], next_cursor: "page-2" };
  });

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
    name: "Current memory space: Default workspace",
  });
  trigger.focus();
  await user.keyboard("{Enter}");

  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  expect(document.activeElement).toBe(searchInput);

  await user.type(searchInput, "Enterprise Release");
  const itemA = await screen.findByRole("menuitemradio", {
    name: new RegExp(longIdA),
  });
  const itemB = screen.getByRole("menuitemradio", {
    name: new RegExp(longIdB),
  });
  // Long titles and IDs remain distinguishable with full text and title attributes.
  expect(itemA.textContent).toContain(longTitle);
  expect(itemA.textContent).toContain(longIdA);
  expect(itemB.textContent).toContain(longIdB);

  // Pressing Esc cancels without changing the active space.
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("menu")).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();

  // Reopen with keyboard, search again, navigate with ArrowDown, select second ID with Enter.
  trigger.focus();
  await user.keyboard("{Enter}");
  const reopenedSearch = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  await user.type(reopenedSearch, "Enterprise Release");
  const reopenedItemA = await screen.findByRole("menuitemradio", {
    name: new RegExp(longIdA),
  });
  const reopenedItemB = screen.getByRole("menuitemradio", {
    name: new RegExp(longIdB),
  });

  // ArrowDown moves from search input -> separate active space -> match A -> match B.
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(
    screen.getByRole("menuitemradio", { name: /Default workspace/ }),
  );
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(reopenedItemA);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(reopenedItemB);
  // ArrowUp moves back to match A, then ArrowDown returns to match B.
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(reopenedItemA);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(reopenedItemB);

  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledTimes(1);
  expect(onSelectScope).toHaveBeenCalledWith(1, longIdB);
});

test("handles failed search with retry while keeping active space usable, and preserves exact-ID switching without list permission", async () => {
  const activeScope = makeScope("scope-origin", "Original space");
  const recovered = makeScope("scope-recovered", "Release Assistant");

  // Part 1: Failed search request + retry while active space stays usable.
  const stateWithList = makeConnectedState({
    generation: 1,
    scope: activeScope,
  });
  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [activeScope], next_cursor: null })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [recovered], next_cursor: null });

  const user = userEvent.setup();
  const { unmount } = render(
    <TopBar
      state={stateWithList}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });
  await user.type(searchInput, "Release");

  expect(
    await screen.findByRole("menuitem", {
      name: "Unable to reach the Server.",
    }),
  ).toBeTruthy();
  const retryButton = screen.getByRole("menuitem", { name: "Retry search" });
  // Active space stays unchanged and visible.
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(onSelectScope).not.toHaveBeenCalled();

  // Retry succeeds without closing the menu.
  await user.click(retryButton);
  expect(
    await screen.findByRole("menuitemradio", {
      name: /Release Assistant.*scope-recovered/,
    }),
  ).toBeTruthy();
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [1, "", null],
    [1, "Release", null],
    [1, "Release", null],
  ]);

  unmount();
  vi.clearAllMocks();

  // Part 2: Missing list permission — sends zero list requests and preserves exact-ID switching.
  const stateNoList = makeConnectedState({
    generation: 2,
    scope: activeScope,
    supportedOperations: ["get_connection_identity", "get_scope"],
  });
  const onSelectExact = vi.fn().mockResolvedValue(undefined);
  render(
    <TopBar
      state={stateNoList}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectExact}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  expect(desktopApi.scopes).not.toHaveBeenCalled();
  expect(
    screen.queryByRole("searchbox", { name: "Search memory spaces by title" }),
  ).toBeNull();
  expect(
    screen.getByRole("menuitem", {
      name: "Space listing is unavailable without list permission.",
    }),
  ).toBeTruthy();

  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = screen.getByRole("dialog", { name: "Select space by ID" });
  await user.type(
    within(dialog).getByRole("textbox", { name: "Space ID" }),
    "scope-exact-target{Enter}",
  );
  expect(onSelectExact).toHaveBeenCalledWith(2, "scope-exact-target");
});

test("renders localized Chinese search labels, empty state, and missing-permission notice", async () => {
  const activeScope = makeScope("scope-zh", "研发空间");
  const state = makeConnectedState({ generation: 1, scope: activeScope });
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [activeScope], next_cursor: null })
    .mockResolvedValueOnce({ items: [], next_cursor: null });

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={state}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "当前记忆空间: 研发空间" }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "按名称搜索记忆空间",
  });
  await user.type(searchInput, "不存在");
  expect(
    await screen.findByRole("menuitem", {
      name: "未找到与“不存在”匹配的空间。",
    }),
  ).toBeTruthy();
  expect(screen.getByText("当前空间")).toBeTruthy();

  // Without list permission in Chinese.
  const noListState = makeConnectedState({
    generation: 2,
    scope: activeScope,
    supportedOperations: ["get_connection_identity", "get_scope"],
  });
  rerender(
    <TopBar
      state={noListState}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );
  expect(
    screen.getByRole("menuitem", {
      name: "缺少空间列表权限，无法列出或搜索空间。",
    }),
  ).toBeTruthy();
});

test("re-issues search when returning to a query whose prior response was discarded before debounce", async () => {
  const activeScope = makeScope("scope-origin", "Original space");
  const alphaScope = makeScope("scope-alpha", "Alpha match");

  const firstAlphaDeferred = deferred<ScopePage>();
  const secondAlphaDeferred = deferred<ScopePage>();
  let alphaCalls = 0;

  vi.mocked(desktopApi.scopes).mockImplementation((gen, query) => {
    if (gen === 1 && query === "") {
      return Promise.resolve({ items: [activeScope], next_cursor: null });
    }
    if (gen === 1 && query === "Alpha") {
      alphaCalls += 1;
      return alphaCalls === 1
        ? firstAlphaDeferred.promise
        : secondAlphaDeferred.promise;
    }
    return Promise.resolve({ items: [], next_cursor: null });
  });

  const user = userEvent.setup({ delay: null });
  const state = makeConnectedState({ generation: 1, scope: activeScope });

  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });

  // Start an "Alpha" request.
  await user.type(searchInput, "Alpha");
  await waitFor(() => expect(alphaCalls).toBe(1));

  // Type "x" ("Alphax"), resolve "Alpha" while the field reads "Alphax" (discarded),
  // then backspace back to "Alpha" before the 150 ms debounce fires.
  await user.type(searchInput, "x");
  expect((searchInput as HTMLInputElement).value).toBe("Alphax");

  await act(async () => {
    firstAlphaDeferred.resolve({ items: [alphaScope], next_cursor: null });
  });
  expect(
    screen.queryByRole("menuitemradio", { name: /Alpha match/ }),
  ).toBeNull();

  await user.keyboard("{Backspace}");
  expect((searchInput as HTMLInputElement).value).toBe("Alpha");
  expect(desktopApi.scopes).not.toHaveBeenCalledWith(1, "Alphax", null);

  // Returning to "Alpha" must issue a fresh request instead of staying stuck loading.
  await waitFor(() => expect(alphaCalls).toBe(2));

  await act(async () => {
    secondAlphaDeferred.resolve({ items: [alphaScope], next_cursor: null });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Alpha match/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitem", { name: "Loading spaces..." }),
  ).toBeNull();
});

test("ignores Enter and navigation/cancel keys during IME composition with a single match, then selects on normal Enter", async () => {
  const activeScope = makeScope("scope-origin", "Original space");
  const singleMatch = makeScope("scope-release-single", "Release Assistant");

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "Release") {
      return { items: [singleMatch], next_cursor: null };
    }
    return { items: [activeScope], next_cursor: null };
  });

  const user = userEvent.setup({ delay: null });
  const state = makeConnectedState({ generation: 1, scope: activeScope });
  const onSelectScope = vi.fn().mockResolvedValue(undefined);

  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  const searchInput = screen.getByRole("searchbox", {
    name: "Search memory spaces by title",
  });

  await user.type(searchInput, "Release");
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Assistant/ }),
  ).toBeTruthy();

  // Pressing Enter, ArrowDown, ArrowUp, or Escape during IME composition must not select, move focus, or close.
  fireEvent.keyDown(searchInput, { key: "Enter", isComposing: true });
  fireEvent.keyDown(searchInput, { key: "ArrowDown", isComposing: true });
  fireEvent.keyDown(searchInput, { key: "ArrowUp", isComposing: true });
  fireEvent.keyDown(searchInput, { key: "Escape", isComposing: true });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(searchInput);
  expect(
    screen.getByRole("searchbox", { name: "Search memory spaces by title" }),
  ).toBeTruthy();

  // Same when composition state is tracked via compositionstart / compositionend.
  fireEvent.compositionStart(searchInput);
  fireEvent.keyDown(searchInput, { key: "Enter" });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(
    screen.getByRole("searchbox", { name: "Search memory spaces by title" }),
  ).toBeTruthy();
  fireEvent.compositionEnd(searchInput);

  // Normal non-composing Enter selects the single match and closes the switcher.
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledTimes(1);
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-release-single");
  expect(screen.queryByRole("menu")).toBeNull();
});
