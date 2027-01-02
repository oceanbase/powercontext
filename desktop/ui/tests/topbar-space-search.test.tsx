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
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { TopBar } from "../src/app/TopBar";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

// Pagination replaces a focused menu item. Exercise the real Radix focus behavior.
vi.unmock("radix-ui");

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    scopes: vi.fn(),
    state: vi.fn(async () => null),
  },
}));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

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

function makeState(
  options: {
    generation?: number;
    supportedOperations?: string[];
    activeScope?: ScopeDescriptor | null;
  } = {},
): DesktopState {
  const profile = {
    id: "conn-1",
    revision: 1,
    name: "Team Server",
    endpoint: "https://memory.example.com",
    authentication: "bearer" as const,
    caPem: null,
    credentialState: "stored" as const,
  };
  const noFact = { value: null, error: null };
  const report = {
    connectionId: profile.id,
    revision: profile.revision,
    checkedAt: 100,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready" as const, checks: {} }, error: null },
    identity: noFact,
    capabilities: noFact,
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations: options.supportedOperations ?? [
      "list_scopes",
      "get_scope",
    ],
  };
  return {
    generation: options.generation ?? 1,
    profiles: [profile],
    reports: [report],
    active: {
      connectionId: profile.id,
      generation: options.generation ?? 1,
      scope:
        options.activeScope === undefined
          ? makeScope("scope-active", "Active Project")
          : options.activeScope,
      report,
    },
  } as unknown as DesktopState;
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

test("searches beyond the first 50 spaces, disambiguates duplicate titles, and supports keyboard selection", async () => {
  const pageOne = Array.from({ length: 50 }, (_, index) =>
    makeScope(`scope-${index + 1}`, `Space ${index + 1}`),
  );
  const dupA = makeScope("scope-team-a", "Release Assistant");
  const dupB = makeScope("scope-team-b", "Release Assistant");
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, query, cursor) => {
      if (query === "Release") {
        return { items: [dupA, dupB], next_cursor: null };
      }
      if (cursor === null) return { items: pageOne, next_cursor: "cursor-2" };
      return { items: [dupB], next_cursor: null };
    },
  );

  const onSelectScope = vi.fn(async () => undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={onSelectScope}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Active Project",
    }),
  );
  const searchInput = await screen.findByRole("searchbox", {
    name: "Search memory spaces by name",
  });
  await user.type(searchInput, "Release");

  expect(await screen.findByText("scope-team-a")).toBeTruthy();
  expect(screen.getByText("scope-team-b")).toBeTruthy();
  // Active space does not match "Release", so it appears in a separate labelled section.
  const currentLabel = screen.getByText("Current space (not a match)");
  const matchingLabel = screen.getByText("Matching spaces");
  const activeOption = screen.getByRole("menuitemradio", {
    name: /Active Project/,
  });
  expect(
    Boolean(
      currentLabel.compareDocumentPosition(activeOption) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ),
  ).toBe(true);
  expect(
    Boolean(
      activeOption.compareDocumentPosition(matchingLabel) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ),
  ).toBe(true);
  expect(vi.mocked(desktopApi.scopes)).toHaveBeenLastCalledWith(
    1,
    "Release",
    null,
  );

  // Navigate strictly with keyboard: ArrowDown moves to nonmatching active, then dupA, then dupB, Enter selects.
  await user.keyboard("{ArrowDown}{ArrowDown}{ArrowDown}{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-team-b");

  // Reopen, cancel with Escape after typing, and confirm no additional selection happens.
  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Active Project",
    }),
  );
  const reopenedInput = await screen.findByRole("searchbox", {
    name: "Search memory spaces by name",
  });
  await user.type(reopenedInput, "Release");
  await user.keyboard("{Escape}");
  expect(onSelectScope).toHaveBeenCalledTimes(1);
});

test("deduplicates pagination results, resets cursor on query edit/clear, and ignores stale query/connection responses", async () => {
  const nextPage = deferred<ScopePage>();
  const staleQuery = deferred<ScopePage>();
  const staleConnection = deferred<ScopePage>();
  const dup = makeScope("scope-dup", "Match One");
  const extra = makeScope("scope-extra", "Match Two");

  vi.mocked(desktopApi.scopes).mockImplementation(
    async (gen, query, cursor) => {
      if (gen === 1 && query === "") {
        return { items: [makeScope("scope-1", "Initial")], next_cursor: null };
      }
      if (gen === 1 && query === "old") return staleQuery.promise;
      if (gen === 1 && query === "new" && cursor === null) {
        return { items: [dup], next_cursor: "c2" };
      }
      if (gen === 1 && query === "new" && cursor === "c2") {
        return nextPage.promise;
      }
      if (gen === 1 && query === "drop") return staleConnection.promise;
      if (gen === 2) {
        return {
          items: [makeScope("scope-g2", "Gen 2 Space")],
          next_cursor: null,
        };
      }
      return { items: [], next_cursor: null };
    },
  );

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={makeState({ generation: 1 })}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Active Project",
    }),
  );
  const searchInput = await screen.findByRole("searchbox");
  await user.click(searchInput);
  await user.paste("old");
  await user.clear(searchInput);
  await user.paste("new");

  expect(await screen.findByText("scope-dup")).toBeTruthy();
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  await user.click(searchInput);
  nextPage.resolve({ items: [dup, extra], next_cursor: null });
  expect(await screen.findByText("scope-extra")).toBeTruthy();
  expect(document.activeElement).toBe(searchInput);
  expect(screen.getAllByText("scope-dup")).toHaveLength(1);

  // Late response from older query "old" must not overwrite "new" results.
  staleQuery.resolve({
    items: [makeScope("scope-stale", "Stale Result")],
    next_cursor: null,
  });
  await waitFor(() => expect(screen.queryByText("scope-stale")).toBeNull());
  expect(screen.getByText("scope-extra")).toBeTruthy();

  // Trigger a pending request on generation 1, then switch to generation 2 before it resolves.
  await user.clear(searchInput);
  await user.paste("drop");
  rerender(
    <TopBar
      state={makeState({ generation: 2 })}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );
  expect(await screen.findByText("scope-g2")).toBeTruthy();
  staleConnection.resolve({
    items: [makeScope("scope-old-conn", "Old Connection")],
    next_cursor: null,
  });
  await waitFor(() => expect(screen.queryByText("scope-old-conn")).toBeNull());
  expect(screen.getByText("scope-g2")).toBeTruthy();
});

test("shows empty and retryable error states separately and preserves exact-ID access without list_scopes", async () => {
  let boomAttempts = 0;
  vi.mocked(desktopApi.scopes).mockImplementation(async (_gen, query) => {
    if (query === "zzz-none") return { items: [], next_cursor: null };
    if (query === "boom") {
      boomAttempts += 1;
      if (boomAttempts === 1) throw { code: "network" };
      return {
        items: [makeScope("scope-recovered", "Recovered")],
        next_cursor: null,
      };
    }
    return { items: [makeScope("scope-1", "Normal Space")], next_cursor: null };
  });

  const user = userEvent.setup();
  const { rerender } = render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );

  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Active Project",
    }),
  );
  const searchInput = await screen.findByRole("searchbox");
  await user.click(searchInput);
  await user.paste("zzz-none");
  expect(await screen.findByText("No matching spaces")).toBeTruthy();
  expect(screen.getByText("Current space (not a match)")).toBeTruthy();

  await user.clear(searchInput);
  await user.paste("boom");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "Retry" }));
  expect(await screen.findByText("scope-recovered")).toBeTruthy();
  expect(document.activeElement).toBe(searchInput);

  // Clear restores normal list (query = "", cursor = null).
  await user.click(screen.getByRole("button", { name: "Clear search" }));
  expect(await screen.findByText("Normal Space")).toBeTruthy();
  expect(vi.mocked(desktopApi.scopes)).toHaveBeenLastCalledWith(1, "", null);

  // Without list_scopes permission: no search input, no list calls, exact-ID menu preserved.
  vi.mocked(desktopApi.scopes).mockClear();
  rerender(
    <TopBar
      state={makeState({
        generation: 3,
        supportedOperations: ["get_scope"],
      })}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={vi.fn(async () => undefined)}
    />,
  );
  expect(screen.queryByRole("searchbox")).toBeNull();
  const menu = await screen.findByRole("menu");
  expect(
    within(menu).getByRole("menuitem", { name: "Select space by ID" }),
  ).toBeTruthy();
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

test("keeps a matching current space on a later page neutral until the search is complete", async () => {
  const current = makeScope("scope-last", "Release Assistant");
  const first = Array.from({ length: 50 }, (_, i) =>
    makeScope(`scope-${i}`, current.title),
  );
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, query, cursor) =>
      query && cursor
        ? { items: [current], next_cursor: null }
        : { items: first, next_cursor: "page-2" },
  );
  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState({ activeScope: current })}
      language="en"
      onManageConnections={() => undefined}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  await user.type(await screen.findByRole("searchbox"), "Release");
  const more = await screen.findByRole("menuitem", {
    name: "Load more spaces",
  });
  expect(screen.queryByText("Current space (not a match)")).toBeNull();
  expect(screen.getAllByText(current.scope_id)).toHaveLength(1);
  await user.click(more);
  await waitFor(() =>
    expect(screen.queryByText("Load more spaces")).toBeNull(),
  );
  expect(screen.getAllByText(current.scope_id)).toHaveLength(1);
  expect(
    screen
      .getByRole("menuitemradio", { name: /scope-last/ })
      .getAttribute("aria-checked"),
  ).toBe("true");
});

test("selecting the only match with Enter closes the menu and clears search on reopen", async () => {
  const target = makeScope("scope-target", "Release Assistant");
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [target],
    next_cursor: null,
  });
  const onSelectScope = vi.fn(async () => undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={onSelectScope}
    />,
  );
  const trigger = screen.getByRole("button", { name: /Current memory space/ });
  await user.click(trigger);
  await user.type(await screen.findByRole("searchbox"), "Release");
  await screen.findByText(target.scope_id);
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, target.scope_id);
  expect(screen.queryByRole("menu")).toBeNull();
  await user.click(trigger);
  expect(
    ((await screen.findByRole("searchbox")) as HTMLInputElement).value,
  ).toBe("");
});

test("keeps the menu open for WebKit IME completion Enter", async () => {
  const target = makeScope("scope-target", "项目发布助手");
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [target],
    next_cursor: null,
  });
  const onSelectScope = vi.fn(async () => undefined);
  const user = userEvent.setup();
  render(
    <TopBar
      state={makeState()}
      language="zh"
      onManageConnections={() => undefined}
      onSelectScope={onSelectScope}
    />,
  );
  await user.click(screen.getByRole("button", { name: /当前记忆空间|Current memory space/ }));
  const input = await screen.findByRole("searchbox");
  await user.type(input, "发布");
  await screen.findByText(target.scope_id);

  fireEvent.keyDown(input, {
    key: "Enter",
    code: "Enter",
    keyCode: 229,
    which: 229,
    isComposing: false,
  });
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(screen.getByRole("menu")).toBeTruthy();

  fireEvent.keyDown(input, {
    key: "Enter",
    code: "Enter",
    keyCode: 13,
    which: 13,
    isComposing: false,
  });
  expect(onSelectScope).toHaveBeenCalledWith(1, target.scope_id);
});

test("keeps keyboard focus on the first new match when the last page replaces Load more", async () => {
  const matches = Array.from({ length: 51 }, (_, index) =>
    makeScope(`scope-${index + 1}`, "Release Assistant"),
  );
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, _query, cursor) =>
      cursor
        ? { items: matches.slice(50), next_cursor: null }
        : { items: matches.slice(0, 50), next_cursor: "page-two" },
  );
  const user = userEvent.setup();
  const onSelectScope = vi.fn(async () => undefined);
  render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={onSelectScope}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  await user.type(await screen.findByRole("searchbox"), "Release");
  const more = await screen.findByRole("menuitem", {
    name: "Load more spaces",
  });
  // One pinned space and 50 matching names precede the pagination action.
  await user.keyboard("{ArrowDown>52/}");
  expect(document.activeElement).toBe(more);
  await user.keyboard("{Enter}");
  const target = await screen.findByRole("menuitemradio", { name: /scope-51/ });
  expect(document.activeElement).toBe(target);
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-51");
});

test("retains keyboard focus when scrolling moves items under a stationary pointer and permits real movement", async () => {
  const matches = Array.from({ length: 51 }, (_, i) =>
    makeScope("scope-" + (i + 1), "Release Assistant"),
  );
  vi.mocked(desktopApi.scopes).mockImplementation(
    async (_gen, _query, cursor) =>
      cursor
        ? { items: matches.slice(50), next_cursor: null }
        : { items: matches.slice(0, 50), next_cursor: "next" },
  );
  const user = userEvent.setup();
  const onSelectScope = vi.fn(async () => undefined);
  render(
    <TopBar
      state={makeState()}
      language="en"
      onManageConnections={() => undefined}
      onSelectScope={onSelectScope}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  const input = await screen.findByRole("searchbox");
  await user.type(input, "Release");
  const more = await screen.findByRole("menuitem", {
    name: "Load more spaces",
  });
  function mouse(
    element: Element,
    type: string,
    x: number,
    relatedTarget?: Element,
  ) {
    const event = new MouseEvent(type, {
      bubbles: true,
      cancelable: true,
      clientX: x,
      clientY: 21,
      relatedTarget,
    });
    Object.defineProperty(event, "pointerType", { value: "mouse" });
    fireEvent(element, event);
  }
  mouse(input, "pointermove", 13);
  await user.keyboard("{ArrowDown>52/}");
  expect(document.activeElement).toBe(more);
  await user.keyboard("{Enter}");
  const target = await screen.findByRole("menuitemradio", { name: /scope-51/ });
  const underPointer = screen.getByRole("menuitemradio", { name: /scope-42/ });
  const previous = screen.getByRole("menuitemradio", { name: /scope-41/ });
  expect(document.activeElement === target).toBe(true);
  mouse(previous, "pointerout", 13, underPointer);
  mouse(underPointer, "pointermove", 13);
  expect(document.activeElement === target).toBe(true);
  mouse(underPointer, "pointermove", 14);
  expect(document.activeElement === underPointer).toBe(true);
  await user.click(underPointer);
  expect(onSelectScope).toHaveBeenCalledWith(1, "scope-42");
});

test.each([
  ["unauthorized", false],
  ["forbidden", false],
  ["unauthorized", true],
  ["forbidden", true],
] as const)(
  "clears listed spaces and paging controls on %s (restart=%s)",
  async (code, restart) => {
    const user = userEvent.setup();
    const selectScope = vi.fn(async () => undefined);
    const list = vi
      .mocked(desktopApi.scopes)
      .mockResolvedValueOnce({ items: [], next_cursor: null })
      .mockResolvedValueOnce({
        items: [makeScope("private-id", "Private project")],
        next_cursor: "next",
      });
    if (restart) list.mockRejectedValueOnce({ code: "cursor_expired" });
    list.mockRejectedValueOnce({ code });

    render(
      <TopBar
        state={makeState()}
        language="en"
        onManageConnections={() => undefined}
        onSelectScope={selectScope}
      />,
    );
    await user.click(
      screen.getByRole("button", {
        name: "Current memory space: Active Project",
      }),
    );
    const search = await screen.findByRole("searchbox");
    await user.click(search);
    await user.paste("Private");
    expect(await screen.findByText("private-id")).toBeTruthy();
    await user.click(
      screen.getByRole("menuitem", { name: "Load more spaces" }),
    );
    if (restart) {
      await user.click(
        await screen.findByRole("menuitem", {
          name: "Search again from the first page",
        }),
      );
    }
    const message =
      code === "unauthorized"
        ? "The Server requires a valid credential."
        : "This identity cannot perform this operation.";
    expect(await screen.findByText(message)).toBeTruthy();
    expect(document.activeElement).toBe(search);
    expect(screen.queryByText("private-id")).toBeNull();
    expect(screen.queryByText("Private project")).toBeNull();
    expect(
      screen.queryByRole("menuitem", {
        name: /Load more spaces|Search again from the first page|Retry/,
      }),
    ).toBeNull();
    expect(
      screen.getByRole("menuitem", { name: "Select space by ID" }),
    ).toBeTruthy();
    expect(selectScope).not.toHaveBeenCalled();
  },
);
