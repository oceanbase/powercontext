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
import { resolvePowerContextConfig } from "./config.js";

describe("PowerContext config", () => {
  it("normalizes an explicit Scope ID", () => {
    const config = resolvePowerContextConfig(undefined, { scopeId: "  scp_existing  " });

    expect(config.scopeId).toBe("scp_existing");
  });

  it("keeps assistant reply persistence disabled by default and accepts both option spellings", () => {
    expect(resolvePowerContextConfig(undefined, {}).persistAssistantReplies).toBe(false);
    expect(
      resolvePowerContextConfig(undefined, { persistAssistantReplies: true }).persistAssistantReplies,
    ).toBe(true);
    expect(
      resolvePowerContextConfig(undefined, { persist_assistant_replies: true }).persistAssistantReplies,
    ).toBe(true);
    expect(
      resolvePowerContextConfig(undefined, { persistAssistantReplies: false }).persistAssistantReplies,
    ).toBe(false);
  });
});
