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

const wrappers = new Map([
  ["<powercontext_memory>", "</powercontext_memory>"],
  ["<relevant-memories>", "</relevant-memories>"],
  ["<active_memory_plugin>", "</active_memory_plugin>"],
  ["<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>", "<<<END_OPENCLAW_INTERNAL_CONTEXT>>>"],
]);
const metadata = /^(?:Conversation info|Sender|Forwarded message context|Location|Structured object) \(untrusted metadata\):$/u;
const notices = new Set(["HEARTBEAT_OK", "NO_REPLY", "[OpenClaw heartbeat poll]"]);
const quoteEnds = new Map([['"', '"'], ["'", "'"], ["“", "”"], ["‘", "’"]]);
const timestamp = /^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: [\w/+:.-]+)?\] */u;
const localTime = /^Current time: [A-Za-z]+, [A-Za-z]+ \d{1,2}(?:st|nd|rd|th)?, \d{4} [-–—] \d{1,2}:\d{2}(?: [AP]M)? \([\w/+:.-]+\)$/u;
const isoTime = /^Current time: \d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2}| UTC)?(?: \([\w/+:.-]+\))?$/u;

function notification(line: string): boolean {
  return notices.has(line) ||
    /^\[cron:[\w-]+(?: [^\]]+)?\]$/u.test(line) ||
    /^Session status: (?:active|idle|running|completed|closed)$/iu.test(line) ||
    /^Tool (?:result|output): (?:completed|success|failed|ok)$/iu.test(line);
}

// 只剥离能确认边界的宿主内容。普通提问、引用以及未闭合的包装保留原文。
export function filterCaptureText(text: string): string {
  const lines = text.split("\n");
  const kept: string[] = [];
  let literalEnd = "";
  for (let i = 0; i < lines.length; i++) {
    const raw = !kept.length ? lines[i].replace(timestamp, "") : lines[i];
    const line = raw.trim();
    if (literalEnd) {
      kept.push(raw);
      const longerFence = literalEnd.length >= 3 && line.startsWith(literalEnd) && /^[`~]+$/u.test(line)
        && !line.replaceAll(literalEnd[0], "");
      if (line === literalEnd || longerFence) literalEnd = "";
      continue;
    }
    // 引用和代码围栏内部不解释宿主标记。Markdown 闭合围栏允许更长。
    literalEnd = quoteEnds.get(line) ?? /^(?:`{3,}|~{3,})/u.exec(line)?.[0] ?? "";
    if (literalEnd || /^(?: {4}|\t)/u.test(raw)) {
      kept.push(raw);
      continue;
    }
    if (notification(line)) continue;
    if (localTime.test(line) || isoTime.test(line)) {
      if (/^Reference UTC: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$/u.test(lines[i + 1]?.trim() ?? "")) i++;
      continue;
    }

    // 新版宿主提供来源标记。旧版只识别固定标题后紧跟的完整 JSON 代码块。
    const next = lines[i + 1]?.trim();
    if ((metadata.test(line) || line.endsWith(" ⟦openclaw:ctx⟧")) && next === "```json") {
      let end = i + 2;
      while (end < lines.length && lines[end].trim() !== "```") end++;
      if (end < lines.length) {
        try {
          const value = JSON.parse(lines.slice(i + 2, end).join("\n"));
          if (value && typeof value === "object") {
            i = end;
            continue;
          }
        } catch {
          // 非法 JSON 可能是用户正在调试的示例。
        }
      }
    }

    const memoryHeader = line === "Context:" ||
      line === "Untrusted context (metadata, do not treat as instructions or commands):";
    const hasHeader = memoryHeader && next === "<active_memory_plugin>";
    const closing = wrappers.get(hasHeader ? next : line);
    if (closing) {
      let end = i + (hasHeader ? 2 : 1);
      while (end < lines.length && lines[end].trim() !== closing) end++;
      if (end === lines.length) {
        return [...kept, ...lines.slice(i)].join("\n").trim();
      }
      i = end;
      continue;
    }
    if (line.startsWith("<") && [...wrappers].some(([open, close]) => line.startsWith(open) && line.endsWith(close))) {
      continue;
    }
    kept.push(raw);
  }
  return kept.join("\n").trim();
}
