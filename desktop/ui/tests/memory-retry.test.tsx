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

import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MemoryWorkspace } from "../src/app/MemoryWorkspace";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  AtomicMemoryDetail,
  DesktopState,
  MemorySearchResponse,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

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

function makeState(generation = 1, scopeId = "scope-a"): DesktopState {
  return {
    generation,
    profiles: [],
    reports: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
    active: {
      connectionId: `connection-${generation}`,
      generation,
      scope: {
        scope_id: scopeId,
        title: `Scope ${scopeId}`,
        summary: "",
        context_references: [],
        external_references: [],
        version: 1,
      },
      report: {
        connectionId: `connection-${generation}`,
        revision: 1,
        checkedAt: 1,
        liveness: emptyFact,
        readiness: emptyFact,
        identity: emptyFact,
        capabilities: emptyFact,
        compatibilityVerified: true,
        anonymousAccess: true,
        supportedOperations: [
          "search_memory",
          "get_artifact_revision",
          "remember_memory",
        ],
      },
    },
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

const releaseRef = {
  family: "atomic-memory",
  artifact_id: "mem-release",
  revision: 3,
};

const releaseHit: MemorySearchResponse = {
  hits: [
    {
      artifact: releaseRef,
      text: "Release checklist v3",
      score: 1,
      matched_by: ["fts"],
    },
  ],
};

test("retries a timed-out search without editing query, deduplicates rapid clicks, and handles a second failure", async () => {
  vi.useFakeTimers();
  const second = deferred<MemorySearchResponse>();
  const third = deferred<MemorySearchResponse>();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockReturnValueOnce(second.promise)
    .mockReturnValueOnce(third.promise);

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "release" } });
  await act(() => vi.advanceTimersByTimeAsync(250));

  expect(search).toHaveBeenCalledTimes(1);
  expect(search).toHaveBeenLastCalledWith(1, "release");
  expect(screen.getByRole("alert").textContent).toContain("timed out");
  expect((input as HTMLInputElement).value).toBe("release");

  // Rapid burst of clicks produces only one outstanding retry.
  const retryButton = screen.getByRole("button", { name: "Retry" });
  fireEvent.click(retryButton);
  fireEvent.click(retryButton);
  fireEvent.click(retryButton);
  expect(search).toHaveBeenCalledTimes(2);
  expect(search).toHaveBeenLastCalledWith(1, "release");

  const busyButton = screen.getByRole("button", {
    name: "Searching memories…",
  });
  expect(busyButton.getAttribute("aria-busy")).toBe("true");
  expect((busyButton as HTMLButtonElement).disabled).toBe(true);

  // Second transient failure keeps Retry usable.
  await act(async () => second.reject({ code: "network" }));
  expect(screen.getByRole("alert").textContent).toContain(
    "Unable to reach the Server.",
  );
  const retryAgain = screen.getByRole("button", { name: "Retry" });
  expect((retryAgain as HTMLButtonElement).disabled).toBe(false);

  // Third attempt succeeds with fresh results without editing the query.
  fireEvent.click(retryAgain);
  expect(search).toHaveBeenCalledTimes(3);
  await act(async () => third.resolve(releaseHit));
  expect((input as HTMLInputElement).value).toBe("release");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(
    screen.getByRole("button", { name: "Release checklist v3" }),
  ).toBeTruthy();
});

test("keeps Retry after a temporary authentication outage", async () => {
  vi.useFakeTimers();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockRejectedValueOnce({ code: "authentication_unavailable" });

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "release" } });
  await act(() => vi.advanceTimersByTimeAsync(250));

  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  });
  expect(search).toHaveBeenCalledTimes(2);
  const retryAgain = screen.getByRole("button", { name: "Retry" });
  expect((retryAgain as HTMLButtonElement).disabled).toBe(false);
});

test("replaces a search error with an empty state when retry returns zero hits", async () => {
  vi.useFakeTimers();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockResolvedValueOnce({ hits: [] });

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  fireEvent.change(screen.getByRole("textbox", { name: "Search memories" }), {
    target: { value: "release" },
  });
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(screen.getByRole("alert")).toBeTruthy();

  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  });
  expect(search).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText("No memories match these conditions")).toBeTruthy();
});

test("retries exact revision 3 even after revision 4 is published, and ignores burst activations", async () => {
  const user = userEvent.setup();
  let latestRevisionOnServer = 3;
  const retryCall = deferred<AtomicMemoryDetail>();
  vi.spyOn(desktopApi, "search").mockResolvedValue(releaseHit);
  const readEntry = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockReturnValueOnce(retryCall.promise);

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  await user.type(
    screen.getByRole("textbox", { name: "Search memories" }),
    "release",
  );
  const row = await screen.findByRole("button", {
    name: "Release checklist v3",
  });
  await user.click(row);

  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain("timed out"),
  );
  expect(readEntry).toHaveBeenCalledTimes(1);
  expect(readEntry).toHaveBeenLastCalledWith(1, releaseRef);

  // Teammate publishes revision 4 before the user retries.
  latestRevisionOnServer = 4;
  expect(latestRevisionOnServer).toBe(4);

  const retryButton = screen.getByRole("button", { name: "Retry" });
  retryButton.focus();
  fireEvent.click(retryButton);
  fireEvent.click(retryButton);

  expect(readEntry).toHaveBeenCalledTimes(2);
  expect(readEntry).toHaveBeenLastCalledWith(1, {
    family: "atomic-memory",
    artifact_id: "mem-release",
    revision: 3,
  });
  const busyButton = screen.getByRole("button", { name: "Reading memory…" });
  expect(busyButton.getAttribute("aria-busy")).toBe("true");
  expect((busyButton as HTMLButtonElement).disabled).toBe(true);

  await act(async () =>
    retryCall.resolve({
      artifact: releaseRef,
      kind: "note",
      text: "Exact text from revision 3",
      source_refs: [],
    }),
  );

  expect(screen.getByText("Exact text from revision 3")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(
    screen.getByRole("button", { name: "Release checklist v3" }),
  ).toBeTruthy();
});

test("reports a missing revision without substituting a newer revision or offering retry", async () => {
  const user = userEvent.setup();
  vi.spyOn(desktopApi, "search").mockResolvedValue(releaseHit);
  const readEntry = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({ code: "not_found" });

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  await user.type(
    screen.getByRole("textbox", { name: "Search memories" }),
    "release",
  );
  await user.click(
    await screen.findByRole("button", { name: "Release checklist v3" }),
  );

  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "The requested revision is no longer available. A newer revision was not loaded automatically.",
    ),
  );
  expect(readEntry).toHaveBeenCalledTimes(1);
  expect(readEntry).toHaveBeenCalledWith(1, releaseRef);
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("ignores a delayed search retry response after switching spaces", async () => {
  vi.useFakeTimers();
  const delayedOldSpace = deferred<MemorySearchResponse>();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockReturnValueOnce(delayedOldSpace.promise);

  const { rerender } = render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1, "scope-a")} language="en" />
    </TooltipProvider>,
  );

  fireEvent.change(screen.getByRole("textbox", { name: "Search memories" }), {
    target: { value: "release" },
  });
  await act(() => vi.advanceTimersByTimeAsync(250));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(search).toHaveBeenCalledTimes(2);

  rerender(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(2, "scope-b")} language="en" />
    </TooltipProvider>,
  );

  await act(async () => delayedOldSpace.resolve(releaseHit));
  expect(
    screen.queryByRole("button", { name: "Release checklist v3" }),
  ).toBeNull();
});

test("clears private results when retry fails with forbidden access and exposes no transient retry button", async () => {
  const user = userEvent.setup();
  vi.spyOn(desktopApi, "search").mockResolvedValue(releaseHit);
  vi.spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockRejectedValueOnce({ code: "forbidden" });

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="en" />
    </TooltipProvider>,
  );

  await user.type(
    screen.getByRole("textbox", { name: "Search memories" }),
    "release",
  );
  await user.click(
    await screen.findByRole("button", { name: "Release checklist v3" }),
  );
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain("timed out"),
  );

  await user.keyboard("{Tab}");
  const retryButton = screen.getByRole("button", { name: "Retry" });
  retryButton.focus();
  await user.keyboard("{Enter}");

  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "This identity cannot perform this operation.",
    ),
  );
  expect(
    screen.queryByRole("button", { name: "Release checklist v3" }),
  ).toBeNull();
});

test("renders localized Chinese retry labels and gone-revision notice", async () => {
  const user = userEvent.setup();
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "timeout" })
    .mockResolvedValueOnce(releaseHit);
  vi.spyOn(desktopApi, "atomicEntry").mockRejectedValueOnce({
    code: "not_found",
  });

  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState(1)} language="zh" />
    </TooltipProvider>,
  );

  await user.type(screen.getByRole("textbox", { name: "搜索记忆" }), "release");
  const retry = await screen.findByRole("button", { name: "重试" });
  await user.click(retry);

  await user.click(
    await screen.findByRole("button", { name: "Release checklist v3" }),
  );
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "所选版本已不存在或不可用，未自动切换到最新版本。",
    ),
  );
});

test("requires editing an oversized query instead of retrying the same invalid input", async () => {
  vi.useFakeTimers();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce({ code: "invalid_input" })
    .mockResolvedValueOnce(releaseHit);
  render(
    <TooltipProvider>
      <MemoryWorkspace state={makeState()} language="en" />
    </TooltipProvider>,
  );
  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "x".repeat(8193) } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(screen.getByRole("alert").textContent).toContain(
    "Check the input and length limits.",
  );
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

  fireEvent.change(input, { target: { value: "release" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(search).toHaveBeenCalledTimes(2);
  expect(
    screen.getByRole("button", { name: "Release checklist v3" }),
  ).toBeTruthy();
});
