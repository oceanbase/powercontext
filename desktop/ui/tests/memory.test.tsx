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
import { afterEach, expect, test, vi } from "vitest";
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
  AtomicMemoryDetail,
  AtomicMemoryRecord,
  DesktopState,
  ListAtomicMemoryResponse,
  MemorySearchResponse,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

afterEach(() => {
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

  await user.type(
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
  await user.type(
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

test("copies exact native Memory content and citation", async () => {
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
  vi.mocked(invoke)
    .mockResolvedValueOnce({
      hits: [first, second].map(({ artifact }) => ({
        artifact,
        text: `Search preview ${artifact.revision}`,
        score: 1,
        matched_by: ["fts"],
      })),
    })
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce(second);
  const user = userEvent.setup();
  const clipboard = vi.spyOn(navigator.clipboard, "writeText");
  const { rerender } = render(
    <TooltipProvider>
      <MemoryWorkspace state={state} language="en" />
    </TooltipProvider>,
  );

  await user.type(
    screen.getByRole("textbox", { name: "Search memories" }),
    "body",
  );
  await user.click(
    await screen.findByRole("button", { name: "Search preview 3" }),
  );
  expect(await screen.findByText("第一条 Exact body")).toBeTruthy();
  expect(invoke).toHaveBeenCalledWith("atomic_memory_entry", {
    generation: active.generation,
    artifact: first.artifact,
  });
  const panel = within(
    screen.getByRole("complementary", { name: "Memory details" }),
  );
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

  await user.click(screen.getByRole("button", { name: "Search preview 4" }));
  expect(await panel.findByText(second.text)).toBeTruthy();
  expect(panel.getByText("No sources attached")).toBeTruthy();
  expect(panel.queryByText("讨论 1", { exact: false })).toBeNull();
  expect(panel.getByRole("status").textContent).toBe("");
  expect(panel.queryByRole("button", { name: "Copy citation" })).toBeNull();
  await user.click(panel.getByRole("button", { name: "Revision details" }));
  await user.click(panel.getByRole("button", { name: "Copy citation" }));
  expect(JSON.parse(clipboard.mock.lastCall![0])).toEqual(second.artifact);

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
  await user.type(screen.getByRole("textbox", { name: "搜索记忆" }), "查找");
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
  await user.type(screen.getByLabelText("Memory content"), "New memory");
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
    await user.type(screen.getByLabelText("Memory content"), "Remember this");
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
      await user.type(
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
    await user.type(screen.getByLabelText("Memory content"), "Shared wording");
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
    await user.type(screen.getByLabelText("Memory content"), "Shared wording");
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
    await user.type(screen.getByLabelText("Memory content"), "Shared wording");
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
