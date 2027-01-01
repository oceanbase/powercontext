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

// Tauri IPC is simulated here: `invoke` is the only mock, so these tests cover
// the Desktop UI and the exact commands it sends, not a native client or Server.

import { useState } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { invoke } from "@tauri-apps/api/core";

import { MemoryWorkspace } from "../src/app/MemoryWorkspace";
import type { Language } from "../src/app/messages";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type {
  ArtifactReference,
  AtomicMemoryDetail,
  DesktopState,
  MemorySearchResponse,
} from "../src/generated/ipc";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

type Args = Record<string, unknown>;
type PendingRead = {
  command: string;
  args: Args;
  resolve: (value: unknown) => void;
  reject: (error: unknown) => void;
};

// Reads stay pending until the test settles them in the order it needs.
let reads: PendingRead[];
let nativeState: DesktopState;
let otherCommands: Map<string, (args: Args) => unknown>;

beforeEach(() => {
  vi.useFakeTimers();
  // Testing Library only advances fake timers it finds through this global.
  vi.stubGlobal("jest", { advanceTimersByTime: vi.advanceTimersByTime });
  reads = [];
  nativeState = connectedState;
  otherCommands = new Map([["desktop_state", () => nativeState]]);
  vi.mocked(invoke).mockImplementation(async (command, args) => {
    if (command === "search_memory" || command === "atomic_memory_entry")
      return new Promise((resolve, reject) => {
        reads.push({ command, args: args as Args, resolve, reject });
      });
    const handler = otherCommands.get(command);
    if (!handler) throw new Error(`Unexpected command: ${command}`);
    return handler(args as Args);
  });
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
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
        "replace_artifact",
        "get_atomic_memory_state",
        "change_atomic_memory_lifecycle",
      ],
    },
  },
};

const plan: ArtifactReference = {
  family: "atomic-memory",
  artifact_id: "release-plan",
  revision: 3,
};
const notes: ArtifactReference = { ...plan, artifact_id: "release-notes" };

function results(...hits: [ArtifactReference, string][]): MemorySearchResponse {
  return {
    hits: hits.map(([artifact, text]) => ({
      artifact,
      text,
      score: 1,
      matched_by: ["fts"],
    })),
  };
}
const releaseResults = results([plan, "Plan row"], [notes, "Notes row"]);

function detail(artifact: ArtifactReference, text: string): AtomicMemoryDetail {
  return { artifact, kind: "note", text, source_refs: [] };
}

function Workspace({
  state,
  language = "en",
}: {
  state: DesktopState;
  language?: Language;
}) {
  const [native, setNative] = useState<DesktopState>();
  return (
    <TooltipProvider>
      <MemoryWorkspace
        state={native && native.generation > state.generation ? native : state}
        language={language}
        onState={setNative}
      />
    </TooltipProvider>
  );
}

function renderWorkspace(language: Language = "en") {
  const user = userEvent.setup({
    advanceTimers: (ms) => vi.advanceTimersByTimeAsync(ms),
  });
  const view = render(<Workspace state={connectedState} language={language} />);
  return {
    user,
    show: (state: DesktopState) => view.rerender(<Workspace state={state} />),
  };
}

const searchField = () =>
  screen.getByRole<HTMLInputElement>("textbox", { name: "Search memories" });
const retryButton = () => screen.getByRole("button", { name: "Retry" });
const pendingButton = () => screen.getByRole("button", { name: "Retrying…" });
const detailPanel = () =>
  screen.getByRole("complementary", { name: "Memory details" });
const readsOf = (command: string) =>
  reads.filter((read) => read.command === command);
const sentCommands = () =>
  new Set(vi.mocked(invoke).mock.calls.map(([command]) => command));

// Covers the pause between typing or retrying and sending a search.
const settle = () => act(() => vi.advanceTimersByTimeAsync(250));

async function enterQuery(value: string) {
  fireEvent.change(searchField(), { target: { value } });
  await settle();
}

async function succeed(read: PendingRead, value: unknown) {
  await act(async () => read.resolve(value));
}

async function fail(read: PendingRead, code: string) {
  await act(async () => read.reject({ code }));
}

async function failSearch(code = "timeout") {
  await enterQuery("release");
  await fail(reads.at(-1)!, code);
}

async function failDetail(code = "timeout") {
  await enterQuery("release");
  await succeed(reads.at(-1)!, releaseResults);
  fireEvent.click(screen.getByRole("button", { name: "Plan row" }));
  await fail(reads.at(-1)!, code);
}

test("retries a timed-out search for the same query until it returns results", async () => {
  const { user } = renderWorkspace();
  await failSearch();
  expect(screen.getByRole("alert").textContent).toContain(
    "The request timed out.",
  );
  expect(searchField().value).toBe("release");

  retryButton().focus();
  await user.keyboard("{Enter}");
  await settle();
  // Progress is visible while the failure and the query stay in place.
  expect(pendingButton()).toBe(document.activeElement);
  expect(screen.getByRole("alert").textContent).toContain(
    "The request timed out.",
  );
  expect(searchField().value).toBe("release");

  await fail(reads[1], "network");
  expect(screen.getByRole("alert").textContent).toContain(
    "Unable to reach the Server.",
  );
  expect(screen.getByRole("alert").textContent).not.toContain("timed out");
  expect(retryButton()).toBe(document.activeElement);

  await user.keyboard(" ");
  await settle();
  await succeed(reads[2], releaseResults);
  expect(screen.getByRole("button", { name: "Plan row" })).toBeTruthy();
  expect(screen.getByText("2 results")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(searchField().value).toBe("release");
  expect(reads.map(({ command, args }) => [command, args])).toEqual(
    Array(3).fill(["search_memory", { generation: 1, query: "release" }]),
  );
  expect(sentCommands()).toEqual(new Set(["search_memory", "desktop_state"]));

  // The button is gone, so the next Tab continues into the results it produced.
  expect(document.activeElement).toBe(
    screen.getByRole("region", { name: "Memories" }),
  );
  await user.tab();
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Plan row" }),
  );
});

test("shows the empty state when a retried search finds nothing", async () => {
  renderWorkspace();
  await failSearch();
  fireEvent.click(retryButton());
  await settle();
  await succeed(reads[1], results());
  expect(screen.getByText("No memories match these conditions")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(searchField().value).toBe("release");
});

test("retries revision 3 after revision 4 is published and keeps the selection", async () => {
  const { user } = renderWorkspace();
  await failDetail();
  const row = () => screen.getByRole("button", { name: "Plan row" });
  const expectResultsKept = () => {
    expect(row().dataset.selected).toBe("true");
    expect(screen.getByRole("button", { name: "Notes row" })).toBeTruthy();
    expect(searchField().value).toBe("release");
  };
  expect(within(detailPanel()).getByRole("alert").textContent).toContain(
    "The request timed out.",
  );
  expectResultsKept();

  // A teammate saves revision 4: the store can now serve both revisions.
  const store = new Map([
    [3, detail(plan, "Text of revision 3")],
    [4, detail({ ...plan, revision: 4 }, "Text of revision 4")],
  ]);
  retryButton().focus();
  await user.keyboard("{Enter}");
  expect(pendingButton()).toBe(document.activeElement);
  expectResultsKept();
  await fail(reads[2], "server");
  expect(within(detailPanel()).getByRole("alert").textContent).toContain(
    "The Server cannot complete this request right now.",
  );
  expect(retryButton()).toBe(document.activeElement);
  expectResultsKept();

  await user.keyboard("{Enter}");
  const { artifact } = reads[3].args as { artifact: ArtifactReference };
  await succeed(reads[3], store.get(artifact.revision));
  expect(within(detailPanel()).getByText("Text of revision 3")).toBeTruthy();
  expect(screen.queryByText("Text of revision 4")).toBeNull();
  expectResultsKept();
  expect(readsOf("atomic_memory_entry").map(({ args }) => args)).toEqual(
    Array(3).fill({ generation: 1, artifact: plan }),
  );
  expect(sentCommands()).toEqual(
    new Set(["search_memory", "atomic_memory_entry", "desktop_state"]),
  );
  expect(document.activeElement).toBe(
    screen.getByRole("heading", { name: "Memory details" }),
  );
});

test("reports a revision that is gone without opening another one", async () => {
  renderWorkspace();
  await failDetail();
  fireEvent.click(retryButton());
  await fail(reads[2], "not_found");
  const alert = within(detailPanel()).getByRole("alert");
  expect(alert.textContent).toContain("Revision 3 is no longer available");
  expect(alert.textContent).toContain(
    "No other revision was opened in its place.",
  );
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(
    screen.getByRole("button", { name: "Plan row" }).dataset.selected,
  ).toBe("true");
  await settle();
  expect(readsOf("atomic_memory_entry").map(({ args }) => args)).toEqual(
    Array(2).fill({ generation: 1, artifact: plan }),
  );
});

test.each([
  ["search", failSearch, "search_memory"],
  ["revision", failDetail, "atomic_memory_entry"],
] as const)(
  "sends one %s retry for a burst of clicks and key presses",
  async (_, failRead, command) => {
    const { user } = renderWorkspace();
    await failRead();
    // Clicks delivered before the interface can render the pending state.
    act(() => {
      const button = retryButton();
      button.click();
      button.click();
      button.click();
    });
    pendingButton().focus();
    await user.dblClick(pendingButton());
    await user.keyboard("{Enter}{Enter}  ");
    await settle();
    await user.keyboard("{Enter} ");
    await settle();
    expect(readsOf(command)).toHaveLength(2);

    // A second transient failure allows exactly one more.
    await fail(reads.at(-1)!, "timeout");
    await user.keyboard("{Enter}{Enter}");
    await settle();
    expect(readsOf(command)).toHaveLength(3);
  },
);

test("ignores a retried search that answers after the query changes", async () => {
  renderWorkspace();
  await failSearch();
  fireEvent.click(retryButton());
  await settle();
  const stale = reads[1];
  await enterQuery("roadmap");
  await succeed(stale, releaseResults);
  expect(screen.queryByText("Plan row")).toBeNull();
  expect(screen.getByRole("status").textContent).toContain(
    "Searching memories…",
  );
  await succeed(reads[2], results([notes, "Roadmap row"]));
  expect(screen.getByRole("button", { name: "Roadmap row" })).toBeTruthy();
  expect(reads[2].args).toEqual({ generation: 1, query: "roadmap" });
});

test("ignores a retried revision that answers after another memory is selected", async () => {
  renderWorkspace();
  await failDetail();
  fireEvent.click(retryButton());
  const stale = reads[2];
  fireEvent.click(screen.getByRole("button", { name: "Notes row" }));
  await succeed(stale, detail(plan, "Text of the plan"));
  expect(screen.queryByText("Text of the plan")).toBeNull();
  await succeed(reads[3], detail(notes, "Text of the notes"));
  expect(within(detailPanel()).getByText("Text of the notes")).toBeTruthy();
});

const active = connectedState.active!;
// Native starts a new generation for each of these changes.
const changedContexts: [string, DesktopState][] = [
  [
    "space",
    {
      ...connectedState,
      generation: 2,
      active: {
        ...active,
        generation: 2,
        scope: { ...active.scope!, scope_id: "scope-b" },
      },
    },
  ],
  [
    "connection",
    {
      ...connectedState,
      generation: 2,
      active: { ...active, generation: 2, connectionId: "connection-b" },
    },
  ],
  [
    "identity",
    {
      ...connectedState,
      generation: 2,
      active: {
        ...active,
        generation: 2,
        report: {
          ...active.report,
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
      },
    },
  ],
];

test.each(changedContexts)(
  "ignores retried reads that answer after the %s changes",
  async (_, nextState) => {
    const { show } = renderWorkspace();
    await failSearch();
    fireEvent.click(retryButton());
    await settle();
    show(nextState);
    await succeed(reads[1], releaseResults);
    expect(screen.queryByText("Plan row")).toBeNull();
    expect(searchField().value).toBe("");

    // The new context reads for itself and is not replayed the old query.
    await settle();
    expect(readsOf("search_memory")).toHaveLength(2);
    cleanup();

    reads = [];
    const second = renderWorkspace();
    await failDetail();
    fireEvent.click(retryButton());
    second.show(nextState);
    await succeed(reads[2], detail(plan, "Private text"));
    expect(screen.queryByText("Private text")).toBeNull();
    expect(
      screen.queryByRole("complementary", { name: "Memory details" }),
    ).toBeNull();
    expect(readsOf("atomic_memory_entry")).toHaveLength(2);
  },
);

test.each(["forbidden", "unauthorized"])(
  "clears protected results when a retry is %s",
  async (code) => {
    const { user } = renderWorkspace();
    await failDetail();
    retryButton().focus();
    await user.keyboard("{Enter}");
    await fail(reads[2], code);
    expect(screen.queryByText("Plan row")).toBeNull();
    expect(
      screen.queryByRole("complementary", { name: "Memory details" }),
    ).toBeNull();
    expect(document.activeElement).toBe(
      screen.getByRole("heading", { name: "Memories" }),
    );

    // The existing access recovery reads again only when asked, and a retried
    // search that is denied does not offer a retry of its own.
    await settle();
    expect(reads).toHaveLength(3);
    fireEvent.click(retryButton());
    await settle();
    await fail(reads[3], "timeout");
    fireEvent.click(retryButton());
    await settle();
    await fail(reads[4], code);
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  },
);

test("a superseded retry that is denied still clears protected results", async () => {
  renderWorkspace();
  await failDetail();
  fireEvent.click(retryButton());
  const superseded = reads[2];
  fireEvent.click(screen.getByRole("button", { name: "Notes row" }));
  await succeed(reads[3], detail(notes, "Text of the notes"));
  await fail(superseded, "forbidden");
  expect(screen.queryByText("Text of the notes")).toBeNull();
  expect(screen.queryByText("Plan row")).toBeNull();
});

test.each([
  "forbidden",
  "unauthorized",
  "not_found",
  "invalid_input",
  "invalid_response",
  "response_too_large",
  "tls",
  "redirect",
])("does not offer to retry a search that failed with %s", async (code) => {
  renderWorkspace();
  await failSearch(code);
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test.each(["not_found", "invalid_response", "response_too_large"])(
  "does not offer to retry a revision that failed with %s",
  async (code) => {
    renderWorkspace();
    await failDetail(code);
    expect(within(detailPanel()).getByRole("alert")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  },
);

test("hands over to connection recovery when a retry loses the connection", async () => {
  renderWorkspace();
  await failSearch();
  fireEvent.click(retryButton());
  await settle();
  nativeState = {
    ...connectedState,
    generation: 2,
    active: null,
    retryGeneration: 1,
  };
  await fail(reads[1], "network");
  expect(
    screen.getByText(
      "The connection was interrupted. Retry to return to your space.",
    ),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry read" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  await settle();
  expect(reads).toHaveLength(2);
});

// Another memory stays selected while a forgotten one refreshes the search.
async function selectFailedDetailDuringForget() {
  otherCommands
    .set("list_atomic_memories", () => ({ items: [], next_cursor: null }))
    .set("atomic_memory_state", () => ({
      artifact: plan,
      state: "active",
      state_version: 1,
      merged_into_id: null,
    }));
  let finishForget!: (value: unknown) => void;
  otherCommands.set(
    "forget_atomic_memory",
    () => new Promise((resolve) => (finishForget = resolve)),
  );
  const listing: DesktopState = {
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
  nativeState = listing;
  render(<Workspace state={listing} />);
  await enterQuery("release");
  await succeed(reads[0], releaseResults);
  fireEvent.click(screen.getByRole("button", { name: "Plan row" }));
  await succeed(reads[1], detail(plan, "Text of the plan"));
  fireEvent.click(screen.getByRole("button", { name: "Forget" }));
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "Forget memory" })),
  );
  fireEvent.click(screen.getByRole("button", { name: "Notes row" }));
  await fail(reads[2], "timeout");
  return () =>
    act(async () =>
      finishForget({
        record: { status: "succeeded", references: [], error: null },
        result: { changed: true, records: [] },
      }),
    );
}

test("retries one read at a time when the search and the selected revision both failed", async () => {
  const completeForget = await selectFailedDetailDuringForget();
  await completeForget();
  await settle();
  await fail(reads[3], "timeout");

  const list = within(screen.getByRole("region", { name: "Memories" }));
  const panel = within(detailPanel());
  fireEvent.click(panel.getByRole("button", { name: "Retry" }));
  const searchRetry = list.getByRole("button", { name: "Retry" });
  expect(searchRetry.getAttribute("aria-disabled")).toBe("true");
  fireEvent.click(searchRetry);
  await settle();
  expect(reads).toHaveLength(5);
  await succeed(reads[4], detail(notes, "Text of the notes"));
  expect(panel.getByText("Text of the notes")).toBeTruthy();

  fireEvent.click(list.getByRole("button", { name: "Retry" }));
  await settle();
  await succeed(reads[5], results([notes, "Notes row"]));
  expect(list.getByRole("button", { name: "Notes row" })).toBeTruthy();
  expect(panel.getByText("Text of the notes")).toBeTruthy();
  // Neither retry repeats the write that came before it.
  expect(
    vi
      .mocked(invoke)
      .mock.calls.filter(([command]) => command === "forget_atomic_memory"),
  ).toHaveLength(1);
});

test("does not retry a revision while a forgotten memory refreshes the search", async () => {
  const completeForget = await selectFailedDetailDuringForget();
  await completeForget();
  const panel = within(detailPanel());
  const retry = () => panel.getByRole("button", { name: "Retry" });

  // The refresh is scheduled first and then pending.
  fireEvent.click(retry());
  expect(retry().getAttribute("aria-disabled")).toBe("true");
  await settle();
  fireEvent.click(retry());
  expect(reads.slice(3).map(({ command }) => command)).toEqual([
    "search_memory",
  ]);

  await succeed(reads[3], results([notes, "Notes row"]));
  expect(retry().getAttribute("aria-disabled")).toBe("false");
  fireEvent.click(retry());
  await succeed(reads[4], detail(notes, "Text of the notes"));
  expect(panel.getByText("Text of the notes")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Notes row" })).toBeTruthy();
});

test.each(["succeeds", "fails"])(
  "refreshes the search after a pending revision retry %s",
  async (outcome) => {
    const completeForget = await selectFailedDetailDuringForget();
    const panel = within(detailPanel());
    fireEvent.click(panel.getByRole("button", { name: "Retry" }));
    await completeForget();
    await settle();
    expect(reads).toHaveLength(4);

    if (outcome === "succeeds")
      await succeed(reads[3], detail(notes, "Text of the notes"));
    else await fail(reads[3], "timeout");
    expect(reads[4].command).toBe("search_memory");
    await succeed(reads[4], results([notes, "Notes row"]));
    expect(screen.getByRole("button", { name: "Notes row" })).toBeTruthy();
    if (outcome === "succeeds")
      expect(panel.getByText("Text of the notes")).toBeTruthy();
    else
      expect(
        panel
          .getByRole("button", { name: "Retry" })
          .getAttribute("aria-disabled"),
      ).toBe("false");
    expect(reads).toHaveLength(5);
  },
);

test("shows the retry action, progress and missing revision in Chinese", async () => {
  renderWorkspace("zh");
  fireEvent.change(screen.getByRole("textbox", { name: "搜索记忆" }), {
    target: { value: "发布" },
  });
  await settle();
  await fail(reads[0], "timeout");
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  expect(screen.getByRole("button", { name: "正在重试…" })).toBeTruthy();
  await settle();
  await succeed(reads[1], results([plan, "第一条记录"]));

  fireEvent.click(screen.getByRole("button", { name: "第一条记录" }));
  await fail(reads[2], "timeout");
  fireEvent.click(screen.getByRole("button", { name: "重试" }));
  expect(screen.getByRole("button", { name: "正在重试…" })).toBeTruthy();
  await fail(reads[3], "not_found");
  expect(screen.getByRole("alert").textContent).toContain("版本 3 已不可用");
  expect(screen.getByRole("alert").textContent).toContain(
    "没有改为打开其他版本",
  );
});
