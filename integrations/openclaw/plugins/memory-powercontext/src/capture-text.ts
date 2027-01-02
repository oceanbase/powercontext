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

/** Only discard delimited host blocks. Unknown formats and incomplete examples stay visible. */
const CONTEXT_BLOCKS = new Map([
  ["<powercontext_memory>", "</powercontext_memory>"],
  ["<active_memory_plugin>", "</active_memory_plugin>"],
  ["<relevant-memories>", "</relevant-memories>"],
  ["<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>", "<<<END_OPENCLAW_INTERNAL_CONTEXT>>>"],
]);

const LEGACY_METADATA = /^(?:Conversation info|Sender|Forwarded message context|Location|Structured object) \(untrusted metadata\):$/u;
const MARKED_METADATA = /^(?:Conversation info|Sender|Forwarded message context|Location|Structured object|Thread starter|Reply target of current user message|Reply chain of current user message \(nearest first\)): ⟦openclaw:ctx⟧$/u;
const LEADING_TIME = /^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?(?: [A-Za-z_+/\d:-]+)?\] */u;
const CURRENT_TIME = /^Current time: \d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z| ?[+-]\d{2}:?\d{2}| UTC)?(?: \([A-Za-z_+/\d:-]+\))?$/u;
const REFERENCE_UTC = /^Reference UTC: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/u;

function metadataEnd(lines: string[], index: number): number | undefined {
  if (lines[index + 1]?.trimEnd() !== "```json") return undefined;
  let end = index + 2;
  while (end < lines.length && lines[end].trimEnd() !== "```") end++;
  if (end === lines.length) return undefined;
  try {
    const value: unknown = JSON.parse(lines.slice(index + 2, end).join("\n"));
    return value && typeof value === "object" ? end : undefined;
  } catch {
    return undefined;
  }
}

/** Preserve Markdown examples and the original line endings of retained text. */
export function filterCaptureText(text: string): string {
  const lines = text.split("\n");
  // Cron deliveries add both the job envelope and a clock footer. A pasted job label alone is ambiguous.
  if (/^\[cron:[^\]\n]+\] /u.test(text) && REFERENCE_UTC.test(lines.at(-1) ?? "") &&
      lines.at(-2)?.startsWith("Current time: ")) return "";
  const kept: string[] = [];
  let fence: string | undefined;
  for (let index = 0; index < lines.length; index++) {
    const original = lines[index];
    if (fence) {
      const close = original.trim();
      if (close.startsWith(fence) && /^(`+|~+)$/u.test(close)) fence = undefined;
      kept.push(original);
      continue;
    }
    const raw = index === 0 ? original.replace(LEADING_TIME, "") : original;
    const line = raw.trimEnd();
    fence = /^ {0,3}(`{3,}|~{3,})/u.exec(line)?.[1];
    if (fence) {
      kept.push(raw);
      continue;
    }
    if (LEGACY_METADATA.test(line) || MARKED_METADATA.test(line)) {
      const end = metadataEnd(lines, index);
      if (end !== undefined) {
        index = end;
        continue;
      }
    }
    const pluginHeader = line === "Context:" && lines[index + 1]?.trimEnd() === "<active_memory_plugin>";
    if (/^<(powercontext_memory|active_memory_plugin|relevant-memories)>.*<\/\1>$/u.test(line)) continue;
    const closing = CONTEXT_BLOCKS.get(pluginHeader ? "<active_memory_plugin>" : line);
    if (closing) {
      let end = index + 1;
      while (end < lines.length && lines[end].trimEnd() !== closing) end++;
      if (end === lines.length) return [...kept, ...lines.slice(index)].join("\n").trim();
      index = end;
      continue;
    }
    if (/^Current time: .+ \([^)]+\)$/u.test(line) && REFERENCE_UTC.test(lines[index + 1]?.trimEnd() ?? "")) {
      index++;
      continue;
    }
    if (
      /^ {0,3}(?:HEARTBEAT_OK|NO_REPLY)$/u.test(line) ||
      line === "[OpenClaw heartbeat poll]" ||
      line === "Tool result: completed" ||
      CURRENT_TIME.test(line)
    ) continue;
    kept.push(raw);
  }
  return kept.join("\n").trim();
}
