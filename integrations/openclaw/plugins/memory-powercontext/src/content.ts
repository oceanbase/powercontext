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
import { findCodeRegions } from "openclaw/plugin-sdk/text-chunking";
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
const QUOTES = new Map([['"', '"'], ["'", "'"], ["“", "”"], ["‘", "’"], ["「", "」"], ["『", "』"], ["«", "»"]]);

function quoteAfter(line: string, closing?: string): string | undefined {
  for (let i = 0; i < line.length; i++) {
    const char = line[i];
    if (char === "\\") {
      i++;
      continue;
    }
    // Apostrophes in words and inch/foot marks do not start quotations.
    if ((char === "'" || char === "’") && /\p{L}/u.test(line[i - 1] ?? "") && /\p{L}/u.test(line[i + 1] ?? "")) {
      continue;
    }
    if (closing) {
      if (char === closing) closing = undefined;
      continue;
    }
    if ((char === "'" || char === '"') && /\w/u.test(line[i - 1] ?? "")) continue;
    closing = QUOTES.get(char);
  }
  return closing;
}

// OpenClaw's managed inbound names are a sanitized stem (if any), a UUID and an extension.
const INBOUND_MEDIA = /^(?:[\p{L}\p{N}._-]{1,60}---)?[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\.[a-z0-9]{1,16}$/u;
const IMAGE_NOTICES = new Set([
  "[Image attachment not analyzed: no image-understanding model is configured]",
  "[Image attachment not analyzed: image understanding is disabled]",
  "[Image attachment not analyzed in this chat]",
  "[Image attachment could not be analyzed]",
  "[Image attachment not processed: attachment limit reached]",
]);

function mediaEnvelope(lines: string[]): { caption: string[]; files?: string } | undefined {
  if (!lines[0].startsWith("[media attached: ")) return;
  const batch = /^\[media attached: ([1-9]\d*) files\]$/u.exec(lines[0].trimEnd());
  const count = batch ? Number(batch[1]) : 1;
  if (batch && (count < 2 || count >= lines.length)) return;
  const start = batch ? count + 1 : 1;
  const files: { name: string; mime: string }[] = [];
  // Only a complete, ordered set of managed references can precede the caption.
  for (let i = 1; i <= count; i++) {
    const prefix = batch ? `[media attached ${i}/${count}: ` : "[media attached: ";
    const line = lines[batch ? i : 0].trimEnd();
    if (!line.startsWith(prefix)) return;
    const media = /^media:\/\/inbound\/(\S+) \(([\w.+-]+\/[\w.+-]+)\)\]$/u.exec(line.slice(prefix.length));
    if (!media || !INBOUND_MEDIA.test(media[1])) return;
    const [, name, mime] = media;
    if (!mime.startsWith("image/")) files.push({ name, mime });
  }

  // A pasted header alone may be user text. Require a matching suffix for each attachment.
  let end = lines.length;
  while (end > start && !lines[end - 1].trimEnd()) end--;
  for (let images = count - files.length; images > 0; images--) {
    if (end <= start || !IMAGE_NOTICES.has(lines[end - 1].trimEnd())) return;
    end--;
    if (end > start) {
      if (lines[end - 1].trimEnd()) return;
      end--;
    }
  }
  if (!files.length) return { caption: lines.slice(start, end) };

  // The Gateway repeats each file reference after the caption. Keep the extracted files verbatim.
  const tag = `<file name="${files[0].name}" mime="${files[0].mime}">`;
  const firstFile = lines.findIndex((line) => line.trimEnd() === tag);
  const refs = firstFile - files.length - 1;
  if (refs < start || lines[firstFile - 1].trimEnd() || lines[end - 1].trimEnd() !== "</file>") return;
  if (files.some(({ name }, i) => lines[refs + i].trimEnd() !== `[media attached: media://inbound/${name}]`)) return;
  return { caption: lines.slice(start, refs), files: lines.slice(firstFile, end).join("\n") };
}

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

// Use OpenClaw's CommonMark boundaries for both inline spans and fenced blocks. A single
// backtick per code fragment keeps the line nonempty without exposing quotes or host markers.
// Only the matching pass sees this copy. Capture always keeps the original user text.
function maskCode(lines: string[], index: number, body: string): string[] {
  const remaining = lines.slice(index);
  remaining[0] = body;
  const markdown = remaining.join("\n");
  let masked = "";
  let cursor = 0;
  for (const { start, end } of findCodeRegions(markdown)) {
    masked += markdown.slice(cursor, start) + markdown.slice(start, end).replace(/[^\n]+/gu, "`");
    cursor = end;
  }
  return lines.slice(0, index).concat((masked + markdown.slice(cursor)).split("\n"));
}

function captureText(text: string): string {
  // A real heartbeat replaces the entire transcript prompt with this placeholder.
  if (text.trim() === "[OpenClaw heartbeat poll]") return "";
  const rawLines = text.split("\n");
  const media = mediaEnvelope(rawLines);
  const lines = media?.caption ?? rawLines;
  const kept: string[] = [];
  let masked: string[] | undefined;
  let quote: string | undefined;
  for (let index = 0; index < lines.length; index++) {
    const raw = lines[index];
    // OpenClaw prefixes the message. Identically formatted dates within a pasted log are user text.
    const body = kept.length === 0 ? raw.replace(TIMESTAMP, "") : raw;
    // A timestamp can precede the opening fence. Parse only after removing the prefix.
    if (!masked && (body.includes("`") || body.includes("~~~"))) masked = maskCode(lines, index, body);
    const prose = masked?.[index] ?? body;
    if (quote) {
      kept.push(body);
      quote = quoteAfter(prose, quote);
      continue;
    }
    const line = prose.trimEnd();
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
      // An unclosed example in injected text can span its closing tag. Resume with fresh
      // Markdown boundaries after that tag. A JSON metadata fence is itself a code boundary.
      if (masked && end !== "```" && masked[closing] !== lines[closing]) masked = undefined;
      index = closing;
      continue;
    }
    quote = quoteAfter(prose);
    kept.push(body);
  }
  if (media?.files) kept.push("", media.files);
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
