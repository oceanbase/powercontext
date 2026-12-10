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
import { existsSync } from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { apply, COMPANION_MEMORY_SERVICE, Config } from '../src/index.ts'
import type { PluginConfig } from '../src/config.ts'
import type { PreStepDecision, PromptMessage } from '../src/recall.ts'
import { formatScopeRouting } from '../src/scope.ts'
import { shippedConfig } from './shipped-config.ts'

const peers = vi.hoisted(() => ({ createUserMessage: vi.fn((input: unknown) => input) }))
vi.mock('../src/mcp-transport.ts', () => ({ protectMcpEndpoint: async (_ctx: unknown, endpoint: string) => endpoint }))

vi.mock('../src/peers.ts', () => ({
  loadPeer: async (name: string) => name === '@deepseek-ai/dsh-llm'
    ? peers
    : { apply: async () => undefined },
}))

const SCOPE = '/v1/scope-bindings/resolve'
const PREPARE = '/v1/context/prepare'
const CAPTURE = '/v1/sources/content'
const FLUSH = '/v1/memory/flush'
const TEXT = 'Use UTF-8. 保留原始引用 [memory:example@1].'
const PRIVATE = 'sensitive-fixture-marker'
const userMessage: PromptMessage = { content: [{ type: 'text', text: 'Continue the API work.' }], source: { kind: 'user' } }
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status })
const failure = (status: number, code?: unknown) => response({ error: { code, message: PRIVATE } }, status)
const ready = () => response({
  schema: 'powercontext.prepared-context.v1', status: 'ready', content: TEXT, content_bytes: Buffer.byteLength(TEXT),
})
const waitForAbort = (signal: AbortSignal) => new Promise<Response>((_resolve, reject) => {
  if (signal.aborted) reject(signal.reason)
  else signal.addEventListener('abort', () => reject(signal.reason), { once: true })
})

async function fixture(
  handler: (path: string, init: RequestInit) => Promise<Response> | Response = () => ready(),
  config: PluginConfig = {},
) {
  const requests: Array<{ path: string; body: Record<string, unknown> }> = []
  const logger = { warn: vi.fn(), debug: vi.fn() }
  type Hook = (payload: unknown, next: () => Promise<PreStepDecision>) => Promise<PreStepDecision>
  let hook: Hook | undefined
  type ToolDecision = { kind: 'allow' } | { kind: 'deny'; reason: string } | { kind: 'ask'; reason?: string }
  type ToolHook = (payload: unknown, next: () => Promise<ToolDecision>) => Promise<ToolDecision>
  let toolHook: ToolHook | undefined
  type HeaderHook = (request: unknown, headers: Headers, next: () => Headers) => Headers
  let headerHook: HeaderHook | undefined
  const registered: Array<Record<string, unknown>> = []
  const provided = new Map<string, unknown>()
  type RuntimeContext = { name: string; required?: boolean; interpolate?: boolean; text: (context: unknown) => string }
  const contexts: RuntimeContext[] = []
  const registry = {
    register: (definition: Record<string, unknown>) => {
      registered.push(definition)
      return () => {}
    },
    section: () => () => {},
    context: (context: RuntimeContext) => {
      contexts.push(context)
      return () => {}
    },
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname
    requests.push({ path, body: JSON.parse(String(init.body ?? '{}')) })
    return handler(path, init)
  }))
  await apply({
    tools: registry,
    get: () => registry,
    on: (name: string, listener: Hook & ToolHook & HeaderHook) => {
      if (name === 'agent/pre-step') hook = listener
      if (name === 'tools/pre-execute') toolHook = listener
      if (name === 'llm-pi-ai/request-headers') headerHook = listener
    },
    provide: (name: string, service: unknown) => provided.set(name, service),
    effect: () => {},
    logger,
  } as unknown as Context, {
    baseUrl: 'http://127.0.0.1:8765',
    timeoutMs: 1000,
    requestTimeoutMs: 200,
    ...config,
  })
  if (!hook) throw new Error('automatic hook was not registered')
  const run = (options: {
    signal?: AbortSignal; next?: () => Promise<PreStepDecision>; messages?: PromptMessage[]; cwd?: string
  } = {}) => {
    const messages = options.messages ?? [userMessage]
    return hook!({
      agent: { session: { header: { id: 'test-session', cwd: options.cwd } } },
      messages,
      turn: 1,
      signal: options.signal ?? new AbortController().signal,
    }, options.next ?? (async () => ({ kind: 'enter', messages })))
  }
  if (!toolHook) throw new Error('MCP policy hook was not registered')
  const search = (options: { cwd?: string } = {}) => toolHook!({
    name: 'mcp__powercontext__search_memory',
    arguments: { scope_id: 'scope-test', query: 'Aurora' },
    signal: new AbortController().signal,
    agent: { session: { header: { id: 'test-session', cwd: options.cwd } } },
  }, async () => ({ kind: 'allow' }))
  // Mirrors how llm-pi-ai runs the waterfall: the route's headers in, the final request headers out.
  const providerHeaders = headerHook && ((request: Record<string, unknown>) => {
    const headers = new Headers({ 'x-route': 'configured' })
    return Object.fromEntries(headerHook!(Object.freeze(request), headers, () => headers))
  })
  // Mirrors how DSH refreshes runtime context for an agent's step; a bare assembly has no agent.
  const scopeRoutingContext = contexts.find(({ name }) => name === 'powercontext:scope-routing')
  const scopeRouting = scopeRoutingContext && ((options: { cwd?: string; sessionId?: string } | null = {}) => (
    scopeRoutingContext.text(options === null ? {} : {
      agent: { session: { header: { id: options.sessionId ?? 'test-session', cwd: options.cwd } } },
    })
  ))
  return {
    run,
    search,
    scopeRoutingContext,
    scopeRouting,
    providerHeaders,
    requests,
    logger,
    registered,
    provided,
    diagnostics: () => logger.warn.mock.calls.map(([line]) => JSON.parse(line)),
  }
}

function successfulRequest(path: string) {
  if (path === SCOPE) return response({ scope_id: 'scope-test' })
  if (path === PREPARE) return ready()
  if (path === CAPTURE) return response({ status: 'accepted', position: 1 }, 202)
  return response({ current_cursor: 1 })
}

function messageInSection(messages: unknown[] | undefined, sectionName: string) {
  const message = messages?.find((candidate) => {
    if (!candidate || typeof candidate !== 'object') return false
    const source = (candidate as { source?: unknown }).source
    if (!source || typeof source !== 'object') return false
    const sections = (source as { sections?: unknown }).sections
    return Array.isArray(sections) && sections.some((section) => (
      section && typeof section === 'object' && (section as { name?: unknown }).name === sectionName
    ))
  })
  expect(message).toBeDefined()
  return message as { content: Array<{ text: string }>; source: unknown }
}

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  peers.createUserMessage.mockReset().mockImplementation((input: unknown) => input)
})

describe('registered automatic path', () => {
  it('registers the packaged Skill with its installed resource directory', async () => {
    const h = await fixture(successfulRequest)
    const skill = h.registered.find(definition => definition.name === 'powercontext-project-context')
    expect(skill).toMatchObject({
      name: 'powercontext-project-context',
      source: 'runtime',
      whenToUse: expect.stringContaining('continuing work across sessions'),
      resourceBase: { kind: 'directory' },
    })
    const resourceBase = skill?.resourceBase as { kind: string; path: string }
    expect(resourceBase.kind).toBe('directory')
    expect(existsSync(resourceBase.path)).toBe(true)
    expect(existsSync(`${resourceBase.path}/references/host.md`)).toBe(true)
    expect(existsSync(`${resourceBase.path}/references/scope-memory.md`)).toBe(true)
  })

  it('reports missing binding targets with repair guidance and stops automatic Scope work', async () => {
    const h = await fixture(() => response({
      error: { code: 'scope_binding_target_missing', message: PRIVATE, details: { scope_id: PRIVATE } },
    }, 409))
    const result = await h.run({ cwd: '/workspace' })
    expect(result).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(h.requests.map(request => request.path)).toEqual([SCOPE])
    const diagnostics = h.diagnostics()
    expect(diagnostics).toEqual([expect.objectContaining({
      event: 'scope_resolve', outcome: 'invalid_response', http_status: 409,
      error_code: 'scope_binding_target_missing',
    })])
    expect(diagnostics[0].recovery).toContain('An operator must investigate the data loss')
    expect(diagnostics[0].recovery).toContain('restore the original Scope or explicitly repair the binding')
    expect(diagnostics[0].recovery).toContain('Do not automatically create a replacement Scope')
    expect(diagnostics[0].recovery).not.toContain('retry')
    expect(JSON.stringify(diagnostics)).not.toContain(PRIVATE)
  })

  it('resolves a no-workspace MCP call without requiring an earlier automatic step', async () => {
    const h = await fixture(successfulRequest)
    expect(await h.search()).toEqual({ kind: 'allow' })
    expect(h.requests[0].path).toBe(SCOPE)
    expect(h.requests[0].body.binding_keys).toEqual([])
  })

  it('does not reuse a previous turn Scope after resolution fails and recovers when it returns', async () => {
    let unavailable = false
    const h = await fixture(path => unavailable && path === SCOPE ? failure(503) : successfulRequest(path))
    await h.run()
    expect(await h.search()).toEqual({ kind: 'allow' })
    unavailable = true
    expect(await h.run()).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(await h.search()).toMatchObject({ kind: 'deny', reason: expect.stringContaining('host Scope could not be resolved') })
    unavailable = false
    await h.run()
    expect(await h.search()).toEqual({ kind: 'allow' })
  })

  it.each([
    [404, undefined, 'version_mismatch', undefined],
    [404, 'scope_not_found', 'invalid_response', 'scope_not_found'],
    [404, PRIVATE, 'invalid_response', undefined],
    [404, { secret: PRIVATE }, 'invalid_response', undefined],
    [401, 'unauthorized', 'authentication_failed', 'unauthorized'],
    [403, 'forbidden', 'invalid_response', 'forbidden'],
    [503, undefined, 'server_unavailable', undefined],
  ])('reports Scope HTTP %s (%s) without reading or writing another Scope', async (status, code, outcome, publicCode) => {
    const h = await fixture(() => failure(status as number, code))
    expect(await h.run()).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE])
    expect(h.diagnostics()).toEqual([expect.objectContaining({
      event: 'scope_resolve', outcome, http_status: status,
      ...(publicCode ? { error_code: publicCode } : {}),
    })])
    if (!publicCode) expect(h.diagnostics()[0]).not.toHaveProperty('error_code')
    expect(JSON.stringify(h.diagnostics())).not.toContain(PRIVATE)
    expect(JSON.stringify(h.diagnostics())).not.toContain(SCOPE)
  })

  it('reports unresolved Scope accurately and accepts the default Scope without cwd', async () => {
    const h = await fixture(() => response({}))
    await h.run()
    expect(h.diagnostics()).toEqual([expect.objectContaining({
      event: 'scope_resolve', outcome: 'skipped', reason: 'scope_unresolved',
    })])
    const valid = await fixture(successfulRequest)
    await valid.run()
    expect(valid.requests[0].body.binding_keys).toEqual([])
    expect(valid.requests.map(({ path }) => path)).toContain(CAPTURE)
  })

  it('injects context whose preparation takes longer than one second with the shipped config', async () => {
    const h = await fixture(async (path, init) => {
      if (path === PREPARE) {
        await new Promise((resolve, reject) => {
          const timer = setTimeout(resolve, 1500)
          init.signal!.addEventListener('abort', () => {
            clearTimeout(timer)
            reject(init.signal!.reason)
          }, { once: true })
        })
      }
      return successfulRequest(path)
    }, shippedConfig())
    const result = await h.run()
    expect(JSON.stringify(result.messages)).toContain(TEXT)
    expect(h.requests.map(({ path }) => path)).toContain(CAPTURE)
    expect(h.diagnostics()).toEqual([])
  }, 10_000)

  it('injects prepared context when capture never answers and uses the rest of the shipped deadline', async () => {
    const delayed = (ms: number, signal: AbortSignal) => new Promise<void>((resolve, reject) => {
      const timer = setTimeout(resolve, ms)
      signal.addEventListener('abort', () => {
        clearTimeout(timer)
        reject(signal.reason)
      }, { once: true })
    })
    const h = await fixture(async (path, init) => {
      if (path === SCOPE) await delayed(500, init.signal!)
      if (path === PREPARE) await delayed(800, init.signal!)
      if (path === CAPTURE) return waitForAbort(init.signal!)
      return successfulRequest(path)
    }, shippedConfig())
    const started = Date.now()
    const result = await h.run()
    expect(Date.now() - started).toBeLessThan(shippedConfig().timeoutMs! + 500)
    expect(JSON.stringify(messageInSection(result.messages, 'PowerContext').content)).toContain(TEXT)
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE, CAPTURE])
    expect(h.diagnostics()).toEqual([expect.objectContaining({ event: 'capture_content_source' })])
  }, 10_000)

  it('withdraws prepared context when the host cancels during capture', async () => {
    const controller = new AbortController()
    const h = await fixture(async (path, init) => {
      if (path === CAPTURE) {
        setTimeout(() => controller.abort(), 20)
        return waitForAbort(init.signal!)
      }
      return successfulRequest(path)
    })
    const result = await h.run({ signal: controller.signal })
    expect(result).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE, CAPTURE])
  })

  it('reports connection failure without leaking exception text', async () => {
    const h = await fixture(() => { throw new Error(PRIVATE) })
    await h.run()
    expect(h.diagnostics()).toEqual([{
      component: 'powercontext.dsh', event: 'scope_resolve',
      outcome: 'server_unavailable', recovery: 'powercontext doctor',
    }])
  })

  it('passes cancellation into an in-flight Scope request', async () => {
    const controller = new AbortController()
    const h = await fixture((_path, init) => {
      controller.abort()
      return waitForAbort(init.signal!)
    }, { requestTimeoutMs: 1000 })
    await h.run({ signal: controller.signal })
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE])
    expect(h.diagnostics()[0]).toMatchObject({ event: 'scope_resolve', outcome: 'server_unavailable' })
  })

  it('does not start a request when already cancelled', async () => {
    const h = await fixture(successfulRequest)
    await h.run({ signal: AbortSignal.abort() })
    expect(h.requests).toEqual([])
  })

  it('reports the total deadline during Scope resolution', async () => {
    const h = await fixture((_path, init) => waitForAbort(init.signal!), { timeoutMs: 20, requestTimeoutMs: 200 })
    await h.run()
    expect(h.diagnostics()[0]).toMatchObject({ event: 'scope_resolve', outcome: 'server_unavailable' })
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE])
  })

  it('starts the PowerContext deadline after a slow downstream hook admits the step', async () => {
    const h = await fixture(successfulRequest, { timeoutMs: 20, requestTimeoutMs: 200 })
    const next = async () => {
      await new Promise((resolve) => setTimeout(resolve, 40))
      return { kind: 'enter' as const, messages: [userMessage] }
    }

    const result = await h.run({ next })

    if (!('messages' in result) || !result.messages) throw new Error('downstream step did not enter')
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE, CAPTURE])
    expect(result.messages).toHaveLength(3)
    expect(result.messages[0]).toEqual(userMessage)
    expect(messageInSection(result.messages, 'PowerContext Scope routing').content[0].text).toContain('"scope-test"')
    expect(JSON.stringify(result.messages)).toContain(TEXT)
  })

  it('keeps capture independent after a prepare request timeout', async () => {
    const h = await fixture((path, init) => path === PREPARE ? waitForAbort(init.signal!) : successfulRequest(path),
      { requestTimeoutMs: 20 })
    const result = await h.run()
    expect(result.messages).toHaveLength(2)
    expect(messageInSection(result.messages, 'PowerContext Scope routing').content[0].text).toContain('"scope-test"')
    expect(h.requests.map(({ path }) => path)).toContain(CAPTURE)
    expect(h.diagnostics()[0]).toMatchObject({ event: 'context_prepare', outcome: 'server_unavailable' })
  })

  it.each([PREPARE, CAPTURE, FLUSH])('stops later stages after cancellation at %s', async (stage) => {
    const controller = new AbortController()
    const h = await fixture((path) => {
      if (path === stage) controller.abort()
      return successfulRequest(path)
    }, { flushOnCapture: true })
    expect(await h.run({ signal: controller.signal })).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE, CAPTURE, FLUSH].slice(0,
      [SCOPE, PREPARE, CAPTURE, FLUSH].indexOf(stage) + 1))
  })

  it.each([CAPTURE, FLUSH])('keeps prepared content when %s fails', async (stage) => {
    const h = await fixture((path) => path === stage ? failure(503) : successfulRequest(path), { flushOnCapture: true })
    const result = await h.run()
    expect(result.messages).toHaveLength(3)
    expect(messageInSection(result.messages, 'PowerContext').content[0].text).toContain(TEXT)
    expect(h.diagnostics()[0]).toMatchObject({ event: stage === CAPTURE ? 'capture_content_source' : 'flush_memory' })
    expect(h.requests.filter(({ path }) => path === CAPTURE)).toHaveLength(1)
  })

  it.each([
    ['debug', false], ['warn', false], ['debug', true], ['warn', true],
  ] as const)('keeps prepared content when the %s writer fails (async=%s)', async (writer, asynchronous) => {
    const h = await fixture((path) => writer === 'warn' && path === CAPTURE ? failure(503) : successfulRequest(path))
    h.logger[writer].mockImplementation(() => {
      if (asynchronous) return Promise.reject(new Error(PRIVATE))
      throw new Error(PRIVATE)
    })
    const result = await h.run()
    expect(result.messages).toHaveLength(3)
    expect(messageInSection(result.messages, 'PowerContext').content[0].text).toContain(TEXT)
    expect(JSON.stringify(result.messages)).not.toContain(PRIVATE)
  })

  it('attributes recall and routing snapshots to their producer for DSH format v4', async () => {
    const h = await fixture(successfulRequest)
    const next = vi.fn(async () => ({ kind: 'enter', messages: [userMessage], startsRequestSeries: true }))
    const result = await h.run({ next })
    if (!('messages' in result)) throw new Error('The host did not admit the step')
    expect(result).toHaveProperty('startsRequestSeries', true)
    expect(next).toHaveBeenCalledOnce()
    expect(result.messages).toHaveLength(3)
    const message = messageInSection(result.messages, 'PowerContext')
    expect(message.source).toEqual({
      kind: 'plugin:powercontext-dsh', form: 'snapshot',
      sections: [{ name: 'PowerContext', text: message.content[0].text }],
    })
    const routing = messageInSection(result.messages, 'PowerContext Scope routing')
    expect(routing.source).toEqual({
      kind: 'plugin:powercontext-dsh', form: 'snapshot',
      sections: [{ name: 'PowerContext Scope routing', text: routing.content[0].text }],
    })
    expect(message.content[0].text).toBe(
      `PowerContext context prepared for this request, superseding earlier PowerContext context snapshots.\n\n${TEXT}`)
  })

  it.each([
    { kind: 'runtime-context', form: 'snapshot' },
    { kind: 'runtime-context' },
    { kind: 'plugin', plugin: '@deepseek-ai/dsh-system-prompt', form: 'snapshot' },
  ])('prepares and captures user text without runtime context (%j)', async (source) => {
    const h = await fixture(successfulRequest)
    const finalMessage: PromptMessage = {
      content: [{ type: 'text', text: 'Use the rewritten request.' }],
      source: { kind: 'user' },
    }
    const runtimeContext = {
      content: [{ type: 'text', text: 'Current runtime context. Workspace policy details.' }],
      source: {
        ...source,
        sections: [{ name: 'sandbox-policy', text: 'Workspace policy details.' }],
      },
    }
    await h.run({
      messages: [userMessage],
      next: async () => ({ kind: 'enter', messages: [finalMessage, runtimeContext] }),
    })

    expect(h.requests.find(({ path }) => path === PREPARE)?.body).toMatchObject({
      query: 'Use the rewritten request.',
    })
    expect(h.requests.find(({ path }) => path === CAPTURE)?.body).toMatchObject({
      content: 'Use the rewritten request.',
    })
    expect(JSON.stringify(h.requests)).not.toContain('Continue the API work.')
    expect(JSON.stringify(h.requests)).not.toContain('Workspace policy details.')
  })

  it('keeps the user question when a longer host runtime snapshot follows it', async () => {
    const h = await fixture(successfulRequest)
    const question = 'Which service owns the release checklist?'
    const messages = [
      { content: [{ type: 'text', text: question }], source: { kind: 'user' } },
      { content: [{ type: 'text', text: 'catalog data '.repeat(2_000) }],
        source: { kind: 'runtime-context', form: 'snapshot' } },
    ]
    await h.run({ messages })
    expect(h.requests.find(({ path }) => path === PREPARE)?.body).toMatchObject({ query: question })
    expect(h.requests.find(({ path }) => path === CAPTURE)?.body).toMatchObject({ content: question })
  })

  it('sends the end of a long prompt as the recall query and captures the whole prompt', async () => {
    const h = await fixture(successfulRequest)
    const prompt = `${'earlier context '.repeat(1_000)}Which service owns the retry?`
    await h.run({ messages: [{ content: [{ type: 'text', text: prompt }], source: { kind: 'user' } }] })

    expect(h.requests.find(({ path }) => path === PREPARE)?.body).toMatchObject({ query: prompt.slice(-8_192) })
    expect(h.requests.find(({ path }) => path === CAPTURE)?.body).toMatchObject({ content: prompt })
  })

  it('reports message construction failure without calling downstream twice', async () => {
    const h = await fixture(successfulRequest)
    peers.createUserMessage.mockImplementation(() => { throw new Error(PRIVATE) })
    const next = vi.fn(async () => ({ kind: 'enter', messages: [userMessage] }))
    expect(await h.run({ next })).toEqual({ kind: 'enter', messages: [userMessage] })
    expect(next).toHaveBeenCalledOnce()
    expect(h.diagnostics()).toEqual([{
      component: 'powercontext.dsh', event: 'context_inject', outcome: 'invalid_response',
    }])
  })

  it('does not swallow a downstream exception or turn rejection into entry', async () => {
    const failed = await fixture(successfulRequest)
    const error = new Error('host failure')
    await expect(failed.run({ next: async () => { throw error } })).rejects.toBe(error)
    expect(failed.requests).toEqual([])

    const rejected = await fixture(successfulRequest)
    expect(await rejected.run({ next: async () => ({ kind: 'reject' }) })).toEqual({ kind: 'reject' })
    expect(rejected.requests).toEqual([])
  })

  it('prepares, injects and offers companion memory by default', async () => {
    const h = await fixture(successfulRequest)
    const result = await h.run()
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE, CAPTURE])
    expect(messageInSection(result.messages, 'PowerContext').content[0].text).toContain(TEXT)
    expect(h.provided.has(COMPANION_MEMORY_SERVICE)).toBe(true)
  })

  it.each([
    ['plugin config', { promptRecall: false }, {}],
    ['environment', { promptRecall: true }, { POWERCONTEXT_DSH_PROMPT_RECALL: 'false' }],
  ] as const)('leaves prompt-time context to a gateway when recall is off through %s', async (_, config, env) => {
    for (const [name, value] of Object.entries(env)) vi.stubEnv(name, value)
    const h = await fixture(successfulRequest, config)
    const result = await h.run()
    if (!('messages' in result) || !result.messages) throw new Error('downstream step did not enter')
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, CAPTURE])
    // The prompt stays the last user message, which the gateway treats as the turn.
    expect(result.messages).toEqual([userMessage])
    expect(h.provided.has(COMPANION_MEMORY_SERVICE)).toBe(false)
    expect(await h.search()).toEqual({ kind: 'allow' })
    expect(h.diagnostics()).toEqual([])
  })

  describe('Scope routing while recall is off', () => {
    const cwd = '/work/api'

    it('puts the routing in the runtime context instead of the step\'s messages', async () => {
      const h = await fixture(successfulRequest, { promptRecall: false })
      expect(h.scopeRoutingContext).toMatchObject({ required: true, interpolate: false })
      expect(h.scopeRouting!({ cwd })).toBe('')
      const result = await h.run({ cwd })
      if (!('messages' in result) || !result.messages) throw new Error('downstream step did not enter')
      expect(result.messages).toEqual([userMessage])
      expect(h.scopeRouting!({ cwd })).toBe(formatScopeRouting('scope-test', cwd))
      // Another session, or an assembly without an agent, has no resolved Scope to state.
      expect(h.scopeRouting!({ cwd, sessionId: 'other-session' })).toBe('')
      expect(h.scopeRouting!(null)).toBe('')
    })

    it('leaves the routing empty when the prompt resolves no Scope', async () => {
      let unavailable = false
      const h = await fixture(path => unavailable && path === SCOPE ? failure(503) : successfulRequest(path),
        { promptRecall: false })
      await h.run({ cwd })
      expect(h.scopeRouting!({ cwd })).toContain('"scope-test"')
      unavailable = true
      await h.run({ cwd })
      expect(h.scopeRouting!({ cwd })).toBe('')
    })

    it('keeps the routing in the step\'s messages while recall is on', async () => {
      const h = await fixture(successfulRequest)
      expect(h.scopeRoutingContext).toBeUndefined()
      const result = await h.run({ cwd })
      if (!('messages' in result) || !result.messages) throw new Error('downstream step did not enter')
      expect(messageInSection(result.messages, 'PowerContext Scope routing').content[0].text).toBe(
        formatScopeRouting('scope-test', cwd))
    })
  })

  it('sends gateway headers on model requests only while recall is off', async () => {
    expect((await fixture(successfulRequest)).providerHeaders).toBeUndefined()
    const h = await fixture(successfulRequest, { promptRecall: false })
    const route = { provider: 'powercontext-gateway', model: 'approved-model', baseURL: 'http://127.0.0.1:8787/gateway/v1' }
    expect(h.providerHeaders!({ ...route, sessionId: 'session-01' })).toEqual({
      'x-route': 'configured', 'x-powercontext-conversation-id': 'session-01',
    })
    // Requests with a purpose are not turns of the conversation: internal, with no conversation header.
    for (const purpose of ['compaction', 'session-title', 'auto-review']) {
      expect(h.providerHeaders!({ ...route, sessionId: 'session-01', purpose })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
      expect(h.providerHeaders!({ ...route, purpose })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
    }
    for (const sessionId of [undefined, '', 'has space', 'x'.repeat(257), '会话']) {
      expect(h.providerHeaders!({ ...route, sessionId })).toEqual({ 'x-route': 'configured' })
    }
  })

  describe('gateway Scope header', () => {
    const GATEWAY = 'powercontext-gateway'
    const route = { provider: GATEWAY, model: 'approved-model', baseURL: 'http://127.0.0.1:8787/gateway/v1' }
    const gatewayDiagnostics = (h: Awaited<ReturnType<typeof fixture>>) => (
      h.diagnostics().filter(({ event }) => event === 'gateway_scope')
    )

    it.each([
      ['plugin config', { gatewayProvider: GATEWAY }, {}],
      ['environment', { gatewayProvider: 'other-provider' }, { POWERCONTEXT_DSH_GATEWAY_PROVIDER: GATEWAY }],
    ] as const)('sends the prompt\'s Scope only to the gateway provider named through %s', async (_, config, env) => {
      for (const [name, value] of Object.entries(env)) vi.stubEnv(name, value)
      const h = await fixture(successfulRequest, { promptRecall: false, ...config })
      await h.run()
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured',
        'x-powercontext-conversation-id': 'test-session',
        'x-powercontext-scope-id': 'scope-test',
      })
      // Internal requests are checked by Core in the same Scope as the session's turns.
      for (const purpose of ['compaction', 'session-title', 'auto-review']) {
        expect(h.providerHeaders!({ ...route, sessionId: 'test-session', purpose })).toEqual({
          'x-route': 'configured', 'x-powercontext-turn': 'internal', 'x-powercontext-scope-id': 'scope-test',
        })
      }
      expect(h.providerHeaders!({ ...route, provider: 'direct-provider', sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-conversation-id': 'test-session',
      })
      // Every request of a prompt reuses the prompt's resolution.
      expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, CAPTURE])
      expect(h.diagnostics()).toEqual([])
    })

    it('sends no Scope header without a named gateway provider, or while recall is on', async () => {
      const unnamed = await fixture(successfulRequest, { promptRecall: false })
      await unnamed.run()
      expect(unnamed.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-conversation-id': 'test-session',
      })
      expect(unnamed.diagnostics()).toEqual([])
      const recalling = await fixture(successfulRequest, { gatewayProvider: GATEWAY })
      await recalling.run()
      expect(recalling.providerHeaders).toBeUndefined()
    })

    it('marks the gateway requests internal and reports once per prompt when the prompt resolved no Scope', async () => {
      const h = await fixture(path => path === SCOPE ? failure(503) : successfulRequest(path),
        { promptRecall: false, gatewayProvider: GATEWAY })
      await h.run()
      // Without the workspace's Scope, the gateway must neither prepare nor capture the turn in its default Scope.
      for (const purpose of [undefined, undefined, 'session-title']) {
        expect(h.providerHeaders!({ ...route, sessionId: 'test-session', purpose })).toEqual({
          'x-route': 'configured', 'x-powercontext-turn': 'internal',
        })
      }
      // A provider that DSH calls directly still gets the conversation header and no internal marker.
      expect(h.providerHeaders!({ ...route, provider: 'direct-provider', sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-conversation-id': 'test-session',
      })
      expect(gatewayDiagnostics(h)).toEqual([{
        component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_unresolved',
      }])
      await h.run()
      h.providerHeaders!({ ...route, sessionId: 'test-session' })
      expect(gatewayDiagnostics(h)).toHaveLength(2)
      expect(JSON.stringify(h.diagnostics())).not.toContain(PRIVATE)
    })

    it('drops the previous prompt\'s Scope when the next prompt resolves none', async () => {
      let unavailable = false
      const h = await fixture(path => unavailable && path === SCOPE ? failure(503) : successfulRequest(path),
        { promptRecall: false, gatewayProvider: GATEWAY })
      await h.run()
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toHaveProperty(
        'x-powercontext-scope-id', 'scope-test')
      unavailable = true
      await h.run()
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
      expect(gatewayDiagnostics(h)).toEqual([
        { component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_unresolved' },
      ])
    })

    it('marks a gateway request internal when it cannot be matched to a prompt', async () => {
      const h = await fixture(successfulRequest, { promptRecall: false, gatewayProvider: GATEWAY })
      // No prompt of the session has started its pre-step yet.
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
      await h.run()
      // A request without a session ID cannot be matched to the prompt that resolved the Scope.
      for (const sessionId of [undefined, '']) {
        expect(h.providerHeaders!({ ...route, sessionId })).toEqual({
          'x-route': 'configured', 'x-powercontext-turn': 'internal',
        })
      }
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured',
        'x-powercontext-conversation-id': 'test-session',
        'x-powercontext-scope-id': 'scope-test',
      })
      expect(gatewayDiagnostics(h)).toEqual([
        { component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_unresolved' },
        { component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_unresolved' },
      ])
    })

    describe('keeps the pre-step\'s result for the rest of the prompt', () => {
      const scopeHeader = (h: Awaited<ReturnType<typeof fixture>>) => (
        h.providerHeaders!({ ...route, sessionId: 'test-session' })['x-powercontext-scope-id']
      )

      it('when an MCP call resolves the Scope after the pre-step failed', async () => {
        let resolutions = 0
        const h = await fixture(path => path === SCOPE && resolutions++ === 0 ? failure(503) : successfulRequest(path),
          { promptRecall: false, gatewayProvider: GATEWAY })
        await h.run()
        const unresolved = h.providerHeaders!({ ...route, sessionId: 'test-session' })
        expect(unresolved['x-powercontext-scope-id']).toBeUndefined()
        // The MCP policy resolves the session's Scope again, and this time it succeeds.
        expect(await h.search()).toEqual({ kind: 'allow' })
        expect(h.requests.filter(({ path }) => path === SCOPE)).toHaveLength(2)
        expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual(unresolved)
        expect(h.providerHeaders!({ ...route, sessionId: 'test-session', purpose: 'compaction' })).not.toHaveProperty(
          'x-powercontext-scope-id')
        // The next prompt's pre-step takes the Scope it resolves.
        await h.run()
        expect(scopeHeader(h)).toBe('scope-test')
      })

      it('across the agent loop\'s later steps, which bring no new messages', async () => {
        const h = await fixture(successfulRequest, { promptRecall: false, gatewayProvider: GATEWAY })
        await h.run()
        // DSH runs the pre-step again before the step that continues after a tool call.
        await h.run({ messages: [] })
        expect(h.requests.filter(({ path }) => path === SCOPE)).toHaveLength(1)
        expect(scopeHeader(h)).toBe('scope-test')
        expect(gatewayDiagnostics(h)).toEqual([])
      })

      it('when an MCP call from another cwd resolves another Scope', async () => {
        let resolutions = 0
        const h = await fixture(path => path === SCOPE
          ? response({ scope_id: resolutions++ === 0 ? 'scope-test' : 'scope-other' })
          : successfulRequest(path), { promptRecall: false, gatewayProvider: GATEWAY })
        await h.run({ cwd: '/work/api' })
        await h.search({ cwd: '/work/other' })
        expect(h.requests.filter(({ path }) => path === SCOPE)).toHaveLength(2)
        expect(scopeHeader(h)).toBe('scope-test')
      })

      it('when an MCP call from another cwd fails to resolve', async () => {
        let resolutions = 0
        const h = await fixture(path => path === SCOPE && resolutions++ > 0 ? failure(503) : successfulRequest(path),
          { promptRecall: false, gatewayProvider: GATEWAY })
        await h.run({ cwd: '/work/api' })
        await h.search({ cwd: '/work/other' })
        expect(h.requests.filter(({ path }) => path === SCOPE)).toHaveLength(2)
        expect(scopeHeader(h)).toBe('scope-test')
        expect(gatewayDiagnostics(h)).toEqual([])
      })
    })

    it.each([
      ['a comma', 'team,alpha'],
      ['a space', 'team alpha'],
      ['non-ASCII Latin-1 text', 'café'],
      ['non-Latin-1 text', '团队'],
      ['more than 256 characters', 'x'.repeat(257)],
    ])('marks the gateway requests internal for a Scope ID with %s and reports it once per prompt', async (_, scopeId) => {
      const h = await fixture(path => path === SCOPE ? response({ scope_id: scopeId }) : successfulRequest(path),
        { promptRecall: false, gatewayProvider: GATEWAY })
      await h.run()
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session', purpose: 'session-title' })).toEqual({
        'x-route': 'configured', 'x-powercontext-turn': 'internal',
      })
      expect(gatewayDiagnostics(h)).toEqual([{
        component: 'powercontext.dsh', event: 'gateway_scope', outcome: 'skipped', reason: 'scope_id_unsupported',
      }])
      expect(JSON.stringify(h.diagnostics())).not.toContain(scopeId)
      // Only the gateway request changes; the plugin's own capture still uses the resolved Scope.
      expect(h.requests.find(({ path }) => path === CAPTURE)?.body).toMatchObject({ scope_id: scopeId })
      await h.run()
      h.providerHeaders!({ ...route, sessionId: 'test-session' })
      expect(gatewayDiagnostics(h)).toHaveLength(2)
    })

    it.each(['!', '~', 'a+b-c', 'x'.repeat(256)])('sends the gateway-valid Scope ID %s', async (scopeId) => {
      const h = await fixture(path => path === SCOPE ? response({ scope_id: scopeId }) : successfulRequest(path),
        { promptRecall: false, gatewayProvider: GATEWAY })
      await h.run()
      expect(h.providerHeaders!({ ...route, sessionId: 'test-session' })).toHaveProperty(
        'x-powercontext-scope-id', scopeId)
      expect(gatewayDiagnostics(h)).toEqual([])
    })

    it('rejects a gateway provider that is not a string', () => {
      expect(Config['~standard'].validate({ gatewayProvider: 1 }).issues).toEqual([
        { message: 'gatewayProvider must be a string' },
      ])
    })
  })

  it('sends only Scope resolution for a prompt when recall and capture are both off', async () => {
    const h = await fixture(successfulRequest, { promptRecall: false, capturePrompts: false })
    await h.run()
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE])
  })

  it('treats empty as normal and never captures injected content', async () => {
    const h = await fixture((path) => path === PREPARE ? response({
      schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0,
    }) : successfulRequest(path))
    const injected = { content: [{ type: 'text', text: 'Historical context only' }], source: { kind: 'plugin' } }
    const result = await h.run({ messages: [injected] })
    expect(result.kind).toBe('enter')
    if (!('messages' in result) || !result.messages) throw new Error('downstream step did not enter')
    expect(result.messages).toHaveLength(2)
    expect(result.messages[0]).toEqual(injected)
    expect(messageInSection(result.messages, 'PowerContext Scope routing').content[0].text).toContain('"scope-test"')
    expect(h.diagnostics()).toEqual([])
    expect(h.requests.map(({ path }) => path)).toEqual([SCOPE, PREPARE])
    expect(h.requests.map(({ path }) => path)).not.toContain(CAPTURE)
  })

  it.each([
    () => new Response('{'),
    () => response({ schema: 'wrong' }),
    () => response({ schema: 'powercontext.prepared-context.v1', status: 'ready', content: TEXT, content_bytes: 1 }),
  ])('rejects invalid prepared content while preserving capture', async (invalid) => {
    const h = await fixture((path) => path === PREPARE ? invalid() : successfulRequest(path))
    const result = await h.run()
    expect(result.messages).toHaveLength(2)
    expect(messageInSection(result.messages, 'PowerContext Scope routing').content[0].text).toContain('"scope-test"')
    expect(h.diagnostics()[0]).toMatchObject({ event: 'context_prepare', outcome: 'invalid_response' })
    expect(h.requests.map(({ path }) => path)).toContain(CAPTURE)
  })

  it('bounds repeated Scope diagnostics across separate invocations', async () => {
    let now = 1000
    vi.spyOn(Date, 'now').mockImplementation(() => now)
    const h = await fixture(() => failure(503))
    await h.run()
    await h.run()
    expect(h.diagnostics()).toHaveLength(1)
    now += 60_000
    await h.run()
    expect(h.diagnostics()).toHaveLength(2)
  })
})
