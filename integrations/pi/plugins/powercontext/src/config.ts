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

import { homedir } from 'node:os'
import { isAbsolute, join } from 'node:path'
import { resolveTransport, storedAuthorization } from './transport.ts'

export interface ResolvedConfig {
  contextAssembly?: Record<string, unknown>
  baseUrl: string
  allowInsecureHttp: boolean
  scopeId: string | undefined
  authorization: string | undefined
  capturePrompts: boolean
  /** Prepare context for each prompt and add it to the system prompt; off when the gateway injects context. */
  promptRecall: boolean
  /** The Pi provider that routes model requests through the gateway; only it receives the workspace Scope header. */
  gatewayProvider?: string
  requestTimeoutMs: number
  generationTimeoutMs?: number
  httpBudgetMs: number
  maxBytes: number
  flushOnCapture: boolean
  flushMaxCalls: number
  /** Ask for interactive confirmation before each explicit durable write. */
  confirmDurableWrites: boolean
  /** Where failure diagnostics go: `off`, `stderr`, or a file path to append JSON lines to. */
  diagnostics: string
}

const DEFAULTS: ResolvedConfig = {
  baseUrl: 'http://127.0.0.1:8000',
  allowInsecureHttp: false,
  scopeId: undefined,
  authorization: undefined,
  capturePrompts: true,
  promptRecall: true,
  gatewayProvider: undefined,
  requestTimeoutMs: 3000,
  generationTimeoutMs: 30_000,
  httpBudgetMs: 6000,
  maxBytes: 8000,
  flushOnCapture: false,
  flushMaxCalls: 4,
  confirmDurableWrites: true,
  diagnostics: 'off',
}

function envString(env: NodeJS.ProcessEnv, name: string): string | undefined {
  const value = env[name]?.trim()
  return value || undefined
}

function contextAssembly(raw: string | undefined): Record<string, unknown> | undefined {
  if (raw === undefined) return undefined
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    throw new Error('PowerContext context assembly must be a JSON object')
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('PowerContext context assembly must be a JSON object')
  }
  return value as Record<string, unknown>
}

function envBoolean(env: NodeJS.ProcessEnv, name: string): boolean | undefined {
  const value = envString(env, name)?.toLowerCase()
  if (!value) return undefined
  if (['1', 'true', 'yes', 'on'].includes(value)) return true
  if (['0', 'false', 'no', 'off'].includes(value)) return false
  throw new Error(`${name} must be a boolean`)
}

function envInteger(
  env: NodeJS.ProcessEnv,
  name: string,
  defaultValue: number,
  minimum: number,
  maximum: number,
): number {
  const raw = envString(env, name)
  if (!raw) return defaultValue
  const value = Number(raw)
  if (!Number.isInteger(value) || value < minimum || value > maximum) {
    throw new Error(`${name} must be an integer between ${minimum} and ${maximum}`)
  }
  return value
}

export function resolveConfig(env: NodeJS.ProcessEnv = process.env): ResolvedConfig {
  const transport = resolveTransport('pi', env, undefined, undefined, DEFAULTS.baseUrl)
  const requestTimeoutMs = envInteger(env, 'POWERCONTEXT_PI_REQUEST_TIMEOUT_MS', DEFAULTS.requestTimeoutMs, 50, 30_000)
  const generationTimeoutMs = envInteger(
    env, 'POWERCONTEXT_PI_GENERATION_TIMEOUT_MS', DEFAULTS.generationTimeoutMs ?? 30_000, 1_000, 120_000,
  )
  const httpBudgetMs = envInteger(env, 'POWERCONTEXT_PI_HTTP_BUDGET_MS', DEFAULTS.httpBudgetMs, 100, 60_000)
  if (requestTimeoutMs > httpBudgetMs) {
    throw new Error('POWERCONTEXT_PI_REQUEST_TIMEOUT_MS must not exceed POWERCONTEXT_PI_HTTP_BUDGET_MS')
  }
  return {
    contextAssembly: contextAssembly(envString(env, 'POWERCONTEXT_PI_CONTEXT_ASSEMBLY')),
    baseUrl: transport.baseUrl!,
    allowInsecureHttp: transport.allowInsecureHttp,
    scopeId: envString(env, 'POWERCONTEXT_PI_SCOPE_ID'),
    authorization: envString(env, 'POWERCONTEXT_PI_AUTHORIZATION') ?? storedAuthorization('pi', env, transport.baseUrl!),
    capturePrompts: envBoolean(env, 'POWERCONTEXT_PI_CAPTURE_PROMPTS') ?? DEFAULTS.capturePrompts,
    promptRecall: envBoolean(env, 'POWERCONTEXT_PI_PROMPT_RECALL') ?? DEFAULTS.promptRecall,
    gatewayProvider: envString(env, 'POWERCONTEXT_PI_GATEWAY_PROVIDER'),
    requestTimeoutMs,
    generationTimeoutMs,
    httpBudgetMs,
    maxBytes: envInteger(env, 'POWERCONTEXT_PI_MAX_BYTES', DEFAULTS.maxBytes, 512, 32_768),
    flushOnCapture: envBoolean(env, 'POWERCONTEXT_PI_FLUSH_ON_CAPTURE') ?? DEFAULTS.flushOnCapture,
    flushMaxCalls: envInteger(env, 'POWERCONTEXT_PI_FLUSH_MAX_CALLS', DEFAULTS.flushMaxCalls, 1, 16),
    confirmDurableWrites: envBoolean(env, 'POWERCONTEXT_PI_CONFIRM_DURABLE_WRITES') ?? DEFAULTS.confirmDurableWrites,
    diagnostics: diagnosticsSink(envString(env, 'POWERCONTEXT_PI_DIAGNOSTICS'), env),
  }
}

function diagnosticsSink(raw: string | undefined, env: NodeJS.ProcessEnv): string {
  if (raw === undefined) return DEFAULTS.diagnostics
  const token = raw.trim().toLowerCase()
  if (token === 'off' || token === 'stderr') return token
  const path = raw.trim()
  if (path.startsWith('~/')) return join(envString(env, 'HOME') ?? homedir(), path.slice(2))
  // Only an unambiguous file path becomes a file sink. Anything else (a typo such as
  // `STDER`, a bare relative name) stays silent instead of creating a stray file in cwd.
  if (isAbsolute(path)) return path
  return DEFAULTS.diagnostics
}
