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

import { afterEach, describe, expect, it, vi } from 'vitest'
import { handlePcCommand } from '../src/commands.ts'
import { PowerContextClient } from '../src/client.ts'
import { createSessionCaptureController, recallBeforeAgentStart, type PluginRuntime } from '../src/recall.ts'

function runtime(
  fetch: typeof globalThis.fetch,
  resolveScope = async () => 'scope:demo',
  overrides: { capturePrompts?: boolean; promptRecall?: boolean; recordCapture?: (scopeId: string, position: number) => void } = {},
): PluginRuntime {
  return {
    client: new PowerContextClient({
      baseUrl: 'http://127.0.0.1:8000',
      requestTimeoutMs: 1000,
      fetch,
    }),
    config: {
      baseUrl: 'http://127.0.0.1:8000',
      allowInsecureHttp: false,
      scopeId: undefined,
      authorization: undefined,
      capturePrompts: overrides.capturePrompts ?? true,
      promptRecall: overrides.promptRecall ?? true,
      requestTimeoutMs: 1000,
      httpBudgetMs: 4000,
      maxBytes: 8000,
      flushOnCapture: false,
      flushMaxCalls: 4,
      diagnostics: 'off',
    },
    resolveScope,
    recordCapture: overrides.recordCapture,
    captureControl: createSessionCaptureController(),
  }
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('/pc command', () => {
  it('dispatches query commands with the current Scope and reports results', async () => {
    const requests: Array<{ url: URL; body: unknown }> = []
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = async (url: string | URL | Request, init?: RequestInit) => {
      const requestUrl = new URL(String(url))
      requests.push({
        url: requestUrl,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      })
      return Response.json(requestUrl.pathname === '/v1/server-info'
        ? { feature_contracts: { 'memory.explicit': { version: { major: 1, minor: 0 } } } } : { items: [] })
    }
    const context = {
      cwd: '/workspace/repo',
      hasUI: true,
      ui: {
        confirm: async () => true,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }

    await handlePcCommand('search prior decision', runtime(fetch), context)
    await handlePcCommand('flush', runtime(fetch), context)
    await handlePcCommand('stats', runtime(fetch), context)
    await handlePcCommand('doctor', runtime(fetch), context)

    const search = requests.find(({ url }) => url.pathname === '/v1/memory/search')
    const flush = requests.find(({ url }) => url.pathname === '/v1/memory/flush')
    const stats = requests.find(({ url }) => url.pathname === '/v1/stats')
    const live = requests.find(({ url }) => url.pathname === '/health/live')
    const ready = requests.find(({ url }) => url.pathname === '/health/ready')
    expect(search?.body).toEqual({ query: 'prior decision', limit: 8, mode: 'auto', scope_id: 'scope:demo' })
    expect(flush?.body).toEqual({ scope_id: 'scope:demo' })
    expect(stats?.body).toEqual({ selection: { mode: 'exact', scope_ids: ['scope:demo'] } })
    expect(live).toBeDefined()
    expect(ready).toBeDefined()
    expect(notifications.some(({ message }) => JSON.parse(message).ok === true)).toBe(true)
    expect(notifications.every(({ level }) => level === 'info')).toBe(true)
  })

  it('reports a confirmation requirement before explicit commands can persist data', async () => {
    const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
    const fetch = vi.fn(async () => new Response(JSON.stringify({ entry: { text: 'remembered' } })))
    const context = {
      cwd: '/workspace/repo',
      hasUI: false,
      ui: {
        confirm: async () => true,
        notify: () => undefined,
      },
    }

    await handlePcCommand('remember keep API async', runtime(fetch), context)
    await handlePcCommand('flush', runtime(fetch), context)

    const reports = log.mock.calls.map(([message]) => JSON.parse(String(message))).filter(Boolean)
    expect(reports).toEqual([
      expect.objectContaining({ ok: false, code: 'confirmation_required' }),
      expect.objectContaining({ ok: false, code: 'confirmation_required' }),
    ])
    expect(fetch).not.toHaveBeenCalled()
  })

  it('reports an unavailable command instead of throwing when scope resolution fails', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const context = {
      cwd: '/workspace/repo',
      hasUI: true,
      ui: {
        confirm: async () => true,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }
    const unavailableScope = async () => {
      throw new Error('scope unavailable')
    }

    await expect(handlePcCommand('search prior decision', runtime(fetch, unavailableScope), context)).resolves.toBeUndefined()

    expect(notifications).toEqual([{
      message: JSON.stringify({ ok: false, code: 'unavailable', message: 'PowerContext is unavailable, continue the task.' }, null, 2),
      level: 'error',
    }])
  })

  it('reports an unavailable /pc doctor instead of throwing when scope resolution fails', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const context = {
      cwd: '/workspace/repo',
      hasUI: true,
      ui: {
        confirm: async () => true,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }
    const unavailableScope = async () => {
      throw new Error('scope unavailable')
    }

    await expect(handlePcCommand('doctor', runtime(fetch, unavailableScope), context)).resolves.toBeUndefined()

    expect(notifications).toEqual([{
      message: JSON.stringify({ ok: false, code: 'unavailable', message: 'PowerContext is unavailable, continue the task.' }, null, 2),
      level: 'error',
    }])
  })
})


it.each([undefined, { version: { major: 2, minor: 0 } }])('Pi Doctor rejects incompatible Memory declarations %j', async memory => {
  const messages: string[] = []
  const fetch = async (url: string | URL | Request) => Response.json(new URL(String(url)).pathname === '/v1/server-info'
    ? { feature_contracts: { 'memory.explicit': memory } } : { status: 'ok' })
  await handlePcCommand('doctor', runtime(fetch), { cwd: '/workspace/repo', hasUI: true,
    ui: { notify: message => messages.push(message), confirm: async () => true } })
  expect(JSON.parse(messages[0])).toMatchObject({ ok: false, memory: {
    code: 'memory_protocol_mismatch', recovery: expect.stringContaining('powercontext setup pi'),
  } })
})

describe('/pc capture pause|resume|status', () => {
  function makeContext(sessionId: string, notifications: Array<{ message: string; level: 'info' | 'error' }>) {
    return {
      cwd: '/workspace/repo',
      hasUI: true,
      sessionManager: { getSessionId: () => sessionId },
      ui: {
        confirm: async () => true,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }
  }

  it('captures A and C once each around a pause without backfilling B, keeping recall and search active', async () => {
    const captured: string[] = []
    const recordedPositions: number[] = []
    const recalledQueries: string[] = []
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    let nextPos = 1
    const fetch = async (url: string | URL | Request, init?: RequestInit) => {
      const requestUrl = new URL(String(url))
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (requestUrl.pathname === '/v1/context/prepare') {
        recalledQueries.push(String(body.query))
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Prior release note',
          content_bytes: 18,
        })
      }
      if (requestUrl.pathname === '/v1/sources/content') {
        captured.push(String(body.content))
        return Response.json({ position: nextPos++ })
      }
      if (requestUrl.pathname === '/v1/memory/search') {
        return Response.json({ items: [] })
      }
      throw new Error(`unexpected ${requestUrl.pathname}`)
    }

    const rt = runtime(fetch, async () => 'scope:demo', {
      recordCapture: (_scope, position) => recordedPositions.push(position),
    })
    const ctx = makeContext('session-1', notifications)
    const promptA = 'We normally release on Wednesday'
    const promptB = 'What if we moved to Thursday?'
    const promptC = 'Friday is confirmed for the release'

    const resA = await recallBeforeAgentStart({
      prompt: promptA, systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-1', branch: [], runtime: rt,
    })
    expect(resA?.systemPrompt).toContain('Prior release note')

    await handlePcCommand('capture pause', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({
      ok: true,
      paused: true,
      global_capture_enabled: true,
      effective_capture_enabled: false,
      reason: 'paused_in_session',
      scope_note: expect.stringContaining('Gateway capture'),
    })

    const resB = await recallBeforeAgentStart({
      prompt: promptB, systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-1', branch: [], runtime: rt,
    })
    expect(resB?.systemPrompt).toContain('Prior release note')
    await handlePcCommand('search release', rt, ctx)
    const confirm = vi.fn(async () => false)
    await handlePcCommand('remember explicit decision', rt, { ...ctx, ui: { ...ctx.ui, confirm } })
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: false, code: 'cancelled' })

    await handlePcCommand('capture resume', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({
      ok: true,
      paused: false,
      global_capture_enabled: true,
      effective_capture_enabled: true,
      reason: 'enabled',
    })

    const resC = await recallBeforeAgentStart({
      prompt: promptC, systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-1', branch: [], runtime: rt,
    })
    expect(resC?.systemPrompt).toContain('Prior release note')

    expect(captured).toEqual([promptA, promptC])
    expect(recordedPositions).toEqual([1, 2])
    expect(recalledQueries).toEqual([promptA, promptB, promptC])
  })

  it('is idempotent for pause/resume, keeps status read-only without Server access, and rejects invalid subcommands', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = vi.fn(async () => {
      throw new Error('server unreachable')
    })
    const resolveScope = vi.fn(async () => {
      throw new Error('scope unreachable')
    })
    const rt = runtime(fetch, resolveScope)
    const ctx = makeContext('session-offline', notifications)

    await handlePcCommand('capture status', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ paused: false, effective_capture_enabled: true })

    await handlePcCommand('capture pause', rt, ctx)
    await handlePcCommand('capture pause', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ paused: true, effective_capture_enabled: false })

    await handlePcCommand('capture status', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ paused: true, effective_capture_enabled: false })

    await handlePcCommand('capture resume', rt, ctx)
    await handlePcCommand('capture resume', rt, ctx)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ paused: false, effective_capture_enabled: true })

    await handlePcCommand('capture', rt, ctx)
    expect(notifications.at(-1)).toEqual({ message: 'Usage: /pc capture <pause|resume|status>', level: 'error' })
    await handlePcCommand('capture invalid', rt, ctx)
    expect(notifications.at(-1)).toEqual({ message: 'Usage: /pc capture <pause|resume|status>', level: 'error' })
    await handlePcCommand('capture pause extra', rt, ctx)
    expect(notifications.at(-1)).toEqual({ message: 'Usage: /pc capture <pause|resume|status>', level: 'error' })

    expect(fetch).not.toHaveBeenCalled()
    expect(resolveScope).not.toHaveBeenCalled()
  })

  it('snapshots capture eligibility at turn start so in-flight turn A finishes capturing after pause', async () => {
    let releasePrepareA!: () => void
    const prepareAGate = new Promise<void>((resolve) => {
      releasePrepareA = resolve
    })
    const captured: string[] = []
    const recordedPositions: number[] = []
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = async (url: string | URL | Request, init?: RequestInit) => {
      const requestUrl = new URL(String(url))
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (requestUrl.pathname === '/v1/context/prepare') {
        if (body.query === 'turn A') await prepareAGate
        return Response.json({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 })
      }
      if (requestUrl.pathname === '/v1/sources/content') {
        captured.push(String(body.content))
        return Response.json({ position: captured.length })
      }
      throw new Error(`unexpected ${requestUrl.pathname}`)
    }
    const rt = runtime(fetch, async () => 'scope:demo', {
      recordCapture: (_scope, position) => recordedPositions.push(position),
    })

    const turnA = recallBeforeAgentStart({
      prompt: 'turn A', systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-mid', branch: [], runtime: rt,
    })
    // Wait a microtask so turn A has started prepare_context, then pause and run turn B.
    await Promise.resolve()
    await Promise.resolve()
    await handlePcCommand('capture pause', rt, makeContext('session-mid', notifications))
    await recallBeforeAgentStart({
      prompt: 'turn B', systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-mid', branch: [], runtime: rt,
    })
    releasePrepareA()
    await turnA

    expect(captured).toEqual(['turn A'])
    expect(recordedPositions).toEqual([1])
  })

  it('isolates pause state per session and explains global disable even after resuming', async () => {
    const captured: Array<{ sessionId: string; content: string }> = []
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = async (url: string | URL | Request, init?: RequestInit) => {
      const requestUrl = new URL(String(url))
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (requestUrl.pathname === '/v1/sources/content') {
        const meta = body.metadata as { session_id: string }
        captured.push({ sessionId: meta.session_id, content: String(body.content) })
        return Response.json({ position: captured.length })
      }
      throw new Error(`unexpected ${requestUrl.pathname}`)
    }

    const rt = runtime(fetch, async () => 'scope:demo', { promptRecall: false })
    await handlePcCommand('capture pause', rt, makeContext('session-a', notifications))
    await recallBeforeAgentStart({
      prompt: 'from A', systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-a', branch: [], runtime: rt,
    })
    await recallBeforeAgentStart({
      prompt: 'from B', systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-b', branch: [], runtime: rt,
    })
    expect(captured).toEqual([{ sessionId: 'session-b', content: 'from B' }])

    // Global capture disabled: resuming still writes nothing and explains why.
    const disabledRt = runtime(fetch, async () => 'scope:demo', { capturePrompts: false, promptRecall: false })
    await handlePcCommand('capture pause', disabledRt, makeContext('session-g', notifications))
    await handlePcCommand('capture resume', disabledRt, makeContext('session-g', notifications))
    const status = JSON.parse(notifications.at(-1)!.message)
    expect(status).toMatchObject({
      ok: true,
      paused: false,
      global_capture_enabled: false,
      effective_capture_enabled: false,
      reason: 'disabled_globally',
    })
    expect(status.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS=false')

    await recallBeforeAgentStart({
      prompt: 'never captured', systemPrompt: 'Base', cwd: '/workspace/repo', sessionId: 'session-g', branch: [], runtime: disabledRt,
    })
    expect(captured).toHaveLength(1)
  })
})
