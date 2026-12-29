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

import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { isTauri } from "@tauri-apps/api/core";
import { desktopApi } from "../src/shared/ipc";
import type {
  ExactScopeStatistics,
  RecallTokenDay,
} from "../src/generated/ipc";
import type { Language } from "../src/app/messages";
import { Overview } from "../src/app/Overview";
import { TopBar } from "../src/app/TopBar";
import {
  previewDesktopState,
  previewDataScopeId,
  previewEmptyScopeId,
} from "../src/app/preview-data";

vi.mock("@tauri-apps/api/core", () => ({ isTauri: vi.fn(() => true) }));
vi.mock("../src/shared/ipc", () => ({
  desktopApi: {
    cancelStats: vi.fn().mockResolvedValue(undefined),
    stats: vi.fn(),
  },
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.mocked(isTauri).mockReturnValue(true);
});

function overviewProps(
  state = previewDesktopState(null, "zh", undefined, previewDataScopeId),
  language: Language = "zh",
) {
  return {
    state,
    language,
    onState: vi.fn(),
    onOpenLocalServer: vi.fn(),
    onOpenExistingServer: vi.fn(),
    contextPending: false,
  };
}

function connectedOverviewProps(language: Language, scopeId: string) {
  const state = previewDesktopState(null, language);
  const active = state.active!;
  active.connectionId = "existing-service";
  active.report.connectionId = active.connectionId;
  active.report.supportedOperations.push("get_stats");
  active.scope = { ...active.scope!, scope_id: scopeId };
  state.profiles[0].id = active.connectionId;
  return overviewProps(state, language);
}

function statsFixture(
  scopeId: string,
  activity: Record<string, [preparations: number, ready: number]>,
  comparable = 0,
): ExactScopeStatistics {
  const period = {
    preset: "30d",
    start_date: "2026-11-01",
    end_date: "2026-11-30",
    timezone: "UTC",
  } as const;
  const daily = Array.from({ length: 30 }, (_, index): RecallTokenDay => {
    const date = `2026-11-${String(index + 1).padStart(2, "0")}`;
    const [preparations, ready] = activity[date] ?? [0, 0];
    return {
      date,
      preparations,
      ready_preparations: ready,
      comparable_preparations: index === 0 ? comparable : 0,
      baseline_tokens: 0,
      recalled_tokens: 0,
      token_reduction: 0,
    };
  });
  const modelUsage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  const inventory = {
    sources: { total: 0, memory_processed: 0, memory_pending: 0 },
    artifacts: { total: 0, by_family: [] },
    candidates: {
      total: 0,
      pending: 0,
      approved: 0,
      rejected: 0,
      by_family: [],
    },
    memory: { entries: { total: 0, active: 0, inactive: 0, by_kind: [] } },
  };
  const usage = {
    period,
    totals: { generation: modelUsage, embedding: modelUsage },
    by_purpose: [],
    daily: [],
  };
  const recall = {
    period,
    estimator: null,
    daily,
    totals: {
      preparations: daily.reduce((total, day) => total + day.preparations, 0),
      ready_preparations: daily.reduce(
        (total, day) => total + day.ready_preparations,
        0,
      ),
      comparable_preparations: comparable,
      baseline_tokens: 0,
      recalled_tokens: 0,
      token_reduction: 0,
    },
  };
  return {
    selection: { mode: "exact", scope_ids: [scopeId] },
    scope_ids: [scopeId],
    as_of: "2026-12-01T01:27:43+08:00",
    inventory,
    usage,
    recall,
    by_scope: [
      {
        scope_id: scopeId,
        inventory,
        usage,
        recall,
        recurrence: {
          selected: 0,
          recurred: 0,
          avoided: 0,
          unknown: 0,
          unlinked_handoff_citations: 0,
          needing_review: 0,
          top_revisions: [],
        },
      },
    ],
  };
}

test("keeps the space overview visible when the active service is unavailable", () => {
  const state = previewDesktopState(null, "zh", undefined, previewDataScopeId);
  const failure = {
    code: "network" as const,
    requestId: null,
    dispatched: true,
  };
  state.active!.report = {
    ...state.active!.report,
    liveness: { value: null, error: failure },
    compatibilityVerified: false,
  };
  state.reports = [state.active!.report];

  render(<Overview {...overviewProps(state)} />);

  expect(screen.getByRole("heading", { name: "空间概览" })).toBeTruthy();
  expect(screen.queryByText("开始使用 PowerContext")).toBeNull();
});

test.each([false, true])(
  "renders empty preview statistics in browser and desktop (Tauri: %s)",
  (native) => {
    vi.mocked(isTauri).mockReturnValue(native);
    const state = previewDesktopState(null, "zh");
    const { container, rerender } = render(
      <Overview {...overviewProps(state)} />,
    );

    expect(screen.getByRole("heading", { name: "记忆概况" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "使用成效" })).toBeTruthy();
    expect(screen.getByText("当前周期没有准备请求。")).toBeTruthy();
    expect(container.querySelectorAll(".memory-summary-card dd")).toHaveLength(
      2,
    );
    for (const value of container.querySelectorAll(".memory-summary-card dd"))
      expect(value.textContent).toBe("0");
    expect(screen.getByText("暂无估算")).toBeTruthy();
    expect(screen.getByText("可比较样本 0 / 0")).toBeTruthy();
    expect(container.querySelector('[data-empty="true"]')).toBeTruthy();
    expect(screen.queryByText(/当前服务暂不支持空间统计/)).toBeNull();

    rerender(
      <Overview
        {...overviewProps(
          previewDesktopState(null, "zh", undefined, previewDataScopeId),
        )}
      />,
    );
    expect(screen.getByText("277")).toBeTruthy();
    expect(
      container.querySelector('[data-agent-connected="true"]'),
    ).toBeTruthy();

    rerender(
      <Overview
        {...overviewProps(
          previewDesktopState(null, "zh", undefined, previewEmptyScopeId),
        )}
      />,
    );
    expect(screen.getByText("当前周期没有准备请求。")).toBeTruthy();
    expect(desktopApi.stats).not.toHaveBeenCalled();
  },
);

test("keeps unsupported statistics feedback for a real service", () => {
  vi.mocked(isTauri).mockReturnValue(false);
  const state = previewDesktopState(null, "zh");
  state.active!.connectionId = "real-local-service";
  render(<Overview {...overviewProps(state)} />);

  expect(screen.getByText(/当前服务暂不支持空间统计/)).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "使用成效" })).toBeNull();
  expect(desktopApi.stats).not.toHaveBeenCalled();
});

test.each([
  { comparable: 0, estimate: "暂无估算" },
  { comparable: 3, estimate: "0" },
])(
  "reports an unchecked Agent and token reduction with $comparable comparable samples",
  async ({ comparable, estimate }) => {
    const scopeId = "project:token-comparison";
    vi.mocked(desktopApi.stats).mockResolvedValueOnce(
      statsFixture(scopeId, { "2026-11-01": [10, 10] }, comparable),
    );

    render(<Overview {...connectedOverviewProps("zh", scopeId)} />);

    expect(
      screen.getByRole("heading", { name: "Agent 连接未检查" }),
    ).toBeTruthy();
    expect(screen.queryByText("尚未连接本地 Agent")).toBeNull();
    const tokenMetric = (await screen.findByText("Token 节约")).parentElement!;
    expect(within(tokenMetric).getByText(estimate)).toBeTruthy();
    expect(
      within(tokenMetric).getByText(`可比较样本 ${comparable} / 10`),
    ).toBeTruthy();
  },
);

const activityCopy = {
  zh: {
    activity: "活跃情况",
    noRequests: "当前周期没有准备请求。",
    noReady: "当前周期有准备请求，但没有就绪的召回结果。",
    ready: "2 个活跃日，共 3 个就绪召回结果。",
    details: "每日活动明细",
    readyDay: "2026-11-28 · 就绪召回结果：2 · 准备请求：3",
    requestedDay: "2026-11-29 · 就绪召回结果：0 · 准备请求：4",
    quietDay: "2026-11-30 · 就绪召回结果：0 · 准备请求：0",
    overview: "使用成效",
    exactScope: "精确空间",
    coverage: "覆盖日期",
    observedAt: "快照时间",
    timestamp: "2026年11月30日 17:27:43 UTC",
  },
  en: {
    activity: "Activity",
    noRequests: "No preparation requests in this period.",
    noReady:
      "Preparation requests occurred, but none produced ready recall results.",
    ready: "3 ready recall results across 2 active days.",
    details: "Daily activity counts",
    readyDay: "2026-11-28 · Ready recall results: 2 · Preparation requests: 3",
    requestedDay:
      "2026-11-29 · Ready recall results: 0 · Preparation requests: 4",
    quietDay: "2026-11-30 · Ready recall results: 0 · Preparation requests: 0",
    overview: "Usage performance",
    exactScope: "Exact scope",
    coverage: "Covered dates",
    observedAt: "Snapshot time",
    timestamp: "Nov 30, 2026, 5:27:43 PM UTC",
  },
};

test.each(["zh", "en"] as const)(
  "distinguishes recalled activity and shows API snapshot metadata in %s",
  async (language) => {
    const user = userEvent.setup();
    const scopeId = `project:legacy  scope-${"x".repeat(120)}`;
    const stats = statsFixture(scopeId, {
      "2026-11-21": [1, 1],
      "2026-11-28": [3, 2],
      "2026-11-29": [4, 0],
    });
    vi.mocked(desktopApi.stats).mockResolvedValueOnce(stats);
    const t = activityCopy[language];
    render(<Overview {...connectedOverviewProps(language, scopeId)} />);

    const chart = within(
      await screen.findByRole("region", { name: t.activity }),
    );
    const image = chart.getByRole("img", { name: t.ready });
    expect(within(image).getByTitle(t.requestedDay)).toBeTruthy();
    expect(chart.queryByText(t.noRequests)).toBeNull();
    expect(chart.queryByText(t.noReady)).toBeNull();

    const overview = within(screen.getByRole("region", { name: t.overview }));
    expect(overview.getByText(t.exactScope)).toBeTruthy();
    expect(
      overview.getByText(language === "zh" ? "命中率 37.5%" : "Hit rate 37.5%"),
    ).toBeTruthy();
    expect(
      overview.getByText(
        language === "zh" ? "活跃天数占比 6.7%" : "Share of days 6.7%",
      ),
    ).toBeTruthy();
    const id = overview.getByText(scopeId, { normalizer: (text) => text });
    await user.click(id.closest("details")!.querySelector("summary")!);
    await user.click(
      overview.getByRole("button", {
        name: language === "zh" ? "复制空间 ID" : "Copy space ID",
      }),
    );
    expect(await navigator.clipboard.readText()).toBe(scopeId);

    expect(overview.getByText(t.coverage)).toBeTruthy();
    expect(overview.getByText("2026-11-01 – 2026-11-30 UTC")).toBeTruthy();
    expect(overview.getByText(t.observedAt)).toBeTruthy();
    expect(overview.getByText(t.timestamp).getAttribute("datetime")).toBe(
      stats.as_of,
    );
  },
);

test.each(["zh", "en"] as const)(
  "lets keyboard users open and read daily activity counts in %s",
  async (language) => {
    const user = userEvent.setup();
    const scopeId = "project:daily-activity";
    vi.mocked(desktopApi.stats).mockResolvedValueOnce(
      statsFixture(scopeId, {
        "2026-11-28": [3, 2],
        "2026-11-29": [4, 0],
      }),
    );
    const t = activityCopy[language];
    render(<Overview {...connectedOverviewProps(language, scopeId)} />);

    const chart = within(
      await screen.findByRole("region", { name: t.activity }),
    );
    const details = chart.getByRole("button", { name: t.details });
    expect(chart.queryByRole("list", { name: t.details })).toBeNull();

    screen.getByRole("combobox").focus();
    await user.tab();
    expect(document.activeElement).toBe(details);
    await user.keyboard("{Enter}");
    const days = within(chart.getByRole("list", { name: t.details }));
    expect(days.getAllByRole("listitem")).toHaveLength(30);
    expect(days.getByText(t.readyDay)).toBeTruthy();
    expect(days.getByText(t.requestedDay)).toBeTruthy();
    expect(days.getByText(t.quietDay)).toBeTruthy();

    await user.tab();
    expect(chart.queryByRole("list")?.contains(document.activeElement)).toBe(
      false,
    );
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(details);
    await user.keyboard(" ");
    expect(chart.queryByRole("list", { name: t.details })).toBeNull();
  },
);

test.each([
  ["zh", 0],
  ["zh", 4],
  ["en", 0],
  ["en", 4],
] as const)(
  "explains empty recall activity in %s with %i preparation requests",
  async (language, preparations) => {
    const user = userEvent.setup();
    const scopeId = "project:no-ready-recall";
    vi.mocked(desktopApi.stats).mockResolvedValueOnce(
      statsFixture(scopeId, { "2026-11-29": [preparations, 0] }),
    );
    const t = activityCopy[language];
    render(<Overview {...connectedOverviewProps(language, scopeId)} />);

    const chart = within(
      await screen.findByRole("region", { name: t.activity }),
    );
    expect(
      chart.getByText(preparations ? t.noReady : t.noRequests),
    ).toBeTruthy();
    expect(
      chart.queryByText(preparations ? t.noRequests : t.noReady),
    ).toBeNull();
    expect(chart.queryByRole("img")).toBeNull();
    if (!preparations)
      expect(
        screen.getByText(language === "zh" ? "命中率 —" : "Hit rate —"),
      ).toBeTruthy();
    if (preparations) {
      await user.click(chart.getByRole("button", { name: t.details }));
      const days = within(chart.getByRole("list", { name: t.details }));
      expect(days.getByText(t.requestedDay)).toBeTruthy();
    } else {
      expect(chart.queryByRole("button", { name: t.details })).toBeNull();
    }
  },
);

test("expresses an unavailable service through the global red status dot", () => {
  const state = previewDesktopState(null, "zh", undefined, previewDataScopeId);
  const failure = {
    code: "network" as const,
    requestId: null,
    dispatched: true,
  };
  state.active!.report = {
    ...state.active!.report,
    readiness: { value: null, error: failure },
  };
  state.reports = [state.active!.report];

  const { container } = render(
    <TopBar state={state} language="zh" onManageConnections={vi.fn()} />,
  );

  expect(
    screen.getByRole("button", {
      name: /当前服务.*服务异常/,
    }),
  ).toBeTruthy();
  expect(container.querySelector(".service-status-dot-danger")).toBeTruthy();
});
