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
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { TopBar } from "../src/app/TopBar";
import { desktopApi } from "../src/shared/ipc";
import type {
  DesktopState,
  ExactScopeStatistics,
  ListAtomicMemoryResponse,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";

vi.mock("@tauri-apps/api/core", () => ({
  isTauri: () => true,
  invoke: vi.fn(),
}));
vi.mock("@tauri-apps/api/webview", () => ({
  getCurrentWebview: () => ({ setZoom: vi.fn().mockResolvedValue(undefined) }),
}));
vi.mock("@tauri-apps/api/window", () => ({
  getCurrentWindow: () => ({
    close: vi.fn(),
    minimize: vi.fn(),
    toggleMaximize: vi.fn(),
  }),
}));
vi.mock("../src/shared/ipc", () => ({
  desktopApi: {
    setMenuLanguage: vi.fn().mockResolvedValue(undefined),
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
    cancelScopes: vi.fn().mockResolvedValue(undefined),
    selectScope: vi.fn(),
    createScope: vi.fn(),
    updateScope: vi.fn(),
    stats: vi.fn(),
    cancelStats: vi.fn().mockResolvedValue(undefined),
    remember: vi.fn(),
    listMemories: vi.fn(),
    search: vi.fn(),
    atomicEntry: vi.fn(),
    atomicMemoryState: vi.fn(),
    replaceAtomicMemory: vi.fn(),
    forgetAtomicMemory: vi.fn(),
    cancelMemory: vi.fn().mockResolvedValue(undefined),
    observeRuntimeLiveness: vi.fn(),
    observeRuntimeCapabilities: vi.fn(),
    probeRuntimeReadiness: vi.fn(),
    cancelRuntime: vi.fn().mockResolvedValue(undefined),
    sessionSummary: vi.fn(),
    resetSessionObservations: vi.fn(),
    previewSessionDiagnostics: vi.fn(),
  },
}));
vi.mock("../src/shared/ops", () => ({
  opsApi: {
    inspect: vi.fn().mockResolvedValue({ outcome: "succeeded" }),
    agentDiscover: vi.fn().mockResolvedValue({
      hosts: [],
      otherConfigurations: [],
    }),
    localModelStatus: vi.fn().mockResolvedValue({
      outcome: "succeeded",
    }),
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

function makeStats(scopeId: string): ExactScopeStatistics {
  const period = {
    preset: "30d",
    start_date: "2026-12-01",
    end_date: "2026-12-30",
    timezone: "UTC",
  } as const;
  const usage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  return {
    selection: { mode: "exact", scope_ids: [scopeId] },
    scope_ids: [scopeId],
    as_of: "2026-12-30T00:00:00Z",
    inventory: {
      sources: { total: 0, memory_processed: 0, memory_pending: 0 },
      artifacts: { total: 0, by_family: [] },
      candidates: {
        total: 0,
        pending: 0,
        approved: 0,
        rejected: 0,
        by_family: [],
      },
      memory: { entries: { total: 0, active: 0, inactive: 0, by_kind: [] } },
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
      totals: {
        preparations: 0,
        ready_preparations: 0,
        comparable_preparations: 0,
        baseline_tokens: 0,
        recalled_tokens: 0,
        token_reduction: 0,
      },
      daily: [],
    },
    by_scope: [],
  };
}

function makeConnectedState(options?: {
  connectionId?: string;
  profileName?: string;
  generation?: number;
  scope?: ScopeDescriptor | null;
  supportedOperations?: string[];
}): DesktopState {
  const connectionId = options?.connectionId ?? "svc-main";
  const generation = options?.generation ?? 1;
  const scope =
    options?.scope === undefined
      ? makeScope("scope-default-000", "Default Space")
      : options.scope;
  const supportedOperations = options?.supportedOperations ?? [
    "list_scopes",
    "get_scope",
    "list_atomic_memories",
    "search_memory",
    "get_stats",
  ];
  const report = {
    connectionId,
    revision: 1,
    checkedAt: 1700000000000,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready" as const, checks: {} }, error: null },
    identity: { value: null, error: null },
    connectionIdentity: {
      value: {
        server_id: `server-${connectionId}`,
        authentication: "disabled" as const,
        access_mode: "disabled" as const,
        principal: null,
      },
      error: null,
    },
    capabilities: {
      value: {
        source_types: [],
        artifact_families: [],
        memory_extraction: false,
        handoff_generation: false,
        search_modes: ["fts" as const],
        context_versions: [],
      },
      error: null,
    },
    compatibilityVerified: true,
    anonymousAccess: true,
    supportedOperations,
  };
  return {
    generation,
    profiles: [
      {
        id: connectionId,
        revision: 1,
        name: options?.profileName ?? "Primary Service",
        endpoint: "http://127.0.0.1:8000",
        authentication: "unauthenticated_loopback",
        caPem: null,
        credentialState: "not_required",
      },
    ],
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

function buildFiftyEightSpaces(): ScopeDescriptor[] {
  const spaces: ScopeDescriptor[] = [
    makeScope("scope-default-000", "Default Space"),
    makeScope("scope-rel-team-a-001", "Release Assistant"),
  ];
  for (let index = 2; index < 55; index += 1) {
    spaces.push(
      makeScope(
        `scope-project-${String(index).padStart(3, "0")}`,
        `Project Workspace ${index}`,
      ),
    );
  }
  // Beyond the initial 50-item page, sharing the exact same title.
  spaces.push(makeScope("scope-rel-team-b-055", "Release Assistant"));
  spaces.push(makeScope("scope-billing-056", "Billing Operations"));
  spaces.push(makeScope("scope-archive-057", "Release Archive"));
  return spaces;
}

function createServerScopeListing(allSpaces: ScopeDescriptor[], pageSize = 50) {
  return async (
    _generation: number,
    query: string,
    cursor: string | null,
  ): Promise<ScopePage> => {
    const trimmed = query.trim().toLowerCase();
    const filtered = trimmed
      ? allSpaces.filter((item) => item.title.toLowerCase().includes(trimmed))
      : allSpaces;
    const offset = cursor ? Number(cursor.replace("offset:", "")) : 0;
    const items = filtered.slice(offset, offset + pageSize);
    const nextOffset = offset + pageSize;
    return {
      items,
      next_cursor: nextOffset < filtered.length ? `offset:${nextOffset}` : null,
    };
  };
}

function memoriesForScope(text: string): ListAtomicMemoryResponse {
  return {
    items: [
      {
        artifact: {
          family: "atomic-memory",
          artifact_id: `mem-${text.slice(0, 8)}`,
          revision: 1,
        },
        kind: "note",
        text,
        state: "active",
        state_version: 1,
        merged_into_id: null,
      },
    ],
    next_cursor: null,
  };
}

beforeEach(() => {
  globalThis.localStorage.clear();
  globalThis.localStorage.setItem("desktop-language", "en");
  vi.mocked(desktopApi.stats).mockImplementation(async () =>
    makeStats("scope-default-000"),
  );
  vi.mocked(desktopApi.listMemories).mockResolvedValue(
    memoriesForScope("Default space initial memory"),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

test("finds a duplicate-named space beyond page 1 via server-side search, isolates nonmatching active space, switches content, and restores normal list on clear", async () => {
  const allSpaces = buildFiftyEightSpaces();
  const targetSpace = allSpaces.find(
    (s) => s.scope_id === "scope-rel-team-b-055",
  )!;
  const initialState = makeConnectedState({
    generation: 1,
    scope: allSpaces[0],
  });
  const switchedState = makeConnectedState({
    generation: 2,
    scope: targetSpace,
  });

  vi.mocked(desktopApi.state).mockResolvedValue(initialState);
  vi.mocked(desktopApi.scopes).mockImplementation(
    createServerScopeListing(allSpaces, 50),
  );
  vi.mocked(desktopApi.selectScope).mockResolvedValue(switchedState);
  vi.mocked(desktopApi.listMemories).mockImplementation(async (generation) =>
    generation === 2
      ? memoriesForScope("Team B Release Assistant checklist")
      : memoriesForScope("Default space initial memory"),
  );

  const user = userEvent.setup();
  render(<App />);

  // Open Memories so displayed content changes are directly observable.
  await user.click(await screen.findByRole("button", { name: "Memories" }));
  expect(await screen.findByText("Default space initial memory")).toBeTruthy();

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Default Space",
  });
  await user.click(trigger);

  // Page 1 returns 50 spaces; the page-2 duplicate is not yet present.
  expect(
    await screen.findByRole("menuitemradio", { name: /scope-rel-team-a-001/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /scope-rel-team-b-055/ }),
  ).toBeNull();

  // Search by a contiguous part of the title ("Assistant").
  const searchInput = screen.getByRole("textbox", {
    name: "Search memory spaces by name",
  });
  await user.type(searchInput, "Assistant");

  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Assistant", null),
  );

  // Both identically named spaces appear with distinct IDs; active nonmatching space is separate.
  const matchItems = await screen.findAllByRole("menuitemradio", {
    name: /Release Assistant/,
  });
  expect(matchItems).toHaveLength(2);
  expect(matchItems[0].textContent).toContain("scope-rel-team-a-001");
  expect(matchItems[1].textContent).toContain("scope-rel-team-b-055");

  // Nonmatching active space is NOT in the match radio group; it is in its own group.
  expect(
    screen.queryByRole("menuitemradio", { name: /Default Space/ }),
  ).toBeNull();
  const currentGroup = screen.getByRole("group", { name: "Current space" });
  expect(currentGroup.textContent).toContain("Default Space");
  expect(currentGroup.textContent).toContain("scope-default-000");

  // Clearing the query restores the normal list immediately.
  await user.click(screen.getByRole("button", { name: "Clear space search" }));
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "", null),
  );
  expect(
    await screen.findByRole("menuitemradio", { name: /scope-project-002/ }),
  ).toBeTruthy();
  expect(screen.queryByRole("group", { name: "Current space" })).toBeNull();

  // Search again and select the page-2 duplicate by its specific ID.
  await user.type(searchInput, "Release Assistant");
  const targetOption = await screen.findByRole("menuitemradio", {
    name: /scope-rel-team-b-055/,
  });
  await user.click(targetOption);

  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    1,
    "scope-rel-team-b-055",
  );
  // Title, displayed content, and selection indicator update to the target space.
  const updatedTrigger = await screen.findByRole("button", {
    name: "Current memory space: Release Assistant",
  });
  expect(updatedTrigger).toBeTruthy();
  expect(
    await screen.findByText("Team B Release Assistant checklist"),
  ).toBeTruthy();

  // Reopen switcher and confirm selection indicator points to scope-rel-team-b-055.
  await user.click(updatedTrigger);
  const checkedItem = await screen.findByRole("menuitemradio", {
    name: /scope-rel-team-b-055/,
  });
  expect(checkedItem.getAttribute("aria-checked")).toBe("true");
  const otherDuplicate = screen.getByRole("menuitemradio", {
    name: /scope-rel-team-a-001/,
  });
  expect(otherDuplicate.getAttribute("aria-checked")).toBe("false");
});

test("deduplicates paginated search results, resets cursor on edit/clear, and ignores late responses from older queries and previous connections", async () => {
  const activeSpace = makeScope("scope-default-000", "Default Space");
  const stateConn1 = makeConnectedState({
    connectionId: "conn-1",
    generation: 1,
    scope: activeSpace,
  });
  const stateConn2 = makeConnectedState({
    connectionId: "conn-2",
    profileName: "Second Service",
    generation: 2,
    scope: makeScope("scope-conn2-000", "Second Default"),
  });

  type Deferred<T> = {
    promise: Promise<T>;
    resolve: (value: T) => void;
    reject: (reason: unknown) => void;
  };
  function defer<T>(): Deferred<T> {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  const olderQueryDeferred = defer<ScopePage>();
  const newerQueryDeferred = defer<ScopePage>();
  const oldConnectionDeferred = defer<ScopePage>();

  vi.mocked(desktopApi.scopes)
    // 1. Initial page load on conn-1
    .mockResolvedValueOnce({
      items: [activeSpace],
      next_cursor: null,
    })
    // 2. Search "Rel" page 1
    .mockResolvedValueOnce({
      items: [
        makeScope("scope-rel-1", "Release One"),
        makeScope("scope-rel-shared", "Release Shared"),
      ],
      next_cursor: "rel-page-2",
    })
    // 3. Load more for "Rel" (re-returns scope-rel-shared to verify deduplication)
    .mockResolvedValueOnce({
      items: [
        makeScope("scope-rel-shared", "Release Shared"),
        makeScope("scope-rel-2", "Release Two"),
      ],
      next_cursor: null,
    })
    // 4. Edit query to "Alpha" -> stays pending (will resolve late)
    .mockReturnValueOnce(olderQueryDeferred.promise)
    // 5. Edit query to "Beta" -> resolves first
    .mockReturnValueOnce(newerQueryDeferred.promise)
    // 6. Edit query to "Gamma" on conn-1 -> stays pending when connection switches
    .mockReturnValueOnce(oldConnectionDeferred.promise)
    // 7. Initial load on conn-2
    .mockResolvedValueOnce({
      items: [
        makeScope("scope-conn2-000", "Second Default"),
        makeScope("scope-conn2-001", "Second Service Space"),
      ],
      next_cursor: null,
    });

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={stateConn1}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Default Space" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });

  // Paginated search for "Rel" with overlapping entry deduplication.
  await user.type(input, "Rel");
  expect(
    await screen.findByRole("menuitemradio", { name: /scope-rel-1/ }),
  ).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(
    await screen.findByRole("menuitemradio", { name: /scope-rel-2/ }),
  ).toBeTruthy();
  expect(
    screen.getAllByRole("menuitemradio", { name: /scope-rel-shared/ }),
  ).toHaveLength(1);
  expect(desktopApi.scopes).toHaveBeenNthCalledWith(3, 1, "Rel", "rel-page-2");

  // Editing the query resets the cursor to null.
  await user.clear(input);
  await user.type(input, "Alpha");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Alpha", null),
  );

  // Rapidly change query to "Beta" while "Alpha" is still in flight.
  await user.clear(input);
  await user.type(input, "Beta");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Beta", null),
  );

  // Newer query resolves first.
  await act(async () => {
    newerQueryDeferred.resolve({
      items: [makeScope("scope-beta-1", "Beta Space")],
      next_cursor: null,
    });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();

  // Older query resolves late -> must NOT overwrite "Beta Space".
  await act(async () => {
    olderQueryDeferred.resolve({
      items: [makeScope("scope-alpha-stale", "Stale Alpha Space")],
      next_cursor: null,
    });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();
  expect(screen.queryByText(/Stale Alpha Space/)).toBeNull();

  // Start a request on conn-1, then switch to conn-2 before it completes.
  await user.clear(input);
  await user.type(input, "Gamma");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Gamma", null),
  );

  rerender(
    <TopBar
      state={stateConn2}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  // conn-2 loads its own spaces.
  expect(
    await screen.findByRole("menuitemradio", { name: /Second Service Space/ }),
  ).toBeTruthy();

  // Late response from previous server connection arrives -> must be ignored.
  await act(async () => {
    oldConnectionDeferred.resolve({
      items: [makeScope("scope-old-conn-leak", "Leaked Old Connection Space")],
      next_cursor: null,
    });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Second Service Space/ }),
  ).toBeTruthy();
  expect(screen.queryByText(/Leaked Old Connection Space/)).toBeNull();
});

test("handles empty results, failed requests with retry, and missing list permission separately while keeping the active space usable", async () => {
  const activeSpace = makeScope("scope-active-1", "Working Space");
  const initialState = makeConnectedState({
    generation: 1,
    scope: activeSpace,
  });

  vi.mocked(desktopApi.state).mockResolvedValue(initialState);
  vi.mocked(desktopApi.listMemories).mockResolvedValue(
    memoriesForScope("Working Space active memory"),
  );
  vi.mocked(desktopApi.scopes)
    // 1. Normal initial list
    .mockResolvedValueOnce({ items: [activeSpace], next_cursor: null })
    // 2. Empty search result
    .mockResolvedValueOnce({ items: [], next_cursor: null })
    // 3. Failed search request
    .mockRejectedValueOnce({ code: "network" })
    // 4. Retry succeeds
    .mockResolvedValueOnce({
      items: [makeScope("scope-recovered", "Recovered Target")],
      next_cursor: null,
    });

  const user = userEvent.setup();
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Memories" }));
  expect(await screen.findByText("Working Space active memory")).toBeTruthy();

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Working Space" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });

  // 1) Empty results: active nonmatching space never counts as a match.
  await user.type(input, "Nonexistent");
  expect(await screen.findByText("No matching memory spaces")).toBeTruthy();
  expect(screen.queryAllByRole("menuitemradio")).toHaveLength(0);
  expect(
    within(screen.getByRole("group", { name: "Current space" })).getByText(
      "Working Space",
    ),
  ).toBeTruthy();
  expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();

  // 2) Failed request: shows error + Retry, NOT empty-results text, active space stays usable.
  await user.clear(input);
  await user.type(input, "Recovered");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  expect(screen.queryByText("No matching memory spaces")).toBeNull();
  expect(screen.getByText("Working Space active memory")).toBeTruthy();

  const retryItem = screen.getByRole("menuitem", { name: "Retry" });
  await user.click(retryItem);
  expect(
    await screen.findByRole("menuitemradio", { name: /Recovered Target/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
});

test("without list permission sends zero list requests, shows distinct notice, and preserves exact-ID switching in EN and ZH", async () => {
  const activeSpace = makeScope("scope-active-1", "Current Space");
  const exactTarget = makeScope("scope-exact-999", "Secret Exact Space");
  const noListState = makeConnectedState({
    generation: 1,
    scope: activeSpace,
    supportedOperations: ["get_scope"],
  });
  const afterExactSelect = makeConnectedState({
    generation: 2,
    scope: exactTarget,
    supportedOperations: ["get_scope"],
  });

  vi.mocked(desktopApi.selectScope).mockResolvedValue(afterExactSelect);

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={noListState}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={async (gen, id) => {
        await desktopApi.selectScope(gen, id);
      }}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Current Space" }),
  );
  expect(desktopApi.scopes).not.toHaveBeenCalled();
  expect(
    screen.queryByRole("textbox", { name: "Search memory spaces by name" }),
  ).toBeNull();
  expect(
    screen.getByText("Space listing is unavailable without list permission."),
  ).toBeTruthy();
  expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();
  expect(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  ).toBeTruthy();

  // Verify Chinese copy parity.
  rerender(
    <TopBar
      state={noListState}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={async (gen, id) => {
        await desktopApi.selectScope(gen, id);
      }}
    />,
  );
  expect(screen.getByText("当前连接无权列出记忆空间。")).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "按 ID 选择空间" }));
  const dialog = screen.getByRole("dialog", { name: "按 ID 选择空间" });
  await user.type(within(dialog).getByLabelText("空间 ID"), "scope-exact-999");
  await user.click(within(dialog).getByRole("button", { name: "选择空间" }));

  expect(desktopApi.selectScope).toHaveBeenCalledWith(1, "scope-exact-999");
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

test("ignores whitespace-only input without issuing invalid server queries and renders full long titles and IDs", async () => {
  const longTitle =
    "Enterprise Platform Release Assistant Coordination Workspace For Quarterly Milestones";
  const longIdA =
    "scope_enterprise_platform_release_assistant_region_ap_southeast_team_alpha_0001";
  const longIdB =
    "scope_enterprise_platform_release_assistant_region_ap_southeast_team_beta_0002";
  const state = makeConnectedState({
    generation: 1,
    scope: makeScope("scope-default", "Default"),
  });

  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({
      items: [makeScope("scope-default", "Default")],
      next_cursor: null,
    })
    .mockResolvedValueOnce({
      items: [makeScope(longIdA, longTitle), makeScope(longIdB, longTitle)],
      next_cursor: null,
    });

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn().mockResolvedValue(undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "当前记忆空间: Default" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "按名称搜索记忆空间",
  });
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);

  // Whitespace-only input must not trigger a query_field=title call.
  await user.type(input, "   ");
  await new Promise((resolve) => setTimeout(resolve, 220));
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);

  // Real query returns both long-titled, long-ID spaces with full IDs visible.
  await user.clear(input);
  await user.type(input, "Release Assistant");
  const options = await screen.findAllByRole("menuitemradio", {
    name: /Enterprise Platform Release Assistant/,
  });
  expect(options).toHaveLength(2);
  expect(options[0].textContent).toContain(longIdA);
  expect(options[1].textContent).toContain(longIdB);
  expect(options[0].querySelector("[title]")?.getAttribute("title")).toBe(
    longTitle,
  );
});

test("ignores late rejections from older queries and handles runtime forbidden without offering retry", async () => {
  const activeSpace = makeScope("scope-active", "Active Space");
  const state = makeConnectedState({
    generation: 1,
    scope: activeSpace,
  });

  let rejectOlder!: (reason: unknown) => void;
  const olderPending = new Promise<ScopePage>((_resolve, reject) => {
    rejectOlder = reject;
  });

  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [activeSpace], next_cursor: null })
    .mockReturnValueOnce(olderPending)
    .mockResolvedValueOnce({
      items: [makeScope("scope-final", "Final Match")],
      next_cursor: null,
    });

  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  const user = userEvent.setup();
  const { unmount } = render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });

  await user.type(input, "Old");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Old", null),
  );
  await user.clear(input);
  await user.type(input, "Final");
  expect(
    await screen.findByRole("menuitemradio", { name: /Final Match/ }),
  ).toBeTruthy();

  // Late failure from the superseded query must not show an error or clear current results.
  await act(async () => {
    rejectOlder({ code: "network" });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Final Match/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  expect(onSelectScope).not.toHaveBeenCalled();

  unmount();

  // Runtime forbidden on list_scopes disables search, omits Retry, and keeps exact-ID access.
  vi.mocked(desktopApi.scopes).mockReset();
  vi.mocked(desktopApi.scopes).mockRejectedValueOnce({ code: "forbidden" });
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: "Current memory space: Active Space" }),
  );
  expect(
    await screen.findByRole("menuitem", {
      name: "This identity cannot perform this operation.",
    }),
  ).toBeTruthy();
  const forbiddenInput = screen.getByRole<HTMLInputElement>("textbox", {
    name: "Search memory spaces by name",
  });
  expect(forbiddenInput.disabled).toBe(true);
  expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();
  expect(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  ).toBeTruthy();
});

test("keeps loaded items on transient load-more failure and offers Retry when clearing back to empty query fails", async () => {
  const activeSpace = makeScope("scope-default", "Default Space");
  const firstMatch = makeScope("scope-rel-1", "Release One");
  const secondMatch = makeScope("scope-rel-2", "Release Two");
  const state = makeConnectedState({
    generation: 1,
    scope: activeSpace,
  });

  vi.mocked(desktopApi.scopes)
    // 1. Initial normal list succeeds (no next_cursor)
    .mockResolvedValueOnce({ items: [activeSpace], next_cursor: null })
    // 2. Search "Release" page 1 succeeds with next_cursor
    .mockResolvedValueOnce({ items: [firstMatch], next_cursor: "rel-page-2" })
    // 3. Load more for "Release" fails transiently
    .mockRejectedValueOnce({ code: "network" })
    // 4. Retry load more succeeds
    .mockResolvedValueOnce({ items: [secondMatch], next_cursor: null })
    // 5. Search "Broken" fails
    .mockRejectedValueOnce({ code: "network" })
    // 6. Clicking Clear ("") also fails transiently -> Retry must still appear!
    .mockRejectedValueOnce({ code: "network" })
    // 7. Clicking Retry for "" succeeds
    .mockResolvedValueOnce({
      items: [activeSpace, firstMatch],
      next_cursor: null,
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

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Default Space" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });

  // Search "Release", load more fails transiently while preserving page 1 results.
  await user.type(input, "Release");
  expect(
    await screen.findByRole("menuitemradio", { name: /Release One/ }),
  ).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  expect(
    screen.getByRole("menuitemradio", { name: /Release One/ }),
  ).toBeTruthy();

  // Retry via "Load more spaces" loads page 2 without closing or losing page 1.
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Two/ }),
  ).toBeTruthy();
  expect(
    screen.getByRole("menuitemradio", { name: /Release One/ }),
  ).toBeTruthy();

  // Search "Broken" fails, then clicking Clear ("") also fails -> Retry must be offered.
  await user.clear(input);
  await user.type(input, "Broken");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Clear space search" }));
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  const retry = screen.getByRole("menuitem", { name: "Retry" });
  await user.click(retry);
  expect(
    await screen.findByRole("menuitemradio", { name: /Release One/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
});

test("preserves in-flight pagination on whitespace input, avoids redundant fetch on type-then-backspace within debounce, and only cancels genuinely in-flight requests", async () => {
  const activeSpace = makeScope("scope-default", "Default Space");
  const pageTwoSpace = makeScope("scope-page-2", "Page Two Space");
  const state = makeConnectedState({
    generation: 1,
    scope: activeSpace,
  });

  let resolvePageTwo!: (page: ScopePage) => void;
  const pageTwoPromise = new Promise<ScopePage>((resolve) => {
    resolvePageTwo = resolve;
  });

  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [activeSpace], next_cursor: "page-2" })
    .mockReturnValueOnce(pageTwoPromise);

  const onSelectScope = vi.fn().mockResolvedValue(undefined);
  const user = userEvent.setup();
  const { unmount } = render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Default Space" }),
  );
  const input = await screen.findByRole("textbox", {
    name: "Search memory spaces by name",
  });
  // Settled initial fetch did not cancel anything.
  expect(desktopApi.cancelScopes).not.toHaveBeenCalled();

  // Start page-2 pagination, then type whitespace while it is in flight.
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "", "page-2");
  await user.type(input, "   ");
  expect(desktopApi.cancelScopes).not.toHaveBeenCalled();
  expect(desktopApi.scopes).toHaveBeenCalledTimes(2);

  // Page 2 still resolves cleanly and appends.
  await act(async () => {
    resolvePageTwo({ items: [pageTwoSpace], next_cursor: null });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Page Two Space/ }),
  ).toBeTruthy();

  // Type a character and immediately backspace within the 150ms debounce window:
  // no extra fetch, no cancellation, and existing page remains intact.
  await user.clear(input);
  await user.type(input, "x{Backspace}");
  await new Promise((resolve) => setTimeout(resolve, 220));
  expect(desktopApi.scopes).toHaveBeenCalledTimes(2);
  expect(desktopApi.cancelScopes).not.toHaveBeenCalled();
  expect(
    screen.getByRole("menuitemradio", { name: /Page Two Space/ }),
  ).toBeTruthy();

  // Unmounting after all requests have settled must NOT call cancelScopes.
  unmount();
  expect(desktopApi.cancelScopes).not.toHaveBeenCalled();

  // Unmounting while a request IS genuinely in flight calls cancelScopes once.
  vi.mocked(desktopApi.scopes).mockReturnValueOnce(new Promise(() => {}));
  const second = render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: "Current memory space: Default Space" }),
  );
  await waitFor(() => expect(desktopApi.scopes).toHaveBeenCalledTimes(3));
  second.unmount();
  expect(desktopApi.cancelScopes).toHaveBeenCalledTimes(1);
  expect(desktopApi.cancelScopes).toHaveBeenCalledWith(1);
});
