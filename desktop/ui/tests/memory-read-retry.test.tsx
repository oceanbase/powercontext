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

// Simulated IPC tests for Memory search and exact-revision detail retry flows.
// These verify Desktop frontend behavior under mocked Tauri IPC failures rather
// than live Server execution.

import { StrictMode, useState } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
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
import { MemoryWorkspaceContent } from "../src/app/MemoryWorkspaceContent";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  ArtifactReference,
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

function buildConnectedState(overrides?: {
  generation?: number;
  connectionId?: string;
  scopeId?: string;
  serverId?: string;
  principalId?: string | null;
  supportedOperations?: string[];
}): DesktopState {
  const generation = overrides?.generation ?? 1;
  const connectionId = overrides?.connectionId ?? "connection-a";
  const scopeId = overrides?.scopeId ?? "scope-a";
  const serverId = overrides?.serverId ?? "server-a";
  const principalId = overrides?.principalId ?? null;
  return {
    generation,
    profiles: [],
    reports: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
    active: {
      connectionId,
      generation,
      scope: {
        scope_id: scopeId,
        title: "Test scope",
        summary: "",
        context_references: [],
        external_references: [],
        version: 1,
      },
      report: {
        connectionId,
        revision: 1,
        checkedAt: 1,
        liveness: emptyFact,
        readiness: emptyFact,
        identity: emptyFact,
        connectionIdentity: {
          value: {
            server_id: serverId,
            authentication: principalId ? "authenticated" : "disabled",
            access_mode: principalId ? "enforced" : "disabled",
            principal: principalId ? { type: "user", id: principalId } : null,
          },
          error: null,
        },
        capabilities: emptyFact,
        compatibilityVerified: true,
        anonymousAccess: !principalId,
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
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("retries a timed-out search without editing the query through second failure, fresh results, and empty state", async () => {
  const state = buildConnectedState();
  const hitArtifact: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-timeout",
    revision: 2,
  };
  const secondAttempt = deferred<MemorySearchResponse>();
  const thirdAttempt = deferred<MemorySearchResponse>();
  const searchSpy = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(secondAttempt.promise)
    .mockReturnValueOnce(thirdAttempt.promise)
    .mockRejectedValueOnce({
      code: "network",
      requestId: null,
      dispatched: true,
    })
    .mockResolvedValueOnce({ hits: [] });
  const rememberSpy = vi.spyOn(desktopApi, "remember");
  const replaceSpy = vi.spyOn(desktopApi, "replaceAtomicMemory");
  const forgetSpy = vi.spyOn(desktopApi, "forgetAtomicMemory");

  const user = userEvent.setup();
  render(
    <StrictMode>
      <TooltipProvider>
        <MemoryWorkspace state={state} language="en" />
      </TooltipProvider>
    </StrictMode>,
  );

  const searchInput = screen.getByRole<HTMLInputElement>("textbox", {
    name: "Search memories",
  });
  await pasteInto(user, searchInput, "release checklist");
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(screen.getByText("The request timed out.")).toBeTruthy();
  expect(searchInput.value).toBe("release checklist");

  const retryButton = screen.getByRole<HTMLButtonElement>("button", {
    name: "Retry",
  });
  expect(retryButton.type).toBe("button");
  expect(retryButton.disabled).toBe(false);

  // First retry: shows progress and fails again with another transient error.
  await user.click(retryButton);
  expect(searchSpy).toHaveBeenCalledTimes(2);
  expect(searchSpy).toHaveBeenLastCalledWith(1, "release checklist");
  const retryingButton = screen.getByRole<HTMLButtonElement>("button", {
    name: "Retrying…",
  });
  expect(retryingButton.disabled).toBe(true);
  expect(retryingButton.getAttribute("aria-busy")).toBe("true");
  expect(screen.getByRole("status").textContent).toBe("Searching memories…");

  await act(async () =>
    secondAttempt.reject({ code: "server", requestId: null, dispatched: true }),
  );
  expect(
    await screen.findByText(
      "The Server cannot complete this request right now.",
    ),
  ).toBeTruthy();
  expect(searchInput.value).toBe("release checklist");
  const retryAgainButton = screen.getByRole<HTMLButtonElement>("button", {
    name: "Retry",
  });
  expect(retryAgainButton.disabled).toBe(false);

  // Second retry via keyboard Enter replaces the error with fresh results.
  retryAgainButton.focus();
  await user.keyboard("{Enter}");
  expect(searchSpy).toHaveBeenCalledTimes(3);
  expect(searchSpy).toHaveBeenLastCalledWith(1, "release checklist");

  await act(async () =>
    thirdAttempt.resolve({
      hits: [
        {
          artifact: hitArtifact,
          text: "Verify release checklist before tagging",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );
  expect(
    await screen.findByRole("button", {
      name: /Verify\s*release checklist\s*before tagging/,
    }),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(searchInput.value).toBe("release checklist");

  // Search that fails and retries into an empty result clears the error.
  await user.clear(searchInput);
  await pasteInto(user, searchInput, "absent keyword");
  expect(await screen.findByText("Unable to reach the Server.")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(
    await screen.findByText("No memories match these conditions"),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(searchInput.value).toBe("absent keyword");

  expect(rememberSpy).not.toHaveBeenCalled();
  expect(replaceSpy).not.toHaveBeenCalled();
  expect(forgetSpy).not.toHaveBeenCalled();
});

test("retries exact selected revision 3 even after revision 4 is published, and reports missing revision without substituting", async () => {
  const state = buildConnectedState();
  const rev3: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-exact",
    revision: 3,
  };
  const rev4: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-exact",
    revision: 4,
  };
  let latestPublishedRevision = 3;
  const rev3BodyByRevision = new Map<number, AtomicMemoryDetail>([
    [
      3,
      {
        artifact: rev3,
        kind: "note",
        text: "Exact revision 3 body",
        source_refs: [],
      },
    ],
    [
      4,
      {
        artifact: rev4,
        kind: "note",
        text: "Newer revision 4 body",
        source_refs: [],
      },
    ],
  ]);

  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: rev3,
        text: "Selected revision 3 preview",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  const retryRead = deferred<AtomicMemoryDetail>();
  const atomicEntrySpy = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(retryRead.promise);
  const stateSpy = vi.spyOn(desktopApi, "atomicMemoryState");

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "preview",
  );
  const row = await screen.findByRole("button", {
    name: /Selected revision 3\s*preview/,
  });
  await user.click(row);

  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  expect(await panel.findByText("The request timed out.")).toBeTruthy();
  // Search results and row selection remain intact on detail read failure.
  expect(row.getAttribute("data-selected")).toBe("true");
  expect(atomicEntrySpy).toHaveBeenCalledWith(1, rev3);

  // Revision 4 is published on the server before the user clicks Retry.
  latestPublishedRevision = 4;
  expect(latestPublishedRevision).toBe(4);

  const retryButton = panel.getByRole<HTMLButtonElement>("button", {
    name: "Retry",
  });
  expect(retryButton.type).toBe("button");
  await user.click(retryButton);

  expect(atomicEntrySpy).toHaveBeenCalledTimes(2);
  expect(atomicEntrySpy).toHaveBeenLastCalledWith(1, rev3);
  expect(stateSpy).not.toHaveBeenCalled();
  expect(
    panel.getByRole<HTMLButtonElement>("button", { name: "Retrying…" })
      .disabled,
  ).toBe(true);
  expect(panel.getByRole("status").textContent).toBe("Reading memory…");

  await act(async () => retryRead.resolve(rev3BodyByRevision.get(3)!));
  expect(await panel.findByText("Exact revision 3 body")).toBeTruthy();
  expect(panel.queryByText("Newer revision 4 body")).toBeNull();
  await user.click(panel.getByRole("button", { name: "Revision details" }));
  expect(panel.getByText("3")).toBeTruthy();
  expect(stateSpy).not.toHaveBeenCalled();
});

test("reports a missing exact revision clearly on retry without substituting a later revision", async () => {
  const state = buildConnectedState();
  const rev3: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-gone",
    revision: 3,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: rev3,
        text: "Gone revision preview",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  const atomicEntrySpy = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockRejectedValueOnce({
      code: "not_found",
      requestId: null,
      dispatched: true,
    });
  const stateSpy = vi.spyOn(desktopApi, "atomicMemoryState");

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "Gone",
  );
  await user.click(
    await screen.findByRole("button", { name: /Gone\s*revision preview/ }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  await user.click(await panel.findByRole("button", { name: "Retry" }));

  expect(atomicEntrySpy).toHaveBeenCalledTimes(2);
  expect(atomicEntrySpy).toHaveBeenLastCalledWith(1, rev3);
  expect(
    await panel.findByText("This memory revision is no longer available"),
  ).toBeTruthy();
  expect(
    panel.getByText(
      "The selected revision could not be found. It was not replaced with another revision.",
    ),
  ).toBeTruthy();
  expect(
    panel.getByText("The target does not exist or is inaccessible."),
  ).toBeTruthy();
  expect(panel.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(stateSpy).not.toHaveBeenCalled();
});

test("deduplicates rapid bursts of clicks and keyboard activations for search and detail retries", async () => {
  const state = buildConnectedState();
  const ref: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-burst",
    revision: 1,
  };
  const pendingSearchRetry = deferred<MemorySearchResponse>();
  const searchSpy = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(pendingSearchRetry.promise);

  const pendingDetailRetry = deferred<AtomicMemoryDetail>();
  const detailSpy = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({
      code: "network",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(pendingDetailRetry.promise);

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "burst",
  );
  const searchRetry = await screen.findByRole<HTMLButtonElement>("button", {
    name: "Retry",
  });

  // Burst of synchronous clicks before React even commits disabled state.
  fireEvent.click(searchRetry);
  fireEvent.click(searchRetry);
  fireEvent.click(searchRetry);
  fireEvent.keyDown(searchRetry, { key: "Enter" });
  expect(searchSpy).toHaveBeenCalledTimes(2);
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Retrying…" })
      .disabled,
  ).toBe(true);

  await act(async () =>
    pendingSearchRetry.resolve({
      hits: [
        {
          artifact: ref,
          text: "Burst target row",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );

  await user.click(
    await screen.findByRole("button", { name: /Burst\s*target row/ }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  const detailRetry = await panel.findByRole<HTMLButtonElement>("button", {
    name: "Retry",
  });

  // Burst of keyboard activation + repeated clicks on detail Retry.
  detailRetry.focus();
  await user.keyboard("{Enter}");
  fireEvent.click(
    panel.getByRole<HTMLButtonElement>("button", { name: "Retrying…" }),
  );
  await user.keyboard("{Enter}{ }");
  expect(detailSpy).toHaveBeenCalledTimes(2);

  await act(async () =>
    pendingDetailRetry.resolve({
      artifact: ref,
      kind: "note",
      text: "Burst detail loaded once",
      source_refs: [],
    }),
  );
  expect(await panel.findByText("Burst detail loaded once")).toBeTruthy();
});

test("ignores stale search retry success and error after query change", async () => {
  vi.useFakeTimers();
  const state = buildConnectedState();
  const staleRetrySuccess = deferred<MemorySearchResponse>();
  const freshBeta = deferred<MemorySearchResponse>();
  const staleRetryError = deferred<MemorySearchResponse>();
  const freshGamma = deferred<MemorySearchResponse>();
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(staleRetrySuccess.promise)
    .mockReturnValueOnce(freshBeta.promise)
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(staleRetryError.promise)
    .mockReturnValueOnce(freshGamma.promise);

  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "alpha" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(screen.getByText("The request timed out.")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(screen.getByRole("button", { name: "Retrying…" })).toBeTruthy();

  // Change query while alpha retry is in flight.
  fireEvent.change(input, { target: { value: "beta" } });
  await act(() => vi.advanceTimersByTimeAsync(250));

  // Delayed alpha retry resolves after user switched to beta -> must be ignored.
  await act(async () =>
    staleRetrySuccess.resolve({
      hits: [
        {
          artifact: {
            family: "atomic-memory",
            artifact_id: "stale-alpha",
            revision: 1,
          },
          text: "Stale alpha result",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );
  expect(screen.queryByText("Stale alpha result")).toBeNull();
  expect(screen.getByText("Searching memories…")).toBeTruthy();

  await act(async () =>
    freshBeta.resolve({
      hits: [
        {
          artifact: {
            family: "atomic-memory",
            artifact_id: "fresh-beta",
            revision: 1,
          },
          text: "Fresh beta result",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );
  expect(
    screen.getByRole("button", { name: /Fresh\s*beta\s*result/ }),
  ).toBeTruthy();
  expect(screen.queryByText("Stale alpha result")).toBeNull();

  // Now verify delayed retry error is also ignored after changing query.
  fireEvent.change(input, { target: { value: "delta" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  fireEvent.change(input, { target: { value: "gamma" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  await act(async () =>
    staleRetryError.reject({
      code: "server",
      requestId: null,
      dispatched: true,
    }),
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText("Searching memories…")).toBeTruthy();

  await act(async () =>
    freshGamma.resolve({
      hits: [
        {
          artifact: {
            family: "atomic-memory",
            artifact_id: "fresh-gamma",
            revision: 1,
          },
          text: "Fresh gamma result",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );
  expect(
    screen.getByRole("button", { name: /Fresh\s*gamma\s*result/ }),
  ).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("ignores stale detail retry success and error after selection change", async () => {
  const state = buildConnectedState();
  const firstRef: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "first",
    revision: 1,
  };
  const secondRef: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "second",
    revision: 1,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      { artifact: firstRef, text: "First row", score: 1, matched_by: ["fts"] },
      {
        artifact: secondRef,
        text: "Second row",
        score: 0.9,
        matched_by: ["fts"],
      },
    ],
  });
  const staleFirstRetrySuccess = deferred<AtomicMemoryDetail>();
  const staleSecondRetryError = deferred<AtomicMemoryDetail>();
  vi.spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(staleFirstRetrySuccess.promise)
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(staleSecondRetryError.promise)
    .mockResolvedValueOnce({
      artifact: firstRef,
      kind: "note",
      text: "First row final content",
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
    "row",
  );
  await user.click(await screen.findByRole("button", { name: /First\s*row/ }));
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  await user.click(await panel.findByRole("button", { name: "Retry" }));

  // Switch selection to the second row while the first retry is still pending.
  await user.click(screen.getByRole("button", { name: /Second\s*row/ }));
  expect(await panel.findByText("The request timed out.")).toBeTruthy();

  // Delayed first retry resolves -> must NOT overwrite second row error state.
  await act(async () =>
    staleFirstRetrySuccess.resolve({
      artifact: firstRef,
      kind: "note",
      text: "Stale first row content",
      source_refs: [],
    }),
  );
  expect(panel.queryByText("Stale first row content")).toBeNull();
  expect(panel.getByText("The request timed out.")).toBeTruthy();

  // Retry second row, then switch back to first row before second retry fails.
  await user.click(panel.getByRole("button", { name: "Retry" }));
  await user.click(screen.getByRole("button", { name: /First\s*row/ }));
  expect(await panel.findByText("First row final content")).toBeTruthy();

  // Delayed second retry error -> must NOT overwrite first row detail.
  await act(async () =>
    staleSecondRetryError.reject({
      code: "server",
      requestId: null,
      dispatched: true,
    }),
  );
  expect(panel.getByText("First row final content")).toBeTruthy();
  expect(panel.queryByRole("alert")).toBeNull();
});

test.each([
  ["space", { generation: 2, scopeId: "scope-b" }],
  ["connection", { generation: 2, connectionId: "connection-b" }],
  ["identity", { generation: 1, serverId: "server-b", principalId: "user-2" }],
] as const)(
  "ignores stale search retry responses after %s changes",
  async (_label, nextOverrides) => {
    const initialState = buildConnectedState({
      generation: 1,
      connectionId: "connection-a",
      scopeId: "scope-a",
      serverId: "server-a",
      principalId: "user-1",
    });
    const nextState = buildConnectedState({
      generation: nextOverrides.generation,
      connectionId:
        "connectionId" in nextOverrides
          ? nextOverrides.connectionId
          : "connection-a",
      scopeId: "scopeId" in nextOverrides ? nextOverrides.scopeId : "scope-a",
      serverId:
        "serverId" in nextOverrides ? nextOverrides.serverId : "server-a",
      principalId:
        "principalId" in nextOverrides ? nextOverrides.principalId : "user-1",
    });

    const staleSearchRetry = deferred<MemorySearchResponse>();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({
        code: "timeout",
        requestId: null,
        dispatched: true,
      })
      .mockReturnValueOnce(staleSearchRetry.promise);

    const user = userEvent.setup();
    const { rerender } = render(
      <TooltipProvider>
        <MemoryWorkspaceContent
          language="en"
          scopeId={initialState.active!.scope!.scope_id}
          scopeTitle={initialState.active!.scope!.title}
          serviceName="Service A"
          serviceEndpoint="http://127.0.0.1:8000"
          nativeContext={initialState.active!}
        />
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
        <MemoryWorkspaceContent
          language="en"
          scopeId={nextState.active!.scope!.scope_id}
          scopeTitle={nextState.active!.scope!.title}
          serviceName="Service Next"
          serviceEndpoint="http://127.0.0.1:8000"
          nativeContext={nextState.active!}
        />
      </TooltipProvider>,
    );

    await act(async () =>
      staleSearchRetry.resolve({
        hits: [
          {
            artifact: {
              family: "atomic-memory",
              artifact_id: "leaked",
              revision: 1,
            },
            text: "Leaked prior-context result",
            score: 1,
            matched_by: ["fts"],
          },
        ],
      }),
    );
    expect(screen.queryByText("Leaked prior-context result")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test.each([
  ["space", { generation: 2, scopeId: "scope-b" }],
  ["connection", { generation: 2, connectionId: "connection-b" }],
  ["identity", { generation: 1, serverId: "server-b", principalId: "user-2" }],
] as const)(
  "ignores stale detail retry responses after %s changes",
  async (_label, nextOverrides) => {
    const initialState = buildConnectedState({
      generation: 1,
      connectionId: "connection-a",
      scopeId: "scope-a",
      serverId: "server-a",
      principalId: "user-1",
      supportedOperations: [
        "list_atomic_memories",
        "search_memory",
        "get_artifact_revision",
      ],
    });
    const nextState = buildConnectedState({
      generation: nextOverrides.generation,
      connectionId:
        "connectionId" in nextOverrides
          ? nextOverrides.connectionId
          : "connection-a",
      scopeId: "scopeId" in nextOverrides ? nextOverrides.scopeId : "scope-a",
      serverId:
        "serverId" in nextOverrides ? nextOverrides.serverId : "server-a",
      principalId:
        "principalId" in nextOverrides ? nextOverrides.principalId : "user-1",
      supportedOperations: [
        "list_atomic_memories",
        "search_memory",
        "get_artifact_revision",
      ],
    });
    const ref: ArtifactReference = {
      family: "atomic-memory",
      artifact_id: "mem-context",
      revision: 3,
    };
    vi.spyOn(desktopApi, "listMemories").mockImplementation(async (gen) =>
      gen === 1
        ? {
            items: [
              {
                artifact: ref,
                kind: "note",
                text: "Context A memory",
                state: "active",
                state_version: 1,
                merged_into_id: null,
              },
            ],
            next_cursor: null,
          }
        : { items: [], next_cursor: null },
    );
    const staleDetailRetry = deferred<AtomicMemoryDetail>();
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({
        code: "timeout",
        requestId: null,
        dispatched: true,
      })
      .mockReturnValueOnce(staleDetailRetry.promise);

    const user = userEvent.setup();
    const { rerender } = render(
      <TooltipProvider>
        <MemoryWorkspaceContent
          language="en"
          scopeId={initialState.active!.scope!.scope_id}
          scopeTitle={initialState.active!.scope!.title}
          serviceName="Service A"
          serviceEndpoint="http://127.0.0.1:8000"
          nativeContext={initialState.active!}
        />
      </TooltipProvider>,
    );

    await user.click(
      await screen.findByRole("button", { name: "Context A memory" }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    await user.click(await panel.findByRole("button", { name: "Retry" }));

    rerender(
      <TooltipProvider>
        <MemoryWorkspaceContent
          language="en"
          scopeId={nextState.active!.scope!.scope_id}
          scopeTitle={nextState.active!.scope!.title}
          serviceName="Service Next"
          serviceEndpoint="http://127.0.0.1:8000"
          nativeContext={nextState.active!}
        />
      </TooltipProvider>,
    );

    await act(async () =>
      staleDetailRetry.resolve({
        artifact: ref,
        kind: "note",
        text: "Leaked prior-context detail",
        source_refs: [],
      }),
    );
    expect(screen.queryByText("Leaked prior-context detail")).toBeNull();
    expect(
      screen.queryByRole("complementary", { name: "Memory details" }),
    ).toBeNull();
  },
);

test("retries an exact revision detail read from the inventory list while preserving list rows", async () => {
  const state = buildConnectedState({
    supportedOperations: [
      "list_atomic_memories",
      "search_memory",
      "get_artifact_revision",
    ],
  });
  const rev3: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "inv-mem",
    revision: 3,
  };
  const listSpy = vi.spyOn(desktopApi, "listMemories").mockResolvedValue({
    items: [
      {
        artifact: rev3,
        kind: "note",
        text: "Inventory memory row",
        state: "active",
        state_version: 2,
        merged_into_id: null,
      },
    ],
    next_cursor: null,
  });
  const entrySpy = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({ code: "busy", requestId: null, dispatched: true })
    .mockResolvedValueOnce({
      artifact: rev3,
      kind: "note",
      text: "Exact inventory revision 3 content",
      source_refs: [],
    });

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  const row = await screen.findByRole("button", {
    name: "Inventory memory row",
  });
  await user.click(row);
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  await user.click(await panel.findByRole("button", { name: "Retry" }));

  expect(
    await panel.findByText("Exact inventory revision 3 content"),
  ).toBeTruthy();
  expect(row.getAttribute("data-selected")).toBe("true");
  expect(entrySpy).toHaveBeenCalledTimes(2);
  expect(entrySpy).toHaveBeenLastCalledWith(1, rev3);
  expect(listSpy).toHaveBeenCalledTimes(1);
});

test.each([
  ["forbidden", "This identity cannot perform this operation."],
  ["unauthorized", "The Server requires a valid credential."],
] as const)(
  "clears protected results and avoids misleading retry when search retry is revoked with %s",
  async (code, expectedMessage) => {
    const state = buildConnectedState();
    const onState = vi.fn();
    vi.spyOn(desktopApi, "state").mockResolvedValue(state);
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({
        code: "timeout",
        requestId: null,
        dispatched: true,
      })
      .mockRejectedValueOnce({ code, requestId: null, dispatched: true });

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
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    expect(await screen.findByText(expectedMessage)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    await waitFor(() => expect(onState).toHaveBeenCalled());
  },
);

test.each([
  ["forbidden", "This identity cannot perform this operation."],
  ["unauthorized", "The Server requires a valid credential."],
] as const)(
  "clears protected search results and closes detail when detail retry is revoked with %s",
  async (code, expectedMessage) => {
    const state = buildConnectedState();
    const ref: ArtifactReference = {
      family: "atomic-memory",
      artifact_id: "mem-private",
      revision: 3,
    };
    const onState = vi.fn();
    vi.spyOn(desktopApi, "state").mockResolvedValue(state);
    vi.spyOn(desktopApi, "search").mockResolvedValue({
      hits: [
        {
          artifact: ref,
          text: "Protected private snippet",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    });
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce({
        code: "timeout",
        requestId: null,
        dispatched: true,
      })
      .mockRejectedValueOnce({ code, requestId: null, dispatched: true });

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
    await user.click(
      await screen.findByRole("button", {
        name: /Protected\s*private\s*snippet/,
      }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    await user.click(await panel.findByRole("button", { name: "Retry" }));

    expect(await screen.findByText(expectedMessage)).toBeTruthy();
    expect(screen.queryByText(/Protected\s*private\s*snippet/)).toBeNull();
    expect(
      screen.queryByRole("complementary", { name: "Memory details" }),
    ).toBeNull();
    await waitFor(() => expect(onState).toHaveBeenCalled());
  },
);

test("preserves interrupted connection recovery when connection is lost during a read retry", async () => {
  const initial = buildConnectedState();
  const interrupted: DesktopState = {
    ...initial,
    generation: 2,
    active: null,
    retryGeneration: initial.active!.generation,
  };
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockRejectedValueOnce({
      code: "network",
      requestId: null,
      dispatched: true,
    });
  vi.spyOn(desktopApi, "state")
    .mockResolvedValueOnce(initial)
    .mockResolvedValueOnce(interrupted);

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
    "offline",
  );
  await user.click(await screen.findByRole("button", { name: "Retry" }));

  expect(
    await screen.findByText(
      "The connection was interrupted. Retry to return to your space.",
    ),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
});

test("renders localized Chinese retry and missing-revision labels", async () => {
  const state = buildConnectedState();
  const ref: ArtifactReference = {
    family: "atomic-memory",
    artifact_id: "mem-zh",
    revision: 3,
  };
  const pendingSearch = deferred<MemorySearchResponse>();
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(pendingSearch.promise);

  const pendingDetail = deferred<AtomicMemoryDetail>();
  vi.spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockReturnValueOnce(pendingDetail.promise);

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="zh" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "搜索记忆" }),
    "中文",
  );
  expect(await screen.findByText("请求超时。")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "重试" }));
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "正在重试…" })
      .disabled,
  ).toBe(true);

  await act(async () =>
    pendingSearch.resolve({
      hits: [
        {
          artifact: ref,
          text: "中文记忆片段",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    }),
  );

  await user.click(
    await screen.findByRole("button", { name: /中文\s*记忆片段/ }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "记忆详情" }),
  );
  await user.click(await panel.findByRole("button", { name: "重试" }));
  expect(
    panel.getByRole<HTMLButtonElement>("button", { name: "正在重试…" })
      .disabled,
  ).toBe(true);

  await act(async () =>
    pendingDetail.reject({
      code: "not_found",
      requestId: null,
      dispatched: true,
    }),
  );
  expect(await panel.findByText("该记忆版本已不可用")).toBeTruthy();
  expect(
    panel.getByText("无法找到所选的精确版本，系统不会自动替换为其他版本。"),
  ).toBeTruthy();
  expect(panel.queryByRole("button", { name: "重试" })).toBeNull();
});
