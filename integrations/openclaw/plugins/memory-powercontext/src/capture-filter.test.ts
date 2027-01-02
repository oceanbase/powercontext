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

import { describe, expect, it } from "vitest";
import { captureTranscript } from "./content.js";

function capture(content: unknown) {
  return captureTranscript([{ role: "user", content }], 4000);
}

describe("automatic Source content", () => {
  it.each([
    "HEARTBEAT_OK", "NO_REPLY", "[OpenClaw heartbeat poll]", "[cron:job-1 Check mailbox]",
    "Session status: idle", "Tool result: completed",
    "Current time: 2026-08-01 08:30 UTC", "Current time: 2026-08-01T08:30:00Z",
    "Current time: Saturday, August 1st, 2026 - 8:30 AM (Asia/Shanghai)\nReference UTC: 2026-08-01 00:30 UTC",
    'Sender (untrusted metadata):\n```json\n{"id":2}\n```',
    'Conversation info: ⟦openclaw:ctx⟧\n```json\n{"id":3}\n```',
    "<powercontext_memory>Previously retrieved</powercontext_memory>",
    "<relevant-memories>\nOld context\n</relevant-memories>",
    "Context:\n<active_memory_plugin>\nOld context\n</active_memory_plugin>",
    "<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>\nDiagnostic\n<<<END_OPENCLAW_INTERNAL_CONTEXT>>>",
  ])("recognizes complete host content in %s", (wrapper) => {
    expect(capture(wrapper)).toBeUndefined();
    expect(capture([wrapper, "Keep this.", wrapper].join("\n"))).toBe("User: Keep this.");
  });

  it.each([
    "Translate “start\nHEARTBEAT_OK\nend”", "Translate 'start\nNO_REPLY\nend'",
    "    HEARTBEAT_OK", "\tNO_REPLY", "    HEARTBEAT_OK\n    NO_REPLY",
    "# PowerContext historical context\nBEGIN_POWERCONTEXT_PREPARED_TEXT_V1\n>     Unclosed",
    "Why does it return HEARTBEAT_OK?", 'The docs say "NO_REPLY".', "Use `HEARTBEAT_OK` here.",
    "> NO_REPLY\n> HEARTBEAT_OK", "Current time: what timezone do you use?",
    "Example:\n\n    HEARTBEAT_OK\n    NO_REPLY", "“\nHEARTBEAT_OK\n”", '"\nNO_REPLY\n"',
    "Session status: our release is on track.", "Tool result: compare these reports.",
    "Sender (untrusted metadata):\n```json\ninvalid JSON\n```",
    "Sender:\n```json\n{}\n```", "<powercontext_memory>\nUnclosed example",
    "```text\r\nHEARTBEAT_OK\r\nNO_REPLY\r\n```",
    "~~~~\n~~~\nHEARTBEAT_OK\n~~~~", "Why?\n```\n<powercontext_memory>\nx\n</powercontext_memory>\n```",
  ])("preserves literal and uncertain text in %s", (input) => {
    expect(capture(input)).toBe("User: " + input);
  });

  it("stops literal protection when a quote or inline example ends", () => {
    for (const text of [
      "It’s a token.", "I don't use it.", 'He said "hello".', "```HEARTBEAT_OK``` is a token.",
      "Translate ‘don't\nNO_REPLY\nend’", 'Translate "begin\nNO_REPLY\nend"',
    ]) {
      expect(capture(text + "\nHEARTBEAT_OK")).toBe("User: " + text);
    }
  });

  it("keeps user text between two inline memory blocks on the same line", () => {
    const first = "<powercontext_memory>Old A</powercontext_memory>";
    const second = "<powercontext_memory>Old B</powercontext_memory>";
    expect(capture(first + " Remember this deadline. " + second)).toBe("User: Remember this deadline.");
    expect(capture(first + second)).toBeUndefined();
    const question = 'Explain "' + second + '".';
    expect(capture(first + " " + question + " " + second)).toBe("User: " + question);
    expect(capture(first + " " + second + " " + first)).toBeUndefined();
    expect(capture("Explain " + first + " and " + second)).toBe("User: Explain " + first + " and " + second);
  });

  it("checks the whole text before removing wrappers or limiting length", () => {
    const before = "a".repeat(150);
    const messages = [{ role: "user", content: before + "\n<powercontext_memory>\nprivate-value\n</powercontext_memory>" }];
    expect(captureTranscript(messages, 128, "private-value")).toBeUndefined();
    expect(captureTranscript(messages, 128)).toBe("User: " + "a".repeat(122));
    expect(capture("HEARTBEAT_OK\n<powercontext_memory>\npassword=example\n</powercontext_memory>\nHello")).toBeUndefined();
  });

  it("recognizes a leading host timestamp without changing the rest of the sentence", () => {
    expect(capture("[Sat 2026-08-01 08:30 UTC] <powercontext_memory>\nHidden\n</powercontext_memory>")).toBeUndefined();
    expect(capture("[Sat 2026-08-01 08:30 UTC] I only drink unsweetened coffee.")).toBe("User: I only drink unsweetened coffee.");
  });
});
