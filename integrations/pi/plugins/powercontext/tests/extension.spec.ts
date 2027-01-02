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

import { fauxAssistantMessage, fauxProvider } from '@earendil-works/pi-ai'
import {
  createAgentSession, createExtensionRuntime, createSyntheticSourceInfo, DefaultResourceLoader, ExtensionRunner,
  ModelRuntime, SessionManager, SettingsManager,
} from '@earendil-works/pi-coding-agent'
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

type RegisteredCommand = {
  description?: string
  handler: (args: string, context: Record<string, unknown>) => Promise<void>
}
type RegisteredTool = {
  name: string
  execute: (
    toolCallId: string,
    params: Record<string, unknown>,
    signal: AbortSignal | undefined,
    onUpdate: unknown,
    context: Record<string, unknown>,
  ) => Promise<{ content: Array<{ text: string }> }>
}

/** Installs the extension; `providers` receives the headers it registers per Pi provider. */
function mountExtension(providers: ProviderHeaders = new Map(), factory = powercontextPi) {
  const handlers = new Map<string, Handler>()
  const commands = new Map<string, RegisteredCommand>()
  const tools = new Map<string, RegisteredTool>()
  factory({
    on: (event: string, handler: Handler) => handlers.set(event, handler),
    registerCommand: (name: string, options: RegisteredCommand) => commands.set(name, options),
    registerTool: (tool: RegisteredTool) => tools.set(tool.name, tool),
    // Like Pi, a registration's headers replace those of an earlier registration of the same provider.
    registerProvider: (name: string, config: { headers?: Record<string, string> }) => {
      if (config.headers) providers.set(name, config.headers)
    },
  } as never)
  const input = handlers.get('input')
  const start = handlers.get('before_agent_start')
  if (input && start) {
    handlers.set('before_agent_start', async (event, ctx) => {
      const result = await input({ text: event.prompt, source: 'interactive' }, ctx) as { images?: unknown[] } | undefined
      return start({ ...event, images: result?.images }, ctx)
    })
  }
  return { handlers, commands, tools }
}

function installExtension(providers: ProviderHeaders = new Map()): Map<string, Handler> {
  return mountExtension(providers).handlers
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

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

describe('PowerContext Pi extension', () => {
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

describe('PowerContext Pi session capture pause and resume', () => {
  function createSessionContext(sessionId: string, branch: unknown[] = []) {
    const notifications: Array<{ message: string; level: 'info' | 'error' }> = []
    const confirm = vi.fn(async () => true)
    const context = {
      cwd: '/workspace/repo',
      hasUI: true,
      isIdle: () => true,
      sessionManager: {
        getSessionId: () => sessionId,
        getBranch: () => branch,
      },
      ui: {
        confirm,
        notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
      },
    }
    return { context, notifications, confirm }
  }

  function captureFetch(captured: string[]) {
    return scopeAwareFetch(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/sources/content')) {
        captured.push(JSON.parse(String(init?.body)).content)
        return new Response(JSON.stringify({ position: captured.length }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
  }

  it('captures A and C once each, never backfills B, and isolates a second session', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release-demo')
    const captured: Array<{ content: string; session_id: string }> = []
    const flushedScopes: string[] = []
    vi.stubGlobal('fetch', scopeAwareFetch(async (url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body))
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Prior release policy',
          content_bytes: 20,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        captured.push({ content: body.content, session_id: body.metadata.session_id })
        return new Response(JSON.stringify({ position: captured.length }))
      }
      if (url.endsWith('/v1/memory/flush')) {
        flushedScopes.push(body.scope_id)
        return new Response(JSON.stringify(flushProgress(captured.length)))
      }
      throw new Error(`unexpected request: ${url}`)
    }, 'project:release-demo'))

    const session1 = mountExtension()
    const s1Branch: unknown[] = []
    const s1 = createSessionContext('session-1', s1Branch)
    const pc1 = session1.commands.get('pc')!.handler
    const turn = async (session: ReturnType<typeof mountExtension>, context: Record<string, unknown>, prompt: string) => {
      return session.handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, context)
    }
    const recalled = { systemPrompt: `Base\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nPrior release policy` }

    expect(await turn(session1, s1.context, 'We normally release on Wednesday')).toEqual(recalled)
    s1Branch.push({ type: 'message', message: { role: 'user' } })
    await session1.handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, s1.context)
    expect(flushedScopes).toEqual(['project:release-demo'])

    await pc1('capture pause', s1.context)
    await pc1('capture status', s1.context)
    expect(s1.notifications.at(-1)?.message).toContain('capture=paused (session=paused, global=enabled)')

    expect(await turn(session1, s1.context, 'What if we moved to Thursday?')).toEqual(recalled)
    s1Branch.push({ type: 'message', message: { role: 'user' } })
    await session1.handlers.get('agent_end')?.({}, s1.context)
    await session1.handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, s1.context)
    expect(flushedScopes).toHaveLength(1)

    const session2 = mountExtension()
    const s2 = createSessionContext('session-2')
    await session2.commands.get('pc')!.handler('capture status', s2.context)
    expect(s2.notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')

    await pc1('capture resume', s1.context)
    await pc1('capture status', s1.context)
    expect(s1.notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')
    await turn(session1, s1.context, 'Friday is confirmed for the release')
    await session1.handlers.get('session_shutdown')?.({}, s1.context)

    await pc1('capture pause', s1.context)
    await turn(session2, s2.context, 'Session 2 independent update')
    expect(captured).toEqual([
      { content: 'We normally release on Wednesday', session_id: 'session-1' },
      { content: 'Friday is confirmed for the release', session_id: 'session-1' },
      { content: 'Session 2 independent update', session_id: 'session-2' },
    ])
  })

  it('uses turn-start state so in-flight turns finish after pause and mid-turn resume never backfills a paused turn', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const capturedPrompts: string[] = []
    const flushCalls: unknown[] = []
    let releasePrepare: (() => void) | undefined
    let prepareStarted: (() => void) | undefined

    vi.stubGlobal('fetch', scopeAwareFetch(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {}
      if (url.endsWith('/v1/context/prepare')) {
        prepareStarted?.()
        await new Promise<void>((resolve) => { releasePrepare = resolve })
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Recalled',
          content_bytes: 8,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        capturedPrompts.push(body.content)
        return new Response(JSON.stringify({ position: capturedPrompts.length }))
      }
      if (url.endsWith('/v1/memory/flush')) {
        flushCalls.push(body)
        return new Response(JSON.stringify(flushProgress(capturedPrompts.length)))
      }
      throw new Error(`unexpected request: ${url}`)
    }))

    const { handlers, commands } = mountExtension()
    const pc = commands.get('pc')!.handler
    const { context } = createSessionContext('session-inflight')
    const turnWhile = async (prompt: string, command: string) => {
      const started = new Promise<void>((resolve) => { prepareStarted = resolve })
      const turn = handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, context)
      await started
      await pc(command, context)
      releasePrepare?.()
      await turn
      await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
    }

    await turnWhile('Submitted before pause', 'capture pause')
    expect(capturedPrompts).toEqual(['Submitted before pause'])
    expect(flushCalls).toHaveLength(1)

    await turnWhile('Submitted while paused', 'capture resume')
    await handlers.get('session_shutdown')?.({}, context)
    expect(capturedPrompts).toEqual(['Submitted before pause'])
    expect(flushCalls).toHaveLength(1)
  })

  it('keeps each Pi submission separate across rejection, expansion, delayed listeners and overlapping preflight', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const captured: string[] = []
    vi.stubGlobal('fetch', captureFetch(captured))
    vi.spyOn(console, 'log').mockImplementation(() => {})
    const home = mkdtempSync(join(tmpdir(), 'pc-pi-input-'))
    const settingsManager = SettingsManager.inMemory()
    const model = fauxProvider({ tokensPerSecond: Infinity })
    const template = join(home, 'plan.md')
    let delayInput: Promise<void> | undefined
    let delayStart: (() => Promise<void>) | undefined
    const resourceLoader = new DefaultResourceLoader({
      cwd: home, agentDir: home, settingsManager,
      noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
      promptsOverride: () => ({
        prompts: [{
          name: 'plan', description: '', content: 'Plan: $@', filePath: template,
          sourceInfo: createSyntheticSourceInfo(template, { source: 'test' }),
        }],
        diagnostics: [],
      }),
      extensionFactories: [
        (pi) => {
          pi.on('input', () => delayInput)
          pi.on('before_agent_start', () => delayStart?.())
        },
        powercontextPi,
      ],
    })
    let session: Awaited<ReturnType<typeof createAgentSession>>['session'] | undefined
    try {
      await resourceLoader.reload()
      const modelRuntime = await ModelRuntime.create({ authPath: join(home, 'auth.json'), modelsPath: null })
      modelRuntime.registerNativeProvider(model.provider)
      ;({ session } = await createAgentSession({
        cwd: home, agentDir: home, model: { ...model.getModel(), provider: 'unconfigured' }, noTools: 'builtin',
        sessionManager: SessionManager.inMemory(home), settingsManager, resourceLoader, modelRuntime,
      }))
      const prompt = (text: string) => session!.prompt(text, { source: 'rpc' })
      const pause = () => prompt('/pc capture pause')
      const resume = () => prompt('/pc capture resume')
      model.setResponses(Array.from({ length: 9 }, () => fauxAssistantMessage('ok')))

      await expect(prompt('Plan: Thursday')).rejects.toThrow(/API key/)
      await session.setModel(model.getModel())
      await pause()
      await prompt('/plan Thursday')
      expect(captured).toEqual([])

      let releaseInput!: () => void
      delayInput = new Promise<void>((resolve) => { releaseInput = resolve })
      const delayed = prompt('/plan Saturday')
      await resume()
      await new Promise<void>((resolve) => setImmediate(resolve))
      releaseInput()
      await delayed
      expect(captured).toEqual([])

      const holdTurn = async (text: string) => {
        let release!: () => void
        const blocked = new Promise<void>((resolve) => { release = resolve })
        const waiting = new Promise<void>((resolve) => {
          delayStart = () => {
            resolve()
            return blocked
          }
        })
        const turn = prompt(text)
        await waiting
        delayStart = undefined
        return async () => {
          release()
          await turn
        }
      }

      await pause()
      const finishExpanded = await holdTurn('/plan Thursday instead?')
      await resume()
      await finishExpanded()
      expect(captured).toEqual([])

      const finishActive = await holdTurn('Same text')
      await pause()
      const finishPaused = await holdTurn('Same text')
      await finishActive()
      expect(captured).toEqual([])
      await resume()
      await finishPaused()
      expect(captured).toEqual([])

      const finishFirst = await holdTurn('First while enabled')
      const finishSecond = await holdTurn('Second while enabled')
      await finishFirst()
      await finishSecond()
      expect(captured).toEqual(['First while enabled', 'Second while enabled'])

      await pause()
      await Promise.all([prompt('/plan Sunday'), resume()])
      await prompt('/plan Friday')
      expect(captured).toEqual(['First while enabled', 'Second while enabled', 'Plan: Friday'])
      expect(model.state.callCount).toBe(9)
    } finally {
      session?.dispose()
      rmSync(home, { recursive: true, force: true })
    }
  })

  it('captures only the submission that starts a turn when another extension reuses its attachments', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const captured: string[] = []
    vi.stubGlobal('fetch', captureFetch(captured))
    vi.spyOn(console, 'log').mockImplementation(() => {})
    const home = mkdtempSync(join(tmpdir(), 'pc-pi-attach-'))
    const settingsManager = SettingsManager.inMemory()
    const model = fauxProvider({ tokensPerSecond: Infinity })
    const resourceLoader = new DefaultResourceLoader({
      cwd: home, agentDir: home, settingsManager,
      noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
      extensionFactories: [
        powercontextPi,
        (pi) => {
          let deferred: unknown[] | undefined
          pi.on('input', (event) => {
            if (event.text === '!defer') {
              deferred = event.images
              return { action: 'handled' }
            }
            if (event.text.startsWith('!send ')) {
              return { action: 'transform', text: event.text.slice('!send '.length), images: deferred as never }
            }
            return { action: 'transform', text: event.text.trim(), images: event.images }
          })
        },
      ],
    })
    let session: Awaited<ReturnType<typeof createAgentSession>>['session'] | undefined
    try {
      await resourceLoader.reload()
      const modelRuntime = await ModelRuntime.create({ authPath: join(home, 'auth.json'), modelsPath: null })
      modelRuntime.registerNativeProvider(model.provider)
      ;({ session } = await createAgentSession({
        cwd: home, agentDir: home, model: model.getModel(), noTools: 'builtin',
        sessionManager: SessionManager.inMemory(home), settingsManager, resourceLoader, modelRuntime,
      }))
      const image = { type: 'image' as const, data: 'aGVsbG8=', mimeType: 'image/png' }
      const prompt = (text: string, images?: typeof image[]) => session!.prompt(text, { source: 'rpc', images })
      model.setResponses(Array.from({ length: 2 }, () => fauxAssistantMessage('ok')))

      await prompt(' We normally release on Wednesday ', [image])
      expect(captured).toEqual(['We normally release on Wednesday'])

      await prompt('!defer', [image])
      await prompt('/pc capture pause')
      await prompt('!send What if we moved to Thursday?')
      expect(session.messages.filter((message) => message.role === 'user').at(-1)?.content).toEqual([
        { type: 'text', text: 'What if we moved to Thursday?' }, image,
      ])
      expect(captured).toEqual(['We normally release on Wednesday'])
      expect(model.state.callCount).toBe(2)
    } finally {
      session?.dispose()
      rmSync(home, { recursive: true, force: true })
    }
  })

  it.each([true, false])('resumes after TUI compaction with a queued prompt: %s', async (queued) => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const captured: string[] = []
    vi.stubGlobal('fetch', captureFetch(captured))
    const { handlers, commands } = mountExtension()
    const { context } = createSessionContext('session-compact')
    const onTerminalInput = vi.fn((_listener: () => void) => vi.fn())
    const ctx = { ...context, mode: 'tui', ui: { ...context.ui, onTerminalInput } }
    const pc = commands.get('pc')!.handler
    const turn = (prompt: string) => handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, ctx)

    await pc('capture pause', ctx)
    await handlers.get('session_before_compact')!({ reason: 'manual', signal: new AbortController().signal }, ctx)
    await pc('capture resume', ctx)
    const nextKey = onTerminalInput.mock.calls[0]![0]
    nextKey()
    await handlers.get('session_compact')!({ reason: 'manual' }, ctx)
    if (queued) await turn('Queued while paused')
    nextKey()
    await turn('Submitted after compaction')
    expect(captured).toEqual(['Submitted after compaction'])
  })

  it('never captures /pc command text that falls through to the prompt path', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const capturedPrompts: string[] = []
    vi.stubGlobal('fetch', captureFetch(capturedPrompts))

    const { handlers } = mountExtension()
    const { context } = createSessionContext('session-fallthrough')
    for (const prompt of [' /pc capture pause', '/pc:1 capture resume', '/pc remember the launch code', '/pc', '/pcx is a tool'])
      await handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, context)

    expect(capturedPrompts).toEqual(['/pcx is a tool'])
  })

  it.each(['false', 'true'])('never queues paused turns for capture or flush (flushOnCapture=%s)', async (flushOnCapture) => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', flushOnCapture)
    const requests: string[] = []
    vi.stubGlobal('fetch', scopeAwareFetch(async (url: string) => {
      requests.push(new URL(url).pathname)
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      throw new Error(`unexpected write request while paused: ${url}`)
    }))

    const { handlers, commands } = mountExtension()
    const pc = commands.get('pc')!.handler
    const { context } = createSessionContext('session-no-queue')

    await pc('capture pause', context)
    await handlers.get('before_agent_start')?.({ prompt: 'Paused input', systemPrompt: 'Base' }, context)
    await handlers.get('agent_end')?.({}, context)
    await handlers.get('session_before_compact')?.({ signal: new AbortController().signal }, context)
    await handlers.get('session_before_switch')?.({}, context)
    await handlers.get('session_shutdown')?.({}, context)
    await pc('capture resume', context)
    await handlers.get('session_shutdown')?.({}, context)

    expect(requests).toEqual(['/v1/context/prepare'])
  })

  it('keeps explicit remember confirmation, /pc search, and independent gateway headers intact while paused', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    vi.stubEnv('POWERCONTEXT_PI_GATEWAY_PROVIDER', 'powercontext-gateway')
    const paths: string[] = []
    vi.stubGlobal('fetch', scopeAwareFetch(async (url: string) => {
      const path = new URL(url).pathname
      paths.push(path)
      if (path === '/v1/memory/search') return new Response(JSON.stringify({ items: [] }))
      if (path === '/v1/memory/remember') return new Response(JSON.stringify({ entry: { text: 'Explicit save' } }))
      throw new Error(`unexpected request: ${url}`)
    }))

    const providers: ProviderHeaders = new Map()
    const { handlers, commands, tools } = mountExtension(providers)
    const pc = commands.get('pc')!.handler
    const { context, confirm } = createSessionContext('session-explicit')

    await pc('capture pause', context)
    await handlers.get('before_agent_start')?.({ prompt: 'Paused turn', systemPrompt: 'Base' }, context)
    expect(paths).toEqual([])

    const headers = requestHeaders(providers, 'powercontext-gateway')
    await handlers.get('before_provider_headers')?.({ headers }, context)
    expect(onWire(headers)).toEqual({
      'X-PowerContext-Scope-ID': 'project:demo',
      'X-PowerContext-Conversation-ID': 'session-explicit',
    })

    await pc('search prior', context)
    expect(paths).toEqual(['/v1/memory/search'])

    const rememberTool = tools.get('pc_remember')!
    confirm.mockResolvedValueOnce(false)
    const declined = await rememberTool.execute('call-1', { kind: 'decision', text: 'Declined' }, undefined, undefined, context)
    expect(JSON.parse(declined.content[0]!.text)).toMatchObject({ ok: false, code: 'cancelled' })
    expect(paths).toEqual(['/v1/memory/search'])

    confirm.mockResolvedValueOnce(true)
    const approved = await rememberTool.execute('call-2', { kind: 'decision', text: 'Explicit save' }, undefined, undefined, context)
    expect(JSON.parse(approved.content[0]!.text)).toMatchObject({ ok: true })
    expect(paths).toEqual(['/v1/memory/search', '/v1/memory/remember'])
  })

  it('produces no automatic writes after resuming when capture is disabled globally', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = mountExtension()
    const pc = commands.get('pc')!.handler
    const { context, notifications } = createSessionContext('session-disabled')

    await pc('capture pause', context)
    await pc('capture resume', context)
    await pc('capture status', context)
    await handlers.get('before_agent_start')?.({ prompt: 'Must not capture', systemPrompt: 'Base' }, context)
    await handlers.get('session_shutdown')?.({}, context)

    expect(fetch).not.toHaveBeenCalled()
    expect(notifications.at(-1)?.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS disables automatic prompt capture globally')
  })

  it('keeps a paused session paused after Pi rebuilds or reloads the extension for new_session and switch_session', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const capturedPrompts: string[] = []
    vi.stubGlobal('fetch', captureFetch(capturedPrompts))
    const a = createSessionContext('session-switch-a')
    const b = createSessionContext('session-switch-b')
    const turn = (session: ReturnType<typeof mountExtension>, context: Record<string, unknown>, prompt: string) =>
      session.handlers.get('before_agent_start')!({ prompt, systemPrompt: 'Base' }, context)

    const first = mountExtension()
    await first.commands.get('pc')!.handler('capture pause', a.context)
    await first.handlers.get('session_shutdown')?.({}, a.context)

    const created = mountExtension()
    await created.commands.get('pc')!.handler('capture status', b.context)
    expect(b.notifications.at(-1)?.message).toContain('capture=active (session=resumed, global=enabled)')
    await turn(created, b.context, 'New session B prompt')
    await created.handlers.get('session_shutdown')?.({}, b.context)

    // Switching to a session in another directory makes Pi evaluate the extension modules again.
    vi.resetModules()
    const reloaded = await import('../extensions/powercontext.ts')
    expect(reloaded.default).not.toBe(powercontextPi)
    const switched = mountExtension(new Map(), reloaded.default)
    const pc = switched.commands.get('pc')!.handler
    await pc('capture status', a.context)
    expect(a.notifications.at(-1)?.message).toContain('capture=paused (session=paused, global=enabled)')
    await turn(switched, a.context, 'Session A prompt after switching back')
    expect(capturedPrompts).toEqual(['New session B prompt'])

    await pc('capture resume', a.context)
    await turn(switched, a.context, 'Session A prompt after resume')
    expect(capturedPrompts).toEqual(['New session B prompt', 'Session A prompt after resume'])
  })
})
