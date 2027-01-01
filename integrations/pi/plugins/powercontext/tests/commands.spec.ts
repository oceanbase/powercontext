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
import type { PluginRuntime } from '../src/recall.ts'

const sessionManager = { getSessionId: () => 'session-42' }

function runtime(fetch: typeof globalThis.fetch, resolveScope = async () => 'scope:demo'): PluginRuntime {
  return {
    pausedCaptureSessions: new Set(),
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
  vi.restoreAllMocks()
})

describe('/pc command', () => {
  it('controls capture locally and idempotently even when Scope resolution is unavailable', async () => {
    const fetch = vi.fn()
    const resolveScope = vi.fn(async () => { throw new Error('offline') })
    const plugin = runtime(fetch, resolveScope)
    const notify = vi.fn<(message: string, level: 'info' | 'error') => void>()
    const command = async (args: string, sessionId = 'first') => {
      notify.mockClear()
      await handlePcCommand(args, plugin, {
        cwd: '/workspace/repo',
        sessionManager: { getSessionId: () => sessionId },
        hasUI: true,
        ui: { confirm: vi.fn(), notify },
      })
      return notify.mock.lastCall![0]
    }

    const enabled = await command('capture status')
    expect(enabled).toContain('enabled')
    const paused = await command('capture pause')
    expect(paused).toContain('paused')
    expect(paused).toContain('Pi history')
    expect(paused).toContain('model requests')
    expect(paused).toContain('Gateway capture')
    expect(await command('capture pause')).toBe(paused)
    expect(await command('capture status', 'second')).toBe(enabled)
    expect(await command('capture status')).toBe(paused)
    for (const invalid of ['capture', 'capture toggle', 'capture resume extra']) {
      await command(invalid)
      expect(notify).toHaveBeenLastCalledWith('Usage: /pc capture <pause|resume|status>', 'error')
    }
    expect(await command('capture status')).toBe(paused)
    expect(await command('help')).toContain('/pc capture <pause|resume|status>')
    expect(await command('capture resume')).toBe(enabled)
    expect(await command('capture resume')).toBe(enabled)
    expect(await command('capture status')).toBe(enabled)
    expect(resolveScope).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
    expect(JSON.parse(await command(''))).toMatchObject({
      code: 'unavailable', capture: expect.stringContaining('enabled'),
    })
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
      sessionManager,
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

  it('shows the current capture state when /pc finishes looking up the Scope', async () => {
    const plugin = runtime(vi.fn())
    const notify = vi.fn()
    const context = { sessionManager, cwd: '/workspace/repo', hasUI: true, ui: { notify, confirm: vi.fn() } }

    const pending = handlePcCommand('', plugin, context)
    await handlePcCommand('capture pause', plugin, context)
    await pending

    const status = notify.mock.lastCall![0]
    expect(status).toContain('scope=scope:demo')
    expect(status).toContain('paused')
    expect(status).toContain('/pc capture <pause|resume|status>')
  })

  it('reports a confirmation requirement before explicit commands can persist data', async () => {
    const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
    const fetch = vi.fn(async () => new Response(JSON.stringify({ entry: { text: 'remembered' } })))
    const context = {
      sessionManager,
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
      sessionManager,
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
      sessionManager,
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
  await handlePcCommand('doctor', runtime(fetch), { sessionManager, cwd: '/workspace/repo', hasUI: true,
    ui: { notify: message => messages.push(message), confirm: async () => true } })
  expect(JSON.parse(messages[0])).toMatchObject({ ok: false, memory: {
    code: 'memory_protocol_mismatch', recovery: expect.stringContaining('powercontext setup pi'),
  } })
})
