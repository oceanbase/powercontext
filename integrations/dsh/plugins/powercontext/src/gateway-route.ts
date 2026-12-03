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

import type { Context } from '@deepseek-ai/cordis'

/** The provider route whose model requests go through the PowerContext gateway. */
export const GATEWAY_PROVIDER = 'powercontext-gateway'
/** Profile entry of DSH's built-in adapter; its `providers` map declares gateway routes. */
const PI_AI_ENTRY = 'llm-pi-ai'
const MCP_TOOL_PREFIX = 'mcp__powercontext__'

export interface GatewayRouteConfig {
  /** Gateway API root, for example `http://127.0.0.1:8787/gateway/v1`. */
  baseUrl: string
  api?: 'openai-responses' | 'openai-completions'
  /** Name of the credential DSH sends as the bearer token; never the key itself. */
  apiKeyEnv?: string
  models: ReadonlyArray<{ id: string; contextWindow?: number; maxTokens?: number }>
}

function envText(env: NodeJS.ProcessEnv, name: string): string | undefined {
  const value = env[name]?.trim()
  return value ? value : undefined
}

export function resolveGatewayRoute(
  configured: GatewayRouteConfig | undefined,
  env: NodeJS.ProcessEnv = process.env,
): GatewayRouteConfig | undefined {
  const baseUrl = envText(env, 'POWERCONTEXT_DSH_GATEWAY_URL') ?? configured?.baseUrl?.trim()
  if (!baseUrl) return undefined
  let url: URL | undefined
  try { url = new URL(baseUrl) } catch { url = undefined }
  if (!url || (url.protocol !== 'http:' && url.protocol !== 'https:')) {
    throw new Error('gateway.baseUrl must be an http or https URL')
  }
  const api = envText(env, 'POWERCONTEXT_DSH_GATEWAY_API') ?? configured?.api ?? 'openai-responses'
  if (api !== 'openai-responses' && api !== 'openai-completions') {
    throw new Error('gateway.api must be openai-responses or openai-completions')
  }
  const named = envText(env, 'POWERCONTEXT_DSH_GATEWAY_MODELS')
  const models = named
    ? named.split(',').map(id => ({ id: id.trim() })).filter(model => model.id)
    : (configured?.models ?? []).filter(model => typeof model?.id === 'string' && model.id.trim())
  if (models.length === 0) throw new Error('gateway.models must name at least one model')
  return {
    baseUrl,
    api,
    apiKeyEnv: envText(env, 'POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV') ?? configured?.apiKeyEnv,
    models,
  }
}

/** The provider declaration that DSH's built-in adapter reads for the route. */
export function gatewayProviderProfile(route: GatewayRouteConfig): Record<string, unknown> {
  return {
    displayName: 'PowerContext gateway',
    api: route.api,
    baseURL: route.baseUrl,
    ...route.apiKeyEnv ? { apiKeyEnv: route.apiKeyEnv } : {},
    models: route.models.map(model => ({ ...model })),
    // DSH omits `strict` for a hand-declared Responses provider, and the Responses API then applies strict
    // mode to tool schemas that do not satisfy it.
    ...route.api === 'openai-responses' ? { compat: { supportsStrictMode: true } } : {},
  }
}

type Settings = {
  update(ns: string, patch: object): Promise<void>
  mutate?(ns: string, ops: ReadonlyArray<{ op: 'unset'; path: readonly string[] }>): Promise<void>
}

/**
 * Declare the gateway as a provider route of the built-in adapter, so the model selector offers its models.
 * The settings service merges the route into the profile's own layer and keeps the user's other routes.
 * A host without that service, such as a headless profile, keeps whatever its patch declares.
 */
export function registerGatewayRoute(
  ctx: Context,
  route: GatewayRouteConfig,
  log: (event: Record<string, unknown>) => void,
): void {
  const inject = (ctx as unknown as {
    inject(services: string[], callback: (child: { settings: Settings }) => void): void
  }).inject.bind(ctx)
  inject(['settings'], (child) => {
    child.settings.update(PI_AI_ENTRY, { providers: { [GATEWAY_PROVIDER]: gatewayProviderProfile(route) } }).then(
      () => log({ event: 'gateway_route', outcome: 'ok' }),
      (error: unknown) => log({
        event: 'gateway_route', outcome: 'failed', message: error instanceof Error ? error.message : String(error),
      }),
    )
  })
}

/**
 * Remove the route from the profile. DSH has no hook that runs when a plugin is removed, so the route would
 * otherwise stay in the model selector. Returns false when the host has no settings service to edit.
 */
export async function removeGatewayRoute(ctx: { get: (name: string) => unknown }): Promise<boolean> {
  const settings = ctx.get('settings') as Settings | undefined
  if (typeof settings?.mutate !== 'function') return false
  await settings.mutate(PI_AI_ENTRY, [{ op: 'unset', path: ['providers', GATEWAY_PROVIDER] }])
  return true
}

type AgentTools = {
  definitions(): ReadonlyArray<{ name: string }>
  restrict(filter: { deny: ReadonlySet<string> }): () => void
}
export type GatewayAgent = { session: { header: { id: string } }; ctx?: { tools?: AgentTools } }

export interface GatewaySessions {
  /** Record the route of the Agent's current model and show or hide the PowerContext MCP tools to match. */
  update(agent: GatewayAgent, onGateway: boolean): void
  /** Whether the session's latest model request goes through the gateway route. */
  onGateway(sessionId: string): boolean
}

/** Sessions are remembered up to this count; an evicted session is treated as direct until its next step. */
const MAX_TRACKED_SESSIONS = 1024

/**
 * Track which sessions run on the gateway route. The gateway recalls and captures by itself, so the plugin's own
 * memory paths stand down for those sessions; the MCP tools are hidden because they address a memory the gateway
 * already maintains.
 *
 * A restriction belongs to the Agent's own context and outlives the plugin instance that placed it. `effect`
 * registers each one with the plugin's lifecycle, so disposing the plugin, as a configuration reload does,
 * restores the tools of every Agent that is still alive.
 */
export function createGatewaySessions(effect: (execute: () => () => void) => () => unknown): GatewaySessions {
  const routed = new Set<string>()
  const hidden = new WeakMap<object, () => unknown>()
  return {
    update(agent, onGateway) {
      const sessionId = agent.session.header.id
      routed.delete(sessionId)
      if (onGateway) {
        routed.add(sessionId)
        if (routed.size > MAX_TRACKED_SESSIONS) routed.delete(routed.values().next().value as string)
      }
      hidden.get(agent)?.()
      hidden.delete(agent)
      const tools = agent.ctx?.tools
      if (!onGateway || !tools) return
      // Tools registered later, such as after an MCP reconnect, are picked up on the next step.
      const names = tools.definitions().map(definition => definition.name).filter(name => name.startsWith(MCP_TOOL_PREFIX))
      if (names.length > 0) hidden.set(agent, effect(() => tools.restrict({ deny: new Set(names) })))
    },
    onGateway: sessionId => routed.has(sessionId),
  }
}
