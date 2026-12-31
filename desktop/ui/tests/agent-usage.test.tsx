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

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { DiscoveredAgents } from "../src/app/DiscoveredAgents";
import { previewDesktopState } from "../src/app/preview-data";
import type {
  AgentUsageRecord,
  VerifiedUsageSource,
} from "../src/app/useAgentUsage";
import type { AgentHostStatus } from "../src/generated/ipc";

afterEach(cleanup);

const owner = {
  serviceId: "service",
  principal: { id: "one", type: "user" as const },
};
const binding = {
  ...owner,
  hostId: "codex",
  installationId: "installation",
  bindingGeneration: 2,
  instanceRef: "a".repeat(64),
};
const record: AgentUsageRecord = {
  ...owner,
  hostId: "codex",
  installationId: "installation",
  bindingGeneration: 2,
  label: "Codex",
  latest: { operation: "saved", occurredAt: 2000 },
};
const source: VerifiedUsageSource = {
  ...owner,
  generation: 1,
  profileId: previewDesktopState(null, "en").active!.connectionId,
  endpoint: previewDesktopState(null, "en").profiles[0].endpoint,
  bindings: [binding],
  readPage: async () => ({ records: [record], next: null }),
};

function view(
  capability?: VerifiedUsageSource,
  account = "one",
  status: AgentHostStatus["integrationStatus"] = "configured",
) {
  const state = previewDesktopState(null, "en");
  const active = state.active!;
  active.report.connectionIdentity = {
    value: {
      server_id: "service",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { id: account, type: "user" },
    },
    error: null,
  };
  const host: AgentHostStatus = {
    hostId: "codex",
    instanceRef: binding.instanceRef,
    installState: "installed",
    integrationStatus: status,
    pluginEnabled: status !== "disabled",
    endpointDigest: "c".repeat(64),
    configuredEndpoint: state.profiles[0].endpoint,
    allowInsecureHttp: false,
    credentialStatus: "configured",
    bindingScopeKind: "workspace_dynamic",
    capturePrompts: true,
    hostVersion: null,
    pluginVersion: "1.1.0",
    bundledPluginVersion: null,
    updateAvailable: false,
    hostGuidanceCode: null,
    diagnosticCode: null,
    supportedActions: [],
    serviceRelation: "active_service",
    matchedProfileIds: [active.connectionId],
    endpointMatchKind: "exact",
  };
  return (
    <DiscoveredAgents
      language="en"
      state={state}
      usageSource={capability}
      discovery={{
        reply: { hosts: [host], otherConfigurations: [] },
        status: "ready",
        refresh: vi.fn(),
      }}
    />
  );
}

test("loads 50 then one on demand, keeping unmatched connections read-only", async () => {
  const readPage = vi
    .fn<VerifiedUsageSource["readPage"]>()
    .mockResolvedValueOnce({
      records: Array.from({ length: 50 }, (_, i) => ({
        ...record,
        installationId: "remote" + i,
        label: "Other " + i,
      })),
      next: "next",
    })
    .mockResolvedValueOnce({ records: [record], next: null });
  const capability = { ...source, readPage };
  const { rerender } = render(view(capability));
  const codex = within(screen.getByRole("article", { name: "Codex" }));
  expect(await screen.findByText(/Other 0 ·/)).toBeTruthy();
  expect(within(screen.getByRole("list")).queryByRole("button")).toBeNull();
  expect(codex.getByText(/Usage unconfirmed/)).toBeTruthy();
  expect(readPage).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "More usage records" }));
  expect(await codex.findByText(/Saved a memory/)).toBeTruthy();
  expect(readPage.mock.calls).toEqual([[null], ["next"]]);
  rerender(view(capability, "one", "disabled"));
  expect(codex.getByText(/Disabled/)).toBeTruthy();
  expect(codex.queryByText(/Saved a memory/)).toBeNull();
});

test("invalid cursors and duplicate generations clear evidence and restart only once", async () => {
  const readPage = vi
    .fn<VerifiedUsageSource["readPage"]>()
    .mockResolvedValueOnce({ records: [record], next: "expired" })
    .mockResolvedValueOnce("invalid_cursor")
    .mockResolvedValueOnce({ records: [record], next: "again" })
    .mockResolvedValueOnce({
      records: [{ ...record, bindingGeneration: 3 }],
      next: null,
    })
    .mockResolvedValueOnce({ records: [record, record], next: null });
  render(view({ ...source, readPage }));
  fireEvent.click(
    await screen.findByRole("button", { name: "More usage records" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "More usage records" }),
  );
  expect(await screen.findByText(/Could not refresh usage/)).toBeTruthy();
  expect(screen.queryByText(/Saved a memory/)).toBeNull();
  expect(readPage.mock.calls).toEqual([
    [null],
    ["expired"],
    [null],
    ["again"],
    [null],
  ]);
});

test("transient failure marks timed history stale, denial clears it and oversized pages are rejected", async () => {
  const readPage = vi
    .fn<VerifiedUsageSource["readPage"]>()
    .mockResolvedValueOnce({ records: [record], next: null })
    .mockResolvedValueOnce("unavailable")
    .mockResolvedValueOnce("denied")
    .mockResolvedValueOnce({
      records: Array.from({ length: 51 }, (_, i) => ({
        ...record,
        installationId: "remote" + i,
      })),
      next: null,
    });
  render(view({ ...source, readPage }));
  expect(await screen.findByText(/Saved a memory ·/)).toBeTruthy();
  const refresh = screen.getByRole("button", { name: "Refresh" });
  fireEvent.click(refresh);
  expect(await screen.findByText(/may be stale/)).toBeTruthy();
  expect(screen.getByText(/Saved a memory ·/)).toBeTruthy();
  await act(async () => fireEvent.click(refresh));
  expect(screen.queryByText(/Saved a memory/)).toBeNull();
  await act(async () => fireEvent.click(refresh));
  expect(screen.queryByRole("list")).toBeNull();
});

test("a changed account drops current results and discards a late page", async () => {
  let resolve!: (
    page: Awaited<ReturnType<VerifiedUsageSource["readPage"]>>,
  ) => void;
  const late = new Promise<
    Awaited<ReturnType<VerifiedUsageSource["readPage"]>>
  >((done) => (resolve = done));
  const readPage = vi
    .fn<VerifiedUsageSource["readPage"]>()
    .mockResolvedValueOnce({ records: [record], next: "next" })
    .mockReturnValueOnce(late);
  const capability = { ...source, readPage };
  const { rerender } = render(view(capability));
  fireEvent.click(
    await screen.findByRole("button", { name: "More usage records" }),
  );
  rerender(view(capability, "two"));
  expect(screen.queryByText(/Saved a memory/)).toBeNull();
  await act(async () =>
    resolve({
      records: [
        { ...record, latest: { operation: "found", occurredAt: 6000 } },
      ],
      next: null,
    }),
  );
  expect(screen.queryByText(/Found a memory/)).toBeNull();
  expect(screen.getByText(/Usage unconfirmed/)).toBeTruthy();
  rerender(view({ ...capability, generation: 2 }));
  rerender(view({ ...capability, serviceId: "other" }));
  rerender(view());
  expect(readPage).toHaveBeenCalledTimes(2);
});

test.each([
  { ...binding, hostId: "minimax" },
  { ...binding, bindingGeneration: 3 },
  { ...binding, installationId: "different" },
  { ...binding, instanceRef: "b".repeat(64) },
])("does not attribute an unrelated binding", async (changed) => {
  render(view({ ...source, bindings: [changed] }));
  expect(
    await screen.findByText(/Other connections on this service/),
  ).toBeTruthy();
  expect(screen.getByText(/Usage unconfirmed/)).toBeTruthy();
});
