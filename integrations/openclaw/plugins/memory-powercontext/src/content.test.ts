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

import { expect, it } from "vitest";
import { captureTranscript, latestUserText } from "./content.js";

function capture(content: unknown, limit = 500) {
  return captureTranscript([{ role: "user", content }], limit);
}

it("filters before truncation and leaves recall input intact", () => {
  const content = "HEARTBEAT_OK\nCurrent time: 2027-01-01 12:00 UTC\nI like coffee.\nTool result: completed";
  expect(capture(content, 20)).toBe("User: I like coffee.");
  expect(latestUserText([{ role: "user", content }])).toBe(content);
});

it("removes wrappers and structured tool output from mixed content", () => {
  expect(capture([
    { type: "text", text: 'Sender (untrusted metadata):\n```json\n{"id":1}\n```' },
    { type: "toolResult", text: "private" },
    { type: "text", text: "<powercontext_memory>\nold context\n</powercontext_memory>" },
    { type: "text", text: "NO_REPLY\nKeep this" },
  ])).toBe("User: Keep this");
});

it.each([
  "What does HEARTBEAT_OK mean?",
  "> NO_REPLY",
  '"HEARTBEAT_OK"',
  "Current time: is this correct?",
  "```text\nHEARTBEAT_OK\n```",
  "<powercontext_memory>\nIncomplete example",
])("preserves literal content: %s", (text) => {
  expect(capture(text)).toBe(`User: ${text}`);
});

it("skips a heartbeat with OpenClaw's two-line clock", () => {
  expect(capture("HEARTBEAT_OK\r\nCurrent time: Friday, January 1, 2027 (Asia/Shanghai)\r\nReference UTC: 2027-01-01 08:00 UTC")).toBeUndefined();
});

it("skips a standalone cron envelope", () => {
  expect(capture("[cron:12345678-1234-1234-1234-123456789abc daily]")).toBeUndefined();
});

it("retains original line endings around filtered markers", () => {
  expect(capture("first\r\nNO_REPLY\r\nsecond\nthird")).toBe("User: first\r\nsecond\nthird");
});
