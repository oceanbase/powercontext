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

const UNTRUSTED_METADATA_HEADER_RE =
  /^(?:Conversation info|Sender|Replied message|Forwarded message|Thread starter|Inbound context)\s+\(untrusted metadata\):$/i;

const INJECTED_MEMORY_BLOCK_RES = [
  /<powercontext_memory>[\s\S]*?<\/powercontext_memory>/giu,
  /<relevant-memories>[\s\S]*?<\/relevant-memories>/giu,
  /<memory_context>[\s\S]*?<\/memory_context>/giu,
];

const STANDALONE_MARKER_RE = /^(?:HEARTBEAT_OK|NO_REPLY)$/;

const OPERATIONAL_LINE_RES = [
  /^Current time:\s+\S/i,
  /^Session status:\s+\S/i,
  /^Tool result:\s+\S/i,
  /^Tool call:\s+\S/i,
  /^Read HEARTBEAT\.md if it exists\b/i,
  /^\[cron:[^\]]+\]\s+\S/i,
  /^System:\s*\[[^\]]+\]\s+\S/,
  /^\[System(?: Message)?\]:\s+\S/i,
  /^Cron (?:job|notification):\s+\S/i,
  /^Heartbeat (?:check|notification|status):\s+\S/i,
  /^\[(?:openclaw|memory-powercontext)\]\s+(?:runtime|plugin|diagnostic)\b/i,
];

const FENCE_OPEN_RE = /^(`{3,}|~{3,})/;

function looksLikeQuestion(trimmedLine: string): boolean {
  return trimmedLine.endsWith("?") || trimmedLine.endsWith("？");
}

function isStandaloneOperationalLine(trimmedLine: string): boolean {
  if (!trimmedLine) {
    return false;
  }
  if (STANDALONE_MARKER_RE.test(trimmedLine)) {
    return true;
  }
  if (looksLikeQuestion(trimmedLine)) {
    return false;
  }
  return OPERATIONAL_LINE_RES.some((pattern) => pattern.test(trimmedLine));
}

function stripInjectedMemoryBlocksOutsideFences(text: string): { text: string; changed: boolean } {
  // Split around Markdown fenced code blocks so quoted examples inside ```...``` stay intact.
  const lines = text.split(/\r?\n/);
  const segments: Array<{ fenced: boolean; lines: string[] }> = [];
  let fenceChar = "";
  let fenceLength = 0;

  for (const line of lines) {
    const trimmed = line.trimStart();
    if (!fenceChar) {
      const match = FENCE_OPEN_RE.exec(trimmed);
      if (match) {
        fenceChar = match[1][0];
        fenceLength = match[1].length;
        segments.push({ fenced: true, lines: [line] });
        continue;
      }
      const last = segments.at(-1);
      if (last && !last.fenced) {
        last.lines.push(line);
      } else {
        segments.push({ fenced: false, lines: [line] });
      }
    } else {
      segments.at(-1)!.lines.push(line);
      const closeRe = new RegExp(`^${fenceChar}{${fenceLength},}\\s*$`);
      if (closeRe.test(trimmed)) {
        fenceChar = "";
        fenceLength = 0;
      }
    }
  }

  let changed = false;
  const cleanedSegments = segments.map((segment) => {
    const joined = segment.lines.join("\n");
    if (segment.fenced) {
      return joined;
    }
    let cleaned = joined;
    for (const pattern of INJECTED_MEMORY_BLOCK_RES) {
      const next = cleaned.replace(pattern, "");
      if (next !== cleaned) {
        changed = true;
        cleaned = next;
      }
    }
    return cleaned;
  });
  return changed ? { text: cleanedSegments.join("\n"), changed: true } : { text, changed: false };
}

/**
 * Conservatively strip OpenClaw operational wrappers and standalone status/heartbeat
 * lines before capture. Quoted markers, fenced code examples, and genuine questions
 * mentioning those tokens are preserved unchanged.
 */
export function filterOpenClawCaptureText(rawText: string): string | undefined {
  const stripped = stripInjectedMemoryBlocksOutsideFences(rawText);
  const lines = stripped.text.split(/\r?\n/);
  const kept: string[] = [];

  let changed = stripped.changed;
  let fenceChar = "";
  let fenceLength = 0;
  let skippingMetadataFence = false;
  let awaitingMetadataFence = false;

  for (const line of lines) {
    const trimmed = line.trim();

    if (skippingMetadataFence) {
      const closeRe = new RegExp(`^${fenceChar}{${fenceLength},}\\s*$`);
      if (closeRe.test(trimmed)) {
        skippingMetadataFence = false;
        fenceChar = "";
        fenceLength = 0;
      }
      continue;
    }

    if (awaitingMetadataFence) {
      if (!trimmed) {
        continue;
      }
      const match = FENCE_OPEN_RE.exec(trimmed);
      if (match) {
        awaitingMetadataFence = false;
        skippingMetadataFence = true;
        fenceChar = match[1][0];
        fenceLength = match[1].length;
        continue;
      }
      awaitingMetadataFence = false;
    }

    if (!fenceChar) {
      if (UNTRUSTED_METADATA_HEADER_RE.test(trimmed)) {
        awaitingMetadataFence = true;
        changed = true;
        continue;
      }
      const match = FENCE_OPEN_RE.exec(line.trimStart());
      if (match) {
        fenceChar = match[1][0];
        fenceLength = match[1].length;
        kept.push(line);
        continue;
      }
      if (isStandaloneOperationalLine(trimmed)) {
        changed = true;
        continue;
      }
      kept.push(line);
    } else {
      kept.push(line);
      const closeRe = new RegExp(`^${fenceChar}{${fenceLength},}\\s*$`);
      if (closeRe.test(line.trimStart())) {
        fenceChar = "";
        fenceLength = 0;
      }
    }
  }

  if (!changed) {
    return rawText.trim() || undefined;
  }

  // Trim leading/trailing blank lines and collapse runs of 3+ blank lines left by removed blocks.
  const normalized = kept.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  return normalized || undefined;
}
