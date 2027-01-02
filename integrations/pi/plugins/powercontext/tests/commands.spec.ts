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
import { resetPausedPromptCaptures, type PluginRuntime } from '../src/recall.ts'

const sessionManager = { getSessionId: () => 'session-42' }

function runtime(fetch: typeof globalThis.fetch, resolveScope = async () => 'scope:demo'): PluginRuntime {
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
      capturePrompts: true,
      promptRecall: true,
      requestTimeoutMs: 1000,
      httpBudgetMs: 4000,
      maxBytes: 8000,
      flushOnCapture: false,
      flushMaxCalls: 4,
      diagnostics: 'off',
    },
    resolveScope,
  }
}

afterEach(() => {
  resetPausedPromptCaptures()
  vi.restoreAllMocks()
})

describe('/pc command', () => {
  it('controls automatic user input capture offline and rejects invalid actions without changing it', async () => {
    const fetch = vi.fn().mockRejectedValue(new Error('offline'))
    const resolveScope = vi.fn().mockRejectedValue(new Error('offline'))
    const active = runtime(fetch, resolveScope)
    const notify = vi.fn()
    const context = {
      cwd: '/workspace/repo',
      sessionManager,
      hasUI: true,
      ui: { confirm: vi.fn(), notify },
    }
    const run = (args: string) => handlePcCommand(args, active, context)

    await run('help')
    expect(notify).toHaveBeenLastCalledWith(expect.stringMatching(/\/pc capture .*pause.*resume.*status/), 'info')
    expect(notify.mock.lastCall?.[0]).toMatch(/Pi plugin.*user input.*session.*host history.*model requests.*Gateway/is)
    await run('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('active'), 'info')
    await run('capture pause')
    await run('capture pause')
    for (const invalid of ['capture', 'capture stop', 'capture resume now', 'capture status extra']) {
      await run(invalid)
      expect(notify).toHaveBeenLastCalledWith(expect.stringMatching(/Usage: \/pc capture .*pause.*resume.*status/), 'error')
    }
    await run('capture status')
    await run('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('paused'), 'info')
    await run('capture resume')
    await run('capture resume')
    await run('capture pause later')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('Usage: /pc capture'), 'error')
    await run('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('active'), 'info')
    expect(notify.mock.lastCall?.[0]).toMatch(/Pi plugin.*user input.*host history.*model requests.*Gateway/is)
    expect(resolveScope).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('retains paused sessions across runtimes and resumes only the current session', async () => {
    const fetch = vi.fn().mockRejectedValue(new Error('offline'))
    const resolveScope = vi.fn().mockRejectedValue(new Error('offline'))
    const sessionContext = (id: string) => {
      const notify = vi.fn()
      return {
        notify,
        context: {
          cwd: '/workspace/repo',
          sessionManager: { getSessionId: () => id },
          hasUI: true,
          ui: { confirm: vi.fn(), notify },
        },
      }
    }

    const sessionA = sessionContext('session-a')
    await handlePcCommand('capture pause', runtime(fetch, resolveScope), sessionA.context)
    expect(sessionA.notify).toHaveBeenLastCalledWith(expect.stringContaining('paused'), 'info')

    const sessionC = sessionContext('session-c')
    await handlePcCommand('capture pause', runtime(fetch, resolveScope), sessionC.context)
    expect(sessionC.notify).toHaveBeenLastCalledWith(expect.stringContaining('paused'), 'info')

    // A new session starts active on a fresh runtime.
    const sessionB = sessionContext('session-b')
    await handlePcCommand('capture status', runtime(fetch, resolveScope), sessionB.context)
    expect(sessionB.notify).toHaveBeenLastCalledWith(expect.stringContaining('active'), 'info')

    // Returning to session A on a fresh runtime preserves its paused state; resuming A leaves C paused.
    const returnedA = sessionContext('session-a')
    await handlePcCommand('capture status', runtime(fetch, resolveScope), returnedA.context)
    expect(returnedA.notify).toHaveBeenLastCalledWith(expect.stringContaining('paused'), 'info')
    await handlePcCommand('capture resume', runtime(fetch, resolveScope), returnedA.context)
    expect(returnedA.notify).toHaveBeenLastCalledWith(expect.stringContaining('active'), 'info')

    const returnedC = sessionContext('session-c')
    await handlePcCommand('capture status', runtime(fetch, resolveScope), returnedC.context)
    expect(returnedC.notify).toHaveBeenLastCalledWith(expect.stringContaining('paused'), 'info')
  })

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
      sessionManager,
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
      sessionManager,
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
      sessionManager,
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
      sessionManager,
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
  await handlePcCommand('doctor', runtime(fetch), { cwd: '/workspace/repo', sessionManager, hasUI: true,
    ui: { notify: message => messages.push(message), confirm: async () => true } })
  expect(JSON.parse(messages[0])).toMatchObject({ ok: false, memory: {
    code: 'memory_protocol_mismatch', recovery: expect.stringContaining('powercontext setup pi'),
  } })
})
