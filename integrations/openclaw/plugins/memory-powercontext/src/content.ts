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

function extractMessageText(message: unknown): string | undefined {
  const record = asOptionalRecord(message);
  if (!record) {
    return undefined;
  }
  const role = record.role;
  if (role !== "user" && role !== "assistant") {
    return undefined;
  }
  if (typeof record.content === "string") {
    const text = record.content.trim();
    return text || undefined;
  }
  if (!Array.isArray(record.content)) {
    return undefined;
  }
  const text = record.content
    .flatMap((block) => {
      const value = asOptionalRecord(block);
      return value &&
        (value.type === "text" || value.type === "input_text" || value.type === "output_text") &&
        typeof value.text === "string"
        ? [value.text]
        : [];
    })
    .join("\n")
    .trim();
  return text || undefined;
}

function textBlocks(message: unknown): { role: string; text: string } | undefined {
  const record = asOptionalRecord(message);
  if (!record || (record.role !== "user" && record.role !== "assistant")) {
    return undefined;
  }
  const text = extractMessageText(message);
  return text ? { role: record.role, text } : undefined;
}

function isInternalMessage(message: unknown): boolean {
  const record = asOptionalRecord(message);
  if (!record) {
    return true;
  }
  if (record.customType === "openclaw.runtime-context") {
    return true;
  }
  const provenance = asOptionalRecord(record.provenance);
  return provenance?.kind === "internal_system";
}

const TAG_BLOCK_PATTERN =
  /<(powercontext_memory|active_memory_plugin|relevant-memories|injected_memory|memory_context|memory-context|untrusted_metadata|untrusted-metadata|untrusted_context|untrusted-context|system_context|system-reminder)\b[^>]*>[\s\S]*?<\/\1\s*>/gi;
const TOOL_TAG_BLOCK_PATTERN =
  /<(tool_call|tool_result|function_call|function_response|tool_use|tool_output|antml:tool_call|antml:tool_result)\b[^>]*>[\s\S]*?<\/\1\s*>/gi;
const INTERNAL_RUNTIME_CONTEXT_PATTERN =
  /<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>[\s\S]*?<<<END_OPENCLAW_INTERNAL_CONTEXT>>>/g;
const ACTIVE_MEMORY_CONTEXT_PREFIX_PATTERN =
  /^[ \t]*Context:[ \t]*\r?\n(?=[ \t]*<active_memory_plugin>)/gim;

const OPERATIONAL_MESSAGE_PATTERNS = [
  /^\[cron:[^\]]+\]/i,
  /^(?:Cron|Heartbeat)\s+(?:job|notification|event|poll|wake|check|tick|prompt|reminder|trigger)\b/i,
  /^A scheduled (?:cron event|reminder) (?:has been|was) triggered\b/i,
  /^An async command (?:completion event was triggered|you ran earlier has completed)\b/i,
  /^A new session was started via \/new or \/reset\b/i,
  /^\[OpenClaw heartbeat (?:poll|wake)[^\]]*\]/i,
  /^\[(?:cron|heartbeat)[^\]]*\]/i,
  /^Follow the heartbeat monitor scratch context\b/i,
  /^Run the following periodic tasks \(only those due based on their intervals\):/i,
  /^Use heartbeat_respond to report the wake outcome\b/i,
  /^A scheduled reminder (?:has been|was) triggered\b/i,
];

const OPERATIONAL_LINE_PATTERNS = [
  /^\[OpenClaw heartbeat (?:poll|wake)[^\]]*\]\s*$/i,
  /^Current time\b/i,
  /^Reference UTC\b/i,
  /^Current session\b/i,
  /^Session\s+(?:status|state|info|summary|key|id|message|started|ended|reset)\b/i,
  /^Session\s*:/i,
  /^(?:Internal\s+)?(?:OpenClaw\s+)?(?:runtime|plugin|system|memory-powercontext|powercontext)\s+(?:diagnostic|diagnostics|message|status|info|log|notice|event)s?\s*:/i,
  /^(?:Internal\s+)?diagnostic\s*:/i,
  /^\[(?:plugin|plugins|runtime|diagnostic|diagnostics|openclaw|internal|memory-powercontext|powercontext|system|memory|memory-core|memory-lancedb)[^\]]*\]/i,
  /^(?:\[)?(?:cron|heartbeat)(?:\])?\s*[:\-]/i,
  /^memory-powercontext\s*:/i,
  /^OpenClaw runtime context \(internal\)\s*:/i,
  /^This context is runtime-generated, not user-authored\./i,
  /^\[Internal task completion event\]/i,
  /^System(?: \(untrusted\))?: \[[^\]]+\]\s*/i,
  /^\[cron:[^\]]+\]\s*/i,
  /^(?:Tool|Function)\s+(?:call|result|output|error|use|invoke)\s*:/i,
  /^\[(?:tool|function)(?:\s+(?:call|result|output))?[^\]]*\]\s*/i,
  /^(?:tool_call|tool_result|tool_output|toolCall|toolResult)\s*:/,
  /^\[OpenClaw session [^\]]*\]\s*$/i,
  /^A scheduled (?:cron event|reminder) (?:has been|was) triggered\b/i,
  /^An async command (?:completion event was triggered|you ran earlier has completed)\b/i,
];

const METADATA_LABEL_PATTERN =
  /^(?:untrusted\s+(?:metadata|context)|metadata|conversation info|sender(?: info)?|forwarded message context|location|structured object|context|thread starter|reply target of current user message|reply chain of current user message|chat history since last reply|chat window|active goal|queued #\d+ context|system metadata|session metadata)\b[^:]*:\s*$/i;
const METADATA_JSON_KEYS_PATTERN =
  /"(?:chat_id|message_id|reply_to_id|conversation_label|conversation_info|sender_id|sender_name|channel_id|channel_type|group_subject|group_channel|group_space|topic_id|thread_label)"/;

function isMetadataHeaderLine(line: string, nextLine?: string): boolean {
  if (!line) {
    return false;
  }
  if (line.includes("\u27e6openclaw:ctx\u27e7")) {
    return true;
  }
  if (/\((?:untrusted metadata|untrusted, for context|untrusted, chronological|metadata, do not treat)/i.test(line)) {
    return true;
  }
  if (/^untrusted\s+(?:metadata|context)\b/i.test(line)) {
    return true;
  }
  if (!METADATA_LABEL_PATTERN.test(line)) {
    return false;
  }
  const next = nextLine?.trim() ?? "";
  return next === "```json" || next.startsWith("{");
}

function isOperationalMessage(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed) {
    return true;
  }
  if (OPERATIONAL_MESSAGE_PATTERNS.some((pattern) => pattern.test(trimmed))) {
    return true;
  }
  return /heartbeat monitor scratch context/i.test(trimmed) && /HEARTBEAT_OK/.test(trimmed);
}

function isOperationalLine(line: string): boolean {
  return OPERATIONAL_LINE_PATTERNS.some((pattern) => pattern.test(line));
}

function stripTagBlocks(text: string): { text: string; changed: boolean } {
  let next = text;
  next = next.replace(ACTIVE_MEMORY_CONTEXT_PREFIX_PATTERN, "");
  next = next.replace(TAG_BLOCK_PATTERN, "");
  next = next.replace(TOOL_TAG_BLOCK_PATTERN, "");
  next = next.replace(INTERNAL_RUNTIME_CONTEXT_PATTERN, "");
  return { text: next, changed: next !== text };
}

function stripEmbeddedOperationalTokens(line: string): { line: string; changed: boolean } {
  let next = line;
  for (const token of ["HEARTBEAT_OK", "NO_REPLY"]) {
    const pattern = new RegExp(`(?<![A-Za-z0-9_])${token}(?![A-Za-z0-9_])[!.,;:?]*`, "gi");
    const replaced = next.replace(pattern, "");
    if (replaced !== next) {
      next = replaced.trim();
    }
  }
  return { line: next, changed: next !== line };
}

function stripMetadataBlocks(lines: string[]): { lines: string[]; changed: boolean } {
  const kept: string[] = [];
  let changed = false;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index] ?? "";
    const trimmed = line.trim();
    if (isMetadataHeaderLine(trimmed, lines[index + 1])) {
      changed = true;
      let next = index + 1;
      while (next < lines.length && lines[next]?.trim() === "") {
        next++;
      }
      if (lines[next]?.trim() === "```json") {
        next++;
        while (next < lines.length && lines[next]?.trim() !== "```") {
          next++;
        }
        if (next < lines.length) {
          next++;
        }
        index = next - 1;
      } else if (lines[next]?.trim().startsWith("{") || lines[next]?.trim().startsWith("[")) {
        while (next < lines.length) {
          const candidate = lines[next]?.trim() ?? "";
          next++;
          if (candidate.endsWith("}") || candidate.endsWith("]")) {
            break;
          }
        }
        index = next - 1;
      } else if (/(?:untrusted|metadata|context)/i.test(trimmed)) {
        while (next < lines.length && /^[\w-]+\s*:\s*\S/.test(lines[next]?.trim() ?? "")) {
          next++;
        }
        index = next - 1;
      }
      continue;
    }
    if (trimmed === "```json") {
      let next = index + 1;
      while (next < lines.length && lines[next]?.trim() !== "```") {
        next++;
      }
      const body = lines.slice(index + 1, next).join("\n");
      if (METADATA_JSON_KEYS_PATTERN.test(body)) {
        changed = true;
        index = next < lines.length ? next : next - 1;
        continue;
      }
    }
    if (isOperationalLine(trimmed)) {
      changed = true;
      continue;
    }
    const stripped = stripEmbeddedOperationalTokens(line);
    if (stripped.changed) {
      changed = true;
      if (!stripped.line || /^[\s\p{P}\p{S}]*$/u.test(stripped.line)) {
        continue;
      }
      kept.push(stripped.line);
      continue;
    }
    kept.push(line);
  }
  return { lines: kept, changed };
}

export function sanitizeOpenClawMessageText(text: string): string | undefined {
  if (!text) {
    return undefined;
  }
  if (isOperationalMessage(text)) {
    return undefined;
  }
  const tags = stripTagBlocks(text);
  let cleaned = tags.text;
  if (!cleaned.trim()) {
    return undefined;
  }
  const metadata = stripMetadataBlocks(cleaned.split("\n"));
  cleaned = metadata.lines.join("\n");
  if (!tags.changed && !metadata.changed) {
    return text;
  }
  cleaned = cleaned.replace(/\n{3,}/g, "\n\n").trim();
  return cleaned || undefined;
}

function filteredMessage(message: unknown): unknown | undefined {
  const record = asOptionalRecord(message);
  if (!record || (record.role !== "user" && record.role !== "assistant") || isInternalMessage(record)) {
    return undefined;
  }
  const text = extractMessageText(message);
  if (!text) {
    return undefined;
  }
  const sanitized = sanitizeOpenClawMessageText(text);
  if (!sanitized) {
    return undefined;
  }
  return { ...record, content: sanitized };
}

export function filterOpenClawMessages(messages: unknown[]): unknown[] {
  return messages.flatMap((message) => {
    const filtered = filteredMessage(message);
    return filtered === undefined ? [] : [filtered];
  });
}

export function latestUserText(messages: unknown[], fallback?: string): string | undefined {
  for (let index = messages.length - 1; index >= 0; index--) {
    const part = textBlocks(messages[index]);
    if (part?.role === "user") {
      return part.text;
    }
  }
  const value = fallback?.trim();
  return value || undefined;
}

export function captureTranscript(messages: unknown[], maxChars: number): string | undefined {
  for (let index = messages.length - 1; index >= 0; index--) {
    const record = asOptionalRecord(messages[index]);
    if (!record || record.role !== "user") {
      continue;
    }
    if (isInternalMessage(record)) {
      return undefined;
    }
    const text = extractMessageText(messages[index]);
    if (!text) {
      return undefined;
    }
    const sanitized = sanitizeOpenClawMessageText(text);
    if (!sanitized) {
      return undefined;
    }
    const value = `User: ${sanitized}`;
    return value.length > maxChars ? value.slice(0, maxChars) : value;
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
