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
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { PowerContextClient } from './client.ts'
import { registerCommands } from './commands.ts'
import { resolveConfig, type PluginConfig } from './config.ts'
import { createDiagnosticEmitter } from './diagnostics.ts'
import { PLUGIN_NAME } from './errors.ts'
import type { PluginRuntime } from './invoke.ts'
import { registerMcp, registerMcpPolicy, type McpScopeResolutionRequest } from './mcp.ts'
import { loadPeer } from './peers.ts'
import {
  POWERCONTEXT_SNAPSHOT_SECTION,
  SCOPE_ROUTING_SNAPSHOT_SECTION,
  pruneSupersededSnapshotsInPlace,
  runRecallPreStep,
  type PromptMessage,
} from './recall.ts'
import { SessionRecallState } from './recall-state.ts'
import { formatScopeRouting, resolveScopeId } from './scope.ts'
import {
  createGatewaySessions, GATEWAY_PROVIDER, registerGatewayRoute, removeGatewayRoute,
  type GatewayAgent, type GatewaySessions,
} from './gateway-route.ts'
import { registerGuidance } from './guidance.ts'
import { requireService } from './dsh-service.ts'
import { RuntimeStatus } from './status.ts'
import { registerCompanionMemory } from './companion-memory.ts'
import { registerStatusBridge } from './status-bridge.ts'
import { registerUpdateBridge } from './update-bridge.ts'

export const name = PLUGIN_NAME

export const inject = ['tools', 'agents', 'commands', 'skills', 'systemPrompt']

export interface Config extends PluginConfig {}

export const Config = {
  '~standard': {
    version: 1 as const,
    vendor: 'powercontext-dsh',
    validate(value: unknown) {
      try {
        const input = value && typeof value === 'object' ? value as PluginConfig : {}
        resolveConfig(input)
        // Keep original inputs so runtime resolution can identify defaults and overrides.
        return { value: input }
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error)
        return { issues: [{ message }] }
      }
    },
  },
}

type CreateUserMessage = (input: {
  content: Array<{ type: 'text'; text: string }>
  source: {
    kind: `plugin:${string}`; form: 'snapshot'
    sections: Array<{ name: string; text: string }>
  }
}) => unknown

function createRuntime(ctx: Context, config: PluginConfig): PluginRuntime {
  const resolved = resolveConfig(config)
  const client = new PowerContextClient({
    baseUrl: resolved.baseUrl,
    allowInsecureHttp: resolved.allowInsecureHttp,
    authorization: resolved.authorization,
    requestTimeoutMs: resolved.requestTimeoutMs,
  })
  const emitDiagnostic = createDiagnosticEmitter((line) => ctx.logger.warn(line))
  return {
    status: new RuntimeStatus(),
    client,
    config: resolved,
    resolveScope: (cwd, signal, allowDefault) => resolveScopeId(client, cwd, resolved.scopeId, signal, allowDefault),
    removeGatewayRoute: () => removeGatewayRoute(ctx as unknown as { get: (name: string) => unknown }),
    log: (event) => {
      const line = JSON.stringify({ component: 'powercontext.dsh', ...event })
      const quiet = event.outcome === 'ready' || event.outcome === 'ok' || event.outcome === 'empty'
      if (quiet) return ctx.logger.debug?.(line)
      return emitDiagnostic({ component: 'powercontext.dsh', ...event })
    },
  }
}

type SessionScopeResolver = (request: McpScopeResolutionRequest) => Promise<string | undefined>

function createSessionScopeResolver(runtime: PluginRuntime): {
  forPreStep: SessionScopeResolver
  forTool: SessionScopeResolver
  current: (sessionId: string, cwd: string | undefined) => string | undefined
  forSession: (sessionId: string) => string | undefined
} {
  const cache = new Map<string, { cwd?: string; scopeId: string }>()
  const keyFor = (sessionId: string | undefined, cwd: string | undefined) => (
    sessionId ? `session:${sessionId}` : `cwd:${cwd ?? ''}`
  )
  const resolve = async (request: McpScopeResolutionRequest, refresh: boolean): Promise<string | undefined> => {
    const key = keyFor(request.sessionId, request.cwd)
    const cached = cache.get(key)
    if (!refresh && cached && cached.cwd === request.cwd) return cached.scopeId
    // A failed refresh must not leave a previous turn's Scope available to MCP calls.
    cache.delete(key)
    const scopeId = await runtime.resolveScope(request.cwd, request.signal)
    if (scopeId) cache.set(key, { cwd: request.cwd, scopeId })
    return scopeId
  }
  return {
    forPreStep: request => resolve(request, true),
    forTool: request => resolve(request, false),
    // Reads what the session's latest resolution left, without contacting the Server.
    current: (sessionId, cwd) => {
      const cached = cache.get(keyFor(sessionId, cwd))
      return cached && cached.cwd === cwd ? cached.scopeId : undefined
    },
    // A model request names its session but not its directory; the pre-step of the same step resolved for it.
    forSession: sessionId => cache.get(keyFor(sessionId, undefined))?.scopeId,
  }
}

/** Runtime-context name of the Scope routing that the plugin contributes while prompt recall is off. */
const SCOPE_ROUTING_CONTEXT = 'powercontext:scope-routing'
// After DSH's operational contexts, which run from the working directory (100) to subagent delegation (120).
const SCOPE_ROUTING_ORDER = 130

/**
 * Behind a gateway, the latest user message that is not a standalone host reminder is the turn, so the Scope
 * routing cannot be a step message. DSH sends its runtime context as a reminder after the step's messages, and again
 * only when the context changes, so later prompts remain the last user message while it is unchanged. DSH refreshes
 * the context after the pre-step, which reads the Scope the pre-step has just resolved.
 */
function registerScopeRoutingContext(
  ctx: Context,
  currentScope: (sessionId: string, cwd: string | undefined) => string | undefined,
): void {
  const systemPrompt = requireService<{
    context: (context: {
      name: string; order: number; required: boolean; interpolate: boolean
      text: (context: { agent?: { session: { header: { id: string; cwd?: string } } } }) => string
    }) => unknown
  }>(ctx, 'systemPrompt')
  systemPrompt.context({
    name: SCOPE_ROUTING_CONTEXT,
    order: SCOPE_ROUTING_ORDER,
    // MCP Scope enforcement relies on the routing, so it stays when optional runtime context is off.
    required: true,
    // The routing contains JSON string literals, not prompt variables.
    interpolate: false,
    text: (context) => {
      const header = context.agent?.session.header
      // An assembly without an agent, an unresolved Scope and a failed refresh all leave no routing.
      const scopeId = header ? currentScope(header.id, header.cwd) : undefined
      return scopeId ? formatScopeRouting(scopeId, header?.cwd) : ''
    },
  })
}

function registerRecall(
  ctx: Context,
  runtime: PluginRuntime,
  createUserMessage: CreateUserMessage,
  resolveSessionScope: SessionScopeResolver,
  sessions: GatewaySessions | undefined,
): void {
  const recallState = new SessionRecallState()
  if (sessions) {
    // DSH resolves a step's tool set before its pre-step, so a new Agent is switched when it is created.
    ctx.on('agent/created', ((payload: {
      agent: GatewayAgent & { model?: { current(): { provider?: string } | undefined } }
    }) => {
      sessions.update(payload.agent, payload.agent.model?.current()?.provider === GATEWAY_PROVIDER)
    }) as never)
  }
  ctx.on('agent/pre-step', (async (payload: {
    agent: { session: { header: { id: string; cwd?: string }; messages?: unknown[] } } & GatewayAgent
    messages: PromptMessage[]
    turn: number
    signal: AbortSignal
    modelSelection?: { provider?: string }
  }, next: () => Promise<{ kind: string; messages?: unknown[] }>) => {
    // The model is selected per step, so one session can move between the gateway route and a direct provider.
    const onGateway = sessions !== undefined && payload.modelSelection?.provider === GATEWAY_PROVIDER
    sessions?.update(payload.agent, onGateway)
    return runRecallPreStep({
      messages: payload.messages,
      next,
      cwd: payload.agent.session.header.cwd,
      sessionId: payload.agent.session.header.id,
      turnId: String(payload.turn),
      signal: payload.signal,
      client: runtime.client,
      // The Scope is still resolved: the gateway is told which Scope the session uses.
      config: onGateway ? { ...runtime.config, promptRecall: false, capturePrompts: false } : runtime.config,
      resolveScope: (cwd, signal) => resolveSessionScope({
        sessionId: payload.agent.session.header.id,
        cwd,
        signal: signal ?? payload.signal,
      }),
      wrapContent: (text) => createUserMessage({
        content: [{ type: 'text', text }],
        source: {
          kind: `plugin:${PLUGIN_NAME}`, form: 'snapshot',
          sections: [{ name: POWERCONTEXT_SNAPSHOT_SECTION, text }],
        },
      }),
      wrapScope: (text) => createUserMessage({
        content: [{ type: 'text', text }],
        source: {
          kind: `plugin:${PLUGIN_NAME}`, form: 'snapshot',
          sections: [{ name: SCOPE_ROUTING_SNAPSHOT_SECTION, text }],
        },
      }),
      recallState,
      pruneSessionSnapshots: (supersededSections) => {
        const sessionMessages = payload.agent.session.messages
        if (Array.isArray(sessionMessages)) pruneSupersededSnapshotsInPlace(sessionMessages, supersededSections)
      },
      log: runtime.log,
      status: runtime.status,
    })
  }) as never)
}

/** The gateway prepares once per user message and captures turns per conversation named by this header. */
const CONVERSATION_HEADER = 'X-PowerContext-Conversation-ID'
// The gateway accepts 1-256 visible ASCII characters and ignores anything else.
const HEADER_VALUE = /^[\x21-\x7e]{1,256}$/
/** With the value `internal`, the gateway neither prepares, injects nor captures the request as a turn. */
const TURN_HEADER = 'X-PowerContext-Turn'

/** The Scope in which the gateway recalls and captures the request; without it the gateway uses its own default. */
const SCOPE_HEADER = 'X-PowerContext-Scope-ID'

/**
 * Name the gateway conversation on each model request of a session's agent loop. DSH marks its other model
 * requests, such as compaction, session titles and auto review, with a `purpose`; they are not turns of the
 * conversation, so they are marked internal instead. The hook is synchronous and must not throw.
 *
 * A request on the plugin's gateway route also names the Scope that the step's pre-step resolved. When that
 * resolution failed or found no Scope, the request is marked internal: the gateway forwards it without memory
 * rather than recalling from, or capturing into, its own default Scope.
 */
function registerGatewayHeaders(ctx: Context, options: {
  everyProvider: boolean
  routeScope?: (sessionId: string) => string | undefined
}): void {
  ctx.on('llm-pi-ai/request-headers', ((
    request: { sessionId?: unknown; purpose?: unknown; provider?: unknown },
    _headers: Headers,
    next: () => Headers,
  ) => {
    const result = next()
    const onRoute = options.routeScope !== undefined && request.provider === GATEWAY_PROVIDER
    if (!options.everyProvider && !onRoute) return result
    if (request.purpose !== undefined) {
      result.set(TURN_HEADER, 'internal')
      return result
    }
    const conversation = typeof request.sessionId === 'string' ? request.sessionId : undefined
    if (onRoute) {
      const scopeId = conversation === undefined ? undefined : options.routeScope?.(conversation)
      if (!scopeId || !HEADER_VALUE.test(scopeId)) {
        result.set(TURN_HEADER, 'internal')
        return result
      }
      result.set(SCOPE_HEADER, scopeId)
    }
    if (conversation !== undefined && HEADER_VALUE.test(conversation)) result.set(CONVERSATION_HEADER, conversation)
    return result
  }) as never)
}

function registerSkill(ctx: Context): void {
  const skills = requireService<{ register(skill: Record<string, unknown>): unknown }>(ctx, 'skills')
  const skillRoot = new URL('../skills/powercontext-project-context/', import.meta.url)
  const content = readFileSync(new URL('SKILL.md', skillRoot), 'utf8')
  skills.register({
    name: 'powercontext-project-context',
    description: 'PowerContext memory search/save, inventory, work handoff and candidate review (搜索记忆、记住、盘点、交接、审查候选). Use for explicit requests or missing project history; ordinary coding and current-context summaries need no Skill detour.',
    source: 'runtime',
    whenToUse: 'Use when continuing work across sessions, recalling prior decisions, preparing a handoff, or maintaining durable memory.',
    resourceBase: { kind: 'directory', path: fileURLToPath(skillRoot) },
    content,
  })
}

export async function apply(ctx: Context, config: Config): Promise<void> {
  const llmMod = await loadPeer<{ createUserMessage: CreateUserMessage }>('@deepseek-ai/dsh-llm')
  const runtime = createRuntime(ctx, config)
  const sessionScope = createSessionScopeResolver(runtime)
  registerMcpPolicy(ctx, sessionScope.forTool, runtime.config.authorization)
  registerSkill(ctx)
  const route = runtime.config.gateway
  const sessions = route
    ? createGatewaySessions(execute => (
        ctx as unknown as { effect(execute: () => () => void): () => unknown }
      ).effect(execute))
    : undefined
  registerGuidance(ctx, route ? GATEWAY_PROVIDER : undefined)
  registerRecall(ctx, runtime, llmMod.createUserMessage, sessionScope.forPreStep, sessions)
  // With prompt recall off, every provider is taken to be a gateway: the gateway headers go to all of them and
  // the Scope routing moves from the step's messages to the runtime context. With recall on, a provider that DSH
  // calls directly must not receive the headers, so they go only to the plugin's own gateway route.
  const routeScope = route ? sessionScope.forSession : undefined
  if (!runtime.config.promptRecall) {
    registerGatewayHeaders(ctx, { everyProvider: true, routeScope })
    registerScopeRoutingContext(ctx, sessionScope.current)
  } else if (route) {
    registerGatewayHeaders(ctx, { everyProvider: false, routeScope })
  }
  if (route) registerGatewayRoute(ctx, route, runtime.log)
  registerCommands(ctx, runtime)
  // Its content carries a prepared-context block, which a gateway rejects unless the gateway injected it.
  if (runtime.config.promptRecall) registerCompanionMemory(ctx, runtime, sessions?.onGateway)
  registerStatusBridge(ctx, runtime)
  registerUpdateBridge(ctx, runtime)
  await registerMcp(ctx, runtime.config)
}

export { COMPANION_MEMORY_SERVICE, COMPANION_MEMORY_PROTOCOL } from './companion-memory.ts'
export type { CompanionMemoryRequest, CompanionMemoryResult, CompanionMemoryService } from './companion-memory.ts'
