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
  WriteRecord,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { contractSha256 } from "../src/generated/operations";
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
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(connected)
      .mockResolvedValueOnce(
        code === "forbidden"
          ? connected
          : { ...connected, generation: 2, active: null },
      );
    vi.mocked(desktopApi.remember).mockResolvedValueOnce({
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
    });
    vi.mocked(desktopApi.atomicEntry).mockResolvedValueOnce({
      artifact: reference,
      kind: "note",
      text: "Exact private detail",
      source_refs: [{ source_type: "note", source_id: "Private source" }],
    });
    vi.mocked(desktopApi.search).mockRejectedValueOnce({ code });
    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <App />
      </TooltipProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Memories" }));
    await user.click(await enterMemory(user, "Private input"));
    expect(await screen.findByText("Exact private detail")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Cached private memory" }),
    ).toBeTruthy();

    const search = screen.getByRole("textbox", { name: "Search memories" });
    const panel = within(
      screen.getByRole("complementary", { name: "Memory details" }),
    );
    expect(panel.getByText("note · Private source")).toBeTruthy();
    await user.click(panel.getByRole("button", { name: "Revision details" }));
    expect(panel.getByText(reference.artifact_id)).toBeTruthy();

    await user.click(search);
    await user.paste("check access");
    if (code === "forbidden") {
      expect(
        await screen.findByText(/this identity cannot perform/i),
      ).toBeTruthy();
      await user.clear(search);
      expect(
        screen.getByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
    } else {
      expect(
        await screen.findByRole("heading", {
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

test("requires acknowledgement before resubmitting an uncertain save after navigation", async () => {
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
  await user.click(screen.getByRole("button", { name: "Home" }));
  await user.click(screen.getByRole("button", { name: "Memories" }));

  const recovered = screen.getByRole("textbox", {
    name: "Recover a memory submission",
  }) as HTMLTextAreaElement;
  expect(recovered.value).toBe("An uncertain save");
  expect(recovered.readOnly).toBe(true);
  expect(
    screen.getByText(
      /https:\/\/memory\.example\.com.*Original space \(original-space\)/,
    ),
  ).toBeTruthy();
  expect(screen.getByText("original-deployment")).toBeTruthy();
  expect((await enterMemory(user, "An uncertain save")).disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(
    screen.getByRole("button", { name: "I checked. Allow another submission" }),
  );
  expect((await enterMemory(user, "An uncertain save")).disabled).toBe(false);
  expect(desktopApi.remember).toHaveBeenCalledTimes(1);
});

test("reactivates a saved connection from Services after losing the active context", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  const disconnected = { ...connected, generation: 2, active: null };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.check).mockResolvedValueOnce({
    ...connected,
    generation: 3,
    active: { ...active, generation: 3, scope: null },
  });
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
    await user.selectOptions(
      within(dialog).getByRole("combobox", {
        name: "Verified compatibility profile",
      }),
      "qualified",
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
    await screen.findByRole("heading", { name: "Select a memory space" }),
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
    screen.getByRole("heading", { name: "Select a memory space" }),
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

test.each([
  ["success", "Home"],
  ["scopeless success", "Home"],
  ["scopeless success", "Services & Agents"],
  ["failure", "Home"],
] as const)(
  "keeps a submitted connection active after dismissal and presents its %s (from %s)",
  async (outcome, origin) => {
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
    } else if (outcome === "scopeless success") {
      vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
      vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
        code: "not_found",
      });
      vi.mocked(desktopApi.state).mockResolvedValueOnce(checked);
    } else {
      vi.mocked(desktopApi.check).mockRejectedValueOnce({ code: "network" });
      vi.mocked(desktopApi.state).mockResolvedValueOnce({
        ...saved,
        generation: 2,
      });
    }
    const user = userEvent.setup();
    render(<App />);
    const fromServices = origin === "Services & Agents";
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
    await user.selectOptions(
      within(dialog).getByRole("combobox", {
        name: "Verified compatibility profile",
      }),
      "qualified",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Confirm and connect" }),
    );
    expect(desktopApi.save).toHaveBeenCalledWith(
      expect.objectContaining({ caPem: null }),
    );
    expect(
      within(dialog).getByRole("button", { name: /Connecting/ }),
    ).toBeTruthy();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();

    if (fromServices) {
      await user.click(screen.getByRole("button", { name: "Home" }));
    }
    await user.click(
      screen.getByRole("button", {
        name:
          outcome === "scopeless success" ? "Services & Agents" : "Memories",
      }),
    );
    if (outcome === "scopeless success") {
      expect(
        screen.getByRole("heading", { name: "No available Services & Agents" }),
      ).toBeTruthy();
    }
    if (outcome === "success") {
      await user.click(screen.getByRole("button", { name: "Connect service" }));
      expect(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: /Connecting/,
        }),
      ).toBeTruthy();
      await user.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Close dialog",
        }),
      );
    }
    await act(async () => finishSave(saved));
    if (outcome === "success") {
      expect(
        await screen.findByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
      expect(screen.queryByRole("dialog")).toBeNull();
    } else if (outcome === "scopeless success") {
      expect(
        screen
          .getByRole("button", { name: "Services & Agents" })
          .getAttribute("aria-current"),
      ).toBe("page");
      expect(screen.getByText("Memory service")).toBeTruthy();
      expect(screen.queryByRole("dialog")).toBeNull();
    } else {
      expect(
        await screen.findByText("Unable to reach the Server."),
      ).toBeTruthy();
      await user.click(screen.getByRole("button", { name: "View connection" }));
      const reopened = screen.getByRole("dialog", { name: "Connect service" });
      expect(
        (within(reopened).getByLabelText("Connection name") as HTMLInputElement)
          .value,
      ).toBe("Memory service");
      expect(
        within(reopened).getByText("Unable to reach the Server."),
      ).toBeTruthy();
    }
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
    await user.selectOptions(
      dialog.getByRole("combobox", { name: "Verified compatibility profile" }),
      "qualified",
    );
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

test("Retry read restores Home in the same space after a service outage", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats");
  const restored = {
    ...connected,
    generation: 3,
    active: { ...active, generation: 3 },
  };
  const period = {
    preset: "30d",
    start_date: "2026-11-01",
    end_date: "2026-11-30",
    timezone: "UTC",
  } as const;
  const scopeIds = [active.scope!.scope_id];
  const modelUsage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  const statistics: ExactScopeStatistics = {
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
  vi.mocked(desktopApi.state).mockResolvedValueOnce(connected);
  vi.mocked(desktopApi.retryConnection).mockResolvedValueOnce(restored);
  vi.mocked(desktopApi.stats)
    .mockRejectedValueOnce({ code: "server" })
    .mockImplementationOnce(async (generation) => {
      if (generation !== restored.generation) throw { code: "not_connected" };
      return statistics;
    });

  render(<App />);
  await userEvent.click(
    await screen.findByRole("button", { name: "Retry read" }),
  );

  expect(await screen.findByText("12")).toBeTruthy();
  expect(screen.getByText("Original space")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry read" })).toBeNull();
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
