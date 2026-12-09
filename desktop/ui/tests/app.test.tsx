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

import { afterEach, expect, test, vi } from "vitest";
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
import { App } from "../src/app/App";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  DesktopState,
  ExactScopeStatistics,
  ScopePage,
  WriteOutcome,
  WriteRecord,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { contractSha256 } from "../src/generated/operations";
import { answerConfirmation } from "./confirmation";
vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    state: vi.fn(async () => ({
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
      compatibilityProfiles: [],
      pendingCredentialCleanup: 0,
      lastWrite: null,
    })),
    check: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    retryConnection: vi.fn(),
    defaultScope: vi.fn(),
    selectScope: vi.fn(),
    scopes: vi.fn(),
    stats: vi.fn(),
    cancelStats: vi.fn(async () => undefined),
    remember: vi.fn(),
    search: vi.fn(),
    atomicEntry: vi.fn(),
  },
}));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  globalThis.localStorage?.clear();
  vi.resetAllMocks();
});

function connectedMemoryState(): DesktopState {
  const profile = {
    id: "memory-service",
    revision: 1,
    name: "Memory service",
    endpoint: "https://memory.example.com",
    authentication: "bearer" as const,
    caPem: null,
    compatibility: null,
    credentialState: "stored" as const,
  };
  const noFact = { value: null, error: null };
  const report = {
    connectionId: profile.id,
    revision: profile.revision,
    checkedAt: 1,
    liveness: { value: { status: "ok" }, error: null },
    readiness: noFact,
    identity: noFact,
    capabilities: noFact,
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations: [
      "search_memory",
      "remember_memory",
      "get_artifact_revision",
    ],
  };
  return {
    profiles: [profile],
    reports: [report],
    generation: 1,
    active: {
      connectionId: profile.id,
      generation: 1,
      scope: {
        scope_id: "original-space",
        title: "Original space",
        summary: "",
        context_references: [],
        external_references: [],
        version: 1,
      },
      report,
    },
    compatibilityProfiles: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

function memoryReceipt(status: WriteRecord["status"]): WriteRecord {
  return {
    operationId: "write-1",
    context: {
      connectionId: "memory-service",
      endpoint: "https://memory.example.com",
      serverId: "original-deployment",
      principal: null,
      generation: 1,
      scopeId: "original-space",
    },
    status,
    error: null,
    references: [],
  };
}

async function enterMemory(
  user: ReturnType<typeof userEvent.setup>,
  text: string,
) {
  await user.click(
    await screen.findByRole("button", { name: "Record memory" }),
  );
  await user.click(screen.getByRole("textbox", { name: "Memory content" }));
  await user.paste(text);
  return screen.getByRole("button", {
    name: "Save to current space",
  }) as HTMLButtonElement;
}

test.each(["stale_context", "forbidden"] as const)(
  "removes cached private Memory results after a %s read failure",
  async (code) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const reference = {
      family: "atomic-memory",
      artifact_id: "private-1",
      revision: 1,
    };
    vi.mocked(desktopApi.state).mockResolvedValue(connected);
    const saved: WriteOutcome = {
      record: { ...memoryReceipt("succeeded"), references: [reference] },
      result: {
        changed: true,
        records: [
          {
            artifact: reference,
            kind: "note",
            text: "Cached private memory",
            state: "active",
            state_version: 1,
            merged_into_id: null,
          },
        ],
      },
    };
    vi.mocked(desktopApi.remember).mockResolvedValueOnce(saved);
    vi.mocked(desktopApi.atomicEntry).mockResolvedValueOnce({
      artifact: reference,
      kind: "note",
      text: "Exact private detail",
      source_refs: [{ source_type: "note", source_id: "Private source" }],
    });
    vi.mocked(desktopApi.search).mockImplementationOnce(() => {
      if (code === "stale_context") {
        vi.mocked(desktopApi.state).mockResolvedValue({
          ...connected,
          generation: 2,
          active: null,
        });
      }
      return Promise.reject({ code });
    });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await act(async () => {
      render(
        <TooltipProvider>
          <App />
        </TooltipProvider>,
      );
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Memories" }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Record memory" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Memory content" }), {
      target: { value: "Private input" },
    });
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Save to current space" }),
      );
    });
    expect(screen.getByText("Exact private detail")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Cached private memory" }),
    ).toBeTruthy();

    const search = screen.getByRole("textbox", { name: "Search memories" });
    const panel = within(
      screen.getByRole("complementary", { name: "Memory details" }),
    );
    expect(panel.getByText("note · Private source")).toBeTruthy();
    fireEvent.click(panel.getByRole("button", { name: "Revision details" }));
    expect(panel.getByText(reference.artifact_id)).toBeTruthy();

    fireEvent.change(search, { target: { value: "check access" } });
    // Run the debounce and flush the mocked IPC response before reading the DOM.
    await act(async () => vi.runOnlyPendingTimersAsync());
    if (code === "forbidden") {
      expect(screen.getByText(/this identity cannot perform/i)).toBeTruthy();
      fireEvent.change(search, { target: { value: "" } });
      expect(
        screen.getByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
      vi.mocked(desktopApi.remember).mockResolvedValueOnce(saved);
      fireEvent.click(screen.getByRole("button", { name: "Record memory" }));
      fireEvent.change(
        screen.getByRole("textbox", { name: "Memory content" }),
        {
          target: { value: "Another authorized write" },
        },
      );
      await act(async () => {
        fireEvent.click(
          screen.getByRole("button", { name: "Save to current space" }),
        );
      });
      expect(desktopApi.remember).toHaveBeenCalledTimes(2);
      expect(
        screen.getByText("Saved 1 memory to the current space"),
      ).toBeTruthy();
    } else {
      expect(
        screen.getByRole("heading", {
          name: "No accessible memory spaces",
        }),
      ).toBeTruthy();
      expect(
        screen.queryByRole("textbox", { name: "Search memories" }),
      ).toBeNull();
    }
    expect(screen.queryByText("Cached private memory")).toBeNull();
    expect(screen.queryByText("Exact private detail")).toBeNull();
    expect(screen.queryByText("note · Private source")).toBeNull();
    expect(screen.queryByText(reference.artifact_id)).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy citation" })).toBeNull();
  },
);

test("copies and discards uncertain recovery text without unlocking a retry", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const uncertain = memoryReceipt("unknown");
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(connected)
    .mockResolvedValueOnce({ ...connected, lastWrite: uncertain });
  vi.mocked(desktopApi.remember).mockResolvedValueOnce({
    record: uncertain,
    result: null,
  });
  const user = userEvent.setup();
  const writeClipboard = vi
    .spyOn(navigator.clipboard, "writeText")
    .mockResolvedValue(undefined);
  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Memories" }));
  await user.click(await enterMemory(user, "An uncertain save"));
  expect(
    await screen.findByText(/review the original submission/),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, true);
  await user.click(screen.getByRole("button", { name: "Record memory" }));
  expect(
    screen.getByLabelText<HTMLTextAreaElement>("Memory content").value,
  ).toBe("");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(screen.getByRole("button", { name: "Home" }));
  await user.click(screen.getByRole("button", { name: "Memories" }));

  const recovered = screen.getByRole("textbox", {
    name: "Recover a memory submission",
  }) as HTMLTextAreaElement;
  expect(recovered.value).toBe("An uncertain save");
  expect(recovered.readOnly).toBe(true);
  expect(
    screen.getByText(
      "Original service: Memory service · https://memory.example.com",
    ),
  ).toBeTruthy();
  expect(
    screen.getByText("Original space: Original space (original-space)"),
  ).toBeTruthy();
  expect(screen.getByText("original-deployment")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Copy recovery text" }));
  expect(writeClipboard).toHaveBeenCalledWith("An uncertain save");
  await user.click(
    screen.getByRole("button", { name: "Discard recovery copy" }),
  );
  expect(
    screen.queryByRole("textbox", { name: "Recover a memory submission" }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Copy recovery text" }),
  ).toBeNull();
  expect(desktopApi.remember).toHaveBeenCalledTimes(1);

  expect((await enterMemory(user, "An uncertain save")).disabled).toBe(true);
  const draft = screen.getByLabelText("Memory content") as HTMLTextAreaElement;
  await user.clear(draft);
  await user.type(draft, "Different memory");
  expect(
    (
      screen.getByRole("button", {
        name: "Save to current space",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(false);
  await user.clear(draft);
  await user.type(draft, "  An uncertain save  ");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, true);
  await user.click(
    screen.getByRole("button", { name: "I checked. Allow another submission" }),
  );
  expect(
    screen.queryByRole("region", { name: "Recover a memory submission" }),
  ).toBeNull();
  await user.click(screen.getByRole("button", { name: "Record memory" }));
  expect(
    (
      screen.getByRole("button", {
        name: "Save to current space",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(false);
  expect(desktopApi.remember).toHaveBeenCalledTimes(1);
  writeClipboard.mockRestore();
});

test("reactivates a saved connection from Services after losing the active context", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const disconnected = { ...connected, generation: 2, active: null };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  const check = deferredState();
  vi.mocked(desktopApi.check).mockReturnValueOnce(check.promise);
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(active.scope!);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
    ...connected,
    generation: 4,
    active: { ...active, generation: 4 },
  });
  const user = userEvent.setup();
  render(<App />);
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(await screen.findByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );
  await user.click(screen.getByRole("button", { name: "Memories" }));
  await user.click(
    await screen.findByRole("button", { name: "Install service" }),
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  await act(async () =>
    check.resolve({
      ...connected,
      generation: 3,
      active: { ...active, generation: 3, scope: null },
    }),
  );

  expect(
    await screen.findByRole("heading", { name: "Space overview" }),
  ).toBeTruthy();
  expect(screen.getByText("Original space")).toBeTruthy();
  expect(desktopApi.check).toHaveBeenCalledWith(active.connectionId, true);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    3,
    active.scope!.scope_id,
  );
});

test.each([
  ["Quick Connect", "missing"],
  ["Services Quick Connect", "missing"],
  ["saved activation", "missing"],
  ["Quick Connect", "inaccessible"],
  ["saved activation", "inaccessible"],
] as const)("%s with a %s default space", async (flow, defaultSpace) => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  active.report.connectionIdentity = {
    value: {
      server_id: "fixture-server",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { id: "fixture-user", type: "user" },
    },
    error: null,
  };
  active.report.supportedOperations.push("list_scopes");
  const saved = {
    ...connected,
    active: null,
    compatibilityProfiles: [
      {
        id: "qualified",
        serverCommit: "fixture",
        contractSha256,
        artifactSha256: "fixture",
        operations: [],
      },
    ],
  };
  const checked = {
    ...saved,
    generation: 2,
    active: { ...active, generation: 2, scope: null },
  };
  const quickConnect = flow !== "saved activation";
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(quickConnect ? { ...saved, profiles: [] } : saved)
    .mockResolvedValue(checked);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  const privateDefault = {
    ...scope,
    scope_id: "private-default",
    title: "Private default",
  };
  if (defaultSpace === "inaccessible") {
    vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(privateDefault);
    vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
      code: "forbidden",
    });
  } else {
    vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
      code: "not_found",
    });
  }
  vi.mocked(desktopApi.scopes).mockResolvedValueOnce({ items: [scope] });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
    ...connected,
    generation: 3,
    active: { ...active, generation: 3 },
  });

  const user = userEvent.setup();
  render(<App />);
  if (quickConnect) {
    const fromServices = flow === "Services Quick Connect";
    if (fromServices) {
      await user.click(
        screen.getByRole("button", { name: "Services & Agents" }),
      );
    }
    await user.click(
      await screen.findByRole("button", {
        name: fromServices ? "Connect service" : /Connect an existing service/,
      }),
    );
    const dialog = screen.getByRole("dialog", {
      name: fromServices
        ? "Connect an existing PowerContext service"
        : "Connect service",
    });
    await user.type(
      within(dialog).getByLabelText("Connection name"),
      "Memory service",
    );
    await user.type(
      within(dialog).getByLabelText("Credential"),
      "fixture-token",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Confirm and connect" }),
    );
    expect(screen.queryByText("Connection failed")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  } else {
    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    await user.click(
      await screen.findByRole("button", { name: "More actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Use this connection" }),
    );
  }

  expect(
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: "Current service: Memory service, Connection available",
    }),
  ).toBeTruthy();
  expect(vi.mocked(desktopApi.selectScope).mock.calls).toEqual(
    defaultSpace === "inaccessible" ? [[2, privateDefault.scope_id]] : [],
  );

  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Connect service" })).toBeNull();

  await user.click(
    screen.getByRole("button", { name: "Select a memory space" }),
  );
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Original space/ }),
  );
  expect(desktopApi.selectScope).toHaveBeenLastCalledWith(2, scope.scope_id);
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
});

test.each(["lookup", "selection"] as const)(
  "surfaces forbidden default %s when native invalidated the connection",
  async (step) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const active = connected.active!;
    const saved = { ...connected, active: null };
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(saved)
      .mockResolvedValue({ ...saved, generation: 3 });
    vi.mocked(desktopApi.check).mockResolvedValueOnce({
      ...connected,
      generation: 2,
      active: { ...active, generation: 2, scope: null },
    });
    if (step === "selection") {
      vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(active.scope!);
      vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
        code: "forbidden",
      });
    } else {
      vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
        code: "forbidden",
      });
    }

    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    await user.click(
      await screen.findByRole("button", { name: "More actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Use this connection" }),
    );

    expect(
      await screen.findByText("This identity cannot perform this operation."),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Home" }));
    expect(
      screen.getByRole("heading", { name: "Do you already have a service?" }),
    ).toBeTruthy();
  },
);

test("keeps a pending space page when Load More is clicked twice", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  const first = { ...scope, scope_id: "first-page", title: "First-page space" };
  const next = { ...scope, scope_id: "next-space", title: "Next space" };
  active.report.supportedOperations.push("list_scopes");
  let finishPage!: (page: ScopePage) => void;
  const pendingPage = new Promise<ScopePage>((resolve) => {
    finishPage = resolve;
  });
  vi.mocked(desktopApi.state).mockResolvedValueOnce(connected);
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [first], next_cursor: "page-two" })
    .mockReturnValueOnce(pendingPage)
    .mockRejectedValueOnce({ code: "network" });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  const loadMore = await screen.findByRole("menuitem", {
    name: "Load more spaces",
  });
  await user.dblClick(loadMore);
  expect(loadMore).toHaveProperty("disabled", true);
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [active.generation, "", null],
    [active.generation, "", "page-two"],
  ]);

  await act(async () => finishPage({ items: [next] }));
  expect(
    screen.getByRole("menuitemradio", { name: /Next space/ }),
  ).toBeTruthy();
  expect(
    screen.getByRole("menuitemradio", { name: /First-page space/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
});

test("retries the failed next page of spaces without closing the picker", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  const first = { ...scope, scope_id: "first-page", title: "First-page space" };
  active.report.supportedOperations.push("list_scopes");
  vi.mocked(desktopApi.state).mockResolvedValueOnce(connected);
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [first], next_cursor: "page-two" })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({
      items: [{ ...scope, scope_id: "next-space", title: "Next space" }],
    });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  expect(
    screen.getByRole("menuitemradio", { name: /First-page space/ }),
  ).toBeTruthy();

  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [active.generation, "", null],
    [active.generation, "", "page-two"],
    [active.generation, "", "page-two"],
  ]);
  expect(
    await screen.findByRole("menuitemradio", { name: /Next space/ }),
  ).toBeTruthy();
  expect(
    screen.getByRole("menuitemradio", { name: /First-page space/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
});

test("restarts an expired space search from the first page only on request", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  const first = { ...scope, scope_id: "old-space", title: "Old space" };
  const fresh = { ...scope, scope_id: "fresh-space", title: "Fresh space" };
  active.report.supportedOperations.push("list_scopes");
  vi.mocked(desktopApi.state).mockResolvedValueOnce(connected);
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [first], next_cursor: "expired-cursor" })
    .mockRejectedValueOnce({ code: "cursor_expired" })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [fresh] });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );
  expect(
    await screen.findByText(
      "Pagination expired. Start again from the first page.",
    ),
  ).toBeTruthy();
  expect(
    screen.queryByRole("menuitem", { name: "Load more spaces" }),
  ).toBeNull();
  expect(screen.getByRole("menuitemradio", { name: /Old space/ })).toBeTruthy();
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [active.generation, "", null],
    [active.generation, "", "expired-cursor"],
  ]);

  const restart = "Search again from the first page";
  await user.click(screen.getByRole("menuitem", { name: restart }));
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  expect(vi.mocked(desktopApi.scopes).mock.lastCall).toEqual([
    active.generation,
    "",
    null,
  ]);
  await user.click(screen.getByRole("menuitem", { name: restart }));
  expect(vi.mocked(desktopApi.scopes).mock.lastCall).toEqual([
    active.generation,
    "",
    null,
  ]);
  expect(
    await screen.findByRole("menuitemradio", { name: /Fresh space/ }),
  ).toBeTruthy();
  expect(screen.queryByRole("menuitemradio", { name: /Old space/ })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: restart })).toBeNull();
});

test("keeps one entry when a scope reappears on the next page", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  const first = { ...scope, scope_id: "first-page", title: "First-page space" };
  const shared = { ...scope, scope_id: "shared-space", title: "Shared space" };
  const last = { ...scope, scope_id: "last-space", title: "Last space" };
  active.report.supportedOperations.push("list_scopes");
  vi.mocked(desktopApi.state).mockResolvedValue(connected);
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [first, shared], next_cursor: "page-two" })
    .mockResolvedValueOnce({ items: [shared, last] });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  await user.click(
    await screen.findByRole("menuitem", { name: "Load more spaces" }),
  );

  expect(
    await screen.findByRole("menuitemradio", { name: /Last space/ }),
  ).toBeTruthy();
  expect(
    screen.getAllByRole("menuitemradio", { name: /Shared space/ }),
  ).toHaveLength(1);
  expect(
    screen.getAllByRole("menuitemradio", { name: /First-page space/ }),
  ).toHaveLength(1);
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [active.generation, "", null],
    [active.generation, "", "page-two"],
  ]);
});

test.each(["switching services", "editing the current service"] as const)(
  "removes the old space when %s fails and disconnects the native session",
  async (operation) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    connected.profiles.push({
      ...connected.profiles[0],
      id: "other-service",
      name: "Other service",
    });
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(connected)
      .mockResolvedValueOnce({ ...connected, generation: 2, active: null });
    if (operation === "switching services") {
      vi.mocked(desktopApi.check).mockRejectedValueOnce({ code: "network" });
    } else {
      vi.mocked(desktopApi.save).mockRejectedValueOnce({
        code: "duplicate_name",
      });
    }
    const user = userEvent.setup();
    render(<App />);

    const currentService = await screen.findByRole("button", {
      name: /Current service: Memory service/,
    });
    if (operation === "switching services") {
      await user.click(currentService);
      await user.click(
        await screen.findByRole("menuitem", { name: /Other service/ }),
      );
      expect(
        await screen.findByText("Unable to reach the Server."),
      ).toBeTruthy();
    } else {
      await user.click(
        screen.getByRole("button", { name: "Services & Agents" }),
      );
      await user.click(
        screen.getAllByRole("button", { name: "More actions" })[0],
      );
      await user.click(
        await screen.findByRole("menuitem", { name: "Edit connection" }),
      );
      const dialog = screen.getByRole("dialog", { name: "Edit connection" });
      const name = within(dialog).getByRole("textbox", {
        name: "Connection name",
      }) as HTMLInputElement;
      await user.clear(name);
      await user.type(name, "Other service");
      await user.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(
        await within(dialog).findByText(
          "A connection with this name already exists.",
        ),
      ).toBeTruthy();
      expect(name.value).toBe("Other service");
      await user.keyboard("{Escape}");
    }
    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(
      await screen.findByRole("heading", {
        name: "No accessible memory spaces",
      }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", {
        name: /Current memory space: Original space/,
      }),
    ).toBeNull();
  },
);

function deferredState() {
  let resolve!: (state: DesktopState) => void;
  const promise = new Promise<DesktopState>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function qualifiedMemoryState() {
  const state = connectedMemoryState();
  state.profiles[0].compatibility = "qualified";
  state.compatibilityProfiles = [
    {
      id: "qualified",
      serverCommit: "fixture",
      contractSha256,
      artifactSha256: "fixture",
      operations: [],
    },
  ];
  return state;
}

async function submitQuickConnect(
  user: ReturnType<typeof userEvent.setup>,
  dialog: HTMLElement,
  name: string,
) {
  await user.type(within(dialog).getByLabelText("Connection name"), name);
  await user.type(within(dialog).getByLabelText("Credential"), "fixture-token");
  const profile = within(dialog).queryByRole("combobox", {
    name: "Verified compatibility profile",
  });
  if (profile) await user.selectOptions(profile, "qualified");
  await user.click(
    within(dialog).getByRole("button", { name: "Confirm and connect" }),
  );
}

test.each([
  "success",
  "failure",
  "identity network failure after discovery denial",
  "identity denial after discovery denial",
] as const)(
  "keeps the first connection dialog open during submission and presents its %s",
  async (outcome) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = qualifiedMemoryState();
    const disconnected = {
      ...connected,
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
    };
    const saved = { ...connected, active: null };
    const checked = {
      ...connected,
      generation: 2,
      active: { ...connected.active!, generation: 2, scope: null },
    };
    const selected = {
      ...connected,
      generation: 3,
      active: { ...connected.active!, generation: 3 },
    };
    let finishSave!: (state: DesktopState) => void;
    const pendingSave = new Promise<DesktopState>((resolve) => {
      finishSave = resolve;
    });
    vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
    vi.mocked(desktopApi.save).mockReturnValueOnce(pendingSave);
    if (outcome === "success") {
      vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
      vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(
        connected.active!.scope!,
      );
      vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(selected);
    } else {
      const failedReport = {
        ...checked.active.report,
        compatibilityVerified: false,
        liveness: {
          value: null,
          error: {
            code: "network" as const,
            requestId: null,
            dispatched: false,
          },
        },
      };
      if (outcome !== "failure") {
        const apiError = { requestId: null, dispatched: true };
        Object.assign(failedReport, {
          liveness: checked.active.report.liveness,
          discovery: {
            status: "denied",
            server: null,
            error: { ...apiError, code: "forbidden" },
            reason: "discovery_denied",
            operations: {
              get_connection_identity: {
                status: "qualified",
                reason: "qualified_profile",
                qualificationId: "qualified",
              },
            },
          },
          connectionIdentity: {
            value: null,
            error: {
              ...apiError,
              code: outcome.startsWith("identity network")
                ? "network"
                : "forbidden",
            },
          },
        } satisfies Partial<typeof checked.active.report>);
      }
      vi.mocked(desktopApi.check).mockResolvedValueOnce({
        ...checked,
        active: { ...checked.active, report: failedReport },
        reports: [failedReport],
      });
      vi.mocked(desktopApi.state).mockResolvedValueOnce({
        ...saved,
        generation: 2,
      });
    }
    const user = userEvent.setup();
    render(<App />);
    await user.click(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    );
    const dialog = screen.getByRole("dialog", { name: "Connect service" });
    expect(
      within(dialog).queryByRole("combobox", {
        name: "Verified compatibility profile",
      }),
    ).toBeNull();
    await submitQuickConnect(user, dialog, "Memory service");
    expect(desktopApi.save).toHaveBeenCalledWith(
      expect.objectContaining({ caPem: null, compatibility: "qualified" }),
    );
    expect(
      within(dialog).getByRole<HTMLButtonElement>("button", {
        name: "Connecting…",
      }).disabled,
    ).toBe(true);
    expect(screen.getByRole("dialog")).toBe(dialog);
    await act(async () => finishSave(saved));
    if (outcome === "success") {
      expect(
        await screen.findByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
      expect(screen.queryByRole("dialog")).toBeNull();
    } else {
      expect(
        await within(dialog).findByText(
          outcome === "identity denial after discovery denial"
            ? "This identity cannot perform this operation."
            : "Unable to reach the Server.",
        ),
      ).toBeTruthy();
      expect(
        within(dialog).getByText("Leave blank to use the saved credential."),
      ).toBeTruthy();
      expect(
        (within(dialog).getByLabelText("Connection name") as HTMLInputElement)
          .value,
      ).toBe("Memory service");
      expect(
        (
          within(dialog).getByRole("button", {
            name: "Confirm and connect",
          }) as HTMLButtonElement
        ).disabled,
      ).toBe(false);
      await user.click(
        within(dialog).getByRole("button", { name: "Close dialog" }),
      );
      expect(screen.queryByRole("dialog")).toBeNull();
    }
  },
);

test.each(["Home", "Services & Agents"] as const)(
  "does not redirect after a dismissed Quick Connect from %s needs a space",
  async (origin) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = qualifiedMemoryState();
    const active = connected.active!;
    const disconnected = {
      ...connected,
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
    };
    const checked = {
      ...connected,
      generation: 2,
      active: { ...active, generation: 2, scope: null },
    };
    const save = deferredState();
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce(checked);
    vi.mocked(desktopApi.save).mockReturnValueOnce(save.promise);
    vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
    vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
      code: "not_found",
    });

    const user = userEvent.setup();
    render(<App />);
    const services = screen.getByRole("button", { name: "Services & Agents" });
    const fromServices = origin === "Services & Agents";
    if (fromServices) await user.click(services);
    await user.click(
      await screen.findByRole("button", {
        name: fromServices ? "Connect service" : /Connect an existing service/,
      }),
    );
    await submitQuickConnect(
      user,
      screen.getByRole("dialog", {
        name: fromServices
          ? "Connect an existing PowerContext service"
          : "Connect service",
      }),
      "Memory service",
    );
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    if (fromServices)
      await user.click(screen.getByRole("button", { name: "Home" }));
    await user.click(services);
    await act(async () => save.resolve({ ...connected, active: null }));

    expect(await screen.findByText("Connected to Memory service")).toBeTruthy();
    expect(services.getAttribute("aria-current")).toBe("page");
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

test.each(["confirmed", "superseded"] as const)(
  "dismisses Quick Connect with Escape and only switches to a %s result",
  async (result) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const original = qualifiedMemoryState();
    const other = {
      ...original.profiles[0],
      id: "other",
      name: "Other service",
    };
    const report = { ...original.active!.report, connectionId: other.id };
    const scope = {
      ...original.active!.scope!,
      scope_id: "other-space",
      title: "Other space",
    };
    const saved = { ...original, profiles: [...original.profiles, other] };
    const checked = {
      ...saved,
      generation: 2,
      reports: [...original.reports, report],
      active: { connectionId: other.id, generation: 2, report, scope: null },
    };
    const selected = {
      ...checked,
      generation: 3,
      active: { ...checked.active, generation: 3, scope },
    };
    vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
    vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
    const check = deferredState();
    const selection = deferredState();
    vi.mocked(desktopApi.check).mockReturnValueOnce(check.promise);
    vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(scope);
    vi.mocked(desktopApi.selectScope).mockReturnValueOnce(selection.promise);
    if (result === "superseded") {
      vi.mocked(desktopApi.state).mockResolvedValueOnce({
        ...saved,
        generation: 3,
      });
    }

    const user = userEvent.setup();
    render(<App />);
    const memories = screen.getByRole("button", { name: "Memories" });
    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    const trigger = await screen.findByRole("button", {
      name: "Connect existing service",
    });
    await user.click(trigger);
    const dialog = screen.getByRole("dialog", {
      name: "Connect an existing PowerContext service",
    });
    await submitQuickConnect(user, dialog, other.name);
    expect(desktopApi.check).toHaveBeenCalledWith(other.id, true);

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    expect(screen.getByText("Updating connection state…")).toBeTruthy();
    expect(
      screen.getByRole<HTMLButtonElement>("button", { name: "More actions" })
        .disabled,
    ).toBe(true);
    await user.click(memories);

    function expectProtectedOriginalSpace() {
      expect(
        screen.queryByRole("button", { name: "Record memory" }),
      ).toBeNull();
      for (const name of [
        /Current service: Memory service/,
        /Current memory space: Original space/,
      ]) {
        expect(
          screen.getByRole<HTMLButtonElement>("button", { name }).disabled,
        ).toBe(true);
      }
      expect(globalThis.localStorage.getItem("active-connection-id")).toBe(
        original.active!.connectionId,
      );
      expect(screen.queryByText("Connected to Other service")).toBeNull();
    }
    expectProtectedOriginalSpace();
    await act(async () => check.resolve(checked));
    expect(desktopApi.selectScope).toHaveBeenCalledWith(2, "other-space");
    expectProtectedOriginalSpace();

    await act(async () => {
      selection.resolve(
        result === "confirmed"
          ? selected
          : { ...selected, active: { ...original.active!, generation: 3 } },
      );
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("Updating connection state…")).toBeNull();
    expect(
      await screen.findByRole("button", { name: "Record memory" }),
    ).toBeTruthy();
    if (result === "confirmed") {
      expect(
        screen.getByRole("button", {
          name: /Current memory space: Other space/,
        }),
      ).toBeTruthy();
      expect(
        await screen.findByText("Connected to Other service"),
      ).toBeTruthy();
    } else {
      expect(
        screen.getByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
      expect(screen.getByRole("alert").textContent).toContain(
        "Connection failed",
      );
      expect(screen.queryByText("Connected to Other service")).toBeNull();
    }
  },
);

test.each(["retry", "dismiss"] as const)(
  "recovers a dismissed connection failure from the Memories guide (%s)",
  async (action) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const initial = qualifiedMemoryState();
    const caPem =
      action === "dismiss"
        ? "-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----"
        : null;
    const connected = {
      ...initial,
      profiles: initial.profiles.map((profile) =>
        caPem
          ? { ...profile, endpoint: "https://memory.example.com", caPem }
          : profile,
      ),
    };
    const disconnected = {
      ...connected,
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
    };
    const saved = { ...connected, active: null };
    const provisional = {
      ...connected,
      generation: 2,
      active: { ...connected.active!, generation: 2, scope: null },
    };
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce(provisional);
    const save = deferredState();
    const retriedProfile = { ...connected.profiles[0], revision: 2 };
    const checked = {
      ...provisional,
      generation: 3,
      profiles: [retriedProfile],
      active: {
        ...provisional.active,
        generation: 3,
        report: { ...provisional.active.report, revision: 2 },
      },
    };
    const scope = connected.active!.scope!;
    vi.mocked(desktopApi.save)
      .mockReturnValueOnce(save.promise)
      .mockResolvedValueOnce({ ...saved, profiles: [retriedProfile] });
    vi.mocked(desktopApi.check)
      .mockResolvedValueOnce(provisional)
      .mockResolvedValueOnce(checked);
    vi.mocked(desktopApi.defaultScope)
      .mockRejectedValueOnce({ code: "network" })
      .mockResolvedValueOnce(scope);
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
      ...checked,
      active: { ...checked.active, scope },
    });

    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Memories" }));
    const trigger = await screen.findByRole("button", {
      name: "Connect service",
    });
    await user.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "Connect service" });
    if (caPem) {
      fireEvent.change(within(dialog).getByLabelText("Server address"), {
        target: { value: connected.profiles[0].endpoint },
      });
      await user.click(
        within(dialog).getByRole("button", { name: "Advanced settings" }),
      );
      fireEvent.change(
        within(dialog).getByLabelText("CA certificate (PEM, optional)"),
        {
          target: { value: caPem },
        },
      );
    }
    await submitQuickConnect(user, dialog, "Memory service");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Connect service" })).toBe(
      trigger,
    );
    expect(document.activeElement).toBe(trigger);
    expect(
      screen.getByRole("heading", { name: "No accessible memory spaces" }),
    ).toBeTruthy();

    await user.click(trigger);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(desktopApi.save).toHaveBeenCalledTimes(1);
    await act(async () => save.resolve(saved));
    const failure = await screen.findByRole("alert");
    expect(failure.textContent).toContain("Unable to reach the Server.");
    expect(
      screen.queryByRole("button", { name: /Current service:/ }),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Connect service" })).toBe(
      trigger,
    );
    expect(document.activeElement).toBe(trigger);
    expect(screen.queryByRole("dialog")).toBeNull();
    if (action === "retry") {
      await user.click(screen.getByRole("button", { name: "Settings" }));
      await user.click(
        within(screen.getByRole("alert")).getByRole("button", {
          name: "Retry connection",
        }),
      );
    } else {
      await user.click(
        within(failure).getByRole("button", { name: "Dismiss error" }),
      );
      expect(screen.queryByRole("alert")).toBeNull();
      await user.click(screen.getByRole("button", { name: "Settings" }));
      expect(screen.queryByRole("alert")).toBeNull();
      await user.click(screen.getByRole("button", { name: "Memories" }));
      await user.click(screen.getByRole("button", { name: "Connect service" }));
    }
    const retry = screen.getByRole("dialog", { name: "Connect service" });
    expect(
      (within(retry).getByLabelText("Connection name") as HTMLInputElement)
        .value,
    ).toBe("Memory service");
    expect(
      (within(retry).getByLabelText("Credential") as HTMLInputElement).value,
    ).toBe("");
    const address = within(retry).getByLabelText("Server address");
    const submit = within(retry).getByRole("button", {
      name: "Confirm and connect",
    });
    if (action === "retry") {
      await user.clear(address);
      await user.type(address, "https://elsewhere.example.com");
      await user.click(submit);
      expect(within(retry).getByText("Enter a credential")).toBeTruthy();
      expect(desktopApi.save).toHaveBeenCalledTimes(1);
      await user.clear(address);
      await user.type(address, connected.profiles[0].endpoint);
    }
    await user.click(submit);
    expect(desktopApi.save).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        id: connected.profiles[0].id,
        revision: 1,
        name: "Memory service",
        caPem,
        keepCredential: true,
        credential: null,
      }),
    );
    expect(await screen.findByText("Connected to Memory service")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test.each(["Escape", "Close memory entry", "Cancel"] as const)(
  "confirms before discarding a Memory draft via %s",
  async (dismissMethod) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    vi.mocked(desktopApi.state).mockResolvedValueOnce(connectedMemoryState());
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Memories" }));
    const trigger = await screen.findByRole("button", {
      name: "Record memory",
    });
    await enterMemory(user, "Keep this draft");
    const editor = screen.getByRole("dialog", { name: "Record a new memory" });
    const draft = within(editor).getByRole<HTMLTextAreaElement>("textbox", {
      name: "Memory content",
    });

    async function dismiss() {
      if (dismissMethod === "Escape") await user.keyboard("{Escape}");
      else
        await user.click(
          within(editor).getByRole("button", { name: dismissMethod }),
        );
    }

    await dismiss();
    expect(await screen.findByText("Discard unsaved input?")).toBeTruthy();
    await answerConfirmation(user, false);
    expect(screen.getByRole("dialog", { name: "Record a new memory" })).toBe(
      editor,
    );
    expect(draft.value).toBe("Keep this draft");
    await dismiss();
    await answerConfirmation(user, true);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    expect(desktopApi.remember).not.toHaveBeenCalled();
    await user.click(trigger);
    expect(
      screen.getByRole<HTMLTextAreaElement>("textbox", {
        name: "Memory content",
      }).value,
    ).toBe("");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

const tlsFailure = { code: "tls", requestId: null, dispatched: true } as const;

test.each([
  {
    scenario: "HTTPS retry with a liveness TLS failure",
    tlsReport: { liveness: { value: null, error: tlsFailure } },
  },
  {
    scenario: "HTTPS retry with a discovery TLS failure",
    tlsReport: {
      discovery: {
        status: "unavailable",
        server: null,
        error: tlsFailure,
        reason: "discovery_unavailable",
        operations: {},
      },
    },
  },
  {
    scenario: "HTTPS retry with a connection identity TLS failure",
    tlsReport: {
      discovery: {
        status: "denied",
        server: null,
        error: { ...tlsFailure, code: "forbidden" },
        reason: "discovery_denied",
        operations: {},
      },
      connectionIdentity: { value: null, error: tlsFailure },
    },
  },
  { scenario: "HTTP retry", tlsReport: null },
] as const)(
  "keeps rejected CA input for correction and submits the right trust settings on $scenario",
  async ({ tlsReport }) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    connected.compatibilityProfiles = [
      {
        id: "qualified",
        serverCommit: "fixture",
        contractSha256,
        artifactSha256: "fixture",
        operations: [],
      },
    ];
    const disconnected = {
      ...connected,
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
    };
    const httpsEndpoint = "https://memory.example.com";
    const retryEndpoint = tlsReport ? httpsEndpoint : "http://127.0.0.1:8000";
    const certificate =
      "-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----";
    vi.mocked(desktopApi.state).mockResolvedValue(disconnected);
    vi.mocked(desktopApi.save)
      .mockRejectedValueOnce({ code: "invalid_certificate" })
      .mockResolvedValue({ ...connected, active: null });
    if (tlsReport) {
      const active = connected.active!;
      const report = {
        ...active.report,
        compatibilityVerified: false,
        supportedOperations: [],
        ...tlsReport,
      };
      vi.mocked(desktopApi.check).mockResolvedValueOnce({
        ...connected,
        reports: [report],
        active: { ...active, scope: null, report },
      });
    }
    vi.mocked(desktopApi.check).mockResolvedValueOnce(connected);
    vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(
      connected.active!.scope!,
    );
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(connected);
    const user = userEvent.setup();
    render(<App />);
    await user.click(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    );
    const dialog = within(
      screen.getByRole("dialog", { name: "Connect service" }),
    );
    const address = dialog.getByLabelText("Server address");
    expect(
      dialog.queryByRole("button", { name: "Advanced settings" }),
    ).toBeNull();
    await user.type(dialog.getByLabelText("Connection name"), "Memory service");
    fireEvent.change(address, { target: { value: httpsEndpoint } });
    await user.type(dialog.getByLabelText("Credential"), "fixture-token");
    const advanced = dialog.getByRole("button", { name: "Advanced settings" });
    expect(advanced.getAttribute("aria-expanded")).toBe("false");
    expect(
      dialog.queryByRole("textbox", { name: "CA certificate (PEM, optional)" }),
    ).toBeNull();
    await user.click(advanced);
    const caField = dialog.getByRole<HTMLTextAreaElement>("textbox", {
      name: "CA certificate (PEM, optional)",
    });
    await user.type(caField, "invalid certificate");
    await user.click(advanced);
    const connect = dialog.getByRole("button", { name: "Confirm and connect" });
    await user.click(connect);

    expect(desktopApi.save).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ caPem: "invalid certificate" }),
    );
    expect(desktopApi.check).not.toHaveBeenCalled();
    expect(await dialog.findByRole("alert")).toHaveProperty(
      "textContent",
      "The CA certificate is invalid or contains a private key.",
    );
    expect(advanced.getAttribute("aria-expanded")).toBe("true");
    expect(caField.getAttribute("aria-invalid")).toBe("true");
    expect(caField.value).toBe("invalid certificate");
    await waitFor(() => expect(document.activeElement).toBe(caField));

    fireEvent.change(caField, { target: { value: certificate } });
    if (!tlsReport) {
      fireEvent.change(address, { target: { value: retryEndpoint } });
      expect(
        dialog.queryByRole("button", { name: "Advanced settings" }),
      ).toBeNull();
    }
    await user.click(connect);

    expect(desktopApi.save).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        endpoint: retryEndpoint,
        caPem: tlsReport ? certificate : null,
      }),
    );
    expect(desktopApi.check).toHaveBeenCalledWith("memory-service", true);
    if (tlsReport) {
      expect(
        await dialog.findByText("Certificate or hostname verification failed."),
      ).toBeTruthy();
      expect(desktopApi.defaultScope).not.toHaveBeenCalled();
      expect(caField.value).toBe(certificate);
      await user.clear(caField);
      await user.click(connect);
      expect(desktopApi.save).toHaveBeenNthCalledWith(
        3,
        expect.objectContaining({
          id: "memory-service",
          revision: 1,
          caPem: null,
        }),
      );
    }
    expect(
      await screen.findByRole("button", {
        name: /Current memory space: Original space/,
      }),
    ).toBeTruthy();
  },
);

test("closing the existing-service dialog restores focus without scrolling the page", async () => {
  const user = userEvent.setup();
  const connected = connectedMemoryState();
  vi.mocked(desktopApi.state).mockResolvedValueOnce(connected);
  render(<App />);
  await user.click(screen.getByRole("button", { name: "服务与 Agent" }));
  const trigger = await screen.findByRole("button", { name: "连接已有服务" });
  trigger.focus();
  fireEvent.click(trigger);
  const focus = vi.spyOn(trigger, "focus");
  await user.click(
    within(
      screen.getByRole("dialog", { name: "连接已有 PowerContext 服务" }),
    ).getByRole("button", { name: "取消" }),
  );
  expect(focus).toHaveBeenLastCalledWith({ preventScroll: true });
  focus.mockRestore();
});

function homeStatistics(scopeId: string): ExactScopeStatistics {
  const period = {
    preset: "30d",
    start_date: "2026-11-01",
    end_date: "2026-11-30",
    timezone: "UTC",
  } as const;
  const scopeIds = [scopeId];
  const modelUsage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  return {
    selection: { mode: "exact", scope_ids: scopeIds },
    scope_ids: scopeIds,
    as_of: "2026-11-30T00:00:00Z",
    inventory: {
      sources: { total: 0, memory_processed: 0, memory_pending: 0 },
      artifacts: { total: 12, by_family: [] },
      candidates: {
        total: 0,
        pending: 0,
        approved: 0,
        rejected: 0,
        by_family: [],
      },
      memory: { entries: { total: 12, active: 12, inactive: 0, by_kind: [] } },
    },
    usage: {
      period,
      totals: { generation: modelUsage, embedding: modelUsage },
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

async function selectOtherSpace(
  user: ReturnType<typeof userEvent.setup>,
  connected: DesktopState,
) {
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [
      connected.active!.scope!,
      {
        ...connected.active!.scope!,
        scope_id: "other-space",
        title: "Other space",
      },
    ],
  });
  await user.click(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  );
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Other space/ }),
  );
}

test.each([
  "statistics read",
  "Retry read",
  "space switch",
  "space list",
] as const)(
  "clears the replaced Server's context after a failed %s",
  async (action) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const active = connected.active!;
    active.report.supportedOperations.push("get_stats", "list_scopes");
    const disconnected = {
      ...connected,
      generation: action === "Retry read" ? 3 : 2,
      active: null,
      reports: [],
    };
    const stale = {
      code: "stale_context",
      requestId: null,
      dispatched: false,
    };
    let nativeState: DesktopState = connected;
    async function rejectReplacedConnection(): Promise<never> {
      nativeState = disconnected;
      throw stale;
    }
    vi.mocked(desktopApi.state).mockImplementation(async () => nativeState);
    if (action === "statistics read") {
      vi.mocked(desktopApi.stats).mockImplementationOnce(
        rejectReplacedConnection,
      );
    } else if (action === "Retry read") {
      vi.mocked(desktopApi.stats).mockImplementationOnce(async () => {
        nativeState = {
          ...disconnected,
          generation: 2,
          retryGeneration: active.generation,
        };
        throw { code: "server" };
      });
      vi.mocked(desktopApi.retryConnection).mockImplementationOnce(
        rejectReplacedConnection,
      );
    } else {
      vi.mocked(desktopApi.stats).mockImplementation(async () => {
        if (!nativeState.active) throw stale;
        return homeStatistics(active.scope!.scope_id);
      });
      if (action === "space list") {
        vi.mocked(desktopApi.scopes).mockImplementationOnce(
          rejectReplacedConnection,
        );
      } else {
        vi.mocked(desktopApi.selectScope).mockImplementationOnce(
          rejectReplacedConnection,
        );
      }
    }

    const user = userEvent.setup();
    render(<App />);
    if (action === "Retry read") {
      await user.click(
        await screen.findByRole("button", { name: "Retry read" }),
      );
    } else if (action === "space switch") {
      expect(await screen.findByText("12")).toBeTruthy();
      await selectOtherSpace(user, connected);
    } else if (action === "space list") {
      expect(await screen.findByText("12")).toBeTruthy();
      await user.click(
        screen.getByRole("button", {
          name: "Current memory space: Original space",
        }),
      );
    }

    await screen.findByRole("heading", {
      name: "Do you already have a service?",
    });
    if (action === "Retry read") {
      expect(
        screen.getByText(
          "The connection or scope changed. Try the operation again.",
        ),
      ).toBeTruthy();
    }
    expect(
      screen.queryByRole("button", {
        name: "Current memory space: Original space",
      }),
    ).toBeNull();
    expect(screen.queryByText("12")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry read" })).toBeNull();
    expect(globalThis.localStorage.getItem("active-connection-id")).toBeNull();
    expect(globalThis.localStorage.getItem("active-scope-id")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    await user.click(
      await screen.findByRole("button", { name: "More actions" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Use this connection" }),
    ).toBeTruthy();
    expect(desktopApi.check).not.toHaveBeenCalled();
  },
);

test("keeps the current space and its statistics when the target space denies access", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats", "list_scopes");
  vi.mocked(desktopApi.state).mockResolvedValue(connected);
  vi.mocked(desktopApi.stats).mockResolvedValue(
    homeStatistics(active.scope!.scope_id),
  );
  vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
    code: "forbidden",
    requestId: null,
    dispatched: true,
  });

  const user = userEvent.setup();
  render(<App />);
  expect(await screen.findByText("12")).toBeTruthy();
  await selectOtherSpace(user, connected);

  expect(
    await screen.findByText("This identity cannot perform this operation."),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(screen.getByText("12")).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    active.generation,
    "other-space",
  );
});

test.each([
  "statistics read",
  "space switch",
  "space switch with statistics pending",
] as const)(
  "Retry read restores the original space after a transient %s failure",
  async (action) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const active = connected.active!;
    active.report.supportedOperations.push("get_stats", "list_scopes");
    const restored = {
      ...connected,
      generation: 3,
      active: { ...active, generation: 3 },
    };
    const interrupted = {
      ...connected,
      generation: 2,
      active: null,
      reports: [],
      retryGeneration: active.generation,
    };
    const unavailable = { code: "server", requestId: null, dispatched: false };
    let nativeState: DesktopState = connected;
    vi.mocked(desktopApi.state).mockImplementation(async () => nativeState);
    vi.mocked(desktopApi.retryConnection)
      .mockRejectedValueOnce(unavailable)
      .mockImplementationOnce(async () => {
        nativeState = restored;
        return restored;
      });
    async function interruptConnection(): Promise<never> {
      nativeState = interrupted;
      throw unavailable;
    }
    vi.mocked(desktopApi.stats).mockImplementation(async (generation) => {
      if (generation !== nativeState.active?.generation)
        throw { code: "not_connected" };
      return homeStatistics(active.scope!.scope_id);
    });
    if (action === "statistics read") {
      vi.mocked(desktopApi.stats).mockImplementationOnce(interruptConnection);
    } else {
      vi.mocked(desktopApi.selectScope).mockImplementationOnce(
        interruptConnection,
      );
    }

    if (action === "space switch with statistics pending") {
      vi.mocked(desktopApi.stats).mockImplementationOnce(
        () => new Promise<ExactScopeStatistics>(() => {}),
      );
    }

    const user = userEvent.setup();
    render(<App />);
    if (action !== "statistics read") {
      await screen.findByText(
        action === "space switch" ? "12" : "Loading statistics for this Scope…",
      );
      await selectOtherSpace(user, connected);
    }
    await screen.findByText(
      "The connection was interrupted. Retry to return to your space.",
    );
    expect(
      screen.queryByText("The Server cannot complete this request right now."),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Manage connections" }),
    ).toBeNull();
    expect(screen.queryByText("12")).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: "Current memory space: Original space",
      }),
    ).toBeNull();
    await user.click(await screen.findByRole("button", { name: "Retry read" }));
    expect(desktopApi.retryConnection).toHaveBeenCalledWith(active.generation);
    expect(
      await screen.findAllByText(
        "The Server cannot complete this request right now.",
      ),
    ).toHaveLength(1);
    await user.click(await screen.findByRole("button", { name: "Retry read" }));

    expect(await screen.findByText("12")).toBeTruthy();
    expect(screen.getByText("Original space")).toBeTruthy();
    expect(
      screen.queryByText("The Server cannot complete this request right now."),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry read" })).toBeNull();
    expect(desktopApi.retryConnection).toHaveBeenLastCalledWith(
      active.generation,
    );
    expect(desktopApi.stats).toHaveBeenLastCalledWith(
      restored.generation,
      "30d",
    );
    expect(desktopApi.check).not.toHaveBeenCalled();
  },
);

test("lets the user pick another space after retry restores only the verified service", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats", "list_scopes");
  active.report.connectionIdentity = {
    value: {
      server_id: "fixture-server",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { id: "fixture-user", type: "user" },
    },
    error: null,
  };
  const other = {
    ...active.scope!,
    scope_id: "other-space",
    title: "Other space",
  };
  const restored = {
    ...connected,
    generation: 3,
    active: { ...active, generation: 3, scope: null },
  };
  vi.mocked(desktopApi.state).mockResolvedValue({
    ...connected,
    generation: 2,
    active: null,
    reports: [],
    retryGeneration: active.generation,
  });
  vi.mocked(desktopApi.retryConnection).mockResolvedValue(restored);
  vi.mocked(desktopApi.scopes).mockResolvedValue({ items: [other] });
  vi.mocked(desktopApi.selectScope).mockResolvedValue({
    ...connected,
    generation: 4,
    active: { ...active, generation: 4, scope: other },
  });
  vi.mocked(desktopApi.stats).mockResolvedValue(homeStatistics(other.scope_id));

  const user = userEvent.setup();
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Retry read" }));

  expect(
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: /^Current service: Memory service/ }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeNull();
  await user.click(
    screen.getByRole("button", { name: "Select a memory space" }),
  );
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Other space/ }),
  );

  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Other space",
    }),
  ).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledWith(3, other.scope_id);
  expect(desktopApi.check).not.toHaveBeenCalled();
});

test.each([false, true])(
  "reconciles a Memories retry on Home (newer Home recovery: %s)",
  async (homeRecovered) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const active = connected.active!;
    active.report.supportedOperations.push("get_stats", "list_scopes");
    vi.mocked(desktopApi.state).mockResolvedValue({
      ...connected,
      generation: 2,
      active: null,
      reports: [],
      retryGeneration: active.generation,
    });
    const memoriesRetry = deferredState();
    vi.mocked(desktopApi.retryConnection)
      .mockReturnValueOnce(memoriesRetry.promise)
      .mockResolvedValueOnce({
        ...connected,
        generation: 4,
        active: { ...active, generation: 4, scope: null },
      });
    vi.mocked(desktopApi.stats).mockResolvedValue(
      homeStatistics(active.scope!.scope_id),
    );
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Memories" }));
    await user.click(await screen.findByRole("button", { name: "Retry read" }));
    await user.click(screen.getByRole("button", { name: "Home" }));
    if (homeRecovered) {
      await user.click(screen.getByRole("button", { name: "Retry read" }));
      await screen.findByRole("heading", { name: "Choose a memory space" });
    }
    await act(async () => {
      memoriesRetry.resolve({
        ...connected,
        generation: 3,
        active: { ...active, generation: 3 },
      });
    });
    if (homeRecovered) {
      expect(
        screen.getByRole("heading", { name: "Choose a memory space" }),
      ).toBeTruthy();
    } else {
      expect(await screen.findByText("12")).toBeTruthy();
    }
    expect(screen.queryByRole("button", { name: "Retry read" })).toBeNull();
  },
);

test("recovers an interrupted connection from Memories and surfaces permanent invalidation", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats", "list_scopes");
  const interrupted = {
    ...connected,
    generation: 2,
    active: null,
    reports: [],
    retryGeneration: active.generation,
  };
  const disconnected = {
    ...connected,
    generation: 3,
    active: null,
    reports: [],
  };
  let nativeState: DesktopState = interrupted;
  vi.mocked(desktopApi.state).mockImplementation(async () => nativeState);
  vi.mocked(desktopApi.retryConnection)
    .mockRejectedValueOnce({
      code: "server",
      requestId: null,
      dispatched: false,
    })
    .mockImplementationOnce(async () => {
      nativeState = disconnected;
      throw { code: "stale_context", requestId: null, dispatched: false };
    });

  const user = userEvent.setup();
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Memories" }));

  expect(
    await screen.findByText(
      "The connection was interrupted. Retry to return to your space.",
    ),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "No accessible memory spaces" }),
  ).toBeNull();

  await user.click(screen.getByRole("button", { name: "Retry read" }));
  expect(
    await screen.findAllByText(
      "The Server cannot complete this request right now.",
    ),
  ).toHaveLength(1);
  expect(
    screen.queryByRole("button", { name: "Manage connections" }),
  ).toBeNull();

  await user.click(screen.getByRole("button", { name: "Retry read" }));
  expect(
    await screen.findByRole("heading", { name: "No accessible memory spaces" }),
  ).toBeTruthy();
  expect(
    screen.getByText(
      "The connection or scope changed. Try the operation again.",
    ),
  ).toBeTruthy();
  expect(desktopApi.check).not.toHaveBeenCalled();
});

test("uses the native retry handle when Home starts during an outage", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  globalThis.localStorage.setItem("active-connection-id", active.connectionId);
  globalThis.localStorage.setItem("active-scope-id", active.scope!.scope_id);
  vi.mocked(desktopApi.state).mockResolvedValue({
    ...connected,
    active: null,
    generation: 2,
    reports: [],
    retryGeneration: active.generation,
  });
  vi.mocked(desktopApi.retryConnection).mockRejectedValueOnce({
    code: "server",
  });

  const user = userEvent.setup();
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Retry read" }));

  expect(desktopApi.retryConnection).toHaveBeenCalledWith(active.generation);
  expect(desktopApi.check).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
});

test("offers a connection action when a saved service is unavailable at startup", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const saved = connectedMemoryState();
  const active = saved.active!;
  const report = {
    ...active.report,
    liveness: {
      value: null,
      error: { code: "network" as const, requestId: null, dispatched: false },
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  globalThis.localStorage.setItem("active-connection-id", active.connectionId);
  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...saved,
    generation: 0,
    reports: [],
    active: null,
  });
  vi.mocked(desktopApi.check).mockResolvedValueOnce({
    ...saved,
    reports: [report],
    active: { ...active, report, scope: null },
  });

  const user = userEvent.setup();
  render(<App />);

  await user.click(
    await screen.findByRole("button", { name: /Connect an existing service/ }),
  );
  expect(screen.getByRole("dialog", { name: "Connect service" })).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "Choose a memory space" }),
  ).toBeNull();
});

test.each(["available", "temporarily unavailable"] as const)(
  "can replace an expired session-only credential at startup when refreshed state is %s",
  async (refresh) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const active = connected.active!;
    const scope = active.scope!;
    const original = {
      ...connected.profiles[0],
      compatibility: "qualified",
      credentialState: "missing" as const,
    };
    const saved: DesktopState = {
      ...connected,
      generation: 0,
      active: null,
      profiles: [original],
      reports: [],
      compatibilityProfiles: [
        {
          id: "qualified",
          serverCommit: "fixture",
          contractSha256,
          artifactSha256: "fixture",
          operations: [],
        },
      ],
    };
    const profile =
      refresh === "available"
        ? { ...original, revision: 2, name: "Updated memory service" }
        : original;
    const edited = {
      ...saved,
      generation: 2,
      profiles: [
        {
          ...profile,
          revision: profile.revision + 1,
          credentialState: "session_only" as const,
        },
      ],
    };
    globalThis.localStorage.setItem("active-connection-id", original.id);
    globalThis.localStorage.setItem("active-scope-id", scope.scope_id);
    vi.mocked(desktopApi.state).mockResolvedValueOnce(saved);
    if (refresh === "available")
      vi.mocked(desktopApi.state).mockResolvedValueOnce({
        ...saved,
        generation: 1,
        profiles: [profile],
      });
    else vi.mocked(desktopApi.state).mockRejectedValueOnce({ code: "storage" });
    vi.mocked(desktopApi.save).mockResolvedValueOnce(edited);
    vi.mocked(desktopApi.check)
      .mockRejectedValueOnce({ code: "credential_missing" })
      .mockResolvedValueOnce({
        ...edited,
        generation: 3,
        reports: [active.report],
        active: { ...active, generation: 3, scope: null },
      });
    vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(scope);
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
      ...edited,
      generation: 4,
      reports: [active.report],
      active: { ...active, generation: 4 },
    });

    const user = userEvent.setup();
    render(<App />);
    expect(
      await screen.findByText(
        "Provide a credential again. Session-only credentials expire when Desktop exits.",
      ),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Reload local state" }),
    ).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Manage connections" }),
    );
    expect(await screen.findByText(profile.name)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit connection" }));
    const dialog = within(
      screen.getByRole("dialog", { name: "Edit connection" }),
    );
    await user.type(dialog.getByLabelText("Credential"), "replacement-fixture");
    await user.click(dialog.getByRole("button", { name: "Save" }));
    expect(desktopApi.save).toHaveBeenCalledWith(
      expect.objectContaining({
        id: profile.id,
        revision: profile.revision,
        compatibility: profile.compatibility,
        keepCredential: false,
        credential: { secret: "replacement-fixture", storage: "session_only" },
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(
      screen.getByRole("menuitem", { name: "Use this connection" }),
    );
    expect(
      await screen.findByRole("button", {
        name: "Current memory space: Original space",
      }),
    ).toBeTruthy();
  },
);

test("clears an invalidation error after reconnecting through Quick Connect", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats");
  connected.compatibilityProfiles = [
    {
      id: "qualified",
      serverCommit: "fixture",
      contractSha256,
      artifactSha256: "fixture",
      operations: [],
    },
  ];
  const disconnected = {
    ...connected,
    generation: 2,
    reports: [],
    active: null,
  };
  const replacement = {
    ...connected.profiles[0],
    id: "replacement-service",
    name: "Replacement service",
  };
  const saved = {
    ...disconnected,
    profiles: [...connected.profiles, replacement],
  };
  const report = { ...active.report, connectionId: replacement.id };
  const reconnected = {
    ...saved,
    generation: 3,
    reports: [report],
    active: { ...active, connectionId: replacement.id, generation: 3, report },
  };
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(connected)
    .mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.stats)
    .mockRejectedValueOnce({ code: "stale_context" })
    .mockResolvedValue(homeStatistics(active.scope!.scope_id));
  vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce({
    ...reconnected,
    active: { ...reconnected.active, scope: null },
  });
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(active.scope!);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(reconnected);

  const user = userEvent.setup();
  render(<App />);
  const staleMessage =
    "The connection or scope changed. Try the operation again.";
  expect(await screen.findByText(staleMessage)).toBeTruthy();
  await user.click(
    screen.getByRole("button", { name: /Connect an existing service/ }),
  );
  const dialog = within(
    screen.getByRole("dialog", { name: "Connect service" }),
  );
  await user.type(dialog.getByLabelText("Connection name"), replacement.name);
  await user.type(dialog.getByLabelText("Credential"), "fixture-token");
  await user.click(dialog.getByRole("button", { name: "Confirm and connect" }));

  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(screen.queryByText(staleMessage)).toBeNull();
});

function savedStartupContext() {
  const connected = connectedMemoryState();
  const active = connected.active!;
  const scope = active.scope!;
  active.report.supportedOperations.push("list_scopes");
  active.report.connectionIdentity = {
    value: {
      server_id: "fixture-server",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { id: "fixture-user", type: "user" },
    },
    error: null,
  };
  const saved = { ...connected, generation: 0, reports: [], active: null };
  const checked = { ...connected, active: { ...active, scope: null } };
  globalThis.localStorage.setItem("desktop-language", "en");
  globalThis.localStorage.setItem("active-connection-id", active.connectionId);
  vi.mocked(desktopApi.state).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  return { active, checked, connected, saved, scope };
}

test.each([
  "saved space",
  "default space lookup",
  "default space selection",
] as const)(
  "startup shows a connection action when native loses the session during %s",
  async (step) => {
    const { saved, scope } = savedStartupContext();
    const networkError = { code: "network" };
    if (step === "default space lookup") {
      vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce(networkError);
    } else {
      if (step === "saved space") {
        globalThis.localStorage.setItem("active-scope-id", scope.scope_id);
      } else {
        vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(scope);
      }
      vi.mocked(desktopApi.selectScope).mockRejectedValueOnce(networkError);
    }
    vi.mocked(desktopApi.state).mockResolvedValueOnce({
      ...saved,
      generation: 2,
    });

    const user = userEvent.setup();
    render(<App />);
    expect(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: /^Current service:/ }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Select a memory space" }),
    ).toBeNull();
    if (step === "saved space")
      expect(desktopApi.defaultScope).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(
      screen.getByRole("button", { name: "Connect service" }),
    ).toBeTruthy();
  },
);

test("startup uses the default when a missing saved space leaves the service active", async () => {
  const { active, checked, connected, scope } = savedStartupContext();
  globalThis.localStorage.setItem("active-scope-id", "removed-space");
  vi.mocked(desktopApi.state).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(scope);
  vi.mocked(desktopApi.selectScope)
    .mockRejectedValueOnce({ code: "not_found" })
    .mockResolvedValueOnce({
      ...connected,
      generation: 2,
      active: { ...active, generation: 2 },
    });

  render(<App />);
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenLastCalledWith(
    active.generation,
    scope.scope_id,
  );
});

test("startup keeps the space picker when only the default space is forbidden", async () => {
  const { active, checked, connected, scope } = savedStartupContext();
  vi.mocked(desktopApi.state).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce({
    ...scope,
    scope_id: "private-default",
  });
  vi.mocked(desktopApi.scopes).mockResolvedValueOnce({ items: [scope] });
  vi.mocked(desktopApi.selectScope)
    .mockRejectedValueOnce({ code: "forbidden" })
    .mockResolvedValueOnce({
      ...connected,
      generation: 2,
      active: { ...active, generation: 2 },
    });

  const user = userEvent.setup();
  render(<App />);
  expect(
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: "Current service: Memory service, Connection available",
    }),
  ).toBeTruthy();
  await user.click(
    screen.getByRole("button", { name: "Select a memory space" }),
  );
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Original space/ }),
  );
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
});

test("startup can reload when the native state read fails after a scope error", async () => {
  const { connected } = savedStartupContext();
  vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({ code: "network" });
  vi.mocked(desktopApi.state)
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce(connected);

  const user = userEvent.setup();
  render(<App />);
  const reload = await screen.findByRole("button", {
    name: "Reload local state",
  });
  expect(
    screen.queryByRole("button", { name: /^Current service:/ }),
  ).toBeNull();
  await user.click(reload);
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
});

test("restores a saved service directly into its default space", async () => {
  const profile = {
    id: "saved-service",
    revision: 1,
    name: "已保存服务",
    endpoint: "https://context.example.com",
    authentication: "bearer" as const,
    caPem: null,
    compatibility: null,
    credentialState: "stored" as const,
  };
  const report = {
    connectionId: profile.id,
    revision: 1,
    checkedAt: 1,
    liveness: { value: { status: "ok" as const }, error: null },
    readiness: {
      value: { status: "ready" as const, checks: {} },
      error: null,
    },
    identity: { value: null, error: null },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations: [],
  };
  const saved = {
    generation: 0,
    profiles: [profile],
    reports: [],
    active: null,
    compatibilityProfiles: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
  const checked = {
    ...saved,
    generation: 1,
    reports: [report],
    active: { connectionId: profile.id, generation: 1, report, scope: null },
  };
  const scope = {
    scope_id: "default-space",
    title: "默认空间",
    summary: "",
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
  const connected = { ...checked, active: { ...checked.active!, scope } };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(scope);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(connected);
  globalThis.localStorage.setItem("active-connection-id", profile.id);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "空间概览" })).toBeTruthy();
  expect(desktopApi.check).toHaveBeenCalledWith(profile.id, true);
  expect(desktopApi.defaultScope).toHaveBeenCalledWith(1);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(1, scope.scope_id);
  expect(screen.queryByText("开始使用 PowerContext")).toBeNull();
});
test("first run starts with a simple service decision while disconnected features remain unavailable", async () => {
  const user = userEvent.setup();
  render(<App />);
  expect(
    await screen.findByRole("heading", {
      name: "你已经有可用的 PowerContext 服务了吗?",
    }),
  ).toBeTruthy();
  expect(screen.queryByRole("progressbar")).toBeNull();
  const choices = screen.getAllByRole("button", {
    name: /没有服务|已有服务/,
  });
  expect(choices).toHaveLength(2);
  expect(choices[0].textContent).toContain("没有服务");
  expect(choices[1].textContent).toContain("已有服务");
  await user.click(screen.getByRole("button", { name: /没有服务/ }));
  expect(
    screen.getByRole("dialog", { name: "安装 PowerContext 服务" }),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "关闭弹窗" }));
  await user.click(screen.getByRole("button", { name: /已有服务/ }));
  expect(screen.getByRole("heading", { name: "连接服务" })).toBeTruthy();
  expect(
    (screen.getByRole("button", { name: "确认并连接" }) as HTMLButtonElement)
      .disabled,
  ).toBe(false);
  await user.click(screen.getByRole("button", { name: "确认并连接" }));
  expect(screen.getByText("请输入连接名称")).toBeTruthy();
  expect(screen.queryByText("请输入 Server 地址")).toBeNull();
  expect(screen.getByText("请输入凭据")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect((screen.getByLabelText("Server 地址") as HTMLInputElement).value).toBe(
    "http://127.0.0.1:8000",
  );
  await user.type(screen.getByLabelText("连接名称"), "本机服务");
  await user.click(screen.getByRole("button", { name: "确认并连接" }));
  expect(screen.queryByText("请输入 Server 地址")).toBeNull();
  expect(screen.getByText("请输入凭据")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "取消" }));
  await user.click(screen.getByRole("button", { name: "记忆" }));
  expect(
    screen.getByRole("heading", { name: "暂无可访问的记忆空间" }),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "安装服务" }));
  expect(
    screen.getByRole("dialog", { name: "安装 PowerContext 服务" }),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "关闭弹窗" }));
  expect(
    screen.getByRole("heading", { name: "暂无可访问的记忆空间" }),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "连接服务" }));
  expect(screen.getByRole("heading", { name: "连接服务" })).toBeTruthy();
});
test("appearance and language work while unavailable system settings stay disabled", async () => {
  const user = userEvent.setup();
  render(<App />);
  expect(screen.queryByRole("button", { name: "Agent" })).toBeNull();
  expect(screen.queryByText("服务待办")).toBeNull();
  await user.click(screen.getByRole("button", { name: "设置" }));
  expect(
    (screen.getByRole("switch", { name: "系统通知" }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  expect(
    (
      screen.getByRole("switch", {
        name: "登录时打开 Desktop",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(true);
  expect(screen.queryByText("检查更新")).toBeNull();
  expect(screen.queryByText("关于 PowerContext")).toBeNull();
  expect(screen.getByRole("combobox", { name: "语言" })).toBeTruthy();
  expect(screen.getByRole("combobox", { name: "外观" })).toBeTruthy();
  await user.click(screen.getByRole("switch", { name: "系统通知" }));
  await user.click(screen.getByRole("switch", { name: "登录时打开 Desktop" }));
  await user.selectOptions(
    screen.getByRole("combobox", { name: "外观" }),
    "dark",
  );
  await user.selectOptions(
    screen.getByRole("combobox", { name: "语言" }),
    "en",
  );
  expect(document.documentElement.dataset.theme).toBe("dark");
  expect(globalThis.localStorage.getItem("desktop-language")).toBe("en");
  expect(globalThis.localStorage.getItem("desktop-theme")).toBe("dark");
  expect(globalThis.localStorage.getItem("desktop-notifications-enabled")).toBe(
    "true",
  );
  expect(globalThis.localStorage.getItem("desktop-launch-at-login")).toBe(
    "true",
  );
  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "No accessible memory spaces" }),
  ).toBeTruthy();
});

test("restores the complete desktop preference model on a new app mount", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  globalThis.localStorage.setItem("desktop-theme", "dark");
  globalThis.localStorage.setItem("desktop-notifications-enabled", "false");
  globalThis.localStorage.setItem("desktop-launch-at-login", "false");
  const user = userEvent.setup();

  render(<App />);

  expect(document.documentElement.lang).toBe("en");
  expect(document.documentElement.dataset.theme).toBe("dark");
  await user.click(screen.getByRole("button", { name: "Settings" }));
  expect(
    (screen.getByRole("combobox", { name: "Language" }) as HTMLSelectElement)
      .value,
  ).toBe("en");
  expect(
    (screen.getByRole("combobox", { name: "Theme" }) as HTMLSelectElement)
      .value,
  ).toBe("dark");
  expect(
    screen
      .getByRole("switch", { name: "System notifications" })
      .getAttribute("aria-checked"),
  ).toBe("false");
  expect(
    screen
      .getByRole("switch", { name: "Open Desktop at login" })
      .getAttribute("aria-checked"),
  ).toBe("false");
});

test("disables ServiceAgentWorkspace actions while activateConnection is pending", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const disconnected = { ...connected, generation: 2, active: null };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  const check = deferredState();
  vi.mocked(desktopApi.check).mockReturnValueOnce(check.promise);
  vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(active.scope!);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
    ...connected,
    generation: 4,
    active: { ...active, generation: 4 },
  });
  const user = userEvent.setup();
  render(<App />);
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(await screen.findByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "More actions" })
      .disabled,
  ).toBe(true);

  await act(async () =>
    check.resolve({
      ...connected,
      generation: 3,
      active: { ...active, generation: 3, scope: null },
    }),
  );
  expect(
    await screen.findByRole("heading", { name: "Space overview" }),
  ).toBeTruthy();
});

test.each(["deleted", "edited"] as const)(
  "reconciles Quick Connect retryProfile when the saved profile is %s before retry",
  async (mutation) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = qualifiedMemoryState();
    const profile = connected.profiles[0];
    const disconnected = {
      ...connected,
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
    };
    const saved = { ...connected, generation: 1, active: null };
    const editedProfile = {
      ...profile,
      revision: 2,
      name: "Renamed service",
    };
    const editedState = {
      ...saved,
      generation: 3,
      profiles: [editedProfile],
    };
    const deletedState = {
      ...disconnected,
      generation: 3,
    };
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce({ ...saved, generation: 2 });
    const saveAttempt = deferredState();
    vi.mocked(desktopApi.save).mockReturnValueOnce(saveAttempt.promise);
    vi.mocked(desktopApi.check).mockRejectedValueOnce({ code: "network" });
    if (mutation === "deleted") {
      vi.mocked(desktopApi.remove).mockResolvedValueOnce(deletedState);
    } else {
      vi.mocked(desktopApi.save)
        .mockResolvedValueOnce(editedState)
        .mockResolvedValueOnce({ ...editedState, generation: 4 });
      vi.mocked(desktopApi.check).mockResolvedValueOnce({
        ...connected,
        generation: 5,
        profiles: [editedProfile],
        active: { ...connected.active!, generation: 5, scope: null },
      });
      vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(
        connected.active!.scope!,
      );
      vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
        ...connected,
        generation: 6,
        profiles: [editedProfile],
        active: { ...connected.active!, generation: 6 },
      });
    }

    const user = userEvent.setup();
    render(<App />);
    await user.click(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    );
    const quickDialog = screen.getByRole("dialog", {
      name: "Connect service",
    });
    await submitQuickConnect(user, quickDialog, profile.name);
    await user.keyboard("{Escape}");
    await act(async () => saveAttempt.resolve(saved));
    expect(await screen.findByRole("alert")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    await user.click(
      await screen.findByRole("button", { name: "More actions" }),
    );
    if (mutation === "deleted") {
      await user.click(
        await screen.findByRole("menuitem", { name: "Delete connection" }),
      );
      await user.click(
        within(screen.getByRole("alertdialog")).getByRole("button", {
          name: "Delete",
        }),
      );
      expect(desktopApi.remove).toHaveBeenCalledWith(profile.id, 1);
    } else {
      await user.click(
        await screen.findByRole("menuitem", { name: "Edit connection" }),
      );
      const editDialog = screen.getByRole("dialog", {
        name: "Edit connection",
      });
      const nameInput = within(editDialog).getByRole("textbox", {
        name: "Connection name",
      });
      await user.clear(nameInput);
      await user.type(nameInput, "Renamed service");
      await user.click(
        within(editDialog).getByRole("button", { name: "Save" }),
      );
      expect(desktopApi.save).toHaveBeenNthCalledWith(
        2,
        expect.objectContaining({
          id: profile.id,
          revision: 1,
          name: "Renamed service",
        }),
      );
    }

    await user.click(
      within(screen.getByRole("alert")).getByRole("button", {
        name: "Retry connection",
      }),
    );
    const retryDialog = screen.getByRole("dialog", {
      name: "Connect an existing PowerContext service",
    });
    const retryName = within(retryDialog).getByLabelText(
      "Connection name",
    ) as HTMLInputElement;
    if (mutation === "deleted") {
      expect(retryName.value).toBe("");
      await user.click(
        within(retryDialog).getByRole("button", {
          name: "Confirm and connect",
        }),
      );
      expect(
        within(retryDialog).getByText("Enter a connection name"),
      ).toBeTruthy();
      expect(within(retryDialog).getByText("Enter a credential")).toBeTruthy();
      expect(desktopApi.save).toHaveBeenCalledTimes(1);
    } else {
      expect(retryName.value).toBe("Renamed service");
      await user.click(
        within(retryDialog).getByRole("button", {
          name: "Confirm and connect",
        }),
      );
      expect(desktopApi.save).toHaveBeenNthCalledWith(
        3,
        expect.objectContaining({
          id: profile.id,
          revision: 2,
          name: "Renamed service",
          keepCredential: true,
          credential: null,
        }),
      );
      expect(
        await screen.findByText("Connected to Renamed service"),
      ).toBeTruthy();
    }
  },
);
