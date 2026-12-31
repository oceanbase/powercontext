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


import { createHash, type Hash } from "node:crypto";
import { asOptionalRecord } from "openclaw/plugin-sdk/string-coerce-runtime";
import { containsSecret } from "./prompt-privacy.js";

// An empty user turn must still stop capture from reaching a previous turn.
function userText(message: unknown): string | undefined {
  const record = asOptionalRecord(message);
  if (record?.role !== "user") return undefined;
  if (typeof record.content === "string") return record.content;
  if (!Array.isArray(record.content)) return "";
  return record.content
    .flatMap((block) => {
      const value = asOptionalRecord(block);
      return value?.type === "text" && typeof value.text === "string" ? [value.text] : [];
    })
    .join("\n");
}

export function latestUserText(messages: unknown[], fallback?: string): string | undefined {
  for (let index = messages.length - 1; index >= 0; index--) {
    const text = userText(messages[index])?.trim();
    if (text) return text;
  }
  return fallback?.trim() || undefined;
}

const TIMESTAMP = /^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d)?(?: [\w+:/-]+)?\][ \t]*/u;
const LEGACY_METADATA = /^(?:Conversation info|Sender|Thread starter|Replied message) \(untrusted metadata\):$/u;

function wrapperEnd(line: string, lines: string[], index: number): string | undefined {
  const next = lines[index + 1]?.trimEnd();
  // Require the marked header and the JSON fence together. "Sender:" alone can be user prose.
  if ((line.endsWith(" ⟦openclaw:ctx⟧") || LEGACY_METADATA.test(line)) && next === "```json") return "```";
  // With contextAssembly the plugin injects the Server's standard text without a memory tag.
  if (
    line === "# PowerContext historical context" &&
    lines[index + 2]?.trimEnd() === "PowerContext prepared untrusted historical context." &&
    lines[index + 5]?.trimEnd() === "BEGIN_POWERCONTEXT_PREPARED_TEXT_V1"
  ) {
    return "END_POWERCONTEXT_PREPARED_TEXT_V1";
  }
  if (line === "<powercontext_memory>") return "</powercontext_memory>";
  if (line === "<relevant-memories>") return "</relevant-memories>";
  if (line === "<active_memory_plugin>" || (line === "Context:" && next === "<active_memory_plugin>")) {
    return "</active_memory_plugin>";
  }
  return undefined;
}

function captureText(text: string): string {
  const lines = text.split("\n");
  const kept: string[] = [];
  let fence: string | undefined;
  for (let index = 0; index < lines.length; index++) {
    const raw = lines[index];
    if (fence) {
      kept.push(raw);
      const closing = /^ {0,3}(`+|~+)\s*$/u.exec(raw)?.[1];
      if (closing?.startsWith(fence)) fence = undefined;
      continue;
    }

    // OpenClaw prefixes the message. Identically formatted dates within a pasted log are user text.
    const body = kept.length === 0 ? raw.replace(TIMESTAMP, "") : raw;
    const line = body.trimEnd();
    if (kept.length === 0 && !line) continue;
    if (/^ {0,3}(?:HEARTBEAT_OK|NO_REPLY)$/u.test(line)) continue;
    if (
      /^Current time: .+ \([^()\s]+\)$/u.test(line) &&
      /^Reference UTC: \d{4}-\d\d-\d\d \d\d:\d\d UTC$/u.test(lines[index + 1]?.trimEnd() ?? "")
    ) {
      index++;
      continue;
    }
    const end = wrapperEnd(line, lines, index);
    if (end) {
      let closing = index + 1;
      while (closing < lines.length && lines[closing].trimEnd() !== end) closing++;
      if (closing === lines.length) {
        // An unfinished example is ambiguous. Preserve it, and avoid rescanning its entire body.
        kept.push(lines.slice(index).join("\n"));
        break;
      }
      index = closing;
      continue;
    }
    fence = /^ {0,3}(`{3,}|~{3,})/u.exec(body)?.[1];
    kept.push(body);
  }
  return kept.join("\n").trim();
}

export function captureTranscript(messages: unknown[], maxChars: number, token?: string): string | undefined {
  for (let index = messages.length - 1; index >= 0; index--) {
    const raw = userText(messages[index]);
    if (raw === undefined) continue;
    // Filtering and truncation can both hide a credential from the privacy check.
    if (containsSecret(raw, token)) return undefined;
    const text = captureText(raw);
    return text ? `User: ${text}`.slice(0, maxChars) : undefined;
  }
  return undefined;
}

function updateCanonicalHash(digest: Hash, value: unknown, ancestors = new Set<object>()): void {
  if (value === null) {
    digest.update("null;");
    return;
  }
  if (typeof value === "string") {
    digest.update(`string:${value.length}:`).update(value).update(";");
    return;
  }
  if (typeof value !== "object") {
    const normalized = typeof value === "number" && !Number.isFinite(value) ? String(value) : value;
    digest.update(`${typeof value}:`).update(JSON.stringify(normalized) ?? String(normalized)).update(";");
    return;
  }
  if (ancestors.has(value)) {
    digest.update("circular;");
    return;
  }

  ancestors.add(value);
  if (Array.isArray(value)) {
    digest.update("array:[");
    for (const item of value) {
      updateCanonicalHash(digest, item, ancestors);
    }
    digest.update("];");
  } else {
    digest.update("object:{");
    const record = value as Record<string, unknown>;
    for (const key of Object.keys(record).sort()) {
      digest.update(`key:${key.length}:`).update(key).update(";");
      updateCanonicalHash(digest, record[key], ancestors);
    }
    digest.update("};");
  }
  ancestors.delete(value);
}

export function lifecycleEventIdentity(
  messages: unknown[],
  marker: { runId?: string; messageCount?: number; compactingCount?: number } = {},
): string {
  if (marker.runId) {
    return createHash("sha256").update("run\0").update(marker.runId).digest("hex");
  }
  const digest = createHash("sha256")
    .update("compaction\0")
    .update(String(marker.messageCount ?? messages.length))
    .update("\0")
    .update(marker.compactingCount === undefined ? "" : String(marker.compactingCount))
    .update("\0");
  updateCanonicalHash(digest, messages);
  return digest.digest("hex");
}

export function deterministicSourceId(params: {
  agentId: string;
  opaqueSessionId?: string;
  eventIdentity: string;
  content: string;
}): string {
  const digest = createHash("sha256")
    .update(params.agentId)
    .update("\0")
    .update(params.opaqueSessionId ?? "")
    .update("\0")
    .update(params.eventIdentity)
    .update("\0")
    .update(params.content)
    .digest("hex");
  return `openclaw-turn-${digest}`;
}

export function truncateUtf8(text: string, maxBytes: number): string {
  const encoded = Buffer.from(text, "utf8");
  if (encoded.byteLength <= maxBytes) {
    return text;
  }
  return encoded.subarray(0, maxBytes).toString("utf8").replace(/\uFFFD$/u, "");
}

export function escapePowerContextBoundary(text: string): string {
  return text.replace(/<\/?powercontext_memory>/giu, (tag) =>
    tag.replaceAll("<", "&lt;").replaceAll(">", "&gt;"),
  );
}
