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

// The text OpenClaw itself adds to a user message, as its 2026.8.1 and 2026.12.24 releases write it. Only these exact
// forms are removed before capture; a line that merely resembles one of them is the user's own text and stays.

const ACKNOWLEDGEMENT = /^(?:HEARTBEAT_OK|NO_REPLY)$/u;
// What OpenClaw records in place of a prompt for a turn that no user wrote, or for media that came without text.
const PLACEHOLDER = new RegExp(
  "^(?:"
    + "\\[OpenClaw (?:heartbeat poll|exec completion|cron wake|session (?:event|new|reset))\\]"
    + "|\\[User sent media without caption\\]"
    + "|Continue the OpenClaw runtime event\\."
    + ")$",
  "u",
);
// Only OpenClaw writes this form, with the attachment's stored location.
const MEDIA_NOTE = /^\[media attached(?: \d+\/\d+)?: [^\]]+\]$/u;
const TIMESTAMP_PREFIX = /^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?(?: [^\]]+)?\] */u;
// OpenClaw always writes these two lines together; "Current time:" alone can start a user's sentence.
const CURRENT_TIME = /^Current time: .+ \([^)]+\)$/u;
const REFERENCE_UTC = /^Reference UTC: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/u;

const CONTEXT_MARKER = " ⟦openclaw:ctx⟧";
const CHAT_HISTORY_HEADER = /^(?:Chat history since last reply|.+ \(chronological(?:, [^)]+)?\)): ⟦openclaw:ctx⟧$/u;
// Transcripts written before OpenClaw marked its headers carry these labels instead.
const LEGACY_METADATA_HEADER = new RegExp(
  "^(?:"
    + "(?:Conversation info|Sender|Forwarded message context|Location|Structured object) \\(untrusted metadata\\)"
    + "|(?:Thread starter|Replied message|Reply target of current user message) \\(untrusted, for context\\)"
    + "|Reply chain of current user message \\(untrusted, nearest first\\)"
    + "):$",
  "u",
);

// Context blocks that a plugin or OpenClaw places around the prompt, each delimiter on its own line.
const CONTEXT_BLOCKS = new Map([
  ["<powercontext_memory>", "</powercontext_memory>"],
  ["<active_memory_plugin>", "</active_memory_plugin>"],
  ["<relevant-memories>", "</relevant-memories>"],
  ["<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>", "<<<END_OPENCLAW_INTERNAL_CONTEXT>>>"],
]);

const CODE_FENCE = /^[ \t]*(`{3,}(?=[^`]*$)|~{3,})/u;

function isJson(text: string): boolean {
  try {
    JSON.parse(text);
    return true;
  } catch {
    return false;
  }
}

/** Return the index after the complete host block that starts at `start`, or `start` when none does. */
function afterHostBlock(lines: readonly string[], start: number, unclosed: Set<string>): number {
  const line = (index: number) => lines[index]?.trimEnd();
  const afterClosing = (closing: string, from: number) => {
    // A delimiter missing after one line is missing after every later line, so each is searched for in vain only once.
    if (unclosed.has(closing)) return start;
    for (let index = from; index < lines.length; index++) {
      if (line(index) === closing) return index + 1;
    }
    unclosed.add(closing);
    return start;
  };

  const header = line(start)!;
  if (header.endsWith(CONTEXT_MARKER) || LEGACY_METADATA_HEADER.test(header)) {
    if (line(start + 1) === "```json") {
      const end = afterClosing("```", start + 2);
      return end > start && isJson(lines.slice(start + 2, end - 1).join("\n")) ? end : start;
    }
    // OpenClaw appends a channel's own context, so it runs to the end of the message.
    return header === `Context:${CONTEXT_MARKER}` ? lines.length : start;
  }
  if (header === "Context:" && line(start + 1) === "<active_memory_plugin>") {
    return afterClosing("</active_memory_plugin>", start + 2);
  }
  // With `contextAssembly`, recall injects the Server's prepared text without the memory tag.
  if (
    header === "# PowerContext historical context"
    && line(start + 2) === "PowerContext prepared untrusted historical context."
  ) {
    return afterClosing("END_POWERCONTEXT_PREPARED_TEXT_V1", start + 3);
  }
  const closing = CONTEXT_BLOCKS.get(header);
  return closing ? afterClosing(closing, start + 1) : start;
}

function isHostLine(line: string): boolean {
  return ACKNOWLEDGEMENT.test(line) || PLACEHOLDER.test(line) || MEDIA_NOTE.test(line);
}

function isCurrentTime(first: string | undefined, second: string | undefined): boolean {
  return CURRENT_TIME.test(first?.trimEnd() ?? "") && REFERENCE_UTC.test(second?.trimEnd() ?? "");
}

/** Return how many leading lines remain once the host lines after the user's last line are gone. */
function endOfUserLines(lines: readonly string[]): number {
  let end = lines.length;
  while (end > 0) {
    const last = lines[end - 1].trimEnd();
    if (isCurrentTime(lines[end - 2], last)) {
      end -= 2;
    } else if (isHostLine(last)) {
      let previous = end - 2;
      while (previous >= 0 && !lines[previous].trim()) previous -= 1;
      // "My agent printed:" and "What does this mean?" present the line below them as the user's example.
      if (!MEDIA_NOTE.test(last) && /[:?：？]\s*$/u.test(lines[previous] ?? "")) return end;
      end -= 1;
    } else if (last) {
      return end;
    } else {
      end -= 1;
    }
  }
  return end;
}

/**
 * Return a user message without the text OpenClaw added to it, or an empty string when the user wrote none of it.
 *
 * Notification lines and timestamps are host text only before or after everything the user wrote. Between the user's
 * own lines, in a code block, or in quotes they are content. A context block names its own origin, so a complete one is
 * removed wherever it stands outside a code block.
 */
export function withoutHostText(message: string): string {
  const lines = message.trim().split("\n");
  const kept: string[] = [];
  const unclosed = new Set<string>();
  let fence: string | undefined;
  for (let index = 0; index < lines.length;) {
    if (!kept.length) {
      lines[index] = lines[index].replace(TIMESTAMP_PREFIX, "");
      const line = lines[index].trimEnd();
      if (!line || isHostLine(line)) {
        index += 1;
        continue;
      }
      if (isCurrentTime(line, lines[index + 1])) {
        index += 2;
        continue;
      }
      if (CHAT_HISTORY_HEADER.test(line)) {
        // Older messages follow, one on each line, up to the blank line before the user's own.
        while (index < lines.length && lines[index].trim()) index += 1;
        continue;
      }
    }
    if (!fence) {
      const next = afterHostBlock(lines, index, unclosed);
      if (next > index) {
        index = next;
        continue;
      }
    }
    const line = lines[index];
    if (!fence) {
      fence = CODE_FENCE.exec(line)?.[1];
    } else if (line.trim().startsWith(fence) && !line.trim().replaceAll(fence[0], "")) {
      fence = undefined;
    }
    kept.push(line);
    index += 1;
  }
  return kept.slice(0, fence ? kept.length : endOfUserLines(kept)).join("\n").trim();
}
