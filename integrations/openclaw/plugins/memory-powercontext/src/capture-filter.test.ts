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

import { describe, expect, it, vi } from "vitest";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { filterOpenClawCaptureText } from "./capture-filter.js";
import { resolvePowerContextConfig } from "./config.js";
import { captureTranscript } from "./content.js";
import type { PowerContextClient } from "./http.js";
import { createLifecycleState, registerPowerContextLifecycle } from "./lifecycle.js";

describe("OpenClaw capture filter", () => {
  it("skips standalone operational messages", () => {
    expect(filterOpenClawCaptureText("HEARTBEAT_OK")).toBeUndefined();
    expect(filterOpenClawCaptureText("  HEARTBEAT_OK  ")).toBeUndefined();
    expect(filterOpenClawCaptureText("NO_REPLY")).toBeUndefined();
    expect(filterOpenClawCaptureText("Current time: Thursday, Jan 1, 2027 11:00 UTC")).toBeUndefined();
    expect(filterOpenClawCaptureText("Session status: active, queue=0")).toBeUndefined();
    expect(filterOpenClawCaptureText("Tool result: completed")).toBeUndefined();
    expect(filterOpenClawCaptureText("Tool call: read_file path=/tmp/a")).toBeUndefined();
    expect(filterOpenClawCaptureText("Read HEARTBEAT.md if it exists (workspace context).")).toBeUndefined();
    expect(filterOpenClawCaptureText("[cron:daily-digest] Run morning summary")).toBeUndefined();
    expect(filterOpenClawCaptureText("System: [2027-01-01] Gateway restarted")).toBeUndefined();
    expect(filterOpenClawCaptureText("[openclaw] runtime diagnostic: reconnect complete")).toBeUndefined();
  });

  it("extracts meaningful content from mixed operational and user lines", () => {
    const input = [
      "HEARTBEAT_OK",
      "Current time: Thursday, Jan 1, 2027 11:00 UTC",
      "The user likes coffee.",
      "Tool result: completed",
    ].join("\n");

    expect(filterOpenClawCaptureText(input)).toBe("The user likes coffee.");
    expect(captureTranscript([{ role: "user", content: input }], 4000)).toBe("User: The user likes coffee.");
  });

  it("removes untrusted metadata blocks and injected memory context", () => {
    const input = [
      "Conversation info (untrusted metadata):",
      "```json",
      '{"message_id": "msg-1", "sender": "alice"}',
      "```",
      "<powercontext_memory>",
      "Old recalled memory entry",
      "</powercontext_memory>",
      "Sender (untrusted metadata):",
      "```json",
      '{"name": "Alice"}',
      "```",
      "Please ship the v2 parser on Friday.",
    ].join("\n");

    expect(filterOpenClawCaptureText(input)).toBe("Please ship the v2 parser on Friday.");
  });

  it("preserves quoted markers, fenced code examples, and genuine questions unchanged", () => {
    const quoted = [
      '> HEARTBEAT_OK',
      'What does "HEARTBEAT_OK" mean in OpenClaw?',
      "Why did the worker reply with `NO_REPLY`?",
      "Current time: why is this displayed in UTC?",
      "```text",
      "HEARTBEAT_OK",
      "NO_REPLY",
      "<powercontext_memory>example</powercontext_memory>",
      "```",
    ].join("\n");

    expect(filterOpenClawCaptureText(quoted)).toBe(quoted);
  });

  it("does not fall back to an earlier user message when the latest user turn is filtered out", () => {
    const messages = [
      { role: "user", content: "Earlier meaningful message" },
      { role: "assistant", content: "Noted." },
      { role: "user", content: "HEARTBEAT_OK" },
    ];

    expect(captureTranscript(messages, 4000)).toBeUndefined();
  });

  it("returns undefined when only metadata and injected memory remain", () => {
    const input = [
      "Conversation info (untrusted metadata):",
      "```json",
      '{"channel": "direct"}',
      "```",
      "<powercontext_memory>\nPrevious context\n</powercontext_memory>",
    ].join("\n");

    expect(filterOpenClawCaptureText(input)).toBeUndefined();
  });

  it("skips operational messages in agent_end while preserving raw-text secret checks and genuine questions", async () => {
    const hooks = new Map<string, (event: unknown, context: unknown) => Promise<unknown>>();
    const capturedBodies: Array<Record<string, unknown>> = [];
    const state = createLifecycleState();
    const api = {
      logger: { warn: vi.fn(), info: vi.fn(), debug: vi.fn() },
      on: (name: string, fn: (event: unknown, context: unknown) => Promise<unknown>) => hooks.set(name, fn),
    } as unknown as OpenClawPluginApi;
    const client = {
      get: vi.fn(async () => ({ memory_extraction: true })),
      post: vi.fn(async (path: string, body: Record<string, unknown>) => {
        if (path === "/v1/scope-bindings/resolve") return { scope_id: "scp_demo" };
        if (path === "/v1/sources/content") {
          capturedBodies.push(body);
          return { position: capturedBodies.length };
        }
        throw new Error(`unexpected POST ${path}`);
      }),
    } as unknown as PowerContextClient;

    registerPowerContextLifecycle(api, {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
      state,
    });

    const agentEnd = hooks.get("agent_end")!;
    // 1. Standalone heartbeat is skipped with no /v1/sources/content request or pending position.
    await agentEnd({ success: true, runId: "r1", messages: [{ role: "user", content: "HEARTBEAT_OK" }] }, { agentId: "main" });
    expect(capturedBodies).toHaveLength(0);
    expect(state.pendingPositions.size).toBe(0);

    // 2. A secret inside a stripped metadata block still suppresses capture via raw-text privacy check.
    const withSecret = [
      "Conversation info (untrusted metadata):",
      "```json",
      '{"note": "api_key=sk-1234567890abcdef1234567890"}',
      "```",
      "Remember to rotate the config.",
    ].join("\n");
    await agentEnd({ success: true, runId: "r2", messages: [{ role: "user", content: withSecret }] }, { agentId: "main" });
    expect(capturedBodies).toHaveLength(0);

    // 3. A genuine question mentioning HEARTBEAT_OK is captured unchanged.
    await agentEnd(
      { success: true, runId: "r3", messages: [{ role: "user", content: 'What does "HEARTBEAT_OK" mean?' }] },
      { agentId: "main" },
    );
    expect(capturedBodies).toHaveLength(1);
    expect(capturedBodies[0].content).toBe('User: What does "HEARTBEAT_OK" mean?');
    expect(state.pendingPositions.get("scp_demo")).toBe(1);
  });
});
