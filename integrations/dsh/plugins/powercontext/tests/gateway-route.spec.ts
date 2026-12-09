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
import { afterEach, describe, expect, it, vi } from 'vitest'
import { apply, COMPANION_MEMORY_SERVICE, type CompanionMemoryService } from '../src/index.ts'
import type { PluginConfig } from '../src/config.ts'
import { handlePcCommand } from '../src/commands.ts'
import {
  GATEWAY_PROVIDER, removeGatewayRoute, resolveGatewayRoute, UNAUTHENTICATED_KEY_ENV,
} from '../src/gateway-route.ts'
import type { PluginRuntime } from '../src/invoke.ts'
import { GUIDANCE } from '../src/guidance.ts'
import type { PreStepDecision, PromptMessage } from '../src/recall.ts'

const peers = vi.hoisted(() => ({ createUserMessage: vi.fn((input: unknown) => input) }))
vi.mock('../src/mcp-transport.ts', () => ({ protectMcpEndpoint: async (_ctx: unknown, endpoint: string) => endpoint }))
vi.mock('../src/peers.ts', () => ({
  loadPeer: async (name: string) => name === '@deepseek-ai/dsh-llm' ? peers : { apply: async () => undefined },
}))

const SCOPE = '/v1/scope-bindings/resolve'
const PREPARE = '/v1/context/prepare'
const CAPTURE = '/v1/sources/content'
const TEXT = 'Use UTF-8.'
const GATEWAY_URL = 'http://127.0.0.1:8787/gateway/v1'
const ROUTE = { baseUrl: GATEWAY_URL, apiKeyEnv: 'GATEWAY_KEY', models: [{ id: 'approved-model' }] }
const userMessage: PromptMessage = { content: [{ type: 'text', text: 'Continue the API work.' }], source: { kind: 'user' } }
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status })

function server(path: string) {
  if (path === SCOPE) return response({ scope_id: 'scope-test' })
  if (path === PREPARE) {
    return response({
      schema: 'powercontext.prepared-context.v1', status: 'ready', content: TEXT, content_bytes: Buffer.byteLength(TEXT),
    })
  }
  if (path === CAPTURE) return response({ status: 'accepted', position: 1 }, 202)
  return response({ current_cursor: 1 })
}

type Agent = {
  session: { header: { id: string; cwd?: string } }
  model: { current: () => { provider: string } }
  ctx: { tools: { definitions: () => Array<{ name: string }>; restrict: (filter: { deny: ReadonlySet<string> }) => () => void } }
  denied: () => string[]
}

function agent(id: string, provider: string): Agent {
  const filters = new Set<{ deny: ReadonlySet<string> }>()
  return {
    session: { header: { id, cwd: '/work/project' } },
    model: { current: () => ({ provider }) },
    ctx: {
      tools: {
        definitions: () => [{ name: 'read_file' }, { name: 'mcp__powercontext__search_memory' }],
        restrict: (filter) => {
          filters.add(filter)
          return () => { filters.delete(filter) }
        },
      },
    },
    denied: () => [...filters].flatMap(filter => [...filter.deny]),
  }
}

async function fixture(
  config: PluginConfig = { gateway: ROUTE },
  handler: (path: string) => Promise<Response> | Response = server,
  host: { profileModels?: unknown[]; credentials?: Map<string, string> } = {},
) {
  const requests: string[] = []
  const listeners = new Map<string, (...args: never[]) => unknown>()
  const provided = new Map<string, unknown>()
  const settings: Array<{ ns: string; patch: unknown }> = []
  const logger = { warn: vi.fn(), debug: vi.fn() }
  const sections: Array<{ name: string; text: string | ((context: unknown) => string) }> = []
  const sessions = new Map<string, { header: { cwd?: string } }>()
  // Effects still registered with the plugin; disposing the plugin runs them, as Cordis does on a reload.
  const effects = new Set<() => void>()
  const registry = {
    register: () => () => {},
    section: (section: (typeof sections)[number]) => {
      sections.push(section)
      return () => {}
    },
    context: () => () => {},
    get: (id: string) => sessions.get(id),
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    requests.push(path)
    return handler(path)
  }))
  await apply({
    tools: registry,
    get: () => registry,
    on: (name: string, listener: (...args: never[]) => unknown) => { listeners.set(name, listener) },
    inject: (services: string[], callback: (child: unknown) => void) => {
      if (services.includes('settings')) {
        callback({
          settings: {
            update: async (ns: string, patch: unknown) => { settings.push({ ns, patch }) },
            describe: () => [{
              ns: 'llm-pi-ai',
              value: { providers: { [GATEWAY_PROVIDER]: { models: host.profileModels ?? [] } } },
            }],
          },
        })
      }
      const store = host.credentials
      if (services.includes('credentials') && store) {
        callback({
          credentials: {
            resolve: async (name: string) => store.has(name) ? { value: store.get(name) } : undefined,
            set: async (name: string, value: string) => { store.set(name, value) },
          },
        })
      }
    },
    provide: (name: string, service: unknown) => provided.set(name, service),
    effect: (execute: () => () => void) => {
      const dispose = execute()
      const registered = () => {
        if (effects.delete(registered)) dispose()
      }
      effects.add(registered)
      return registered
    },
    logger,
  } as unknown as Context, { baseUrl: 'http://127.0.0.1:8765', timeoutMs: 1000, requestTimeoutMs: 200, ...config })
  const step = (target: Agent, provider = target.model.current().provider, messages = [userMessage]) => {
    sessions.set(target.session.header.id, target.session)
    const hook = listeners.get('agent/pre-step') as unknown as (
      payload: unknown, next: () => Promise<PreStepDecision>,
    ) => Promise<PreStepDecision>
    return hook({
      agent: target, messages, turn: 1, signal: new AbortController().signal,
      modelSelection: { provider },
    }, async () => ({ kind: 'enter', messages }))
  }
  // An MCP call of the session, whose policy resolves the Scope for the call's working directory.
  const search = (target: Agent, cwd = target.session.header.cwd) => (
    listeners.get('tools/pre-execute') as unknown as (payload: unknown, next: () => Promise<unknown>) => Promise<unknown>
  )({
    name: 'mcp__powercontext__search_memory',
    arguments: { scope_id: 'scope-test', query: 'Aurora' },
    signal: new AbortController().signal,
    agent: { session: { header: { id: target.session.header.id, cwd } } },
  }, async () => ({ kind: 'allow' }))
  const created = (target: Agent) => (listeners.get('agent/created') as unknown as (payload: unknown) => void)({ agent: target })
  const headers = (request: Record<string, unknown>) => {
    const base = new Headers()
    const hook = listeners.get('llm-pi-ai/request-headers') as unknown as (
      request: unknown, headers: Headers, next: () => Headers,
    ) => Headers
    return Object.fromEntries(hook(Object.freeze(request), base, () => base))
  }
  const guidance = (provider: string) => {
    const text = sections.find(section => section.name === 'tool:powercontext')!.text
    return typeof text === 'string' ? text : text({ modelSelection: { provider } })
  }
  const disposePlugin = () => { for (const dispose of [...effects]) dispose() }
  const diagnostics = () => logger.warn.mock.calls.map(([line]) => JSON.parse(line as string))
    .filter(({ event }) => event === 'gateway_scope')
  return { requests, settings, listeners, provided, step, search, created, headers, guidance, disposePlugin, diagnostics }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('gateway route configuration', () => {
  it('is absent unless a gateway address is configured', () => {
    expect(resolveGatewayRoute(undefined, {})).toBeUndefined()
  })

  it('lets the environment replace the configured route', () => {
    expect(resolveGatewayRoute(ROUTE, {
      POWERCONTEXT_DSH_GATEWAY_URL: 'http://127.0.0.1:9000/gateway/v1',
      POWERCONTEXT_DSH_GATEWAY_API: 'openai-completions',
      POWERCONTEXT_DSH_GATEWAY_MODELS: 'first, second',
      POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV: 'OTHER_KEY',
    })).toEqual({
      baseUrl: 'http://127.0.0.1:9000/gateway/v1',
      api: 'openai-completions',
      apiKeyEnv: 'OTHER_KEY',
      models: [{ id: 'first' }, { id: 'second' }],
    })
  })

  it('reads model limits from a JSON list in the environment', () => {
    expect(resolveGatewayRoute(undefined, {
      POWERCONTEXT_DSH_GATEWAY_URL: GATEWAY_URL,
      POWERCONTEXT_DSH_GATEWAY_MODELS: '[{"id":"first","contextWindow":1047576,"maxTokens":32768},{"id":"second"}]',
    })?.models).toEqual([{ id: 'first', contextWindow: 1047576, maxTokens: 32768 }, { id: 'second' }])
  })

  it('keeps the configured limits of a model that the environment names by id', () => {
    const configured = { ...ROUTE, models: [{ id: 'first', maxTokens: 32768 }, { id: 'unused', maxTokens: 1 }] }
    expect(resolveGatewayRoute(configured, { POWERCONTEXT_DSH_GATEWAY_MODELS: 'first,second' })?.models)
      .toEqual([{ id: 'first', maxTokens: 32768 }, { id: 'second' }])
  })

  it.each([
    ['a model limit that is not a positive integer', { ...ROUTE, models: [{ id: 'first', maxTokens: 0 }] }, /maxTokens/],
    ['an address that is not a URL', { ...ROUTE, baseUrl: 'gateway' }, /gateway\.baseUrl/],
    ['an unknown protocol', { ...ROUTE, api: 'anthropic' as never }, /gateway\.api/],
    ['no model', { ...ROUTE, models: [] }, /gateway\.models/],
  ])('rejects %s', (_, route, message) => {
    expect(() => resolveGatewayRoute(route, {})).toThrow(message)
  })

  it('registers no route and keeps the plugin paths unchanged without a gateway address', async () => {
    const { settings, listeners, step, requests, guidance } = await fixture({})
    await step(agent('session-a', GATEWAY_PROVIDER))
    expect(settings).toEqual([])
    expect(listeners.has('agent/created')).toBe(false)
    expect(listeners.has('llm-pi-ai/request-headers')).toBe(false)
    expect(requests).toContain(PREPARE)
    expect(guidance(GATEWAY_PROVIDER)).toBe(GUIDANCE)
  })
})

describe('gateway model route', () => {
  it('declares the route as a provider of the built-in adapter', async () => {
    const { settings } = await fixture()
    expect(settings).toEqual([{
      ns: 'llm-pi-ai',
      patch: {
        providers: {
          [GATEWAY_PROVIDER]: {
            displayName: 'PowerContext gateway',
            api: 'openai-responses',
            baseURL: GATEWAY_URL,
            apiKeyEnv: 'GATEWAY_KEY',
            models: [{ id: 'approved-model' }],
            compat: { supportsStrictMode: true },
          },
        },
      },
    }])
  })

  it('keeps a model limit the profile already holds unless the route configures its own', async () => {
    const gateway = { ...ROUTE, models: [{ id: 'kept' }, { id: 'configured', maxTokens: 8000 }, { id: 'new' }] }
    const { settings } = await fixture({ gateway }, server, {
      profileModels: [
        { id: 'kept', contextWindow: 400000, maxTokens: 32768 },
        { id: 'configured', maxTokens: 128000 },
        { id: 'dropped', maxTokens: 4096 },
      ],
    })
    const route = (settings[0].patch as { providers: Record<string, { models: unknown }> }).providers[GATEWAY_PROVIDER]
    expect(route.models).toEqual([
      { id: 'kept', contextWindow: 400000, maxTokens: 32768 },
      { id: 'configured', maxTokens: 8000 },
      { id: 'new' },
    ])
  })

  it('gives a gateway without a key the placeholder credential that the adapter requires', async () => {
    const credentials = new Map<string, string>()
    const { settings } = await fixture({ gateway: { baseUrl: GATEWAY_URL, models: ROUTE.models } }, server, { credentials })
    const route = (settings[0].patch as { providers: Record<string, { apiKeyEnv: string }> }).providers[GATEWAY_PROVIDER]
    expect(route.apiKeyEnv).toBe(UNAUTHENTICATED_KEY_ENV)
    await vi.waitFor(() => expect(credentials.get(UNAUTHENTICATED_KEY_ENV)).toBeTruthy())
  })

  it('leaves the credential store alone when the gateway key is configured', async () => {
    const credentials = new Map<string, string>()
    await fixture({ gateway: ROUTE }, server, { credentials })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(credentials.size).toBe(0)
  })

  it('leaves recall and capture to the gateway for a session on the route', async () => {
    const { step, requests } = await fixture()
    const decision = await step(agent('session-a', GATEWAY_PROVIDER))
    // The prompt stays the last user message, which the gateway treats as the turn.
    expect(decision).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(requests).toEqual([SCOPE])
  })

  it('keeps recall and capture for a session on another provider', async () => {
    const { step, requests } = await fixture()
    const decision = await step(agent('session-b', 'deepseek'))
    expect(requests).toEqual(expect.arrayContaining([SCOPE, PREPARE, CAPTURE]))
    // The recalled context is appended after the prompt.
    expect((decision as { messages?: unknown[] }).messages?.length).toBeGreaterThan(1)
  })

  it('names the session Scope and conversation on route requests only', async () => {
    const { step, headers } = await fixture()
    await step(agent('session-a', GATEWAY_PROVIDER))
    expect(headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })).toEqual({
      'x-powercontext-scope-id': 'scope-test',
      'x-powercontext-conversation-id': 'session-a',
    })
    expect(headers({ provider: 'deepseek', sessionId: 'session-a' })).toEqual({})
    // Core checks the session's internal requests in the session's Scope too.
    expect(headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a', purpose: 'compaction' })).toEqual({
      'x-powercontext-scope-id': 'scope-test',
      'x-powercontext-turn': 'internal',
    })
  })

  it.each([
    ['fails', () => response({ error: { message: 'unavailable' } }, 503)],
    ['finds no Scope', () => response({})],
  ])('keeps a route request out of memory when Scope resolution %s', async (_, scope) => {
    let resolve: () => Response = () => response({ scope_id: 'scope-test' })
    const { step, headers } = await fixture({ gateway: ROUTE }, path => path === SCOPE ? resolve() : server(path))
    const target = agent('session-a', GATEWAY_PROVIDER)
    await step(target)
    resolve = scope
    await step(target)
    // The Scope of the earlier step is not reused, and the gateway's own default Scope is not reached.
    expect(headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })).toEqual({ 'x-powercontext-turn': 'internal' })
  })

  describe('keeps the pre-step\'s Scope for the rest of the prompt', () => {
    const scopeHeader = (h: Awaited<ReturnType<typeof fixture>>) => (
      h.headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })['x-powercontext-scope-id']
    )

    it('when an MCP call resolves the Scope after the pre-step failed', async () => {
      let resolutions = 0
      const h = await fixture({ gateway: ROUTE }, path => path === SCOPE && resolutions++ === 0
        ? response({ error: { message: 'unavailable' } }, 503)
        : server(path))
      const target = agent('session-a', GATEWAY_PROVIDER)
      await h.step(target)
      await h.search(target)
      expect(h.requests.filter(path => path === SCOPE)).toHaveLength(2)
      expect(h.headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })).toEqual({
        'x-powercontext-turn': 'internal',
      })
    })

    it('across the agent loop\'s later steps, which bring no new messages', async () => {
      const h = await fixture()
      const target = agent('session-a', GATEWAY_PROVIDER)
      await h.step(target)
      await h.step(target, GATEWAY_PROVIDER, [])
      expect(h.requests.filter(path => path === SCOPE)).toHaveLength(1)
      expect(scopeHeader(h)).toBe('scope-test')
    })

    it.each([
      ['resolves another Scope', () => response({ scope_id: 'scope-other' })],
      ['fails to resolve', () => response({ error: { message: 'unavailable' } }, 503)],
    ])('when an MCP call from another cwd %s', async (_, later) => {
      let resolutions = 0
      const h = await fixture({ gateway: ROUTE }, path => path === SCOPE && resolutions++ > 0 ? later() : server(path))
      const target = agent('session-a', GATEWAY_PROVIDER)
      await h.step(target)
      await h.search(target, '/work/other')
      expect(h.requests.filter(path => path === SCOPE)).toHaveLength(2)
      expect(scopeHeader(h)).toBe('scope-test')
    })
  })

  it('marks route requests internal and reports once per prompt for a Scope ID the header cannot carry', async () => {
    const h = await fixture({ gateway: ROUTE }, path => path === SCOPE ? response({ scope_id: 'team,alpha' }) : server(path))
    const target = agent('session-a', GATEWAY_PROVIDER)
    await h.step(target)
    expect(h.headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })).toEqual({ 'x-powercontext-turn': 'internal' })
    expect(h.headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a', purpose: 'compaction' })).toEqual({
      'x-powercontext-turn': 'internal',
    })
    expect(h.diagnostics()).toEqual([{
      component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_id_unsupported',
    }])
  })

  it('marks a route request internal when its session has not resolved a Scope', async () => {
    const { headers } = await fixture()
    expect(headers({ provider: GATEWAY_PROVIDER, sessionId: 'unknown' })).toEqual({ 'x-powercontext-turn': 'internal' })
    expect(headers({ provider: GATEWAY_PROVIDER })).toEqual({ 'x-powercontext-turn': 'internal' })
  })

  it('hides the MCP tools from an Agent on the route and restores them when it leaves', async () => {
    const { created, step } = await fixture()
    const target = agent('session-a', GATEWAY_PROVIDER)
    created(target)
    expect(target.denied()).toEqual(['mcp__powercontext__search_memory'])
    await step(target)
    expect(target.denied()).toEqual(['mcp__powercontext__search_memory'])
    await step(target, 'deepseek')
    expect(target.denied()).toEqual([])
    const direct = agent('session-b', 'deepseek')
    created(direct)
    expect(direct.denied()).toEqual([])
  })

  it('restores the MCP tools of a live Agent when the plugin is disposed', async () => {
    const { created, disposePlugin } = await fixture()
    const target = agent('session-a', GATEWAY_PROVIDER)
    created(target)
    expect(target.denied()).toEqual(['mcp__powercontext__search_memory'])
    // A configuration reload disposes this instance; the Agent and its context stay.
    disposePlugin()
    expect(target.denied()).toEqual([])
    // The reloaded instance then sees the Agent on a direct provider and has nothing left to lift.
    const reloaded = await fixture()
    await reloaded.step(target, 'deepseek')
    expect(target.denied()).toEqual([])
  })

  it('omits the tool guidance from the system prompt of a route step', async () => {
    const { guidance } = await fixture()
    expect(guidance(GATEWAY_PROVIDER)).toBe('')
    expect(guidance('deepseek')).toBe(GUIDANCE)
  })

  it('serves companion memory only to sessions off the route', async () => {
    const { step, provided } = await fixture()
    const companion = provided.get(COMPANION_MEMORY_SERVICE) as CompanionMemoryService
    const target = agent('session-a', GATEWAY_PROVIDER)
    await step(target)
    await expect(companion.prepare({ sessionId: 'session-a', query: 'API' })).resolves.toEqual({
      status: 'unavailable', reason: 'connection-unavailable',
    })
    await step(target, 'deepseek')
    await expect(companion.prepare({ sessionId: 'session-a', query: 'API' })).resolves.toMatchObject({
      status: 'ready', content: TEXT,
    })
  })

  it('sends the Scope on route requests when the user has turned recall off for every provider', async () => {
    const { step, headers } = await fixture({ gateway: ROUTE, promptRecall: false })
    await step(agent('session-a', GATEWAY_PROVIDER))
    expect(headers({ provider: GATEWAY_PROVIDER, sessionId: 'session-a' })).toEqual({
      'x-powercontext-scope-id': 'scope-test',
      'x-powercontext-conversation-id': 'session-a',
    })
    expect(headers({ provider: 'other-gateway', sessionId: 'session-a' })).toEqual({
      'x-powercontext-conversation-id': 'session-a',
    })
  })
})

describe('/pc route remove', () => {
  const runtime = (removeRoute?: () => Promise<boolean>) => ({ removeGatewayRoute: removeRoute }) as unknown as PluginRuntime

  it('unsets only the gateway provider in the profile', async () => {
    const mutate = vi.fn(async () => {})
    await expect(removeGatewayRoute({ get: () => ({ update: async () => {}, mutate }) })).resolves.toBe(true)
    expect(mutate).toHaveBeenCalledWith('llm-pi-ai', [{ op: 'unset', path: ['providers', GATEWAY_PROVIDER] }])
  })

  it('reports success once the route is removed', async () => {
    const result = await handlePcCommand('route remove', runtime(async () => true))
    expect(result.kind).toBe('success')
    expect(result.text).toContain(GATEWAY_PROVIDER)
  })

  it.each([
    ['the host has no settings service', async () => removeGatewayRoute({ get: () => undefined })],
    ['the profile cannot be written', async () => { throw new Error('read-only profile') }],
  ])('reports an error when %s', async (_, removeRoute) => {
    const result = await handlePcCommand('route remove', runtime(removeRoute))
    expect(result.kind).toBe('error')
    expect(result.text).not.toContain('read-only profile')
  })

  it('rejects other route subcommands', async () => {
    const removeRoute = vi.fn(async () => true)
    expect(await handlePcCommand('route add', runtime(removeRoute))).toEqual({ kind: 'error', text: 'Usage: /pc route remove' })
    expect(removeRoute).not.toHaveBeenCalled()
  })
})
