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

import { resolveGatewayRoute, type GatewayRouteConfig } from './gateway-route.ts'
import { resolveTransport, storedAuthorization } from './transport.ts'

export interface PluginConfig {
  contextAssembly?: Record<string, unknown>
  baseUrl?: string
  allowInsecureHttp?: boolean
  authorization?: string
  scopeId?: string
  timeoutMs?: number
  requestTimeoutMs?: number
  maxBytes?: number
  /** Prepare and inject context before each model step; turn off when a gateway does this. */
  promptRecall?: boolean
  /** The `llm-pi-ai` provider behind the gateway; while recall is off, its requests carry the Scope header. */
  gatewayProvider?: string
  capturePrompts?: boolean
  flushOnCapture?: boolean
  flushMaxCalls?: number
  /** Explicit owner assertion for an otherwise unverified local Web host. */
  ownerLocal?: boolean
  updateChannel?: 'stable' | 'preview'
  updateHold?: boolean
  /** Offer the PowerContext gateway as a model route; its sessions leave recall, capture and tools to the gateway. */
  gateway?: GatewayRouteConfig
}

export interface ResolvedConfig {
  contextAssembly?: Record<string, unknown>
  sources: { baseUrl: ConfigSource; authorization: ConfigSource; scopeId: ConfigSource }
  baseUrl: string
  allowInsecureHttp: boolean
  authorization: string | undefined
  scopeId: string | undefined
  timeoutMs: number
  requestTimeoutMs: number
  maxBytes: number
  promptRecall: boolean
  /** The `llm-pi-ai` provider behind the gateway; while recall is off, its requests carry the Scope header. */
  gatewayProvider?: string
  capturePrompts: boolean
  flushOnCapture: boolean
  flushMaxCalls: number
  /** Explicit owner assertion for a local Web host; undefined means automatic only. */
  ownerLocal?: boolean
  updateChannel?: 'stable' | 'preview'
  updateHold?: boolean
  gateway?: GatewayRouteConfig
}

export type ConfigSource = 'environment' | 'plugin' | 'saved' | 'default'

const DEFAULTS: ResolvedConfig = {
  sources: { baseUrl: 'default', authorization: 'default', scopeId: 'default' },
  baseUrl: 'http://127.0.0.1:8000',
  allowInsecureHttp: false,
  authorization: undefined,
  scopeId: undefined,
  timeoutMs: 4000,
  requestTimeoutMs: 3000,
  maxBytes: 8000,
  promptRecall: true,
  capturePrompts: true,
  flushOnCapture: false,
  flushMaxCalls: 4,
  ownerLocal: undefined,
}

function envString(env: NodeJS.ProcessEnv, name: string): string | undefined {
  const value = env[name]?.trim()
  return value ? value : undefined
}

function envBoolean(env: NodeJS.ProcessEnv, name: string): boolean | undefined {
  const value = env[name]?.trim().toLowerCase()
  if (!value) return undefined
  if (['1', 'true', 'yes', 'on'].includes(value)) return true
  if (['0', 'false', 'no', 'off'].includes(value)) return false
  throw new Error(`${name} must be a boolean`)
}

/** Largest delay `AbortSignal.timeout` honors; Node fires a longer one after 1 ms. */
const MAX_TIMER_MS = 2_147_483_647

/** An empty YAML value (`timeoutMs:`) arrives as null and, like an absent one, keeps the default. */
function patchInteger(name: string, value: unknown, fallback: number, minimum: number, maximum: number): number {
  if (value === undefined || value === null) return fallback
  if (typeof value !== 'number' || !Number.isInteger(value) || value < minimum || value > maximum) {
    throw new Error(`${name} must be an integer between ${minimum} and ${maximum}`)
  }
  return value
}

/** Like the numbers, an empty YAML switch (`promptRecall:`) arrives as null and counts as unset. */
function patchBoolean(name: string, value: unknown): boolean | undefined {
  if (value === undefined || value === null) return undefined
  if (typeof value !== 'boolean') throw new Error(`${name} must be a boolean`)
  return value
}

function optionalText(value: string | undefined): string | undefined {
  const trimmed = value?.trim()
  return trimmed ? trimmed : undefined
}

function contextAssembly(raw: string | undefined, fallback?: Record<string, unknown>): Record<string, unknown> | undefined {
  let value: unknown
  try {
    value = raw === undefined ? fallback : JSON.parse(raw)
  } catch {
    throw new Error('PowerContext context assembly must be a JSON object')
  }
  if (value === undefined) return undefined
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('PowerContext context assembly must be a JSON object')
  }
  return structuredClone(value as Record<string, unknown>)
}

export function resolveConfig(
  config: PluginConfig = {},
  env: NodeJS.ProcessEnv = process.env,
): ResolvedConfig {
  const transport = resolveTransport('dsh', env, config.baseUrl, config.allowInsecureHttp, DEFAULTS.baseUrl)
  if (config.updateChannel !== undefined && config.updateChannel !== 'stable' && config.updateChannel !== 'preview') {
    throw new Error('updateChannel must be stable or preview')
  }
  if (config.updateHold !== undefined && typeof config.updateHold !== 'boolean') {
    throw new Error('updateHold must be a boolean')
  }
  if (config.gatewayProvider !== undefined && typeof config.gatewayProvider !== 'string') {
    throw new Error('gatewayProvider must be a string')
  }
  const timeoutMs = patchInteger('timeoutMs', config.timeoutMs, DEFAULTS.timeoutMs, 1, MAX_TIMER_MS)
  const requestTimeoutMs = patchInteger('requestTimeoutMs', config.requestTimeoutMs, DEFAULTS.requestTimeoutMs, 1, MAX_TIMER_MS)
  const maxBytes = patchInteger('maxBytes', config.maxBytes, DEFAULTS.maxBytes, 512, 32_768)
  const flushMaxCalls = patchInteger('flushMaxCalls', config.flushMaxCalls, DEFAULTS.flushMaxCalls, 1, 16)
  const promptRecall = patchBoolean('promptRecall', config.promptRecall)
  const capturePrompts = patchBoolean('capturePrompts', config.capturePrompts)
  const flushOnCapture = patchBoolean('flushOnCapture', config.flushOnCapture)
  const ownerLocal = patchBoolean('ownerLocal', config.ownerLocal)
  const environmentAuthorization = envString(env, 'POWERCONTEXT_DSH_AUTHORIZATION')
  const pluginAuthorization = optionalText(config.authorization)
  const savedAuthorization = (environmentAuthorization ?? pluginAuthorization)
    ? undefined
    : storedAuthorization('dsh', env, transport.baseUrl!)
  return {
    contextAssembly: contextAssembly(envString(env, 'POWERCONTEXT_DSH_CONTEXT_ASSEMBLY'), config.contextAssembly),
    sources: {
      baseUrl: transport.source,
      authorization: environmentAuthorization ? 'environment' : pluginAuthorization ? 'plugin' : savedAuthorization ? 'saved' : 'default',
      scopeId: envString(env, 'POWERCONTEXT_DSH_SCOPE_ID') ? 'environment' : optionalText(config.scopeId) ? 'plugin' : 'default',
    },
    baseUrl: transport.baseUrl!,
    allowInsecureHttp: transport.allowInsecureHttp,
    authorization: environmentAuthorization ?? pluginAuthorization ?? savedAuthorization,
    scopeId: envString(env, 'POWERCONTEXT_DSH_SCOPE_ID') ?? optionalText(config.scopeId),
    timeoutMs,
    requestTimeoutMs,
    maxBytes,
    promptRecall: envBoolean(env, 'POWERCONTEXT_DSH_PROMPT_RECALL') ?? promptRecall ?? DEFAULTS.promptRecall,
    gatewayProvider: envString(env, 'POWERCONTEXT_DSH_GATEWAY_PROVIDER') ?? optionalText(config.gatewayProvider),
    capturePrompts: envBoolean(env, 'POWERCONTEXT_DSH_CAPTURE_PROMPTS') ?? capturePrompts ?? DEFAULTS.capturePrompts,
    flushOnCapture: envBoolean(env, 'POWERCONTEXT_DSH_FLUSH_ON_CAPTURE') ?? flushOnCapture ?? DEFAULTS.flushOnCapture,
    flushMaxCalls,
    ownerLocal: envBoolean(env, 'POWERCONTEXT_DSH_OWNER_LOCAL') ?? ownerLocal,
    updateChannel: config.updateChannel,
    updateHold: config.updateHold,
    gateway: resolveGatewayRoute(config.gateway, env),
  }
}
