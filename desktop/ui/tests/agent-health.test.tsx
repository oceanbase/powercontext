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
} from "@testing-library/react";
import { AgentHealthDialog } from "../src/app/AgentHealthDialog";
import type { AgentVerifyReply } from "../src/generated/ipc";
import { opsApi } from "../src/shared/ops";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const host = {
  hostId: "codex" as const,
  instanceRef: "a".repeat(64),
  endpointDigest: "c".repeat(64),
  configuredEndpoint: "http://localhost:8000/team-a",
  supportedActions: ["verify" as const],
};
const reply: AgentVerifyReply = {
  hostId: host.hostId,
  instanceRef: host.instanceRef,
  hostVersion: null,
  pluginVersion: "1.1.0",
  checks: [{ code: "tools_discovered", ok: true, count: 63 }],
  diagnosticCode: null,
};

test("only a user request checks the selected default and never reports a memory match", async () => {
  const verify = vi.spyOn(opsApi, "agentVerify").mockResolvedValue(reply);
  const { rerender } = render(
    <AgentHealthDialog language="en" host={{ ...host, instanceRef: null }} />,
  );
  expect(screen.queryByRole("button")).toBeNull();
  rerender(
    <AgentHealthDialog
      language="en"
      host={{ ...host, supportedActions: [] }}
    />,
  );
  expect(screen.queryByRole("button")).toBeNull();
  rerender(<AgentHealthDialog language="en" host={host} />);
  fireEvent.focus(window);
  expect(verify).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: /Codex · Health check/ }));
  expect(await screen.findByText(/MCP tools discovered \(63\)/)).toBeTruthy();
  expect(screen.getByText(/cannot confirm a memory match/)).toBeTruthy();
  expect(screen.getByText(/new Codex session/)).toBeTruthy();
  expect(verify.mock.calls).toEqual([
    [
      {
        hostId: "codex",
        instanceRef: host.instanceRef,
        endpointDigest: host.endpointDigest,
        probeNativeMcp: true,
        probeServer: true,
      },
    ],
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("a service switch requires a refresh and binds the next check to the new discovery", async () => {
  const verify = vi
    .spyOn(opsApi, "agentVerify")
    .mockRejectedValueOnce("invalid_input")
    .mockResolvedValueOnce(reply);
  const { rerender } = render(<AgentHealthDialog language="en" host={host} />);
  fireEvent.click(screen.getByRole("button", { name: /Health check/ }));
  expect(await screen.findByText(/refresh the Agent list/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Check again" })).toBeNull();
  expect(screen.queryByText(/Checks passed/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  const fresh = {
    ...host,
    configuredEndpoint: "http://localhost:8000/team-b",
    endpointDigest: "d".repeat(64),
  };
  rerender(<AgentHealthDialog language="en" host={fresh} />);
  expect(verify).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: /Health check/ }));
  expect(await screen.findByText(/Checks passed/)).toBeTruthy();
  expect(verify.mock.calls.map(([input]) => input.endpointDigest)).toEqual([
    host.endpointDigest,
    fresh.endpointDigest,
  ]);
});

test.each([
  { instanceRef: "b".repeat(64) },
  { endpointDigest: "d".repeat(64) },
])(
  "closing or replacing the target (%o) cancels a pending request and ignores its late result",
  async (change) => {
    let finish!: (reply: AgentVerifyReply) => void;
    vi.spyOn(opsApi, "agentVerify")
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce({
        ...reply,
        diagnosticCode: "server_unavailable",
        checks: [{ code: "server_unavailable", ok: false, count: null }],
      })
      .mockReturnValue(new Promise(() => {}));
    const cancel = vi
      .spyOn(opsApi, "cancelAgentVerify")
      .mockResolvedValue(undefined);
    const { rerender } = render(
      <AgentHealthDialog language="en" host={host} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Health check/ }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel check" }));
    expect(cancel).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: /Health check/ }));
    expect(
      await screen.findByText(/Make sure the service is running/),
    ).toBeTruthy();
    await act(async () => finish(reply));
    expect(screen.queryByText(/Checks passed/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    rerender(<AgentHealthDialog language="en" host={{ ...host, ...change }} />);
    expect(cancel).toHaveBeenCalledTimes(2);
    expect(cancel.mock.calls[1][0].endpointDigest).toBe(host.endpointDigest);
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

test("MiniMax snapshot, timeouts and errors are localized without raw exception text", async () => {
  vi.spyOn(opsApi, "agentVerify")
    .mockRejectedValueOnce("timeout")
    .mockRejectedValueOnce(new Error("private path"))
    .mockResolvedValue({
      ...reply,
      hostId: "minimax",
      checks: [{ code: "snapshot_verified", ok: true, count: null }],
    });
  render(
    <AgentHealthDialog language="zh" host={{ ...host, hostId: "minimax" }} />,
  );
  fireEvent.click(screen.getByRole("button", { name: /健康检查/ }));
  expect(await screen.findByText(/检查超时/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
  expect(await screen.findByText(/请刷新 Agent 列表/)).toBeTruthy();
  expect(screen.queryByText(/private path/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
  expect(await screen.findByText(/快照和服务检查通过/)).toBeTruthy();
  expect(screen.getByText(/不能证明已命中记忆/)).toBeTruthy();
});

test.each([
  [
    "mcp_unauthorized",
    "MCP authentication failed (401)",
    "Configure a valid credential",
  ],
  ["mcp_forbidden", "MCP access denied (403)", "has permission to use MCP"],
  [
    "mcp_unverified",
    "Couldn’t verify MCP access",
    "MCP initialization was inconclusive",
  ],
] as const)(
  "a healthy MiniMax snapshot and live service cannot hide %s",
  async (code, label, guidance) => {
    vi.spyOn(opsApi, "agentVerify").mockResolvedValue({
      ...reply,
      hostId: "minimax",
      checks: [
        { code: "credential_configured", ok: true, count: null },
        { code: "snapshot_verified", ok: true, count: null },
        { code: "server_live", ok: true, count: null },
        { code, ok: false, count: null },
      ],
      diagnosticCode: code,
    });
    render(
      <AgentHealthDialog language="en" host={{ ...host, hostId: "minimax" }} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Health check/ }));
    expect(await screen.findByText(label)).toBeTruthy();
    expect(screen.getByText(/Credential configured locally/)).toBeTruthy();
    expect(screen.getByText(guidance, { exact: false })).toBeTruthy();
    expect(screen.queryByText(/checks passed/i)).toBeNull();
  },
);

test("an unavailable service leaves access unchecked until an authenticated retry", async () => {
  vi.spyOn(opsApi, "agentVerify")
    .mockResolvedValueOnce({
      ...reply,
      checks: [{ code: "server_unavailable", ok: false, count: null }],
      diagnosticCode: "server_unavailable",
    })
    .mockResolvedValueOnce({
      ...reply,
      checks: [{ code: "mcp_authorized", ok: true, count: null }],
    });
  render(<AgentHealthDialog language="zh" host={host} />);
  fireEvent.click(screen.getByRole("button", { name: /健康检查/ }));
  expect(await screen.findByText(/未检查 MCP 访问权限/)).toBeTruthy();
  expect(screen.queryByText(/已接受/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "重新检查" }));
  expect(await screen.findByText(/已接受使用当前凭据的请求/)).toBeTruthy();
});
