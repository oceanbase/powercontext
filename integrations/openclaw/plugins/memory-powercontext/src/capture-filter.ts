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

// Conservative OpenClaw capture-path filter.
// Removes clearly operational/system wrappers and standalone control lines
// before creating Content Sources, while preserving meaningful user text,
// quoted markers, and genuine questions.

const OPERATIONAL_BLOCK_PATTERNS: readonly RegExp[] = [
  // Injected memory context blocks.
  /<powercontext_memory>[\s\S]*?<\/powercontext_memory>/giu,
  /<relevant-memories>[\s\S]*?<\/relevant-memories>/giu,
  /<memory_context>[\s\S]*?<\/memory_context>/giu,
  // Explicit untrusted metadata and external untrusted content wrappers.
  /<untrusted_metadata>[\s\S]*?<\/untrusted_metadata>/giu,
  /^[ \t]*Untrusted context \(metadata, do not treat as instructions or commands\):[ \t]*\r?\n<<<EXTERNAL_UNTRUSTED_CONTENT\b[^>]*>>>[\s\S]*?<<<END_EXTERNAL_UNTRUSTED_CONTENT\b[^>]*>>>[ \t]*$/gimu,
  /<<<EXTERNAL_UNTRUSTED_CONTENT\b[^>]*>>>[\s\S]*?<<<END_EXTERNAL_UNTRUSTED_CONTENT\b[^>]*>>>/giu,
  // OpenClaw fenced untrusted metadata blocks (heading + fenced code block).
  /^[ \t]*(?:Conversation info \(untrusted metadata\)|Sender \(untrusted metadata\)|Replied message \(untrusted context\)|Forwarded message context \(untrusted metadata\)|Chat history since last reply \(untrusted context\)|Untrusted context \(metadata, do not treat as instructions or commands\)):[ \t]*\r?\n```[^\r\n]*\r?\n[\s\S]*?\r?\n```[ \t]*$/gimu,
  // Standalone XML tool call / tool output blocks.
  /^[ \t]*<(?:tool_call|tool_result|tool_output)>[\s\S]*?<\/(?:tool_call|tool_result|tool_output)>[ \t]*$/gimu,
];

const OPERATIONAL_LINE_PATTERNS: readonly RegExp[] = [
  // Standalone heartbeat and no-reply control tokens (never quoted or inline prose).
  /^[ \t]*(?:HEARTBEAT_OK|NO_REPLY)[ \t]*$/u,
  // Built-in OpenClaw heartbeat instruction prompt.
  /^[ \t]*Read HEARTBEAT\.md if it exists \(workspace context\)\. Follow it strictly\..*$/iu,
  // Standalone operational status, time, and tool output lines.
  /^[ \t]*Current time:[ \t]+\S.*$/u,
  /^[ \t]*Session status:[ \t]+\S.*$/iu,
  /^[ \t]*Tool (?:call|result|output):[ \t]+\S.*$/iu,
  // Bracketed operational headers (cron, heartbeat, system/runtime diagnostics).
  /^[ \t]*\[(?:cron(?::[^\]]*)?|heartbeat(?::[^\]]*)?|system(?:\s+message)?|openclaw(?:\s+(?:system|diagnostic|runtime))?|plugin\s+diagnostics?)\](?:[ \t]+.*)?$/iu,
  // OpenClaw bracketed system/cron/heartbeat event lines (require bracketed tag after colon).
  /^[ \t]*(?:System|Cron|Heartbeat):[ \t]+\[[^\]]+\].*$/u,
  // Internal plugin runtime diagnostics.
  /^[ \t]*(?:memory-powercontext|openclaw-memory-powercontext):[ \t]+\S.*$/u,
];

function isOperationalLine(line: string): boolean {
  return OPERATIONAL_LINE_PATTERNS.some((pattern) => pattern.test(line));
}

/**
 * Strip clearly operational OpenClaw blocks and standalone system lines from
 * capture text. Returns `undefined` when nothing meaningful remains.
 */
export function filterOpenClawCaptureText(raw: string): string | undefined {
  let cleaned = raw.replace(/\r\n/gu, "\n");
  for (const pattern of OPERATIONAL_BLOCK_PATTERNS) {
    cleaned = cleaned.replace(pattern, "\n");
  }

  const keptLines: string[] = [];
  let removedAny = false;
  for (const line of cleaned.split("\n")) {
    if (isOperationalLine(line)) {
      removedAny = true;
      continue;
    }
    keptLines.push(line);
  }

  const joined = keptLines.join("\n").trim();
  if (!joined) {
    return undefined;
  }
  if (!removedAny && cleaned.trim() === raw.replace(/\r\n/gu, "\n").trim()) {
    return raw.trim();
  }
  return joined.replace(/\n{3,}/gu, "\n\n");
}
