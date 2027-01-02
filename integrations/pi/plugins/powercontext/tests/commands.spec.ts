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

describe('/pc capture command', () => {
  function captureContext(
    notifications: Array<{ message: string; level: 'info' | 'error' }>,
    sessionId = 'session-1',
  ) {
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

  it('supports idempotent pause/resume and non-mutating offline status checks', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = vi.fn(async () => {
      throw new TypeError('server unreachable')
    })
    const resolveScope = vi.fn(async () => {
      throw new Error('server unreachable')
    })
    const rt = runtime(fetch, resolveScope)
    const ctx = captureContext(notifications)

    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('capture pause', rt, ctx)
    await handlePcCommand('capture pause', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('capture resume', rt, ctx)
    await handlePcCommand('capture resume', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)

    expect(fetch).not.toHaveBeenCalled()
    expect(resolveScope).not.toHaveBeenCalled()
    expect(notifications.every(({ level }) => level === 'info')).toBe(true)
    expect(notifications[0]?.message).toContain('Automatic capture: active (resumed)')
    expect(notifications[0]?.message).toContain('host history, model requests, and independent Gateway capture')
    expect(notifications[1]?.message).toBe(notifications[0]?.message)
    expect(notifications[2]?.message).toContain('Automatic capture paused for this Pi session.')
    expect(notifications[3]?.message).toContain('Automatic capture is already paused for this Pi session.')
    expect(notifications[4]?.message).toContain('Automatic capture: paused')
    expect(notifications[5]?.message).toContain('Automatic capture resumed for this Pi session.')
    expect(notifications[5]?.message).toContain('not backfilled')
    expect(notifications[6]?.message).toContain('Automatic capture is already active for this Pi session.')
    expect(notifications[7]?.message).toContain('Automatic capture: active (resumed)')
  })

  it('shows usage on invalid capture subcommands without changing pause state', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = vi.fn(async () => {
      throw new Error('unexpected network call')
    })
    const rt = runtime(fetch)
    const ctx = captureContext(notifications)

    await handlePcCommand('capture', rt, ctx)
    await handlePcCommand('capture unknown', rt, ctx)
    await handlePcCommand('capture pause extra', rt, ctx)
    await handlePcCommand('capture status extra', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('bogus', rt, ctx)

    expect(fetch).not.toHaveBeenCalled()
    expect(notifications.slice(0, 4)).toEqual([
      { message: 'Usage: /pc capture <pause|resume|status>', level: 'error' },
      { message: 'Usage: /pc capture <pause|resume|status>', level: 'error' },
      { message: 'Usage: /pc capture <pause|resume|status>', level: 'error' },
      { message: 'Usage: /pc capture <pause|resume|status>', level: 'error' },
    ])
    expect(notifications[4]?.level).toBe('info')
    expect(notifications[4]?.message).toContain('Automatic capture: active (resumed)')
    expect(notifications[5]).toEqual({
      message: 'Unknown /pc subcommand. Try capture <pause|resume|status>, doctor, search, remember, flush, or stats.',
      level: 'error',
    })
  })

  it('explains global disable when POWERCONTEXT_PI_CAPTURE_PROMPTS is false', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = vi.fn(async () => {
      throw new Error('unexpected network call')
    })
    const rt = runtime(fetch)
    rt.config.capturePrompts = false
    const ctx = captureContext(notifications)

    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('capture pause', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)
    await handlePcCommand('capture resume', rt, ctx)
    await handlePcCommand('capture status', rt, ctx)

    expect(fetch).not.toHaveBeenCalled()
    expect(notifications.every(({ level }) => level === 'info')).toBe(true)
    expect(notifications[0]?.message).toContain('Automatic capture: disabled')
    expect(notifications[0]?.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(notifications[1]?.message).toContain('already disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(notifications[2]?.message).toContain('Automatic capture: disabled (paused in this session)')
    expect(notifications[3]?.message).toContain('remains disabled because POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(notifications[4]?.message).toContain('Automatic capture: disabled')
    expect(notifications[4]?.message).toContain('resuming still produces no automatic writes')
  })

  it('includes capture state in bare /pc output and isolates sessions', async () => {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const fetch = vi.fn(async () => Response.json({ items: [] }))
    const rt = runtime(fetch)

    await handlePcCommand('capture pause', rt, captureContext(notifications, 'session-a'))
    await handlePcCommand('', rt, captureContext(notifications, 'session-a'))
    await handlePcCommand('', rt, captureContext(notifications, 'session-b'))

    expect(notifications[1]?.message).toContain('capture=paused (current session)')
    expect(notifications[2]?.message).toContain('capture=active')
  })
})
