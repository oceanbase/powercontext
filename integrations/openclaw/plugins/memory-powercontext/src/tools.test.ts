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


import type { OpenClawPluginToolContext } from "openclaw/plugin-sdk/plugin-entry";
import { describe, expect, it } from "vitest";
import { resolvePowerContextConfig } from "./config.js";
import { PowerContextRequestError, type PowerContextClient } from "./http.js";
import {
  createMemoryGetTool,
  createMemoryRetireTool,
  createMemoryReviseTool,
  createMemorySearchTool,
  createMemoryStoreTool,
  POWERCONTEXT_MEMORY_GET_TOOL,
  POWERCONTEXT_MEMORY_RETIRE_TOOL,
  POWERCONTEXT_MEMORY_REVISE_TOOL,
  POWERCONTEXT_MEMORY_SEARCH_TOOL,
  POWERCONTEXT_MEMORY_STORE_TOOL,
} from "./tools.js";
import { encodeCitation } from "./types.js";

describe("PowerContext tools", () => {
  it("uses PowerContext-prefixed names for search and read tools", () => {
    const client = {} as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    };

    expect([
      createMemorySearchTool(context, deps)?.name,
      createMemoryGetTool(context, deps)?.name,
    ]).toEqual([POWERCONTEXT_MEMORY_SEARCH_TOOL, POWERCONTEXT_MEMORY_GET_TOOL]);
  });

  it("uses PowerContext-prefixed names for mutation tools", () => {
    const client = {} as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    };

    expect([
      createMemoryStoreTool(context, deps)?.name,
      createMemoryReviseTool(context, deps)?.name,
      createMemoryRetireTool(context, deps)?.name,
    ]).toEqual([
      POWERCONTEXT_MEMORY_STORE_TOOL,
      POWERCONTEXT_MEMORY_REVISE_TOOL,
      POWERCONTEXT_MEMORY_RETIRE_TOOL,
    ]);
  });

  it("shares the manager between PowerContext search and get tools", () => {
    const client = {} as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const manager = {} as never;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
      managerFor: () => manager,
    };

    expect(createMemorySearchTool(context, deps)).toBeTruthy();
    expect(createMemoryGetTool(context, deps)).toBeTruthy();
  });

  it("fails closed for the unsupported wiki corpus", async () => {
    let requests = 0;
    const client = {
      async post() {
        requests += 1;
        throw new Error("unexpected request");
      },
    } as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    };
    const tool = createMemorySearchTool(context, deps);

    const result = await tool!.execute("call-1", { query: "hello", corpus: "wiki" });

    expect(result.details).toMatchObject({
      disabled: true,
      unavailable: true,
      error: "PowerContext does not provide the wiki corpus",
    });
    expect(requests).toBe(0);
  });

  it("returns a structured error when memory_get parameters are invalid", async () => {
    const client = {} as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    };
    const tool = createMemoryGetTool(context, deps);

    const result = await tool!.execute("call-1", {});

    expect(result.details).toMatchObject({ path: "", unavailable: true });
  });

  it.each([
    ["ASCII", "a".repeat(24_005)],
    ["Chinese", "中".repeat(12_001)],
    ["emoji across the excerpt boundary", "a" + "🙂".repeat(6_001)],
  ])("resumes a long %s line without dropping content", async (_name, line) => {
    const reference = { family: "atomic-memory" as const, artifact_id: "artifact-1", revision: 1 };
    const path = encodeCitation(reference);
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const client = {
      async post() {
        return { scope_id: "scp_default" };
      },
      async get() {
        return { ...reference, scope_id: "scp_default", content: { text: line + "\nline 2" } };
      },
    } as unknown as PowerContextClient;
    const tool = createMemoryGetTool(context, {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    })!;
    const read = async (from: number, offset?: number) => {
      const result = await tool.execute("read", { path, from, lines: 1, offset });
      return result.details as { text: string; from: number; nextFrom?: number; nextOffset?: number; truncated?: boolean };
    };

    let page = await read(1);
    let text = "";
    expect(page.truncated).toBe(true);
    expect(page.nextOffset).toBeGreaterThan(0);
    for (let i = 0; i < 3; i++) {
      expect(page.text.length).toBeLessThanOrEqual(12_000);
      expect(page.text).not.toMatch(/[\uD800-\uDFFF]/u);
      text += page.text;
      if (page.nextOffset === undefined) break;
      expect(page.nextOffset).toBe(text.length);
      expect(page.nextFrom).toBeUndefined();
      page = await read(page.from, page.nextOffset);
    }
    expect(text).toBe(line);
    expect(page.nextOffset).toBeUndefined();
    expect(page.nextFrom).toBe(2);
    const last = await read(page.nextFrom!);
    expect(text + "\n" + last.text).toBe(line + "\nline 2");
    expect(last.truncated).toBeUndefined();
  });

  it("preserves direct 404, 409, and 422 domain results", async () => {
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
    } as OpenClawPluginToolContext;
    const citation = encodeCitation({ family: "atomic-memory", artifact_id: "artifact-1", revision: 1 });
    const config = () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" });
    const domainClient = (status: number) => ({
      async post() {
        throw new PowerContextRequestError("/v1/scope-bindings/resolve", "domain error", status);
      },
    }) as unknown as PowerContextClient;

    const notFound = await createMemoryGetTool(context, {
      client: domainClient(404),
      getConfig: config,
      isPrivateSession: () => true,
    })!.execute("call-1", { path: citation });
    expect(notFound.details).toMatchObject({ path: citation, text: "", status: "not_found", code: "not_found" });
    expect(notFound.details).not.toHaveProperty("unavailable");

    const atomicCitation = encodeCitation({
      artifact: { family: "atomic-memory", artifact_id: "artifact-1", revision: 1 }, state_version: 0,
    });
    const conflict = await createMemoryReviseTool(context, {
      client: domainClient(409),
      getConfig: config,
      isPrivateSession: () => true,
    })!.execute("call-2", { citation: atomicCitation, text: "new text", kind: "fact" });
    expect(conflict.details).toMatchObject({ status: "conflict", code: "conflict" });

    const invalidRequest = await createMemoryStoreTool(context, {
      client: domainClient(422),
      getConfig: config,
      isPrivateSession: () => true,
    })!.execute("call-3", { text: "fact", kind: "fact" });
    expect(invalidRequest.details).toMatchObject({ status: "invalid_request", code: "invalid_request" });
  });

  it("uses the Server-resolved Scope for a memory mutation", async () => {
    const requests: Array<{ path: string; body: Record<string, unknown> }> = [];
    const client = {
      async post<T>(path: string, body: Record<string, unknown>): Promise<T> {
        requests.push({ path, body });
        if (path === "/v1/scope-bindings/resolve") {
          return { scope_id: "scp_resolved" } as T;
        }
        return {
          changed: true,
          records: [{
            artifact: { family: "atomic-memory", artifact_id: "artifact-1", revision: 1 },
            state: "active", state_version: 0, merged_into_id: null, kind: "fact", text: "durable fact",
          }],
        } as T;
      },
    } as unknown as PowerContextClient;
    const context = {
      agentId: "main",
      sessionKey: "agent:main:telegram:direct:user-1",
      activeProjectKeys: ["/workspace/project"],
    } as OpenClawPluginToolContext;
    const deps = {
      client,
      getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
      isPrivateSession: () => true,
    };

    const result = await createMemoryStoreTool(context, deps)!.execute("call-1", { text: "durable fact" });

    expect(result.details).toMatchObject({
      status: "stored", changed: true,
      records: [{ artifact: { family: "atomic-memory", artifact_id: "artifact-1", revision: 1 }, state_version: 0 }],
    });
    expect(requests.map((request) => request.path)).toEqual([
      "/v1/scope-bindings/resolve",
      "/v1/memory/remember",
    ]);
    expect(requests[1].body).toMatchObject({ scope_id: "scp_resolved", text: "durable fact" });
  });
});


it("preserves legacy Memory rejection and replaces retry advice with recovery", async () => {
  const client = { async post() {
    throw new PowerContextRequestError("/v1/memory/remember", "private-response-marker", 422,
      "legacy_memory_operation_unsupported");
  } } as unknown as PowerContextClient;
  const tool = createMemoryStoreTool({ agentId: "main", sessionKey: "session" } as OpenClawPluginToolContext, {
    client, getConfig: () => resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" }),
    isPrivateSession: () => true,
  });
  const result = await tool!.execute("call-legacy", { text: "fact", kind: "fact" });
  expect(result.details).toMatchObject({ code: "legacy_memory_operation_unsupported",
    action: expect.stringContaining("powercontext setup openclaw") });
  expect(JSON.stringify(result)).not.toContain("private-response-marker");
});
