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

const FENCE_OPEN_RE = /^[ \t]*(`{3,}|~{3,})/;

const METADATA_FENCE_HEADER_RE = new RegExp(
  [
    "^[ \\t]*(?:",
    "(?:Conversation info|Sender|Forwarded message context|Location|Structured object|",
    "Thread starter|Reply target of current user message|",
    "Reply chain of current user message(?: \\(nearest first\\))?|Replied message|",
    "Untrusted metadata|Untrusted context)",
    "(?:[ \\t]*\\([^)\\n]*untrusted[^)\\n]*\\))?",
    ":[ \\t]*(?:",
    INBOUND_CONTEXT_MARKER,
    ")?",
    "|(?:Untrusted metadata|Untrusted context):[ \\t]*",
    ")[ \\t]*$",
  ].join(""),
  "i",
);

const TOOL_FENCE_HEADER_RE =
  /^[ \t]*Tool[ \t]+(?:call|use|result|output|error|execution)(?:[ \t]*\([^)\n]+\))?:[ \t]*$/i;

const MULTI_LINE_BLOCK_PATTERNS: readonly RegExp[] = [
  // OpenClaw external untrusted content envelope.
  /^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT(?:\s+[^>\n]*)?>>>[\s\S]*?<<<END_EXTERNAL_UNTRUSTED_CONTENT(?:\s+[^>\n]*)?>>>[ \t]*$/gmu,
  // Injected active memory plugin block (with optional OpenClaw Context: header).
  /^[ \t]*(?:(?:Untrusted context \(metadata, do not treat as instructions or commands\)|Context):[ \t]*\n)?<active_memory_plugin(?:\s+[^>\n]*)?>[\s\S]*?<\/active_memory_plugin>[ \t]*$/gimu,
  // Injected memory context blocks.
  /<powercontext_memory(?:\s+[^>\n]*)?>[\s\S]*?<\/powercontext_memory>/giu,
  /<relevant-memories(?:\s+[^>\n]*)?>[\s\S]*?<\/relevant-memories>/giu,
  /<memory_context(?:\s+[^>\n]*)?>[\s\S]*?<\/memory_context>/giu,
  /<injected_memory(?:\s+[^>\n]*)?>[\s\S]*?<\/injected_memory>/giu,
  /<recalled_memories(?:\s+[^>\n]*)?>[\s\S]*?<\/recalled_memories>/giu,
  /<system-reminder(?:\s+[^>\n]*)?>[\s\S]*?<\/system-reminder>/giu,
  // XML-style untrusted metadata blocks.
  /<untrusted[_-]metadata(?:\s+[^>\n]*)?>[\s\S]*?<\/untrusted[_-]metadata>/giu,
  // XML-style tool call and output blocks.
  /<tool_(?:call|use|result|output)(?:\s+[^>\n]*)?>[\s\S]*?<\/tool_(?:call|use|result|output)>/giu,
  /<function_(?:call|response)(?:\s+[^>\n]*)?>[\s\S]*?<\/function_(?:call|response)>/giu,
];

const OPERATIONAL_LINE_PATTERNS: readonly RegExp[] = [
  // Pure operational reply / heartbeat tokens on their own line.
  /^[ \t]*(?:HEARTBEAT_OK|NO_REPLY)[ \t]*$/,
  // OpenClaw heartbeat prompt and heartbeat/cron notifications.
  /^[ \t]*Read HEARTBEAT\.md if it exists\b.*$/i,
  /^[ \t]*\[(?:heartbeat|cron)(?::[^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*Heartbeat(?:[ \t]+(?:check|notification|ping|status|poll))?:[ \t]*.*$/i,
  /^[ \t]*Cron(?:[ \t]+(?:job|event|notification|trigger|run|reminder))?:[ \t]*.*$/i,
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
  // Internal runtime and plugin diagnostics.
  /^[ \t]*\[(?:openclaw|runtime|plugin|diagnostics?|gateway|memory-powercontext|powercontext)(?::[^\]]*)?\][ \t]*.*$/i,
  /^[ \t]*memory-powercontext:[ \t]+.*$/,
  /^[ \t]*(?:openclaw|runtime|plugin)[ \t]+(?:diagnostic|debug|info|warn|warning|error):[ \t]*.*$/i,
];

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

function findClosingFenceLine(lines: readonly string[], openIndex: number, fenceChar: string, fenceLength: number): number {
  const closeRe = new RegExp(`^[ \\t]*${fenceChar}{${fenceLength},}[ \\t]*$`);
  for (let index = openIndex + 1; index < lines.length; index += 1) {
    if (closeRe.test(lines[index])) {
      return index;
    }
  }
  return -1;
}

type Segment = {
  kind: "plain" | "code";
  text: string;
};

/**
 * Split text into plain-text and fenced-code segments while stripping OpenClaw metadata
 * and tool blocks that legitimately wrap a fenced block. User-authored code fences are
 * kept as `code` segments so quoted operational examples inside them are preserved.
 */
function splitSegmentsAndStripOperationalFences(text: string): { segments: Segment[]; modified: boolean } {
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

    if (isMetadataOrToolFenceHeader(line)) {
      let fenceIndex = index + 1;
      while (fenceIndex < lines.length && lines[fenceIndex].trim() === "") {
        fenceIndex += 1;
      }
      const nextFence = fenceIndex < lines.length ? lines[fenceIndex].match(FENCE_OPEN_RE) : null;
      if (nextFence) {
        const marker = nextFence[1];
        const closeIndex = findClosingFenceLine(lines, fenceIndex, marker[0], marker.length);
        if (closeIndex !== -1) {
          modified = true;
          index = closeIndex;
          continue;
        }
      }
    }

    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      const closeIndex = findClosingFenceLine(lines, index, marker[0], marker.length);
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
  let current = text;
  let modified = false;

  for (const pattern of MULTI_LINE_BLOCK_PATTERNS) {
    pattern.lastIndex = 0;
    const replaced = current.replace(pattern, "");
    if (replaced !== current) {
      modified = true;
      current = replaced;
    }
  }

  const lines = current.split("\n");
  const kept: string[] = [];
  for (const line of lines) {
    if (isOperationalLine(line)) {
      modified = true;
      continue;
    }
    kept.push(line);
  }

  return {
    text: modified ? kept.join("\n") : current,
    modified,
  };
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

  const { segments, modified: strippedFences } = splitSegmentsAndStripOperationalFences(normalized);
  let modified = strippedFences;
  const outputParts: string[] = [];

  for (const segment of segments) {
    if (segment.kind === "code") {
      outputParts.push(segment.text);
      continue;
    }
    const filtered = filterPlainSegment(segment.text);
    if (filtered.modified) {
      modified = true;
    }
    if (filtered.text.length > 0) {
      outputParts.push(filtered.text);
    }
  }

  if (!modified) {
    return rawText.trim() || undefined;
  }

  const cleaned = outputParts
    .join("\n")
    .replace(/\n{3,}/gu, "\n\n")
    .trim();

  return cleaned || undefined;
}
