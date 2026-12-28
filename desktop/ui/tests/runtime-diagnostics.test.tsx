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
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, test, vi } from "vitest";
import { invoke, isTauri } from "@tauri-apps/api/core";
import type {
  ActiveView,
  DesktopState,
  HealthResponse,
  OpsInspectionReply,
  OpsLocalModelStatusReply,
  OpsReferences,
  ObservedOperation,
  ReadinessStatus,
  RuntimeCapabilities,
  RuntimeFact,
  SessionSummary,
} from "../src/generated/ipc";
import { App } from "../src/app/App";
import { defaultDesktopPreferences } from "../src/app/desktop-preferences";
import {
  diagnosticsMessages,
  runtimeLabel,
} from "../src/app/diagnostics-messages";
import { RuntimeDiagnostics } from "../src/app/RuntimeDiagnostics";
import { SettingsPage } from "../src/app/SettingsPage";

vi.mock("@tauri-apps/api/core", () => ({
  invoke: vi.fn(),
  isTauri: vi.fn(() => false),
}));
vi.mock("@tauri-apps/plugin-opener", () => ({
  openUrl: vi.fn().mockResolvedValue(undefined),
}));

afterEach(() => {
  cleanup();
  globalThis.localStorage.clear();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.mocked(isTauri).mockReturnValue(false);
});

function makeActiveView(overrides?: {
  generation?: number;
  connectionId?: string;
  scopeId?: string;
  supportedOperations?: string[];
}): ActiveView {
  const generation = overrides?.generation ?? 7;
  const connectionId = overrides?.connectionId ?? "conn-1";
  const scopeId = overrides?.scopeId ?? "scope-alpha";
  const supportedOperations = overrides?.supportedOperations ?? [
    "get_readiness",
    "get_capabilities",
    "remember_memory",
    "search_memory",
  ];
  return {
    connectionId,
    generation,
    report: {
      connectionId,
      revision: 1,
      checkedAt: 1_760_000_000,
      liveness: { value: { status: "ok" }, error: null },
      readiness: { value: null, error: null },
      identity: { value: null, error: null },
      capabilities: { value: null, error: null },
      compatibilityVerified: true,
      anonymousAccess: true,
      supportedOperations,
    },
    scope: {
      scope_id: scopeId,
      title: "Project Alpha",
      summary: "",
      parent_scope_id: null,
      context_references: [],
      external_references: [],
      version: 1,
    },
  };
}

function makeLivenessFact(
  checkedAt = 1_760_000_100,
): RuntimeFact<HealthResponse> {
  return {
    checkedAt,
    fact: { value: { status: "ok" }, error: null },
  };
}

function makeCapabilitiesFact(
  overrides?: Partial<RuntimeCapabilities>,
  checkedAt = 1_760_000_101,
): RuntimeFact<RuntimeCapabilities> {
  return {
    checkedAt,
    fact: {
      value: {
        memory_extraction: true,
        handoff_generation: false,
        search_modes: ["auto", "fts", "hybrid"],
        extraction: {
          configuration: "configured",
          background: {
            location: "local",
            role: "leader",
            state: "running",
            automatic_processing_enabled: true,
          },
          observation: {
            status: "observed",
            since: "2026-10-01T00:00:00Z",
            last_success_at: "2026-10-01T01:00:00Z",
            last_failure: {
              code: "model_timeout",
              stage: "inference",
              occurred_at: "2026-10-01T00:30:00Z",
            },
          },
        },
        ...overrides,
      },
      error: null,
    },
  };
}

function makeLocalInspection(
  overrides?: Partial<OpsInspectionReply>,
): OpsInspectionReply {
  return {
    outcome: "succeeded",
    components: {
      support: "supported",
      registration: "installed",
      definition: "current",
      managerOwnership: "owned",
      manager: "active",
      liveness: "live",
      resources: "present",
      configuration: "valid",
      maintenance: "database_ready",
      installationStage: "complete",
    },
    ...overrides,
  };
}

function makeSessionSummary(
  overrides?: Partial<SessionSummary>,
): SessionSummary {
  return {
    schemaVersion: 2,
    sessionStartedAtMs: Date.UTC(2026, 9, 1, 8, 0, 0),
    windowStartedAtMs: Date.UTC(2026, 9, 1, 8, 5, 0),
    generatedAtMs: Date.UTC(2026, 9, 1, 8, 10, 0),
    capacity: 512,
    evicted: 0,
    droppedSinceStart: 0,
    coverage: {
      desktopSessionOnly: true,
      persistenceEvidence: false,
      httpOperations: ["get_liveness", "get_capabilities", "remember_memory"],
      userOperations: ["remember_memory", "search_memory"],
      identityChecksIncluded: true,
      installerOps: true,
    },
    operations: [
      {
        unit: "http_request",
        operation: "get_liveness",
        outcomes: { success: 3, failure: 1, cancelled: 0, unknown: 0 },
        sampleCount: 4,
        minDurationMs: 5.2,
        meanDurationMs: 12.4,
        maxDurationMs: 28.9,
      },
      {
        unit: "user_operation",
        operation: "remember_memory",
        outcomes: { success: 2, failure: 1, cancelled: 1, unknown: 1 },
        sampleCount: 5,
        minDurationMs: 18.0,
        meanDurationMs: 42.5,
        maxDurationMs: 91.2,
      },
    ],
    recent: [
      {
        unit: "http_request",
        operation: "get_liveness",
        outcome: "success",
        completedAtMs: Date.UTC(2026, 9, 1, 8, 9, 0),
        durationMs: 10.0,
        httpStatus: 200,
        errorCode: null,
      },
    ],
    installerOps: {
      capacity: 64,
      evicted: 0,
      droppedSinceStart: 0,
      recent: [
        {
          action: "apply",
          operationId: "op-uuid-0001",
          attempt: 1,
          phase: "complete",
          attemptPhase: "finished",
          outcome: "succeeded",
          errorCode: null,
          bridgeError: null,
          observedAtMs: Date.UTC(2026, 9, 1, 8, 6, 0),
        },
      ],
    },
    ...overrides,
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

async function openSection(name: string) {
  await userEvent.click(screen.getByRole("button", { name }));
}

describe("Runtime status & session diagnostics", () => {
  test("opening diagnostics from Settings loads only the selected section without probing readiness", async () => {
    const user = userEvent.setup();
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return makeLivenessFact();
        case "observe_runtime_capabilities":
          return makeCapabilitiesFact();
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(
      <SettingsPage
        preferences={{ ...defaultDesktopPreferences, language: "en" }}
        active={makeActiveView()}
        onPreferenceChange={() => {}}
      />,
    );

    // Merely opening Settings must not invoke runtime/session/readiness IPC.
    expect(invoke).not.toHaveBeenCalled();

    const trigger = screen.getByRole("button", {
      name: /Runtime status & session diagnostics/,
    });
    await user.click(trigger);

    expect(
      await screen.findByRole("heading", {
        name: "Runtime status & session diagnostics",
      }),
    ).toBeTruthy();
    expect(invoke).not.toHaveBeenCalled();
    await openSection("Connected Server");
    expect(await screen.findByText("API process responded")).toBeTruthy();
    expect(screen.getByText("Automatic / Full text / Hybrid")).toBeTruthy();
    expect(
      screen.getByText(/Process-level facts do not represent/),
    ).toBeTruthy();
    expect(screen.getByText("Model timed out")).toBeTruthy();

    const calledCommands = vi.mocked(invoke).mock.calls.map(([cmd]) => cmd);
    expect(calledCommands).toContain("observe_runtime_liveness");
    expect(calledCommands).toContain("observe_runtime_capabilities");
    expect(calledCommands).not.toContain("ops_inspect");
    expect(calledCommands).not.toContain("session_summary");
    expect(calledCommands).not.toContain("probe_runtime_readiness");
    expect(calledCommands).not.toContain("probe_readiness");

    // Manual Refresh runtime status must also never probe readiness.
    await user.click(
      screen.getByRole("button", { name: "Refresh runtime status" }),
    );
    await waitFor(() =>
      expect(
        vi
          .mocked(invoke)
          .mock.calls.filter(([cmd]) => cmd === "observe_runtime_liveness"),
      ).toHaveLength(2),
    );
    expect(
      vi
        .mocked(invoke)
        .mock.calls.some(
          ([cmd]) =>
            cmd === "probe_runtime_readiness" || cmd === "probe_readiness",
        ),
    ).toBe(false);

    await openSection("Local service (read-only)");
    expect(await screen.findByText("Owned by PowerContext")).toBeTruthy();
    await openSection("This session");
    expect(await screen.findByText("op-uuid-0001")).toBeTruthy();
    expect(screen.queryByText("Owned by PowerContext")).toBeNull();

    // Back returns to Settings and restores focus to the entry button.
    await user.click(screen.getByRole("button", { name: "Back to Settings" }));
    const restoredTrigger = await screen.findByRole("button", {
      name: /Runtime status & session diagnostics/,
    });
    expect(document.activeElement).toBe(restoredTrigger);
  });

  test("explicit Check readiness triggers probeRuntimeReadiness with disclosure and handles success and failure", async () => {
    const user = userEvent.setup();
    let probeAttempt = 0;
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return makeLivenessFact();
        case "observe_runtime_capabilities":
          return makeCapabilitiesFact();
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        case "probe_runtime_readiness": {
          probeAttempt += 1;
          if (probeAttempt === 1) {
            return {
              checkedAt: 1_760_000_200,
              fact: { value: "ready" as ReadinessStatus, error: null },
            } satisfies RuntimeFact<ReadinessStatus>;
          }
          return {
            checkedAt: 1_760_000_250,
            fact: {
              value: null,
              error: {
                code: "runtime_not_ready",
                requestId: null,
                dispatched: true,
              },
            },
          } satisfies RuntimeFact<ReadinessStatus>;
        }
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(
      <RuntimeDiagnostics
        active={makeActiveView({ generation: 9 })}
        language="en"
      />,
    );

    await openSection("Connected Server");
    await screen.findByText("API process responded");

    const checkBtn = screen.getByRole("button", { name: "Check readiness" });
    const describedById = checkBtn.getAttribute("aria-describedby");
    expect(describedById).toBeTruthy();
    expect(document.getElementById(describedById!)?.textContent).toContain(
      "probe configured models and dependencies",
    );
    expect(
      vi
        .mocked(invoke)
        .mock.calls.filter(([cmd]) => cmd === "probe_runtime_readiness"),
    ).toHaveLength(0);

    await user.click(checkBtn);
    expect(await screen.findByText("Ready")).toBeTruthy();
    expect(invoke).toHaveBeenCalledWith("probe_runtime_readiness", {
      generation: 9,
    });

    // Second explicit check returns 503 runtime_not_ready fact.
    await user.click(checkBtn);
    expect(
      await screen.findByText("Server reported not ready or overloaded (503)"),
    ).toBeTruthy();
  });

  test("allows an explicit readiness probe after denied discovery with verified identity", async () => {
    const active = makeActiveView({
      supportedOperations: ["get_connection_identity"],
    });
    active.report.anonymousAccess = false;
    active.report.connectionIdentity = {
      value: {
        server_id: "server-alpha",
        authentication: "authenticated",
        access_mode: "enforced",
        principal: { type: "user", id: "reader" },
      },
      error: null,
    };
    active.report.discovery = {
      status: "denied",
      reason: "discovery_denied",
      error: { code: "forbidden", requestId: null, dispatched: true },
      server: null,
      operations: {
        get_readiness: { status: "attemptable", reason: "discovery_denied" },
      },
    };
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return makeLivenessFact();
        case "observe_runtime_capabilities":
          return makeCapabilitiesFact();
        case "probe_runtime_readiness":
          return {
            checkedAt: 1_760_000_200,
            fact: { value: "ready", error: null },
          } satisfies RuntimeFact<ReadinessStatus>;
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(<RuntimeDiagnostics active={active} language="en" />);
    await openSection("Connected Server");
    await screen.findByText("API process responded");
    const target = { generation: active.generation };
    expect(invoke).not.toHaveBeenCalledWith("probe_runtime_readiness", target);
    await userEvent.click(
      screen.getByRole("button", { name: "Check readiness" }),
    );
    expect(invoke).toHaveBeenCalledWith("probe_runtime_readiness", target);
    expect(await screen.findByText("Ready")).toBeTruthy();
  });

  test.each(["Check readiness", "Connected Server"])(
    "keeps keyboard focus on %s after a cancelled probe settles",
    async (expectedFocus) => {
      const user = userEvent.setup();
      const probe = deferred<RuntimeFact<ReadinessStatus>>();
      vi.mocked(invoke).mockImplementation(async (command) => {
        switch (command) {
          case "observe_runtime_liveness":
            return makeLivenessFact();
          case "observe_runtime_capabilities":
            return makeCapabilitiesFact();
          case "probe_runtime_readiness":
            return probe.promise;
          case "cancel_runtime_reads":
            return undefined;
          default:
            throw new Error(`Unexpected IPC command: ${String(command)}`);
        }
      });

      render(<RuntimeDiagnostics active={makeActiveView()} language="en" />);
      await openSection("Connected Server");
      await screen.findByText("API process responded");
      const trigger = screen.getByRole<HTMLButtonElement>("button", {
        name: "Check readiness",
      });
      await user.click(trigger);
      screen.getByRole("button", { name: "Cancel request" }).focus();
      await user.keyboard("{Enter}");
      expect(invoke).toHaveBeenCalledWith("cancel_runtime_reads", {
        generation: 7,
      });
      expect(trigger.disabled).toBe(true);
      const section = screen.getByRole("button", { name: "Connected Server" });
      if (expectedFocus === "Connected Server") section.focus();
      probe.reject({
        code: "stale_context",
        requestId: null,
        dispatched: true,
      });
      await screen.findByText("Server observation request cancelled.");
      expect(trigger.disabled).toBe(false);
      expect(document.activeElement).toBe(
        expectedFocus === "Connected Server" ? section : trigger,
      );
    },
  );

  test("shows read-only local service facts separately even when disconnected and provides link to Services & Agents without mutation controls", async () => {
    const user = userEvent.setup();
    const onManageServices = vi.fn();
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary({ recent: [], operations: [] });
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(
      <RuntimeDiagnostics
        active={null}
        language="en"
        onManageServices={onManageServices}
      />,
    );

    await openSection("Connected Server");
    expect(await screen.findByText("No Server connected")).toBeTruthy();
    await openSection("Local service (read-only)");
    expect(await screen.findByText("Owned by PowerContext")).toBeTruthy();
    expect(screen.getByText("Responding")).toBeTruthy();

    // No lifecycle mutation buttons duplicated here.
    expect(screen.queryByRole("button", { name: /Start service/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /Stop service/i })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Restart service/i }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /Install local/i })).toBeNull();

    const manageLinks = screen.getAllByRole("button", {
      name: "Manage in Services & Agents",
    });
    await user.click(manageLinks[0]);
    expect(onManageServices).toHaveBeenCalledTimes(1);
  });

  test("handles unavailable local service inspection gracefully without breaking diagnostics", async () => {
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "ops_inspect":
          throw "unavailable";
        case "session_summary":
          return makeSessionSummary();
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(<RuntimeDiagnostics active={null} language="en" />);

    await openSection("Local service (read-only)");
    expect(
      await screen.findByText(
        "Local service inspection is unavailable or incomplete",
      ),
    ).toBeTruthy();
    // Session summary still renders cleanly.
    await openSection("This session");
    expect(await screen.findByText("op-uuid-0001")).toBeTruthy();
  });

  test("handles 403 observation permission denial independently without breaking liveness, local service facts, or session summary", async () => {
    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return makeLivenessFact();
        case "observe_runtime_capabilities":
          return {
            checkedAt: 1_760_000_102,
            fact: {
              value: null,
              error: { code: "forbidden", requestId: null, dispatched: true },
            },
          } satisfies RuntimeFact<RuntimeCapabilities>;
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(<RuntimeDiagnostics active={makeActiveView()} language="en" />);

    await openSection("Connected Server");
    expect(await screen.findByText("API process responded")).toBeTruthy();
    expect(
      await screen.findByText("Server observation access was denied (403)"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        /Server observation permission is independent of Memory/,
      ),
    ).toBeTruthy();
    await openSection("Local service (read-only)");
    expect(await screen.findByText("Owned by PowerContext")).toBeTruthy();
    await openSection("This session");
    const userOpsRegion = screen.getByRole("region", {
      name: "User operations (native boundary)",
    });
    expect(within(userOpsRegion).getByText("Save Memory")).toBeTruthy();
  });

  test("supports session summary display, reset confirmation, explicit diagnostic preview, and clipboard copy success/failure", async () => {
    const user = userEvent.setup();
    const redactedText = JSON.stringify(
      { schemaVersion: 2, capacity: 512, recent: [] },
      null,
      2,
    );
    let summaryCall = 0;
    const writeText = vi
      .fn()
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error("clipboard blocked"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary": {
          summaryCall += 1;
          return summaryCall === 1
            ? makeSessionSummary({ evicted: 2, droppedSinceStart: 1 })
            : makeSessionSummary({
                evicted: 0,
                droppedSinceStart: 1,
                operations: [],
                recent: [],
              });
        }
        case "preview_session_diagnostics":
          return redactedText;
        case "reset_session_observations":
          return undefined;
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(<RuntimeDiagnostics active={null} language="en" />);

    await openSection("This session");
    // Incomplete coverage warning when evicted/dropped > 0.
    expect(
      await screen.findByText("Observation coverage is incomplete"),
    ).toBeTruthy();
    const userOpsRegion = screen.getByRole("region", {
      name: "User operations (native boundary)",
    });
    expect(within(userOpsRegion).getByText("Save Memory")).toBeTruthy();
    expect(within(userOpsRegion).getByText("Uncertain")).toBeTruthy();
    expect(within(userOpsRegion).getByText("Mean (ms)")).toBeTruthy();

    // Preview diagnostics opens modal with exact native allowlisted text.
    await user.click(
      screen.getByRole("button", { name: "Preview diagnostics" }),
    );
    const previewDialog = await screen.findByRole("dialog", {
      name: "Safe diagnostic summary preview",
    });
    const textarea = (await within(previewDialog).findByRole("textbox", {
      name: "Safe diagnostic text to copy",
    })) as HTMLTextAreaElement;
    expect(textarea.readOnly).toBe(true);
    expect(textarea.value).toBe(redactedText);

    // Explicit copy succeeds and reports accessible status.
    await user.click(
      within(previewDialog).getByRole("button", { name: "Copy diagnostics" }),
    );
    expect(writeText).toHaveBeenCalledWith(redactedText);
    expect(
      await within(previewDialog).findByText(
        "Safe diagnostic summary copied to clipboard.",
      ),
    ).toBeTruthy();

    // Clipboard failure shows error alert while preserving original text.
    await user.click(
      within(previewDialog).getByRole("button", { name: "Copy diagnostics" }),
    );
    expect(
      await within(previewDialog).findByText(
        "Copy failed. Select the text above and copy it manually.",
      ),
    ).toBeTruthy();
    expect(textarea.value).toBe(redactedText);

    await user.click(
      within(previewDialog).getAllByRole("button", {
        name: "Close preview",
      })[0],
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // Reset requires confirmation and reloads summary while preserving lifetime drop count.
    await user.click(
      screen.getByRole("button", { name: "Reset session summary" }),
    );
    const confirmDialog = await screen.findByRole("alertdialog", {
      name: "Reset session summary",
    });
    expect(
      within(confirmDialog).getByText(
        /Memory and running operations are unaffected/,
      ),
    ).toBeTruthy();
    await user.click(
      within(confirmDialog).getByRole("button", { name: "Reset summary" }),
    );
    expect(invoke).toHaveBeenCalledWith("reset_session_observations");
    expect(
      await screen.findByText(
        "Session summary reset. Memory and running operations are unaffected.",
      ),
    ).toBeTruthy();
    expect(
      await screen.findByText("No completed observations in this window yet"),
    ).toBeTruthy();
  });

  test("context switch cancels in-flight runtime reads and prevents stale observations from leaking across connections", async () => {
    const gen1Liveness = deferred<RuntimeFact<HealthResponse>>();
    const gen1Capabilities = deferred<RuntimeFact<RuntimeCapabilities>>();

    vi.mocked(invoke).mockImplementation(async (command, args) => {
      const payload = args as { generation?: number } | undefined;
      switch (command) {
        case "observe_runtime_liveness":
          return payload?.generation === 1
            ? gen1Liveness.promise
            : makeLivenessFact(1_760_000_900);
        case "observe_runtime_capabilities":
          return payload?.generation === 1
            ? gen1Capabilities.promise
            : makeCapabilitiesFact({
                memory_extraction: false,
                handoff_generation: true,
                search_modes: ["fts"],
                extraction: null,
              });
        case "cancel_runtime_reads":
          return undefined;
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    const { rerender } = render(
      <RuntimeDiagnostics
        active={makeActiveView({
          generation: 1,
          connectionId: "conn-old",
          scopeId: "scope-old",
        })}
        language="en"
      />,
    );

    await openSection("Connected Server");
    await waitFor(() =>
      expect(invoke).toHaveBeenCalledWith("observe_runtime_liveness", {
        generation: 1,
      }),
    );

    // Switch to a new connection generation while generation 1 requests are still pending.
    rerender(
      <RuntimeDiagnostics
        active={makeActiveView({
          generation: 2,
          connectionId: "conn-new",
          scopeId: "scope-new",
        })}
        language="en"
      />,
    );

    expect(invoke).toHaveBeenCalledWith("cancel_runtime_reads", {
      generation: 1,
    });
    expect(await screen.findByText("Full text")).toBeTruthy();
    expect(
      screen.getByText(
        "This Server does not report memory extraction observations.",
      ),
    ).toBeTruthy();

    // Now resolve the stale generation 1 promises; old capabilities must NOT overwrite generation 2.
    gen1Liveness.resolve(makeLivenessFact(1_760_000_001));
    gen1Capabilities.resolve(
      makeCapabilitiesFact({
        search_modes: ["vector"],
      }),
    );
    await waitFor(() => expect(screen.queryByText("Vector")).toBeNull());
    expect(screen.getByText("Full text")).toBeTruthy();
  });

  test("app shell keeps four primary navigation items and supports jumping to diagnostics from Services & Agents in Chinese", async () => {
    const user = userEvent.setup();
    globalThis.localStorage.setItem("desktop-language", "zh");
    const active = makeActiveView({ generation: 3 });
    const desktopState: DesktopState = {
      generation: 3,
      profiles: [
        {
          id: "conn-2",
          revision: 1,
          name: "Other Service",
          endpoint: "http://127.0.0.1:8001",
          authentication: "unauthenticated_loopback",
          caPem: null,
          credentialState: "not_required",
        },
        {
          id: "conn-1",
          revision: 1,
          name: "Local Service",
          endpoint: "http://127.0.0.1:8000",
          authentication: "unauthenticated_loopback",
          caPem: null,
          credentialState: "not_required",
        },
      ],
      reports: [active.report],
      active,
      pendingCredentialCleanup: 0,
      lastWrite: null,
    };

    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "desktop_state":
          return desktopState;
        case "ops_references":
          return {
            bindingAvailable: false,
            loginStartChoice: false,
            operations: [],
          } satisfies OpsReferences;
        case "ops_local_model_status":
          return { outcome: "succeeded" } satisfies OpsLocalModelStatusReply;
        case "get_stats":
          return {
            selection: { mode: "exact", scope_ids: ["scope-alpha"] },
            scope_ids: ["scope-alpha"],
            as_of: "2026-10-01T00:00:00Z",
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
              memory: {
                entries: { total: 0, active: 0, inactive: 0, by_kind: [] },
              },
            },
            usage: {
              period: {
                preset: "7d",
                start_date: "2026-09-25",
                end_date: "2026-10-01",
                timezone: "UTC",
              },
              totals: {
                generation: {
                  requests: 0,
                  input_tokens: 0,
                  output_tokens: 0,
                },
                embedding: { requests: 0, input_tokens: 0, output_tokens: 0 },
              },
              by_purpose: [],
              daily: [],
            },
            recall: {
              period: {
                preset: "7d",
                start_date: "2026-09-25",
                end_date: "2026-10-01",
                timezone: "UTC",
              },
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
        case "observe_runtime_liveness":
          return makeLivenessFact();
        case "observe_runtime_capabilities":
          return makeCapabilitiesFact();
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        default:
          return undefined;
      }
    });

    render(<App />);

    // Verify no fifth top-level navigation item was introduced.
    const nav = screen.getByRole("navigation", { name: "导航菜单" });
    expect(within(nav).getAllByRole("button")).toHaveLength(3);

    // Jump from Services & Agents to Runtime status & session diagnostics.
    await user.click(within(nav).getByRole("button", { name: "服务与 Agent" }));
    const jumpLink = await screen.findByRole("button", {
      name: "查看运行状态与会话诊断",
    });
    await user.click(jumpLink);

    expect(
      await screen.findByRole("heading", { name: "运行状态与会话诊断" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: /^当前服务: Local Service,/ }),
    ).toBeTruthy();
    await openSection("当前连接的 Server");
    expect(await screen.findByText("API 进程有响应")).toBeTruthy();
    expect(screen.getByRole("button", { name: "检查就绪状态" })).toBeTruthy();
    expect(
      vi
        .mocked(invoke)
        .mock.calls.some(
          ([cmd]) =>
            cmd === "probe_runtime_readiness" || cmd === "probe_readiness",
        ),
    ).toBe(false);
    await user.click(screen.getByRole("button", { name: "返回设置" }));
    expect(screen.queryByRole("button", { name: /^当前服务:/ })).toBeNull();
  });

  test("allows cancelling in-flight runtime reads and handles unqualified readiness and unsupported session schema", async () => {
    const user = userEvent.setup();
    const pendingLiveness = deferred<RuntimeFact<HealthResponse>>();
    const pendingCapabilities = deferred<RuntimeFact<RuntimeCapabilities>>();

    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return pendingLiveness.promise;
        case "observe_runtime_capabilities":
          return pendingCapabilities.promise;
        case "cancel_runtime_reads":
          return undefined;
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary({ schemaVersion: 99 });
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(
      <RuntimeDiagnostics
        active={makeActiveView({
          generation: 11,
          supportedOperations: ["get_capabilities"],
        })}
        language="en"
      />,
    );

    await openSection("Connected Server");
    expect(
      await screen.findByText(
        "Readiness probing is not qualified for this connection.",
      ),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Check readiness" }),
    ).toBeNull();
    const cancelButton = screen.getByRole("button", { name: "Cancel request" });
    await user.click(cancelButton);
    expect(invoke).toHaveBeenCalledWith("cancel_runtime_reads", {
      generation: 11,
    });

    pendingLiveness.reject({
      code: "stale_context",
      requestId: null,
      dispatched: true,
    });
    pendingCapabilities.reject({
      code: "stale_context",
      requestId: null,
      dispatched: true,
    });

    expect(
      await screen.findByText("Server observation request cancelled."),
    ).toBeTruthy();
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "Refresh runtime status" }),
    );
    await openSection("This session");
    expect(
      await screen.findByText("This summary version cannot be displayed"),
    ).toBeTruthy();
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: "Preview diagnostics",
      }).disabled,
    ).toBe(true);
  });

  test("guards runtimeLabel against prototype keys and renders non-ok liveness status honestly", async () => {
    expect(runtimeLabel("en", "__proto__")).toBe("Unknown");
    expect(runtimeLabel("en", "toString")).toBe("Unknown");
    expect(runtimeLabel("zh", "constructor")).toBe("未知");

    vi.mocked(invoke).mockImplementation(async (command) => {
      switch (command) {
        case "observe_runtime_liveness":
          return {
            checkedAt: 1_760_000_100,
            fact: { value: { status: "degraded" }, error: null },
          } satisfies RuntimeFact<HealthResponse>;
        case "observe_runtime_capabilities":
          return makeCapabilitiesFact({ extraction: null });
        case "ops_inspect":
          return makeLocalInspection();
        case "session_summary":
          return makeSessionSummary();
        default:
          throw new Error(`Unexpected IPC command: ${String(command)}`);
      }
    });

    render(<RuntimeDiagnostics active={makeActiveView()} language="en" />);

    await openSection("Connected Server");
    expect(await screen.findByText("Degraded")).toBeTruthy();
    expect(screen.queryByText("API process responded")).toBeNull();
  });

  test("provides bilingual labels for every observed operation in the current IPC contract", () => {
    const operations: ObservedOperation[] = [
      "list_atomic_memories",
      "replace_artifact",
      "get_atomic_memory_state",
      "change_atomic_memory_lifecycle",
    ];

    for (const operation of operations) {
      expect(diagnosticsMessages.zh.operations[operation]).toBeTruthy();
      expect(diagnosticsMessages.en.operations[operation]).toBeTruthy();
    }
  });
});
