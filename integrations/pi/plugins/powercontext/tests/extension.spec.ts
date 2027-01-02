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

import { createExtensionRuntime, ExtensionRunner } from '@earendil-works/pi-coding-agent'
import { AsyncLocalStorage } from 'node:async_hooks'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import powercontextPi from '../extensions/powercontext.ts'
import { configurationWarning } from '../src/config-notice.ts'
import { GUIDANCE } from '../src/guidance.ts'

type Handler = (event: Record<string, unknown>, context: Record<string, unknown>) => Promise<unknown>

function bestEffortCase(id: string): { input: Record<string, any>; expected: Record<string, any> } {
  const payload = JSON.parse(readFileSync(
    new URL('../../../../../tests/integration_conformance/cases.json', import.meta.url),
    'utf8',
  )) as { cases: Array<{ id: string; modes: string[]; input: Record<string, any>; expected: Record<string, any> }> }
  const value = payload.cases.find((item) => item.id === id && item.modes.includes('best_effort'))
  if (!value) throw new Error(`missing best-effort conformance case: ${id}`)
  return value
}

type ProviderHeaders = Map<string, Record<string, string>>

/** Installs the extension; `providers` receives the headers it registers per Pi provider. */
function installExtension(
  providers: ProviderHeaders = new Map(),
  registerCommand = vi.fn(),
): Map<string, Handler> {
  const handlers = new Map<string, Handler>()
  powercontextPi({
    on: (event: string, handler: Handler) => handlers.set(event, handler),
    registerCommand,
    registerTool: vi.fn(),
    // Like Pi, a registration's headers replace those of an earlier registration of the same provider.
    registerProvider: (name: string, config: { headers?: Record<string, string> }) => {
      if (config.headers) providers.set(name, config.headers)
    },
  } as never)
  return handlers
}

/** Pi starts a request's headers from the configured headers of the request model's provider. */
function requestHeaders(providers: ProviderHeaders, provider: string): Record<string, string | null> {
  return { ...providers.get(provider) }
}

/** The headers Pi sends after the headers hook: a null value deletes a header. */
function onWire(headers: Record<string, string | null>): Record<string, string> {
  return Object.fromEntries(
    Object.entries(headers).filter((entry): entry is [string, string] => entry[1] !== null),
  )
}

function scopeAwareFetch(
  handler: (url: string, init?: RequestInit) => Promise<Response>,
  scopeId = 'project:demo',
) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/v1/scope-bindings/resolve')) {
      return new Response(JSON.stringify({ scope_id: scopeId }))
    }
    return handler(url, init)
  })
}

function flushProgress(currentCursor: number, remainingWork = false): Record<string, unknown> {
  return {
    status: currentCursor ? 'processed' : 'idle',
    previous_cursor: 0,
    current_cursor: currentCursor,
    high_watermark: currentCursor,
    processed_source_count: currentCursor ? 1 : 0,
    remaining_work: remainingWork,
  }
}

beforeEach(() => {
  // Each case models a fresh Pi process. Reloads within a case share state.
  vi.stubGlobal(Symbol.for('powercontext.pi.capture.v1'), undefined)
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

describe('PowerContext Pi extension', () => {
  function captureSession() {
    const register = vi.fn()
    const handlers = installExtension(new Map(), register)
    const pc = register.mock.calls.find(([name]) => name === 'pc')![1]
    const notify = vi.fn()
    const confirm = vi.fn(async () => false)
    const context = (id: string) => ({
      cwd: '/repo',
      sessionManager: { getSessionId: () => id, getBranch: () => [] },
      hasUI: true,
      ui: { notify, confirm },
    })
    return {
      notify,
      confirm,
      command: (args: string, id = 'release') => pc.handler(args, context(id)),
      turn: (prompt: string, id = 'release') =>
        handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, context(id)),
      compact: () => handlers.get('session_before_compact')!({ signal: new AbortController().signal }, context('release')),
    }
  }

  it('uses capture state at turn start, including while recall is in flight, and never queues paused input', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const sources: string[] = []
    const queries: string[] = []
    const flushes: number[] = []
    const fetch = scopeAwareFetch(async (url, init) => {
      const body = JSON.parse(String(init?.body))
      if (url.endsWith('/v1/context/prepare')) {
        queries.push(body.query)
        return Response.json({ schema: 'powercontext.prepared-context.v1', status: 'ready', content: 'Prior', content_bytes: 5 })
      }
      if (url.endsWith('/v1/sources/content')) return Response.json({ position: sources.push(body.content) })
      if (url.endsWith('/v1/memory/flush')) {
        flushes.push(sources.length)
        return Response.json(flushProgress(sources.length))
      }
      throw new Error('unexpected route')
    })
    vi.stubGlobal('fetch', fetch)
    const { command, turn, compact, notify } = captureSession()
    const a = 'We normally release on Wednesday'
    const b = 'What if we moved to Thursday?'
    const c = 'Friday is confirmed for the release'
    // Switch while the hook is awaiting its first asynchronous operation.
    const first = turn(a)
    await command('capture pause')
    await command('capture pause')
    await first
    await compact()
    await command('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining(': paused'), 'info')
    const paused = turn(b)
    await command('capture resume')
    await command('capture resume')
    expect(await paused).toMatchObject({ systemPrompt: expect.stringContaining('Prior') })
    await compact()
    expect(flushes).toEqual([1])
    await turn(c)
    await compact()
    expect(queries).toEqual([a, b, c])
    expect(sources).toEqual([a, c])
    expect(flushes).toEqual([1, 2])
  })

  it('does not transfer capture permission across cancelled inputs, replacements, or sessions', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const writes: string[] = []
    vi.stubGlobal('fetch', scopeAwareFetch(async (url, init) => {
      if (!url.endsWith('/v1/sources/content')) throw new Error('unexpected route')
      return Response.json({ position: writes.push(JSON.parse(String(init?.body)).content) })
    }))
    const register = vi.fn()
    const hooks = installExtension(new Map(), register)
    const context = (id: string) => ({
      cwd: '/repo', hasUI: true, ui: { notify: vi.fn() },
      sessionManager: { getSessionId: () => id, getBranch: () => [] },
    })
    const pc = register.mock.calls.find(([name]) => name === 'pc')![1]
    const first = context('one')
    const command = (args: string) => pc.handler(args, first)
    const images = [{ type: 'image', data: 'YQ==', mimeType: 'image/png' }]
    // Pi gives concurrent prompt() calls separate async continuations.
    const submit = async () => {
      const result = await hooks.get('input')!({ text: 'same', images }, first)
      expect(result).toEqual({ action: 'continue' })
      const resume = AsyncLocalStorage.snapshot()
      return (prompt: string, attachments = images, ctx = first) =>
        resume(() => hooks.get('before_agent_start')!({ prompt, images: attachments, systemPrompt: 'Base' }, ctx))
    }

    await submit() // Handled by a later extension. It never starts a turn.
    const earlier = await submit()
    await command('capture pause')
    const paused = await submit()
    const delayed = await submit()
    await paused('reused deferred attachments', images)
    await earlier('expanded before pause')
    await command('capture resume')
    await delayed('expanded while paused', [...images])
    await delayed('duplicate paused callback')
    await (await submit())('different session', images, context('two'))
    const resumed = await submit()
    await resumed('expanded after resume', [...images])
    await resumed('duplicate callback')
    expect(writes).toEqual(['expanded before pause', 'expanded after resume'])
  })

  it('consumes input decisions once even when Pi reloads between input and turn start', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const writes: string[] = []
    vi.stubGlobal('fetch', scopeAwareFetch(async (url, init) => {
      if (!url.endsWith('/v1/sources/content')) throw new Error('unexpected route')
      return Response.json({ position: writes.push(JSON.parse(String(init?.body)).content) })
    }))
    const ctx = {
      cwd: '/repo', hasUI: true, ui: { notify: vi.fn() },
      sessionManager: { getSessionId: () => 'release', getBranch: () => [] },
    }
    const original = installExtension()
    const submit = async () => {
      const result = await original.get('input')!({ text: 'same' }, ctx) as { images?: unknown[] }
      const resume = AsyncLocalStorage.snapshot()
      return (hooks: typeof original, prompt: string) =>
        resume(() => hooks.get('before_agent_start')!({ prompt, images: result.images, systemPrompt: 'Base' }, ctx))
    }
    const active = await submit()
    await captureSession().command('capture pause')
    const paused = await submit()
    const replacement = installExtension()
    await captureSession().command('capture resume')
    await paused(replacement, 'resumed before delivery')
    await active(replacement, 'accepted before reload')
    await active(original, 'already consumed')
    expect(writes).toEqual(['accepted before reload'])
  })

  it('keeps a pause across reloads, rejects invalid input and isolates other sessions', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const writes: string[] = []
    const fetch = scopeAwareFetch(async (url, init) => {
      if (!url.endsWith('/v1/sources/content')) throw new Error('unexpected route')
      writes.push(JSON.parse(String(init?.body)).content)
      return Response.json({ position: writes.length })
    })
    vi.stubGlobal('fetch', fetch)
    const { command, turn, notify } = captureSession()
    await command('capture pause')
    for (const invalid of ['capture', 'capture start', 'capture resume extra']) {
      await command(invalid)
      expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('Usage:'), 'error')
    }
    await command('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining(': paused'), 'info')
    await command('help')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('/pc capture pause | resume | status'), 'info')
    await turn('skip')
    await turn('/pc capture pause', 'another')
    expect(fetch).not.toHaveBeenCalled()
    await turn('other', 'another')
    await turn('still paused')
    const reloaded = captureSession()
    await reloaded.command('capture status')
    expect(reloaded.notify).toHaveBeenLastCalledWith(expect.stringContaining(': paused'), 'info')
    await reloaded.turn('still paused after reload')
    await reloaded.command('capture resume')
    await turn('after resume')
    expect(writes).toEqual(['other', 'after resume'])
  })

  it('cannot resume past the capture setting and explains it without reaching the Server', async () => {
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const fetch = vi.fn().mockRejectedValue(new Error('offline'))
    vi.stubGlobal('fetch', fetch)
    const { command, turn, notify } = captureSession()
    await command('capture pause')
    await command('capture resume')
    await command('capture status')
    expect(notify).toHaveBeenLastCalledWith(expect.stringContaining('Disabled by POWERCONTEXT_PI_CAPTURE_PROMPTS=false'), 'info')
    await turn('never capture')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('keeps explicit search and confirmation available while paused', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async () => Response.json({ items: [] }))
    vi.stubGlobal('fetch', fetch)
    const { command, confirm } = captureSession()
    await command('capture pause')
    const memoryRoutes = () => fetch.mock.calls.map(([url]) => new URL(url).pathname)
      .filter(path => path.startsWith('/v1/memory/'))
    await command('search release')
    await command('remember first')
    expect(confirm).toHaveBeenCalledOnce()
    expect(memoryRoutes()).toEqual(['/v1/memory/search'])
    confirm.mockResolvedValueOnce(true)
    await command('remember second')
    expect(memoryRoutes()).toEqual(['/v1/memory/search', '/v1/memory/remember'])
  })

  it('injects prepared context and captures the submitted prompt in the current Scope', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async (url: string, _init?: RequestInit) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Prior',
          content_bytes: 5,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    const result = await beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [{ type: 'message', message: { role: 'user' } }],
      },
    })

    expect(result).toEqual({
      systemPrompt: `Base instructions\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nPrior`,
    })
    const prepare = fetch.mock.calls.find(([url]) => url === 'http://127.0.0.1:8000/v1/context/prepare')
    const capture = fetch.mock.calls.find(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')
    expect(JSON.parse(String(prepare?.[1]?.body))).toEqual({
      scope_id: 'project:demo',
      query: 'continue implementation',
      max_bytes: 8000,
    })
    expect(JSON.parse(String(capture?.[1]?.body))).toEqual({
      scope_id: 'project:demo',
      source_id: 'pi-user-prompt:e6a00963cdd775dfc032dd2f79e40d2583d144c09082352aae50bdd1dbe5bca5',
      content: 'continue implementation',
      metadata: {
        origin: 'pi',
        event: 'user_prompt_submit',
        cwd: '/workspace/repo',
        session_id: 'session-42',
        turn_id: '2',
      },
    })
  })

  it('sends the end of a long prompt as the recall query and captures the whole prompt', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const prompt = `${'earlier context '.repeat(1_000)}Which service owns the retry?`

    await installExtension().get('before_agent_start')?.({
      prompt,
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })

    const body = (path: string) => JSON.parse(String(
      fetch.mock.calls.find(([url]) => url === `http://127.0.0.1:8000${path}`)?.[1]?.body,
    ))
    expect(body('/v1/context/prepare').query).toBe(prompt.slice(-8_192))
    expect(body('/v1/sources/content').content).toBe(prompt)
  })

  it('keeps stderr clean by default so the TUI input bar is not corrupted', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network unavailable')))
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })
    expect(warning).not.toHaveBeenCalled()
  })

  it('retains routing guidance without injecting recalled content when PowerContext is unavailable', async () => {

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network unavailable')))
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })
    expect(warning).toHaveBeenCalledOnce()
    expect(warning.mock.calls[0]?.[0]).toBe(
      '{"component":"powercontext.pi","event":"context_prepare","outcome":"server_unavailable","recovery":"powercontext doctor"}',
    )
  })

  it('reports a prepare domain failure from the actual endpoint', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const fetch = scopeAwareFetch(async (url: string) => {
      expect(url).toBe('http://127.0.0.1:8000/v1/context/prepare')
      return new Response(JSON.stringify({ error: { code: 'invalid_request' } }), { status: 422 })
    })
    vi.stubGlobal('fetch', fetch)
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(warning).toHaveBeenCalledWith(
      '{"component":"powercontext.pi","event":"context_prepare","outcome":"invalid_response","http_status":422,"error_code":"invalid_request"}',
    )
  })

  it('reports a capture domain failure from the actual endpoint', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url === 'http://127.0.0.1:8000/v1/context/prepare') {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      expect(url).toBe('http://127.0.0.1:8000/v1/sources/content')
      return new Response(JSON.stringify({ error: { code: 'invalid_request' } }), { status: 422 })
    })
    vi.stubGlobal('fetch', fetch)
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(warning).toHaveBeenCalledWith(
      '{"component":"powercontext.pi","event":"capture_source","outcome":"invalid_response","http_status":422,"error_code":"invalid_request"}',
    )
  })

  it('reports a malformed capture receipt instead of silently dropping its position', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        return new Response(JSON.stringify({ status: 'accepted' }), { status: 202 })
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

    await installExtension().get('before_agent_start')?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })

    expect(warning).toHaveBeenCalledWith(
      '{"component":"powercontext.pi","event":"capture_source","outcome":"invalid_response"}',
    )
  })

  it('reports a flush domain failure from the actual endpoint', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', 'true')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '1')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url === 'http://127.0.0.1:8000/v1/context/prepare') {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url === 'http://127.0.0.1:8000/v1/sources/content') {
        return new Response(JSON.stringify({ status: 'accepted', position: 1 }), { status: 202 })
      }
      expect(url).toBe('http://127.0.0.1:8000/v1/memory/flush')
      return new Response(JSON.stringify({ error: { code: 'conflict' } }), { status: 409 })
    })
    vi.stubGlobal('fetch', fetch)
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(warning).toHaveBeenCalledWith(
      '{"component":"powercontext.pi","event":"flush_memory","outcome":"invalid_response","http_status":409,"error_code":"conflict"}',
    )
  })

  it('emits deadline diagnostics for distinct lifecycle boundaries on the same Scope', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:private-demo')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '1')
    vi.stubEnv('POWERCONTEXT_PI_HTTP_BUDGET_MS', '100')
    vi.stubEnv('POWERCONTEXT_PI_REQUEST_TIMEOUT_MS', '100')
    const fetch = scopeAwareFetch(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 1 }))
      if (url.endsWith('/v1/memory/flush')) {
        return await new Promise<Response>((_resolve, reject) => {
          const signal = init?.signal
          const abort = () => reject(signal?.reason ?? new Error('aborted'))
          if (signal?.aborted) abort()
          else signal?.addEventListener('abort', abort, { once: true })
        })
      }
      throw new Error(`unexpected request: ${url}`)
    }, 'project:private-demo')
    vi.stubGlobal('fetch', fetch)
    const lines: string[] = []
    let observeAgentDeadline: (() => void) | undefined
    const agentDeadline = new Promise<void>((resolve) => { observeAgentDeadline = resolve })
    vi.spyOn(console, 'warn').mockImplementation((line) => {
      lines.push(String(line))
      const event = JSON.parse(String(line)) as Record<string, unknown>
      if (event.lifecycle_event === 'agent_end') observeAgentDeadline?.()
    })
    const handlers = installExtension()
    const context = {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    }

    await handlers.get('before_agent_start')?.({
      prompt: 'private prompt',
      systemPrompt: 'Base instructions',
    }, context)
    handlers.get('agent_end')?.({}, context)
    await agentDeadline
    await handlers.get('session_shutdown')?.({}, context)

    const deadlines = lines.map((line) => JSON.parse(line)).filter((event) => (
      event.event === 'flush_memory' && event.outcome === 'deadline_exceeded'
    ))
    expect(deadlines).toHaveLength(2)
    expect(deadlines.map((event) => event.lifecycle_event)).toEqual(['agent_end', 'session_shutdown'])
    expect(deadlines[0]?.scope_correlation).toBe(deadlines[1]?.scope_correlation)
    expect(JSON.stringify(deadlines)).not.toContain('project:private-demo')
    expect(JSON.stringify(deadlines)).not.toContain('private prompt')
  })

  it('rejects a partial 2xx response from capture-time flush and retries it later', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', 'true')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '1')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    let flushCalls = 0
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 1 }))
      if (url.endsWith('/v1/memory/flush')) {
        flushCalls += 1
        return new Response(JSON.stringify(flushCalls === 1 ? { current_cursor: 1 } : flushProgress(1)))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const handlers = installExtension()
    const context = {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    }

    await handlers.get('before_agent_start')?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, context)
    await handlers.get('session_before_compact')?.({}, context)

    expect(flushCalls).toBe(2)
    expect(warning).toHaveBeenCalledWith(
      '{"component":"powercontext.pi","event":"flush_memory","outcome":"invalid_response"}',
    )
  })

  it('keeps recalled context when independent prompt capture fails', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async (url: string, _init?: RequestInit) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Prior',
          content_bytes: 5,
        }))
      }
      throw new TypeError(`capture unavailable: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({
      systemPrompt: `Base instructions\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nPrior`,
    })
  })

  it('flushes a captured Source at the compaction boundary', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const fetch = scopeAwareFetch(async (url: string, _init?: RequestInit) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      if (url.endsWith('/v1/memory/flush')) return new Response(JSON.stringify(flushProgress(7)))
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const handlers = installExtension()
    const context = {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    }

    await handlers.get('before_agent_start')?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, context)
    await handlers.get('session_before_compact')?.({}, context)

    const flush = fetch.mock.calls.find(([url]) => url === 'http://127.0.0.1:8000/v1/memory/flush')
    expect(JSON.parse(String(flush?.[1]?.body))).toEqual({ scope_id: 'project:demo' })
  })

  it('retries an immediate flush after a transient failure', async () => {
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', 'true')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '4')
    let flushAttempts = 0
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      if (url.endsWith('/v1/memory/flush')) {
        flushAttempts += 1
        return flushAttempts === 1
          ? new Response(JSON.stringify({ error: { message: 'temporary failure' } }), { status: 500 })
          : new Response(JSON.stringify(flushProgress(7)))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })

    expect(flushAttempts).toBe(2)
  })

  it('retains a captured position for compaction after immediate flush retries fail', async () => {
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', 'true')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '1')
    let flushAttempts = 0
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      if (url.endsWith('/v1/memory/flush')) {
        flushAttempts += 1
        return flushAttempts === 1
          ? new Response(JSON.stringify({ error: { message: 'temporary failure' } }), { status: 500 })
          : new Response(JSON.stringify(flushProgress(7)))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const handlers = installExtension()
    const context = {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    }

    await handlers.get('before_agent_start')?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, context)
    expect(flushAttempts).toBe(1)

    await handlers.get('session_before_compact')?.({}, context)

    expect(flushAttempts).toBe(2)
  })

  it('keeps host compaction fail-open through the real ExtensionRunner', async () => {
    const vector = bestEffortCase('best_effort_fail_open')
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_MAX_CALLS', '1')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      if (url.endsWith('/v1/memory/flush')) return new Response(JSON.stringify({ current_cursor: 'malformed' }))
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const handlers = installExtension()
    const context = {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    }
    await handlers.get('before_agent_start')?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, context)

    let throwingHookCalls = 0
    const runnerHandlers = new Map([...handlers].map(([name, handler]) => [name, [handler]]))
    runnerHandlers.get('session_before_compact')?.push(async () => {
      throwingHookCalls += 1
      throw new Error('checkpoint failed')
    })
    const extension = {
      path: 'powercontext-test',
      resolvedPath: 'powercontext-test',
      sourceInfo: { kind: 'path', path: 'powercontext-test' },
      handlers: runnerHandlers,
      tools: new Map(),
      messageRenderers: new Map(),
      commands: new Map(),
      flags: new Map(),
      shortcuts: new Map(),
    }
    const runner = new ExtensionRunner(
      [extension] as never,
      createExtensionRuntime(),
      '/workspace/repo',
      {} as never,
      {} as never,
    )
    const errors: unknown[] = []
    runner.onError((error) => errors.push(error))

    const result = await runner.emit({
      type: 'session_before_compact',
      preparation: {},
      branchEntries: [],
      reason: 'manual',
      willRetry: false,
      signal: new AbortController().signal,
    } as never)

    expect(result).toBeUndefined()
    expect(throwingHookCalls).toBe(1)
    expect(errors).toHaveLength(1)
    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/memory/flush')).toBe(true)
    expect(vector.input.handler_outcome).toBe('throw')
    expect(vector.expected.host_continues).toBe(true)
  })

  it('does not persist a prompt when capture is disabled', async () => {
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const fetch = scopeAwareFetch(async () => new Response(JSON.stringify({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    })))
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')).toBe(false)
  })

  it('leaves prompt-time context to the gateway when prompt recall is off', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/sources/content')) return new Response(JSON.stringify({ position: 7 }))
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    const urls = fetch.mock.calls.map(([url]) => url)
    expect(urls).not.toContain('http://127.0.0.1:8000/v1/context/prepare')
    // Capture still follows its own setting.
    expect(urls).toContain('http://127.0.0.1:8000/v1/sources/content')
  })

  it('sends no request for a prompt when prompt recall and capture are both off', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'continue implementation',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    // Not even Scope resolution.
    expect(fetch).not.toHaveBeenCalled()
  })

  it('names the gateway conversation with the Pi session only while prompt recall is off', async () => {
    const context = (sessionId: string) => ({ sessionManager: { getSessionId: () => sessionId } })
    expect(installExtension().has('before_provider_headers')).toBe(false)

    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const beforeProviderHeaders = installExtension().get('before_provider_headers')
    const headers: Record<string, string | null> = { Authorization: 'Bearer gateway-key' }
    await beforeProviderHeaders?.({ headers }, context('019a2b3c-session'))
    expect(headers).toEqual({
      Authorization: 'Bearer gateway-key',
      'X-PowerContext-Conversation-ID': '019a2b3c-session',
    })

    // The gateway would ignore an id it cannot accept, so none is sent.
    for (const invalid of ['', 'has space', 'x'.repeat(257), 'sessão']) {
      const untouched: Record<string, string | null> = {}
      await beforeProviderHeaders?.({ headers: untouched }, context(invalid))
      expect(untouched).toEqual({})
    }
  })

  it('marks a compaction or branch summary internal instead of naming the conversation', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubGlobal('fetch', vi.fn())
    const handlers = installExtension()
    const context = { sessionManager: { getSessionId: () => 'session-42' } }
    const sent = async () => {
      const headers: Record<string, string | null> = {}
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return headers
    }
    const turn = { 'X-PowerContext-Conversation-ID': 'session-42' }
    const summary = { 'X-PowerContext-Turn': 'internal' }

    await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
    expect(await sent()).toEqual(summary)
    await handlers.get('session_compact')?.({}, context)
    expect(await sent()).toEqual(turn)

    await handlers.get('session_before_tree')?.({}, context)
    expect(await sent()).toEqual(summary)
    await handlers.get('session_tree')?.({}, context)
    expect(await sent()).toEqual(turn)

    // A cancelled or failed compaction emits no end event; the next turn is a conversation turn again.
    await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
    await handlers.get('turn_start')?.({}, context)
    expect(await sent()).toEqual(turn)
  })

  it('sends the workspace Scope only on requests to the gateway provider while prompt recall is off', async () => {
    const fetch = scopeAwareFetch(async (url: string) => {
      throw new Error(`unexpected request: ${url}`)
    }, 'scp_workspace')
    vi.stubGlobal('fetch', fetch)
    const context = {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42', getBranch: () => [] },
    }
    const providers: ProviderHeaders = new Map()
    const sent = async (handlers: Map<string, Handler>, provider: string, registered = providers) => {
      const headers = requestHeaders(registered, provider)
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return onWire(headers)
    }
    const resolutions = () => fetch.mock.calls.filter(([url]) => String(url).endsWith('/v1/scope-bindings/resolve'))

    // While prompt recall is on, the package neither marks the gateway provider nor handles headers.
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    expect(installExtension(providers).has('before_provider_headers')).toBe(false)
    expect(providers.size).toBe(0)

    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const handlers = installExtension(providers)
    expect([...providers.keys()]).toEqual(['powercontext-gateway'])
    await handlers.get('turn_start')?.({}, context)
    expect(await sent(handlers, 'powercontext-gateway')).toEqual({
      'X-PowerContext-Scope-ID': 'scp_workspace',
      'X-PowerContext-Conversation-ID': 'session-42',
    })
    // A provider that Pi calls directly gets no Scope.
    expect(await sent(handlers, 'openai')).toEqual({ 'X-PowerContext-Conversation-ID': 'session-42' })
    // A summary is checked in the same Scope, but is not a turn.
    await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
    expect(await sent(handlers, 'powercontext-gateway')).toEqual({
      'X-PowerContext-Scope-ID': 'scp_workspace',
      'X-PowerContext-Turn': 'internal',
    })
    expect(resolutions()).toHaveLength(1)

    // The next prompt resolves the Scope again, so a changed binding applies to it.
    await handlers.get('turn_start')?.({}, context)
    await handlers.get('message_start')?.({ message: { role: 'user', content: 'next' } }, context)
    await sent(handlers, 'powercontext-gateway')
    await sent(handlers, 'powercontext-gateway')
    expect(resolutions()).toHaveLength(2)

    // Without the setting, no provider is marked, no request carries a Scope and none is resolved.
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', '')
    const unmarked: ProviderHeaders = new Map()
    expect(await sent(installExtension(unmarked), 'powercontext-gateway', unmarked)).toEqual({
      'X-PowerContext-Conversation-ID': 'session-42',
    })
    expect(unmarked.size).toBe(0)
    expect(resolutions()).toHaveLength(2)
  })

  it('resolves the Scope again for a queued prompt and once for a tool loop', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    // Each resolution returns the binding's current Scope, which changes while the agent runs.
    const bindings = ['scp_first', 'scp_steer', 'scp_follow']
    const fetch = vi.fn(async (url: string) => {
      if (!url.endsWith('/v1/scope-bindings/resolve')) throw new Error(`unexpected request: ${url}`)
      return new Response(JSON.stringify({ scope_id: bindings.shift() }))
    })
    vi.stubGlobal('fetch', fetch)
    const providers: ProviderHeaders = new Map()
    const handlers = installExtension(providers)
    const context = {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42', getBranch: () => [] },
    }
    const scope = async () => {
      const headers = requestHeaders(providers, 'powercontext-gateway')
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return headers['X-PowerContext-Scope-ID']
    }
    const message = (role: string) => handlers.get('message_start')?.({ message: { role, content: 'text' } }, context)

    // The prompt itself goes through before_agent_start and the agent loop's user message_start.
    await handlers.get('before_agent_start')?.({ prompt: 'first', systemPrompt: 'Base' }, context)
    await handlers.get('turn_start')?.({}, context)
    await message('user')
    expect(await scope()).toBe('scp_first')
    // Its tool loop: the assistant's tool call and the tool result start no new prompt.
    await message('assistant')
    await message('toolResult')
    expect(await scope()).toBe('scp_first')
    await message('assistant')
    await message('toolResult')
    expect(await scope()).toBe('scp_first')
    expect(fetch).toHaveBeenCalledTimes(1)

    // A steer prompt queued during the run reaches the loop only as a user message_start, without before_agent_start.
    await message('user')
    expect(await scope()).toBe('scp_steer')
    // So does a follow-up prompt queued for after the run.
    await message('user')
    expect(await scope()).toBe('scp_follow')
    expect(fetch).toHaveBeenCalledTimes(3)
  })

  it('sends the Scope according to the provider of the request, whatever model the session selects meanwhile', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    vi.stubGlobal('fetch', scopeAwareFetch(async (url: string) => {
      throw new Error(`unexpected request: ${url}`)
    }, 'scp_workspace'))
    const providers: ProviderHeaders = new Map()
    const handlers = installExtension(providers)
    // The session's model selection, which another extension or the user can change while a request is under way.
    let selected = 'powercontext-gateway'
    const context = {
      cwd: '/workspace/repo',
      get model() {
        return { provider: selected, id: 'approved-model' }
      },
      sessionManager: { getSessionId: () => 'session-42' },
    }
    const sent = async (provider: string) => {
      const headers = requestHeaders(providers, provider)
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return onWire(headers)
    }
    const turn = { 'X-PowerContext-Conversation-ID': 'session-42' }
    const summary = { 'X-PowerContext-Turn': 'internal' }
    const scope = { 'X-PowerContext-Scope-ID': 'scp_workspace' }

    // Pi fixes a run's first model before agent_start; another extension's agent_start handler then selects a
    // different model, before turn_start and the prompt's message_start.
    const run = async (requestModel: string, switchedTo: string) => {
      selected = requestModel
      selected = switchedTo
      await handlers.get('turn_start')?.({}, context)
      await handlers.get('message_start')?.({ message: { role: 'user', content: 'next' } }, context)
      return sent(requestModel)
    }
    expect(await run('powercontext-gateway', 'direct')).toEqual({ ...scope, ...turn })
    expect(await run('direct', 'powercontext-gateway')).toEqual(turn)

    // A selection changed in an awaited hook after Pi fixed a summary's model leaves the summary's request as it is.
    const compaction = async (requestModel: string, switchedTo: string) => {
      selected = requestModel
      await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
      selected = switchedTo
      const headers = await sent(requestModel)
      await handlers.get('session_compact')?.({}, context)
      return headers
    }
    expect(await compaction('powercontext-gateway', 'direct')).toEqual({ ...scope, ...summary })
    expect(await compaction('direct', 'powercontext-gateway')).toEqual(summary)

    const branchSummary = async (requestModel: string, switchedTo: string) => {
      selected = requestModel
      await handlers.get('session_before_tree')?.({}, context)
      selected = switchedTo
      const headers = await sent(requestModel)
      await handlers.get('session_tree')?.({}, context)
      return headers
    }
    expect(await branchSummary('powercontext-gateway', 'direct')).toEqual({ ...scope, ...summary })
    expect(await branchSummary('direct', 'powercontext-gateway')).toEqual(summary)

    // The marker is recognized in any letter case and is never sent.
    const recased = Object.fromEntries(
      Object.entries(requestHeaders(providers, 'powercontext-gateway')).map(([name, value]) => [name.toUpperCase(), value]),
    )
    await handlers.get('before_provider_headers')?.({ headers: recased }, context)
    expect(onWire(recased)).toEqual({ ...scope, ...turn })
  })

  it.each([
    [
      'the binding lookup fails',
      async () => new Response(JSON.stringify({ error: { code: 'scope_not_found' } }), { status: 404 }),
      '{"component":"powercontext.pi","event":"gateway_scope","outcome":"invalid_response","http_status":404,"error_code":"scope_not_found"}',
    ],
    [
      'the Server cannot be reached',
      async () => {
        throw new TypeError('fetch failed')
      },
      '{"component":"powercontext.pi","event":"gateway_scope","outcome":"server_unavailable","recovery":"powercontext doctor"}',
    ],
  ])('marks a gateway request internal when %s, instead of leaving it to the default Scope', async (
    _case,
    resolve,
    diagnostic,
  ) => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    vi.stubGlobal('fetch', vi.fn(resolve))
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const providers: ProviderHeaders = new Map()
    const handlers = installExtension(providers)
    const context = {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42' },
    }
    const sent = async (provider: string) => {
      const headers = requestHeaders(providers, provider)
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return onWire(headers)
    }

    await handlers.get('turn_start')?.({}, context)
    // Neither the Scope nor the conversation is named, so the gateway neither prepares nor captures the turn.
    expect(await sent('powercontext-gateway')).toEqual({ 'X-PowerContext-Turn': 'internal' })
    // A provider that Pi calls directly reads no Scope, so its request is unchanged.
    expect(await sent('openai')).toEqual({ 'X-PowerContext-Conversation-ID': 'session-42' })
    expect(warning.mock.calls).toEqual([[diagnostic]])
  })

  it.each([
    ['a comma', 'scp_team,ops'],
    ['non-ASCII characters', '团队'],
  ])('marks a gateway request internal for a Scope ID with %s', async (_case, scopeId) => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ scope_id: scopeId }))))
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const providers: ProviderHeaders = new Map()
    const handlers = installExtension(providers)
    const context = {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42' },
    }
    const request = async () => {
      const headers = requestHeaders(providers, 'powercontext-gateway')
      await handlers.get('before_provider_headers')?.({ headers }, context)
      return onWire(headers)
    }

    // Two requests of one tool loop, then a branch summary, all with the same resolution.
    await handlers.get('turn_start')?.({}, context)
    await expect(request()).resolves.toEqual({ 'X-PowerContext-Turn': 'internal' })
    await expect(request()).resolves.toEqual({ 'X-PowerContext-Turn': 'internal' })
    await handlers.get('session_before_tree')?.({}, context)
    await expect(request()).resolves.toEqual({ 'X-PowerContext-Turn': 'internal' })

    expect(warning.mock.calls).toEqual([[
      '{"component":"powercontext.pi","event":"gateway_scope","outcome":"skipped","reason":"scope_id_unsupported"}',
    ]])
  })

  it('sends a Scope ID that the gateway accepts', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    vi.stubEnv('POWERCONTEXT_PI_DIAGNOSTICS', 'stderr')
    const scopeId = `!team~${'a'.repeat(250)}`
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ scope_id: scopeId }))))
    const warning = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const providers: ProviderHeaders = new Map()
    const handlers = installExtension(providers)
    const headers = requestHeaders(providers, 'powercontext-gateway')
    const context = {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42' },
    }

    await handlers.get('turn_start')?.({}, context)
    await handlers.get('before_provider_headers')?.({ headers }, context)

    expect(scopeId).toHaveLength(256)
    expect(onWire(headers)).toEqual({
      'X-PowerContext-Scope-ID': scopeId,
      'X-PowerContext-Conversation-ID': 'session-42',
    })
    expect(warning).not.toHaveBeenCalled()
  })

  it('does not persist a secret-looking prompt', async () => {
    const fetch = scopeAwareFetch(async () => new Response(JSON.stringify({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    })))
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'use sk-live-secret for this request',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')).toBe(false)
    expect(JSON.stringify(fetch.mock.calls)).not.toContain('sk-live-secret')
  })

  it('does not persist a prompt containing a conventional password assignment', async () => {
    const fetch = scopeAwareFetch(async () => new Response(JSON.stringify({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    })))
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'password = hunter2',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')).toBe(false)
  })

  it('captures ordinary text containing marker-like substrings', async () => {
    const fetch = scopeAwareFetch(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) return new Response('{}')
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'use risk-based prioritization',
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')).toBe(true)
  })

  it('does not persist a prompt above the source size limit', async () => {
    const fetch = scopeAwareFetch(async () => new Response(JSON.stringify({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    })))
    vi.stubGlobal('fetch', fetch)
    const beforeAgentStart = installExtension().get('before_agent_start')

    await expect(beforeAgentStart?.({
      prompt: 'x'.repeat(200_001),
      systemPrompt: 'Base instructions',
    }, {
      cwd: '/workspace/repo',
      sessionManager: {
        getSessionId: () => 'session-42',
        getBranch: () => [],
      },
    })).resolves.toEqual({ systemPrompt: `Base instructions\n\n${GUIDANCE}` })

    expect(fetch.mock.calls.some(([url]) => url === 'http://127.0.0.1:8000/v1/sources/content')).toBe(false)
  })
})

describe('PowerContext Pi rejected configuration', () => {
  const SAVED_FILE = 'saved client configuration (POWERCONTEXT_CLIENT_CONFIG_FILE, default '
    + '~/.config/powercontext/clients.json)'
  // In the order in which the loader selects them.
  const SERVER_URL_VARIABLES = [
    'POWERCONTEXT_PI_BASE_URL',
    'POWERCONTEXT_PI_SERVER_URL',
    'POWERCONTEXT_PI_ENDPOINT',
    'POWERCONTEXT_CLIENT_SERVER_URL',
  ]
  let home: string

  beforeEach(() => {
    home = mkdtempSync(join(tmpdir(), 'powercontext-pi-notice-'))
    vi.stubEnv('HOME', home)
    vi.stubEnv('POWERCONTEXT_CLIENT_CONFIG_FILE', join(home, 'clients.json'))
  })

  afterEach(() => rmSync(home, { recursive: true, force: true }))

  function saveClientConfiguration(contents: string): void {
    writeFileSync(join(home, 'clients.json'), contents)
  }

  /** Loads the extension and starts a session; returns the notifications and the lines written to standard error. */
  async function startSession(hasUI = true): Promise<{ notifications: unknown[][]; stderr: unknown[][] }> {
    const notify = vi.fn()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
    const write = vi.spyOn(process.stdout, 'write')
    const handlers = installExtension()
    expect(notify).not.toHaveBeenCalled()
    expect(warn).not.toHaveBeenCalled()
    await handlers.get('session_start')?.({ type: 'session_start', reason: 'startup' }, { hasUI, ui: { notify } })
    await handlers.get('before_agent_start')?.({ prompt: 'hello', systemPrompt: 'Base' }, {
      cwd: '/workspace/repo',
      sessionManager: { getSessionId: () => 'session-42', getBranch: () => [] },
    })
    expect(log).not.toHaveBeenCalled()
    expect(write).not.toHaveBeenCalled()
    return { notifications: notify.mock.calls, stderr: warn.mock.calls }
  }

  it.each([
    ['POWERCONTEXT_PI_PROMPT_RECALL', 'ture',
      'POWERCONTEXT_PI_PROMPT_RECALL must be a boolean (true/false, 1/0, yes/no, on/off)'],
    ['POWERCONTEXT_PI_ALLOW_INSECURE_HTTP', 'ture',
      'POWERCONTEXT_PI_ALLOW_INSECURE_HTTP must be a boolean (true/false, 1/0, yes/no, on/off)'],
    ['POWERCONTEXT_PI_MAX_BYTES', '99999', 'POWERCONTEXT_PI_MAX_BYTES must be an integer between 512 and 32768'],
    ['POWERCONTEXT_PI_REQUEST_TIMEOUT_MS', '29999',
      'POWERCONTEXT_PI_REQUEST_TIMEOUT_MS must not exceed POWERCONTEXT_PI_HTTP_BUDGET_MS'],
    ['POWERCONTEXT_PI_CONTEXT_ASSEMBLY', '[secret-value', 'POWERCONTEXT_PI_CONTEXT_ASSEMBLY must be a JSON object'],
    ['POWERCONTEXT_PI_BASE_URL', 'secret-value', 'POWERCONTEXT_PI_BASE_URL must be a valid HTTP(S) URL'],
    ['POWERCONTEXT_PI_BASE_URL', 'ftp://secret-value.test', 'POWERCONTEXT_PI_BASE_URL must use HTTP or HTTPS'],
    ['POWERCONTEXT_PI_BASE_URL', 'https://user:secret-value@memory.test',
      'POWERCONTEXT_PI_BASE_URL must not contain credentials, a query, or a fragment'],
    ['POWERCONTEXT_CLIENT_SERVER_URL', 'http://secret-value.test',
      'POWERCONTEXT_CLIENT_SERVER_URL must use HTTPS outside loopback, unless POWERCONTEXT_PI_ALLOW_INSECURE_HTTP=true '
      + 'permits plaintext HTTP'],
  ])('warns once when %s is %s, without repeating the value', async (name, value, reason) => {
    vi.stubEnv(name, value)

    const { notifications, stderr } = await startSession()

    expect(notifications).toEqual([
      [`The PowerContext extension is off for this session. ${reason}. Correct it, then restart Pi.`, 'warning'],
    ])
    expect(String(notifications[0]?.[0])).not.toContain(value)
    expect(stderr).toEqual([])
  })

  it.each([
    ['secret-value', `The ${SAVED_FILE} must be valid JSON`],
    ['{"token": "secret-value"}', `The ${SAVED_FILE} must have version 1`],
    ['{"version": 1, "hosts": "secret-value"}', `hosts in the ${SAVED_FILE} must be an object`],
    ['{"version": 1, "hosts": {"pi": "secret-value"}}',
      `The pi entry in the ${SAVED_FILE} must be an object`],
    ['{"version": 1, "hosts": {"pi": {"server_url": ["secret-value"]}}}',
      `server_url in the ${SAVED_FILE} must be a non-empty string`],
    ['{"version": 1, "hosts": {"pi": {"allow_insecure_http": "secret-value"}}}',
      `allow_insecure_http in the ${SAVED_FILE} must be true or false`],
    ['{"version": 1, "hosts": {"pi": {"server_url": "secret-value"}}}',
      `server_url in the ${SAVED_FILE} must be a valid HTTP(S) URL`],
    ['{"version": 1, "hosts": {"pi": {"server_url": "http://secret-value.test"}}}',
      `server_url in the ${SAVED_FILE} must use HTTPS outside loopback, unless `
      + 'POWERCONTEXT_PI_ALLOW_INSECURE_HTTP=true permits plaintext HTTP'],
  ])('warns once about the saved client configuration %s, without repeating its contents', async (contents, reason) => {
    saveClientConfiguration(contents)

    const { notifications } = await startSession()

    expect(notifications).toEqual([
      [`The PowerContext extension is off for this session. ${reason}. Correct it, then restart Pi.`, 'warning'],
    ])
    expect(String(notifications[0]?.[0])).not.toContain('secret-value')
  })

  it.each(SERVER_URL_VARIABLES)('names %s when the rejected Server URL comes from it', async (selected) => {
    // A blank variable before the selected one is ignored, and a valid URL after it is not used.
    const position = SERVER_URL_VARIABLES.indexOf(selected)
    SERVER_URL_VARIABLES.forEach((name, index) => vi.stubEnv(name, index < position ? ' ' : 'https://memory.test'))
    vi.stubEnv(selected, 'demo:secret-value')
    saveClientConfiguration('{"version": 1, "hosts": {"pi": {"server_url": "https://memory.test"}}}')

    const { notifications } = await startSession()

    expect(notifications).toEqual([[
      `The PowerContext extension is off for this session. ${selected} must use HTTP or HTTPS. `
      + 'Correct it, then restart Pi.',
      'warning',
    ]])
  })

  it('names the saved server_url when only it is invalid and a variable overrides it', async () => {
    vi.stubEnv('POWERCONTEXT_PI_BASE_URL', 'https://memory.test')
    saveClientConfiguration('{"version": 1, "hosts": {"pi": {"server_url": "ftp://secret-value.test"}}}')

    const { notifications } = await startSession()

    expect(notifications).toEqual([[
      `The PowerContext extension is off for this session. server_url in the ${SAVED_FILE} must use HTTP or HTTPS. `
      + 'Correct it, then restart Pi.',
      'warning',
    ]])
  })

  it('does not name the path of an unreadable saved client configuration', async () => {
    // Reading a directory fails with an error that is not ENOENT.
    vi.stubEnv('POWERCONTEXT_CLIENT_CONFIG_FILE', home)

    const { notifications } = await startSession()

    expect(notifications).toEqual([[
      `The PowerContext extension is off for this session. The ${SAVED_FILE} cannot be read. Correct it, then restart Pi.`,
      'warning',
    ]])
  })

  it('does not quote an error it does not know', () => {
    const generic = 'The PowerContext extension is off for this session. The configuration could not be '
      + 'loaded. Correct it, then restart Pi.'
    expect(configurationWarning(new Error("ENOENT: no such file or directory, open '/home/secret-value'"))).toBe(generic)
    expect(configurationWarning(new Error('POWERCONTEXT_PI_MAX_BYTES must be a boolean, not secret-value'))).toBe(generic)
    expect(configurationWarning('secret-value')).toBe(generic)
  })

  it('warns once per session when Pi repeats session_start for it', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'ture')
    const notify = vi.fn()

    // Pi loads the extension again for each session. In RPC mode, Pi 0.82.1 sends session_start twice for a new one.
    for (const [reason, events, warnings] of [['startup', 1, 1], ['new', 2, 2], ['new', 2, 3]] as const) {
      const handlers = installExtension()
      for (let event = 0; event < events; event += 1) {
        await handlers.get('session_start')?.({ type: 'session_start', reason }, { hasUI: true, ui: { notify } })
      }
      expect(notify).toHaveBeenCalledTimes(warnings)
    }
  })

  it('writes the warning to standard error when Pi has no UI', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'ture')

    const { notifications, stderr } = await startSession(false)

    expect(notifications).toEqual([])
    expect(stderr).toEqual([[
      'The PowerContext extension is off for this session. POWERCONTEXT_PI_PROMPT_RECALL must be a boolean '
      + '(true/false, 1/0, yes/no, on/off). Correct it, then restart Pi.',
    ]])
  })

  it.each([true, false])('shows nothing for a valid configuration (UI: %s)', async (hasUI) => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network unavailable')))
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'off')
    saveClientConfiguration('{"version": 1, "hosts": {"pi": {"server_url": "https://memory.test"}}}')

    expect(await startSession(hasUI)).toEqual({ notifications: [], stderr: [] })
  })
})
