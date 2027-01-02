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

import { useState } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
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

import { MemoryWorkspace } from "../src/app/MemoryWorkspace";
import {
  classifyMemoryReadError,
  isRetryableMemoryReadError,
  matchesExactArtifact,
  MemoryReadController,
  memoryReadContextKey,
} from "../src/app/memory-read-retry";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  AtomicMemoryDetail,
  DesktopState,
  MemorySearchResponse,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { pasteInto } from "./paste";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  cleanup();
  vi.resetAllMocks();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const emptyFact = { value: null, error: null };

function makeState(overrides?: {
  generation?: number;
  connectionId?: string;
  scopeId?: string;
  serverId?: string;
  principalId?: string;
  anonymousAccess?: boolean;
  supportedOperations?: string[];
}): DesktopState {
  const generation = overrides?.generation ?? 1;
  const connectionId = overrides?.connectionId ?? "connection-a";
  const scopeId = overrides?.scopeId ?? "scope-a";
  const serverId = overrides?.serverId ?? "server-a";
  const anonymousAccess = overrides?.anonymousAccess ?? false;
  const principal = anonymousAccess
    ? null
    : {
        type: "user" as const,
        id: overrides?.principalId ?? "alice",
        display_name: "Alice",
      };

  return {
    generation,
    profiles: [
      {
        id: connectionId,
        revision: 1,
        name: "Team Server",
        endpoint: "https://memory.example.com",
        authentication: anonymousAccess ? "unauthenticated_loopback" : "bearer",
        caPem: null,
        credentialState: anonymousAccess ? "not_required" : "stored",
      },
    ],
    reports: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
    active: {
      connectionId,
      generation,
      scope: {
        scope_id: scopeId,
        title: "Engineering space",
        summary: "",
        context_references: [],
        external_references: [],
        version: 1,
      },
      report: {
        connectionId,
        revision: 1,
        checkedAt: 1,
        liveness: { value: { status: "ok" }, error: null },
        readiness: emptyFact,
        identity: emptyFact,
        connectionIdentity: {
          value: {
            server_id: serverId,
            authentication: anonymousAccess ? "disabled" : "authenticated",
            access_mode: anonymousAccess ? "disabled" : "enforced",
            principal,
          },
          error: null,
        },
        capabilities: emptyFact,
        compatibilityVerified: true,
        anonymousAccess,
        supportedOperations: overrides?.supportedOperations ?? [
          "search_memory",
          "get_artifact_revision",
          "remember_memory",
          "replace_artifact",
          "get_atomic_memory_state",
          "change_atomic_memory_lifecycle",
        ],
      },
    },
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("memory-read-retry helper", () => {
  test("classifies transient, access-denied, context-lost, revision-unavailable, and other errors", () => {
    for (const code of [
      "timeout",
      "network",
      "server",
      "busy",
      "runtime_not_ready",
      "authentication_unavailable",
    ]) {
      expect(classifyMemoryReadError({ code }, "search")).toBe("transient");
      expect(classifyMemoryReadError({ code }, "detail")).toBe("transient");
      expect(isRetryableMemoryReadError({ code }, "search")).toBe(true);
      expect(isRetryableMemoryReadError({ code }, "detail")).toBe(true);
    }

    for (const code of ["unauthorized", "forbidden"]) {
      expect(classifyMemoryReadError({ code }, "search")).toBe("access_denied");
      expect(classifyMemoryReadError({ code }, "detail")).toBe("access_denied");
      expect(isRetryableMemoryReadError({ code }, "search")).toBe(false);
      expect(isRetryableMemoryReadError({ code }, "detail")).toBe(false);
    }

    for (const code of ["stale_context", "not_connected", "scope_required"]) {
      expect(classifyMemoryReadError({ code }, "search")).toBe("context_lost");
      expect(classifyMemoryReadError({ code }, "detail")).toBe("context_lost");
      expect(isRetryableMemoryReadError({ code }, "search")).toBe(false);
      expect(isRetryableMemoryReadError({ code }, "detail")).toBe(false);
    }

    expect(classifyMemoryReadError({ code: "not_found" }, "detail")).toBe(
      "revision_unavailable",
    );
    expect(isRetryableMemoryReadError({ code: "not_found" }, "detail")).toBe(
      false,
    );
    expect(classifyMemoryReadError({ code: "not_found" }, "search")).toBe(
      "other",
    );
    expect(isRetryableMemoryReadError({ code: "not_found" }, "search")).toBe(
      false,
    );

    for (const error of [
      { code: "invalid_response" },
      { code: "invalid_input" },
      { code: "conflict" },
      { code: "credential_missing" },
      null,
      undefined,
      new Error("boom"),
    ]) {
      expect(classifyMemoryReadError(error, "search")).toBe("other");
      expect(classifyMemoryReadError(error, "detail")).toBe("other");
      expect(isRetryableMemoryReadError(error, "search")).toBe(false);
      expect(isRetryableMemoryReadError(error, "detail")).toBe(false);
    }
  });

  test("verifies exact artifact reference identity without revision substitution", () => {
    const expected = {
      family: "atomic-memory",
      artifact_id: "mem-1",
      revision: 3,
    };
    expect(matchesExactArtifact({ ...expected }, expected)).toBe(true);
    expect(matchesExactArtifact({ ...expected, revision: 4 }, expected)).toBe(
      false,
    );
    expect(
      matchesExactArtifact({ ...expected, artifact_id: "mem-2" }, expected),
    ).toBe(false);
    expect(
      matchesExactArtifact({ ...expected, family: "other" }, expected),
    ).toBe(false);
  });

  test("changes context key on generation, connection, space, server, principal, or auth mode", () => {
    const base = makeState();
    const baseKey = memoryReadContextKey(base.active ?? undefined, "scope-a");
    // Benign checkedAt update preserves the context key.
    const refreshed = makeState();
    refreshed.active!.report.checkedAt = 999;
    expect(memoryReadContextKey(refreshed.active ?? undefined, "scope-a")).toBe(
      baseKey,
    );
    expect(
      memoryReadContextKey(
        makeState({ generation: 2 }).active ?? undefined,
        "scope-a",
      ),
    ).not.toBe(baseKey);
    expect(
      memoryReadContextKey(
        makeState({ connectionId: "connection-b" }).active ?? undefined,
        "scope-a",
      ),
    ).not.toBe(baseKey);
    expect(memoryReadContextKey(base.active ?? undefined, "scope-b")).not.toBe(
      baseKey,
    );
    expect(
      memoryReadContextKey(
        makeState({ serverId: "server-b" }).active ?? undefined,
        "scope-a",
      ),
    ).not.toBe(baseKey);
    expect(
      memoryReadContextKey(
        makeState({ principalId: "bob" }).active ?? undefined,
        "scope-a",
      ),
    ).not.toBe(baseKey);
    expect(
      memoryReadContextKey(
        makeState({ anonymousAccess: true }).active ?? undefined,
        "scope-a",
      ),
    ).not.toBe(baseKey);
  });

  test("deduplicates retry bursts synchronously and guards against stale target and context completions", () => {
    const controller = new MemoryReadController();
    const first = controller.tryStart("ctx-a", "query-1");
    expect(first).not.toBeNull();
    // Burst on same context + target is deduplicated synchronously.
    expect(controller.tryStart("ctx-a", "query-1")).toBeNull();
    expect(controller.tryStart("ctx-a", "query-1")).toBeNull();

    // After finishing, another retry is accepted.
    controller.finish(first!);
    const second = controller.tryStart("ctx-a", "query-1");
    expect(second).not.toBeNull();
    expect(controller.isCurrent(first!)).toBe(false);
    expect(controller.isCurrent(second!)).toBe(true);

    // Target change invalidates current attempt while keeping same context.
    controller.invalidate();
    expect(controller.isCurrent(second!)).toBe(false);
    expect(controller.matchesContext(second!)).toBe(true);

    // Finishing an older ticket does not clear a newer in-flight ticket.
    const third = controller.start("ctx-a", "query-2");
    controller.finish(second!);
    expect(controller.tryStart("ctx-a", "query-2")).toBeNull();
    expect(controller.isCurrent(third)).toBe(true);

    // Context switch invalidates both current and context checks.
    controller.invalidateContext("ctx-b");
    expect(controller.isCurrent(third)).toBe(false);
    expect(controller.matchesContext(third)).toBe(false);
    expect(controller.tryStart("ctx-b", "query-2")).not.toBeNull();
  });
});

describe("Desktop memory search retry", () => {
  test("preserves query on timeout, retries without editing, and handles results, empty state, and second transient failure", async () => {
    const state = makeState();
    const hit = {
      artifact: {
        family: "atomic-memory",
        artifact_id: "mem-retry",
        revision: 2,
      },
      text: "Recovered search hit",
      score: 0.95,
      matched_by: ["text"],
    };
    const searchRetry1 = deferred<MemorySearchResponse>();
    const searchSpy = vi
      .spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(searchRetry1.promise)
      .mockRejectedValueOnce({ code: "server" })
      .mockResolvedValueOnce({ hits: [hit] });
    const rememberSpy = vi.spyOn(desktopApi, "remember");
    const replaceSpy = vi.spyOn(desktopApi, "replaceAtomicMemory");
    const forgetSpy = vi.spyOn(desktopApi, "forgetAtomicMemory");

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    const searchInput = screen.getByRole<HTMLInputElement>("textbox", {
      name: "Search memories",
    });
    await pasteInto(user, searchInput, "quarterly");

    // Initial timeout preserves the entered query and exposes Retry.
    expect(await screen.findByText("The request timed out.")).toBeTruthy();
    expect(searchInput.value).toBe("quarterly");
    const retryButton = screen.getByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });
    expect(retryButton.type).toBe("button");
    expect(retryButton.disabled).toBe(false);

    // Burst of synchronous clicks produces strictly 1 in-flight retry request.
    fireEvent.click(retryButton);
    fireEvent.click(retryButton);
    fireEvent.click(retryButton);
    expect(searchSpy).toHaveBeenCalledTimes(2);
    expect(searchSpy).toHaveBeenLastCalledWith(1, "quarterly");

    // Visible progress while retrying.
    const busyButton = screen.getByRole<HTMLButtonElement>("button", {
      name: "Retrying…",
    });
    expect(busyButton.disabled).toBe(true);
    expect(busyButton.getAttribute("aria-busy")).toBe("true");
    expect(screen.getByRole("status").textContent).toContain(
      "Searching memories…",
    );

    // First retry fails with a second transient error -> Retry remains usable.
    await act(async () => searchRetry1.reject({ code: "network" }));
    expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
    expect(searchInput.value).toBe("quarterly");
    const secondRetryButton = screen.getByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });
    expect(secondRetryButton.disabled).toBe(false);

    // Keyboard activation via Enter retries again.
    secondRetryButton.focus();
    await user.keyboard("{Enter}");
    expect(
      await screen.findByText(
        "The Server cannot complete this request right now.",
      ),
    ).toBeTruthy();
    expect(searchSpy).toHaveBeenCalledTimes(3);

    // Keyboard activation via Space succeeds with fresh results.
    const thirdRetryButton = screen.getByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });
    thirdRetryButton.focus();
    await user.keyboard(" ");
    expect(
      await screen.findByRole("button", { name: "Recovered search hit" }),
    ).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(searchSpy).toHaveBeenCalledTimes(4);
    expect(rememberSpy).not.toHaveBeenCalled();
    expect(replaceSpy).not.toHaveBeenCalled();
    expect(forgetSpy).not.toHaveBeenCalled();
  });

  test("replaces search error with empty state when retry returns zero hits", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockResolvedValueOnce({ hits: [] });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "rare-token",
    );
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    expect(
      await screen.findByText("No memories match these conditions"),
    ).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("ignores stale search retry response after query change", async () => {
    const state = makeState();
    const staleRetry = deferred<MemorySearchResponse>();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(staleRetry.promise)
      .mockResolvedValueOnce({
        hits: [
          {
            artifact: {
              family: "atomic-memory",
              artifact_id: "mem-beta",
              revision: 1,
            },
            text: "Fresh beta memory",
            score: 1,
            matched_by: ["text"],
          },
        ],
      });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    const input = screen.getByRole("textbox", { name: "Search memories" });
    await pasteInto(user, input, "alpha");
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    // Edit query while retry is still pending.
    await user.clear(input);
    await pasteInto(user, input, "beta");
    expect(
      await screen.findByRole("button", { name: "Fresh beta memory" }),
    ).toBeTruthy();

    // Late resolution for old query must be ignored.
    await act(async () =>
      staleRetry.resolve({
        hits: [
          {
            artifact: {
              family: "atomic-memory",
              artifact_id: "mem-alpha",
              revision: 1,
            },
            text: "Stale alpha memory",
            score: 1,
            matched_by: ["text"],
          },
        ],
      }),
    );
    expect(screen.queryByText("Stale alpha memory")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Fresh beta memory" }),
    ).toBeTruthy();
  });

  test("ignores late transient search retry error after query change", async () => {
    const state = makeState();
    const staleRetry = deferred<MemorySearchResponse>();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(staleRetry.promise)
      .mockResolvedValueOnce({
        hits: [
          {
            artifact: {
              family: "atomic-memory",
              artifact_id: "mem-beta",
              revision: 1,
            },
            text: "Fresh beta memory",
            score: 1,
            matched_by: ["text"],
          },
        ],
      });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    const input = screen.getByRole("textbox", { name: "Search memories" });
    await pasteInto(user, input, "alpha");
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    await user.clear(input);
    await pasteInto(user, input, "beta");
    expect(
      await screen.findByRole("button", { name: "Fresh beta memory" }),
    ).toBeTruthy();

    await act(async () => staleRetry.reject({ code: "timeout" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Fresh beta memory" }),
    ).toBeTruthy();
  });

  test.each([
    ["space", makeState({ generation: 2, scopeId: "scope-b" })],
    ["connection", makeState({ generation: 2, connectionId: "connection-b" })],
    ["identity", makeState({ generation: 1, principalId: "bob" })],
  ] as const)(
    "ignores stale search retry success and error after %s changes",
    async (_kind, nextState) => {
      const initialState = makeState();
      const pendingRetry = deferred<MemorySearchResponse>();
      vi.spyOn(desktopApi, "search")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockReturnValueOnce(pendingRetry.promise);

      const user = userEvent.setup();
      const { rerender } = render(
        <TooltipProvider>
          <MemoryWorkspace state={initialState} language="en" />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "secret",
      );
      await user.click(await screen.findByRole("button", { name: "Retry" }));

      rerender(
        <TooltipProvider>
          <MemoryWorkspace state={nextState} language="en" />
        </TooltipProvider>,
      );

      await act(async () =>
        pendingRetry.resolve({
          hits: [
            {
              artifact: {
                family: "atomic-memory",
                artifact_id: "leaked",
                revision: 1,
              },
              text: "Leaked prior context result",
              score: 1,
              matched_by: ["text"],
            },
          ],
        }),
      );
      expect(screen.queryByText("Leaked prior context result")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );

  test.each([
    ["space", makeState({ generation: 2, scopeId: "scope-b" })],
    ["connection", makeState({ generation: 2, connectionId: "connection-b" })],
    ["identity", makeState({ generation: 1, principalId: "bob" })],
  ] as const)(
    "ignores stale search retry error (including 403) after %s changes",
    async (_kind, nextState) => {
      const initialState = makeState();
      const pendingRetry = deferred<MemorySearchResponse>();
      vi.spyOn(desktopApi, "search")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockReturnValueOnce(pendingRetry.promise);

      const user = userEvent.setup();
      const { rerender } = render(
        <TooltipProvider>
          <MemoryWorkspace state={initialState} language="en" />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "secret",
      );
      await user.click(await screen.findByRole("button", { name: "Retry" }));

      rerender(
        <TooltipProvider>
          <MemoryWorkspace state={nextState} language="en" />
        </TooltipProvider>,
      );

      await act(async () => pendingRetry.reject({ code: "forbidden" }));
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );

  test.each([
    ["unauthorized", "The Server requires a valid credential."],
    ["forbidden", "This identity cannot perform this operation."],
  ] as const)(
    "clears protected state and omits transient retry when search retry receives %s",
    async (code, expectedMessage) => {
      const state = makeState();
      const onState = vi.fn();
      vi.spyOn(desktopApi, "state").mockResolvedValue(state);
      vi.spyOn(desktopApi, "search")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockRejectedValueOnce({ code });

      const user = userEvent.setup();
      render(
        <TooltipProvider>
          <MemoryWorkspace state={state} language="en" onState={onState} />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "private",
      );
      await user.click(await screen.findByRole("button", { name: "Retry" }));

      expect(await screen.findByText(expectedMessage)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
      await waitFor(() => expect(onState).toHaveBeenCalled());
    },
  );

  test("renders context error without retry or false empty state when search retry receives stale_context", async () => {
    const state = makeState();
    const onState = vi.fn();
    vi.spyOn(desktopApi, "state").mockResolvedValue(state);
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockRejectedValueOnce({ code: "stale_context" });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" onState={onState} />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "stale-query",
    );
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    expect(
      await screen.findByText(
        "The connection or scope changed. Try the operation again.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("No memories match these conditions")).toBeNull();
    await waitFor(() => expect(onState).toHaveBeenCalled());
  });
});

describe("Desktop exact revision detail retry", () => {
  const rev3Ref = {
    family: "atomic-memory",
    artifact_id: "shared-mem",
    revision: 3,
  };
  const secondRef = {
    family: "atomic-memory",
    artifact_id: "other-mem",
    revision: 1,
  };

  test("preserves results and selection on timeout and retries exact revision 3 even after revision 4 is published", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
      hits: [
        {
          artifact: rev3Ref,
          text: "Shared policy rev 3 preview",
          score: 1,
          matched_by: ["text"],
        },
        {
          artifact: secondRef,
          text: "Other memory preview",
          score: 0.8,
          matched_by: ["text"],
        },
      ],
    });
    const retryDeferred = deferred<AtomicMemoryDetail>();
    const atomicEntrySpy = vi
      .spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(retryDeferred.promise);
    const stateReadSpy = vi.spyOn(desktopApi, "atomicMemoryState");
    const rememberSpy = vi.spyOn(desktopApi, "remember");
    const replaceSpy = vi.spyOn(desktopApi, "replaceAtomicMemory");
    const forgetSpy = vi.spyOn(desktopApi, "forgetAtomicMemory");

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "policy",
    );
    const row = await screen.findByRole("button", {
      name: "Shared policy rev 3 preview",
    });
    await user.click(row);

    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    expect(await panel.findByText("The request timed out.")).toBeTruthy();

    // Results list and selection are preserved.
    expect(row.getAttribute("data-selected")).toBe("true");
    expect(
      screen.getByRole("button", { name: "Other memory preview" }),
    ).toBeTruthy();

    // Burst of synchronous clicks produces strictly 1 in-flight exact-revision request.
    const retryButton = panel.getByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });
    fireEvent.click(retryButton);
    fireEvent.click(retryButton);
    fireEvent.click(retryButton);
    expect(atomicEntrySpy).toHaveBeenCalledTimes(2);
    expect(atomicEntrySpy).toHaveBeenLastCalledWith(1, rev3Ref);

    // Visible progress while retrying detail.
    const busyButton = panel.getByRole<HTMLButtonElement>("button", {
      name: "Retrying…",
    });
    expect(busyButton.disabled).toBe(true);
    expect(busyButton.getAttribute("aria-busy")).toBe("true");
    expect(panel.getByRole("status").textContent).toContain("Reading memory…");

    // Teammate published revision 4 on the server, but Retry resolves exact revision 3.
    await act(async () =>
      retryDeferred.resolve({
        artifact: rev3Ref,
        kind: "note",
        text: "Exact body of revision 3",
        source_refs: [],
      }),
    );

    expect(await panel.findByText("Exact body of revision 3")).toBeTruthy();
    await user.click(panel.getByRole("button", { name: "Revision details" }));
    expect(panel.getByText("3")).toBeTruthy();
    expect(stateReadSpy).not.toHaveBeenCalled();
    expect(rememberSpy).not.toHaveBeenCalled();
    expect(replaceSpy).not.toHaveBeenCalled();
    expect(forgetSpy).not.toHaveBeenCalled();
  });

  test("reports exact revision unavailable on 404 without substituting a later revision", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
      hits: [
        {
          artifact: rev3Ref,
          text: "Shared policy rev 3 preview",
          score: 1,
          matched_by: ["text"],
        },
      ],
    });
    const atomicEntrySpy = vi
      .spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockRejectedValueOnce({ code: "not_found" });
    const stateReadSpy = vi.spyOn(desktopApi, "atomicMemoryState");

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "policy",
    );
    await user.click(
      await screen.findByRole("button", {
        name: "Shared policy rev 3 preview",
      }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    await user.click(await panel.findByRole("button", { name: "Retry" }));

    expect(
      await panel.findByText("This revision is no longer available"),
    ).toBeTruthy();
    expect(
      panel.getByText(
        "Revision 3 of this memory could not be found. Desktop does not substitute a different revision.",
      ),
    ).toBeTruthy();
    expect(panel.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(atomicEntrySpy).toHaveBeenCalledTimes(2);
    expect(atomicEntrySpy).toHaveBeenLastCalledWith(1, rev3Ref);
    expect(stateReadSpy).not.toHaveBeenCalled();
  });

  test("rejects a mismatched revision returned on detail retry instead of displaying a later revision", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
      hits: [
        {
          artifact: rev3Ref,
          text: "Shared policy rev 3 preview",
          score: 1,
          matched_by: ["text"],
        },
      ],
    });
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockResolvedValueOnce({
        artifact: { ...rev3Ref, revision: 4 },
        kind: "note",
        text: "Substituted revision 4 body",
        source_refs: [],
      });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "policy",
    );
    await user.click(
      await screen.findByRole("button", {
        name: "Shared policy rev 3 preview",
      }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    await user.click(await panel.findByRole("button", { name: "Retry" }));

    expect(
      await panel.findByText(
        "The response does not match the verified contract.",
      ),
    ).toBeTruthy();
    expect(panel.queryByText("Substituted revision 4 body")).toBeNull();
  });

  test("ignores stale detail retry response when selection changes while pending", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
      hits: [
        {
          artifact: rev3Ref,
          text: "First memory",
          score: 1,
          matched_by: ["text"],
        },
        {
          artifact: secondRef,
          text: "Second memory",
          score: 0.9,
          matched_by: ["text"],
        },
      ],
    });
    const staleDetail = deferred<AtomicMemoryDetail>();
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(staleDetail.promise)
      .mockResolvedValueOnce({
        artifact: secondRef,
        kind: "note",
        text: "Exact body for second memory",
        source_refs: [],
      });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "memory",
    );
    await user.click(
      await screen.findByRole("button", { name: "First memory" }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    await user.click(await panel.findByRole("button", { name: "Retry" }));

    // Switch selection while retry for First memory is still pending.
    await user.click(screen.getByRole("button", { name: "Second memory" }));
    expect(await panel.findByText("Exact body for second memory")).toBeTruthy();

    // Late resolution for First memory must not overwrite Second memory.
    await act(async () =>
      staleDetail.resolve({
        artifact: rev3Ref,
        kind: "note",
        text: "Stale body for first memory",
        source_refs: [],
      }),
    );
    expect(panel.queryByText("Stale body for first memory")).toBeNull();
    expect(panel.getByText("Exact body for second memory")).toBeTruthy();
  });

  test.each(["timeout", "not_found"] as const)(
    "ignores late detail retry %s error when selection changes while pending",
    async (code) => {
      const state = makeState();
      vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
        hits: [
          {
            artifact: rev3Ref,
            text: "First memory",
            score: 1,
            matched_by: ["text"],
          },
          {
            artifact: secondRef,
            text: "Second memory",
            score: 0.9,
            matched_by: ["text"],
          },
        ],
      });
      const staleDetail = deferred<AtomicMemoryDetail>();
      vi.spyOn(desktopApi, "atomicEntry")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockReturnValueOnce(staleDetail.promise)
        .mockResolvedValueOnce({
          artifact: secondRef,
          kind: "note",
          text: "Exact body for second memory",
          source_refs: [],
        });

      const user = userEvent.setup();
      render(
        <TooltipProvider>
          <MemoryWorkspace state={state} language="en" />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "memory",
      );
      await user.click(
        await screen.findByRole("button", { name: "First memory" }),
      );
      const panel = within(
        await screen.findByRole("complementary", { name: "Memory details" }),
      );
      await user.click(await panel.findByRole("button", { name: "Retry" }));

      await user.click(screen.getByRole("button", { name: "Second memory" }));
      expect(
        await panel.findByText("Exact body for second memory"),
      ).toBeTruthy();

      await act(async () => staleDetail.reject({ code }));
      expect(panel.queryByRole("alert")).toBeNull();
      expect(panel.getByText("Exact body for second memory")).toBeTruthy();
    },
  );

  test("handles keyboard burst deduplication and second transient failure on detail retry", async () => {
    const state = makeState();
    vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
      hits: [
        {
          artifact: rev3Ref,
          text: "Shared policy rev 3 preview",
          score: 1,
          matched_by: ["text"],
        },
      ],
    });
    const retry1 = deferred<AtomicMemoryDetail>();
    const atomicEntrySpy = vi
      .spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(retry1.promise)
      .mockResolvedValueOnce({
        artifact: rev3Ref,
        kind: "note",
        text: "Recovered rev 3 after second failure",
        source_refs: [],
      });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "policy",
    );
    await user.click(
      await screen.findByRole("button", {
        name: "Shared policy rev 3 preview",
      }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    const retryButton = await panel.findByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });

    // Keyboard burst via Enter and Space produces strictly 1 in-flight retry request.
    retryButton.focus();
    await user.keyboard("{Enter}{Enter} ");
    expect(atomicEntrySpy).toHaveBeenCalledTimes(2);
    expect(atomicEntrySpy).toHaveBeenLastCalledWith(1, rev3Ref);

    // Second transient error re-enables Retry cleanly.
    await act(async () => retry1.reject({ code: "server" }));
    expect(
      await panel.findByText(
        "The Server cannot complete this request right now.",
      ),
    ).toBeTruthy();
    const usableRetry = panel.getByRole<HTMLButtonElement>("button", {
      name: "Retry",
    });
    expect(usableRetry.disabled).toBe(false);

    await user.click(usableRetry);
    expect(
      await panel.findByText("Recovered rev 3 after second failure"),
    ).toBeTruthy();
    expect(atomicEntrySpy).toHaveBeenCalledTimes(3);
  });

  test.each([
    ["space", makeState({ generation: 2, scopeId: "scope-b" })],
    ["connection", makeState({ generation: 2, connectionId: "connection-b" })],
    ["identity", makeState({ generation: 1, principalId: "bob" })],
  ] as const)(
    "ignores stale detail retry error after %s changes",
    async (_kind, nextState) => {
      const initial = makeState();
      vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
        hits: [
          {
            artifact: rev3Ref,
            text: "Scoped memory",
            score: 1,
            matched_by: ["text"],
          },
        ],
      });
      const pendingRetry = deferred<AtomicMemoryDetail>();
      vi.spyOn(desktopApi, "atomicEntry")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockReturnValueOnce(pendingRetry.promise);

      const user = userEvent.setup();
      const { rerender } = render(
        <TooltipProvider>
          <MemoryWorkspace state={initial} language="en" />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "scoped",
      );
      await user.click(
        await screen.findByRole("button", { name: "Scoped memory" }),
      );
      const panel = within(
        await screen.findByRole("complementary", { name: "Memory details" }),
      );
      await user.click(await panel.findByRole("button", { name: "Retry" }));

      rerender(
        <TooltipProvider>
          <MemoryWorkspace state={nextState} language="en" />
        </TooltipProvider>,
      );

      await act(async () => pendingRetry.reject({ code: "forbidden" }));
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );

  test.each([
    ["unauthorized", "The Server requires a valid credential."],
    ["forbidden", "This identity cannot perform this operation."],
  ] as const)(
    "clears protected results and follows access recovery when detail retry fails with %s",
    async (code, expectedMessage) => {
      const state = makeState();
      const onState = vi.fn();
      vi.spyOn(desktopApi, "state").mockResolvedValue(state);
      vi.spyOn(desktopApi, "search").mockResolvedValueOnce({
        hits: [
          {
            artifact: rev3Ref,
            text: "Protected search hit",
            score: 1,
            matched_by: ["text"],
          },
        ],
      });
      vi.spyOn(desktopApi, "atomicEntry")
        .mockRejectedValueOnce({ code: "timeout" })
        .mockRejectedValueOnce({ code });

      const user = userEvent.setup();
      render(
        <TooltipProvider>
          <MemoryWorkspace state={state} language="en" onState={onState} />
        </TooltipProvider>,
      );

      await pasteInto(
        user,
        screen.getByRole("textbox", { name: "Search memories" }),
        "protected",
      );
      await user.click(
        await screen.findByRole("button", { name: "Protected search hit" }),
      );
      const panel = within(
        await screen.findByRole("complementary", { name: "Memory details" }),
      );
      await user.click(await panel.findByRole("button", { name: "Retry" }));

      expect(await screen.findByText(expectedMessage)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
      expect(screen.queryByText("Protected search hit")).toBeNull();
      expect(
        screen.queryByRole("complementary", { name: "Memory details" }),
      ).toBeNull();
      await waitFor(() => expect(onState).toHaveBeenCalled());
    },
  );

  test("preserves existing lost-connection recovery when state refreshes as interrupted", async () => {
    const initial = makeState();
    const interrupted: DesktopState = {
      ...initial,
      generation: 2,
      active: null,
      retryGeneration: 1,
    };
    vi.spyOn(desktopApi, "search").mockRejectedValueOnce({ code: "network" });
    vi.spyOn(desktopApi, "state").mockResolvedValueOnce(interrupted);

    function Harness() {
      const [state, setState] = useState<DesktopState>(initial);
      return (
        <TooltipProvider>
          <MemoryWorkspace
            state={state}
            language="en"
            onState={(next) => setState(next)}
          />
        </TooltipProvider>
      );
    }

    const user = userEvent.setup();
    render(<Harness />);
    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "Search memories" }),
      "outage",
    );

    expect(
      await screen.findByText(
        "The connection was interrupted. Retry to return to your space.",
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
  });

  test("renders Chinese search retry, detail retry progress, and revision-unavailable copy", async () => {
    const state = makeState();
    const searchRetry = deferred<MemorySearchResponse>();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockReturnValueOnce(searchRetry.promise);
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({ code: "timeout" })
      .mockRejectedValueOnce({ code: "not_found" });

    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language="zh" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "搜索记忆" }),
      "规范",
    );
    expect(await screen.findByText("请求超时。")).toBeTruthy();
    const retrySearchBtn = screen.getByRole("button", { name: "重试" });
    await user.click(retrySearchBtn);
    expect(screen.getByRole("button", { name: "正在重试…" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("正在搜索记忆…");

    await act(async () =>
      searchRetry.resolve({
        hits: [
          {
            artifact: rev3Ref,
            text: "中文记忆规范",
            score: 1,
            matched_by: ["text"],
          },
        ],
      }),
    );
    await user.click(
      await screen.findByRole("button", { name: /中文记忆\s*规范/ }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "记忆详情" }),
    );
    expect(await panel.findByText("请求超时。")).toBeTruthy();
    await user.click(panel.getByRole("button", { name: "重试" }));
    expect(await panel.findByText("该版本已不可用")).toBeTruthy();
    expect(
      panel.getByText("未能找到这条记忆的第 3 版。桌面端不会用其他版本替代。"),
    ).toBeTruthy();
    expect(panel.queryByRole("button", { name: "重试" })).toBeNull();
  });
});
