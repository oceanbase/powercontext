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
import { invoke } from "@tauri-apps/api/core";

import { MemoryWorkspace } from "../src/app/MemoryWorkspace";
import { MemoryWorkspaceContent } from "../src/app/MemoryWorkspaceContent";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  AtomicMemoryDetail,
  AtomicMemoryRecord,
  DesktopState,
  ListAtomicMemoryResponse,
} from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const emptyFact = { value: null, error: null };
const connectedState: DesktopState = {
  generation: 1,
  profiles: [],
  reports: [],
  compatibilityProfiles: [],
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
      supportedOperations: ["search_memory"],
    },
  },
};

test("searches, saves and reads exact records in the active native space", async () => {
  const active = connectedState.active!;
  const state: DesktopState = {
    ...connectedState,
    active: {
      ...active,
      report: {
        ...active.report,
        supportedOperations: [
          "search_memory",
          "get_artifact_revision",
          "remember_memory",
        ],
      },
    },
  };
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
      <MemoryWorkspace state={state} language="en" />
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
  expect(screen.getByText("1 memories")).toBeTruthy();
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
  vi.spyOn(desktopApi, "listMemories").mockImplementation(
    (_, lifecycle, cursor) => {
      if (cursor) return Promise.reject({ code: "forbidden" });
      if (lifecycle === "active")
        return Promise.resolve({ items: [privateRow], next_cursor: "cursor" });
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
});
