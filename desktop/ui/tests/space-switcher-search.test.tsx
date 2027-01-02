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
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { connectedState, homeStatistics } from "./desktop-state";

vi.unmock("radix-ui");
vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    state: vi.fn(),
    selectScope: vi.fn(),
    scopes: vi.fn(),
    cancelScopes: vi.fn(async () => undefined),
    stats: vi.fn(),
    cancelStats: vi.fn(async () => undefined),
  },
}));

beforeEach(() => {
  globalThis.localStorage.setItem("desktop-language", "en");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  globalThis.localStorage?.clear();
  vi.resetAllMocks();
});

function renderApp() {
  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );
}

function makeScope(scopeId: string, title: string): ScopeDescriptor {
  return {
    scope_id: scopeId,
    title,
    summary: `Summary for ${scopeId}`,
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
}

function makeState(
  scope = makeScope("scope-initial", "Initial Space"),
  generation = 1,
  connectionId?: string,
) {
  return connectedState(
    ["list_scopes", "get_scope", "get_stats"],
    scope,
    generation,
    connectionId,
  );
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

test("finds a space beyond the first 50 via server-side title search and restores the normal list on clear", async () => {
  const allSpaces = Array.from({ length: 60 }, (_, index) =>
    makeScope(
      `space-${String(index + 1).padStart(2, "0")}`,
      index === 57
        ? "Quarterly Architecture Notes"
        : `Workspace ${String(index + 1).padStart(2, "0")}`,
    ),
  );
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (!query) {
      return { items: allSpaces.slice(0, 50), next_cursor: "page-2" };
    }
    const matches = allSpaces.filter((space) =>
      space.title.toLowerCase().includes(query.toLowerCase()),
    );
    return { items: matches, next_cursor: null };
  });

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(allSpaces[0])}
      language="en"
      onManageConnections={vi.fn()}
    />,
  );

  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Workspace 01",
    }),
  );

  expect(await screen.findByText("Workspace 50")).toBeTruthy();
  expect(screen.queryByText("Quarterly Architecture Notes")).toBeNull();
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "", null);

  const searchInput = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  fireEvent.change(searchInput, { target: { value: "   " } });
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);

  fireEvent.change(searchInput, { target: { value: "Architecture" } });
  const found = await screen.findByRole("menuitemradio", {
    name: /Quarterly Architecture Notes.*space-58/,
  });
  expect(found).toBeTruthy();
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Architecture", null);

  await user.clear(searchInput);
  expect(await screen.findByText("Workspace 50")).toBeTruthy();
  expect(screen.queryByText("Quarterly Architecture Notes")).toBeNull();
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "", null);
});

test("distinguishes identical titles by ID, keeps a nonmatching active space separate, and updates content on selection", async () => {
  const initialSpace = makeScope("scope-default", "Default Workspace");
  const teamAlpha = makeScope("scope-team-alpha", "Team Memory");
  const teamBeta = makeScope("scope-team-beta", "Team Memory");
  const initialState = makeState(initialSpace);
  const selectedState = makeState(teamBeta, 2);

  vi.mocked(desktopApi.state).mockResolvedValue(initialState);
  vi.mocked(desktopApi.stats).mockImplementation(async (generation) =>
    generation === 1
      ? homeStatistics(initialSpace.scope_id, 12)
      : homeStatistics(teamBeta.scope_id, 49),
  );
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (!query) {
      return { items: [initialSpace, teamAlpha], next_cursor: "more" };
    }
    if (query === "Team Memory") {
      return { items: [teamAlpha, teamBeta], next_cursor: null };
    }
    return { items: [], next_cursor: null };
  });
  vi.mocked(desktopApi.selectScope).mockResolvedValue(selectedState);

  const user = userEvent.setup();
  renderApp();
  expect(await screen.findByText("12")).toBeTruthy();

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Default Workspace",
    }),
  );
  const searchInput = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });

  await user.type(searchInput, "NoSuchSpace");
  const emptyMatchesGroup = await screen.findByRole("group", {
    name: "Matching spaces",
  });
  expect(
    await within(emptyMatchesGroup).findByText("No matching spaces"),
  ).toBeTruthy();
  expect(
    within(emptyMatchesGroup).queryAllByRole("menuitemradio"),
  ).toHaveLength(0);
  const currentGroup = screen.getByRole("group", { name: "Current space" });
  expect(
    within(currentGroup).getByRole("menuitemradio", {
      name: /Default Workspace.*scope-default/,
    }),
  ).toBeTruthy();

  await user.clear(searchInput);
  await user.type(searchInput, "Team Memory");
  const matchesGroup = screen.getByRole("group", { name: "Matching spaces" });
  const betaOption = await within(matchesGroup).findByRole("menuitemradio", {
    name: /Team Memory.*scope-team-beta/,
  });
  expect(
    within(matchesGroup).getByRole("menuitemradio", {
      name: /Team Memory.*scope-team-alpha/,
    }),
  ).toBeTruthy();
  expect(
    within(matchesGroup).queryByRole("menuitemradio", {
      name: /Default Workspace/,
    }),
  ).toBeNull();

  await user.click(betaOption);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(1, "scope-team-beta");
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Team Memory",
    }),
  ).toBeTruthy();
  expect(await screen.findByText("49")).toBeTruthy();

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Team Memory" }),
  );
  const reopenSearch = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(reopenSearch, "Team Memory");
  const reopenedMatches = screen.getByRole("group", {
    name: "Matching spaces",
  });
  const checkedBeta = await within(reopenedMatches).findByRole(
    "menuitemradio",
    { name: /Team Memory.*scope-team-beta/ },
  );
  const uncheckedAlpha = within(reopenedMatches).getByRole("menuitemradio", {
    name: /Team Memory.*scope-team-alpha/,
  });
  expect(checkedBeta.getAttribute("aria-checked")).toBe("true");
  expect(uncheckedAlpha.getAttribute("aria-checked")).toBe("false");
  expect(screen.queryByRole("group", { name: "Current space" })).toBeNull();
});

test("paginates search results without duplicates and resets cursor on query edit or clear", async () => {
  const initial = makeScope("scope-init", "Initial Space");
  const rel1 = makeScope("rel-1", "Release Alpha");
  const rel2 = makeScope("rel-2", "Release Beta");
  const rel3 = makeScope("rel-3", "Release Gamma");
  const rel2026 = makeScope("rel-2026", "Release 2026");

  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, query, cursor) => {
      if (query === "" && cursor === null) {
        return { items: [initial], next_cursor: null };
      }
      if (query === "Release" && cursor === null) {
        return { items: [rel1, rel2], next_cursor: "rel-cursor-2" };
      }
      if (query === "Release" && cursor === "rel-cursor-2") {
        return { items: [rel2, rel3], next_cursor: null };
      }
      if (query === "Release 2026" && cursor === null) {
        return { items: [rel2026], next_cursor: null };
      }
      return { items: [], next_cursor: null };
    },
  );

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(initial)}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Initial Space" }),
  );
  const input = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(input, "Release");

  expect(
    await screen.findByRole("menuitemradio", { name: /Release Beta/ }),
  ).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Gamma/ }),
  ).toBeTruthy();
  expect(
    screen.getAllByRole("menuitemradio", { name: /Release Beta/ }),
  ).toHaveLength(1);
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "Release", "rel-cursor-2");

  await user.type(input, " 2026");
  expect(
    await screen.findByRole("menuitemradio", { name: /Release 2026/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Release Gamma/ }),
  ).toBeNull();
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Release 2026", null);

  await user.clear(input);
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "", null),
  );
  expect(
    screen.queryByRole("menuitemradio", { name: /Release 2026/ }),
  ).toBeNull();
});

test("ignores late responses from an older query and a previous server connection", async () => {
  const serverAState = makeState(
    makeScope("a-init", "Server A Init"),
    1,
    "server-a",
  );
  const serverBState = makeState(
    makeScope("b-init", "Server B Init"),
    2,
    "server-b",
  );

  const slowAlpha = deferred<ScopePage>();
  const slowFailGamma = deferred<ScopePage>();
  const fastBeta = deferred<ScopePage>();
  const slowServerA = deferred<ScopePage>();
  const deniedServerA = deferred<ScopePage>();

  vi.mocked(desktopApi.scopes).mockImplementation((gen, query) => {
    if (gen === 1 && query === "") {
      return Promise.resolve({
        items: [serverAState.active!.scope!],
        next_cursor: null,
      });
    }
    if (gen === 1 && query === "alpha") return slowAlpha.promise;
    if (gen === 1 && query === "beta") return fastBeta.promise;
    if (gen === 1 && query === "gamma") return slowFailGamma.promise;
    if (gen === 1 && query === "delta") {
      return Promise.resolve({
        items: [makeScope("delta-1", "Delta Space")],
        next_cursor: null,
      });
    }
    if (gen === 1 && query === "old-server") return slowServerA.promise;
    if (gen === 1 && query === "denied") return deniedServerA.promise;
    if (gen === 2 && query === "") {
      return Promise.resolve({
        items: [makeScope("b-space", "Server B Space")],
        next_cursor: null,
      });
    }
    return Promise.resolve({ items: [], next_cursor: null });
  });

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={serverAState}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Server A Init" }),
  );
  const input = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });

  await user.type(input, "alpha{Enter}");
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "alpha", null);

  await user.clear(input);
  await user.type(input, "beta{Enter}");
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "beta", null);
  expect(desktopApi.cancelScopes).toHaveBeenCalledWith(1);

  await act(async () => {
    fastBeta.resolve({
      items: [makeScope("beta-1", "Beta Space")],
      next_cursor: null,
    });
  });
  expect(
    await screen.findByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();

  await act(async () => {
    slowAlpha.resolve({
      items: [makeScope("alpha-1", "Alpha Space")],
      next_cursor: null,
    });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Beta Space/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Alpha Space/ }),
  ).toBeNull();

  await user.clear(input);
  await user.type(input, "gamma{Enter}");
  await user.clear(input);
  await user.type(input, "delta{Enter}");
  expect(
    await screen.findByRole("menuitemradio", { name: /Delta Space/ }),
  ).toBeTruthy();
  await act(async () => {
    slowFailGamma.reject({ code: "network" });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Delta Space/ }),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();

  await user.clear(input);
  await user.type(input, "denied{Enter}");
  await user.clear(input);
  await user.type(input, "old-server{Enter}");
  expect(desktopApi.scopes).toHaveBeenCalledWith(1, "old-server", null);

  rerender(
    <TopBar
      state={serverBState}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );
  expect(
    await screen.findByRole("menuitemradio", { name: /Server B Space/ }),
  ).toBeTruthy();

  await act(async () => {
    deniedServerA.reject({ code: "forbidden" });
    slowServerA.resolve({
      items: [makeScope("a-late", "Stale Server A Space")],
      next_cursor: null,
    });
  });
  expect(
    screen.getByRole("menuitemradio", { name: /Server B Space/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Stale Server A Space/ }),
  ).toBeNull();
});

test("a superseded search failure refreshes the connection without replacing current results", async () => {
  const initial = makeScope("scope-init", "Initial Space");
  const state = makeState(initial);
  const slowSearch = deferred<ScopePage>();
  vi.mocked(desktopApi.state).mockResolvedValue(state);
  vi.mocked(desktopApi.scopes).mockImplementation((_gen, query) =>
    query === "abc"
      ? slowSearch.promise
      : Promise.resolve({ items: [initial], next_cursor: null }),
  );
  const onState = vi.fn();

  const user = userEvent.setup();
  render(
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
      onState={onState}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: "Current memory space: Initial Space" }),
  );
  const input = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(input, "abc{Enter}");
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "abc", null);

  await user.clear(input);
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "", null),
  );
  expect(
    await screen.findByRole("menuitemradio", { name: /Initial Space/ }),
  ).toBeTruthy();

  await act(async () => {
    slowSearch.reject({ code: "network" });
  });
  await waitFor(() => expect(onState).toHaveBeenCalledWith(state));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(
    screen.getByRole("menuitemradio", { name: /Initial Space/ }),
  ).toBeTruthy();
  expect(
    screen.getByRole("textbox", { name: "Search spaces by title" }),
  ).toBeTruthy();
});

test.each(["", "Release"])(
  "Load more focuses the first new result for query %j",
  async (query) => {
    const firstPage = Array.from({ length: 50 }, (_, index) =>
      makeScope(`release-${index + 1}`, `Release ${index + 1}`),
    );
    const active = makeScope("current", "Current space");
    const next = makeScope("release-51", "Release 51");
    vi.mocked(desktopApi.scopes).mockImplementation(
      async (_generation, term, cursor) => {
        if (!term && query) return { items: [active], next_cursor: null };
        if (!cursor) return { items: firstPage, next_cursor: "more" };
        return {
          items: query ? [firstPage[49], next] : [next, active],
          next_cursor: null,
        };
      },
    );
    const onSelectScope = vi.fn(async () => undefined);
    const user = userEvent.setup();
    render(
      <TopBar
        state={makeState(active)}
        language="en"
        onManageConnections={vi.fn()}
        onSelectScope={onSelectScope}
      />,
    );
    screen.getByRole("button", { name: /Current memory space/ }).focus();
    await user.keyboard("{Enter}");
    if (query) await user.keyboard(query + "{Enter}");
    const loadMore = await screen.findByRole("menuitem", {
      name: "Load more spaces",
    });
    await user.keyboard("{ArrowDown}{End}{ArrowUp}");
    if (query) await user.keyboard("{ArrowUp}");
    expect(document.activeElement).toBe(loadMore);
    await user.keyboard("{Enter}");
    const nextOption = await screen.findByRole("menuitemradio", {
      name: "Release 51 release-51",
    });
    expect(document.activeElement).toBe(nextOption);
    await user.keyboard("{Enter}");
    expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, "release-51");
  },
);

test("supports keyboard navigation, Esc cancellation, and distinguishable long titles and IDs", async () => {
  const initial = makeScope("scope-init", "Initial Space");
  const longTitle =
    "Enterprise Platform Architecture and Long-Term Migration Knowledge Workspace";
  const longIdProd =
    "org-oceanbase-platform-workspace-architecture-production-001";
  const longIdStaging =
    "org-oceanbase-platform-workspace-architecture-staging-002";
  const prodSpace = makeScope(longIdProd, longTitle);
  const stagingSpace = makeScope(longIdStaging, longTitle);

  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (!query) return { items: [initial], next_cursor: null };
    return { items: [prodSpace, stagingSpace], next_cursor: null };
  });
  const onSelectScope = vi.fn(async () => undefined);

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(initial)}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Initial Space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");

  const searchInput = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  expect(document.activeElement).toBe(searchInput);

  await user.type(searchInput, "Migration");
  const firstMatch = await screen.findByRole("menuitemradio", {
    name: new RegExp(`${longTitle}.*${longIdProd}`),
  });
  const secondMatch = screen.getByRole("menuitemradio", {
    name: new RegExp(`${longTitle}.*${longIdStaging}`),
  });
  expect(firstMatch.textContent).toContain(longIdProd);
  expect(secondMatch.textContent).toContain(longIdStaging);

  fireEvent.keyDown(searchInput, { key: "ArrowDown", isComposing: true });
  expect(document.activeElement).toBe(searchInput);

  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(firstMatch);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(secondMatch);
  await user.keyboard("{ArrowUp}");
  expect(document.activeElement).toBe(firstMatch);

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("menu")).toBeNull();
  expect(document.activeElement).toBe(trigger);
  expect(onSelectScope).not.toHaveBeenCalled();

  await user.keyboard("{Enter}");
  const reopenedInput = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(reopenedInput, "Migration{Enter}");
  const matchOne = await screen.findByRole("menuitemradio", {
    name: new RegExp(longIdProd),
  });
  const matchTwo = screen.getByRole("menuitemradio", {
    name: new RegExp(longIdStaging),
  });
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(matchOne);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(matchTwo);
  await user.keyboard("{Enter}");

  expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, longIdStaging);
  expect(screen.queryByRole("menu")).toBeNull();
});

test("separates empty results from a failed request that can be retried", async () => {
  const original = makeScope("scope-orig", "Original Space");
  const flaky = makeScope("scope-flaky", "Flaky Space");

  const state = makeState(original);
  vi.mocked(desktopApi.state).mockResolvedValue(state);
  vi.mocked(desktopApi.stats).mockResolvedValue(
    homeStatistics(original.scope_id, 21),
  );
  let flakyAttempts = 0;
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "") return { items: [original], next_cursor: null };
    if (query === "Nothing") return { items: [], next_cursor: null };
    if (query === "Flaky") {
      flakyAttempts += 1;
      if (flakyAttempts === 1) throw { code: "network" };
      return { items: [flaky], next_cursor: null };
    }
    return { items: [], next_cursor: null };
  });

  const user = userEvent.setup();
  renderApp();
  expect(await screen.findByText("21")).toBeTruthy();

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Original Space",
    }),
  );
  const input = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });

  await user.type(input, "Nothing{Enter}");
  expect(await screen.findByText("No matching spaces")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();

  await user.clear(input);
  await user.type(input, "Flaky{Enter}");
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Unable to reach the Server.",
  );
  expect(screen.queryByText("No matching spaces")).toBeNull();
  const retry = screen.getByRole("menuitem", { name: "Retry" });

  await user.click(retry);
  expect(
    await screen.findByRole("menuitemradio", {
      name: /Flaky Space.*scope-flaky/,
    }),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();

  await user.keyboard("{Escape}");
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Original Space",
    }),
  ).toBeTruthy();
  expect(screen.getByText("21")).toBeTruthy();
});

test.each(["unsupported", "denied"])(
  "without list permission (%s), exact-ID switching sends no list request",
  async (listing) => {
    const original = makeScope("scope-orig", "Original Space");
    const exactTarget = makeScope("exact-space-99", "Exact Target");
    const noListState = connectedState(
      listing === "denied" ? [] : ["get_scope", "get_stats"],
      original,
      1,
    );
    if (listing === "denied") {
      const attemptable = {
        status: "attemptable",
        reason: "discovery_denied",
      } as const;
      noListState.active!.report.discovery = {
        status: "denied",
        reason: "discovery_denied",
        server: null,
        error: { code: "forbidden", dispatched: true, requestId: null },
        operations: {
          get_scope: attemptable,
          list_scopes: attemptable,
          get_stats: attemptable,
        },
      };
    }
    const afterExactState = {
      ...noListState,
      generation: 2,
      active: { ...noListState.active!, scope: exactTarget, generation: 2 },
    };
    vi.mocked(desktopApi.state).mockResolvedValue(noListState);
    vi.mocked(desktopApi.stats).mockImplementation(async (gen) =>
      gen === 1
        ? homeStatistics(original.scope_id, 21)
        : homeStatistics(exactTarget.scope_id, 88),
    );
    vi.mocked(desktopApi.selectScope).mockResolvedValue(afterExactState);

    const user = userEvent.setup();
    renderApp();
    await user.click(
      await screen.findByRole("button", {
        name: "Current memory space: Original Space",
      }),
    );
    expect(desktopApi.scopes).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("textbox", { name: "Search spaces by title" }),
    ).toBeNull();
    expect(
      screen.getByText("Space listing is unavailable on this connection."),
    ).toBeTruthy();
    expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();

    await user.click(
      screen.getByRole("menuitem", { name: "Select space by ID" }),
    );
    const dialog = screen.getByRole("dialog", { name: "Select space by ID" });
    await user.type(
      within(dialog).getByRole("textbox", { name: "Space ID" }),
      "exact-space-99{Enter}",
    );
    expect(desktopApi.selectScope).toHaveBeenCalledWith(1, "exact-space-99");
    expect(
      await screen.findByRole("button", {
        name: "Current memory space: Exact Target",
      }),
    ).toBeTruthy();
    expect(await screen.findByText("88")).toBeTruthy();
    expect(desktopApi.scopes).not.toHaveBeenCalled();
  },
);

test("a late denial cancels a pending search and survives reopening the menu", async () => {
  const initial = deferred<ScopePage>();
  vi.mocked(desktopApi.scopes).mockReturnValue(initial.promise);
  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn()}
    />,
  );
  const trigger = screen.getByRole("button", { name: /Current memory space/ });
  await user.click(trigger);
  vi.useFakeTimers();
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "Release" },
  });
  await act(async () => {
    initial.reject({ code: "forbidden" });
    await vi.runOnlyPendingTimersAsync();
  });
  vi.useRealTimers();
  expect(screen.getByRole("alert").textContent).toMatch(/cannot perform/);
  expect(screen.queryByRole("textbox")).toBeNull();
  await user.keyboard("{Escape}");
  await user.click(trigger);
  expect(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  ).toBeTruthy();
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);
});

test("a denied list request stops listing for the verified session and keeps exact-ID switching", async () => {
  const original = makeScope("scope-orig", "Original Space");
  const forbiddenState = makeState(original);
  vi.mocked(desktopApi.state).mockResolvedValue(forbiddenState);
  vi.mocked(desktopApi.stats).mockResolvedValue(
    homeStatistics(original.scope_id, 21),
  );
  vi.mocked(desktopApi.scopes).mockRejectedValue({ code: "forbidden" });
  const user = userEvent.setup();
  renderApp();
  const trigger = await screen.findByRole("button", {
    name: "Current memory space: Original Space",
  });
  await user.click(trigger);
  expect((await screen.findByRole("alert")).textContent).toBe(
    "This identity cannot perform this operation.",
  );
  expect(screen.queryByRole("menuitem", { name: "Retry" })).toBeNull();
  expect(
    screen.queryByRole("textbox", { name: "Search spaces by title" }),
  ).toBeNull();
  expect(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  ).toBeTruthy();
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);

  await user.keyboard("{Escape}");
  await user.click(trigger);
  expect(desktopApi.scopes).toHaveBeenCalledTimes(1);
  expect((await screen.findByRole("alert")).textContent).toBe(
    "This identity cannot perform this operation.",
  );
});

test("ArrowDown during search waits for matches and late results preserve the selected ID", async () => {
  const initialSpace = makeScope("space-init", "Initial Space");
  const duplicateOnPageOne = makeScope("space-demo-01", "Hackathon Demo Space");
  const duplicateBeyondPageOne = makeScope(
    "space-demo-55",
    "Hackathon Demo Space",
  );
  const filler = Array.from({ length: 48 }, (_, index) =>
    makeScope(
      `space-fill-${String(index + 1).padStart(2, "0")}`,
      `Filler Space ${index + 1}`,
    ),
  );
  const pageOne = [initialSpace, duplicateOnPageOne, ...filler];

  const initialState = makeState(initialSpace);
  const targetState = makeState(duplicateBeyondPageOne, 2);

  const delayedQuery1 = deferred<ScopePage>();
  const delayedQuery2 = deferred<ScopePage>();

  vi.mocked(desktopApi.state).mockResolvedValue(initialState);
  vi.mocked(desktopApi.stats).mockImplementation(async (generation) =>
    generation === 1
      ? homeStatistics(initialSpace.scope_id, 5)
      : homeStatistics(duplicateBeyondPageOne.scope_id, 37),
  );
  const delayedSelection = deferred<DesktopState>();
  vi.mocked(desktopApi.selectScope).mockReturnValue(delayedSelection.promise);
  vi.mocked(desktopApi.scopes).mockImplementation((_gen, query) => {
    if (query === "") {
      return Promise.resolve({ items: pageOne, next_cursor: "page-2" });
    }
    if (query === "Hackathon Demo") {
      return Promise.resolve({
        items: [duplicateOnPageOne, duplicateBeyondPageOne],
        next_cursor: null,
      });
    }
    if (query === "RapidOne") return delayedQuery1.promise;
    if (query === "RapidTwo") return delayedQuery2.promise;
    if (query === "RapidFail") return Promise.reject({ code: "timeout" });
    return Promise.resolve({ items: [], next_cursor: null });
  });

  const user = userEvent.setup();
  renderApp();
  expect(await screen.findByText("5")).toBeTruthy();

  const trigger = screen.getByRole("button", {
    name: "Current memory space: Initial Space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");
  const search = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  expect(document.activeElement).toBe(search);

  await user.keyboard("Hackathon Demo{ArrowDown}");
  const targetOption = await screen.findByRole("menuitemradio", {
    name: /Hackathon Demo Space.*space-demo-55/,
  });
  expect(document.activeElement).toBe(
    screen.getByRole("menuitemradio", {
      name: /Hackathon Demo Space.*space-demo-01/,
    }),
  );
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(targetOption);
  await user.keyboard("{Enter}");

  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
    1,
    "space-demo-55",
  );
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect((trigger as HTMLButtonElement).disabled).toBe(true);
  await act(async () => {
    delayedSelection.resolve(targetState);
  });
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Hackathon Demo Space",
    }),
  ).toBe(trigger);
  expect(await screen.findByText("37")).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(trigger));

  await user.keyboard("{Enter}");
  const searchAgain = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(searchAgain, "RapidOne{Enter}");
  await user.clear(searchAgain);
  await user.type(searchAgain, "RapidTwo{Enter}");
  await user.clear(searchAgain);
  await user.type(searchAgain, "RapidFail{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(
    "The request timed out.",
  );

  await act(async () => {
    delayedQuery1.resolve({
      items: [makeScope("late-1", "Late Query One")],
      next_cursor: null,
    });
    delayedQuery2.resolve({
      items: [makeScope("late-2", "Late Query Two")],
      next_cursor: null,
    });
  });
  expect(
    screen.queryByRole("menuitemradio", { name: /Late Query One/ }),
  ).toBeNull();
  expect(
    screen.queryByRole("menuitemradio", { name: /Late Query Two/ }),
  ).toBeNull();
  expect(screen.getByRole("alert").textContent).toBe("The request timed out.");

  await user.keyboard("{Escape}");
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Hackathon Demo Space",
    }),
  ).toBeTruthy();
  expect(screen.getByText("37")).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledTimes(1);
});

test("limits the query to 256 Unicode characters", async () => {
  const title = "🚀".repeat(256);
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [],
    next_cursor: null,
  });
  const user = userEvent.setup();
  render(
    <TopBar state={makeState()} language="en" onManageConnections={vi.fn()} />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  await user.paste(title + "x");
  await user.keyboard("{Enter}");
  expect(screen.getByRole("textbox")).toHaveProperty("value", title);
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, title, null);
});

test("renders localized Chinese search labels, empty state, and retry action", async () => {
  const initial = makeScope("scope-zh", "默认空间");
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_generation, query) => {
      if (query === "网络异常") throw { code: "network" };
      return { items: query ? [] : [initial], next_cursor: null };
    },
  );

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(initial)}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "当前记忆空间: 默认空间" }),
  );
  const input = screen.getByRole("textbox", { name: "按名称搜索空间" });
  await user.type(input, "不存在{Enter}");
  expect(await screen.findByText("没有匹配的空间")).toBeTruthy();
  expect(screen.getByRole("group", { name: "当前空间" })).toBeTruthy();

  await user.clear(input);
  await user.type(input, "网络异常{Enter}");
  expect((await screen.findByRole("alert")).textContent).toBe("无法连接服务。");
  expect(screen.getByRole("menuitem", { name: "重试" })).toBeTruthy();
});

test("keeps an IME confirmation Enter after compositionend in the search input", async () => {
  const initial = makeScope("scope-zh", "默认空间");
  const match = makeScope("scope-release", "项目发布助手");
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_generation, query) => ({
      items: query ? [match] : [initial],
      next_cursor: null,
    }),
  );
  const onSelectScope = vi.fn(async () => undefined);

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(initial)}
      language="zh"
      onManageConnections={vi.fn()}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "当前记忆空间: 默认空间" }),
  );
  const input = screen.getByRole("textbox", { name: "按名称搜索空间" });
  fireEvent.compositionStart(input);
  fireEvent.change(input, { target: { value: "发布" } });
  expect(
    await screen.findByRole("menuitemradio", { name: /项目发布助手/ }),
  ).toBeTruthy();

  fireEvent.compositionEnd(input, { data: "发布" });
  fireEvent.keyDown(input, { key: "Enter", isComposing: false, keyCode: 229 });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();

  fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
  expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, "scope-release");
});

test("restarts an expired search pagination cursor for the active query", async () => {
  const initial = makeScope("scope-init", "Initial Space");
  const stale = makeScope("rel-old", "Release Old");
  const fresh = makeScope("rel-fresh", "Release Fresh");

  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [initial], next_cursor: null })
    .mockResolvedValueOnce({ items: [stale], next_cursor: "expired-search" })
    .mockRejectedValueOnce({ code: "cursor_expired" })
    .mockResolvedValueOnce({ items: [fresh], next_cursor: null });

  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState(initial)}
      language="en"
      onManageConnections={vi.fn()}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", { name: "Current memory space: Initial Space" }),
  );
  const input = screen.getByRole("textbox", {
    name: "Search spaces by title",
  });
  await user.type(input, "Release{Enter}");
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Old/ }),
  ).toBeTruthy();

  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect((await screen.findByRole("alert")).textContent).toMatch(/cursor/i);
  expect(
    screen.queryByRole("menuitem", { name: "Load more spaces" }),
  ).toBeNull();

  await user.click(
    screen.getByRole("menuitem", { name: "Search again from the first page" }),
  );
  expect(
    await screen.findByRole("menuitemradio", { name: /Release Fresh/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitemradio", { name: /Release Old/ }),
  ).toBeNull();
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "Release", null);
});
