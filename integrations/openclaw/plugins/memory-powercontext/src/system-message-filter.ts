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

const EXTERNAL_UNTRUSTED_SINGLE_LINE_RE =
  /^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>.*<<<END_EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

const EXTERNAL_UNTRUSTED_OPEN_RE =
  /^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

const EXTERNAL_UNTRUSTED_CLOSE_RE =
  /^[ \t]*<<<END_EXTERNAL_UNTRUSTED_CONTENT(?:[ \t][^>\n]*)?>>>[ \t]*$/u;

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

const OPERATIONAL_LINE_PATTERNS: readonly RegExp[] = [
  // Pure operational reply / heartbeat tokens on their own line.
  /^[ \t]*(?:HEARTBEAT_OK|NO_REPLY)[ \t]*$/,
  // OpenClaw heartbeat prompt and heartbeat/cron notifications.
  /^[ \t]*Read HEARTBEAT\.md if it exists\b.*$/i,
  /^[ \t]*\[(?:heartbeat|cron)(?::[^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*Heartbeat[ \t]+(?:check|notification|ping|status|poll):[ \t]*.*$/i,
  /^[ \t]*Cron[ \t]+(?:event|notification|trigger|reminder):[ \t]*.*$/i,
  /^[ \t]*Scheduled[ \t]+(?:cron[ \t]+)?task[ \t]+notification:[ \t]*.*$/i,
  /^[ \t]*System:[ \t]*\[[^\]]+\][ \t]*.*$/i,
  // Current time and session status lines.
  /^[ \t]*Current time:[ \t]+\S.*$/,
  /^[ \t]*Reference UTC:[ \t]+\d{4}-\d{2}-\d{2}\b.*$/,
  /^[ \t]*Session[ \t]+(?:status|id|key):[ \t]+\S.*$/i,
  /^[ \t]*\[session(?:[_\s-]+status)?(?::[^\]]*)?\][ \t]*.*$/i,
  // Tool calls and tool outputs.
  /^[ \t]*Tool[ \t]+(?:call|use|result|output|error|execution)(?:[ \t]*\([^)\n]+\))?:[ \t]*.*$/i,
  /^[ \t]*\[tool(?:[_\s-]+(?:call|use|result|output|error))?(?::[^\]]*)?\][ \t]*.*$/i,
  // Standalone OpenClaw untrusted context headers.
  /^[ \t]*Untrusted context \(metadata, do not treat as instructions or commands\):[ \t]*$/,
  new RegExp(`^[ \\t]*(?:Context|Chat history since last reply):[ \\t]*${INBOUND_CONTEXT_MARKER}[ \\t]*$`),
  /^[ \t]*Chat history since last reply \(untrusted, for context\):[ \t]*$/,
  // Internal OpenClaw runtime and plugin diagnostics.
  /^[ \t]*\[(?:openclaw|memory-powercontext|diagnostics?)(?::[^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*memory-powercontext:[ \t]+.*$/,
  /^[ \t]*openclaw[ \t]+(?:diagnostic|debug|info|warn|warning|error):[ \t]*.*$/i,
  /^[ \t]*(?:runtime|plugin)[ \t]+diagnostic:[ \t]*.*$/i,
];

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
 * If `lines[index]` starts a complete operational XML or external-untrusted-content block
 * (including blocks that contain markdown code fences inside them), returns the inclusive
 * ending line index of the block; otherwise returns `-1`.
 */
function matchOperationalBlockEnd(lines: readonly string[], index: number): number {
  const line = lines[index];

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

type Segment = {
  kind: "plain" | "code";
  text: string;
};

/**
 * Split text into plain-text and fenced-code segments in a single pass while stripping
 * OpenClaw operational envelopes, XML blocks (even when they contain inner code fences),
 * and metadata/tool fenced blocks. User-authored code fences are preserved verbatim as
 * `code` segments so quoted operational examples inside them survive unchanged.
 */
function splitSegmentsAndStripOperationalBlocks(text: string): { segments: Segment[]; modified: boolean } {
  const lines = text.split("\n");
  const segments: Segment[] = [];
  let plainLines: string[] = [];
  let modified = false;

  const flushPlain = () => {
    if (plainLines.length > 0) {
      segments.push({ kind: "plain", text: plainLines.join("\n") });
      plainLines = [];
    }
  };

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];

    const operationalBlockEnd = matchOperationalBlockEnd(lines, index);
    if (operationalBlockEnd !== -1) {
      modified = true;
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
          index = closeIndex;
          continue;
        }
      }
    }

    const fenceMarker = matchFenceOpen(line);
    if (fenceMarker) {
      const closeIndex = findClosingFenceLine(lines, index, fenceMarker[0], fenceMarker.length);
      if (closeIndex !== -1) {
        flushPlain();
        segments.push({
          kind: "code",
          text: lines.slice(index, closeIndex + 1).join("\n"),
        });
        index = closeIndex;
        continue;
      }
    }

    plainLines.push(line);
  }

  flushPlain();
  return { segments, modified };
}

function filterPlainSegment(text: string): { text: string; modified: boolean } {
  const lines = text.split("\n");
  const kept: string[] = [];
  let modified = false;

  for (const line of lines) {
    if (isOperationalLine(line)) {
      modified = true;
      continue;
    }
    kept.push(line);
  }

  return {
    text: modified ? kept.join("\n") : text,
    modified,
  };
}

/**
 * Join filtered segments while collapsing excessive blank lines only in plain-text segments
 * and across segment boundaries, leaving preserved user code fences untouched.
 */
function joinFilteredSegments(segments: readonly Segment[]): string {
  const normalized: Segment[] = [];
  for (const segment of segments) {
    if (segment.kind === "code") {
      normalized.push(segment);
      continue;
    }
    const collapsed = segment.text.replace(/\n{3,}/gu, "\n\n");
    normalized.push({ kind: "plain", text: collapsed });
  }

  let start = 0;
  while (start < normalized.length && normalized[start].kind === "plain" && normalized[start].text.trim() === "") {
    start += 1;
  }
  let end = normalized.length - 1;
  while (end >= start && normalized[end].kind === "plain" && normalized[end].text.trim() === "") {
    end -= 1;
  }
  if (start > end) {
    return "";
  }

  const trimmedSegments = normalized.slice(start, end + 1);
  if (trimmedSegments[0].kind === "plain") {
    trimmedSegments[0] = {
      kind: "plain",
      text: trimmedSegments[0].text.replace(/^\s+/u, ""),
    };
  }
  const lastIndex = trimmedSegments.length - 1;
  if (trimmedSegments[lastIndex].kind === "plain") {
    trimmedSegments[lastIndex] = {
      kind: "plain",
      text: trimmedSegments[lastIndex].text.replace(/\s+$/u, ""),
    };
  }

  let result = "";
  let prevKind: Segment["kind"] | undefined;
  for (const segment of trimmedSegments) {
    if (segment.kind === "plain" && segment.text.trim() === "") {
      // Blank plain separator between two code fences: represent as a single blank line on join.
      if (result.length > 0 && !result.endsWith("\n")) {
        result += "\n";
      }
      prevKind = "plain";
      continue;
    }

    if (result.length === 0) {
      result = segment.text;
      prevKind = segment.kind;
      continue;
    }

    let left = result;
    let right = segment.text;
    if (prevKind === "plain") {
      left = left.replace(/\n{2,}$/u, "\n");
    }
    if (segment.kind === "plain") {
      right = right.replace(/^\n{2,}/u, "\n");
    }
    if (prevKind === "plain" && segment.kind === "plain" && left.endsWith("\n") && right.startsWith("\n")) {
      right = right.slice(1);
    }
    result = `${left}\n${right}`;
    prevKind = segment.kind;
  }

  return result;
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

  const { segments, modified: strippedBlocks } = splitSegmentsAndStripOperationalBlocks(normalized);
  let modified = strippedBlocks;
  const filteredSegments: Segment[] = [];

  for (const segment of segments) {
    if (segment.kind === "code") {
      filteredSegments.push(segment);
      continue;
    }
    const filtered = filterPlainSegment(segment.text);
    if (filtered.modified) {
      modified = true;
    }
    filteredSegments.push({ kind: "plain", text: filtered.text });
  }

  if (!modified) {
    return rawText.trim() || undefined;
  }

  const cleaned = joinFilteredSegments(filteredSegments);
  return cleaned || undefined;
}
