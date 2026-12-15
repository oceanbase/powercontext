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


import type {
  MemoryProviderStatus,
  MemoryReadResult,
  MemorySearchManager,
  MemorySearchResult,
} from "openclaw/plugin-sdk/memory-core-host-engine-storage";
import type { PowerContextConfig } from "./config.js";
import type { PowerContextClient } from "./http.js";
import { resolvePowerContextScope } from "./scope.js";
import {
  decodeCitation,
  encodeCitation,
  isAtomicMemoryInput,
  isAtomicMemoryRecord,
  atomicMemoryInput,
  normalizeMemoryScore,
  isMemoryMatchedBy,
  type ArtifactRevision,
  type SearchMemoryResponse,
} from "./types.js";

const DEFAULT_MEMORY_READ_LINES = 120;
const DEFAULT_MEMORY_READ_MAX_CHARS = 12_000;

function splitsSurrogatePair(text: string, offset: number): boolean {
  const before = text.charCodeAt(offset - 1);
  const after = text.charCodeAt(offset);
  return before >= 0xd800 && before <= 0xdbff && after >= 0xdc00 && after <= 0xdfff;
}

export class PowerContextMemoryManager implements MemorySearchManager {
  private readonly citationScopes = new Map<string, string>();

  constructor(
    private readonly agentId: string,
    private readonly getConfig: () => PowerContextConfig,
    private readonly client: PowerContextClient,
    private readonly isPrivateSession: (agentId: string, sessionKey: string | undefined) => boolean,
  ) {}

  async search(
    query: string,
    opts?: {
      maxResults?: number;
      minScore?: number;
      sessionKey?: string;
      lexicalOnly?: boolean;
      activeProjectKeys?: string[];
      sources?: Array<"memory" | "sessions">;
      signal?: AbortSignal;
    },
  ): Promise<MemorySearchResult[]> {
    if (
      !this.isPrivateSession(this.agentId, opts?.sessionKey) ||
      (opts?.sources && !opts.sources.includes("memory"))
    ) {
      return [];
    }
    const config = this.getConfig();
    const scopeId = await resolvePowerContextScope(
      this.client,
      config,
      {
        agentId: this.agentId,
        sessionKey: opts?.sessionKey,
        activeProjectKeys: opts?.activeProjectKeys,
      },
      opts?.signal,
    );
    const result = await this.client.post<SearchMemoryResponse>(
      "/v1/memory/search",
      {
        scope_id: scopeId,
        query: query.slice(0, 8192),
        limit: Math.min(50, Math.max(1, opts?.maxResults ?? 10)),
        mode: opts?.lexicalOnly ? "fts" : "auto",
      },
      opts?.signal,
    );
    if (!Array.isArray(result.hits)) {
      throw new Error("PowerContext memory search returned an invalid hits payload");
    }
    const minScore = opts?.minScore ?? 0;
    return result.hits
      .filter(
        (hit) =>
          hit &&
          isAtomicMemoryRecord(hit.memory) && hit.memory.state === "active" &&
          typeof hit.score === "number" &&
          Number.isFinite(hit.score) &&
          hit.score >= 0 &&
          Array.isArray(hit.matched_by) && hit.matched_by.length > 0 &&
          hit.matched_by.every(isMemoryMatchedBy),
      )
      .filter((hit) => normalizeMemoryScore(hit) >= minScore)
      .map((hit) => {
        const citation = encodeCitation(atomicMemoryInput(hit.memory));
        this.citationScopes.delete(citation);
        this.citationScopes.set(citation, scopeId);
        if (this.citationScopes.size > 1000) {
          const oldest = this.citationScopes.keys().next().value;
          if (oldest) {
            this.citationScopes.delete(oldest);
          }
        }
        return {
          path: citation,
          startLine: 1,
          endLine: Math.max(1, hit.memory.text.split("\n").length),
          score: normalizeMemoryScore(hit),
          snippet: hit.memory.text,
          source: "memory" as const,
          citation,
          originClass: "untrusted",
        };
      });
  }

  async readFile(params: {
    relPath: string;
    from?: number;
    lines?: number;
    offset?: number;
    scopeId?: string;
  }): Promise<MemoryReadResult & { nextOffset?: number }> {
    const citation = decodeCitation(params.relPath);
    const scopeId =
      params.scopeId ??
      this.citationScopes.get(params.relPath) ??
      (await resolvePowerContextScope(this.client, this.getConfig(), { agentId: this.agentId }));
    const ref = isAtomicMemoryInput(citation) ? citation.artifact : citation;
    const record = await this.client.get<ArtifactRevision>(
      `/v1/scopes/${encodeURIComponent(scopeId)}/artifacts/atomic-memory/${encodeURIComponent(ref.artifact_id)}/revisions/${ref.revision}`,
    );
    if (record.family !== ref.family || record.artifact_id !== ref.artifact_id || record.revision !== ref.revision ||
        typeof record.content?.text !== "string") {
      throw new Error("PowerContext returned a different or invalid Artifact revision");
    }
    const allLines = record.content.text.split("\n");
    if (allLines.at(-1) === "") {
      allLines.pop();
    }
    const from = Math.max(1, params.from ?? 1);
    const count = Math.max(1, params.lines ?? DEFAULT_MEMORY_READ_LINES);
    const firstLine = allLines[from - 1] ?? "";
    const offset = params.offset ?? 0;
    if (!Number.isSafeInteger(offset) || offset < 0 || offset > firstLine.length ||
        splitsSurrogatePair(firstLine, offset)) {
      throw new Error("offset must be a UTF-16 boundary within the requested starting line");
    }
    const endOffset = offset + DEFAULT_MEMORY_READ_MAX_CHARS;
    if (endOffset < firstLine.length) {
      const nextOffset = splitsSurrogatePair(firstLine, endOffset) ? endOffset - 1 : endOffset;
      return {
        text: firstLine.slice(offset, nextOffset),
        path: params.relPath,
        from,
        lines: 1,
        truncated: true,
        nextOffset,
      };
    }

    let text = firstLine.slice(offset);
    let nextLine = from + 1;
    while (nextLine <= allLines.length && nextLine < from + count) {
      const line = allLines[nextLine - 1];
      if (text.length + 1 + line.length > DEFAULT_MEMORY_READ_MAX_CHARS) break;
      text += "\n" + line;
      nextLine += 1;
    }
    return {
      text,
      path: params.relPath,
      from,
      lines: from <= allLines.length ? nextLine - from : 0,
      ...(nextLine <= allLines.length ? { truncated: true, nextFrom: nextLine } : {}),
    };
  }

  status(): MemoryProviderStatus {
    const config = this.getConfig();
    return {
      backend: "builtin",
      provider: "powercontext",
      dirty: false,
      sources: ["memory"],
      custom: {
        configured: Boolean(config.endpoint),
        explicitScope: Boolean(config.scopeId),
      },
    };
  }

  async probeEmbeddingAvailability() {
    try {
      await this.client.get("/health/ready");
      return { ok: true, checked: true, cached: false };
    } catch (error) {
      return {
        ok: false,
        checked: true,
        cached: false,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }

  async probeVectorAvailability() {
    return (await this.probeEmbeddingAvailability()).ok;
  }
}
