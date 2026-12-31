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
import { createSessionCaptureControl } from '../src/capture.ts'
import { handlePcCommand } from '../src/commands.ts'
import { PowerContextClient } from '../src/client.ts'
import type { PluginRuntime } from '../src/recall.ts'

function runtime(
  fetch: typeof globalThis.fetch,
  resolveScope = async () => 'scope:demo',
  overrides: Partial<PluginRuntime['config']> = {},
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
      capturePrompts: true,
      promptRecall: true,
      requestTimeoutMs: 1000,
      httpBudgetMs: 4000,
      maxBytes: 8000,
      flushOnCapture: false,
      flushMaxCalls: 4,
      diagnostics: 'off',
      ...overrides,
    },
    resolveScope,
    capture: createSessionCaptureControl(overrides.capturePrompts ?? true),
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
      sessionManager: { getSessionId: () => 'session-1' },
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
      sessionManager: { getSessionId: () => 'session-1' },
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
      sessionManager: { getSessionId: () => 'session-1' },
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
      sessionManager: { getSessionId: () => 'session-1' },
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
    sessionManager: { getSessionId: () => 'session-1' },
    ui: { notify: message => messages.push(message), confirm: async () => true } })
  expect(JSON.parse(messages[0])).toMatchObject({ ok: false, memory: {
    code: 'memory_protocol_mismatch', recovery: expect.stringContaining('powercontext setup pi'),
  } })
})

describe('/pc capture commands and help', () => {
  function commandHarness(sessionId = 'session-1') {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const confirm = vi.fn(async () => true)
    const context = {
      cwd: '/workspace/repo',
      hasUI: true,
      sessionManager: { getSessionId: () => sessionId },
      ui: {
        confirm,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }
    return { context, notifications, confirm }
  }

  it('pauses and resumes idempotently and reports local status even when the server is unreachable', async () => {
    const fetch = vi.fn(async () => {
      throw new TypeError('server unreachable')
    })
    const unavailableScope = vi.fn(async () => {
      throw new Error('server unreachable')
    })
    const rt = runtime(fetch, unavailableScope)
    const { context, notifications } = commandHarness('session-offline')

    await handlePcCommand('capture status', rt, context)
    await handlePcCommand('capture pause', rt, context)
    await handlePcCommand('capture pause', rt, context)
    await handlePcCommand('capture status', rt, context)
    await handlePcCommand('capture resume', rt, context)
    await handlePcCommand('capture resume', rt, context)
    await handlePcCommand('capture status', rt, context)

    expect(fetch).not.toHaveBeenCalled()
    expect(unavailableScope).not.toHaveBeenCalled()
    expect(notifications.every(({ level }) => level === 'info')).toBe(true)
    expect(notifications[0]?.message).toContain('capture=active (session=resumed, global=enabled)')
    expect(notifications[0]?.message).toContain("Controls only this Pi plugin's automatic capture of user input")
    expect(notifications[0]?.message).toContain('Host history, model requests, and independent Gateway capture follow their own settings.')
    expect(notifications[1]?.message).toContain('Session capture paused.')
    expect(notifications[1]?.message).toContain('capture=paused (session=paused, global=enabled)')
    expect(notifications[2]?.message).toContain('Session capture is already paused.')
    expect(notifications[2]?.message).toContain('capture=paused (session=paused, global=enabled)')
    expect(notifications[3]?.message).toContain('capture=paused (session=paused, global=enabled)')
    expect(notifications[4]?.message).toContain('Session capture resumed.')
    expect(notifications[4]?.message).toContain('capture=active (session=resumed, global=enabled)')
    expect(notifications[5]?.message).toContain('Session capture is already resumed.')
    expect(notifications[6]?.message).toContain('capture=active (session=resumed, global=enabled)')

    await handlePcCommand('', runtime(vi.fn(), async () => 'scope:demo'), context)
    expect(notifications.at(-1)?.level).toBe('info')
    expect(notifications.at(-1)?.message).toContain('scope=scope:demo')
    expect(notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')

    await handlePcCommand('capture pause', rt, context)
    await handlePcCommand('', rt, context)
    const bareStatus = notifications.at(-1)
    expect(bareStatus?.level).toBe('error')
    expect(bareStatus?.message).toContain('scope=unavailable')
    expect(bareStatus?.message).toContain('capture=paused (session=paused, global=enabled)')
  })

  it('shows usage for invalid subcommands without changing the pause setting', async () => {
    const fetch = vi.fn()
    const rt = runtime(fetch)
    const { context, notifications } = commandHarness('session-usage')

    await handlePcCommand('help', rt, context)
    expect(notifications[0]).toEqual({
      message: expect.stringContaining('capture <pause|resume|status>'),
      level: 'info',
    })
    expect(notifications[0]?.message).toContain('Host history, model requests, and independent Gateway capture')

    await handlePcCommand('capture pause', rt, context)
    notifications.length = 0

    for (const invalid of ['capture', 'capture toggle', 'capture pause now', 'capture resume extra', 'capture status extra']) {
      await handlePcCommand(invalid, rt, context)
      expect(notifications.at(-1)).toEqual({
        message: 'Usage: /pc capture <pause|resume|status>',
        level: 'error',
      })
    }

    await handlePcCommand('unknown-subcommand', rt, context)
    expect(notifications.at(-1)).toEqual({
      message: expect.stringContaining('Usage: /pc [help | doctor | search <query> | remember <text> | flush | stats | capture <pause|resume|status>]'),
      level: 'error',
    })

    await handlePcCommand('capture status', rt, context)
    expect(notifications.at(-1)?.level).toBe('info')
    expect(notifications.at(-1)?.message).toContain('capture=paused (session=paused, global=enabled)')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('explains why capture stays disabled after resuming when disabled globally', async () => {
    const DISABLED_NOTE = 'POWERCONTEXT_PI_CAPTURE_PROMPTS disables automatic prompt capture globally, so resuming this session makes no automatic writes.'
    const fetch = vi.fn()
    const rt = runtime(fetch, async () => 'scope:demo', { capturePrompts: false })
    const { context, notifications } = commandHarness('session-global-off')

    await handlePcCommand('capture status', rt, context)
    await handlePcCommand('capture pause', rt, context)
    await handlePcCommand('capture status', rt, context)
    await handlePcCommand('capture resume', rt, context)
    await handlePcCommand('capture status', rt, context)

    expect(fetch).not.toHaveBeenCalled()
    expect(notifications.every(({ level }) => level === 'info')).toBe(true)
    expect(notifications.map(({ message }) => message.split('\n').slice(0, -1))).toEqual([
      ['capture=disabled (session=resumed, global=disabled)', DISABLED_NOTE],
      ['Session capture paused.', 'capture=disabled (session=paused, global=disabled)', DISABLED_NOTE],
      ['capture=disabled (session=paused, global=disabled)', DISABLED_NOTE],
      ['Session capture resumed.', 'capture=disabled (session=resumed, global=disabled)', DISABLED_NOTE],
      ['capture=disabled (session=resumed, global=disabled)', DISABLED_NOTE],
    ])
  })

  it('keeps /pc search and confirmed /pc remember working while paused', async () => {
    const requests: Array<{ path: string; body: unknown }> = []
    const fetch = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      const path = new URL(String(url)).pathname
      requests.push({ path, body: init?.body ? JSON.parse(String(init.body)) : undefined })
      if (path === '/v1/memory/search') return Response.json({ items: [{ text: 'Wednesdays' }] })
      if (path === '/v1/memory/remember') return Response.json({ entry: { text: 'Saved while paused' } })
      return Response.json({})
    })
    const rt = runtime(fetch)
    const { context, notifications, confirm } = commandHarness('session-paused-commands')

    await handlePcCommand('capture pause', rt, context)
    expect(requests).toEqual([])

    await handlePcCommand('search release day', rt, context)
    expect(requests.map((r) => r.path)).toEqual(['/v1/memory/search'])
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: true })

    confirm.mockResolvedValueOnce(false)
    await handlePcCommand('remember Declined note', rt, context)
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: false, code: 'cancelled' })
    expect(requests.map((r) => r.path)).toEqual(['/v1/memory/search'])

    const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
    await handlePcCommand('remember Headless note', rt, { ...context, hasUI: false })
    expect(JSON.parse(String(log.mock.calls.at(-1)?.[0]))).toMatchObject({ ok: false, code: 'confirmation_required' })
    expect(requests.map((r) => r.path)).toEqual(['/v1/memory/search'])

    confirm.mockResolvedValueOnce(true)
    await handlePcCommand('remember Saved while paused', rt, context)
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(JSON.parse(notifications.at(-1)!.message)).toMatchObject({ ok: true })
    expect(requests.map((r) => r.path)).toEqual(['/v1/memory/search', '/v1/memory/remember'])
  })

  it('isolates pause state by session ID on one runtime', async () => {
    const rt = runtime(vi.fn())
    const a = commandHarness('session-a')
    const b = commandHarness('session-b')

    await handlePcCommand('capture pause', rt, a.context)
    await handlePcCommand('capture status', rt, b.context)
    expect(b.notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')

    await handlePcCommand('capture pause', rt, b.context)
    await handlePcCommand('capture resume', rt, b.context)
    await handlePcCommand('capture status', rt, a.context)
    expect(a.notifications.at(-1)?.message).toContain('capture=paused (session=paused, global=enabled)')
  })

  it('reports the capture state current when bare /pc replies, not when it started', async () => {
    let failScope: ((error: Error) => void) | undefined
    const rt = runtime(vi.fn(), () => new Promise<string>((_resolve, reject) => { failScope = reject }))
    const { context, notifications } = commandHarness('session-slow')

    await handlePcCommand('capture pause', rt, context)
    const bare = handlePcCommand('', rt, context)
    await handlePcCommand('capture resume', rt, context)
    failScope?.(new Error('server unreachable'))
    await bare

    expect(notifications.at(-1)?.message).toContain('scope=unavailable')
    expect(notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')
  })
})
