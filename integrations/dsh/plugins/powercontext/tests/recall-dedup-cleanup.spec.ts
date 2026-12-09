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
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolveConfig, type PluginConfig } from '../src/config.ts'
import { apply } from '../src/index.ts'
import {
  isPowerContextSnapshot,
  POWERCONTEXT_SNAPSHOT_SECTION,
  pruneSupersededSnapshotsInPlace,
  replaceSupersededSnapshots,
  SCOPE_ROUTING_SNAPSHOT_SECTION,
  type PreStepDecision,
  type PromptMessage,
} from '../src/recall.ts'
import { SessionRecallState } from '../src/recall-state.ts'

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

const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status })
const ready = (text: string) => response({
  schema: 'powercontext.prepared-context.v1',
  status: 'ready',
  content: text,
  content_bytes: Buffer.byteLength(text, 'utf8'),
})

function makeUserMessage(text: string): PromptMessage {
  return { content: [{ type: 'text', text }], source: { kind: 'user' } }
}

function makeSnapshot(section: string, text: string) {
  return {
    content: [{ type: 'text', text }],
    source: {
      kind: 'plugin:powercontext-dsh',
      form: 'snapshot',
      sections: [{ name: section, text }],
    },
  }
}

async function createHarness(
  handler: (path: string, body: Record<string, unknown>) => Response | Promise<Response>,
  config: PluginConfig = {},
) {
  const requests: Array<{ path: string; body: Record<string, unknown> }> = []
  type Hook = (payload: unknown, next: () => Promise<PreStepDecision>) => Promise<PreStepDecision>
  let hook: Hook | undefined
  const registry = {
    register: () => () => {},
    section: () => () => {},
    context: () => () => {},
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname
    const body = JSON.parse(String(init.body ?? '{}')) as Record<string, unknown>
    requests.push({ path, body })
    return handler(path, body)
  }))
  await apply({
    tools: registry,
    get: () => registry,
    on: (name: string, listener: Hook) => {
      if (name === 'agent/pre-step') hook = listener
    },
    provide: () => {},
    effect: () => {},
    logger: { warn: vi.fn(), debug: vi.fn() },
  } as unknown as Context, {
    baseUrl: 'http://127.0.0.1:8765',
    timeoutMs: 1000,
    requestTimeoutMs: 200,
    ...config,
  })
  if (!hook) throw new Error('agent/pre-step hook was not registered')

  const run = (options: {
    sessionId?: string
    turn?: number
    messages?: PromptMessage[]
    sessionMessages?: unknown[]
    nextMessages?: unknown[]
  } = {}) => {
    const messages = options.messages ?? [makeUserMessage('Check deployment config.')]
    const nextMessages = options.nextMessages ?? messages
    return hook!({
      agent: {
        session: {
          header: { id: options.sessionId ?? 'session-1', cwd: '/workspace' },
          ...(options.sessionMessages === undefined ? {} : { messages: options.sessionMessages }),
        },
      },
      messages,
      turn: options.turn ?? 1,
      signal: new AbortController().signal,
    }, async () => ({ kind: 'enter', messages: nextMessages }))
  }

  return { run, requests }
}

const tempDirs: string[] = []

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  peers.createUserMessage.mockReset().mockImplementation((input: unknown) => input)
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!
    rmSync(dir, { recursive: true, force: true })
  }
})

describe('promptRecallMode configuration', () => {
  it('defaults to every-turn and resolves once from plugin config or environment', () => {
    expect(resolveConfig({}, {}).promptRecallMode).toBe('every-turn')
    expect(resolveConfig({ promptRecallMode: 'once' }, {}).promptRecallMode).toBe('once')
    expect(resolveConfig({ promptRecallMode: 'every-turn' }, { POWERCONTEXT_DSH_PROMPT_RECALL_MODE: 'once' }).promptRecallMode)
      .toBe('once')
    expect(resolveConfig({ promptRecallMode: 'once' }, { POWERCONTEXT_DSH_PROMPT_RECALL_MODE: 'every-turn' }).promptRecallMode)
      .toBe('every-turn')
  })

  it('rejects unsupported promptRecallMode values', () => {
    expect(() => resolveConfig({ promptRecallMode: 'invalid' as never }, {})).toThrow(/every-turn or once/)
    expect(() => resolveConfig({}, { POWERCONTEXT_DSH_PROMPT_RECALL_MODE: 'sometimes' })).toThrow(/every-turn or once/)
  })
})

describe('session-level recall deduplication', () => {
  it('re-prepares and injects on every turn by default (every-turn)', async () => {
    let prepareCount = 0
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) return ready(`Recalled turn ${++prepareCount}`)
      return response({ status: 'accepted', position: prepareCount }, 202)
    })

    const first = await h.run({ turn: 1, messages: [makeUserMessage('First question')] })
    const second = await h.run({ turn: 2, messages: [makeUserMessage('Second question')] })

    expect(prepareCount).toBe(2)
    expect(first.kind === 'enter' && first.messages.some((m) => isPowerContextSnapshot(m))).toBe(true)
    expect(second.kind === 'enter' && second.messages.some((m) => isPowerContextSnapshot(m))).toBe(true)
    expect(h.requests.filter((r) => r.path === PREPARE)).toHaveLength(2)
    expect(h.requests.filter((r) => r.path === CAPTURE)).toHaveLength(2)
  })

  it.each([
    ['plugin config', { promptRecallMode: 'once' as const }, {}],
    ['environment', {}, { POWERCONTEXT_DSH_PROMPT_RECALL_MODE: 'once' }],
  ] as const)('injects on turn 1 and skips prepare/injection on turn 2+ in once mode (%s)', async (_, config, env) => {
    for (const [k, v] of Object.entries(env)) vi.stubEnv(k, v)
    let prepareCount = 0
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) return ready(`Recalled turn ${++prepareCount}`)
      return response({ status: 'accepted', position: 1 }, 202)
    }, config)

    const turn1 = await h.run({ sessionId: 'sess-1', turn: 1, messages: [makeUserMessage('First question')] })
    const turn2 = await h.run({ sessionId: 'sess-1', turn: 2, messages: [makeUserMessage('Follow-up question')] })
    const otherSession = await h.run({ sessionId: 'sess-2', turn: 1, messages: [makeUserMessage('New session question')] })

    expect(prepareCount).toBe(2)
    expect(h.requests.filter((r) => r.path === PREPARE)).toHaveLength(2)
    expect(h.requests.filter((r) => r.path === CAPTURE)).toHaveLength(3)

    if (turn1.kind !== 'enter' || turn2.kind !== 'enter' || otherSession.kind !== 'enter') {
      throw new Error('expected enter decisions')
    }
    expect(turn1.messages).toHaveLength(3)
    expect(turn2.messages).toEqual([makeUserMessage('Follow-up question')])
    expect(otherSession.messages).toHaveLength(3)
  })

  it('does not burn the one-shot recall when prepare fails on turn 1', async () => {
    let failPrepare = true
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) {
        if (failPrepare) return response({ error: { message: 'unavailable' } }, 503)
        return ready('Recovered memory')
      }
      return response({ status: 'accepted', position: 1 }, 202)
    }, { promptRecallMode: 'once' })

    const turn1 = await h.run({ sessionId: 'sess-retry', turn: 1, messages: [makeUserMessage('Turn 1')] })
    failPrepare = false
    const turn2 = await h.run({ sessionId: 'sess-retry', turn: 2, messages: [makeUserMessage('Turn 2')] })
    const turn3 = await h.run({ sessionId: 'sess-retry', turn: 3, messages: [makeUserMessage('Turn 3')] })

    expect(h.requests.filter((r) => r.path === PREPARE)).toHaveLength(2)
    if (turn1.kind !== 'enter' || turn2.kind !== 'enter' || turn3.kind !== 'enter') {
      throw new Error('expected enter decisions')
    }
    expect(turn1.messages.some((m) => isPowerContextSnapshot(m, new Set([POWERCONTEXT_SNAPSHOT_SECTION])))).toBe(false)
    expect(turn2.messages.some((m) => isPowerContextSnapshot(m, new Set([POWERCONTEXT_SNAPSHOT_SECTION])))).toBe(true)
    expect(turn3.messages).toEqual([makeUserMessage('Turn 3')])
  })

  it('persists one-shot recall state across SessionRecallState instances when stateDir is set', () => {
    const dir = mkdtempSync(join(tmpdir(), 'pc-dsh-recall-state-'))
    tempDirs.push(dir)
    const first = new SessionRecallState({}, dir)
    expect(first.hasRecalled('sess-persist', 'scope-1')).toBe(false)
    first.markRecalled('sess-persist', 'scope-1')

    const second = new SessionRecallState({}, dir)
    expect(second.hasRecalled('sess-persist', 'scope-1')).toBe(true)
    expect(second.hasRecalled('sess-persist', 'scope-2')).toBe(false)
    expect(second.hasRecalled('sess-other', 'scope-1')).toBe(false)

    second.clear('sess-persist')
    const third = new SessionRecallState({}, dir)
    expect(third.hasRecalled('sess-persist', 'scope-1')).toBe(false)
  })
})

describe('stale snapshot cleanup', () => {
  it('replaces superseded snapshots in downstream.messages without touching user messages', () => {
    const u1 = makeUserMessage('Turn 1')
    const oldRouting = makeSnapshot(SCOPE_ROUTING_SNAPSHOT_SECTION, 'old routing')
    const oldContext = makeSnapshot(POWERCONTEXT_SNAPSHOT_SECTION, 'old context')
    const u2 = makeUserMessage('Turn 2')
    const newRouting = makeSnapshot(SCOPE_ROUTING_SNAPSHOT_SECTION, 'new routing')
    const newContext = makeSnapshot(POWERCONTEXT_SNAPSHOT_SECTION, 'new context')

    const updated = replaceSupersededSnapshots(
      [u1, oldRouting, oldContext, u2],
      [newRouting, newContext],
      new Set([SCOPE_ROUTING_SNAPSHOT_SECTION, POWERCONTEXT_SNAPSHOT_SECTION]),
    )
    expect(updated).toEqual([u1, u2, newRouting, newContext])
  })

  it('prunes superseded snapshots from both downstream.messages and session history on subsequent turns', async () => {
    let turnCount = 0
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) return ready(`Context v${++turnCount}`)
      return response({ status: 'accepted', position: turnCount }, 202)
    })

    const sessionMessages: unknown[] = []

    const t1 = await h.run({ turn: 1, messages: [makeUserMessage('First')], sessionMessages })
    if (t1.kind !== 'enter') throw new Error('expected enter')
    sessionMessages.push(...t1.messages)
    expect(sessionMessages.filter((m) => isPowerContextSnapshot(m))).toHaveLength(2)

    const t2 = await h.run({ turn: 2, messages: [makeUserMessage('Second')], sessionMessages })
    if (t2.kind !== 'enter') throw new Error('expected enter')
    sessionMessages.push(...t2.messages)

    // Turn 1's stale routing & context snapshots were pruned before Turn 2's replacements were appended.
    const remainingSnapshots = sessionMessages.filter((m) => isPowerContextSnapshot(m))
    expect(remainingSnapshots).toHaveLength(2)
    expect(JSON.stringify(remainingSnapshots)).toContain('Context v2')
    expect(JSON.stringify(remainingSnapshots)).not.toContain('Context v1')
    expect(sessionMessages.filter((m) => !isPowerContextSnapshot(m))).toEqual([
      makeUserMessage('First'),
      makeUserMessage('Second'),
    ])
  })

  it('fails open if session.messages is frozen and still replaces snapshots in downstream.messages', async () => {
    const oldContext = makeSnapshot(POWERCONTEXT_SNAPSHOT_SECTION, 'stale context')
    const oldRouting = makeSnapshot(SCOPE_ROUTING_SNAPSHOT_SECTION, 'stale routing')
    const frozenSessionMessages = Object.freeze([oldRouting, oldContext]) as unknown[]
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) return ready('Fresh context')
      return response({ status: 'accepted', position: 1 }, 202)
    })

    const result = await h.run({
      turn: 2,
      messages: [makeUserMessage('Question')],
      nextMessages: [oldRouting, oldContext, makeUserMessage('Question')],
      sessionMessages: frozenSessionMessages,
    })

    if (result.kind !== 'enter') throw new Error('expected enter')
    expect(result.messages).toHaveLength(3)
    expect(JSON.stringify(result.messages)).toContain('Fresh context')
    expect(JSON.stringify(result.messages)).not.toContain('stale context')
    expect(JSON.stringify(result.messages)).not.toContain('stale routing')
    expect(pruneSupersededSnapshotsInPlace([oldContext], new Set([POWERCONTEXT_SNAPSHOT_SECTION]))).toBe(1)
  })
})

describe('host notification filtering', () => {
  it('skips recall and routing injection for subagent-settled notifications without burning once mode', async () => {
    const h = await createHarness((path) => {
      if (path === SCOPE) return response({ scope_id: 'scope-a' })
      if (path === PREPARE) return ready('Relevant memory')
      return response({ status: 'accepted', position: 1 }, 202)
    }, { promptRecallMode: 'once' })

    const notification: PromptMessage = {
      content: [{ type: 'text', text: 'Subagent finished background search.' }],
      source: { kind: 'subagent-settled' },
    }
    const notifResult = await h.run({ sessionId: 'sess-subagent', turn: 1, messages: [notification] })
    expect(notifResult).toEqual({ kind: 'enter', messages: [notification] })
    expect(h.requests).toEqual([])

    // The real user prompt on the next step still receives its one-shot recall.
    const userResult = await h.run({
      sessionId: 'sess-subagent',
      turn: 2,
      messages: [makeUserMessage('What did we decide?')],
    })
    if (userResult.kind !== 'enter') throw new Error('expected enter')
    expect(userResult.messages).toHaveLength(3)
    expect(h.requests.map((r) => r.path)).toEqual([SCOPE, PREPARE, CAPTURE])
  })
})
