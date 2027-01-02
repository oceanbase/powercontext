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

import { readFileSync } from "node:fs";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { describe, expect, it } from "vitest";
import { resolvePowerContextConfig } from "./config.js";
import type { PowerContextClient } from "./http.js";
import { registerPowerContextLifecycle } from "./lifecycle.js";
import { isEligiblePrivateSession } from "./privacy.js";
import { containsSecret, scrubSecrets } from "./prompt-privacy.js";

type PrivacyCase = { id: string; prompt: string; sensitive: boolean; authorization?: string };
type Hook = (event: unknown, context: unknown) => unknown;

const { cases } = JSON.parse(readFileSync(
  new URL("../../../../../tests/fixtures/automatic_prompt_privacy.json", import.meta.url),
  "utf8",
)) as { cases: PrivacyCase[] };

function expectNoSyntheticSecret(value: string): void {
  expect(value).not.toContain("synthetic-value-2084");
  expect(value).not.toContain("synthetic_value_2084");
  expect(value).not.toContain("SyntheticValue2084");
}

describe("shared automatic prompt privacy policy", () => {
  it.each(cases)("$id", ({ prompt, sensitive, authorization }) => {
    expect(containsSecret(prompt, authorization)).toBe(sensitive);
    const query = scrubSecrets(prompt, authorization);
    if (sensitive) expectNoSyntheticSecret(query);
    else expect(query).toBe(prompt);
  });
});

const TOKEN_ENV = "POWERCONTEXT_PRIVACY_TEST_TOKEN";
const CONTEXT = { agentId: "main", sessionId: "session-privacy", sessionKey: "agent:main:direct:user-1" };

function createHarness(options: { captureMaxChars?: number; autoCapture?: boolean } = {}) {
  const config = resolvePowerContextConfig(undefined, {
    endpoint: "https://powercontext.test",
    tokenEnv: TOKEN_ENV,
    ...options,
  });
  const requests: Array<{ path: string; body: Record<string, unknown> }> = [];
  const client = {
    async get() {
      return { memory_extraction: true };
    },
    async post(path: string, body: Record<string, unknown>) {
      requests.push({ path, body });
      if (path === "/v1/scope-bindings/resolve") return { scope_id: "scp_privacy" };
      if (path === "/v1/sources/content") return { status: "accepted", position: 1 };
      return { schema: "powercontext.prepared-context.v1", status: "empty", content: null, content_bytes: 0 };
    },
  } as unknown as PowerContextClient;
  const hooks = new Map<string, Hook>();
  registerPowerContextLifecycle({
    on: (name: string, handler: Hook) => hooks.set(name, handler),
    logger: { warn() {}, debug() {} },
  } as unknown as OpenClawPluginApi, {
    client,
    getConfig: () => config,
    isPrivateSession: (_agent, key) => isEligiblePrivateSession(key),
    createClosingSignal: () => new AbortController().signal,
  });
  return {
    requests,
    hook: (name: string) => hooks.get(name)!,
    prepare: () => requests.find(({ path }) => path === "/v1/context/prepare"),
    captures: () => requests.filter(({ path }) => path === "/v1/sources/content"),
  };
}

async function withServerToken(token: string | undefined, run: () => Promise<void>): Promise<void> {
  const previous = process.env[TOKEN_ENV];
  if (token === undefined) delete process.env[TOKEN_ENV];
  else process.env[TOKEN_ENV] = token;
  try {
    await run();
  } finally {
    if (previous === undefined) delete process.env[TOKEN_ENV];
    else process.env[TOKEN_ENV] = previous;
  }
}

describe("automatic recall and capture", () => {
  it.each(cases)("$id", async ({ prompt, sensitive, authorization }) => {
    const harness = createHarness();
    const messages = [{ role: "user", content: prompt }];
    await withServerToken(authorization?.replace(/^Bearer\s+/u, ""), async () => {
      await harness.hook("before_prompt_build")({ messages, prompt }, CONTEXT);
      await harness.hook("agent_end")({ success: true, runId: "run-privacy", messages }, CONTEXT);
    });

    expect(harness.prepare()).toBeDefined();
    if (sensitive) {
      expect(harness.captures()).toEqual([]);
      expectNoSyntheticSecret(JSON.stringify(harness.requests));
    } else {
      expect(harness.prepare()!.body.query).toBe(prompt.trim());
      expect(harness.captures()).toHaveLength(1);
      expect(harness.captures()[0]!.body.content).toBe(`User: ${prompt.trim()}`);
    }
  });

  it("recognizes the Server token the client sends after trimming the environment value", async () => {
    const harness = createHarness();
    const messages = [{ role: "user", content: "Use synthetic-value-2084 in the request." }];
    await withServerToken(" synthetic-value-2084\n", async () => {
      await harness.hook("before_prompt_build")({ messages }, CONTEXT);
      await harness.hook("agent_end")({ success: true, runId: "run-token", messages }, CONTEXT);
    });

    expect(harness.prepare()!.body.query).toBe("Use [REDACTED] in the request.");
    expect(harness.captures()).toEqual([]);
  });

  it("skips a pre-compaction capture whose credential lies beyond the capture truncation", async () => {
    const harness = createHarness({ captureMaxChars: 128 });
    const messages = [{ role: "user", content: `${"context ".repeat(40)}api_key=synthetic-value-2084` }];
    await withServerToken(undefined, async () => {
      await harness.hook("before_compaction")({ messages, messageCount: 1, compactingCount: 1 }, CONTEXT);
    });

    expect(harness.captures()).toEqual([]);
    expectNoSyntheticSecret(JSON.stringify(harness.requests));
  });
});

describe.each(["agent_end", "before_compaction"])("%s automatic Source filtering", (hook) => {
  const coffee = "I only drink unsweetened coffee.";
  const clock = "Current time: Friday, January 1, 2027 (Asia/Shanghai)\nReference UTC: 2027-01-01 00:00 UTC";
  const mixed = [
    "HEARTBEAT_OK",
    "Conversation info (untrusted metadata):",
    "```json",
    '{"chat_id":"fixture"}',
    "```",
    clock,
    "<powercontext_memory>",
    "old preference",
    "</powercontext_memory>",
    coffee,
    "NO_REPLY",
  ].join("\n");

  it.each([
    "HEARTBEAT_OK",
    " NO_REPLY ",
    "[OpenClaw heartbeat poll]",
    "[cron:job daily] send report\n" + clock,
    "<relevant-memories>earlier text</relevant-memories>",
    "Context:\n<active_memory_plugin>\nearlier text\n</active_memory_plugin>",
    "<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>\nstatus\n<<<END_OPENCLAW_INTERNAL_CONTEXT>>>",
    [{ type: "toolResult", text: "do not copy" }],
    [{ type: "text", text: "HEARTBEAT_OK" }],
    [],
    " ",
  ].map((content) => ({ content })))("does not replay an earlier question for $content", async ({ content }) => {
    const h = createHarness();
    const question = { role: "user", content: "Which roast?" };
    await h.hook(hook)({ success: true, messages: [question] }, CONTEXT);
    const messages = [question, { role: "user", content }, { role: "assistant", content: "reply" }];
    await h.hook(hook)({ success: true, messages }, CONTEXT);
    expect(h.captures().map(({ body }) => body.content)).toEqual(["User: Which roast?"]);
  });

  it("cleans strings and text blocks before the size limit while leaving recall untouched", async () => {
    for (const content of [mixed, [
      { type: "toolCall", text: "tool" },
      ...mixed.split("\n").map((text) => ({ type: "text", text })),
    ]]) {
      const h = createHarness({ captureMaxChars: 128 });
      const messages = [{ role: "user", content }];
      await h.hook("before_prompt_build")({ messages, prompt: "" }, CONTEXT);
      await h.hook(hook)({ messages, success: true }, CONTEXT);
      expect(h.prepare()?.body.query).toBe(mixed);
      expect(h.captures().map(({ body }) => body.content)).toEqual([`User: ${coffee}`]);
    }
  });

  it("recognizes the marked channel envelope and leading timestamp", async () => {
    const h = createHarness();
    const content = '[Fri 2027-01-01 08:00 UTC] Conversation info: ⟦openclaw:ctx⟧\r\n```json\r\n{"id":2}\r\n```\r\n' + coffee;
    await h.hook(hook)({ success: true, messages: [{ role: "user", content }] }, CONTEXT);
    expect(h.captures().map(({ body }) => body.content)).toEqual([`User: ${coffee}`]);
  });

  it.each([
    "Why does it return HEARTBEAT_OK?",
    'The log reads "NO_REPLY".\r\n> HEARTBEAT_OK',
    "````md\n```\nHEARTBEAT_OK\n```\n````",
    "~~~txt\nNO_REPLY\n~~~",
    "Current time: can we change the timezone?",
    "Sender (untrusted metadata):\n```json\ninvalid\n```",
    "<powercontext_memory>\nWhat closes this block?",
    "Use `<relevant-memories>` for this example.",
  ])("retains literal or uncertain text %s", async (content) => {
    const h = createHarness();
    await h.hook(hook)({ success: true, messages: [{ role: "user", content }] }, CONTEXT);
    expect(h.captures().map(({ body }) => body.content)).toEqual([`User: ${content}`]);
  });

  it("checks the entire input and capture gates before removing metadata", async () => {
    const content = mixed.replace("fixture", "synthetic-value-2084");
    const h = createHarness();
    await withServerToken("synthetic-value-2084", async () => {
      await h.hook(hook)({ success: true, messages: [{ role: "user", content }] }, CONTEXT);
    });
    const event = { success: true, messages: [{ role: "user", content: mixed }] };
    await h.hook(hook)(event, { ...CONTEXT, sessionKey: "agent:main:discord:group:room" });
    expect(h.captures()).toEqual([]);
    const disabled = createHarness({ autoCapture: false });
    await disabled.hook(hook)(event, CONTEXT);
    expect(disabled.captures()).toEqual([]);
  });
});
