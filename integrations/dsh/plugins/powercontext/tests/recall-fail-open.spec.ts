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

import { describe, expect, it, vi } from 'vitest'
import { PowerContextClient } from '../src/client.ts'
import { ServerResponseError, UnavailableError } from '../src/errors.ts'
import { runRecallPreStep, type RecallInput } from '../src/recall.ts'
import type { ResolvedConfig } from '../src/config.ts'

const config: ResolvedConfig = {
  sources: { baseUrl: 'plugin', authorization: 'default', scopeId: 'plugin' },
  baseUrl: 'http://127.0.0.1:8000',
  allowInsecureHttp: false,
  authorization: undefined,
  scopeId: 'project:demo',
  timeoutMs: 4000,
  requestTimeoutMs: 1000,
  maxBytes: 8000,
  promptRecall: true,
  promptRecallMode: 'every-turn',
  capturePrompts: true,
  flushOnCapture: false,
  flushMaxCalls: 4,
}

function input(overrides: Partial<RecallInput> = {}): RecallInput {
  const messages = overrides.messages ?? [{
    content: [{ type: 'text', text: 'remember the public API stays async' }],
    source: { kind: 'user' },
  }]
  return {
    cwd: '/repo',
    sessionId: 's1',
    turnId: '1',
    client: { request: vi.fn() } as never,
    config,
    resolveScope: async () => 'project:demo',
    wrapContent: (text) => ({ role: 'user', content: [{ type: 'text', text }] }),
    log: vi.fn(),
    ...overrides,
    messages,
    next: overrides.next ?? (async () => ({ kind: 'enter', messages })),
  }
}

describe('runRecallPreStep fail-open', () => {
  it('calls next when messages are empty', async () => {
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages: [] }))
    const result = await runRecallPreStep(input({ messages: [], next }))
    expect(next).toHaveBeenCalledOnce()
    expect(result).toEqual({ kind: 'enter', messages: [] })
  })

  it('still calls next when prepare fetch rejects', async () => {
    const messages = input().messages
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages }))
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') throw new UnavailableError('/v1/context/prepare')
      return { kind: 'json', value: { status: 'accepted' }, status: 202, requestId: undefined }
    })
    const log = vi.fn()
    const result = await runRecallPreStep(input({ next, client: { request } as never, log }))
    expect(next).toHaveBeenCalledOnce()
    expect(result).toEqual({ kind: 'enter', messages })
    expect(request).toHaveBeenCalled()
    expect(log).toHaveBeenCalledWith({
      event: 'context_prepare',
      outcome: 'server_unavailable',
      recovery: 'powercontext doctor',
    })
  })

  it('does not throw when next is reached after an invalid prepare payload', async () => {
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages: [] }))
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return { kind: 'json', value: { schema: 'nope' }, status: 200, requestId: undefined }
      }
      throw new Error('capture should be independent')
    })
    await expect(runRecallPreStep(input({ next, client: { request } as never }))).resolves.toEqual({
      kind: 'enter',
      messages: [],
    })
    expect(next).toHaveBeenCalledOnce()
  })

  it('does not call next again when wrapContent throws after a successful step', async () => {
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages: [{ id: 'user' }] }))
    const content = 'Public API stays async.'
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'ready',
            content,
            content_bytes: Buffer.byteLength(content, 'utf8'),
          },
          status: 200,
          requestId: undefined,
        }
      }
      return { kind: 'json' as const, value: { status: 'accepted', position: 1 }, status: 202, requestId: undefined }
    })
    const result = await runRecallPreStep(input({
      next,
      client: { request } as never,
      wrapContent: () => {
        throw new Error('wrap failed')
      },
    }))
    expect(next).toHaveBeenCalledOnce()
    expect(result).toEqual({ kind: 'enter', messages: [{ id: 'user' }] })
  })

  it('skips capture when POWERCONTEXT_DSH_CAPTURE_PROMPTS is disabled', async () => {
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          },
          status: 200,
          requestId: undefined,
        }
      }
      throw new Error(`unexpected ${operationId}`)
    })
    await runRecallPreStep(input({
      client: { request } as never,
      config: { ...config, capturePrompts: false },
    }))
    expect(request.mock.calls.map((call) => call[0])).toEqual(['prepare_context'])
  })

  it('recalls from the full batch but captures only explicitly user-originated messages', async () => {
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          },
          status: 200,
          requestId: undefined,
        }
      }
      return { kind: 'json' as const, value: { status: 'accepted', position: 1 }, status: 202, requestId: undefined }
    })
    await runRecallPreStep(input({
      client: { request } as never,
      messages: [
        { content: [{ type: 'text', text: 'Human request' }], source: { kind: 'user' } },
        {
          content: [{ type: 'text', text: 'Plugin-provided context' }],
          source: { kind: 'plugin', plugin: 'example-context', form: 'recall' },
        },
      ],
    }))

    expect(request).toHaveBeenCalledTimes(2)
    expect(request.mock.calls[0]).toEqual([
      'prepare_context',
      { scope_id: 'project:demo', query: 'Human request\n\nPlugin-provided context', max_bytes: 8000 },
      expect.any(AbortSignal),
    ])
    expect(request.mock.calls[1][0]).toBe('capture_content_source')
    expect(request.mock.calls[1][1]).toMatchObject({
      scope_id: 'project:demo',
      content: 'Human request',
      metadata: { origin: 'dsh', event: 'user_prompt_submit' },
    })
  })

  it('does not capture a batch that contains only plugin-originated context', async () => {
    const request = vi.fn(async () => ({
      kind: 'json' as const,
      value: {
        schema: 'powercontext.prepared-context.v1',
        status: 'empty',
        content: null,
        content_bytes: 0,
      },
      status: 200,
      requestId: undefined,
    }))
    await runRecallPreStep(input({
      client: { request } as never,
      messages: [{
        content: [{ type: 'text', text: 'Plugin-only context' }],
        source: { kind: 'plugin', plugin: 'example-context' },
      }],
    }))

    expect(request.mock.calls.map((call) => call[0])).toEqual(['prepare_context'])
  })

  it('appends untrusted context after a ready prepare result', async () => {
    const messages = input().messages
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages }))
    const content = 'Public API stays async.'
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'ready',
            content,
            content_bytes: Buffer.byteLength(content, 'utf8'),
          },
          status: 200,
          requestId: undefined,
        }
      }
      return { kind: 'json' as const, value: { status: 'accepted', position: 1 }, status: 202, requestId: undefined }
    })
    const result = await runRecallPreStep(input({ next, client: { request } as never }))
    expect(result.kind).toBe('enter')
    if (result.kind === 'enter') {
      expect(result.messages).toHaveLength(2)
      const wrapped = result.messages[1] as { content: Array<{ text: string }> }
      expect(wrapped.content[0].text).toBe(
        `PowerContext context prepared for this request, superseding earlier PowerContext context snapshots.\n\n${content}`)
    }
  })

  it('recalls from the Server default when cwd and scopeId are absent', async () => {
    const messages = input().messages
    const next = vi.fn(async () => ({ kind: 'enter' as const, messages }))
    const log = vi.fn()
    const result = await runRecallPreStep(input({
      next,
      cwd: undefined,
      config: { ...config, scopeId: undefined },
      resolveScope: async () => 'default-scope',
      log,
    }))
    expect(next).toHaveBeenCalledOnce()
    expect(result).toEqual({ kind: 'enter', messages })
    expect(log).toHaveBeenCalled()
  })

  it('recalls with configured scopeId and omits a fabricated cwd from Source', async () => {
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          },
          status: 200,
          requestId: undefined,
        }
      }
      return { kind: 'json' as const, value: { status: 'accepted', position: 1 }, status: 202, requestId: undefined }
    })
    await runRecallPreStep(input({
      cwd: undefined,
      client: { request } as never,
      resolveScope: async () => 'project:demo',
    }))
    const capture = request.mock.calls.find((call) => call[0] === 'capture_content_source')
    expect(capture?.[0]).toBe('capture_content_source')
    expect(capture?.[1]).toMatchObject({
      scope_id: 'project:demo',
      metadata: { origin: 'dsh', event: 'user_prompt_submit', session_id: 's1' },
    })
    expect((capture?.[1] as { metadata: { cwd?: string } }).metadata.cwd).toBeUndefined()
  })

  it('reports a flush domain failure against the real flush endpoint', async () => {
    const request = vi.fn(async (operationId: string) => {
      if (operationId === 'prepare_context') {
        return {
          kind: 'json' as const,
          value: {
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          },
          status: 200,
          requestId: undefined,
        }
      }
      if (operationId === 'capture_content_source') {
        return { kind: 'json' as const, value: { status: 'accepted', position: 1 }, status: 202, requestId: undefined }
      }
      throw new ServerResponseError({ statusCode: 409, path: '/v1/memory/flush', code: 'conflict' })
    })
    const log = vi.fn()

    await runRecallPreStep(input({
      client: { request } as never,
      config: { ...config, flushOnCapture: true },
      log,
    }))

    expect(log).toHaveBeenCalledWith({
      event: 'flush_memory',
      outcome: 'invalid_response',
      http_status: 409,
      error_code: 'conflict',
    })
    expect(log).toHaveBeenCalledWith({ event: 'capture_content_source', outcome: 'ok', status: 202 })
  })

  it('reports a prepare domain failure from the actual endpoint', async () => {
    const fetch = vi.fn(async (url: string) => {
      expect(url).toBe('http://127.0.0.1:8000/v1/context/prepare')
      return new Response(JSON.stringify({ error: { code: 'invalid_request' } }), { status: 422 })
    })
    const log = vi.fn()

    await runRecallPreStep(input({
      client: new PowerContextClient({
        baseUrl: config.baseUrl,
        requestTimeoutMs: config.requestTimeoutMs,
        fetch,
      }),
      config: { ...config, capturePrompts: false },
      log,
    }))

    expect(log).toHaveBeenCalledWith({
      event: 'context_prepare',
      outcome: 'invalid_response',
      http_status: 422,
      error_code: 'invalid_request',
    })
  })

  it('reports a capture domain failure from the actual endpoint', async () => {
    const fetch = vi.fn(async (url: string) => {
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
    const log = vi.fn()

    await runRecallPreStep(input({
      client: new PowerContextClient({
        baseUrl: config.baseUrl,
        requestTimeoutMs: config.requestTimeoutMs,
        fetch,
      }),
      log,
    }))

    expect(log).toHaveBeenCalledWith({
      event: 'capture_content_source',
      outcome: 'invalid_response',
      http_status: 422,
      error_code: 'invalid_request',
    })
  })

  it('reports a flush domain failure from the actual endpoint', async () => {
    const fetch = vi.fn(async (url: string) => {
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
    const log = vi.fn()

    await runRecallPreStep(input({
      client: new PowerContextClient({
        baseUrl: config.baseUrl,
        requestTimeoutMs: config.requestTimeoutMs,
        fetch,
      }),
      config: { ...config, flushOnCapture: true },
      log,
    }))

    expect(log).toHaveBeenCalledWith({
      event: 'flush_memory',
      outcome: 'invalid_response',
      http_status: 409,
      error_code: 'conflict',
    })
    expect(log).toHaveBeenCalledWith({ event: 'capture_content_source', outcome: 'ok', status: 202 })
  })
})


it('forwards explicit assembly and delivers standard text intact', async () => {
  const content = '\n# PowerContext historical context\n>     原始文本\n'
  const assembly = { sections: [{ family: 'memory', limit: 3 }], show: ['recall_rank'] }
  const request = vi.fn(async () => ({
    kind: 'json' as const, status: 200, requestId: undefined,
    value: { schema: 'powercontext.prepared-context.v1', status: 'ready', content, content_bytes: Buffer.byteLength(content, 'utf8') },
  }))
  const wrapContent = vi.fn((text: string) => ({ role: 'user', content: [{ type: 'text', text }] }))
  await runRecallPreStep(input({
    client: { request } as never,
    config: { ...config, contextAssembly: assembly, capturePrompts: false },
    wrapContent,
  }))
  expect(request).toHaveBeenCalledWith('prepare_context', expect.objectContaining({ assembly }), expect.any(AbortSignal))
  expect(wrapContent.mock.calls[0][0].endsWith(content)).toBe(true)
})
