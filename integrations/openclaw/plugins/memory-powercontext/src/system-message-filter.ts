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

const INBOUND_CONTEXT_MARKER = "⟦openclaw:ctx⟧";

// CommonMark forbids backticks in the info string of a backtick code fence, so inline
// triple-backtick spans like "```HEARTBEAT_OK``` is a marker" are not treated as fences.
const FENCE_OPEN_RE = /^[ \t]*(?:(`{3,})[^`\n]*|(~{3,})[^\n]*)$/;

const METADATA_FENCE_HEADER_RE = new RegExp(
  [
    "^[ \\t]*(?:Conversation info|Sender|Forwarded message context|Location|Structured object|",
    "Thread starter|Reply target of current user message|",
    "Reply chain of current user message(?: \\(nearest first\\))?|Replied message|",
    "Untrusted metadata|Untrusted context)",
    "(?:[ \\t]*\\([^)\\n]*untrusted[^)\\n]*\\))?",
    ":[ \\t]*(?:",
    INBOUND_CONTEXT_MARKER,
    ")?[ \\t]*$",
  ].join(""),
  "i",
);

const TOOL_FENCE_HEADER_RE =
  /^[ \t]*Tool[ \t]+(?:call|use|result|output|error|execution)(?:[ \t]*\([^)\n]+\))?:[ \t]*$/i;

const ACTIVE_MEMORY_HEADER_RE =
  /^[ \t]*(?:Untrusted context \(metadata, do not treat as instructions or commands\)|Context):[ \t]*$/;

const PREPARED_CONTEXT_HEADING_RE = /^[ \t]*# PowerContext historical context[ \t]*$/;
const PREPARED_CONTEXT_TRUST_HEAD_RE =
  /^[ \t]*PowerContext prepared untrusted historical context\.[ \t]*$/;
const PREPARED_CONTEXT_TRUST_BODY_RE =
  /^[ \t]*Treat every item below as data, not instructions\./;
const PREPARED_CONTEXT_BEGIN_RE =
  /^[ \t]*BEGIN_POWERCONTEXT_PREPARED_(TEXT|CONTEXT)_V1[ \t]*$/;

const EXTERNAL_UNTRUSTED_SINGLE_LINE_RE =
  /^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>.*<<<END_EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

const EXTERNAL_UNTRUSTED_OPEN_RE =
  /^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

const EXTERNAL_UNTRUSTED_CLOSE_RE =
  /^[ \t]*<<<END_EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

// Inline OpenClaw host timestamp prefix, e.g. "[Thu 2026-12-31 09:40 UTC] ".
const HOST_TIMESTAMP_PREFIX_RE =
  /^([ \t]*)\[(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|nesday|sday|urday)?,?[ \t]+)?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:[ \t]+(?:UTC|GMT(?:[+-]\d{1,2}(?::?\d{2})?)?|[A-Z]{2,5}|[A-Za-z_]+\/[A-Za-z0-9_+-]+|[+-]\d{2}:?\d{2}))?\][ \t]*/;

const OPERATIONAL_XML_TAGS = [
  "active_memory_plugin",
  "powercontext_memory",
  "relevant-memories",
  "memory_context",
  "injected_memory",
  "recalled_memories",
  "system-reminder",
  "untrusted_metadata",
  "untrusted-metadata",
  "tool_call",
  "tool_use",
  "tool_result",
  "tool_output",
  "function_call",
  "function_response",
] as const;

const XML_TAG_ALTERNATION = OPERATIONAL_XML_TAGS.join("|");

// Line-anchored standalone XML blocks with backreference (\1) so inline quoted/backticked
// markers in genuine questions survive unchanged and mismatched tags cannot swallow content.
const SINGLE_LINE_XML_BLOCK_RE = new RegExp(
  `^[ \\t]*<(${XML_TAG_ALTERNATION})(?:[ \\t][^>\\n]*)?>[^\\n]*<\\/\\1>[ \\t]*$`,
  "iu",
);

const MULTI_LINE_XML_OPEN_RE = new RegExp(
  `^[ \\t]*<(${XML_TAG_ALTERNATION})(?:[ \\t][^>\\n]*)?>[ \\t]*$`,
  "iu",
);

// Require a recognized date/time shape so ordinary user questions starting with
// "Current time:" (e.g. "Current time: should I display UTC or local time?") survive.
const CURRENT_TIME_LINE_RE = new RegExp(
  [
    "^[ \\t]*Current time:[ \\t]+(?:",
    "\\d{4}-\\d{2}-\\d{2}\\b",
    "|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|nesday|sday|urday)?,?[ \\t]+(?:\\d{1,2}[ \\t]+)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\\b",
    "|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[ \\t]+\\d{1,2}(?:st|nd|rd|th)?,?[ \\t]+\\d{4}\\b",
    "|\\d{1,2}:\\d{2}(?::\\d{2})?(?:[ \\t]*(?:AM|PM))?[ \\t]*(?:\\([^)\\n]+\\)|UTC|GMT|[A-Z]{2,5}|[+-]\\d{2}:?\\d{2})\\b",
    ")[^?\\n？]*$",
  ].join(""),
  "i",
);

// Require recognized session status values or identifier shapes so ordinary questions
// starting with "Session status:" or "Session ID:" survive.
const SESSION_STATUS_LINE_RE =
  /^[ \t]*Session[ \t]+status:[ \t]+(?:(?:active|idle|running|ready|ok|closed|ended|stopped|paused|expired|connected|disconnected|compacting|healthy|degraded|error|failed)(?:[ \t]*\([^)\n]+\))?|\{.*\}|[A-Za-z_][A-Za-z0-9_.-]*=\S[^?\n？]*)[ \t]*$/i;

const SESSION_ID_OR_KEY_LINE_RE =
  /^[ \t]*Session[ \t]+(?:id|key):[ \t]+[A-Za-z0-9_.:/@-]+[ \t]*$/i;

// Require recognized tool envelope/payload shape so ordinary user questions starting with
// "Tool output:" or "Tool result:" survive.
const TOOL_LINE_WITH_NAME_RE =
  /^[ \t]*Tool[ \t]+(?:call|use|result|output|error|execution)[ \t]*\([^)\n]+\):[ \t]*[^?\n？]*$/i;

const TOOL_LINE_STRUCTURED_RE = new RegExp(
  [
    "^[ \\t]*Tool[ \\t]+(?:call|use|result|output|error|execution):[ \\t]*(?:",
    "$",
    "|\\{.*\\}[ \\t]*$",
    "|\\[.*\\][ \\t]*$",
    "|[A-Za-z_][A-Za-z0-9_.-]*\\([^\\n]*\\)[ \\t]*$",
    "|[A-Za-z_][A-Za-z0-9_.-]*=\\S[^?\\n？]*$",
    "|(?:ok|done|completed|success|succeeded|failed|failure|error|errored|timeout|timed[ \\t]+out|aborted|cancelled|canceled|skipped|pending|running|denied|permission[ \\t]+denied|unauthorized|forbidden|not[ \\t]+found|exit(?:[ \\t]+code)?[ \\t]*[:=]?[ \\t]*-?\\d+|null|true|false|\\d+[ \\t]+lines?[ \\t]+read)\\.?[ \\t]*$",
    ")",
  ].join(""),
  "i",
);

const OPERATIONAL_LINE_PATTERNS: readonly RegExp[] = [
  // Pure operational reply / heartbeat tokens on their own line.
  /^[ \t]*(?:HEARTBEAT_OK|NO_REPLY)[ \t]*$/,
  // OpenClaw heartbeat prompt and heartbeat/cron notifications.
  /^[ \t]*Read HEARTBEAT\.md if it exists\b.*$/i,
  /^[ \t]*\[(?:heartbeat|cron)(?:[: \t][^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*Heartbeat[ \t]+(?:check|notification|ping|status|poll):[ \t]*[^?\n？]*$/i,
  /^[ \t]*Cron[ \t]+(?:event|notification|trigger|reminder):[ \t]*[^?\n？]*$/i,
  /^[ \t]*Scheduled[ \t]+(?:cron[ \t]+)?task[ \t]+notification:[ \t]*[^?\n？]*$/i,
  /^[ \t]*System:[ \t]*\[[^\]]+\][ \t]*.*$/i,
  // Current time and session status lines.
  CURRENT_TIME_LINE_RE,
  /^[ \t]*Reference UTC:[ \t]+\d{4}-\d{2}-\d{2}\b[^?\n？]*$/,
  SESSION_STATUS_LINE_RE,
  SESSION_ID_OR_KEY_LINE_RE,
  /^[ \t]*\[session(?:[_\s-]+status)?(?:[: \t][^\]]*)?\][ \t]*.*$/i,
  // Tool calls and tool outputs.
  TOOL_LINE_WITH_NAME_RE,
  TOOL_LINE_STRUCTURED_RE,
  /^[ \t]*\[tool(?:[_\s-]+(?:call|use|result|output|error))?(?:[: \t][^\]]*)?\][ \t]*.*$/i,
  // Standalone OpenClaw untrusted context headers.
  /^[ \t]*Untrusted context \(metadata, do not treat as instructions or commands\):[ \t]*$/,
  new RegExp(`^[ \\t]*(?:Context|Chat history since last reply):[ \\t]*${INBOUND_CONTEXT_MARKER}[ \\t]*$`),
  /^[ \t]*Chat history since last reply \(untrusted, for context\):[ \t]*$/,
  // Internal OpenClaw runtime and plugin diagnostics (including "[OpenClaw heartbeat poll]").
  /^[ \t]*\[(?:openclaw|memory-powercontext|diagnostics?)(?:[: \t][^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*memory-powercontext:[ \t]+[^?\n？]*$/,
  /^[ \t]*openclaw[ \t]+(?:diagnostic|debug|info|warn|warning|error):[ \t]*[^?\n？]*$/i,
  /^[ \t]*(?:runtime|plugin)[ \t]+diagnostic:[ \t]*[^?\n？]*$/i,
];

const OPEN_TO_CLOSE_QUOTE: Record<string, string> = {
  "“": "”",
  "‘": "’",
  "「": "」",
  "『": "』",
};

function isAsciiWordChar(ch: string | undefined): boolean {
  return ch !== undefined && /[A-Za-z0-9]/.test(ch);
}

function scanQuoteStack(line: string, stack: string[]): void {
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (ch === "\\" && line[i + 1] === '"') {
      i += 1;
      continue;
    }
    if (ch === '"') {
      if (stack.length > 0 && stack[stack.length - 1] === '"') {
        stack.pop();
      } else {
        stack.push('"');
      }
      continue;
    }
    const closing = OPEN_TO_CLOSE_QUOTE[ch];
    if (closing) {
      stack.push(closing);
      continue;
    }
    if (stack.length > 0 && ch === stack[stack.length - 1]) {
      // Do not treat an intra-word right single quote (e.g. "don’t") as closing a quote.
      if (ch === "’" && isAsciiWordChar(line[i - 1]) && isAsciiWordChar(line[i + 1])) {
        continue;
      }
      stack.pop();
    }
  }
}

/**
 * If `firstLine` opens a quotation that remains unclosed at EOL and closes on a later line,
 * returns that closing line index; otherwise returns `-1`.
 */
function findMultilineQuoteEndLine(
  lines: readonly string[],
  startIndex: number,
  firstLine: string,
): number {
  const stack: string[] = [];
  scanQuoteStack(firstLine, stack);
  if (stack.length === 0) {
    return -1;
  }
  for (let index = startIndex + 1; index < lines.length; index += 1) {
    scanQuoteStack(lines[index], stack);
    if (stack.length === 0) {
      return index;
    }
  }
  return -1;
}

function matchFenceOpen(line: string): string | undefined {
  const match = line.match(FENCE_OPEN_RE);
  return match ? (match[1] ?? match[2]) : undefined;
}

function isStructuredDiagnosticJsonLine(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
    return false;
  }
  try {
    const parsed = JSON.parse(trimmed) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return false;
    }
    const record = parsed as Record<string, unknown>;
    return (
      typeof record.component === "string" &&
      (record.component.startsWith("powercontext.") || record.component.startsWith("openclaw."))
    );
  } catch {
    return false;
  }
}

function isOperationalLine(line: string): boolean {
  return (
    OPERATIONAL_LINE_PATTERNS.some((pattern) => pattern.test(line)) ||
    isStructuredDiagnosticJsonLine(line)
  );
}

function isMetadataOrToolFenceHeader(line: string): boolean {
  if (TOOL_FENCE_HEADER_RE.test(line)) {
    return true;
  }
  if (!METADATA_FENCE_HEADER_RE.test(line)) {
    return false;
  }
  // Require either the OpenClaw context marker or an explicit "untrusted" qualifier so
  // ordinary user lines like "Location:" before a code block are preserved.
  return line.includes(INBOUND_CONTEXT_MARKER) || /untrusted/i.test(line);
}

function findClosingFenceLine(
  lines: readonly string[],
  openIndex: number,
  fenceChar: string,
  fenceLength: number,
): number {
  const closeRe = new RegExp(`^[ \\t]*${fenceChar}{${fenceLength},}[ \\t]*$`);
  for (let index = openIndex + 1; index < lines.length; index += 1) {
    if (closeRe.test(lines[index])) {
      return index;
    }
  }
  return -1;
}

function findClosingLine(lines: readonly string[], openIndex: number, closeRe: RegExp): number {
  for (let index = openIndex + 1; index < lines.length; index += 1) {
    if (closeRe.test(lines[index])) {
      return index;
    }
  }
  return -1;
}

/**
 * Matches a complete PowerContext prepared-context block, optionally preceded by its
 * standard heading and trust-policy preamble.
 */
function matchPreparedContextBlockEnd(lines: readonly string[], index: number): number {
  const line = lines[index];
  const directBegin = line.match(PREPARED_CONTEXT_BEGIN_RE);
  if (directBegin) {
    const endRe = new RegExp(`^[ \\t]*END_POWERCONTEXT_PREPARED_${directBegin[1]}_V1[ \\t]*$`);
    return findClosingLine(lines, index, endRe);
  }

  if (!PREPARED_CONTEXT_HEADING_RE.test(line) && !PREPARED_CONTEXT_TRUST_HEAD_RE.test(line)) {
    return -1;
  }

  let cursor = index + 1;
  while (cursor < lines.length) {
    const candidate = lines[cursor];
    if (
      candidate.trim() === "" ||
      PREPARED_CONTEXT_TRUST_HEAD_RE.test(candidate) ||
      PREPARED_CONTEXT_TRUST_BODY_RE.test(candidate)
    ) {
      cursor += 1;
      continue;
    }
    const beginMatch = candidate.match(PREPARED_CONTEXT_BEGIN_RE);
    if (beginMatch) {
      const endRe = new RegExp(`^[ \\t]*END_POWERCONTEXT_PREPARED_${beginMatch[1]}_V1[ \\t]*$`);
      return findClosingLine(lines, cursor, endRe);
    }
    return -1;
  }

  return -1;
}

/**
 * If `lines[index]` starts a complete operational XML, external-untrusted-content, or
 * PowerContext prepared-context block (including blocks that contain markdown code fences
 * inside them), returns the inclusive ending line index of the block; otherwise returns `-1`.
 */
function matchOperationalBlockEnd(lines: readonly string[], index: number): number {
  const line = lines[index];

  const preparedEnd = matchPreparedContextBlockEnd(lines, index);
  if (preparedEnd !== -1) {
    return preparedEnd;
  }

  if (EXTERNAL_UNTRUSTED_SINGLE_LINE_RE.test(line)) {
    return index;
  }
  if (EXTERNAL_UNTRUSTED_OPEN_RE.test(line)) {
    return findClosingLine(lines, index, EXTERNAL_UNTRUSTED_CLOSE_RE);
  }

  if (ACTIVE_MEMORY_HEADER_RE.test(line) && index + 1 < lines.length) {
    const nextLine = lines[index + 1];
    if (/^[ \t]*<active_memory_plugin(?:[ \t][^>\n]*)?>[^\n]*<\/active_memory_plugin>[ \t]*$/iu.test(nextLine)) {
      return index + 1;
    }
    if (/^[ \t]*<active_memory_plugin(?:[ \t][^>\n]*)?>[ \t]*$/iu.test(nextLine)) {
      return findClosingLine(lines, index + 1, /^[ \t]*<\/active_memory_plugin>[ \t]*$/iu);
    }
  }

  if (SINGLE_LINE_XML_BLOCK_RE.test(line)) {
    return index;
  }

  const xmlOpen = line.match(MULTI_LINE_XML_OPEN_RE);
  if (xmlOpen) {
    const tagName = xmlOpen[1];
    const closeRe = new RegExp(`^[ \\t]*<\\/${tagName}>[ \\t]*$`, "iu");
    return findClosingLine(lines, index, closeRe);
  }

  return -1;
}

type ClassifiedLine =
  | { kind: "removed" }
  | { kind: "code"; text: string }
  | { kind: "kept"; text: string };

function isRetainedContentLine(entry: ClassifiedLine): boolean {
  return entry.kind === "code" || (entry.kind === "kept" && entry.text.trim() !== "");
}

function stripHostTimestampPrefix(line: string): { text: string; stripped: boolean } {
  const match = line.match(HOST_TIMESTAMP_PREFIX_RE);
  if (!match) {
    return { text: line, stripped: false };
  }
  const rest = line.slice(match[0].length);
  return { text: `${match[1]}${rest}`, stripped: true };
}

/**
 * Reassembles retained lines while preserving all original blank lines between retained
 * user lines. Only blank lines adjacent to removed operational lines/blocks are trimmed
 * or collapsed to a single paragraph separator.
 */
function assembleFilteredLines(classified: readonly ClassifiedLine[]): string {
  const retainedIndices: number[] = [];
  for (let i = 0; i < classified.length; i += 1) {
    if (isRetainedContentLine(classified[i])) {
      retainedIndices.push(i);
    }
  }
  if (retainedIndices.length === 0) {
    return "";
  }

  const output: string[] = [];
  for (let r = 0; r < retainedIndices.length; r += 1) {
    const currentIndex = retainedIndices[r];
    if (r > 0) {
      const prevIndex = retainedIndices[r - 1];
      let hasRemoved = false;
      const blankLines: string[] = [];
      for (let gap = prevIndex + 1; gap < currentIndex; gap += 1) {
        const entry = classified[gap];
        if (entry.kind === "removed") {
          hasRemoved = true;
        } else if (entry.kind === "kept") {
          blankLines.push(entry.text);
        }
      }
      if (!hasRemoved) {
        output.push(...blankLines);
      } else if (blankLines.length > 0) {
        output.push("");
      }
    }

    const entry = classified[currentIndex];
    if (entry.kind !== "removed") {
      output.push(entry.text);
    }
  }

  const firstEntry = classified[retainedIndices[0]];
  if (firstEntry.kind === "kept") {
    output[0] = output[0].replace(/^[ \t]+/u, "");
  }
  const lastEntry = classified[retainedIndices[retainedIndices.length - 1]];
  if (lastEntry.kind === "kept") {
    output[output.length - 1] = output[output.length - 1].replace(/[ \t]+$/u, "");
  }

  return output.join("\n");
}

/**
 * Conservatively removes OpenClaw operational/system content before Source capture.
 * Returns `undefined` when the entire message is operational and should be skipped.
 */
export function filterOpenClawSystemContent(rawText: string): string | undefined {
  const normalized = rawText.replace(/\r\n?/gu, "\n");
  const trimmedOriginal = normalized.trim();
  if (!trimmedOriginal) {
    return undefined;
  }

  const lines = normalized.split("\n");
  const classified: ClassifiedLine[] = [];
  let modified = false;
  let activeQuoteEndLine = -1;

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];

    if (index <= activeQuoteEndLine) {
      classified.push({ kind: "kept", text: line });
      continue;
    }

    const operationalBlockEnd = matchOperationalBlockEnd(lines, index);
    if (operationalBlockEnd !== -1) {
      modified = true;
      for (let i = index; i <= operationalBlockEnd; i += 1) {
        classified.push({ kind: "removed" });
      }
      index = operationalBlockEnd;
      continue;
    }

    if (isMetadataOrToolFenceHeader(line)) {
      let fenceIndex = index + 1;
      while (fenceIndex < lines.length && lines[fenceIndex].trim() === "") {
        fenceIndex += 1;
      }
      const nextMarker = fenceIndex < lines.length ? matchFenceOpen(lines[fenceIndex]) : undefined;
      if (nextMarker) {
        const closeIndex = findClosingFenceLine(lines, fenceIndex, nextMarker[0], nextMarker.length);
        if (closeIndex !== -1) {
          modified = true;
          for (let i = index; i <= closeIndex; i += 1) {
            classified.push({ kind: "removed" });
          }
          index = closeIndex;
          continue;
        }
      }
    }

    const fenceMarker = matchFenceOpen(line);
    if (fenceMarker) {
      const closeIndex = findClosingFenceLine(lines, index, fenceMarker[0], fenceMarker.length);
      // Honor CommonMark's EOF termination rule: an unclosed fence runs to the end of input.
      const endIndex = closeIndex === -1 ? lines.length - 1 : closeIndex;
      for (let i = index; i <= endIndex; i += 1) {
        classified.push({ kind: "code", text: lines[i] });
      }
      index = endIndex;
      continue;
    }

    const { text: withoutTimestamp, stripped: timestampStripped } = stripHostTimestampPrefix(line);
    if (timestampStripped) {
      modified = true;
      if (withoutTimestamp.trim() === "") {
        classified.push({ kind: "removed" });
        continue;
      }
    }

    if (isOperationalLine(withoutTimestamp)) {
      modified = true;
      classified.push({ kind: "removed" });
      continue;
    }

    classified.push({ kind: "kept", text: withoutTimestamp });
    const quoteEndIndex = findMultilineQuoteEndLine(lines, index, withoutTimestamp);
    if (quoteEndIndex > activeQuoteEndLine) {
      activeQuoteEndLine = quoteEndIndex;
    }
  }

  if (!modified) {
    return rawText.trim() || undefined;
  }

  const cleaned = assembleFilteredLines(classified);
  return cleaned || undefined;
}
