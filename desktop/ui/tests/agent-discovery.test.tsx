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
  renderHook,
  screen,
} from "@testing-library/react";
import { StrictMode } from "react";
import { App } from "../src/app/App";
import { DiscoveredAgents } from "../src/app/DiscoveredAgents";
import { useAgentDiscovery } from "../src/app/useAgentDiscovery";
import type {
  AgentDiscoveryReply,
  AgentHostStatus,
  OpsInspectionReply,
} from "../src/generated/ipc";
import { opsApi } from "../src/shared/ops";
import { desktopApi } from "../src/shared/ipc";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  localStorage.clear();
});

const host: AgentHostStatus = {
  hostId: "codex",
  instanceRef: null,
  installState: "installed",
  integrationStatus: "configured",
  pluginEnabled: true,
  endpointDigest: "c".repeat(64),
  configuredEndpoint: "http://127.0.0.1:8000",
  allowInsecureHttp: false,
  credentialStatus: "not_applicable",
  bindingScopeKind: "workspace_dynamic",
  capturePrompts: true,
  hostVersion: "0.174.0",
  pluginVersion: "1.1.0",
  bundledPluginVersion: "1.1.0",
  updateAvailable: false,
  hostGuidanceCode: null,
  diagnosticCode: null,
  supportedActions: [],
  serviceRelation: "other_service",
  matchedProfileIds: [],
  endpointMatchKind: null,
};
const reply: AgentDiscoveryReply = { hosts: [host], otherConfigurations: [] };

test("Home and Services & Agents keep the same local results when Server state and later discovery fail", async () => {
  localStorage.setItem("desktop-language", "en");
  vi.spyOn(desktopApi, "state").mockRejectedValue({ code: "storage" });
  const discover = vi
    .spyOn(opsApi, "agentDiscover")
    .mockResolvedValueOnce(reply)
    .mockRejectedValueOnce("timeout")
    .mockRejectedValueOnce("integrity_failure");
  render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
  expect(await screen.findByText(/Enabled · Usage unconfirmed/)).toBeTruthy();
  expect(screen.getByText(/Default configuration unconfirmed/)).toBeTruthy();
  expect(discover).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Services & Agents" }));
  expect(
    await screen.findByText(/Detection failed · Showing previous results/),
  ).toBeTruthy();
  expect(screen.getByText(/Enabled · Usage unconfirmed/)).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: "Retry Agent detection" }),
  );
  expect(
    await screen.findByText(
      /Agent management unavailable · Showing previous results/,
    ),
  ).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(
    discover.mock.calls.map(([input]) => input.refreshHostVersions),
  ).toEqual([false, false, true]);
});

const managedService = {
  resourceId: "managed-runtime",
  installationId: "managed-installation",
  registration: "installed",
  support: "supported",
  managerOwnership: "owned",
  endpoint: host.configuredEndpoint!,
} as const;
const stopped: OpsInspectionReply = {
  outcome: "succeeded",
  components: {
    ...managedService,
    manager: "inactive",
    liveness: "unreachable",
  },
};
const running: OpsInspectionReply = {
  outcome: "succeeded",
  components: { ...managedService, manager: "active", liveness: "live" },
};

async function openStoppedService() {
  localStorage.setItem("desktop-language", "en");
  vi.spyOn(desktopApi, "state").mockRejectedValue({ code: "storage" });
  vi.spyOn(opsApi, "agentDiscover").mockResolvedValue(reply);
  const inspect = vi.spyOn(opsApi, "inspect").mockResolvedValue(stopped);
  render(<App />);
  fireEvent.click(screen.getByRole("button", { name: "Services & Agents" }));
  expect(await screen.findByText(/Local service stopped/)).toBeTruthy();
  return inspect;
}

test.each(["Services & Agents", "Home"])(
  "Refresh on %s detects an external restart and stop without waiting for a poll",
  async (page) => {
    const inspect = await openStoppedService();
    if (page === "Home") {
      fireEvent.click(screen.getByRole("button", { name: "Home" }));
      expect(await screen.findByText(/Local service stopped/)).toBeTruthy();
    }
    inspect.mockResolvedValue(running);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    });
    expect(screen.queryByText(/Local service stopped/)).toBeNull();
    expect(screen.getByText(/Enabled · Usage unconfirmed/)).toBeTruthy();
    inspect.mockResolvedValue(stopped);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText(/Local service stopped/)).toBeTruthy();
  },
);

test("a late focus inspection cannot restore a stale stop after Services & Agents refresh", async () => {
  const inspect = await openStoppedService();
  let finishFocus!: (report: OpsInspectionReply) => void;
  let finishRefresh!: (report: OpsInspectionReply) => void;
  inspect
    .mockReturnValueOnce(new Promise((resolve) => (finishFocus = resolve)))
    .mockReturnValueOnce(new Promise((resolve) => (finishRefresh = resolve)));
  fireEvent.focus(window);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  });
  expect(screen.queryByText(/Local service stopped/)).toBeNull();
  expect(screen.getByText(/Enabled · Usage unconfirmed/)).toBeTruthy();
  await act(async () => finishRefresh(running));
  await act(async () => finishFocus(stopped));
  expect(screen.queryByText(/Local service stopped/)).toBeNull();
  expect(screen.getByText("Running")).toBeTruthy();
});

test("a failed manual inspection clears the Agent stop until focus confirms it again", async () => {
  const inspect = await openStoppedService();
  inspect.mockRejectedValueOnce("timeout");
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText("Status unavailable")).toBeTruthy();
  expect(screen.queryByText(/Local service stopped/)).toBeNull();
  expect(screen.getByText(/Enabled · Usage unconfirmed/)).toBeTruthy();
  fireEvent.focus(window);
  expect(await screen.findByText(/Local service stopped/)).toBeTruthy();
});

test("a late Home inspection cannot overwrite a newer service observation", async () => {
  let resolve!: (report: OpsInspectionReply) => void;
  const initial = new Promise<OpsInspectionReply>((done) => (resolve = done));
  vi.spyOn(opsApi, "inspect")
    .mockReturnValueOnce(initial)
    .mockResolvedValue({
      outcome: "succeeded",
      components: { liveness: "live" },
    });
  vi.spyOn(opsApi, "agentDiscover").mockResolvedValue(reply);
  const { result } = renderHook(() => useAgentDiscovery("home", false));
  await act(async () => result.current.refresh());
  await act(async () =>
    resolve({
      outcome: "succeeded",
      components: { manager: "inactive", endpoint: host.configuredEndpoint! },
    }),
  );
  expect(result.current.reply).toEqual(reply);
  expect(result.current.homeStoppedEndpoint).toBeUndefined();
});

test.each(["home", "connections"])(
  "polls %s, defers early focus and stops after navigation",
  async (page) => {
    vi.useFakeTimers();
    const discover = vi.spyOn(opsApi, "agentDiscover").mockResolvedValue(reply);
    const { result, rerender, unmount } = renderHook(
      (page: string) => useAgentDiscovery(page, false),
      { initialProps: page },
    );
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    window.dispatchEvent(new Event("focus"));
    window.dispatchEvent(new Event("focus"));
    await act(async () => vi.advanceTimersByTimeAsync(8_999));
    expect(discover).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(discover).toHaveBeenCalledTimes(2);
    discover.mockRejectedValueOnce("timeout");
    await act(async () => vi.advanceTimersByTimeAsync(20_000));
    expect(result.current.status).toBe("failed");
    expect(result.current.reply).toEqual(reply);
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(result.current.status).toBe("ready");
    expect(discover).toHaveBeenCalledTimes(4);
    expect(
      discover.mock.calls.every(([input]) => !input.refreshHostVersions),
    ).toBe(true);
    window.dispatchEvent(new Event("focus"));
    rerender("settings");
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(discover).toHaveBeenCalledTimes(4);
    rerender(page);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    unmount();
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(discover).toHaveBeenCalledTimes(5);
  },
);

test("focus respects ten seconds, manual refresh wins over a late routine reply, preview never discovers", async () => {
  vi.useFakeTimers();
  let complete!: (reply: AgentDiscoveryReply) => void;
  const routine = new Promise<AgentDiscoveryReply>(
    (resolve) => (complete = resolve),
  );
  const discover = vi
    .spyOn(opsApi, "agentDiscover")
    .mockReturnValueOnce(routine)
    .mockResolvedValue(reply);
  const { result, rerender } = renderHook(
    ({ page, preview }) => useAgentDiscovery(page, preview),
    { initialProps: { page: "home", preview: false } },
  );
  expect(result.current.status).toBe("checking");
  await act(async () => {
    result.current.refresh();
    result.current.refresh();
  });
  await act(async () => complete({ hosts: [], otherConfigurations: [] }));
  expect(result.current.reply).toEqual(reply);
  await act(async () => {
    vi.advanceTimersByTime(9999);
    window.dispatchEvent(new Event("focus"));
  });
  expect(discover).toHaveBeenCalledTimes(2);
  await act(async () => {
    vi.advanceTimersByTime(1);
    window.dispatchEvent(new Event("focus"));
    window.dispatchEvent(new Event("focus"));
  });
  expect(discover).toHaveBeenCalledTimes(3);
  rerender({ page: "settings", preview: false });
  vi.advanceTimersByTime(10000);
  window.dispatchEvent(new Event("focus"));
  rerender({ page: "connections", preview: true });
  window.dispatchEvent(new Event("focus"));
  expect(discover).toHaveBeenCalledTimes(3);
});

test("configuration, plugin enablement and a stopped service are independent", () => {
  function view(changes: Partial<AgentHostStatus>, stoppedEndpoint?: string) {
    return (
      <DiscoveredAgents
        language="en"
        state={null}
        stoppedEndpoint={stoppedEndpoint}
        discovery={{
          status: "ready",
          refresh: vi.fn(),
          reply: { hosts: [{ ...host, ...changes }], otherConfigurations: [] },
        }}
      />
    );
  }
  const { rerender } = render(
    view({ pluginEnabled: null, diagnosticCode: "mcp_only" }),
  );
  expect(screen.getByText(/MCP only · Usage unconfirmed/)).toBeTruthy();
  rerender(
    view({
      integrationStatus: "needs_repair",
      diagnosticCode: "insecure_endpoint",
      configuredEndpoint: null,
    }),
  );
  expect(
    screen.getByText(/Use HTTPS or review the connection settings/),
  ).toBeTruthy();
  expect(screen.queryByText(/Cannot read configuration/)).toBeNull();
  rerender(view({ hostId: "minimax", pluginEnabled: null }));
  expect(screen.getByText(/Configured · Usage unconfirmed/)).toBeTruthy();
  expect(screen.queryByText(/Enabled ·/)).toBeNull();
  rerender(view({ hostId: "minimax", pluginEnabled: false }));
  expect(screen.getByText(/Plugin disabled, MCP configured/)).toBeTruthy();
  rerender(view({}, host.configuredEndpoint!));
  expect(screen.getByText(/Local service stopped/)).toBeTruthy();
  rerender(
    view(
      { integrationStatus: "disabled", pluginEnabled: false },
      host.configuredEndpoint!,
    ),
  );
  expect(screen.getByText(/Disabled/)).toBeTruthy();
  rerender(
    view({
      integrationStatus: "not_installed",
      installState: "not_installed",
      configuredEndpoint: null,
      pluginEnabled: null,
    }),
  );
  expect(screen.getByText(/Default configuration not detected/)).toBeTruthy();
  rerender(
    view({
      integrationStatus: "unsupported_on_platform",
      installState: "unsupported_on_platform",
      configuredEndpoint: null,
      pluginEnabled: null,
    }),
  );
  expect(screen.getByText(/Automatic management unavailable/)).toBeTruthy();
});

test("refreshing the same Agent preserves the pending health check and its result", async () => {
  const card: AgentHostStatus = {
    ...host,
    instanceRef: "a".repeat(64),
    supportedActions: ["verify"],
  };
  function view(status: "checking" | "ready") {
    return (
      <DiscoveredAgents
        language="en"
        state={null}
        discovery={{
          status,
          refresh: vi.fn(),
          reply: { hosts: [{ ...card }], otherConfigurations: [] },
        }}
      />
    );
  }
  let finish!: () => void;
  const pending = new Promise<void>((resolve) => {
    finish = resolve;
  });
  vi.spyOn(opsApi, "agentVerify").mockImplementation(async (input) => {
    await pending;
    return {
      hostId: input.hostId,
      instanceRef: input.instanceRef,
      hostVersion: null,
      pluginVersion: null,
      checks: [{ code: "tools_discovered", ok: true, count: 4 }],
      diagnosticCode: null,
    };
  });
  const cancel = vi
    .spyOn(opsApi, "cancelAgentVerify")
    .mockResolvedValue(undefined);
  const { rerender } = render(view("ready"));
  fireEvent.click(screen.getByRole("button", { name: /Codex · Health check/ }));
  expect(
    await screen.findByText(/Checking the default configuration/),
  ).toBeTruthy();
  rerender(view("checking"));
  expect(screen.getByRole("dialog")).toBeTruthy();
  rerender(view("ready"));
  await act(async () => finish());
  expect(await screen.findByText(/MCP tools discovered \(4\)/)).toBeTruthy();
  rerender(view("checking"));
  const retry = () =>
    screen.getByRole<HTMLButtonElement>("button", { name: "Check again" });
  expect(retry().disabled).toBe(true);
  rerender(view("ready"));
  expect(retry().disabled).toBe(false);
  expect(screen.getByText(/MCP tools discovered \(4\)/)).toBeTruthy();
  expect(cancel).not.toHaveBeenCalled();
});
