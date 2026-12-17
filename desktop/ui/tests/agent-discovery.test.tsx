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
