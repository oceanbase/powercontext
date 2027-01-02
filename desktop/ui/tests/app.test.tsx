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
import { readSavedStartupContext } from "../src/app/context";
import { App } from "../src/app/App";
import { TopBar } from "../src/app/TopBar";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  DesktopState,
  DiscoveryResult,
  ExactScopeStatistics,
  ScopePage,
  WriteOutcome,
  WriteRecord,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { opsApi } from "../src/shared/ops";
import * as managedOps from "../src/shared/ops";
import { answerConfirmation } from "./confirmation";
import { pasteInto } from "./paste";
vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    state: vi.fn(async () => ({
      generation: 0,
      profiles: [],
      reports: [],
      active: null,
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
    createScope: vi.fn(),
    updateScope: vi.fn(),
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
  vi.restoreAllMocks();
});

function connectedMemoryState(): DesktopState {
  const profile = {
    id: "memory-service",
    revision: 1,
    name: "Memory service",
    endpoint: "https://memory.example.com",
    authentication: "bearer" as const,
    caPem: null,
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

test("preserves a draft written while the local installation runs in the background", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const user = userEvent.setup();
  vi.mocked(desktopApi.state).mockResolvedValue(connected);
  vi.spyOn(opsApi, "inspect").mockResolvedValue({ outcome: "succeeded" });
  vi.spyOn(opsApi, "references").mockResolvedValue({
    bindingAvailable: true,
    loginStartChoice: false,
    operations: [],
  });
  vi.spyOn(opsApi, "preflight").mockResolvedValue({
    outcome: "succeeded",
    approval: {
      approvalId: "install-approval",
      planId: "install-plan",
      operation: "install",
      options: { httpPort: 8000 },
      target: {
        targetId: "local-target",
        pythonExecutable: "/fixture/bin/python",
        packageVersion: "1.0.0",
        envFile: "/fixture/service.env",
        startOnLogin: false,
      },
      effects: { mayStart: true, preservesData: true },
    },
  });
  vi.spyOn(managedOps, "subscribeOpsProgress").mockResolvedValue(vi.fn());
  let finishInstall!: (reply: Awaited<ReturnType<typeof opsApi.apply>>) => void;
  vi.spyOn(opsApi, "apply").mockImplementation(
    () =>
      new Promise((resolve) => {
        finishInstall = resolve;
      }),
  );
  const connect = vi.spyOn(opsApi, "connect").mockResolvedValue(connected);
  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );

  await user.click(
    await screen.findByRole("button", { name: "Services & Agents" }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Install service" }),
  );
  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Install PowerContext service" }),
  );
  await user.click(
    screen.getByRole("button", { name: "Continue in background" }),
  );
  await user.click(screen.getByRole("button", { name: "Memories" }));
  await enterMemory(user, "Retain my draft");
  await act(async () =>
    finishInstall({ operationId: "installed", outcome: "succeeded" }),
  );
  expect(connect).not.toHaveBeenCalled();
  expect(
    screen.getByRole<HTMLInputElement>("textbox", { name: "Memory content" })
      .value,
  ).toBe("Retain my draft");
});

test.each([
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "succeeded",
  },
  { operation: "restart", selected: true, mayStart: true, recovery: "failed" },
  { operation: "restart", selected: true, mayStart: true, recovery: "stale" },
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "keep-draft",
  },
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "pending-selection",
  },
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "scope-denied",
  },
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "succeeded",
    reopen: true,
  },
  {
    operation: "restart",
    selected: true,
    mayStart: true,
    recovery: "scope-denied",
    reopen: true,
  },
  { operation: "restart", selected: false, mayStart: true, recovery: "unused" },
  { operation: "stop", selected: true, mayStart: false, recovery: "unused" },
  {
    operation: "config_apply",
    selected: true,
    mayStart: true,
    recovery: "succeeded",
  },
  {
    operation: "config_apply",
    selected: true,
    mayStart: false,
    recovery: "unused",
  },
] as const)(
  "reports $operation success with $recovery scope recovery when the local service is selected: $selected",
  async (scenario) => {
    const { operation, selected, mayStart, recovery } = scenario;
    const reopen = "reopen" in scenario;
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
    if (recovery === "pending-selection")
      connected.active!.report.supportedOperations.push("get_scope");
    const endpoint = "http://127.0.0.1:8000";
    const stopped = operation === "config_apply" && !mayStart;
    if (selected) {
      Object.assign(connected.profiles[0], {
        endpoint: endpoint + "/",
        authentication: "unauthenticated_loopback",
        credentialState: "not_required",
      });
    }
    vi.mocked(desktopApi.state).mockResolvedValue(connected);
    const restoredGeneration =
      recovery === "stale" ? connected.generation - 1 : 3;
    vi.mocked(desktopApi.retryConnection).mockResolvedValue({
      ...connected,
      generation: restoredGeneration,
      active: {
        ...connected.active!,
        generation: restoredGeneration,
        scope: recovery === "scope-denied" ? null : connected.active!.scope,
      },
    });
    if (recovery === "failed")
      vi.mocked(desktopApi.retryConnection).mockRejectedValue({
        code: "runtime_not_ready",
      });

    vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: {
        support: "supported",
        resourceId: "managed-runtime",
        installationId: "managed-installation",
        registration: "installed",
        definition: "current",
        configuration: "valid",
        resources: "present",
        manager: stopped ? "inactive" : "active",
        managerOwnership: "owned",
        liveness: stopped ? "unreachable" : "live",
        endpoint,
      },
    });
    const references = vi.spyOn(opsApi, "references").mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: operation === "config_apply",
      operations: [],
    });
    vi.spyOn(opsApi, "preflight").mockImplementation(
      async ({ operation: requested }) => ({
        outcome: "succeeded",
        approval: {
          approvalId: "reviewed-approval",
          planId: "exact-plan",
          operation: requested,
          options:
            requested === "config_apply"
              ? { startOnLogin: true, restart: true }
              : {},
          target: {
            targetId: "owned-local",
            endpoint,
            packageVersion: "1.0.0",
            pythonExecutable: "/fixture/bin/python",
            envFile: "/fixture/service.env",
            startOnLogin: true,
          },
          effects: {
            mayStart: requested !== "stop" && mayStart,
            preservesData: true,
          },
        },
      }),
    );
    vi.spyOn(managedOps, "subscribeOpsProgress").mockResolvedValue(vi.fn());
    let finishRestart!: () => void;
    const apply = vi.spyOn(opsApi, "apply").mockImplementation(async () => {
      if (recovery === "keep-draft" || recovery === "pending-selection") {
        await new Promise<void>((resolve) => {
          finishRestart = resolve;
        });
      }
      return { operationId: "service-operation", outcome: "succeeded" };
    });

    const status = vi.spyOn(opsApi, "operationStatus");
    const resume = vi.spyOn(opsApi, "resume");
    if (reopen) {
      const reference = {
        bindingStatus: "current",
        operationId: "service-operation",
        operation: "restart",
        options: {},
      } as const;
      const interrupted = {
        operationId: reference.operationId,
        outcome: "uncertain",
        status: {
          operationId: reference.operationId,
          attempt: 1,
          phase: "executing",
          executionState: "finished",
          outcome: "uncertain",
          executor: { observation: "exited" },
          history: [],
          recoveryActions: ["preflight"],
        },
      } satisfies Awaited<ReturnType<typeof opsApi.operationStatus>>;
      let operationInterrupted = false;
      apply.mockImplementationOnce(async () => {
        operationInterrupted = true;
        return interrupted;
      });
      references.mockImplementation(async () => ({
        bindingAvailable: true,
        loginStartChoice: false,
        operations: operationInterrupted ? [reference] : [],
      }));
      status.mockResolvedValue(interrupted);
    }

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <App />
      </TooltipProvider>,
    );
    await user.click(
      await screen.findByRole("button", { name: "Services & Agents" }),
    );
    const card = await screen.findByRole("region", {
      name: selected ? "Memory service" : "Local service",
    });
    expect(
      await within(card).findByText(stopped ? "Stopped" : "Running"),
    ).toBeTruthy();
    const label = {
      restart: "Restart service",
      stop: "Stop service",
      config_apply: "Change login startup",
    }[operation];
    async function openOperation() {
      await user.click(
        within(card).getByRole("button", { name: "More actions" }),
      );
      await user.click(
        screen.getByRole("menuitem", {
          name: operation === "config_apply" ? "Enable start at login" : label,
        }),
      );
    }
    await openOperation();
    if (operation === "stop") {
      expect(
        screen.getByRole("dialog", {
          name: "Stop service",
          description: /stop.*local service/i,
        }),
      ).toBeTruthy();
    }
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    await user.click(await screen.findByRole("button", { name: label }));
    if (recovery === "keep-draft" || recovery === "pending-selection") {
      await user.click(
        screen.getByRole("button", { name: "Continue in background" }),
      );
      if (recovery === "pending-selection") {
        vi.mocked(desktopApi.selectScope).mockImplementationOnce(
          () => new Promise(() => {}),
        );
        await user.click(screen.getByRole("button", { name: "Home" }));
        await user.click(
          await screen.findByRole("button", {
            name: /Current memory space: Original space/,
          }),
        );
        await user.click(
          await screen.findByRole("menuitem", { name: "Select space by ID" }),
        );
        await user.type(
          screen.getByRole("textbox", { name: "Space ID" }),
          "space-b{Enter}",
        );
        expect(desktopApi.selectScope).toHaveBeenCalledWith(1, "space-b");
        await act(async () => finishRestart());
        expect(desktopApi.retryConnection).not.toHaveBeenCalled();
        return;
      }
      await user.click(screen.getByRole("button", { name: "Memories" }));
      await enterMemory(user, "Keep this draft");
      finishRestart();
      expect(await screen.findByText("Discard unsaved input?")).toBeTruthy();
      await answerConfirmation(user, false);
      expect(
        screen.getByRole<HTMLTextAreaElement>("textbox", {
          name: "Memory content",
        }).value,
      ).toBe("Keep this draft");
      expect(desktopApi.retryConnection).not.toHaveBeenCalled();
      return;
    }
    if (reopen) {
      await screen.findByRole("button", { name: "Review stop plan" });
      await user.click(screen.getByRole("button", { name: "Close dialog" }));
      await openOperation();
      await user.click(screen.getByRole("button", { name: "Review plan" }));
      await user.click(
        await screen.findByRole("button", { name: "Review stop plan" }),
      );
      await user.click(
        await screen.findByRole("button", { name: "Stop service" }),
      );
      expect(desktopApi.retryConnection).not.toHaveBeenCalled();
      await user.click(
        await screen.findByRole("button", { name: "Start service" }),
      );
      expect(resume).not.toHaveBeenCalled();
    }
    expect(await screen.findByText("Service operation complete")).toBeTruthy();
    if (recovery === "unused") {
      expect(desktopApi.retryConnection).not.toHaveBeenCalled();
    } else {
      expect(desktopApi.retryConnection).toHaveBeenCalledExactlyOnceWith(
        1,
        true,
      );
    }
    expect(
      !!screen.queryByText(/Could not reopen the previous memory space/),
    ).toBe(["failed", "stale", "scope-denied"].includes(recovery));
    await user.click(screen.getByRole("button", { name: "Close dialog" }));
    if (recovery === "succeeded") {
      await user.click(screen.getByRole("button", { name: "Home" }));
      expect(
        await screen.findByRole("button", {
          name: /Current memory space: Original space/,
        }),
      ).toBeTruthy();
    }
  },
);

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

async function openUncertainRecovery(user: ReturnType<typeof userEvent.setup>) {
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
}

test("preserves uncertain recovery text after closing a draft and changing pages", async () => {
  const user = userEvent.setup();
  await openUncertainRecovery(user);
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
  expect(desktopApi.remember).toHaveBeenCalledTimes(1);
});

test("copies and discards uncertain recovery text without unlocking a retry", async () => {
  const user = userEvent.setup();
  const writeClipboard = vi
    .spyOn(navigator.clipboard, "writeText")
    .mockResolvedValue(undefined);
  try {
    await openUncertainRecovery(user);
    await user.click(
      screen.getByRole("button", { name: "Copy recovery text" }),
    );
    expect(writeClipboard).toHaveBeenCalledWith("An uncertain save");
    expect((await enterMemory(user, "An uncertain save")).disabled).toBe(true);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await answerConfirmation(user, true);
    await user.click(
      screen.getByRole("button", { name: "Discard recovery copy" }),
    );
    expect(
      screen.queryByRole("textbox", { name: "Recover a memory submission" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Copy recovery text" }),
    ).toBeNull();

    const save = await enterMemory(user, "An uncertain save");
    expect(save.disabled).toBe(true);
    const draft = screen.getByRole("textbox", { name: "Memory content" });
    await user.clear(draft);
    await user.paste("Different memory");
    expect(save.disabled).toBe(false);
    await user.clear(draft);
    await user.paste("  An uncertain save  ");
    expect(save.disabled).toBe(true);
    expect(desktopApi.remember).toHaveBeenCalledTimes(1);
  } finally {
    writeClipboard.mockRestore();
  }
});

test("requires explicit acknowledgement before retrying a discarded uncertain submission", async () => {
  const user = userEvent.setup();
  await openUncertainRecovery(user);
  await user.click(
    screen.getByRole("button", { name: "Discard recovery copy" }),
  );
  expect((await enterMemory(user, "An uncertain save")).disabled).toBe(true);
  const draft = screen.getByLabelText("Memory content") as HTMLTextAreaElement;
  fireEvent.change(draft, { target: { value: "Different memory" } });
  expect(
    (
      screen.getByRole("button", {
        name: "Save to current space",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(false);
  fireEvent.change(draft, { target: { value: "  An uncertain save  " } });
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, true);
  await user.click(
    screen.getByRole("button", { name: "I checked. Allow another submission" }),
  );
  expect(
    screen.queryByRole("region", { name: "Recover a memory submission" }),
  ).toBeNull();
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
          "get_scope",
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
  const check = deferredState();
  vi.mocked(desktopApi.check).mockReturnValueOnce(check.promise);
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
  const dialog = await screen.findByRole("dialog", { name: "Edit connection" });
  const address = within(dialog).getByLabelText("Service address");
  const save = within(dialog).getByRole("button", { name: "Save" });
  fireEvent.change(address, { target: { value: "" } });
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
  await pasteInto(user, credential, "fixture-credential-for-first-address");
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
  await pasteInto(user, credential, newCredential);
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
  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
  await act(async () => check.resolve(checked));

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
  await submitQuickConnect(user, dialog, "Memory service");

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
      name: "No service added",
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

test("finds a space outside the first fifty by title and switches the displayed content by ID", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push(
    "get_stats",
    "list_scopes",
    "get_scope",
  );
  const first = Array.from({ length: 50 }, (_, index) => ({
    ...active.scope!,
    scope_id: "scope-" + index,
    title: index === 0 ? "Release Assistant" : "Planning " + index,
  }));
  const target = { ...first[0], scope_id: "scope-51" };
  const selected = {
    ...connected,
    generation: 2,
    active: { ...active, scope: target, generation: 2 },
  };
  vi.mocked(desktopApi.state).mockResolvedValue(connected);
  vi.mocked(desktopApi.scopes).mockImplementation(async (generation, query) => {
    if (query === "ease Ass") return { items: [first[0], target] };
    return { items: first, next_cursor: "next-" + generation };
  });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(selected);
  const nextStats = homeStatistics(target.scope_id);
  nextStats.inventory.memory.entries.total = 17;
  nextStats.inventory.memory.entries.active = 17;
  vi.mocked(desktopApi.stats)
    .mockResolvedValueOnce(homeStatistics(active.scope!.scope_id))
    .mockResolvedValue(nextStats);
  const user = userEvent.setup();
  render(<App />);
  await screen.findByText("12");
  const trigger = screen.getByRole("button", {
    name: "Current memory space: Original space",
  });
  trigger.focus();
  await user.keyboard("{Enter}");
  await screen.findByText("Planning 49");
  expect(screen.queryByText("scope-51")).toBeNull();
  const input = screen.getByRole("searchbox", { name: "Find spaces by name" });
  expect(document.activeElement).toBe(input);
  await user.keyboard("ease Ass");
  const targetRow = await screen.findByRole("menuitemradio", {
    name: /Release Assistant scope-51/,
  });
  expect(screen.getAllByRole("menuitemradio")).toHaveLength(2);
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "ease Ass", null);
  // 输入法确认候选词时，Safari 可能只保留 229，不能触发首项选择。
  for (const event of [
    { isComposing: true, keyCode: 13 },
    { isComposing: false, keyCode: 229 },
  ]) {
    expect(fireEvent.keyDown(input, { key: "Enter", ...event })).toBe(true);
    expect(desktopApi.selectScope).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(input);
  }
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(
    screen.getByRole("menuitemradio", { name: /Release Assistant scope-0/ }),
  );
  // 测试环境的菜单替身没有 Radix 的游标移动, 在目标项继续验证按键选择。
  targetRow.focus();
  await user.keyboard("{Enter}");
  expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
    1,
    target.scope_id,
  );
  await screen.findByText("17");
  await user.click(
    screen.getByRole("button", {
      name: "Current memory space: Release Assistant",
    }),
  );
  expect(
    screen
      .getByRole("menuitemradio", { name: /Release Assistant scope-51/ })
      .getAttribute("aria-checked"),
  ).toBe("true");
});

test("only sends the committed title after a paused input method composition", async () => {
  const state = connectedMemoryState();
  state.active!.report.supportedOperations.push("list_scopes");
  vi.mocked(desktopApi.scopes).mockResolvedValue({ items: [] });
  const user = userEvent.setup();
  const select = vi.fn();
  render(
    <TopBar
      language="en"
      state={state}
      onManageConnections={vi.fn()}
      onSelectScope={select}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  const input = screen.getByRole("searchbox");
  vi.useFakeTimers();
  try {
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "fa bu" } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([[1, "", null]]);
    fireEvent.change(input, { target: { value: "发布" } });
    fireEvent.compositionEnd(input, { data: "发布" });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
      [1, "", null],
      [1, "发布", null],
    ]);
    expect(select).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

test("search paging deduplicates IDs and changing or clearing a query replaces its cursor", async () => {
  const state = connectedMemoryState();
  const active = state.active!;
  active.report.supportedOperations.push("list_scopes");
  const original = active.scope!;
  const result = { ...original, title: "Operations", scope_id: "ops" };
  const next = { ...result, scope_id: "ops-next" };
  const selected = vi.fn();
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [original], next_cursor: "base" })
    .mockResolvedValueOnce({ items: [result], next_cursor: "filtered" })
    .mockResolvedValueOnce({
      items: [result, next, next],
      next_cursor: "later",
    })
    .mockResolvedValueOnce({ items: [] })
    .mockResolvedValueOnce({ items: [original] });
  const user = userEvent.setup();
  render(
    <TopBar
      language="en"
      state={state}
      onManageConnections={vi.fn()}
      onSelectScope={selected}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  const input = screen.getByRole("searchbox");
  await user.type(input, "Ops");
  await screen.findByText("ops");
  await user.click(screen.getByRole("menuitem", { name: "Load more spaces" }));
  await screen.findByText("ops-next");
  expect(screen.getAllByRole("menuitemradio")).toHaveLength(2);
  await user.type(input, "x");
  await screen.findByText("No matching spaces");
  expect(screen.queryByRole("menuitemradio")).toBeNull();
  await user.clear(input);
  await screen.findByRole("menuitemradio", { name: /Original space/ });
  expect(vi.mocked(desktopApi.scopes).mock.calls).toEqual([
    [1, "", null],
    [1, "Ops", null],
    [1, "Ops", "filtered"],
    [1, "Opsx", null],
    [1, "", null],
  ]);
  expect(selected).not.toHaveBeenCalled();
});

test("discards old queries, reconnects and failures while keeping retries bound to the current title", async () => {
  const state = connectedMemoryState();
  const active = state.active!;
  active.report.supportedOperations.push("list_scopes");
  const original = active.scope!;
  const fresh = { ...original, scope_id: "fresh", title: "New team" };
  let resolveOld!: (page: ScopePage) => void;
  let rejectOld!: (reason: unknown) => void;
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: [original] })
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveOld = resolve;
        }),
    )
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [fresh] })
    .mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectOld = reject;
        }),
    )
    .mockResolvedValueOnce({ items: [original] });
  const user = userEvent.setup();
  const actions = {
    onManageConnections: vi.fn(),
    onSelectScope: vi.fn(),
    onState: vi.fn(),
  };
  const { rerender } = render(
    <TopBar language="en" state={state} {...actions} />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  const input = screen.getByRole("searchbox");
  await user.type(input, "old");
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "old", null),
  );
  fireEvent.change(input, { target: { value: "team" } });
  await screen.findByText("Unable to reach the Server.");
  await user.click(screen.getByRole("menuitem", { name: "Retry read" }));
  await screen.findByText("fresh");
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "team", null);
  await act(async () =>
    resolveOld({ items: [original], next_cursor: "stale" }),
  );
  expect(screen.getByText("fresh")).toBeTruthy();
  expect(screen.queryByText("Load more spaces")).toBeNull();
  fireEvent.change(input, { target: { value: "another" } });
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(1, "another", null),
  );
  const reconnected = {
    ...state,
    generation: 2,
    active: { ...active, generation: 2 },
  };
  rerender(<TopBar language="en" state={reconnected} {...actions} />);
  await waitFor(() =>
    expect(desktopApi.scopes).toHaveBeenLastCalledWith(2, "", null),
  );
  vi.mocked(desktopApi.state).mockClear();
  await act(async () => rejectOld({ code: "network" }));
  expect(desktopApi.state).not.toHaveBeenCalled();
  expect(screen.queryByText("Unable to reach the Server.")).toBeNull();
  expect(screen.queryByText("fresh")).toBeNull();
  expect(screen.getByRole("searchbox")).toHaveProperty("value", "");
  expect(actions.onSelectScope).not.toHaveBeenCalled();
});

test("retains exact ID selection without querying an unavailable space list", async () => {
  const state = connectedMemoryState();
  state.active!.report.supportedOperations.push("get_scope");
  const user = userEvent.setup();
  const select = vi.fn(async () => {});
  render(
    <TopBar
      language="en"
      state={state}
      onManageConnections={vi.fn()}
      onSelectScope={select}
    />,
  );
  await user.click(
    screen.getByRole("button", { name: /Current memory space/ }),
  );
  expect(screen.queryByRole("searchbox")).toBeNull();
  expect(screen.getByText("This connection cannot list spaces.")).toBeTruthy();
  await user.click(
    screen.getByRole("menuitem", { name: "Select space by ID" }),
  );
  await user.type(screen.getByRole("textbox", { name: "Space ID" }), "space-9");
  await user.click(screen.getByRole("button", { name: "Select space" }));
  expect(select).toHaveBeenCalledExactlyOnceWith(1, "space-9");
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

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

test("restarts a space search with an unusable cursor only on request", async () => {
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
      "This pagination cursor is no longer valid. Start again from the first page.",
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
      await pasteInto(user, name, "Other service");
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

function deferredState() {
  let resolve!: (state: DesktopState) => void;
  let reject!: (cause: unknown) => void;
  const promise = new Promise<DesktopState>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

async function submitQuickConnect(
  user: ReturnType<typeof userEvent.setup>,
  dialog: HTMLElement,
  name: string,
) {
  await pasteInto(user, within(dialog).getByLabelText("Connection name"), name);
  await pasteInto(
    user,
    within(dialog).getByLabelText("Credential"),
    "fixture-token",
  );
  await user.click(
    within(dialog).getByRole("button", { name: "Confirm and connect" }),
  );
}

test.each([
  "success",
  "failure",
  "restricted",
  "dismissed",
  "identity network failure after discovery denial",
  "identity denial after discovery denial",
] as const)(
  "presents the %s result of a pending Quick Connect in the current page",
  async (outcome) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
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
    } else if (outcome === "restricted" || outcome === "dismissed") {
      checked.active.report.supportedOperations = ["get_connection_identity"];
      checked.active.report.discovery = {
        status: "denied",
        reason: "discovery_denied",
        error: { code: "forbidden", requestId: null, dispatched: true },
        server: null,
        operations: {
          get_scope: { status: "attemptable", reason: "discovery_denied" },
          get_default_scope: {
            status: "attemptable",
            reason: "discovery_denied",
          },
        },
      };
      vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
      vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
        code: "forbidden",
      });
      vi.mocked(desktopApi.state).mockResolvedValueOnce(checked);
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
                status: "unverified",
                reason: "discovery_denied",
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
    const fromServices = outcome === "restricted" || outcome === "dismissed";
    if (fromServices)
      await user.click(
        screen.getByRole("button", { name: "Services & Agents" }),
      );
    await user.click(
      await screen.findByRole("button", {
        name: fromServices ? "Connect service" : /Connect an existing service/,
      }),
    );
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByLabelText("Connection name"));
    await user.paste("Memory service");
    const credential = within(dialog).getByLabelText(
      "Credential",
    ) as HTMLInputElement;
    await user.click(credential);
    await user.paste("fixture-token");
    if (outcome === "restricted" || outcome === "dismissed") {
      expect(credential.value).toBe("fixture-token");
      fireEvent.change(within(dialog).getByLabelText("Server address"), {
        target: { value: "https://restricted.example.com" },
      });
      expect(credential.value).toBe("");
      await user.click(credential);
      await user.paste("fixture-token-for-restricted-target");
    }
    expect(
      within(dialog).queryByRole("combobox", {
        name: "Verified compatibility profile",
      }),
    ).toBeNull();
    await user.click(
      within(dialog).getByRole("button", { name: "Confirm and connect" }),
    );
    expect(desktopApi.save).toHaveBeenCalledWith(
      expect.objectContaining({ name: "Memory service", caPem: null }),
    );
    if (outcome === "restricted" || outcome === "dismissed") {
      expect(desktopApi.save).toHaveBeenCalledWith(
        expect.objectContaining({
          endpoint: "https://restricted.example.com",
          credential: {
            secret: "fixture-token-for-restricted-target",
            storage: "persistent",
          },
        }),
      );
    }
    expect(
      within(dialog).getByRole<HTMLButtonElement>("button", {
        name: "Connecting…",
      }).disabled,
    ).toBe(true);
    expect(screen.getByRole("dialog")).toBe(dialog);
    if (outcome === "dismissed") {
      await user.keyboard("{Escape}");
      await user.click(screen.getByRole("button", { name: "Memories" }));
      await user.click(
        screen.getByRole("button", { name: "Services & Agents" }),
      );
    }
    await act(async () => finishSave(saved));
    if (outcome === "dismissed") {
      expect(
        await screen.findByText("Connected to Memory service"),
      ).toBeTruthy();
      expect(
        screen.getByRole("button", {
          name: "Services & Agents",
          current: "page",
        }),
      ).toBeTruthy();
      expect(screen.queryByRole("dialog")).toBeNull();
      return;
    }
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

test.each([
  ["forbidden", true],
  ["not_found", true],
  ["forbidden", false],
] as const)(
  "Quick Connect handles %s selecting its default space (native activation preserved: %s)",
  async (code, activationPreserved) => {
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
    active.report.supportedOperations.push(
      "get_scope",
      "get_default_scope",
      "list_scopes",
    );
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
      active: { ...active, generation: 2, scope: null },
    };
    const defaultScope = {
      ...scope,
      scope_id: "unavailable-default",
      title: "Unavailable default",
    };
    vi.mocked(desktopApi.state)
      .mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce(
        activationPreserved ? checked : { ...saved, generation: 3 },
      );
    vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
    vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
    vi.mocked(desktopApi.defaultScope).mockResolvedValueOnce(defaultScope);
    vi.mocked(desktopApi.selectScope)
      .mockRejectedValueOnce({ code })
      .mockResolvedValueOnce({
        ...connected,
        generation: 3,
        active: { ...active, generation: 3 },
      });
    vi.mocked(desktopApi.scopes).mockResolvedValueOnce({ items: [scope] });

    const user = userEvent.setup();
    render(<App />);
    await user.click(
      await screen.findByRole("button", {
        name: /Connect an existing service/,
      }),
    );
    const dialog = screen.getByRole("dialog", { name: "Connect service" });
    await submitQuickConnect(user, dialog, "Memory service");

    if (!activationPreserved) {
      expect(
        await within(dialog).findByText(
          "This identity cannot perform this operation.",
        ),
      ).toBeTruthy();
      await user.click(
        within(dialog).getByRole("button", { name: "Close dialog" }),
      );
      await screen.findByRole("heading", {
        name: "Confirm service connection",
      });
      expect(
        screen.queryByRole("button", { name: "Select a memory space" }),
      ).toBeNull();
      return;
    }

    await screen.findByRole("heading", { name: "Choose a memory space" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      screen.getByRole("button", {
        name: "Current service: Memory service, Connection available",
      }),
    ).toBeTruthy();
    expect(desktopApi.selectScope).toHaveBeenCalledExactlyOnceWith(
      2,
      defaultScope.scope_id,
    );

    await user.click(screen.getByRole("button", { name: "Memories" }));
    expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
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
  },
);

test("Quick Connect keeps a verified list-only service when its default space is missing", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.connectionIdentity = {
    value: {
      server_id: "fixture-server",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { id: "fixture-user", type: "user" },
    },
    error: null,
  };
  active.report.supportedOperations = ["get_default_scope", "list_scopes"];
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
    active: { ...active, generation: 2, scope: null },
  };
  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(disconnected)
    .mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(saved);
  vi.mocked(desktopApi.check).mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.defaultScope).mockRejectedValueOnce({
    code: "not_found",
  });

  const user = userEvent.setup();
  render(<App />);
  await user.click(
    await screen.findByRole("button", { name: /Connect an existing service/ }),
  );
  const dialog = screen.getByRole("dialog", { name: "Connect service" });
  await submitQuickConnect(user, dialog, "Memory service");

  await screen.findByRole("heading", {
    name: "Space selection is unavailable",
  });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(
    screen.getByRole("button", {
      name: "Current service: Memory service, Connection available",
    }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();

  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "Space selection is unavailable" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Record memory" })).toBeNull();
  expect(desktopApi.defaultScope).toHaveBeenCalledExactlyOnceWith(2);
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  expect(desktopApi.scopes).not.toHaveBeenCalled();
});

test("does not offer space selection when defaultScope clears the native activation", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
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
  await submitQuickConnect(user, dialog, "Memory service");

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
test.each(["confirmed", "superseded"] as const)(
  "dismisses Quick Connect with Escape and only switches to a %s result",
  async (result) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const original = connectedMemoryState();
    original.active!.report.connectionIdentity =
      verifiedStartupState().active!.report.connectionIdentity;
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
      expect(readSavedStartupContext()?.connectionId).toBe(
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
    const initial = connectedMemoryState();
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
      await pasteInto(user, address, "https://elsewhere.example.com");
      await user.click(submit);
      expect(within(retry).getByText("Enter a credential")).toBeTruthy();
      expect(desktopApi.save).toHaveBeenCalledTimes(1);
      await user.clear(address);
      await pasteInto(user, address, connected.profiles[0].endpoint);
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
    await pasteInto(
      user,
      dialog.getByLabelText("Connection name"),
      "Memory service",
    );
    fireEvent.change(address, { target: { value: httpsEndpoint } });
    await pasteInto(user, dialog.getByLabelText("Credential"), "fixture-token");
    const advanced = dialog.getByRole("button", { name: "Advanced settings" });
    expect(advanced.getAttribute("aria-expanded")).toBe("false");
    expect(
      dialog.queryByRole("textbox", { name: "CA certificate (PEM, optional)" }),
    ).toBeNull();
    await user.click(advanced);
    const caField = dialog.getByRole<HTMLTextAreaElement>("textbox", {
      name: "CA certificate (PEM, optional)",
    });
    await pasteInto(user, caField, "invalid certificate");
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
      await pasteInto(
        user,
        dialog.getByLabelText("Credential"),
        "fixture-token",
      );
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

    await screen.findByRole("heading", { name: "Confirm service connection" });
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
  active.report.supportedOperations.push(
    "get_stats",
    "list_scopes",
    "get_scope",
  );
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
    active.report.supportedOperations.push(
      "get_stats",
      "list_scopes",
      "get_scope",
    );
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
    await screen.findByRole("heading", { name: "Confirm service connection" }),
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

  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(desktopApi.check).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(
    await screen.findByRole("button", { name: "Connect existing service" }),
  );
  expect(
    screen.getByRole("dialog", {
      name: "Connect an existing PowerContext service",
    }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { name: "Choose a memory space" }),
  ).toBeNull();
});

test("clears an invalidation error after reconnecting through Quick Connect", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const connected = connectedMemoryState();
  const active = connected.active!;
  active.report.supportedOperations.push("get_stats");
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
  await user.click(screen.getByRole("button", { name: "Services & Agents" }));
  await user.click(
    await screen.findByRole("button", { name: "Connect existing service" }),
  );
  const dialog = within(
    screen.getByRole("dialog", {
      name: "Connect an existing PowerContext service",
    }),
  );
  await pasteInto(
    user,
    dialog.getByLabelText("Connection name"),
    replacement.name,
  );
  await pasteInto(user, dialog.getByLabelText("Credential"), "fixture-token");
  await user.click(dialog.getByRole("button", { name: "Confirm and connect" }));

  await screen.findByText("Connected to Replacement service");
  await user.click(screen.getByRole("button", { name: "Home" }));
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
  expect(screen.queryByText(staleMessage)).toBeNull();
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

async function restartWithSavedSpace() {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const first = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  first.unmount();

  const disconnected = {
    ...original,
    generation: 0,
    reports: [],
    active: null,
  };
  vi.mocked(desktopApi.state).mockResolvedValue(disconnected);
  return { original, disconnected };
}

test("an explicitly reactivated service needs a new space choice on the next restart", async () => {
  const { original, disconnected } = await restartWithSavedSpace();
  const activated = {
    ...original,
    active: { ...original.active!, scope: null },
  };
  vi.mocked(desktopApi.check)
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce(activated);
  const user = userEvent.setup();
  const second = render(<App />);
  await user.click(
    await screen.findByRole("button", { name: "Manage connections" }),
  );
  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Use this connection" }),
  );
  await screen.findByRole("heading", { name: "Choose a memory space" });
  second.unmount();
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce({ ...disconnected, reports: original.reports })
    .mockResolvedValueOnce(activated);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(original);
  render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
});

test.each(["success", "failure"])(
  "submitting Quick Connect supersedes the previous startup probe before save %s",
  async (outcome) => {
    const { original, disconnected } = await restartWithSavedSpace();
    const oldProfile = original.profiles[0];
    const probe = deferredState();
    const save = deferredState();
    vi.mocked(desktopApi.check)
      .mockRejectedValueOnce({ code: "network" })
      .mockReturnValueOnce(probe.promise);
    vi.mocked(desktopApi.save).mockReturnValueOnce(save.promise);
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(desktopApi.check).toHaveBeenCalledTimes(2));
    await user.click(screen.getByRole("button", { name: "Services & Agents" }));
    await user.click(
      await screen.findByRole("button", { name: "Connect existing service" }),
    );
    await submitQuickConnect(user, screen.getByRole("dialog"), "Service B");
    expect(desktopApi.save).toHaveBeenCalledTimes(1);
    await act(async () =>
      probe.resolve({ ...disconnected, reports: original.reports }),
    );
    expect(desktopApi.check).not.toHaveBeenCalledWith(oldProfile.id, true);
    expect(desktopApi.selectScope).not.toHaveBeenCalled();
    if (outcome === "failure") {
      await act(async () => save.reject({ code: "invalid_credential" }));
      expect(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Confirm and connect",
        }),
      ).toBeTruthy();
    } else {
      const profile = { ...oldProfile, id: "service-b", name: "Service B" };
      const saved = { ...disconnected, profiles: [oldProfile, profile] };
      const report = {
        ...original.active!.report,
        connectionId: profile.id,
        supportedOperations: ["get_scope"],
      };
      vi.mocked(desktopApi.check).mockResolvedValueOnce({
        ...saved,
        generation: 1,
        active: {
          generation: 1,
          connectionId: profile.id,
          scope: null,
          report,
        },
        reports: [report],
      });
      await act(async () => save.resolve(saved));
      await screen.findByRole("heading", { name: "Choose a memory space" });
      expect(desktopApi.check).toHaveBeenCalledWith(profile.id, true);
    }
    expect(desktopApi.check).not.toHaveBeenCalledWith(oldProfile.id, true);
    expect(desktopApi.selectScope).not.toHaveBeenCalled();
  },
);

test.each([
  ["forbidden", "timeout", "retry"],
  ["forbidden", "forbidden", "confirm"],
  ["unauthorized", "compatibility_unverified", "confirm"],
  ["forbidden", "compatibility_unverified", "confirm"],
] as const)(
  "startup with discovery %s, and identity %s offers %s",
  async (discoveryCode, identityCode, action) => {
    const { original, disconnected } = await restartWithSavedSpace();
    const report = original.active!.report;
    const discovery: DiscoveryResult = {
      status: "denied",
      reason: "discovery_denied",
      server: null,
      error: { code: discoveryCode, dispatched: true, requestId: null },
      operations: {},
    };
    vi.mocked(desktopApi.check).mockResolvedValueOnce({
      ...disconnected,
      reports: [
        {
          ...report,
          compatibilityVerified: false,
          supportedOperations: [],
          discovery,
          connectionIdentity: {
            value: null,
            error: { code: identityCode, dispatched: true, requestId: null },
          },
        },
      ],
    });
    const user = userEvent.setup();
    render(<App />);
    if (action === "retry") {
      const recovered = { ...report, discovery };
      const checked = {
        ...original,
        active: { ...original.active!, report: recovered, scope: null },
        reports: [recovered],
      };
      vi.mocked(desktopApi.check)
        .mockResolvedValueOnce({ ...disconnected, reports: [recovered] })
        .mockResolvedValueOnce(checked);
      vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(original);
      await user.click(await screen.findByRole("button", { name: "Retry" }));
      await screen.findByRole("heading", { name: "Space overview" });
      expect(desktopApi.selectScope).toHaveBeenCalledWith(
        checked.active.generation,
        original.active!.scope!.scope_id,
      );
    } else {
      await screen.findByRole("heading", {
        name: "Confirm service connection",
      });
      expect(readSavedStartupContext()).toBeNull();
      expect(desktopApi.selectScope).not.toHaveBeenCalled();
    }
  },
);

test("list-only services show unavailable space selection on Home and Memories", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const report = {
    ...original.active!.report,
    supportedOperations: ["list_scopes"],
  };
  vi.mocked(desktopApi.state).mockResolvedValueOnce({
    ...original,
    active: { ...original.active!, report, scope: null },
    reports: [report],
  });
  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", {
    name: "Space selection is unavailable",
  });
  await user.click(screen.getByRole("button", { name: "Memories" }));
  expect(
    screen.getByRole("heading", { name: "Space selection is unavailable" }),
  ).toBeTruthy();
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
  await pasteInto(user, nameInput, "Memory service renamed");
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
  await pasteInto(user, nameInput, "Memory service edited");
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

test("preserves the saved profile for credential replacement after startup activation throws", async () => {
  globalThis.localStorage.setItem("desktop-language", "en");
  const original = verifiedStartupState();
  const profile = {
    ...original.profiles[0],
    credentialState: "session_only" as const,
  };
  original.profiles = [profile];
  const active = original.active!;
  const scope = active.scope!;
  const saved = { ...original, generation: 0, reports: [], active: null };
  const probed = { ...saved, reports: [active.report] };
  const editedProfile = { ...profile, revision: profile.revision + 1 };
  const edited = { ...saved, generation: 1, profiles: [editedProfile] };
  const editedReport = { ...active.report, revision: editedProfile.revision };
  const checked = {
    ...edited,
    generation: 2,
    reports: [editedReport],
    active: { ...active, generation: 2, report: editedReport, scope: null },
  };

  // Establish the identity-bound startup context through the UI.
  vi.mocked(desktopApi.state).mockResolvedValueOnce(original);
  const firstMount = render(<App />);
  await screen.findByRole("heading", { name: "Space overview" });
  firstMount.unmount();

  vi.mocked(desktopApi.state)
    .mockResolvedValueOnce(saved)
    .mockRejectedValue({ code: "storage" });
  vi.mocked(desktopApi.check)
    .mockResolvedValueOnce(probed)
    .mockRejectedValueOnce({ code: "credential_missing" })
    .mockResolvedValueOnce(checked);
  vi.mocked(desktopApi.save).mockResolvedValueOnce(edited);
  vi.mocked(desktopApi.scopes).mockResolvedValueOnce({ items: [scope] });
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce({
    ...checked,
    generation: 3,
    active: { ...checked.active, generation: 3, scope },
  });

  const user = userEvent.setup();
  render(<App />);
  await screen.findByRole("heading", { name: "Confirm service connection" });
  expect(desktopApi.check).toHaveBeenNthCalledWith(1, profile.id, false);
  expect(desktopApi.check).toHaveBeenNthCalledWith(2, profile.id, true);
  // The successful probe already holds the saved profile; another state read
  // is unavailable and should not be required to recover.
  expect(desktopApi.state).toHaveBeenCalledTimes(2);
  expect(
    screen.queryByRole("button", { name: "Reload local state" }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Select a memory space" }),
  ).toBeNull();

  await user.click(screen.getByRole("button", { name: "Manage connections" }));
  await user.click(await screen.findByRole("button", { name: "More actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Edit connection" }));
  const dialog = within(
    screen.getByRole("dialog", { name: "Edit connection" }),
  );
  await pasteInto(
    user,
    dialog.getByLabelText("Credential"),
    "replacement-fixture",
  );
  await user.click(dialog.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(desktopApi.save).toHaveBeenCalledWith(
    expect.objectContaining({
      id: profile.id,
      revision: profile.revision,
      keepCredential: false,
      credential: { secret: "replacement-fixture", storage: "session_only" },
    }),
  );

  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(
    screen.getByRole("menuitem", { name: "Use this connection" }),
  );
  const picker = await screen.findByRole("button", {
    name: "Select a memory space",
  });
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
  await user.click(picker);
  await user.click(
    await screen.findByRole("menuitemradio", { name: /Original space/ }),
  );
  expect(
    await screen.findByRole("button", {
      name: "Current memory space: Original space",
    }),
  ).toBeTruthy();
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
  await pasteInto(user, screen.getByLabelText("连接名称"), "本机服务");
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
  active.report.supportedOperations.push("get_scope");
  const disconnected = { ...connected, generation: 2, active: null };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  const check = deferredState();
  vi.mocked(desktopApi.check).mockReturnValueOnce(check.promise);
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
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(desktopApi.defaultScope).not.toHaveBeenCalled();
  expect(desktopApi.selectScope).not.toHaveBeenCalled();
});

test.each(["deleted", "edited"] as const)(
  "reconciles Quick Connect retryProfile when the saved profile is %s before retry",
  async (mutation) => {
    globalThis.localStorage.setItem("desktop-language", "en");
    const connected = connectedMemoryState();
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
      await pasteInto(user, nameInput, "Renamed service");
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
