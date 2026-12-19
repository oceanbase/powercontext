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


import { createHash } from "node:crypto";
import type { OpenClawConfig } from "openclaw/plugin-sdk/plugin-entry";
import { asOptionalRecord } from "openclaw/plugin-sdk/string-coerce-runtime";
import { resolveTransport } from "./transport.js";

export type PowerContextConfig = {
  endpoint?: string;
  allowInsecureHttp: boolean;
  scopeId?: string;
  tokenEnv: string;
  caFile?: string;
  timeoutMs: number;
  prepareMaxBytes: number;
  contextAssembly?: Record<string, unknown>;
  autoRecall: boolean;
  autoCapture: boolean;
  capture?: { mode: "intent"; userMessages: boolean; agentReplies: boolean; toolResults: boolean };
  captureMaxChars: number;
  flushMaxCalls: number;
};

const DEFAULT_CONFIG: PowerContextConfig = {
  allowInsecureHttp: false,
  tokenEnv: "POWERCONTEXT_CLIENT_API_TOKEN",
  timeoutMs: 2500,
  prepareMaxBytes: 8000,
  autoRecall: true,
  autoCapture: true,
  captureMaxChars: 4000,
  flushMaxCalls: 4,
};

function readPluginConfig(config: OpenClawConfig | undefined, fallback: unknown): Record<string, unknown> {
  const plugins = asOptionalRecord(config?.plugins);
  const entries = asOptionalRecord(plugins?.entries);
  const entry = asOptionalRecord(entries?.["memory-powercontext"]);
  return asOptionalRecord(entry?.config) ?? asOptionalRecord(fallback) ?? {};
}

function boundedInteger(value: unknown, fallback: number, min: number, max: number): number {
  return typeof value === "number" && Number.isInteger(value)
    ? Math.min(max, Math.max(min, value))
    : fallback;
}

export function resolvePowerContextConfig(
  config: OpenClawConfig | undefined,
  fallback?: unknown,
  env: NodeJS.ProcessEnv = process.env,
): PowerContextConfig {
  const raw = readPluginConfig(config, fallback);
  const capture = asOptionalRecord(raw.capture);
  if (raw.capture !== undefined && (
    !capture || (capture.mode !== "auto" && capture.mode !== "intent") ||
    Object.keys(capture).some((key) => key !== "mode" && (
      !["userMessages", "agentReplies", "toolResults"].includes(key) || typeof capture[key] !== "boolean"
    ))
  )) {
    throw new Error("Invalid PowerContext capture settings");
  }
  const transport = resolveTransport("openclaw", env, raw.endpoint, raw.allowInsecureHttp);
  const endpoint = transport.baseUrl;
  const assembly = raw.contextAssembly;
  if (assembly !== undefined && (!assembly || typeof assembly !== "object" || Array.isArray(assembly))) {
    throw new Error("PowerContext contextAssembly must be an object");
  }
  const tokenEnv =
    typeof raw.tokenEnv === "string" && /^[A-Za-z_][A-Za-z0-9_]*$/u.test(raw.tokenEnv.trim())
      ? raw.tokenEnv.trim()
      : DEFAULT_CONFIG.tokenEnv;
  const scopeId = typeof raw.scopeId === "string" && raw.scopeId.trim() ? raw.scopeId.trim() : undefined;
  const caFile = typeof raw.caFile === "string" && raw.caFile.trim() ? raw.caFile.trim() : undefined;
  return {
    ...DEFAULT_CONFIG,
    allowInsecureHttp: transport.allowInsecureHttp,
    ...(endpoint ? { endpoint } : {}),
    ...(scopeId ? { scopeId } : {}),
    ...(caFile ? { caFile } : {}),
    tokenEnv,
    ...(assembly !== undefined ? { contextAssembly: structuredClone(assembly as Record<string, unknown>) } : {}),
    timeoutMs: boundedInteger(raw.timeoutMs, DEFAULT_CONFIG.timeoutMs, 250, 15000),
    prepareMaxBytes: boundedInteger(raw.prepareMaxBytes, DEFAULT_CONFIG.prepareMaxBytes, 512, 32768),
    autoRecall: raw.autoRecall !== false,
    autoCapture: raw.autoCapture !== false,
    ...(capture?.mode === "intent" ? {
      capture: {
        mode: "intent" as const,
        userMessages: capture.userMessages !== false,
        agentReplies: capture.agentReplies === true,
        toolResults: capture.toolResults === true,
      },
    } : {}),
    captureMaxChars: boundedInteger(raw.captureMaxChars, DEFAULT_CONFIG.captureMaxChars, 128, 20000),
    flushMaxCalls: boundedInteger(raw.flushMaxCalls, DEFAULT_CONFIG.flushMaxCalls, 1, 16),
  };
}

export function opaqueSessionId(sessionId: string | undefined, sessionKey: string | undefined): string | undefined {
  const value = (sessionId ?? sessionKey ?? "").trim();
  return value ? createHash("sha256").update(value).digest("hex") : undefined;
}
