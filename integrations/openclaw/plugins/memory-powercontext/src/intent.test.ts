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

import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { afterEach, describe, expect, it, vi } from "vitest";
import { resolvePowerContextConfig } from "./config.js";
import { PowerContextRequestError, type PowerContextClient } from "./http.js";
import { createMarkerTool, MARK_TURN } from "./intent.js";
import { createLifecycleState, registerPowerContextLifecycle } from "./lifecycle.js";
import { isEligiblePrivateSession } from "./privacy.js";

const decision = "Calendar-month splits are now the default for every model review.";
const status = "Is the training run finished?";
const context = { agentId: "main", sessionKey: "agent:main:direct", sessionId: "session", runId: "run-1" };
const homes: string[] = [];
const token = "synthetic-intent-test";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  for (const home of homes.splice(0)) rmSync(home, { recursive: true, force: true });
});

type Hook = (event: unknown, ctx: unknown) => unknown;
type Context = typeof context;
function harness(settings: Record<string, unknown> = {}) {
  vi.useFakeTimers();
  vi.stubEnv("INTENT_TEST_TOKEN", token);
  const home = mkdtempSync(join(tmpdir(), "pc-intent-"));
  homes.push(home);
  const config = resolvePowerContextConfig(undefined, {
    endpoint: "https://intent.test", tokenEnv: "INTENT_TEST_TOKEN",
    autoRecall: false, capture: { mode: "intent", ...settings },
  });
  const sources = new Map<string, Record<string, unknown>>();
  const calls: Record<string, unknown>[] = [];
  const wire = { scope: "scope-A", offline: false, lost: false, denied: false, resolutions: 0, onWrite: () => {} };
  const client = {
    async post(path: string, body: Record<string, unknown>) {
      if (wire.offline) throw new PowerContextRequestError(path, "offline", 503);
      if (wire.denied) throw new PowerContextRequestError(path, "denied", 403);
      if (path === "/v1/scope-bindings/resolve") {
        wire.resolutions++;
        return { scope_id: wire.scope };
      }
      if (path === "/v1/sources/content") {
        calls.push(body);
        sources.set(String(body.source_id), body);
        wire.onWrite();
        if (wire.lost) {
          wire.lost = false;
          throw new PowerContextRequestError(path, "lost acknowledgement");
        }
        return { position: 1 };
      }
      throw new Error("unexpected endpoint");
    },
  } as unknown as PowerContextClient;
  const hooks = new Map<string, Hook>();
  function restart() {
    const api = {
      runtime: { state: { resolveStateDir: () => home } },
      on: (name: string, handler: Hook) => hooks.set(name, handler),
      logger: { warn: () => {} },
    } as unknown as OpenClawPluginApi;
    registerPowerContextLifecycle(api, {
      state: createLifecycleState(), client, getConfig: () => config,
      isPrivateSession: (_, key) => isEligiblePrivateSession(key),
    });
  }
  restart();
  const hook = (name: string, event: unknown, ctx: Partial<Context> = context) => hooks.get(name)!(event, ctx);
  const begin = (prompt = decision, ctx: Partial<Context> = context) =>
    hook("before_prompt_build", { messages: [{ role: "user", content: "earlier prompt" }], prompt }, ctx);
  const tool = (ctx: Context, name: string, result: unknown, params: unknown = {}, call = "select") =>
    hooks.get("after_tool_call")!({ toolName: name, toolCallId: call, params, result, runId: ctx.runId },
      { ...ctx, toolName: name, toolCallId: call });
  const mark = async (ctx = context) => {
    const args = { kind: "decision" };
    const result = await createMarkerTool().execute("select", args);
    tool(ctx, MARK_TURN, result, args);
  };
  const end = (ctx = context, success = true, reply = "final conclusion") => hook("agent_end", {
    runId: ctx.runId, success, messages: [
      { role: "user", content: "unrelated history" },
      { role: "assistant", content: "earlier answer" },
      { role: "user", content: decision },
      { role: "toolResult", toolName: MARK_TURN, toolCallId: "select" },
      { role: "assistant", content: [{ type: "thinking", thinking: "private thoughts" }, { type: "text", text: reply }] },
    ],
  }, ctx);
  const database = join(home, "memory-powercontext-intent-v1", "capture.sqlite");
  const disk = () => readFileSync(database).toString();
  return { begin, mark, tool, end, hook, wire, calls, sources, config, restart, disk, database };
}

describe("intent capture at the OpenClaw lifecycle boundary", () => {
  it("requires a successful local marker, isolates overlapping runs and bypasses compaction", async () => {
    const h = harness();
    const next = { ...context, runId: "run-2" };
    const parallel = { ...context, sessionId: "session-2", sessionKey: "agent:main:another" };
    expect(await h.begin()).toMatchObject({ appendSystemContext: expect.stringContaining("confirmed decision") });
    await h.begin(status, parallel);
    await h.begin(status, next);
    const count = h.wire.resolutions;
    await h.mark();
    await h.mark();
    expect(h.wire.resolutions).toBe(count);
    await h.hook("before_compaction", { messages: [{ role: "user", content: status }] }, { sessionKey: context.sessionKey });
    await h.end(next);
    await h.end(parallel);
    await vi.advanceTimersByTimeAsync(1);
    expect(h.calls).toEqual([]);
    await h.end();
    expect(h.calls).toEqual([]);
    await vi.advanceTimersByTimeAsync(10);
    await h.end();
    await h.mark();
    await h.end();
    await vi.advanceTimersByTimeAsync(10);
    expect(h.calls).toHaveLength(1);
    expect(h.calls[0]).toMatchObject({
      content: "User: " + decision, scope_id: "scope-A",
      metadata: { origin: "openclaw", kind: "decision", run_id: "run-1", privacy_class: "private" },
    });
    expect(JSON.stringify(h.calls)).not.toContain(context.sessionKey);
    expect(h.disk()).not.toContain(status);
  });

  it.each(["userMessages", "agentReplies", "toolResults", "none"])("retains only enabled text, disabled %s", async (off) => {
    const h = harness({ userMessages: off !== "userMessages", agentReplies: off !== "agentReplies", toolResults: off !== "toolResults" });
    await h.begin();
    h.tool(context, "exec", { content: [{ type: "text", text: "test output" }] }, { command: "ignored" }, "exec-1");
    h.tool(context, "read", { content: "secret-prefix" + "x".repeat(5000) + " password=fake" }, {}, "read-1");
    await h.mark();
    await h.end();
    const queued = h.disk();
    expect(queued).not.toContain(token);
    await vi.advanceTimersByTimeAsync(10);
    const content = String(h.calls[0].content);
    for (const [field, value] of Object.entries({ userMessages: decision, agentReplies: "final conclusion", toolResults: "test output" })) {
      expect(content.includes(value)).toBe(off !== field);
      expect(queued.includes(value)).toBe(off !== field);
    }
    expect(content).not.toMatch(/private thoughts|earlier|unrelated|ignored|secret-prefix|selection/);
    expect(h.disk()).not.toContain(decision);
  });

  it("rejects forged arguments, missing identity, non-private sessions, disabled capture and expired selections", async () => {
    const h = harness();
    await expect(createMarkerTool().execute("id", { kind: "decision", runId: "run-1" })).rejects.toThrow();
    expect(await h.begin(decision, { ...context, runId: undefined })).toBeUndefined();
    expect(await h.begin(decision, { ...context, sessionKey: "agent:main:group:shared" })).toBeUndefined();
    expect(await h.begin("password=synthetic")).toBeUndefined();
    h.config.autoCapture = false;
    expect(await h.begin()).toBeUndefined();
    h.config.autoCapture = true;
    await h.begin();
    await h.mark();
    await vi.advanceTimersByTimeAsync(31 * 60_000);
    await h.end();
    await vi.advanceTimersByTimeAsync(1);
    expect(h.sources.size).toBe(0);
  });

  it.each(["account", "scope", "failure", "session", "result", "replay"])("fails closed on %s mismatch", async (mode) => {
    const h = harness();
    await h.begin();
    if (mode === "result") h.tool(context, MARK_TURN, { content: "spoof" }, { kind: "decision" });
    else await h.mark();
    if (mode === "account") vi.stubEnv("INTENT_TEST_TOKEN", "other-account");
    if (mode === "scope") h.wire.scope = "scope-B";
    if (mode === "session") await h.hook("session_end", { sessionId: context.sessionId });
    if (mode === "replay") await h.end(context, false);
    await h.end(context, mode !== "failure");
    await vi.advanceTimersByTimeAsync(5000);
    expect(h.calls).toEqual([]);
  });

  it("does not fall back to automatic capture on a mid-turn configuration reload", async () => {
    const h = harness();
    await h.begin(status);
    delete h.config.capture;
    await h.end();
    await h.hook("before_compaction", { messages: [{ role: "user", content: status }] }, { sessionKey: context.sessionKey });
    await vi.advanceTimersByTimeAsync(5);
    expect(h.calls).toEqual([]);
  });

  it.each(["online", "lost receipt", "rebound", "stopped"])(
    "resumes pending work after SQLite contention without another agent_end (%s)", async (recovery) => {
      const h = harness();
      await h.begin();
      await h.mark();
      await h.end();
      expect(h.disk()).toContain(decision);

      const sqlite = process.getBuiltinModule("node:sqlite") as typeof import("node:sqlite");
      const writer = new sqlite.DatabaseSync(h.database);
      try {
        writer.exec("BEGIN IMMEDIATE");
        await vi.advanceTimersByTimeAsync(10);
        expect(h.calls).toEqual([]);
      } finally {
        writer.close();
      }

      h.wire.lost = recovery === "lost receipt";
      if (recovery === "rebound") h.wire.scope = "scope-B";
      if (recovery === "stopped") await h.hook("gateway_stop", {});
      await vi.advanceTimersByTimeAsync(5 * 60_000);
      if (recovery === "rebound" || recovery === "stopped") {
        expect(h.calls).toEqual([]);
        expect(h.disk().includes(decision)).toBe(recovery === "stopped");
        return;
      }
      expect(h.calls).toHaveLength(recovery === "lost receipt" ? 2 : 1);
      expect(h.calls[0]).toEqual(h.calls.at(-1));
      expect(h.calls[0]).toMatchObject({ content: "User: " + decision, scope_id: "scope-A" });
      expect(h.sources.size).toBe(1);
      expect(h.disk()).not.toContain(decision);
    },
  );

  it("reuses the same Source when a writer blocks local acknowledgement", async () => {
    const h = harness();
    await h.begin();
    await h.mark();
    await h.end();
    const sqlite = process.getBuiltinModule("node:sqlite") as typeof import("node:sqlite");
    const writer = new sqlite.DatabaseSync(h.database);
    try {
      h.wire.onWrite = () => writer.exec("BEGIN IMMEDIATE");
      await vi.advanceTimersByTimeAsync(10);
      expect(h.calls).toHaveLength(1);
      expect(h.disk()).toContain(decision);
    } finally {
      h.wire.onWrite = () => {};
      writer.close();
    }
    await vi.advanceTimersByTimeAsync(5 * 60_000);
    expect(h.calls).toHaveLength(2);
    expect(h.calls[0]).toEqual(h.calls[1]);
    expect(h.sources.size).toBe(1);
    expect(h.disk()).not.toContain(decision);
  });

  it("recovers a selected delivery after restart and lost acknowledgement, never trusts a cold offline Scope", async () => {
    const h = harness();
    await h.begin(status, { ...context, runId: "warm" });
    h.wire.offline = true;
    expect(await h.begin(decision, { ...context, sessionId: "cold" })).toBeUndefined();
    expect(await h.begin()).toBeDefined();
    await h.mark();
    await h.end();
    await vi.advanceTimersByTimeAsync(5);
    expect(h.sources.size).toBe(0);
    expect(h.disk()).toContain(decision);
    await h.hook("gateway_stop", {});
    h.restart();
    h.wire.offline = false;
    h.wire.lost = true;
    await h.hook("gateway_start", {});
    await vi.advanceTimersByTimeAsync(4000);
    expect(h.calls).toHaveLength(2);
    expect(h.calls[0]).toEqual(h.calls[1]);
    expect(h.sources.size).toBe(1);
    expect(h.disk()).not.toContain(decision);
  });
});
