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
import { StrictMode } from "react";
import { App } from "../src/app/App";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  DesktopState,
  ExactScopeStatistics,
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
    disconnect: vi.fn(),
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
          name: "Confirm service connection",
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

test("editing a remote address requires a fresh credential, service check and space choice", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const profile = connected.profiles[0];
  const active = connected.active!;
  const editedProfile = {
    ...profile,
    endpoint: "https://replacement.example.com/api",
    revision: 2,
  };
  const edited = {
    ...connected,
    generation: 2,
    profiles: [editedProfile],
    active: null,
    reports: [],
  };
  const checked = {
    ...edited,
    generation: 3,
    active: {
      ...active,
      generation: 3,
      report: {
        ...active.report,
        revision: editedProfile.revision,
        supportedOperations: [
          ...active.report.supportedOperations,
          "list_scopes",
        ],
      },
      scope: null,
    },
  };
  let finishStartup: (state: DesktopState) => void = () => {};
  const lateStartup = new Promise<DesktopState>((resolve) => {
    finishStartup = resolve;
  });
  vi.mocked(desktopApi.state)
    .mockReturnValueOnce(lateStartup)
    .mockResolvedValueOnce(connected);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(edited);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [active.scope!],
  });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
    ...checked,
    generation: 4,
    active: { ...checked.active, generation: 4, scope: active.scope },
  });
  const user = userEvent.setup();
  render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
  await screen.findByRole("heading", { name: "Space overview" });
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Edit connection" }),
  );
  const dialog = screen.getByRole("dialog", { name: "Edit connection" });
  const address = within(dialog).getByLabelText("Service address");
  const save = within(dialog).getByRole("button", { name: "Save" });
  await user.clear(address);
  await user.click(save);
  expect(
    within(dialog).getByText(
      "The address is invalid or contains an unsupported path.",
    ),
  ).toBeTruthy();
  expect(desktopApi.save).not.toHaveBeenCalled();

  const credential = within(dialog).getByLabelText(
    "Credential",
  ) as HTMLInputElement;
  fireEvent.change(address, {
    target: { value: "https://first.example.com/api" },
  });
  await user.type(credential, "fixture-credential-for-first-address");
  await user.click(
    within(dialog).getByRole("button", { name: "Show credential" }),
  );
  fireEvent.change(address, {
    target: { value: "  HTTPS://FIRST.EXAMPLE.COM:443/api///  " },
  });
  expect(credential.value).toBe("fixture-credential-for-first-address");
  expect(credential.type).toBe("text");

  fireEvent.change(address, { target: { value: editedProfile.endpoint } });
  expect(credential.value).toBe("");
  expect(credential.type).toBe("password");
  await user.click(save);
  expect(
    within(dialog).getByText(
      "Enter the credential for the new service address.",
    ),
  ).toBeTruthy();
  expect(desktopApi.save).not.toHaveBeenCalled();

  const newCredential = "fixture-credential-for-new-address";
  await user.type(credential, newCredential);
  await user.click(save);
  expect(await screen.findByText(editedProfile.endpoint)).toBeTruthy();
  expect(desktopApi.save).toHaveBeenCalledWith(
    expect.objectContaining({
      id: profile.id,
      revision: profile.revision,
      endpoint: editedProfile.endpoint,
      keepCredential: false,
      credential: { secret: newCredential, storage: "persistent" },
    }),
  );
  await act(async () => finishStartup(connected));
  expect(screen.queryByText(profile.endpoint)).toBeNull();
  expect(desktopApi.check).not.toHaveBeenCalled();

  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );

  const picker = await screen.findByRole("button", {
    name: "Select a memory space",
  });
  expect(
    screen.getByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(desktopApi.check).toHaveBeenCalledWith(profile.id, true);
  expect(desktopApi.defaultScope).not.toHaveBeenCalled();
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();

  await user.click(picker);
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Original space/ }),
  );
  expect(
    await screen.findByRole("button", { name: "Record memory" }),
  ).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    3,
    active.scope!.scope_id,
  );
  expect(
    screen.queryByRole("heading", { name: "Choose a memory space" }),
  ).toBeNull();
});

test.each(["forbidden", "unavailable", "unqualified"] as const)(
  "a saved service supports exact space selection when listing is %s",
  async (listing) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    const profile = connected.profiles[0];
    const scope = {
      ...connected.active!.scope!,
      scope_id: " Team workspace 2026 ",
      title: "Authorized space",
    };
    const activation = {
      ...connected,
      generation: 2,
      active: {
        connectionId: profile.id,
        generation: 2,
        report: {
          ...connected.active!.report,
          connectionIdentity: {
            value: {
              server_id: "restricted-deployment",
              authentication: "authenticated" as const,
              access_mode: "enforced" as const,
              principal: { type: "user" as const, id: "restricted-user" },
            },
            error: null,
          },
          capabilities: {
            value: null,
            error: {
              code: "forbidden" as const,
              dispatched: true,
              requestId: null,
            },
          },
          supportedOperations: [
            ...connected.active!.report.supportedOperations,
            "get_scope",
            ...(listing === "unqualified" ? [] : ["list_scopes"]),
          ],
        },
        scope: null,
      },
    };
    const saved = { ...connected, reports: [], active: null };
    const selected = {
      ...activation,
      generation: 3,
      active: { ...activation.active, generation: 3, scope },
    };
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(saved)
      .mockResolvedValue(activation);
    vi.mocked(desktopApi.check).mockResolvedValueOnce(activation);
    vi.mocked(desktopApi.scopes).mockRejectedValue({
      code: listing === "forbidden" ? "forbidden" : "network",
    });
    vi.mocked(desktopApi.selectScope)
      .mockRejectedValueOnce({ code: "not_found" })
      .mockResolvedValueOnce(selected);

    const user = userEvent.setup();
    render(<App />);
    await user.click(
      await screen.findByRole("button", { name: "Manage connections" }),
    );
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(
      await screen.findByRole("menuitem", { name: "Use this connection" }),
    );
    const picker = await screen.findByRole("button", {
      name: "Select a memory space",
    });
    expect(desktopApi.check).toHaveBeenCalledWith(profile.id, true);
    expect(desktopApi.defaultScope).not.toHaveBeenCalled();
    expect(desktopApi.selectScope).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(
      screen.getByRole("heading", { name: "Choose a memory space" }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
    picker.focus();
    await user.keyboard("{Enter}");
    if (listing === "unqualified") {
      expect(desktopApi.scopes).not.toHaveBeenCalled();
    } else {
      expect(
        await screen.findByRole("menuitem", {
          name:
            listing === "forbidden"
              ? "This identity cannot perform this operation."
              : "Unable to reach the Server.",
        }),
      ).toBeTruthy();
    }
    const exactAction = await screen.findByRole("menuitem", {
      name: "Select space by ID",
    });
    await user.tab();
    expect(document.activeElement).toBe(exactAction);
    await user.keyboard("{Enter}");
    const dialog = await screen.findByRole("dialog", {
      name: "Select space by ID",
    });
    const input = within(dialog).getByRole("textbox", {
      name: "Space ID",
    }) as HTMLInputElement;
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe("");
    await user.keyboard("   {Enter}");
    expect(desktopApi.selectScope).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(document.activeElement).toBe(picker));
    await user.keyboard("{Enter}");
    await user.click(
      await screen.findByRole("menuitem", { name: "Select space by ID" }),
    );
    const reopened = screen.getByRole("dialog", { name: "Select space by ID" });
    const scopeInput = within(reopened).getByRole("textbox", {
      name: "Space ID",
    }) as HTMLInputElement;

    await user.type(scopeInput, "Missing workspace{Enter}");
    expect((await within(reopened).findByRole("alert")).textContent).toBe(
      "The target does not exist or is inaccessible.",
    );
    expect(scopeInput.value).toBe("Missing workspace");
    expect(desktopApi.selectScope).toHaveBeenCalledWith(2, "Missing workspace");
    expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();

    await user.clear(scopeInput);
    await user.type(scopeInput, `${scope.scope_id}{Enter}`);
    expect(
      await screen.findByRole("button", { name: "Record memory" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", {
        name: "Current memory space: Authorized space",
      }),
    ).toBeTruthy();
    expect(desktopApi.selectScope).toHaveBeenLastCalledWith(2, scope.scope_id);
  },
);

test("the exact space dialog stays open until its submitted selection finishes", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const original = connected.active!;
  const activation = {
    ...connected,
    active: {
      ...original,
      report: { ...original.report, supportedOperations: ["get_scope"] },
      scope: null,
    },
  };
  const selected = {
    ...activation,
    generation: 2,
    active: { ...activation.active, generation: 2, scope: original.scope },
  };
  let finishSelection!: (result: DesktopState) => void;
  const pending = new Promise<DesktopState>((resolve) => {
    finishSelection = resolve;
  });
  vi.mocked(desktopApi.state).mockResolvedValueOnce(activation);
  vi.mocked(desktopApi.selectScope).mockReturnValueOnce(pending);

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", { name: "Select a memory space" }),
  );
  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = screen.getByRole("dialog", { name: "Select space by ID" });
  await user.type(
    within(dialog).getByRole("textbox", { name: "Space ID" }),
    "original-space{Enter}",
  );
  expect(
    within(dialog).getByRole("button", { name: "Checking space…" }),
  ).toBeTruthy();

  const close = within(dialog).getByRole<HTMLButtonElement>("button", {
    name: "Close",
  });
  const cancel = within(dialog).getByRole<HTMLButtonElement>("button", {
    name: "Cancel",
  });
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog", { name: "Select space by ID" })).toBe(
    dialog,
  );
  expect(close.disabled).toBe(true);
  expect(cancel.disabled).toBe(true);
  await user.click(close);
  await user.click(cancel);
  expect(screen.getByRole("dialog", { name: "Select space by ID" })).toBe(
    dialog,
  );

  await act(async () => finishSelection(selected));
  expect(
    screen.queryByRole("dialog", { name: "Select space by ID" }),
  ).toBeNull();
  expect(
    screen.getByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
    1,
    "original-space",
  );
});

test("an exact space selection cannot be retried after native invalidates the connection", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const activation = {
    ...connected,
    active: {
      ...connected.active!,
      report: {
        ...connected.active!.report,
        supportedOperations: ["get_scope", "remember_memory"],
      },
      scope: null,
    },
  };
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(activation)
    .mockResolvedValueOnce({ ...activation, generation: 2, active: null });
  vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
    code: "stale_context",
  });
  const user = userEvent.setup();
  render(<App />);

  await user.click(
    await screen.findByRole("button", { name: "Select a memory space" }),
  );
  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  const dialog = screen.getByRole("dialog", { name: "Select space by ID" });
  const input = within(dialog).getByRole("textbox", { name: "Space ID" });
  await user.type(input, "old-target-space{Enter}");
  expect((await within(dialog).findByRole("alert")).textContent).toBe(
    "The connection or scope changed. Try the operation again.",
  );
  expect(
    (
      within(dialog).getByRole("button", {
        name: "Select space",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(true);
  await user.keyboard("{Enter}{Escape}");
  expect(
    await screen.findByRole("heading", { name: "Confirm service connection" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();
  expect(desktopApi.selectScope).toHaveBeenCalledTimes(1);
});

test("explains when the connected service does not offer space selection", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...connected,
    active: { ...connected.active!, scope: null },
  });
  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Space selection is unavailable",
  });
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();
  expect(
    screen.queryByRole("heading", { name: "Do you already have a service?" }),
  ).toBeNull();

  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "Space selection is unavailable" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Manage connections" }));
  expect(screen.getByRole("button", { name: "More actions" })).toBeTruthy();
});

test("shows connection failure and Retry instead of missing space picker after a refused QuickConnect", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const base = connectedMemoryState();
  base.compatibilityProfiles = [
    {
      id: "qualified",
      serverCommit: "fixture",
      contractSha256,
      artifactSha256: "fixture",
      operations: [],
    },
  ];
  const disconnected = {
    ...base,
    generation: 0,
    profiles: [],
    reports: [],
    active: null,
  };
  const saved = { ...base, generation: 1, active: null, reports: [] };
  const networkFailure = {
    code: "network" as const,
    status: null,
    requestId: null,
    dispatched: false,
  };
  const refusedReport = {
    ...base.active!.report,
    liveness: { value: null, error: networkFailure },
    connectionIdentity: { value: null, error: null },
    discovery: {
      status: "unavailable" as const,
      server: null,
      error: networkFailure,
      reason: null,
      operations: {},
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  const refusedActive = {
    ...saved,
    generation: 2,
    reports: [refusedReport],
    active: {
      ...base.active!,
      generation: 2,
      report: refusedReport,
      scope: null,
    },
  };
  const verifiedReport = {
    ...base.active!.report,
    connectionIdentity: {
      value: {
        server_id: "recovered-deployment",
        authentication: "authenticated" as const,
        access_mode: "enforced" as const,
        principal: { type: "user" as const, id: "user-1" },
      },
      error: null,
    },
    supportedOperations: ["get_scope", "list_scopes"],
  };
  const recoveredActive = {
    ...saved,
    generation: 3,
    reports: [verifiedReport],
    active: {
      ...base.active!,
      generation: 3,
      report: verifiedReport,
      scope: null,
    },
  };

  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(refusedActive)
    .mockResolvedValueOnce(refusedActive);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(refusedActive)
    .mockResolvedValueOnce(refusedActive)
    .mockResolvedValueOnce(recoveredActive);

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: /Connect an existing service/,
    }),
  );
  const dialog = screen.getByRole("dialog", { name: "Connect service" });
  await user.type(
    within(dialog).getByLabelText("Connection name"),
    "Memory service",
  );
  await user.type(within(dialog).getByLabelText("Credential"), "fixture-token");
  await user.selectOptions(
    within(dialog).getByRole("combobox", {
      name: "Verified compatibility profile",
    }),
    "qualified",
  );
  await user.click(
    within(dialog).getByRole("button", { name: "Confirm and connect" }),
  );

  // Dialog displays the real network failure rather than compatibility_unverified.
  expect(
    await within(dialog).findByText("Unable to reach the Server."),
  ).toBeTruthy();

  // Closing the dialog reveals the centered failure state with Retry, never the space-picker message.
  await user.click(
    within(dialog).getByRole("button", { name: "Close dialog" }),
  );
  expect(
    await screen.findByRole("heading", { name: "Connection failed" }),
  ).toBeTruthy();
  expect(
    screen.getByText("Memory service: Unable to reach the Server."),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "Space selection is unavailable" }),
  ).toBeNull();
  expect(
    screen.queryByText("This connection does not offer a space picker."),
  ).toBeNull();
  expect(
    screen.getByRole("button", { name: "Manage connections" }),
  ).toBeTruthy();

  // Memories page also keeps the connection failure state instead of misreporting space picker support.
  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    await screen.findByRole("heading", { name: "Connection failed" }),
  ).toBeTruthy();
  expect(
    screen.queryByText("This connection does not offer a space picker."),
  ).toBeNull();

  // Retrying while still unreachable keeps the centered failure without duplicate alert banners.
  await user.click(screen.getByRole("button", { name: "Home" }));
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(
    await screen.findByRole("heading", { name: "Connection failed" }),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();

  // Retrying after the service comes online verifies the connection and opens space selection.
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Select a memory space" }),
  ).toBeTruthy();
  expect(desktopApi.check).toHaveBeenCalledTimes(3);
  expect(desktopApi.check).toHaveBeenLastCalledWith("memory-service", true);
});

test("shows discovery failure and Retry instead of missing space picker for an incompatible target", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const base = connectedMemoryState();
  const incompatibleReport = {
    ...base.active!.report,
    discovery: {
      status: "incompatible" as const,
      reason: "product_mismatch" as const,
      server: null,
      error: null,
      operations: {},
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...base,
    reports: [incompatibleReport],
    active: { ...base.active!, report: incompatibleReport, scope: null },
  });

  render(<App />);
  expect(
    await screen.findByRole("heading", { name: "Connection failed" }),
  ).toBeTruthy();
  expect(
    screen.getByText(
      /Memory service: Server discovery is incompatible with this Desktop build/,
    ),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  expect(
    screen.queryByText("This connection does not offer a space picker."),
  ).toBeNull();
});

test("deleting a saved profile leaves no startup context to restore", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const profile = connected.profiles[0];
  const removed = {
    ...connected,
    generation: 2,
    profiles: [],
    active: null,
    reports: [],
  };
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(connected)
    .mockResolvedValueOnce(removed);
  vi.mocked(desktopApi.remove).mockResolvedValueOnce(removed);
  const user = userEvent.setup();
  const { unmount } = render(<App />);

  await screen.findByRole("heading", { name: "Space overview" });
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Delete connection" }),
  );
  const confirmation = screen.getByRole("alertdialog", {
    name: "Delete connection?",
  });
  await user.click(
    within(confirmation).getByRole("button", { name: "Delete" }),
  );
  expect(
    await screen.findByRole("heading", {
      name: "No available Services & Agents",
    }),
  ).toBeTruthy();
  expect(desktopApi.remove).toHaveBeenCalledWith(profile.id, profile.revision);
  expect(globalThis.localStorage.getItem("active-connection-id")).toBeNull();
  expect(globalThis.localStorage.getItem("active-scope-id")).toBeNull();
  unmount();

  render(<App />);
  await screen.findByRole("heading", {
    name: "Do you already have a service?",
  });
  expect(desktopApi.check).not.toHaveBeenCalled();
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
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
        name: "Confirm service connection",
      }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", {
        name: /Current memory space: Original space/,
      }),
    ).toBeNull();
  },
);

test.each(["success", "failure", "restricted"] as const)(
  "keeps a submitted connection active after dismissal and presents its %s",
  async (outcome) => {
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
      active: {
        ...connected.active!,
        generation: 2,
        scope: null,
        report: {
          ...connected.active!.report,
          supportedOperations: [
            "get_scope",
            "get_default_scope",
            "list_scopes",
          ],
        },
      },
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
    } else if (outcome === "restricted") {
      vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
      vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
        code: "forbidden",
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
    await user.click(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    );
    const dialog = screen.getByRole("dialog", { name: "Connect service" });
    await user.type(
      within(dialog).getByLabelText("Connection name"),
      "Memory service",
    );
    await user.type(
      within(dialog).getByLabelText("Credential"),
      "fixture-token",
    );
    if (outcome === "restricted") {
      const credential = within(dialog).getByLabelText(
        "Credential",
      ) as HTMLInputElement;
      fireEvent.change(within(dialog).getByLabelText("Server address"), {
        target: { value: "https://restricted.example.com" },
      });
      expect(credential.value).toBe("");
      await user.type(credential, "fixture-token-for-restricted-target");
    }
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

    await user.click(screen.getByRole("button", { name: "Memories" }));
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
    } else if (outcome === "restricted") {
      expect(
        await screen.findByRole("heading", { name: "Choose a memory space" }),
      ).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Select a memory space" }),
      ).toBeTruthy();
      expect(
        screen.queryByRole("button", { name: "View connection" }),
      ).toBeNull();
      expect(desktopApi.selectScope).not.toHaveBeenCalled();
      expect(desktopApi.save).toHaveBeenCalledWith(
        expect.objectContaining({
          endpoint: "https://restricted.example.com",
          credential: {
            secret: "fixture-token-for-restricted-target",
            storage: "persistent",
          },
        }),
      );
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

test("does not offer space selection when defaultScope clears the native activation", async () => {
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
  const saved = { ...connected, generation: 1, reports: [], active: null };
  const checked = {
    ...connected,
    generation: 2,
    active: {
      ...connected.active!,
      generation: 2,
      scope: null,
      report: {
        ...connected.active!.report,
        supportedOperations: ["get_scope", "get_default_scope", "list_scopes"],
      },
    },
  };
  const invalidated = {
    ...saved,
    generation: 3,
    active: null,
  };

  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(invalidated);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
    code: "forbidden",
  });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", {
      name: /Connect an existing service/,
    }),
  );
  const dialog = screen.getByRole("dialog", { name: "Connect service" });
  await user.type(
    within(dialog).getByLabelText("Connection name"),
    "Memory service",
  );
  await user.type(within(dialog).getByLabelText("Credential"), "fixture-token");
  await user.selectOptions(
    within(dialog).getByRole("combobox", {
      name: "Verified compatibility profile",
    }),
    "qualified",
  );
  await user.click(
    within(dialog).getByRole("button", { name: "Confirm and connect" }),
  );

  expect(
    await within(dialog).findByText(
      "This identity cannot perform this operation.",
    ),
  ).toBeTruthy();
  expect(desktopApi.state).toHaveBeenCalledTimes(2);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();

  await user.click(
    within(dialog).getByRole("button", { name: "Close dialog" }),
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(
    await screen.findByRole("heading", { name: "Confirm service connection" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "Choose a memory space" }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();
});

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
      await user.type(dialog.getByLabelText("Credential"), "fixture-token");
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

function verifiedStartupState(): DesktopState {
  const base = connectedMemoryState();
  const active = base.active!;
  const identity = {
    server_id: "original-deployment",
    authentication: "authenticated" as const,
    access_mode: "enforced" as const,
    principal: { type: "user" as const, id: "original-user" },
  };
  const report = {
    ...active.report,
    connectionIdentity: { value: identity, error: null },
    supportedOperations: [
      ...active.report.supportedOperations,
      "get_scope",
      "list_scopes",
    ],
  };
  return {
    ...base,
    reports: [report],
    active: { ...active, report },
  };
}

test("seamlessly restores the previous space across restart when service identity matches", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profile = original.profiles[0];
  const active = original.active!;
  const probed = {
    ...original,
    generation: 0,
    active: null,
    reports: [active.report],
  };
  const activated = {
    ...original,
    generation: 1,
    active: { ...active, generation: 1, scope: null },
  };
  const restored = {
    ...original,
    generation: 2,
    active: { ...active, generation: 2 },
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  expect(globalThis.localStorage.getItem("desktop-last-context-v1")).toContain(
    "original-deployment",
  );
  unmount();

  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...original,
    generation: 0,
    active: null,
    reports: [],
  });
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probed)
    .mockResolvedValueOnce(activated);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(restored);

  render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  expect(
    screen.getByRole("button", {
      name: /Current memory space: Original space/,
    }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "Confirm service connection" }),
  ).toBeNull();
  expect(desktopApi.check).toHaveBeenNthCalledWith(1, profile.id, false);
  expect(desktopApi.check).toHaveBeenNthCalledWith(2, profile.id, true);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    1,
    active.scope!.scope_id,
  );
});

test("offers retry when the previous service is temporarily unreachable and restores on recovery", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profile = original.profiles[0];
  const active = original.active!;
  const networkFailure = {
    code: "network" as const,
    status: null,
    requestId: null,
    dispatched: false,
  };
  const unreachableReport = {
    ...active.report,
    liveness: {
      value: null,
      error: networkFailure,
    },
    discovery: {
      status: "unavailable" as const,
      server: null,
      error: networkFailure,
      reason: "discovery_unavailable" as const,
      operations: {},
    },
    connectionIdentity: {
      value: null,
      error: {
        code: "compatibility_unverified" as const,
        status: null,
        requestId: null,
        dispatched: false,
      },
    },
    identity: {
      value: null,
      error: networkFailure,
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  const disconnected = {
    ...original,
    generation: 0,
    active: null,
    reports: [],
  };
  const probedUnreachable = {
    ...disconnected,
    reports: [unreachableReport],
  };
  const probedOk = {
    ...disconnected,
    reports: [active.report],
  };
  const activated = {
    ...original,
    generation: 1,
    active: { ...active, generation: 1, scope: null },
  };
  const restored = {
    ...original,
    generation: 2,
    active: { ...active, generation: 2 },
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedUnreachable)
    .mockResolvedValueOnce(probedOk)
    .mockResolvedValueOnce(activated);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(restored);

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Service temporarily unreachable",
  });
  expect(screen.getByText(/Could not reach Memory service/i)).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Manage connections" }),
  ).toBeTruthy();
  expect(
    globalThis.localStorage.getItem("desktop-last-context-v1"),
  ).not.toBeNull();
  expect(desktopApi.check).toHaveBeenCalledTimes(1);
  expect(desktopApi.check).toHaveBeenCalledWith(profile.id, false);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();

  await user.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("heading", { name: "Space overview" });
  expect(desktopApi.check).toHaveBeenNthCalledWith(2, profile.id, false);
  expect(desktopApi.check).toHaveBeenNthCalledWith(3, profile.id, true);
  expect(desktopApi.selectScope).toHaveBeenCalledWith(
    1,
    active.scope!.scope_id,
  );
});

test.each(["forbidden", "not_found"] as const)(
  "keeps the verified service active when startup space restore fails with %s",
  async (code) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const original = verifiedStartupState();
    const profile = original.profiles[0];
    const active = original.active!;
    const fallbackScope = {
      ...active.scope!,
      scope_id: "replacement-space",
      title: "Team space",
    };
    const disconnected = {
      ...original,
      generation: 0,
      active: null,
      reports: [],
    };
    const probed = { ...disconnected, reports: [active.report] };
    const activated = {
      ...original,
      generation: 1,
      active: { ...active, generation: 1, scope: null },
    };
    const reselected = {
      ...original,
      generation: 2,
      active: { ...active, generation: 2, scope: fallbackScope },
    };

    vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
    const { unmount } = render(<App />);
    await screen.findByRole("heading", { name: "Space overview" });
    unmount();

    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce(activated);
    vi.mocked(desktopApi.check)
      .mockResolvedValueOnce(probed)
      .mockResolvedValueOnce(activated);
    vi.mocked(desktopApi.selectScope)
      .mockRejectedValueOnce({ code })
      .mockResolvedValueOnce(reselected);
    vi.mocked(desktopApi.scopes).mockResolvedValueOnce({
      items: [fallbackScope],
    });

    const user = userEvent.setup();
    render(<App />);
    await screen.findByRole("heading", { name: "Choose a memory space" });
    expect(
      screen.getByText(
        "Your last memory space is no longer accessible. This service is verified—choose another space from the top bar.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /Current service: Memory service/ }),
    ).toBeTruthy();
    expect(
      globalThis.localStorage.getItem("desktop-last-context-v1"),
    ).toBeNull();

    const picker = screen.getByRole("button", {
      name: "Select a memory space",
    });
    await user.click(picker);
    await user.click(
      await screen.findByRole("menuitemradio", { name: /Team space/ }),
    );
    await screen.findByRole("heading", { name: "Space overview" });
    expect(desktopApi.selectScope).toHaveBeenNthCalledWith(
      1,
      1,
      active.scope!.scope_id,
    );
    expect(desktopApi.selectScope).toHaveBeenNthCalledWith(
      2,
      1,
      fallbackScope.scope_id,
    );
    expect(
      globalThis.localStorage.getItem("desktop-last-context-v1"),
    ).toContain(fallbackScope.scope_id);
    expect(desktopApi.check).toHaveBeenNthCalledWith(1, profile.id, false);
    expect(desktopApi.check).toHaveBeenNthCalledWith(2, profile.id, true);
  },
);

test("requires confirmation instead of showing a space picker when selectScope 403 clears native active state", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const active = original.active!;
  const disconnected = {
    ...original,
    generation: 0,
    active: null,
    reports: [],
  };
  const probed = { ...disconnected, reports: [active.report] };
  const activated = {
    ...original,
    generation: 1,
    active: { ...active, generation: 1, scope: null },
  };
  const clearedAfterIdentityDenial = {
    ...disconnected,
    generation: 2,
    active: null,
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(clearedAfterIdentityDenial);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probed)
    .mockResolvedValueOnce(activated);
  vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
    code: "forbidden",
  });

  render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(
    screen.queryByRole("heading", { name: "Choose a memory space" }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();
});

test("clears startup loading when saving a connection edit supersedes an in-flight retry", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profile = original.profiles[0];
  const active = original.active!;
  const networkFailure = {
    code: "network" as const,
    status: null,
    requestId: null,
    dispatched: false,
  };
  const unreachableReport = {
    ...active.report,
    liveness: { value: null, error: networkFailure },
    discovery: {
      status: "unavailable" as const,
      server: null,
      error: networkFailure,
      reason: "discovery_unavailable" as const,
      operations: {},
    },
    connectionIdentity: {
      value: null,
      error: {
        code: "compatibility_unverified" as const,
        status: null,
        requestId: null,
        dispatched: false,
      },
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  const disconnected = {
    ...original,
    generation: 0,
    active: null,
    reports: [],
  };
  const probedUnreachable = { ...disconnected, reports: [unreachableReport] };
  const renamedProfile = {
    ...profile,
    name: "Memory service renamed",
    revision: 2,
  };
  const savedAfterEdit = {
    ...disconnected,
    generation: 1,
    profiles: [renamedProfile],
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  let resolveRetryProbe!: (state: DesktopState) => void;
  const retryProbe = new Promise<DesktopState>((resolve) => {
    resolveRetryProbe = resolve;
  });
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedUnreachable)
    .mockReturnValueOnce(retryProbe);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(savedAfterEdit);

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Service temporarily unreachable",
  });
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(await screen.findByRole("button", { name: "More actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Edit connection" }));
  const dialog = screen.getByRole("dialog", { name: "Edit connection" });
  const nameInput = within(dialog).getByLabelText("Connection name");
  await user.clear(nameInput);
  await user.type(nameInput, "Memory service renamed");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await screen.findByText("Memory service renamed");

  await act(async () => resolveRetryProbe(probedUnreachable));
  await user.click(screen.getByRole("button", { name: "Home" }));
  expect(screen.queryByText(/Restoring previous connection/i)).toBeNull();
  expect(
    await screen.findByRole("button", { name: "Use this connection" }),
  ).toBeTruthy();
});

test("does not disconnect a newly activated service when obsolete startup cleanup resolves late", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profileA = original.profiles[0];
  const profileB = {
    ...profileA,
    id: "service-b",
    name: "Service B",
    endpoint: "https://service-b.example.com",
  };
  const activeA = original.active!;
  const reportB = {
    ...activeA.report,
    connectionId: profileB.id,
    connectionIdentity: {
      value: {
        ...activeA.report.connectionIdentity!.value!,
        server_id: "deployment-b",
      },
      error: null,
    },
  };
  const twoProfilesBase = {
    ...original,
    profiles: [profileA, profileB],
  };
  const disconnected = {
    ...twoProfilesBase,
    generation: 0,
    active: null,
    reports: [],
  };
  const probedA = { ...disconnected, reports: [activeA.report] };
  const activatedA = {
    ...twoProfilesBase,
    generation: 1,
    active: { ...activeA, generation: 1, scope: null },
  };
  const activatedB = {
    ...twoProfilesBase,
    generation: 2,
    active: {
      connectionId: profileB.id,
      generation: 2,
      report: reportB,
      scope: null,
    },
  };

  const networkFailure = {
    code: "network" as const,
    status: null,
    requestId: null,
    dispatched: false,
  };
  const unreachableReportA = {
    ...activeA.report,
    liveness: { value: null, error: networkFailure },
    discovery: {
      status: "unavailable" as const,
      server: null,
      error: networkFailure,
      reason: "discovery_unavailable" as const,
      operations: {},
    },
    connectionIdentity: {
      value: null,
      error: {
        code: "compatibility_unverified" as const,
        status: null,
        requestId: null,
        dispatched: false,
      },
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  const probedUnreachableA = { ...disconnected, reports: [unreachableReportA] };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(twoProfilesBase);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  let resolveCleanupState!: (state: DesktopState) => void;
  const pendingCleanupState = new Promise<DesktopState>((resolve) => {
    resolveCleanupState = resolve;
  });
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(disconnected)
    .mockReturnValueOnce(pendingCleanupState);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedUnreachableA)
    .mockResolvedValueOnce(probedA)
    .mockResolvedValueOnce(activatedA)
    .mockResolvedValueOnce(activatedB);
  vi.mocked(desktopApi.selectScope).mockRejectedValueOnce({
    code: "invalid_response",
  });

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Service temporarily unreachable",
  });
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await vi.waitFor(() => {
    expect(desktopApi.selectScope).toHaveBeenCalledTimes(1);
    expect(desktopApi.state).toHaveBeenCalledTimes(4);
  });

  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await screen.findByText("Service B");
  const actionButtons = screen.getAllByRole("button", { name: "More actions" });
  await user.click(actionButtons[actionButtons.length - 1]);
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );
  await vi.waitFor(() => {
    expect(desktopApi.check).toHaveBeenCalledWith(profileB.id, true);
  });

  await act(async () => resolveCleanupState(activatedB));
  expect(desktopApi.disconnect).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Home" }));
  expect(
    await screen.findByRole("button", { name: /Current service: Service B/ }),
  ).toBeTruthy();
});

test("does not disconnect a newer service when superseded startup activation cleanup state read resolves late", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profileA = original.profiles[0];
  const profileB = {
    ...profileA,
    id: "service-b",
    name: "Service B",
    endpoint: "https://service-b.example.com",
  };
  const activeA = original.active!;
  const reportB = {
    ...activeA.report,
    connectionId: profileB.id,
    connectionIdentity: {
      value: {
        ...activeA.report.connectionIdentity!.value!,
        server_id: "deployment-b",
      },
      error: null,
    },
  };
  const twoProfilesBase = {
    ...original,
    profiles: [profileA, profileB],
  };
  const disconnected = {
    ...twoProfilesBase,
    generation: 0,
    active: null,
    reports: [],
  };
  const probedA = { ...disconnected, reports: [activeA.report] };
  const activatedA = {
    ...twoProfilesBase,
    generation: 1,
    active: { ...activeA, generation: 1, scope: null },
  };
  const editedProfileA = {
    ...profileA,
    name: "Memory service edited",
    revision: 2,
  };
  const savedAfterEdit = {
    ...twoProfilesBase,
    generation: 2,
    profiles: [editedProfileA, profileB],
    active: null,
  };
  const activatedB = {
    ...savedAfterEdit,
    generation: 3,
    reports: [reportB],
    active: {
      connectionId: profileB.id,
      generation: 3,
      report: reportB,
      scope: null,
    },
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(twoProfilesBase);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  const networkFailure = {
    code: "network" as const,
    status: null,
    requestId: null,
    dispatched: false,
  };
  const unreachableReportA = {
    ...activeA.report,
    liveness: { value: null, error: networkFailure },
    discovery: {
      status: "unavailable" as const,
      server: null,
      error: networkFailure,
      reason: "discovery_unavailable" as const,
      operations: {},
    },
    connectionIdentity: {
      value: null,
      error: {
        code: "compatibility_unverified" as const,
        status: null,
        requestId: null,
        dispatched: false,
      },
    },
    compatibilityVerified: false,
    supportedOperations: [],
  };
  const probedUnreachableA = { ...disconnected, reports: [unreachableReportA] };

  let resolveActivateA!: (state: DesktopState) => void;
  const pendingActivateA = new Promise<DesktopState>((resolve) => {
    resolveActivateA = resolve;
  });
  let resolveObsoleteState!: (state: DesktopState) => void;
  const pendingObsoleteState = new Promise<DesktopState>((resolve) => {
    resolveObsoleteState = resolve;
  });
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(disconnected)
    .mockReturnValueOnce(pendingObsoleteState);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedUnreachableA)
    .mockResolvedValueOnce(probedA)
    .mockReturnValueOnce(pendingActivateA)
    .mockResolvedValueOnce(activatedB);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(savedAfterEdit);

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Service temporarily unreachable",
  });
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await vi.waitFor(() => {
    expect(desktopApi.check).toHaveBeenCalledWith(profileA.id, true);
  });

  // Supersede startup activation A by saving a profile edit.
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await screen.findByText("Memory service");
  const actionButtons = screen.getAllByRole("button", { name: "More actions" });
  await user.click(actionButtons[0]);
  await user.click(
    await screen.findByRole("menuitem", { name: "Edit connection" }),
  );
  const dialog = screen.getByRole("dialog", { name: "Edit connection" });
  const nameInput = within(dialog).getByLabelText("Connection name");
  await user.clear(nameInput);
  await user.type(nameInput, "Memory service edited");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await screen.findByText("Memory service edited");

  // Late startup activation A finishes and starts an obsolete-cleanup state read.
  await act(async () => resolveActivateA(activatedA));
  await vi.waitFor(() => {
    expect(desktopApi.state).toHaveBeenCalledTimes(4);
  });

  // Before that state read returns, the user activates Service B.
  const updatedActions = screen.getAllByRole("button", {
    name: "More actions",
  });
  await user.click(updatedActions[updatedActions.length - 1]);
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );
  await user.click(screen.getByRole("button", { name: "Home" }));
  expect(
    await screen.findByRole("button", { name: /Current service: Service B/ }),
  ).toBeTruthy();

  // The earlier state read returns its stale snapshot of A; it must not disconnect B.
  await act(async () => resolveObsoleteState(activatedA));
  expect(desktopApi.disconnect).not.toHaveBeenCalled();
  expect(
    screen.getByRole("button", { name: /Current service: Service B/ }),
  ).toBeTruthy();
});

test.each(["endpoint", "deployment", "principal"] as const)(
  "does not restore a space after a change of %s across startup",
  async (changed) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const original = verifiedStartupState();
    const profile = original.profiles[0];
    const active = original.active!;
    const identity = active.report.connectionIdentity!.value!;
    const nextProfile =
      changed === "endpoint"
        ? {
            ...profile,
            endpoint: "https://replacement.example.com",
            revision: 2,
          }
        : profile;
    const nextIdentity = {
      ...identity,
      server_id:
        changed === "deployment"
          ? "replacement-deployment"
          : identity.server_id,
      principal:
        changed === "principal"
          ? { ...identity.principal!, id: "replacement-user" }
          : identity.principal,
    };
    const nextReport = {
      ...active.report,
      revision: nextProfile.revision,
      connectionIdentity: { value: nextIdentity, error: null },
    };
    const probed = {
      ...original,
      generation: 0,
      profiles: [nextProfile],
      reports: [nextReport],
      active: null,
    };
    const checked = {
      ...original,
      generation: 1,
      profiles: [nextProfile],
      reports: [nextReport],
      active: { ...active, generation: 1, report: nextReport, scope: null },
    };
    const user = userEvent.setup();

    vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
    const { unmount } = render(<App />);
    await screen.findByRole("heading", { name: "Space overview" });
    // The older renderer persisted these unbound keys after a Space was selected.
    globalThis.localStorage.setItem("active-connection-id", profile.id);
    globalThis.localStorage.setItem("active-scope-id", active.scope!.scope_id);
    unmount();

    vi.mocked(desktopApi.state).mockResolvedValueOnce({
      ...checked,
      generation: 0,
      active: null,
      reports: [],
    });
    if (changed === "endpoint") {
      vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
    } else {
      vi.mocked(desktopApi.check)
        .mockResolvedValueOnce(probed)
        .mockResolvedValueOnce(checked);
    }
    vi.mocked(desktopApi.scopes).mockResolvedValueOnce({
      items: [{ ...active.scope!, title: "Space on verified service" }],
    });
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
      ...checked,
      generation: 2,
      active: {
        ...checked.active,
        generation: 2,
        scope: { ...active.scope!, title: "Space on verified service" },
      },
    });
    render(<App />);
    await screen.findByRole("heading", { name: "Confirm service connection" });
    expect(
      screen.queryByRole("heading", { name: "Do you already have a service?" }),
    ).toBeNull();
    // Single saved service omits the dropdown and names the service in the subtitle.
    expect(screen.queryByRole("combobox", { name: "Service" })).toBeNull();
    expect(
      screen.getByText(
        changed === "endpoint"
          ? "The saved settings for Memory service have changed."
          : "The identity of Memory service has changed.",
      ),
    ).toBeTruthy();
    if (changed === "endpoint") {
      expect(desktopApi.check).not.toHaveBeenCalled();
    } else {
      expect(desktopApi.check).toHaveBeenCalledTimes(1);
      expect(desktopApi.check).toHaveBeenCalledWith(profile.id, false);
    }
    expect(desktopApi.defaultScope).not.toHaveBeenCalled();
    expect(desktopApi.selectScope).not.toHaveBeenCalled();
    expect(globalThis.localStorage.getItem("active-connection-id")).toBeNull();
    expect(globalThis.localStorage.getItem("active-scope-id")).toBeNull();
    expect(
      globalThis.localStorage.getItem("desktop-last-context-v1"),
    ).toBeNull();

    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(
      await screen.findByRole("heading", {
        name: "Confirm service connection",
      }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Home" }));
    await user.click(
      screen.getByRole("button", { name: "Use this connection" }),
    );

    const picker = await screen.findByRole("button", {
      name: "Select a memory space",
    });
    expect(desktopApi.check).toHaveBeenLastCalledWith(profile.id, true);
    expect(desktopApi.selectScope).not.toHaveBeenCalled();

    await user.click(picker);
    await user.click(
      await screen.findByRole("menuitemradio", {
        name: /Space on verified service/,
      }),
    );
    expect(
      await screen.findByRole("heading", { name: "Space overview" }),
    ).toBeTruthy();
    expect(desktopApi.selectScope).toHaveBeenCalledWith(
      1,
      active.scope!.scope_id,
    );
    expect(globalThis.localStorage.getItem("active-connection-id")).toBeNull();
    expect(globalThis.localStorage.getItem("active-scope-id")).toBeNull();
  },
);

test("shows a service dropdown on confirmation only when multiple saved services exist", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const workProfile = {
    ...original.profiles[0],
    id: "work",
    name: "Work service",
  };
  const stagingProfile = {
    ...workProfile,
    id: "staging",
    name: "Staging service",
    endpoint: "https://staging.example.com",
  };
  const workReport = {
    ...original.active!.report,
    connectionId: workProfile.id,
  };
  const changedWorkReport = {
    ...workReport,
    connectionIdentity: {
      value: {
        ...workReport.connectionIdentity!.value!,
        server_id: "replacement-deployment",
      },
      error: null,
    },
  };
  const stagingReport = {
    ...workReport,
    connectionId: stagingProfile.id,
    connectionIdentity: {
      value: {
        ...workReport.connectionIdentity!.value!,
        server_id: "staging-deployment",
      },
      error: null,
    },
  };
  const initial = {
    ...original,
    profiles: [workProfile, stagingProfile],
    reports: [workReport],
    active: {
      ...original.active!,
      connectionId: workProfile.id,
      report: workReport,
    },
  };
  const disconnected = {
    ...initial,
    generation: 0,
    active: null,
    reports: [],
  };
  const probedMismatch = {
    ...disconnected,
    reports: [changedWorkReport],
  };
  const stagingActivated = {
    ...initial,
    generation: 1,
    reports: [changedWorkReport, stagingReport],
    active: {
      ...original.active!,
      connectionId: stagingProfile.id,
      generation: 1,
      report: stagingReport,
      scope: null,
    },
  };

  vi.mocked(desktopApi.state).mockResolvedValueOnce(initial);
  const { unmount } = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  unmount();

  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedMismatch)
    .mockResolvedValueOnce(stagingActivated);

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(
    screen.getByText("The identity of your last service has changed."),
  ).toBeTruthy();
  const select = screen.getByRole("combobox", {
    name: "Service",
  }) as HTMLSelectElement;
  expect(select.value).toBe(workProfile.id);
  expect(
    screen.getByRole("button", { name: "Manage connections" }),
  ).toBeTruthy();

  await user.selectOptions(select, stagingProfile.id);
  await user.click(screen.getByRole("button", { name: "Use this connection" }));
  await screen.findByRole("heading", { name: "Choose a memory space" });
  expect(desktopApi.check).toHaveBeenNthCalledWith(1, workProfile.id, false);
  expect(desktopApi.check).toHaveBeenNthCalledWith(2, stagingProfile.id, true);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
});

test("requires confirmation for expired session-only credentials, legacy servers, and mid-flight identity drift", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profile = original.profiles[0];
  const active = original.active!;

  // 1. Legacy server without connectionIdentity does not persist an auto-restore binding.
  const legacyReport = {
    ...active.report,
    connectionIdentity: { value: null, error: null },
  };
  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...original,
    reports: [legacyReport],
    active: { ...active, report: legacyReport },
  });
  const firstMount = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  expect(globalThis.localStorage.getItem("desktop-last-context-v1")).toBeNull();
  firstMount.unmount();

  // 2. Expired session-only credential asks for confirmation with zero network probes.
  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const secondMount = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  secondMount.unmount();

  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...original,
    generation: 0,
    profiles: [{ ...profile, credentialState: "missing" }],
    reports: [],
    active: null,
  });
  const missingMount = render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(
    screen.getByText(
      "The session-only credential for Memory service expired when Desktop closed.",
    ),
  ).toBeTruthy();
  expect(desktopApi.check).not.toHaveBeenCalled();
  missingMount.unmount();

  // 3. TOCTOU mid-flight identity drift disconnects and asks for confirmation.
  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const thirdMount = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  thirdMount.unmount();

  const disconnected = {
    ...original,
    generation: 0,
    reports: [],
    active: null,
  };
  const probedMatch = { ...disconnected, reports: [active.report] };
  const driftedReport = {
    ...active.report,
    connectionIdentity: {
      value: {
        ...active.report.connectionIdentity!.value!,
        server_id: "drifted-deployment",
      },
      error: null,
    },
  };
  const driftedActive = {
    ...original,
    generation: 1,
    reports: [driftedReport],
    active: { ...active, generation: 1, report: driftedReport, scope: null },
  };
  const disconnectedAfterDrift = {
    ...original,
    generation: 2,
    reports: [driftedReport],
    active: null,
  };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probedMatch)
    .mockResolvedValueOnce(driftedActive);
  vi.mocked(desktopApi.disconnect).mockResolvedValueOnce(
    disconnectedAfterDrift,
  );

  render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(
    screen.getByText("The identity of Memory service has changed."),
  ).toBeTruthy();
  expect(desktopApi.disconnect).toHaveBeenCalledTimes(1);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  expect(globalThis.localStorage.getItem("desktop-last-context-v1")).toBeNull();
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
