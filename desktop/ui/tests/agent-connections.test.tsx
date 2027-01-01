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
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AgentConnections } from "../src/app/AgentConnections";
import { ServiceAgentWorkspace } from "../src/app/ServiceAgentWorkspace";
import { promptEndpoint } from "../src/app/agent-catalog";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function card(name: string) {
  return within(screen.getByRole("article", { name }));
}

function preview() {
  return (screen.getByRole("textbox") as HTMLTextAreaElement).value;
}

test.each(["en", "zh"] as const)(
  "production workspace keeps the same cards through loading, no service and a saved service (%s)",
  (language) => {
    const props = { language, onState: vi.fn(), onOpenExistingServer: vi.fn() };
    const empty = {
      generation: 1,
      profiles: [],
      reports: [],
      active: null,
      pendingCredentialCleanup: 0,
      lastWrite: null,
    };
    const { rerender } = render(
      <ServiceAgentWorkspace {...props} state={null} />,
    );
    const cards = screen.getAllByRole("article");
    expect(
      cards.map((item) => within(item).getByRole("heading").textContent),
    ).toEqual(["Codex", "MiniMax Code"]);
    for (const state of [
      empty,
      {
        ...empty,
        profiles: [
          {
            id: "team",
            name: "Team",
            revision: 1,
            endpoint: "https://service.example",
            authentication: "bearer" as const,
            credentialState: "stored" as const,
            caPem: null,
          },
        ],
      },
    ]) {
      rerender(<ServiceAgentWorkspace {...props} state={state} />);
      expect(screen.getAllByRole("article")).toHaveLength(2);
      expect(screen.getByRole("article", { name: "Codex" })).toBe(cards[0]);
      expect(screen.getByRole("article", { name: "MiniMax Code" })).toBe(
        cards[1],
      );
      expect(screen.queryByRole("switch")).toBeNull();
      expect(screen.queryByRole("link")).toBeNull();
    }
  },
);

test.each([
  ["unavailable", "Agent management unavailable"],
  ["checking", "Checking"],
  ["failed", "Detection failed"],
  ["unsupported", "Automatic management unavailable on this platform"],
  ["ready", "Default configuration unconfirmed"],
] as const)(
  "a %s result without explicit host evidence never reports a missing default",
  (status, label) => {
    render(<AgentConnections language="en" status={status} />);
    expect(
      screen.getAllByRole("status").map((node) => node.textContent),
    ).toEqual([`Codex ${label}`, `MiniMax Code ${label}`]);
    expect(screen.queryByRole("link")).toBeNull();
    expect(
      screen.getAllByRole("button", { name: /Get setup prompt/ }),
    ).toHaveLength(2);
  },
);

test("only explicit missing defaults get official links and direct host prompts", async () => {
  const user = userEvent.setup();
  const { rerender } = render(
    <AgentConnections
      language="en"
      status="ready"
      cards={{ codex: { status: "not_installed" } }}
    />,
  );
  expect(card("Codex").getByRole("link").getAttribute("href")).toBe(
    "https://github.com/openai/codex",
  );
  expect(card("MiniMax Code").queryByRole("link")).toBeNull();
  rerender(
    <AgentConnections
      language="en"
      status="ready"
      cards={{
        codex: { status: "not_installed" },
        minimax: { status: "not_installed" },
      }}
    />,
  );
  expect(card("MiniMax Code").getByRole("link").getAttribute("href")).toBe(
    "https://github.com/MiniMax-AI/minimax-code",
  );
  for (const [name, hint, slug] of [
    ["Codex", "CODEX_HOME", "codex"],
    ["MiniMax Code", "--minimax-data-dir", "minimax"],
  ]) {
    const trigger = card(name).getByRole("button", {
      name: `Get setup prompt for ${name}`,
    });
    await user.click(trigger);
    expect(preview()).toContain(hint);
    expect(preview()).toContain(`/docs/en/docs/integrations/${slug}.md`);
    expect(screen.queryByRole("checkbox")).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  }
});

test("configuration, MCP, enablement, downtime and stale evidence stay distinct", async () => {
  const user = userEvent.setup();
  const onRefresh = vi.fn();
  const action = (id: string, { disabled }: { disabled: boolean }) => (
    <button disabled={disabled}>Verify {id}</button>
  );
  const props = {
    language: "en" as const,
    status: "ready" as const,
    onRefresh,
    renderCardAction: action,
  };
  const configured = { status: "configured" as const, pluginEnabled: null };
  const { rerender } = render(
    <AgentConnections
      {...props}
      cards={{ codex: { ...configured, mcpOnly: true }, minimax: configured }}
    />,
  );
  expect(card("Codex").getByRole("status").textContent).toContain("MCP only");
  expect(card("MiniMax Code").getByRole("status").textContent).toContain(
    "Configured · Usage unconfirmed",
  );
  expect(screen.queryByText(/Enabled/)).toBeNull();
  rerender(
    <AgentConnections
      {...props}
      cards={{
        minimax: { ...configured, serviceStopped: true },
        codex: { status: "disabled" },
      }}
    />,
  );
  expect(card("MiniMax Code").getByRole("status").textContent).toContain(
    "Local service stopped",
  );
  expect(card("MiniMax Code").queryByText(/enabled/i)).toBeNull();
  expect(
    card("Codex").getByText(/re-enable PowerContext in Codex/),
  ).toBeTruthy();
  const cards = {
    codex: { ...configured, pluginEnabled: true, serviceName: "Team" },
  };
  rerender(<AgentConnections {...props} cards={cards} />);
  expect(card("Codex").getByText(/Team/)).toBeTruthy();
  const verify = card("Codex").getByRole("button", {
    name: "Verify codex",
  }) as HTMLButtonElement;
  expect(verify.disabled).toBe(false);
  for (const status of ["checking", "unavailable", "failed"] as const) {
    rerender(<AgentConnections {...props} cards={cards} status={status} />);
    expect(card("Codex").getByRole("button", { name: "Verify codex" })).toBe(
      verify,
    );
    expect(verify.disabled).toBe(true);
  }
  expect(card("Codex").getByRole("status").textContent).toContain(
    "Enabled · Usage unconfirmed",
  );
  expect(screen.getByText(/Showing previous results/)).toBeTruthy();
  await user.click(
    screen.getByRole("button", { name: "Retry Agent detection" }),
  );
  expect(onRefresh).toHaveBeenCalledOnce();
  rerender(<AgentConnections {...props} cards={cards} />);
  expect(card("Codex").getByRole("button", { name: "Verify codex" })).toBe(
    verify,
  );
  expect(verify.disabled).toBe(false);
  rerender(<AgentConnections {...props} cards={{}} />);
  expect(screen.queryByRole("button", { name: /Verify/ })).toBeNull();
});

test("promoting a third card removes its picker duplicate without granting actions", async () => {
  const user = userEvent.setup();
  const action = vi.fn(() => <button>Verify</button>);
  render(
    <AgentConnections
      language="en"
      hosts={["codex", "minimax", "openclaw"]}
      status="ready"
      cards={{ openclaw: { status: "configured" } }}
      renderCardAction={action}
    />,
  );
  expect(action).not.toHaveBeenCalled();
  await user.click(card("OpenClaw").getByRole("button"));
  expect(preview()).toContain("memory slot");
  await user.keyboard("{Escape}");
  await user.click(
    screen.getByRole("button", { name: "Connect another Agent" }),
  );
  const picker = within(screen.getByRole("dialog"));
  expect(
    picker.queryByRole("button", { name: /Codex|MiniMax Code|OpenClaw/ }),
  ).toBeNull();
  expect(picker.getByRole("button", { name: "Claude Code" })).toBeTruthy();
  expect(picker.queryByRole("textbox")).toBeNull();
});

test.each(["zh", "en"] as const)(
  "keyboard picker resets consent, guide and exact clipboard on host change (%s)",
  async (language) => {
    const zh = language === "zh";
    const user = userEvent.setup();
    const refresh = vi.fn();
    const copy = zh ? "复制提示词" : "Copy prompt";
    const back = zh ? "更换 Agent" : "Change Agent";
    const endpoint = "http://localhost:8000/team";
    render(
      <AgentConnections
        language={language}
        endpoint="http://LOCALHOST:8000/team/"
        onRefresh={refresh}
      />,
    );
    const button = (name: string) => screen.getByRole("button", { name });
    const trigger = button(zh ? "接入其他 Agent" : "Connect another Agent");
    trigger.focus();
    await user.keyboard("{Enter}{Tab}{Tab}");
    expect(document.activeElement).toBe(button("Claude Code"));
    await user.keyboard("{Enter}");
    const guide = screen.getByRole("link").getAttribute("href")!;
    expect(guide).toContain(
      `/docs/${language}/docs/integrations/claude-code.md`,
    );
    expect(preview()).toContain(guide);
    expect(preview()).toMatch(/hooks|钩子/);
    expect(preview()).not.toContain(endpoint);
    expect(screen.getByRole("checkbox").getAttribute("aria-checked")).toBe(
      "false",
    );
    await user.click(screen.getByRole("checkbox"));
    expect(screen.getByText(/loopback address|回环地址/)).toBeTruthy();
    expect(preview()).toContain(endpoint);
    await user.click(button(copy));
    expect(await navigator.clipboard.readText()).toBe(preview());
    expect(button(zh ? "已复制" : "Copied")).toBeTruthy();
    await user.click(button(back));
    expect(document.activeElement).toBe(button("Claude Code"));
    await user.click(button("OpenCode"));
    expect(preview()).toMatch(/project configuration|项目配置/);
    expect(preview()).not.toContain(guide);
    expect(preview()).not.toContain(endpoint);
    expect(screen.getByRole("checkbox").getAttribute("aria-checked")).toBe(
      "false",
    );
    await user.click(button(copy));
    expect(await navigator.clipboard.readText()).toBe(preview());
    await user.click(button(back));
    await user.click(
      button(zh ? "其他支持 MCP 的 Agent" : "Other MCP-compatible Agent"),
    );
    expect(preview()).toMatch(/supports MCP|支持 MCP/);
    expect(preview()).not.toMatch(/OpenCode|Claude Code/);
    expect(refresh).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  },
);

test("clipboard denial keeps the preview available and never signals success", async () => {
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
    new Error("private diagnostic"),
  );
  render(<AgentConnections language="en" />);
  await user.click(card("Codex").getByRole("button"));
  const before = preview();
  await user.click(screen.getByRole("button", { name: "Copy prompt" }));
  expect(screen.getByRole("alert").textContent).toMatch(/copy it manually/);
  expect(screen.queryByText(/Copied|private diagnostic/)).toBeNull();
  expect(preview()).toBe(before);
});

test("rejects credentials, paths and ambiguous endpoints before consent", () => {
  for (const raw of [
    "file:///Users/example",
    "https://user:secret@example.org",
    "https://example.org/?token=secret",
    "https://example.org/#id",
    "https://example.org/../scope",
    "https://example.org/%2e%2e/scope",
    "http://example.org",
    "https://example.org/\ntext",
  ]) {
    expect(promptEndpoint(raw)).toBeUndefined();
  }
  expect(promptEndpoint("https://EXAMPLE.org:443/prefix/")).toEqual({
    base: "https://example.org/prefix",
    loopback: false,
  });
});

test("copying from a real workspace entry point uses only the opted-in active address, without invoking native actions", async () => {
  const user = userEvent.setup();
  const invoke = vi.fn().mockRejectedValue(new Error("unavailable"));
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  const emptyFact = { value: null, error: null };
  const report = {
    connectionId: "active",
    revision: 1,
    checkedAt: 1,
    liveness: emptyFact,
    readiness: emptyFact,
    identity: emptyFact,
    capabilities: emptyFact,
    compatibilityVerified: false,
    anonymousAccess: false,
    supportedOperations: [],
  };
  const profile = {
    id: "active",
    revision: 1,
    name: "PRIVATE_NAME",
    endpoint: "https://team.example/base/",
    authentication: "bearer" as const,
    caPem: "PRIVATE_CERT",
    credentialState: "stored" as const,
  };
  const scope = {
    scope_id: "PRIVATE_ID",
    title: "PRIVATE_TITLE",
    summary: "",
    version: 1,
    context_references: [],
    external_references: [],
  };
  const onState = vi.fn();
  render(
    <ServiceAgentWorkspace
      language="en"
      state={{
        generation: 1,
        profiles: [
          { ...profile, id: "other", endpoint: "https://other.example" },
          profile,
        ],
        reports: [report],
        pendingCredentialCleanup: 0,
        lastWrite: null,
        active: { connectionId: "active", generation: 1, scope, report },
      }}
      onState={onState}
      onOpenExistingServer={vi.fn()}
    />,
  );
  await user.click(
    card("MiniMax Code").getByRole("button", { name: /Get setup prompt/ }),
  );
  expect(preview()).not.toContain("team.example");
  await user.click(screen.getByRole("checkbox"));
  expect(preview()).toContain("https://team.example/base");
  expect(preview()).not.toMatch(/PRIVATE_|other.example|unavailable/);
  invoke.mockClear();
  await user.click(screen.getByRole("button", { name: "Copy prompt" }));
  expect(await navigator.clipboard.readText()).toBe(preview());
  expect(invoke).not.toHaveBeenCalled();
  expect(onState).not.toHaveBeenCalled();
});

test("filters other Agents and recovers from an empty search", async () => {
  const user = userEvent.setup();
  render(<AgentConnections language="zh" />);
  await user.click(screen.getByRole("button", { name: "接入其他 Agent" }));
  const input = screen.getByRole("searchbox");
  await user.type(input, " CLAUDE ");
  expect(screen.getByRole("button", { name: "Claude Code" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "OpenCode" })).toBeNull();
  await user.type(input, "xyz");
  await user.click(screen.getByRole("button", { name: "清空搜索" }));
  expect(document.activeElement).toBe(input);
  expect(screen.getByRole("button", { name: "OpenCode" })).toBeTruthy();
});

test("opens a host-specific prompt directly from the manual shortcuts", async () => {
  render(<AgentConnections language="zh" endpoint="https://private.example" />);
  await userEvent
    .setup()
    .click(screen.getByRole("button", { name: "接入 Claude Code" }));
  expect(preview()).toContain("Claude Code");
  expect(preview()).not.toContain("private.example");
});
