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

import { StrictMode, useState } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { answerConfirmation } from "./confirmation";
import userEvent from "@testing-library/user-event";
import { invoke } from "@tauri-apps/api/core";

import { MemoryWorkspace } from "../src/app/MemoryWorkspace";
import { MemoryWorkspaceContent } from "../src/app/MemoryWorkspaceContent";
import {
  MemoryWriteRecovery,
  useMemorySubmissions,
} from "../src/app/memory-submissions";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  ActiveView,
  ArtifactReference,
  AtomicMemoryDetail,
  AtomicMemoryRecord,
  DesktopState,
  ListAtomicMemoryResponse,
  MemorySearchResponse,
  WriteOutcome,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";
import { pasteInto } from "./paste";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

beforeEach(() => {
  // Radix measures the summary checkbox inside the edit form.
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
const connectedState: DesktopState = {
  generation: 1,
  profiles: [],
  reports: [],
  pendingCredentialCleanup: 0,
  lastWrite: null,
  active: {
    connectionId: "connection-a",
    generation: 1,
    scope: {
      scope_id: "scope-a",
      title: "Test scope",
      summary: "",
      context_references: [],
      external_references: [],
      version: 1,
    },
    report: {
      connectionId: "connection-a",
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

test("searches, saves and reads exact records in the active native space", async () => {
  const active = connectedState.active!;
  const original = {
    family: "atomic-memory",
    artifact_id: "existing",
    revision: 3,
  };
  const recorded = {
    family: "atomic-memory",
    artifact_id: "recorded",
    revision: 1,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: original,
        text: "Search result",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  vi.spyOn(desktopApi, "atomicEntry").mockImplementation(
    async (_, artifact) => ({
      artifact,
      kind: "note",
      text:
        artifact.artifact_id === original.artifact_id
          ? "Exact existing text"
          : "Exact saved text",
      source_refs: [],
    }),
  );
  vi.spyOn(desktopApi, "remember").mockResolvedValue({
    record: {
      operationId: "write",
      context: {
        connectionId: active.connectionId,
        endpoint: "http://127.0.0.1:8000",
        serverId: "server",
        principal: null,
        generation: active.generation,
        scopeId: active.scope!.scope_id,
      },
      status: "succeeded",
      references: [recorded],
      error: null,
    },
    result: {
      changed: true,
      records: [
        {
          artifact: recorded,
          kind: "note",
          text: "Saved result",
          state: "active",
          state_version: 1,
          merged_into_id: null,
        },
      ],
    },
  });
  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={connectedState} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "existing",
  );
  await user.click(
    await screen.findByRole("button", { name: "Search result" }),
  );
  expect(await screen.findByText("Exact existing text")).toBeTruthy();
  expect(desktopApi.search).toHaveBeenCalledWith(active.generation, "existing");
  expect(desktopApi.atomicEntry).toHaveBeenCalledWith(
    active.generation,
    original,
  );

  await user.click(screen.getByRole("button", { name: "Record memory" }));
  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Memory content" }),
    "New memory",
  );
  await user.click(
    screen.getByRole("button", { name: "Save to current space" }),
  );
  expect(await screen.findByText("Exact saved text")).toBeTruthy();
  expect(
    await screen.findByText("Saved 1 memory to the current space"),
  ).toBeTruthy();
  expect(desktopApi.remember).toHaveBeenCalledWith(
    active.generation,
    "New memory",
  );
  expect(desktopApi.atomicEntry).toHaveBeenCalledWith(
    active.generation,
    recorded,
  );
});

async function openMemoryForCopy(revision: 3 | 4) {
  const active = connectedState.active!;
  const state: DesktopState = {
    ...connectedState,
    active: {
      ...active,
      report: {
        ...active.report,
        supportedOperations: ["search_memory", "get_artifact_revision"],
      },
    },
  };
  const first: AtomicMemoryDetail = {
    artifact: {
      family: "atomic-memory",
      artifact_id: "shared-memory",
      revision: 3,
    },
    kind: "note",
    text: "第一条\n  Exact body",
    source_refs: [
      {
        source_type: "conversation",
        source_id: "讨论 1",
        locator: { kind: "sequence", sequence: 12 },
      },
      {
        source_type: "document",
        source_id: "Meeting notes",
        locator: {
          kind: "line_range",
          start_line: 5,
          end_line: 9,
          heading_path: "Decisions",
        },
      },
      { source_type: "note", source_id: "Notes without a locator" },
    ],
  };
  const second: AtomicMemoryDetail = {
    ...first,
    artifact: { ...first.artifact, revision: 4 },
    text: "New exact body",
    source_refs: [],
  };
  const selected = revision === 3 ? first : second;
  vi.mocked(invoke)
    .mockResolvedValueOnce({
      hits: [first, second].map(({ artifact }) => ({
        artifact,
        text: `Search preview ${artifact.revision}`,
        score: 1,
        matched_by: ["fts"],
      })),
    })
    .mockResolvedValueOnce(selected);
  const user = userEvent.setup();
  const clipboard = vi.spyOn(navigator.clipboard, "writeText");
  const { rerender } = render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "body",
  );
  await user.click(
    await screen.findByRole("button", { name: `Search preview ${revision}` }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  return { active, state, first, second, user, clipboard, panel, rerender };
}

test("copies exact native Memory content and citation", async () => {
  const { active, first, second, user, clipboard, panel } =
    await openMemoryForCopy(3);
  expect(await screen.findByText("第一条 Exact body")).toBeTruthy();
  expect(invoke).toHaveBeenCalledWith("atomic_memory_entry", {
    generation: active.generation,
    artifact: first.artifact,
  });
  await user.click(panel.getByRole("button", { name: "Copy content" }));
  expect(clipboard).toHaveBeenLastCalledWith(first.text);
  expect(panel.getByRole("status").textContent).toBe("Content copied");
  expect(panel.getByRole("heading", { name: "Memory sources" })).toBeTruthy();
  const sources = panel.getByRole("list");
  const sourceText = within(sources)
    .getAllByRole("listitem")
    .map((item) => item.textContent);
  expect(sourceText).toEqual([
    "conversation · 讨论 1 · Sequence 12",
    "document · Meeting notes · Lines 5–9 · Decisions",
    "note · Notes without a locator",
  ]);

  const disclosure = panel.getByRole("button", { name: "Revision details" });
  expect(disclosure.getAttribute("aria-expanded")).toBe("false");
  expect(panel.queryByRole("button", { name: "Copy citation" })).toBeNull();
  disclosure.focus();
  await user.keyboard("{Enter}");
  expect(disclosure.getAttribute("aria-expanded")).toBe("true");
  expect(panel.getByText(first.artifact.family)).toBeTruthy();
  expect(panel.getByText(first.artifact.artifact_id)).toBeTruthy();
  expect(panel.getByText(String(first.artifact.revision))).toBeTruthy();
  await user.click(panel.getByRole("button", { name: "Copy citation" }));
  expect(JSON.parse(clipboard.mock.lastCall![0])).toEqual(first.artifact);
  expect(panel.getByText("Citation copied").getAttribute("role")).toBe(
    "status",
  );

  vi.mocked(invoke).mockResolvedValueOnce(second);
  await user.click(screen.getByRole("button", { name: "Search preview 4" }));
  expect(await panel.findByText(second.text)).toBeTruthy();
  expect(panel.getByText("No sources attached")).toBeTruthy();
  expect(panel.queryByText("讨论 1", { exact: false })).toBeNull();
  expect(panel.getByRole("status").textContent).toBe("");
  expect(panel.queryByRole("button", { name: "Copy citation" })).toBeNull();
  await user.click(panel.getByRole("button", { name: "Revision details" }));
  await user.click(panel.getByRole("button", { name: "Copy citation" }));
  expect(JSON.parse(clipboard.mock.lastCall![0])).toEqual(second.artifact);
});

test("clears Memory details and copy feedback when the space or connection changes", async () => {
  const { active, state, first, second, user, clipboard, panel, rerender } =
    await openMemoryForCopy(4);
  expect(await panel.findByText(second.text)).toBeTruthy();
  clipboard.mockRejectedValueOnce(new Error("Clipboard denied"));
  await user.click(panel.getByRole("button", { name: "Copy content" }));
  expect(
    panel
      .getByText("Could not copy. Select and copy the text manually.")
      .getAttribute("role"),
  ).toBe("status");

  const otherScope = {
    ...state.active!,
    generation: 2,
    scope: { ...active.scope!, scope_id: "scope-b" },
  };
  rerender(
    <TooltipProvider>
      <MemoryWorkspace state={{ ...state, active: otherScope }} language="zh" />
    </TooltipProvider>,
  );
  expect(screen.queryByText(second.text)).toBeNull();
  expect(screen.queryByRole("complementary", { name: "记忆详情" })).toBeNull();
  vi.mocked(invoke)
    .mockResolvedValueOnce({
      hits: [
        {
          artifact: first.artifact,
          text: "另一条结果",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    })
    .mockResolvedValueOnce(first);
  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "搜索记忆" }),
    "查找",
  );
  await user.click(await screen.findByRole("button", { name: "另一条结果" }));
  await user.click(await screen.findByRole("button", { name: "复制内容" }));
  expect(screen.getByText("已复制内容")).toBeTruthy();
  expect(screen.getByRole("heading", { name: "记忆来源" })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "版本详情" }));
  expect(screen.getByRole("button", { name: "复制引用" })).toBeTruthy();

  rerender(
    <TooltipProvider>
      <MemoryWorkspace
        state={{
          ...state,
          active: {
            ...otherScope,
            generation: 3,
            connectionId: "connection-b",
          },
        }}
        language="zh"
      />
    </TooltipProvider>,
  );
  expect(screen.queryByText("第一条 Exact body")).toBeNull();
  expect(screen.queryByText("讨论 1", { exact: false })).toBeNull();
  expect(screen.queryByRole("button", { name: "复制引用" })).toBeNull();
});

test("keeps a confirmed write receipt when its automatic detail read is forbidden", async () => {
  const artifact = {
    family: "atomic-memory",
    artifact_id: "recorded",
    revision: 1,
  };
  vi.spyOn(desktopApi, "remember").mockResolvedValueOnce({
    record: {
      operationId: "write",
      context: {
        connectionId: "connection-a",
        endpoint: "http://127.0.0.1:8000",
        serverId: null,
        principal: null,
        generation: 1,
        scopeId: "scope-a",
      },
      status: "succeeded",
      references: [artifact],
      error: null,
    },
    result: {
      changed: true,
      records: [
        {
          artifact,
          kind: "note",
          text: "Private saved result",
          state: "active",
          state_version: 1,
          merged_into_id: null,
        },
      ],
    },
  });
  let deny!: (error: unknown) => void;
  vi.spyOn(desktopApi, "atomicEntry").mockReturnValueOnce(
    new Promise((_, reject) => {
      deny = reject;
    }),
  );
  const user = userEvent.setup();
  const { rerender } = render(
    <TooltipProvider>
      <MemoryWorkspace state={connectedState} language="en" />
    </TooltipProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Record memory" }));
  await pasteInto(user, screen.getByLabelText("Memory content"), "New memory");
  await user.click(
    screen.getByRole("button", { name: "Save to current space" }),
  );

  const receipt = "Saved 1 memory to the current space";
  expect(await screen.findByText(receipt)).toBeTruthy();
  expect(await screen.findByText("Reading memory…")).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Private saved result" }),
  ).toBeTruthy();

  await act(async () => deny({ code: "forbidden" }));
  expect(screen.getByRole("alert").textContent).toContain(
    "This identity cannot perform this operation.",
  );
  expect(screen.getByText(receipt)).toBeTruthy();
  expect(screen.queryByText("Private saved result")).toBeNull();
  expect(
    screen.queryByRole("complementary", { name: "Memory details" }),
  ).toBeNull();

  const active = connectedState.active!;
  rerender(
    <TooltipProvider>
      <MemoryWorkspace
        state={{
          ...connectedState,
          generation: 2,
          active: {
            ...active,
            generation: 2,
            scope: { ...active.scope!, scope_id: "scope-b" },
          },
        }}
        language="en"
      />
    </TooltipProvider>,
  );
  expect(screen.queryByText(receipt)).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each([
  [false, 0],
  [false, 1],
  [true, 0],
] as const)(
  "shows a no-new-memory receipt when changed is %s and %d records are returned",
  async (changed, recordCount) => {
    const artifact = {
      family: "atomic-memory",
      artifact_id: "existing",
      revision: 2,
    };
    vi.spyOn(desktopApi, "remember").mockResolvedValueOnce({
      record: {
        operationId: "write-noop",
        context: {
          connectionId: "connection-a",
          endpoint: "http://127.0.0.1:8000",
          serverId: null,
          principal: null,
          generation: 1,
          scopeId: "scope-a",
        },
        status: "succeeded",
        references: recordCount ? [artifact] : [],
        error: null,
      },
      result: {
        changed,
        records: recordCount
          ? [
              {
                artifact,
                kind: "note",
                text: "Previously recorded memory",
                state: "active",
                state_version: 1,
                merged_into_id: null,
              },
            ]
          : [],
      },
    });
    const user = userEvent.setup();
    render(
      <TooltipProvider>
        <MemoryWorkspace state={connectedState} language="en" />
      </TooltipProvider>,
    );

    await user.click(screen.getByRole("button", { name: "Record memory" }));
    await pasteInto(
      user,
      screen.getByLabelText("Memory content"),
      "Remember this",
    );
    await user.click(
      screen.getByRole("button", { name: "Save to current space" }),
    );
    expect(
      await screen.findByText("Save completed without creating a new memory"),
    ).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("Previously recorded memory")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Record memory" }));
    expect(
      screen.getByLabelText<HTMLTextAreaElement>("Memory content").value,
    ).toBe("");
  },
);

test("waits for fresh results when a cleared keyword is entered again", async () => {
  vi.useFakeTimers();
  let respond!: (result: MemorySearchResponse) => void;
  const fresh = new Promise<MemorySearchResponse>((resolve) => {
    respond = resolve;
  });
  const hit = {
    artifact: { family: "atomic-memory", artifact_id: "alpha", revision: 1 },
    text: "Original private result",
    score: 1,
    matched_by: ["fts"],
  };
  const search = vi
    .spyOn(desktopApi, "search")
    .mockResolvedValueOnce({ hits: [hit] })
    .mockReturnValueOnce(fresh);
  render(
    <TooltipProvider>
      <MemoryWorkspace state={connectedState} language="en" />
    </TooltipProvider>,
  );
  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "alpha" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(screen.getByRole("button", { name: hit.text })).toBeTruthy();
  fireEvent.change(input, { target: { value: "" } });
  expect(screen.queryByRole("button", { name: hit.text })).toBeNull();

  fireEvent.change(input, { target: { value: "alpha" } });
  expect(screen.getByText("Searching memories…")).toBeTruthy();
  expect(screen.queryByRole("button", { name: hit.text })).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(search).toHaveBeenLastCalledWith(1, "alpha");
  expect(screen.getByText("Searching memories…")).toBeTruthy();
  expect(screen.queryByRole("button", { name: hit.text })).toBeNull();

  await act(async () => respond({ hits: [{ ...hit, text: "Fresh result" }] }));
  expect(screen.getByRole("button", { name: "Fresh result" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: hit.text })).toBeNull();
});

test.each(["beta", "alpha"])(
  "shows loading for a new %s search after a denied alpha search",
  async (keyword) => {
    vi.useFakeTimers();
    let respond!: (result: MemorySearchResponse) => void;
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code: "forbidden" })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          respond = resolve;
        }),
      );
    render(
      <TooltipProvider>
        <MemoryWorkspace state={connectedState} language="en" />
      </TooltipProvider>,
    );
    const input = screen.getByRole("textbox", { name: "Search memories" });
    fireEvent.change(input, { target: { value: "alpha" } });
    await act(() => vi.advanceTimersByTimeAsync(250));
    expect(screen.getByRole("alert").textContent).toContain(
      "This identity cannot perform this operation.",
    );
    if (keyword === "alpha") {
      fireEvent.change(input, { target: { value: "" } });
    }

    fireEvent.change(input, { target: { value: keyword } });
    expect(screen.getByRole("status").textContent).toContain(
      "Searching memories…",
    );
    expect(screen.queryByRole("alert")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(250));
    expect(screen.getByRole("status").textContent).toContain(
      "Searching memories…",
    );
    expect(screen.queryByRole("alert")).toBeNull();

    await act(async () =>
      respond({
        hits: [
          {
            artifact: {
              family: "atomic-memory",
              artifact_id: keyword,
              revision: 1,
            },
            text: "Fresh result",
            score: 1,
            matched_by: ["fts"],
          },
        ],
      }),
    );
    expect(screen.getByRole("button", { name: "Fresh result" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test("keeps a new search pending when an older detail read is denied", async () => {
  vi.useFakeTimers();
  const originalHit = {
    artifact: { family: "atomic-memory", artifact_id: "original", revision: 1 },
    text: "Original private result",
    score: 1,
    matched_by: ["fts"],
  };
  let denyDetail!: (error: unknown) => void;
  vi.spyOn(desktopApi, "atomicEntry").mockReturnValueOnce(
    new Promise((_, reject) => {
      denyDetail = reject;
    }),
  );
  let respondBeforeDenial!: (result: MemorySearchResponse) => void;
  vi.spyOn(desktopApi, "search")
    .mockResolvedValueOnce({ hits: [originalHit] })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        respondBeforeDenial = resolve;
      }),
    )
    .mockResolvedValueOnce({
      hits: [{ ...originalHit, text: "Fresh result" }],
    });
  render(
    <TooltipProvider>
      <MemoryWorkspace state={connectedState} language="en" />
    </TooltipProvider>,
  );
  const input = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(input, { target: { value: "prior" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  fireEvent.click(screen.getByRole("button", { name: originalHit.text }));
  expect(screen.getByText("Reading memory…")).toBeTruthy();

  fireEvent.change(input, { target: { value: "replacement" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  await act(async () => denyDetail({ code: "forbidden" }));
  expect(screen.getByRole("status").textContent).toContain(
    "Searching memories…",
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(originalHit.text)).toBeNull();

  await act(async () =>
    respondBeforeDenial({
      hits: [{ ...originalHit, text: "Result requested before denial" }],
    }),
  );
  expect(screen.queryByText("Result requested before denial")).toBeNull();
  expect(screen.getByRole("status").textContent).toContain(
    "Searching memories…",
  );

  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(screen.getByRole("button", { name: "Fresh result" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each([
  ["connection-b", "scope-a"],
  ["connection-a", "scope-b"],
] as const)(
  "can submit the same text to %s / %s while the original save needs checking",
  async (connectionId, scopeId) => {
    const originalTarget = {
      connectionId: "connection-a",
      endpoint: "http://127.0.0.1:8000",
      serverId: null,
      principal: null,
      generation: 1,
      scopeId: "scope-a",
    };
    const uncertain = {
      operationId: "write-a",
      context: originalTarget,
      status: "unknown" as const,
      references: [],
      error: null,
    };
    const remember = vi
      .spyOn(desktopApi, "remember")
      .mockResolvedValueOnce({ record: uncertain, result: null })
      .mockResolvedValueOnce({
        record: {
          ...uncertain,
          operationId: "write-b",
          context: { ...originalTarget, connectionId, scopeId, generation: 3 },
          status: "succeeded",
        },
        result: { changed: false, records: [] },
      });
    function Workspace({ state }: { state: DesktopState }) {
      const submissions = useMemorySubmissions();
      return (
        <TooltipProvider>
          <MemoryWriteRecovery submissions={submissions} language="en" />
          <MemoryWorkspace
            state={state}
            submissions={submissions}
            language="en"
          />
        </TooltipProvider>
      );
    }
    const user = userEvent.setup();
    const { rerender } = render(<Workspace state={connectedState} />);
    async function submitMemory() {
      await user.click(screen.getByRole("button", { name: "Record memory" }));
      await pasteInto(
        user,
        screen.getByLabelText("Memory content"),
        "Shared wording",
      );
      await user.click(
        screen.getByRole("button", { name: "Save to current space" }),
      );
    }
    await submitMemory();
    await screen.findByText(/review the original submission/);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await answerConfirmation(user, true);
    rerender(
      <Workspace state={{ ...connectedState, generation: 2, active: null }} />,
    );
    expect(
      screen.getByRole("heading", { name: "No accessible memory spaces" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("textbox", { name: "Recover a memory submission" }),
    ).toBeTruthy();

    const active = connectedState.active!;
    rerender(
      <Workspace
        state={{
          ...connectedState,
          generation: 3,
          active: {
            ...active,
            connectionId,
            generation: 3,
            scope: { ...active.scope!, scope_id: scopeId },
          },
        }}
      />,
    );
    expect(
      screen.getByText("Original space: Test scope (scope-a)"),
    ).toBeTruthy();
    await submitMemory();
    expect(remember).toHaveBeenCalledWith(3, "Shared wording");
    expect(
      await screen.findByText("Save completed without creating a new memory"),
    ).toBeTruthy();
    expect(
      screen.getAllByRole("region", { name: "Recover a memory submission" }),
    ).toHaveLength(1);
  },
);

test.each([
  ["old-server", null],
  [null, "new-server"],
] as const)(
  "allows retry after reconnecting when server identity changes from %s to %s",
  (before, after) => {
    const { result } = renderHook(useMemorySubmissions);
    const target = {
      connectionId: "profile",
      endpoint: "http://localhost",
      scopeId: "space",
      generation: 1,
      serverId: before,
      principal: null,
    };
    act(() => result.current.begin("memory", target, "service", "space")(null));
    const reconnected = { ...target, generation: 2, serverId: after };
    function checkGuard() {
      expect(result.current.blocksRetry(target, "memory")).toBe(true);
      expect(result.current.blocksRetry(reconnected, "memory")).toBe(false);
    }
    checkGuard();
    act(() => result.current.discard(result.current.drafts[0].id));
    checkGuard();
  },
);

test.each([false, true])(
  "binds the uncertain-write retry guard to deployment identity across replacement deployments and profile aliases (discarded=%s)",
  async (discardBeforeCheck) => {
    const endpoint = "http://127.0.0.1:8000";
    function deploymentState(
      connectionId: string,
      generation: number,
      serverId: string,
    ): DesktopState {
      const active = connectedState.active!;
      return {
        ...connectedState,
        generation,
        profiles: [
          {
            id: connectionId,
            revision: 1,
            name: connectionId,
            endpoint,
            authentication: "unauthenticated_loopback",
            caPem: null,
            credentialState: "not_required",
          },
        ],
        active: {
          ...active,
          connectionId,
          generation,
          report: {
            ...active.report,
            connectionId,
            connectionIdentity: {
              value: {
                server_id: serverId,
                authentication: "disabled",
                access_mode: "disabled",
                principal: null,
              },
              error: null,
            },
          },
        },
      };
    }

    const originalTarget = {
      connectionId: "connection-a",
      endpoint,
      serverId: "server-a",
      principal: null,
      generation: 1,
      scopeId: "scope-a",
    };
    const remember = vi
      .spyOn(desktopApi, "remember")
      .mockResolvedValueOnce({
        record: {
          operationId: "write-a",
          context: originalTarget,
          status: "unknown",
          references: [],
          error: null,
        },
        result: null,
      })
      .mockResolvedValueOnce({
        record: {
          operationId: "write-b",
          context: { ...originalTarget, serverId: "server-b", generation: 3 },
          status: "succeeded",
          references: [],
          error: null,
        },
        result: { changed: false, records: [] },
      });

    function Workspace({ state }: { state: DesktopState }) {
      const submissions = useMemorySubmissions();
      return (
        <TooltipProvider>
          <MemoryWriteRecovery submissions={submissions} language="en" />
          <MemoryWorkspace
            state={state}
            submissions={submissions}
            language="en"
          />
        </TooltipProvider>
      );
    }

    const user = userEvent.setup();
    const { rerender } = render(
      <Workspace state={deploymentState("connection-a", 1, "server-a")} />,
    );
    await user.click(screen.getByRole("button", { name: "Record memory" }));
    await pasteInto(
      user,
      screen.getByLabelText("Memory content"),
      "Shared wording",
    );
    await user.click(
      screen.getByRole("button", { name: "Save to current space" }),
    );
    await screen.findByText(/review the original submission/);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await answerConfirmation(user, true);

    if (discardBeforeCheck) {
      const discardButton = screen.getByRole("button", {
        name: "Discard recovery copy",
      });
      discardButton.focus();
      await user.keyboard("{Enter}");
      const recoveryRegion = screen.getByRole("region", {
        name: "Recover a memory submission",
      });
      expect(document.activeElement).toBe(recoveryRegion);
      expect(
        screen.getByRole("button", {
          name: "I checked. Allow another submission",
        }),
      ).toBeTruthy();
    }

    // Another saved profile pointing to the same deployment stays blocked.
    rerender(
      <Workspace state={deploymentState("connection-alias", 2, "server-a")} />,
    );
    await user.click(screen.getByRole("button", { name: "Record memory" }));
    await pasteInto(
      user,
      screen.getByLabelText("Memory content"),
      "Shared wording",
    );
    expect(
      (
        screen.getByRole("button", {
          name: "Save to current space",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    expect(remember).toHaveBeenCalledTimes(1);

    // The original saved profile reconnected to a replacement deployment is unblocked.
    rerender(
      <Workspace state={deploymentState("connection-a", 3, "server-b")} />,
    );
    await user.click(screen.getByRole("button", { name: "Record memory" }));
    await pasteInto(
      user,
      screen.getByLabelText("Memory content"),
      "Shared wording",
    );
    const saveOnReplacement = screen.getByRole("button", {
      name: "Save to current space",
    }) as HTMLButtonElement;
    expect(saveOnReplacement.disabled).toBe(false);
    await user.click(saveOnReplacement);
    expect(remember).toHaveBeenCalledTimes(2);
    expect(remember).toHaveBeenLastCalledWith(3, "Shared wording");
  },
);

test("offers a keyboard-accessible return to the top after scrolling", async () => {
  const user = userEvent.setup();
  const main = document.createElement("main");
  const scrollTo = vi.fn();
  main.scrollTo = scrollTo;
  Object.defineProperty(main, "scrollTop", { configurable: true, value: 600 });
  document.body.append(main);
  render(
    <TooltipProvider>
      <MemoryWorkspaceContent
        language="zh"
        scopeTitle="测试空间"
        serviceName="测试服务"
        serviceEndpoint="http://localhost"
        initialCount={20}
      />
    </TooltipProvider>,
    { container: main },
  );
  fireEvent.scroll(main);
  await user.click(await screen.findByRole("button", { name: "回到顶部" }));
  expect(scrollTo).toHaveBeenCalledWith({ top: 0, behavior: "smooth" });
  expect(document.activeElement).toBe(
    screen.getByRole("heading", { name: "记忆" }),
  );
});

test("opens, expands, navigates and closes memory details", async () => {
  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspaceContent
        language="zh"
        scopeTitle="测试空间"
        serviceName="测试服务"
        serviceEndpoint="http://localhost"
        initialCount={4}
      />
    </TooltipProvider>,
  );
  await user.click(screen.getByRole("button", { name: /用户偏好简洁/ }));
  const details = screen.getByRole("complementary", { name: "记忆详情" });
  expect(within(details).getByText("记忆内容")).toBeTruthy();
  await user.click(within(details).getByRole("button", { name: "查看更多" }));
  expect(within(details).getByRole("button", { name: "收起" })).toBeTruthy();
  await user.click(within(details).getByRole("button", { name: "展开详情" }));
  expect(within(details).getByText("1 / 4")).toBeTruthy();
  await user.click(within(details).getByRole("button", { name: "下一条记忆" }));
  expect(within(details).getByText("2 / 4")).toBeTruthy();
  await user.keyboard("{Escape}");
  expect(
    within(details).getByRole("button", { name: "展开详情" }),
  ).toBeTruthy();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("complementary", { name: "记忆详情" })).toBeNull();
});

test.each([
  ["zh", "暂无可访问的记忆空间", "安装服务", "连接服务"],
  ["en", "No accessible memory spaces", "Install service", "Connect service"],
] as const)(
  "shows the disconnected memory empty state in %s",
  (language, title, deploy, connect) => {
    const onOpenLocalServer = vi.fn();
    const onOpenExistingServer = vi.fn();
    render(
      <MemoryWorkspace
        state={{ ...connectedState, active: null }}
        language={language}
        onOpenLocalServer={onOpenLocalServer}
        onOpenExistingServer={onOpenExistingServer}
      />,
    );
    expect(screen.getByRole("heading", { name: title })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: deploy }));
    fireEvent.click(screen.getByRole("button", { name: connect }));
    expect(onOpenLocalServer).toHaveBeenCalledOnce();
    expect(onOpenExistingServer).toHaveBeenCalledOnce();
  },
);

test("filters memories immediately while typing", async () => {
  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspaceContent
        language="en"
        scopeTitle="Test scope"
        serviceName="Test service"
        serviceEndpoint="http://localhost"
        initialCount={4}
      />
    </TooltipProvider>,
  );
  await user.type(
    screen.getByRole("textbox", { name: "Search memories" }),
    "React",
  );
  expect(screen.getByText("1 memory")).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: /PowerContext Desktop is built with React\s*, TypeScript, and Tauri/,
    }),
  ).toBeTruthy();
});

function deferredInventory() {
  let resolve!: (page: ListAtomicMemoryResponse) => void;
  const promise = new Promise<ListAtomicMemoryResponse>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

test("browses and pages existing memory without a search, keeping exact detail and keyboard focus", async () => {
  const { active } = connectedState;
  const state: DesktopState = {
    ...connectedState,
    active: {
      ...active!,
      report: {
        ...active!.report,
        supportedOperations: [
          "list_atomic_memories",
          "get_artifact_revision",
          "search_memory",
        ],
      },
    },
  };
  const first: AtomicMemoryRecord = {
    artifact: { family: "atomic-memory", artifact_id: "first", revision: 3 },
    kind: "note",
    text: "Previously recorded memory",
    state: "retired",
    state_version: 2,
    merged_into_id: null,
  };
  const next: AtomicMemoryRecord = {
    ...first,
    artifact: { ...first.artifact, artifact_id: "next" },
    text: "Second page memory",
    state: "active",
  };
  const firstPage = deferredInventory();
  const secondPage = deferredInventory();
  const retiredPage = deferredInventory();
  vi.spyOn(desktopApi, "listMemories").mockImplementation(
    (_, lifecycle, cursor) =>
      lifecycle === "retired"
        ? retiredPage.promise
        : cursor
          ? secondPage.promise
          : firstPage.promise,
  );
  vi.spyOn(desktopApi, "atomicEntry").mockResolvedValue({
    artifact: first.artifact,
    kind: first.kind,
    text: "Exact content at revision 3",
    source_refs: [{ source_type: "conversation", source_id: "fixture thread" }],
  });

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );
  expect(screen.getByText("Loading memories…")).toBeTruthy();
  expect(screen.queryByText("0 memories")).toBeNull();
  await act(() => firstPage.resolve({ items: [first], next_cursor: "cursor" }));
  const row = screen.getByRole("button", { name: first.text });
  await user.click(row);
  expect(await screen.findByText("Exact content at revision 3")).toBeTruthy();
  expect(screen.getByText(/fixture thread/)).toBeTruthy();
  expect(
    within(
      screen.getByRole("complementary", { name: "Memory details" }),
    ).getByText("Retired"),
  ).toBeTruthy();
  expect(screen.getByText("1 memory loaded")).toBeTruthy();

  await user.click(screen.getByRole("button", { name: "Load more memories" }));
  expect(screen.queryByText("No memories in this space yet")).toBeNull();
  await act(() => secondPage.resolve({ items: [next], next_cursor: null }));
  expect(screen.getByRole("button", { name: next.text })).toBeTruthy();
  expect(screen.getByText("Exact content at revision 3")).toBeTruthy();
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(row));

  await user.selectOptions(
    screen.getByRole("combobox", { name: "Status" }),
    "retired",
  );
  expect(screen.getByText("Loading memories…")).toBeTruthy();
  expect(screen.queryByRole("button", { name: next.text })).toBeNull();
  await act(() => retiredPage.resolve({ items: [], next_cursor: null }));
  expect(screen.getByText("No memories match these conditions")).toBeTruthy();
  expect(screen.queryByText("No memories in this space yet")).toBeNull();
  expect(invoke).not.toHaveBeenCalledWith("search_memory", expect.anything());
});

test("retries a transient inventory failure and starts over when the cursor is rejected", async () => {
  const active = connectedState.active!;
  const state: DesktopState = {
    ...connectedState,
    active: {
      ...active,
      report: {
        ...active.report,
        supportedOperations: ["list_atomic_memories"],
      },
    },
  };
  const first: AtomicMemoryRecord = {
    artifact: { family: "atomic-memory", artifact_id: "first", revision: 1 },
    kind: "note",
    text: "Original first page",
    state: "active",
    state_version: 1,
    merged_into_id: null,
  };
  const refreshed: AtomicMemoryRecord = {
    ...first,
    artifact: { ...first.artifact, artifact_id: "fresh" },
    text: "New first page",
  };
  const list = vi
    .spyOn(desktopApi, "listMemories")
    .mockResolvedValueOnce({ items: [first], next_cursor: "old-cursor" })
    .mockRejectedValueOnce({ code: "network" })
    .mockRejectedValueOnce({ code: "cursor_expired" })
    .mockResolvedValueOnce({ items: [refreshed], next_cursor: null });

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );
  await screen.findByRole("button", { name: first.text });
  await user.click(screen.getByRole("button", { name: "Load more memories" }));
  await screen.findByRole("alert");
  await user.click(screen.getByRole("button", { name: "Load more memories" }));
  await user.click(
    await screen.findByRole("button", { name: "Start from the first page" }),
  );
  await screen.findByRole("button", { name: refreshed.text });
  expect(screen.queryByRole("button", { name: first.text })).toBeNull();
  expect(list.mock.calls.map(([, , cursor]) => cursor)).toEqual([
    null,
    "old-cursor",
    "old-cursor",
    null,
  ]);
});

test("hides old pages after changing the status filter and clears results when scope access is denied", async () => {
  const { active } = connectedState;
  const state: DesktopState = {
    ...connectedState,
    active: {
      ...active!,
      report: {
        ...active!.report,
        supportedOperations: ["list_atomic_memories", "get_artifact_revision"],
      },
    },
  };
  const firstPage = deferredInventory();
  const privateRow: AtomicMemoryRecord = {
    artifact: { family: "atomic-memory", artifact_id: "first", revision: 1 },
    kind: "note",
    text: "Private memory",
    state: "active",
    state_version: 1,
    merged_into_id: null,
  };
  const freshRow: AtomicMemoryRecord = {
    ...privateRow,
    artifact: { ...privateRow.artifact, artifact_id: "fresh" },
    text: "Newly authorized memory",
  };
  let rechecked = false;
  vi.spyOn(desktopApi, "listMemories").mockImplementation(
    (_, lifecycle, cursor) => {
      if (cursor) return Promise.reject({ code: "forbidden" });
      if (lifecycle === "active") {
        return Promise.resolve({
          items: [rechecked ? freshRow : privateRow],
          next_cursor: rechecked ? null : "cursor",
        });
      }
      return firstPage.promise;
    },
  );

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );
  await user.selectOptions(
    screen.getByRole("combobox", { name: "Status" }),
    "active",
  );
  expect(
    await screen.findByRole("button", { name: privateRow.text }),
  ).toBeTruthy();
  await act(() => firstPage.resolve({ items: [], next_cursor: null }));
  expect(screen.getByRole("button", { name: privateRow.text })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Load more memories" }));
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: privateRow.text })).toBeNull(),
  );
  expect(screen.getByRole("alert")).toBeTruthy();

  rechecked = true;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(
    await screen.findByRole("button", { name: freshRow.text }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: privateRow.text })).toBeNull();
});

test("retries an interrupted connection and falls back to space selection when the space is unavailable", async () => {
  const user = userEvent.setup();
  const active = connectedState.active!;
  const interrupted: DesktopState = {
    ...connectedState,
    generation: 2,
    active: null,
    retryGeneration: active.generation,
  };
  const serviceOnly: DesktopState = {
    ...connectedState,
    generation: 3,
    active: {
      ...active,
      generation: 3,
      scope: null,
      report: {
        ...active.report,
        supportedOperations: ["search_memory", "list_scopes"],
      },
    },
  };
  const retrySpy = vi
    .spyOn(desktopApi, "retryConnection")
    .mockRejectedValueOnce({ code: "server" })
    .mockResolvedValueOnce(serviceOnly);
  const stateSpy = vi.spyOn(desktopApi, "state").mockResolvedValue(interrupted);

  function Harness() {
    const [state, setState] = useState<DesktopState>(interrupted);
    return (
      <MemoryWorkspace
        state={state}
        language="en"
        onState={(next) => setState(next)}
      />
    );
  }

  render(<Harness />);
  expect(
    screen.getByText(
      "The connection was interrupted. Retry to return to your space.",
    ),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Retry read" }));
  expect(retrySpy).toHaveBeenCalledWith(active.generation);
  expect(stateSpy).toHaveBeenCalledTimes(1);
  expect(
    await screen.findByText(
      "The Server cannot complete this request right now.",
    ),
  ).toBeTruthy();

  await user.click(screen.getByRole("button", { name: "Retry read" }));
  expect(
    await screen.findByRole("heading", { name: "Choose a memory space" }),
  ).toBeTruthy();
  expect(
    screen.getByText("Use the space picker above to continue."),
  ).toBeTruthy();
});

const fullMutationState: DesktopState = {
  ...connectedState,
  active: {
    ...connectedState.active!,
    report: {
      ...connectedState.active!.report,
      supportedOperations: [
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

test("edits a loaded Atomic Memory, protects unsaved drafts, and syncs list and detail cache", async () => {
  const active = fullMutationState.active!;
  const original = {
    family: "atomic-memory",
    artifact_id: "mem-edit",
    revision: 2,
  };
  const updated = {
    family: "atomic-memory",
    artifact_id: "mem-edit",
    revision: 3,
  };
  vi.spyOn(desktopApi, "search")
    .mockResolvedValueOnce({
      hits: [
        {
          artifact: original,
          text: "Original memory wording",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    })
    .mockResolvedValue({
      hits: [
        {
          artifact: updated,
          text: "Corrected memory wording",
          score: 1,
          matched_by: ["fts"],
        },
        {
          artifact: { ...updated, artifact_id: "mem-related" },
          text: "Related memory wording",
          score: 0.8,
          matched_by: ["fts"],
        },
      ],
    });
  const atomicEntry = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockResolvedValueOnce({
      artifact: original,
      kind: "preference",
      text: "Original memory wording",
      description: "A custom catalog label",
      source_refs: [],
    });
  const replace = vi
    .spyOn(desktopApi, "replaceAtomicMemory")
    .mockResolvedValueOnce({
      record: {
        operationId: "edit-1",
        context: {
          connectionId: active.connectionId,
          endpoint: "http://127.0.0.1:8000",
          serverId: null,
          principal: null,
          generation: active.generation,
          scopeId: active.scope!.scope_id,
        },
        status: "succeeded",
        references: [updated],
        error: null,
      },
      result: {
        artifact: updated,
        kind: "preference",
        text: "Corrected memory wording",
        source_refs: [],
      },
    });
  const onDraftChange = vi.fn();
  const user = userEvent.setup();
  render(
    <StrictMode>
      <TooltipProvider>
        <MemoryWorkspace
          state={fullMutationState}
          language="en"
          onDraftChange={onDraftChange}
        />
      </TooltipProvider>
    </StrictMode>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "wording",
  );
  await user.click(
    await screen.findByRole("button", { name: "Original memory wording" }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  expect(await panel.findByText("Original memory wording")).toBeTruthy();

  await user.click(panel.getByRole("button", { name: "Edit" }));
  const dialog = within(screen.getByRole("dialog"));
  const textarea = dialog.getByLabelText<HTMLTextAreaElement>("Memory content");
  expect(textarea.value).toBe("Original memory wording");
  expect(
    dialog.getByRole<HTMLButtonElement>("button", { name: "Save changes" })
      .disabled,
  ).toBe(true);
  expect(onDraftChange).not.toHaveBeenCalledWith(true);

  await user.clear(textarea);
  await pasteInto(user, textarea, "Corrected memory wording");
  expect(onDraftChange).toHaveBeenLastCalledWith(true);

  // Attempting to close a dirty edit dialog prompts discard confirmation.
  await user.click(dialog.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, false);
  expect(screen.getByRole("dialog")).toBeTruthy();

  await user.click(dialog.getByRole("button", { name: "Save changes" }));
  expect(replace).toHaveBeenCalledWith(
    active.generation,
    original,
    "preference",
    "Corrected memory wording",
    "A custom catalog label",
  );
  expect(await screen.findByText("Memory updated")).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(onDraftChange).toHaveBeenLastCalledWith(false);
  // Only the refreshed search includes the related hit.
  await screen.findByRole("button", { name: "Related memory wording" });
  expect(
    await screen.findByRole("button", { name: "Corrected memory wording" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: "Original memory wording" }),
  ).toBeNull();
  expect(await panel.findByText("Corrected memory wording")).toBeTruthy();
  // Detail cache is updated directly without a redundant atomicEntry fetch.
  expect(atomicEntry).toHaveBeenCalledTimes(1);
  await user.click(panel.getByRole("button", { name: "Revision details" }));
  expect(await panel.findByText("3")).toBeTruthy();
});

test("offers reload latest on 409/412 edit conflict and surfaces 403 permission denials", async () => {
  const active = fullMutationState.active!;
  const staleRef = {
    family: "atomic-memory",
    artifact_id: "mem-conflict",
    revision: 2,
  };
  const freshRef = {
    family: "atomic-memory",
    artifact_id: "mem-conflict",
    revision: 4,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: staleRef,
        text: "Stale body",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  vi.spyOn(desktopApi, "atomicEntry")
    .mockResolvedValueOnce({
      artifact: staleRef,
      kind: "note",
      text: "Stale body",
      source_refs: [],
    })
    .mockResolvedValueOnce({
      artifact: freshRef,
      kind: "note",
      text: "Latest server body",
      source_refs: [],
    });
  vi.spyOn(desktopApi, "atomicMemoryState").mockResolvedValueOnce({
    artifact: freshRef,
    state: "active",
    state_version: 2,
    merged_into_id: null,
  });
  const baseContext = {
    connectionId: active.connectionId,
    endpoint: "http://127.0.0.1:8000",
    serverId: null,
    principal: null,
    generation: active.generation,
    scopeId: active.scope!.scope_id,
  };
  vi.spyOn(desktopApi, "replaceAtomicMemory")
    .mockResolvedValueOnce({
      record: {
        operationId: "edit-conflict",
        context: baseContext,
        status: "failed",
        references: [],
        error: { code: "conflict", requestId: null, dispatched: true },
      },
      result: null,
    })
    .mockResolvedValueOnce({
      record: {
        operationId: "edit-forbidden",
        context: baseContext,
        status: "failed",
        references: [],
        error: { code: "forbidden", requestId: null, dispatched: true },
      },
      result: null,
    });

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={fullMutationState} language="en" />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "Stale",
  );
  await user.click(await screen.findByRole("button", { name: "Stale body" }));
  await user.click(await screen.findByRole("button", { name: "Edit" }));
  const dialog = within(screen.getByRole("dialog"));
  await user.type(dialog.getByLabelText("Memory content"), " local edit");
  await user.click(dialog.getByRole("button", { name: "Save changes" }));

  expect(
    await dialog.findByText("This memory changed on the server"),
  ).toBeTruthy();
  await user.click(dialog.getByRole("button", { name: "Reload latest" }));
  expect(
    dialog.getByLabelText<HTMLTextAreaElement>("Memory content").value,
  ).toBe("Latest server body");
  expect(dialog.getByText("4")).toBeTruthy();

  await user.type(dialog.getByLabelText("Memory content"), " v5");
  await user.click(dialog.getByRole("button", { name: "Save changes" }));
  expect(
    await dialog.findByText("This identity cannot perform this operation."),
  ).toBeTruthy();
});

test("forgets an Atomic Memory after explicit confirmation and handles stale conflicts", async () => {
  const active = fullMutationState.active!;
  const ref = {
    family: "atomic-memory",
    artifact_id: "mem-forget",
    revision: 5,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: ref,
        text: "Outdated preference",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  vi.spyOn(desktopApi, "atomicEntry").mockResolvedValueOnce({
    artifact: ref,
    kind: "note",
    text: "Outdated preference",
    source_refs: [],
  });
  const stateSpy = vi
    .spyOn(desktopApi, "atomicMemoryState")
    // First confirm hits a newer revision on the server (conflict protection).
    .mockResolvedValueOnce({
      artifact: { ...ref, revision: 6 },
      state: "active",
      state_version: 2,
      merged_into_id: null,
    })
    // Second confirm matches revision 5 with state_version 3.
    .mockResolvedValueOnce({
      artifact: ref,
      state: "active",
      state_version: 3,
      merged_into_id: null,
    });
  const forgetSpy = vi
    .spyOn(desktopApi, "forgetAtomicMemory")
    .mockResolvedValueOnce({
      record: {
        operationId: "forget-1",
        context: {
          connectionId: active.connectionId,
          endpoint: "http://127.0.0.1:8000",
          serverId: null,
          principal: null,
          generation: active.generation,
          scopeId: active.scope!.scope_id,
        },
        status: "succeeded",
        references: [ref],
        error: null,
      },
      result: {
        changed: true,
        records: [
          {
            artifact: ref,
            kind: "note",
            text: "Outdated preference",
            state: "forgotten",
            state_version: 4,
            merged_into_id: null,
          },
        ],
      },
    });

  const user = userEvent.setup();
  render(
    <StrictMode>
      <TooltipProvider>
        <MemoryWorkspace state={fullMutationState} language="en" />
      </TooltipProvider>
    </StrictMode>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "Outdated",
  );
  await user.click(
    await screen.findByRole("button", { name: "Outdated preference" }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );

  // Cancelling confirmation performs no state read or mutation.
  await user.click(panel.getByRole("button", { name: "Forget" }));
  const confirmDialog = within(screen.getByRole("alertdialog"));
  expect(
    confirmDialog.getByText(/Historical revisions are preserved/),
  ).toBeTruthy();
  await user.click(confirmDialog.getByRole("button", { name: "Cancel" }));
  expect(stateSpy).not.toHaveBeenCalled();
  expect(forgetSpy).not.toHaveBeenCalled();

  // Confirming when server revision moved ahead blocks forgetting unseen text.
  await user.click(panel.getByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  expect(
    await panel.findByText("This memory changed on the server"),
  ).toBeTruthy();
  expect(panel.getByRole("button", { name: "Reload latest" })).toBeTruthy();
  expect(forgetSpy).not.toHaveBeenCalled();

  // Confirming when revision matches calls change_atomic_memory_lifecycle with exact state_version.
  await user.click(panel.getByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  expect(forgetSpy).toHaveBeenCalledWith(active.generation, ref, 3);
  expect(
    await screen.findByText("Memory forgotten and removed from active recall"),
  ).toBeTruthy();
  await waitFor(() => {
    expect(
      screen.queryByRole("button", { name: "Outdated preference" }),
    ).toBeNull();
    expect(
      screen.queryByRole("complementary", { name: "Memory details" }),
    ).toBeNull();
  });
});

test.each(["change_atomic_memory_lifecycle", "get_atomic_memory_state"])(
  "allows attempts after observation denial but disables forget with only %s",
  async (remainingOperation) => {
    const active = fullMutationState.active!;
    const attemptable = {
      status: "attemptable",
      reason: "discovery_denied",
    } as const;
    const restricted: DesktopState = {
      ...fullMutationState,
      active: {
        ...active,
        report: {
          ...active.report,
          anonymousAccess: false,
          supportedOperations: ["get_connection_identity"],
          discovery: {
            status: "denied",
            server: null,
            reason: "discovery_denied",
            error: { code: "forbidden", requestId: null, dispatched: true },
            operations: {
              search_memory: attemptable,
              get_artifact_revision: attemptable,
              replace_artifact: attemptable,
              get_atomic_memory_state: attemptable,
              change_atomic_memory_lifecycle: attemptable,
            },
          },
        },
      },
    };
    const ref = {
      family: "atomic-memory",
      artifact_id: "mem-zh",
      revision: 1,
    };
    vi.spyOn(desktopApi, "search").mockResolvedValue({
      hits: [
        {
          artifact: ref,
          text: "中文记忆内容",
          score: 1,
          matched_by: ["fts"],
        },
      ],
    });
    vi.spyOn(desktopApi, "atomicEntry").mockResolvedValue({
      artifact: ref,
      kind: "note",
      text: "中文记忆内容",
      source_refs: [],
    });

    const user = userEvent.setup();
    const { rerender } = render(
      <TooltipProvider>
        <MemoryWorkspace state={restricted} language="zh" />
      </TooltipProvider>,
    );

    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "搜索记忆" }),
      "中文",
    );
    await user.click(
      await screen.findByRole("button", { name: /中文\s*记忆内容/ }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "记忆详情" }),
    );
    expect(
      panel.getByRole<HTMLButtonElement>("button", { name: "编辑" }).disabled,
    ).toBe(false);
    expect(panel.getByRole("button", { name: "遗忘" })).toBeTruthy();

    await user.click(panel.getByRole("button", { name: "遗忘" }));
    const alert = within(screen.getByRole("alertdialog"));
    expect(alert.getByText("遗忘这条记忆？")).toBeTruthy();
    expect(alert.getByText(/历史版本记录仍会保留/)).toBeTruthy();
    await user.click(alert.getByRole("button", { name: "取消" }));

    // Forget requires both state lookup and lifecycle mutation.
    const readOnlyState: DesktopState = {
      ...fullMutationState,
      generation: 2,
      active: {
        ...active,
        generation: 2,
        report: {
          ...active.report,
          supportedOperations: [
            "search_memory",
            "get_artifact_revision",
            remainingOperation,
          ],
        },
      },
    };
    rerender(
      <TooltipProvider>
        <MemoryWorkspace state={readOnlyState} language="zh" />
      </TooltipProvider>,
    );
    await pasteInto(
      user,
      screen.getByRole("textbox", { name: "搜索记忆" }),
      "中文",
    );
    await user.click(
      await screen.findByRole("button", { name: /中文\s*记忆内容/ }),
    );
    const readOnlyPanel = within(
      await screen.findByRole("complementary", { name: "记忆详情" }),
    );
    expect(
      readOnlyPanel.getByRole<HTMLButtonElement>("button", { name: "编辑" })
        .disabled,
    ).toBe(true);
    expect(
      readOnlyPanel.getByRole<HTMLButtonElement>("button", { name: "遗忘" })
        .disabled,
    ).toBe(true);
  },
);

test("blocks duplicate forget on unknown outcome and avoids false success on stale context", async () => {
  const active = fullMutationState.active!;
  const ref = {
    family: "atomic-memory",
    artifact_id: "mem-uncertain",
    revision: 2,
  };
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [
      {
        artifact: ref,
        text: "Uncertain forget target",
        score: 1,
        matched_by: ["fts"],
      },
    ],
  });
  vi.spyOn(desktopApi, "atomicEntry").mockResolvedValue({
    artifact: ref,
    kind: "note",
    text: "Uncertain forget target",
    source_refs: [],
  });
  vi.spyOn(desktopApi, "atomicMemoryState")
    // State check before first forget attempt.
    .mockResolvedValueOnce({
      artifact: ref,
      state: "active",
      state_version: 1,
      merged_into_id: null,
    })
    // Reload latest confirms the memory is still active.
    .mockResolvedValueOnce({
      artifact: ref,
      state: "active",
      state_version: 1,
      merged_into_id: null,
    })
    // State check before second forget attempt.
    .mockResolvedValueOnce({
      artifact: ref,
      state: "active",
      state_version: 1,
      merged_into_id: null,
    });
  vi.spyOn(desktopApi, "forgetAtomicMemory")
    // First attempt returns unknown outcome (network timeout after send).
    .mockResolvedValueOnce({
      record: {
        operationId: "forget-unknown",
        context: {
          connectionId: active.connectionId,
          endpoint: "http://127.0.0.1:8000",
          serverId: null,
          principal: null,
          generation: active.generation,
          scopeId: active.scope!.scope_id,
        },
        status: "unknown",
        references: [],
        error: { code: "network", requestId: null, dispatched: true },
      },
      result: null,
    })
    // Second attempt returns succeeded with null result (context changed mid-flight).
    .mockResolvedValueOnce({
      record: {
        operationId: "forget-stale",
        context: {
          connectionId: active.connectionId,
          endpoint: "http://127.0.0.1:8000",
          serverId: null,
          principal: null,
          generation: active.generation,
          scopeId: active.scope!.scope_id,
        },
        status: "succeeded",
        references: [ref],
        error: null,
      },
      result: null,
    });
  const onState = vi.fn();
  const stateRefreshSpy = vi
    .spyOn(desktopApi, "state")
    .mockResolvedValue(fullMutationState);

  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace
        state={fullMutationState}
        language="en"
        onState={onState}
      />
    </TooltipProvider>,
  );

  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "Uncertain",
  );
  await user.click(
    await screen.findByRole("button", { name: "Uncertain forget target" }),
  );
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );

  // Unknown outcome disables Forget and exposes Reload latest.
  await user.click(panel.getByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  expect(
    await panel.findByText(
      "The forget outcome is unknown. Search this space to confirm its status before trying again.",
    ),
  ).toBeTruthy();
  expect(
    panel.getByRole<HTMLButtonElement>("button", { name: "Forget" }).disabled,
  ).toBe(true);

  // Reloading latest confirms it is still active and re-enables Forget.
  await user.click(panel.getByRole("button", { name: "Reload latest" }));
  await waitFor(() => {
    expect(
      panel.getByRole<HTMLButtonElement>("button", { name: "Forget" }).disabled,
    ).toBe(false);
  });

  // A succeeded record with null result (context changed mid-flight) must not
  // claim the memory was forgotten in the old view.
  await user.click(panel.getByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  await waitFor(() => {
    expect(stateRefreshSpy).toHaveBeenCalled();
  });
  expect(
    screen.queryByText("Memory forgotten and removed from active recall"),
  ).toBeNull();
});

function inventoryMutationSetup() {
  const active = fullMutationState.active!;
  const context = {
    connectionId: active.connectionId,
    generation: active.generation,
    scopeId: active.scope!.scope_id,
    endpoint: "http://localhost",
    serverId: null,
    principal: null,
  };
  const rows: AtomicMemoryRecord[] = ["first", "second"].map((id) => ({
    artifact: { family: "atomic-memory", artifact_id: id, revision: 1 },
    kind: "note",
    text: id + " memory",
    state: "active",
    state_version: 1,
    merged_into_id: null,
  }));
  vi.spyOn(desktopApi, "listMemories").mockImplementation(
    async (_generation, state) => ({
      items: rows.filter((row) => !state || state === row.state),
      next_cursor: null,
    }),
  );
  vi.spyOn(desktopApi, "atomicEntry").mockImplementation(
    async (_, artifact) => ({
      artifact,
      kind: "note",
      text: rows.find(
        (row) => row.artifact.artifact_id === artifact.artifact_id,
      )!.text,
      source_refs: [],
    }),
  );
  const stateRead = vi
    .spyOn(desktopApi, "atomicMemoryState")
    .mockResolvedValue(rows[0]);
  const state = {
    ...fullMutationState,
    active: {
      ...active,
      report: {
        ...active.report,
        supportedOperations: [
          ...active.report.supportedOperations,
          "list_atomic_memories",
        ],
      },
    },
  };
  function Workspace() {
    const submissions = useMemorySubmissions();
    return (
      <TooltipProvider>
        <MemoryWorkspace
          state={state}
          language="en"
          submissions={submissions}
        />
      </TooltipProvider>
    );
  }
  render(<Workspace />);
  return { user: userEvent.setup(), rows, context, stateRead };
}

test.each(["unknown", "succeeded"] as const)(
  "keeps the second inventory detail selected when the first forget finishes with %s",
  async (status) => {
    const { user, rows, context } = inventoryMutationSetup();
    let finish!: (outcome: WriteOutcome) => void;
    vi.spyOn(desktopApi, "forgetAtomicMemory").mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    await user.click(
      await screen.findByRole("button", { name: "first memory" }),
    );
    await user.click(await screen.findByRole("button", { name: "Forget" }));
    await user.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: "Forget memory",
      }),
    );
    await user.click(screen.getByRole("button", { name: "second memory" }));
    await act(() => {
      if (status === "succeeded")
        rows[0] = { ...rows[0], state: "forgotten", state_version: 2 };
      finish({
        record: {
          operationId: "first-forget",
          context,
          status,
          references: [],
          error: null,
        },
        result:
          status === "unknown" ? null : { changed: true, records: [rows[0]] },
      });
    });
    const detail = within(
      screen.getByRole("complementary", { name: "Memory details" }),
    );
    expect(await detail.findByText("second memory")).toBeTruthy();
    expect(
      detail.getByRole<HTMLButtonElement>("button", { name: "Forget" })
        .disabled,
    ).toBe(false);
    expect(detail.queryByText(/forget outcome is unknown/)).toBeNull();
    await user.click(
      await screen.findByRole("button", { name: /first memory/i }),
    );
    if (status === "unknown") {
      expect(await detail.findByText(/forget outcome is unknown/)).toBeTruthy();
      expect(
        detail.getByRole<HTMLButtonElement>("button", { name: "Forget" })
          .disabled,
      ).toBe(true);
    } else {
      expect(await detail.findByText("Forgotten")).toBeTruthy();
      expect(detail.queryByRole("button", { name: "Forget" })).toBeNull();
    }
  },
);

test("an uncertain edit blocks the same revision but allows identical text on another memory or a new one", async () => {
  const { user, context } = inventoryMutationSetup();
  vi.spyOn(desktopApi, "replaceAtomicMemory").mockResolvedValue({
    record: {
      operationId: "edit",
      context,
      status: "unknown",
      references: [],
      error: null,
    },
    result: null,
  });
  async function edit(id: string) {
    await user.click(
      await screen.findByRole("button", { name: id + " memory" }),
    );
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.clear(dialog.getByLabelText("Memory content"));
    await pasteInto(
      user,
      dialog.getByLabelText("Memory content"),
      "identical text",
    );
    return dialog;
  }
  const first = await edit("first");
  await user.click(first.getByRole("button", { name: "Save changes" }));
  expect(
    first.getByRole<HTMLButtonElement>("button", { name: "Save changes" })
      .disabled,
  ).toBe(true);
  await user.click(first.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, true);
  const second = await edit("second");
  expect(
    second.getByRole<HTMLButtonElement>("button", { name: "Save changes" })
      .disabled,
  ).toBe(false);
  await user.click(second.getByRole("button", { name: "Cancel" }));
  await answerConfirmation(user, true);
  await user.click(screen.getByRole("button", { name: "Record memory" }));
  const add = within(screen.getByRole("dialog"));
  await pasteInto(user, add.getByLabelText("Memory content"), "identical text");
  expect(
    add.getByRole<HTMLButtonElement>("button", {
      name: "Save to current space",
    }).disabled,
  ).toBe(false);
});

test.each([
  ["edit", "forbidden", "This identity cannot perform this operation."],
  ["forget", "unauthorized", "The Server requires a valid credential."],
])(
  "shows the read denial after clearing private results during %s conflict recovery",
  async (action, code, message) => {
    const { user, rows, context, stateRead } = inventoryMutationSetup();
    await user.click(
      await screen.findByRole("button", { name: "first memory" }),
    );
    if (action === "edit") {
      vi.spyOn(desktopApi, "replaceAtomicMemory").mockResolvedValue({
        record: {
          operationId: "edit",
          context,
          status: "failed",
          references: [],
          error: { code: "conflict", requestId: null, dispatched: true },
        },
        result: null,
      });
      await user.click(await screen.findByRole("button", { name: "Edit" }));
      await user.type(screen.getByLabelText("Memory content"), " changed");
      await user.click(screen.getByRole("button", { name: "Save changes" }));
    } else {
      stateRead.mockResolvedValueOnce({
        ...rows[0],
        artifact: { ...rows[0].artifact, revision: 2 },
      });
      await user.click(await screen.findByRole("button", { name: "Forget" }));
      await user.click(
        within(screen.getByRole("alertdialog")).getByRole("button", {
          name: "Forget memory",
        }),
      );
    }
    stateRead.mockRejectedValueOnce({ code });
    await user.click(
      await screen.findByRole("button", { name: "Reload latest" }),
    );
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("first memory")).toBeNull();
  },
);

test("hides private results when the pre-forget state read is denied", async () => {
  const { user, stateRead } = inventoryMutationSetup();
  const forget = vi.spyOn(desktopApi, "forgetAtomicMemory");
  await user.click(await screen.findByRole("button", { name: "first memory" }));
  stateRead.mockRejectedValueOnce({ code: "forbidden", dispatched: true });
  await user.click(await screen.findByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  expect(
    await screen.findByText("This identity cannot perform this operation."),
  ).toBeTruthy();
  expect(screen.queryAllByText("first memory")).toHaveLength(0);
  expect(
    screen.queryByRole("complementary", { name: "Memory details" }),
  ).toBeNull();
  expect(forget).not.toHaveBeenCalled();
});

test("a search pending during forget cannot restore the forgotten result", async () => {
  const { user, rows, context } = inventoryMutationSetup();
  let finish!: (outcome: WriteOutcome) => void;
  let finishSearch!: (response: MemorySearchResponse) => void;
  const search = vi
    .spyOn(desktopApi, "search")
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishSearch = resolve;
        }),
    )
    .mockResolvedValue({ hits: [] });
  const forget = vi.spyOn(desktopApi, "forgetAtomicMemory").mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  await user.click(await screen.findByRole("button", { name: "first memory" }));
  await user.click(await screen.findByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  await waitFor(() => expect(forget).toHaveBeenCalled());
  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "Search memories" }),
    "first",
  );
  await waitFor(() => expect(search).toHaveBeenCalled());
  const stale: MemorySearchResponse = {
    hits: [
      {
        artifact: rows[0].artifact,
        text: rows[0].text,
        score: 1,
        matched_by: ["fts"],
      },
    ],
  };
  rows[0] = { ...rows[0], state: "forgotten", state_version: 2 };
  await act(async () =>
    finish({
      record: {
        operationId: "forget",
        context,
        status: "succeeded",
        references: [],
        error: null,
      },
      result: { changed: true, records: [rows[0]] },
    }),
  );
  await act(async () => finishSearch(stale));
  expect(screen.queryByRole("button", { name: "first memory" })).toBeNull();
  await waitFor(() =>
    expect(screen.queryByText("Searching memories…")).toBeNull(),
  );
  expect(screen.queryByRole("button", { name: "first memory" })).toBeNull();
});

test.each([false, true])(
  "a matching summary can follow the edit or be kept explicitly (keep=%s)",
  async (keep) => {
    const { user, rows, context } = inventoryMutationSetup();
    const text = "Meeting   on\nMonday " + "日".repeat(200);
    const description = "Meeting on Monday " + "日".repeat(181) + "…";
    vi.mocked(desktopApi.atomicEntry).mockResolvedValueOnce({
      artifact: rows[0].artifact,
      kind: "note",
      text,
      description,
      source_refs: [],
    });
    const replace = vi
      .spyOn(desktopApi, "replaceAtomicMemory")
      .mockResolvedValue({
        record: {
          operationId: "edit",
          context,
          status: "succeeded",
          references: [],
          error: null,
        },
        result: {
          artifact: { ...rows[0].artifact, revision: 2 },
          kind: "note",
          text: "Tuesday",
          source_refs: [],
        },
      });
    await user.click(
      await screen.findByRole("button", { name: "first memory" }),
    );
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const checkbox = screen.getByRole("checkbox", {
      name: "Keep the existing summary",
    });
    expect(checkbox.getAttribute("aria-checked")).toBe("false");
    if (keep) await user.click(checkbox);
    const editor = screen.getByLabelText("Memory content");
    await user.clear(editor);
    await pasteInto(user, editor, "Tuesday");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(replace).toHaveBeenCalledWith(
      context.generation,
      rows[0].artifact,
      "note",
      "Tuesday",
      keep ? description : undefined,
    );
  },
);

test.each([
  ["zh", "Server 能力查询失败。请重新检查连接。"],
  ["en", "Server capabilities could not be read. Check the connection again."],
] as const)(
  "explains a temporary capability failure in %s",
  (language, message) => {
    const active = connectedState.active!;
    const unavailable = {
      status: "unverified",
      reason: "capabilities_unavailable",
    } as const;
    const state: DesktopState = {
      ...connectedState,
      active: {
        ...active,
        report: {
          ...active.report,
          supportedOperations: [
            "get_scope",
            "remember_memory",
            "get_connection_identity",
          ],
          capabilities: {
            value: null,
            error: {
              code: "runtime_not_ready",
              requestId: null,
              dispatched: true,
            },
          },
          discovery: {
            status: "supported",
            server: null,
            reason: null,
            error: null,
            operations: {
              list_atomic_memories: unavailable,
              search_memory: unavailable,
              get_artifact_revision: unavailable,
            },
          },
        },
      },
    };
    render(
      <TooltipProvider>
        <MemoryWorkspace state={state} language={language} />
      </TooltipProvider>,
    );
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.getByRole<HTMLInputElement>("textbox").disabled).toBe(true);
  },
);

const timeout = { code: "timeout" };

const privateRecord: AtomicMemoryRecord = {
  artifact: { family: "atomic-memory", artifact_id: "m", revision: 3 },
  kind: "note",
  text: "Private memory",
  state: "active",
  state_version: 1,
  merged_into_id: null,
};

function retryHit(artifactId: string, revision: number, text: string) {
  return {
    artifact: { family: "atomic-memory", artifact_id: artifactId, revision },
    text,
    score: 1,
    matched_by: ["fts"],
  };
}

function retryEntry(artifact: ArtifactReference): AtomicMemoryDetail {
  return {
    artifact,
    kind: "note",
    text: `Revision ${artifact.revision} of ${artifact.artifact_id}`,
    source_refs: [],
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
}

function spyOnWritesAndRecovery() {
  return [
    vi.spyOn(desktopApi, "remember"),
    vi.spyOn(desktopApi, "replaceAtomicMemory"),
    vi.spyOn(desktopApi, "forgetAtomicMemory"),
    vi.spyOn(desktopApi, "atomicMemoryState"),
    vi.spyOn(desktopApi, "retryConnection"),
  ];
}

function expectNoWritesOrRecovery(
  spies: ReturnType<typeof spyOnWritesAndRecovery>,
) {
  for (const spy of spies) expect(spy).not.toHaveBeenCalled();
}

function retryWorkspace(active = connectedState.active!) {
  return (
    <TooltipProvider>
      <MemoryWorkspace
        state={{ ...connectedState, active, generation: active.generation }}
        language="en"
      />
    </TooltipProvider>
  );
}

function searchInput() {
  return screen.getByRole<HTMLInputElement>("textbox", {
    name: "Search memories",
  });
}

function RetryHarness({
  initialState = connectedState,
  open = true,
}: {
  initialState?: DesktopState;
  open?: boolean;
}) {
  const [state, setState] = useState(initialState);
  if (!open) return null;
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

async function tabTo(
  user: ReturnType<typeof userEvent.setup>,
  target: HTMLElement,
) {
  for (let step = 0; step < 20 && document.activeElement !== target; step++)
    await user.tab();
  expect(document.activeElement).toBe(target);
}

async function openTimedOutDetail(name = "Release checklist") {
  const user = userEvent.setup();
  const view = render(retryWorkspace());
  await pasteInto(user, searchInput(), "release");
  const row = await screen.findByRole("button", { name });
  await user.click(row);
  const panel = within(
    await screen.findByRole("complementary", { name: "Memory details" }),
  );
  expect((await panel.findByRole("alert")).textContent).toContain(
    "The request timed out.",
  );
  return { user, row, panel, ...view };
}

test("retries a timed-out keyword search in place with an updated error and then an empty result", async () => {
  const writes = spyOnWritesAndRecovery();
  const retried = deferred<MemorySearchResponse>();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(retried.promise)
    .mockResolvedValueOnce({ hits: [] });
  const user = userEvent.setup();
  render(retryWorkspace());
  const input = searchInput();
  await pasteInto(user, input, "  release  ");
  expect((await screen.findByRole("alert")).textContent).toContain(
    "The request timed out.",
  );
  expect(input).toHaveProperty("value", "  release  ");

  await user.click(screen.getByRole("button", { name: "Retry search" }));
  expect(search).toHaveBeenCalledTimes(2);
  expect(search).toHaveBeenLastCalledWith(1, "release");
  expect(
    screen
      .getByRole("button", { name: "Retrying search…" })
      .getAttribute("aria-disabled"),
  ).toBe("true");
  expect(screen.getByRole("alert").textContent).toContain(
    "The request timed out.",
  );
  expect(screen.queryByText("0 results")).toBeNull();

  await act(async () => retried.reject({ code: "server" }));
  expect(screen.getByRole("alert").textContent).toContain(
    "The Server cannot complete this request right now.",
  );
  const retry = screen.getByRole("button", { name: "Retry search" });
  expect(retry.getAttribute("aria-disabled")).toBeNull();

  await user.click(retry);
  expect(
    await screen.findByText("No memories match these conditions"),
  ).toBeTruthy();
  expect(screen.getByText("0 results")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(search).toHaveBeenCalledTimes(3);
  expect(input).toHaveProperty("value", "  release  ");
  expectNoWritesOrRecovery(writes);
});

test("a search retry sends one request for a burst, stays retryable after a second timeout and then shows fresh results", async () => {
  const writes = spyOnWritesAndRecovery();
  const state = vi
    .spyOn(desktopApi, "state")
    .mockImplementation(async () => ({ ...connectedState }));
  const retried = deferred<MemorySearchResponse>();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(retried.promise)
    .mockResolvedValueOnce({
      hits: [retryHit("m", 1, "Fresh release note")],
    });
  vi.useFakeTimers();
  const user = userEvent.setup();
  render(<RetryHarness />);
  const input = searchInput();
  fireEvent.change(input, { target: { value: "release" } });
  await act(() => vi.advanceTimersByTimeAsync(250));
  const retry = screen.getByRole("button", { name: "Retry search" });
  expect(state).toHaveBeenCalledTimes(1);
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(search).toHaveBeenCalledTimes(1);
  vi.useRealTimers();

  retry.focus();
  fireEvent.click(retry);
  fireEvent.click(retry);
  fireEvent.click(retry);
  await user.keyboard("{Enter}");
  await user.keyboard(" ");
  expect(search).toHaveBeenCalledTimes(2);
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Retrying search…" }),
  );

  vi.useFakeTimers();
  await act(async () => retried.reject(timeout));
  const again = screen.getByRole("button", { name: "Retry search" });
  expect(document.activeElement).toBe(again);
  expect(state).toHaveBeenCalledTimes(2);
  await act(() => vi.advanceTimersByTimeAsync(250));
  expect(search).toHaveBeenCalledTimes(2);
  vi.useRealTimers();

  await user.keyboard("{Enter}");
  expect(
    await screen.findByRole("button", { name: "Fresh release note" }),
  ).toBeTruthy();
  expect(screen.getByText("1 results")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(document.activeElement).toBe(input);
  expect(search).toHaveBeenCalledTimes(3);
  expectNoWritesOrRecovery(writes);
});

test("retries the exact revision after a timed-out detail read even when a later revision exists", async () => {
  const writes = spyOnWritesAndRecovery();
  const revision3 = { family: "atomic-memory", artifact_id: "m", revision: 3 };
  const revisions = [retryEntry(revision3)];
  const search = vi
    .spyOn(desktopApi, "search")
    .mockImplementation(async () => ({
      hits: [
        retryHit("m", revisions.at(-1)!.artifact.revision, "Release checklist"),
      ],
    }));
  const atomicEntry = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce(timeout)
    .mockImplementation(
      async (_, { revision }) =>
        revisions.find((entry) => entry.artifact.revision === revision)!,
    );
  const { user, row, panel } = await openTimedOutDetail();
  expect(row.getAttribute("data-selected")).toBe("true");
  expect(searchInput().value).toBe("release");

  revisions.push(retryEntry({ ...revision3, revision: 4 }));
  await user.click(panel.getByRole("button", { name: "Retry memory read" }));
  expect(atomicEntry.mock.calls).toEqual([
    [1, revision3],
    [1, revision3],
  ]);
  expect(await panel.findByText("Revision 3 of m")).toBeTruthy();
  expect(screen.queryByText("Revision 4 of m")).toBeNull();
  expect(row.getAttribute("data-selected")).toBe("true");
  expect(search).toHaveBeenCalledTimes(1);
  expectNoWritesOrRecovery(writes);
});

test("retries an inventory detail without reloading the list", async () => {
  const { user, rows } = inventoryMutationSetup();
  vi.mocked(desktopApi.atomicEntry)
    .mockRejectedValueOnce({ code: "busy" })
    .mockResolvedValueOnce(retryEntry(rows[0].artifact));
  const row = await screen.findByRole("button", { name: rows[0].text });
  await user.click(row);
  await user.click(
    await screen.findByRole("button", { name: "Retry memory read" }),
  );
  expect(await screen.findByText("Revision 1 of first")).toBeTruthy();
  expect(row.getAttribute("data-selected")).toBe("true");
  expect(screen.getByRole("button", { name: rows[1].text })).toBeTruthy();
  expect(desktopApi.atomicEntry).toHaveBeenLastCalledWith(1, rows[0].artifact);
  expect(desktopApi.listMemories).toHaveBeenCalledTimes(1);
});

test.each([
  ["the first read", [{ code: "not_found" }]],
  ["a retry", [timeout, { code: "not_found" }]],
])(
  "reports an exact revision that is gone without substituting a later one after %s",
  async (_, failures) => {
    const writes = spyOnWritesAndRecovery();
    vi.spyOn(desktopApi, "search").mockResolvedValue({
      hits: [retryHit("m", 3, "Release checklist")],
    });
    const atomicEntry = vi.spyOn(desktopApi, "atomicEntry");
    for (const failure of failures) atomicEntry.mockRejectedValueOnce(failure);
    atomicEntry.mockImplementation(async (_, artifact) => retryEntry(artifact));
    const user = userEvent.setup();
    render(retryWorkspace());
    await pasteInto(user, searchInput(), "release");
    await user.click(
      await screen.findByRole("button", { name: "Release checklist" }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    if (failures.length > 1)
      await user.click(
        await panel.findByRole("button", { name: "Retry memory read" }),
      );

    const alert = await panel.findByText(
      "This exact revision is no longer available. Desktop does not show a later revision instead.",
    );
    expect(panel.getByRole("alert").contains(alert)).toBe(true);
    expect(panel.getByRole("alert").textContent).toContain(
      "The target does not exist or is inaccessible.",
    );
    expect(panel.queryByRole("button", { name: /memory read/ })).toBeNull();
    expect(atomicEntry).toHaveBeenCalledTimes(failures.length);
    expect(
      atomicEntry.mock.calls.every(([, artifact]) => artifact.revision === 3),
    ).toBe(true);
    expect(screen.queryByText("Revision 4 of m")).toBeNull();
    expectNoWritesOrRecovery(writes);
  },
);

test.each(["invalid_input", "invalid_response"])(
  "does not offer a retry for a %s search or detail failure",
  async (code) => {
    const search = vi
      .spyOn(desktopApi, "search")
      .mockRejectedValueOnce({ code })
      .mockResolvedValue({ hits: [retryHit("m", 3, "Release checklist")] });
    vi.spyOn(desktopApi, "atomicEntry").mockRejectedValue({ code });
    const user = userEvent.setup();
    render(retryWorkspace());
    const input = searchInput();
    await pasteInto(user, input, "release");
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Retry/ })).toBeNull();

    await user.type(input, " again");
    await user.click(
      await screen.findByRole("button", { name: "Release checklist" }),
    );
    const panel = within(
      await screen.findByRole("complementary", { name: "Memory details" }),
    );
    expect(await panel.findByRole("alert")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Retry/ })).toBeNull();
    expect(search).toHaveBeenCalledTimes(2);
  },
);

test("a detail retry shows progress, sends one request for a burst and stays retryable after a second timeout", async () => {
  const writes = spyOnWritesAndRecovery();
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [retryHit("m", 3, "Release checklist")],
  });
  const retried = deferred<AtomicMemoryDetail>();
  const atomicEntry = vi
    .spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(retried.promise)
    .mockImplementation(async (_, artifact) => retryEntry(artifact));
  const { user, panel } = await openTimedOutDetail();

  await user.click(panel.getByRole("button", { name: "Retry memory read" }));
  const busy = panel.getByRole("button", { name: "Retrying memory read…" });
  expect(busy.getAttribute("aria-disabled")).toBe("true");
  expect(document.activeElement).toBe(busy);
  fireEvent.click(busy);
  fireEvent.click(busy);
  fireEvent.click(busy);
  await user.keyboard("{Enter}");
  await user.keyboard(" ");
  expect(atomicEntry).toHaveBeenCalledTimes(2);

  await act(async () => retried.reject(timeout));
  const again = panel.getByRole("button", { name: "Retry memory read" });
  expect(again.getAttribute("aria-disabled")).toBeNull();
  expect(document.activeElement).toBe(again);

  await user.keyboard("{Enter}");
  expect(await panel.findByText("Revision 3 of m")).toBeTruthy();
  expect(atomicEntry).toHaveBeenCalledTimes(3);
  expect(document.activeElement).toBe(
    panel.getByRole("heading", { name: "Memory details" }),
  );
  expectNoWritesOrRecovery(writes);
});

test("ignores a pending search retry after the query changes", async () => {
  const retried = deferred<MemorySearchResponse>();
  const search = vi
    .spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(retried.promise)
    .mockResolvedValueOnce({ hits: [retryHit("fresh", 1, "Fresh result")] });
  const user = userEvent.setup();
  render(retryWorkspace());
  const input = searchInput();
  await pasteInto(user, input, "release");
  await user.click(await screen.findByRole("button", { name: "Retry search" }));

  fireEvent.change(input, { target: { value: "other" } });
  fireEvent.change(input, { target: { value: "release" } });
  await act(async () =>
    retried.resolve({ hits: [retryHit("stale", 1, "Stale result")] }),
  );
  expect(screen.queryByText("Stale result")).toBeNull();
  expect(screen.getByText("Searching memories…")).toBeTruthy();

  expect(
    await screen.findByRole("button", { name: "Fresh result" }),
  ).toBeTruthy();
  expect(screen.queryByText("Stale result")).toBeNull();
  expect(search).toHaveBeenCalledTimes(3);
  expect(search).toHaveBeenLastCalledWith(1, "release");
});

const contextChanges: [string, (active: ActiveView) => ActiveView][] = [
  [
    "space",
    (active) => ({
      ...active,
      generation: 2,
      scope: { ...active.scope!, scope_id: "scope-b" },
    }),
  ],
  [
    "connection",
    (active) => ({
      ...active,
      generation: 3,
      connectionId: "connection-b",
      report: { ...active.report, connectionId: "connection-b" },
    }),
  ],
  [
    "identity",
    (active) => ({
      ...active,
      generation: 4,
      report: {
        ...active.report,
        anonymousAccess: false,
        connectionIdentity: {
          value: {
            server_id: "server-a",
            authentication: "authenticated",
            access_mode: "enforced",
            principal: { type: "user", id: "another-user" },
          },
          error: null,
        },
      },
    }),
  ],
];

test.each(contextChanges)(
  "ignores a pending search retry after the %s changes",
  async (_, change) => {
    const retried = deferred<MemorySearchResponse>();
    vi.spyOn(desktopApi, "search")
      .mockRejectedValueOnce(timeout)
      .mockReturnValueOnce(retried.promise);
    const user = userEvent.setup();
    const { rerender } = render(retryWorkspace());
    await pasteInto(user, searchInput(), "release");
    await user.click(
      await screen.findByRole("button", { name: "Retry search" }),
    );

    const active = change(connectedState.active!);
    rerender(retryWorkspace(active));
    await act(async () =>
      retried.resolve({ hits: [retryHit("stale", 1, "Stale result")] }),
    );
    expect(screen.queryByText("Stale result")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(searchInput().value).toBe("");
  },
);

test.each(contextChanges)(
  "ignores a pending detail retry after the %s changes",
  async (_, change) => {
    const hit = retryHit("m", 3, "Release checklist");
    const retried = deferred<AtomicMemoryDetail>();
    vi.spyOn(desktopApi, "search").mockResolvedValue({ hits: [hit] });
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce(timeout)
      .mockReturnValueOnce(retried.promise);
    const { user, panel, rerender } = await openTimedOutDetail();
    await user.click(panel.getByRole("button", { name: "Retry memory read" }));

    const active = change(connectedState.active!);
    rerender(retryWorkspace(active));
    await act(async () => retried.resolve(retryEntry(hit.artifact)));
    expect(screen.queryByText("Revision 3 of m")).toBeNull();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(desktopApi.atomicEntry).toHaveBeenCalledTimes(2);
  },
);

test.each(["another row is selected", "details close"])(
  "ignores a pending detail retry after %s",
  async (change) => {
    const refA = { family: "atomic-memory", artifact_id: "a", revision: 3 };
    const refB = { family: "atomic-memory", artifact_id: "b", revision: 1 };
    vi.spyOn(desktopApi, "search").mockResolvedValue({
      hits: [retryHit("a", 3, "Memory A"), retryHit("b", 1, "Memory B")],
    });
    const retried = deferred<AtomicMemoryDetail>();
    const atomicEntry = vi
      .spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce(timeout)
      .mockReturnValueOnce(retried.promise)
      .mockRejectedValueOnce(timeout)
      .mockImplementation(async (_, artifact) => retryEntry(artifact));
    const { user, panel } = await openTimedOutDetail("Memory A");
    await user.click(panel.getByRole("button", { name: "Retry memory read" }));

    if (change === "another row is selected") {
      await user.click(screen.getByRole("button", { name: "Memory B" }));
    } else {
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("complementary")).toBeNull();
      await user.click(screen.getByRole("button", { name: "Memory A" }));
    }

    // The new selection's own failure is retryable while the old retry is pending.
    const retry = await screen.findByRole("button", {
      name: "Retry memory read",
    });
    expect(retry.getAttribute("aria-disabled")).toBeNull();
    await user.click(retry);
    const expected = change === "another row is selected" ? refB : refA;
    expect(atomicEntry).toHaveBeenCalledTimes(4);
    expect(atomicEntry).toHaveBeenLastCalledWith(1, expected);
    await act(async () =>
      retried.resolve({ ...retryEntry(refA), text: "Stale revision text" }),
    );
    expect(
      await screen.findByText(
        `Revision ${expected.revision} of ${expected.artifact_id}`,
      ),
    ).toBeTruthy();
    expect(screen.queryByText("Stale revision text")).toBeNull();
  },
);

test.each([
  ["search", "forbidden", "This identity cannot perform this operation."],
  ["search", "unauthorized", "The Server requires a valid credential."],
  ["detail", "forbidden", "This identity cannot perform this operation."],
  ["detail", "unauthorized", "The Server requires a valid credential."],
])(
  "clears protected results when a retried %s read is %s",
  async (target, code, message) => {
    const hint =
      code === "forbidden"
        ? "Request permission for this operation, or choose an authorized connection or exact Scope. Health does not grant access."
        : "Review credentials and authentication in Connections, then explicitly check the connection. There is no automatic anonymous downgrade.";
    const state = vi
      .spyOn(desktopApi, "state")
      .mockImplementation(async () => ({ ...connectedState }));
    const search = vi.spyOn(desktopApi, "search");
    if (target === "search")
      search.mockRejectedValueOnce(timeout).mockRejectedValueOnce({ code });
    else search.mockResolvedValue({ hits: [retryHit("m", 3, "Private row")] });
    vi.spyOn(desktopApi, "atomicEntry")
      .mockRejectedValueOnce(timeout)
      .mockRejectedValueOnce({ code });
    const user = userEvent.setup();
    render(<RetryHarness />);
    await pasteInto(user, searchInput(), "release");
    if (target === "search") {
      await user.click(
        await screen.findByRole("button", { name: "Retry search" }),
      );
      expect(await screen.findByText(message, { exact: false })).toBeTruthy();
      expect(screen.getByRole("alert").textContent).toContain(hint);
      expect(screen.queryByRole("button", { name: /^Retry/ })).toBeNull();
    } else {
      await user.click(
        await screen.findByRole("button", { name: "Private row" }),
      );
      await user.click(
        await screen.findByRole("button", { name: "Retry memory read" }),
      );
      expect(await screen.findByRole("button", { name: "Retry" })).toBeTruthy();
      expect(screen.getByRole("alert").textContent).toContain(message);
      expect(screen.queryByRole("complementary")).toBeNull();
      expect(screen.queryByText("Private row")).toBeNull();
    }
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
    await waitFor(() => expect(state).toHaveBeenCalledTimes(2));
  },
);

test("clearing the query invalidates a detail retry even if the same saved row remains visible", async () => {
  const record = {
    ...privateRecord,
    artifact: { ...privateRecord.artifact, revision: 1 },
  };
  vi.spyOn(desktopApi, "remember").mockResolvedValueOnce({
    record: {
      operationId: "write",
      context: {
        connectionId: "connection-a",
        endpoint: "http://localhost",
        serverId: null,
        principal: null,
        generation: 1,
        scopeId: "scope-a",
      },
      status: "succeeded",
      references: [record.artifact],
      error: null,
    },
    result: { changed: true, records: [record] },
  });
  const pending = deferred<AtomicMemoryDetail>();
  vi.spyOn(desktopApi, "atomicEntry")
    .mockResolvedValueOnce(retryEntry(record.artifact))
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(pending.promise);
  vi.spyOn(desktopApi, "search").mockResolvedValue({
    hits: [retryHit("m", 1, record.text)],
  });
  const user = userEvent.setup();
  render(retryWorkspace());
  await user.click(screen.getByRole("button", { name: "Record memory" }));
  await pasteInto(user, screen.getByLabelText("Memory content"), record.text);
  await user.click(
    screen.getByRole("button", { name: "Save to current space" }),
  );
  expect(await screen.findByText("Revision 1 of m")).toBeTruthy();
  const input = searchInput();
  await pasteInto(user, input, "private");
  await user.click(await screen.findByRole("button", { name: record.text }));
  await user.click(
    await screen.findByRole("button", { name: "Retry memory read" }),
  );
  await user.clear(input);
  await act(async () => pending.resolve(retryEntry(record.artifact)));
  expect(screen.getByRole("button", { name: record.text })).toBeTruthy();
  expect(screen.queryByText("Revision 1 of m")).toBeNull();
  expect(screen.queryByRole("complementary")).toBeNull();
  expect(desktopApi.remember).toHaveBeenCalledTimes(1);
});

test.each([
  ["search", "unauthorized"],
  ["detail", "unauthorized"],
  ["search", "forbidden"],
  ["detail", "forbidden"],
])(
  "clears reopened Memories when a pending %s retry returns %s",
  async (target, code) => {
    const active = connectedState.active!;
    const initialState = {
      ...connectedState,
      active: {
        ...active,
        report: {
          ...active.report,
          supportedOperations: [
            ...active.report.supportedOperations,
            "list_atomic_memories",
          ],
        },
      },
    };
    vi.spyOn(desktopApi, "listMemories").mockResolvedValue({
      items: [privateRecord],
      next_cursor: null,
    });
    vi.spyOn(desktopApi, "state")
      .mockResolvedValueOnce(initialState)
      .mockResolvedValueOnce(
        code === "forbidden"
          ? initialState
          : {
              ...initialState,
              generation: 2,
              active: null,
              retryGeneration: 1,
            },
      );
    const pending = deferred<never>();
    const user = userEvent.setup();
    const { rerender } = render(<RetryHarness initialState={initialState} />);
    const button = await screen.findByRole("button", {
      name: privateRecord.text,
    });
    if (target === "search") {
      vi.spyOn(desktopApi, "search")
        .mockRejectedValueOnce(timeout)
        .mockReturnValueOnce(pending.promise);
      await pasteInto(user, searchInput(), "private");
      await user.click(
        await screen.findByRole("button", { name: "Retry search" }),
      );
    } else {
      vi.spyOn(desktopApi, "atomicEntry")
        .mockRejectedValueOnce(timeout)
        .mockReturnValueOnce(pending.promise);
      await user.click(button);
      await user.click(
        await screen.findByRole("button", { name: "Retry memory read" }),
      );
    }
    rerender(<RetryHarness open={false} />);
    rerender(<RetryHarness />);
    expect(
      await screen.findByRole("button", { name: privateRecord.text }),
    ).toBeTruthy();
    await act(async () => pending.reject({ code }));
    expect(screen.queryByText(privateRecord.text)).toBeNull();
    if (code === "forbidden") {
      expect(screen.getByRole("alert").textContent).toContain(
        "This identity cannot perform this operation.",
      );
      await user.click(screen.getByRole("button", { name: "Retry" }));
      expect(
        await screen.findByRole("button", { name: privateRecord.text }),
      ).toBeTruthy();
    } else {
      expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
    }
  },
);

test("a delayed denial cannot clear another space", async () => {
  const pending = deferred<never>();
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce({ hits: [retryHit("new", 1, "New space result")] });
  const user = userEvent.setup();
  const { rerender } = render(retryWorkspace());
  await pasteInto(user, searchInput(), "release");
  await user.click(await screen.findByRole("button", { name: "Retry search" }));

  const active = connectedState.active!;
  rerender(
    retryWorkspace({
      ...active,
      generation: 2,
      scope: { ...active.scope!, scope_id: "scope-b" },
    }),
  );
  await pasteInto(user, searchInput(), "release");
  await screen.findByRole("button", { name: "New space result" });
  await act(async () => pending.reject({ code: "forbidden" }));
  expect(screen.getByText("New space result")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

async function startForget() {
  const { user, rows, context } = inventoryMutationSetup();
  const pending = deferred<WriteOutcome>();
  const forget = vi
    .spyOn(desktopApi, "forgetAtomicMemory")
    .mockReturnValueOnce(pending.promise);
  await user.click(await screen.findByRole("button", { name: rows[0].text }));
  await user.click(await screen.findByRole("button", { name: "Forget" }));
  await user.click(
    within(screen.getByRole("alertdialog")).getByRole("button", {
      name: "Forget memory",
    }),
  );
  expect(forget).toHaveBeenCalledTimes(1);
  return () =>
    act(async () => {
      rows[0] = { ...rows[0], state: "forgotten", state_version: 2 };
      pending.resolve({
        record: {
          operationId: "forget",
          context,
          status: "succeeded",
          references: [],
          error: null,
        },
        result: { changed: true, records: [rows[0]] },
      });
    });
}

test.each(["before", "during"])(
  "keeps one search retry when Forget completes %s the retry",
  async (when) => {
    const finishForget = await startForget();
    const pending = deferred<MemorySearchResponse>();
    const search = vi
      .spyOn(desktopApi, "search")
      .mockRejectedValueOnce(timeout)
      .mockReturnValue(pending.promise);
    vi.useFakeTimers();
    fireEvent.change(searchInput(), { target: { value: "memory" } });
    await act(() => vi.advanceTimersByTimeAsync(250));
    if (when === "before") await finishForget();
    fireEvent.click(screen.getByRole("button", { name: "Retry search" }));
    if (when === "during") await finishForget();
    fireEvent.click(screen.getByRole("button", { name: "Retrying search…" }));
    expect(search).toHaveBeenCalledTimes(2);
    await act(() => vi.advanceTimersByTimeAsync(250));
    expect(search).toHaveBeenCalledTimes(2);
    const hits = [retryHit("second", 3, "Second memory")];
    if (when === "during") hits.push(retryHit("first", 1, "First memory"));
    await act(async () => pending.resolve({ hits }));
    expect(screen.getByRole("button", { name: "Second memory" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "First memory" })).toBeNull();
    expect(desktopApi.forgetAtomicMemory).toHaveBeenCalledTimes(1);
  },
);

test.each(["before", "during"])(
  "keeps the exact detail retry when Forget completes %s the retry",
  async (when) => {
    const finishForget = await startForget();
    const hit = retryHit("second", 3, "Second memory");
    const search = vi
      .spyOn(desktopApi, "search")
      .mockResolvedValue({ hits: [hit] });
    const pending = deferred<AtomicMemoryDetail>();
    vi.mocked(desktopApi.atomicEntry)
      .mockRejectedValueOnce(timeout)
      .mockReturnValueOnce(pending.promise);
    vi.useFakeTimers();
    fireEvent.change(searchInput(), { target: { value: "memory" } });
    await act(() => vi.advanceTimersByTimeAsync(250));
    const row = screen.getByRole("button", { name: hit.text });
    await act(async () => {
      fireEvent.click(row);
    });
    if (when === "before") await finishForget();
    fireEvent.click(screen.getByRole("button", { name: "Retry memory read" }));
    if (when === "during") await finishForget();
    await act(() => vi.advanceTimersByTimeAsync(250));
    expect(search).toHaveBeenCalledTimes(1);
    expect(desktopApi.atomicEntry).toHaveBeenLastCalledWith(1, hit.artifact);
    await act(async () => pending.resolve(retryEntry(hit.artifact)));
    expect(screen.getByText("Revision 3 of second")).toBeTruthy();
    expect(row.getAttribute("data-selected")).toBe("true");
    expect(desktopApi.forgetAtomicMemory).toHaveBeenCalledTimes(1);
  },
);

test.each(["search", "detail"])(
  "retries both failed reads after Forget, starting with %s",
  async (first) => {
    const finishForget = await startForget();
    const hit = retryHit("second", 3, "Second memory");
    const pending = deferred<void>();
    const search = vi
      .spyOn(desktopApi, "search")
      .mockResolvedValueOnce({ hits: [hit] })
      .mockRejectedValueOnce(timeout)
      .mockImplementationOnce(async () => {
        await pending.promise;
        return { hits: [retryHit("second", 4, "Updated memory")] };
      });
    const read = vi
      .mocked(desktopApi.atomicEntry)
      .mockRejectedValueOnce(timeout)
      .mockImplementationOnce(async (_, artifact) => {
        await pending.promise;
        return retryEntry(artifact);
      });
    const user = userEvent.setup();
    await pasteInto(user, searchInput(), "memory");
    await user.click(await screen.findByRole("button", { name: hit.text }));
    await finishForget();
    const retrySearch = await screen.findByRole("button", {
      name: "Retry search",
    });
    const retryDetail = screen.getByRole("button", {
      name: "Retry memory read",
    });
    const [start, other] =
      first === "search"
        ? [retrySearch, retryDetail]
        : [retryDetail, retrySearch];

    await user.click(start);
    fireEvent.click(other);
    expect(search).toHaveBeenCalledTimes(first === "search" ? 3 : 2);
    expect(read).toHaveBeenCalledTimes(first === "detail" ? 3 : 2);
    expect(other).toHaveProperty("disabled", true);
    await act(async () => pending.resolve());
    expect(other).toHaveProperty("disabled", false);
    await user.click(other);

    expect(screen.getByRole("button", { name: "Updated memory" })).toBeTruthy();
    expect(screen.getByText("Revision 3 of second")).toBeTruthy();
    expect(read).toHaveBeenLastCalledWith(1, hit.artifact);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(desktopApi.forgetAtomicMemory).toHaveBeenCalledTimes(1);
  },
);

test("keeps connection recovery when a retried read loses the connection", async () => {
  const writes = spyOnWritesAndRecovery();
  const interrupted: DesktopState = {
    ...connectedState,
    generation: 2,
    active: null,
    retryGeneration: connectedState.active!.generation,
  };
  vi.spyOn(desktopApi, "state")
    .mockResolvedValueOnce({ ...connectedState })
    .mockResolvedValueOnce(interrupted);
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockRejectedValueOnce(timeout);
  const user = userEvent.setup();
  render(<RetryHarness />);
  await pasteInto(user, searchInput(), "release");
  await user.click(await screen.findByRole("button", { name: "Retry search" }));

  expect(
    await screen.findByText(
      "The connection was interrupted. Retry to return to your space.",
    ),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry search" })).toBeNull();
  expectNoWritesOrRecovery(writes);
});

test("offers keyboard-accessible Chinese retry actions for search and detail reads", async () => {
  const searchRetry = deferred<MemorySearchResponse>();
  vi.spyOn(desktopApi, "search")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(searchRetry.promise);
  const detailRetry = deferred<AtomicMemoryDetail>();
  vi.spyOn(desktopApi, "atomicEntry")
    .mockRejectedValueOnce(timeout)
    .mockReturnValueOnce(detailRetry.promise);
  const user = userEvent.setup();
  render(
    <TooltipProvider>
      <MemoryWorkspace state={connectedState} language="zh" />
    </TooltipProvider>,
  );
  await pasteInto(
    user,
    screen.getByRole("textbox", { name: "搜索记忆" }),
    "发布",
  );
  await tabTo(user, await screen.findByRole("button", { name: "重试搜索" }));
  await user.keyboard("{Enter}");
  expect(
    screen
      .getByRole("button", { name: "正在重试搜索…" })
      .getAttribute("aria-disabled"),
  ).toBe("true");
  await act(async () =>
    searchRetry.resolve({ hits: [retryHit("m", 3, "版本清单")] }),
  );

  await user.click(screen.getByRole("button", { name: "版本清单" }));
  await tabTo(
    user,
    await screen.findByRole("button", { name: "重试读取记忆" }),
  );
  await user.keyboard("{Enter}");
  expect(
    screen
      .getByRole("button", { name: "正在重试读取记忆…" })
      .getAttribute("aria-disabled"),
  ).toBe("true");
  await act(async () => detailRetry.reject({ code: "not_found" }));
  expect(
    screen.getByText("该精确版本已不可用。Desktop 不会改为显示更新的版本。"),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "重试读取记忆" })).toBeNull();
});
