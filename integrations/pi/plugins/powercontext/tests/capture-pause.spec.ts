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

import { createServer, type IncomingMessage, type ServerResponse } from 'node:http'
import type { AddressInfo } from 'node:net'
import { afterEach, describe, expect, it, vi } from 'vitest'
import powercontextPi from '../extensions/powercontext.ts'
import { resetProcessCapturePauseState } from '../src/capture-control.ts'
import { GUIDANCE } from '../src/guidance.ts'

type EventHandler = (event: Record<string, unknown>, context: Record<string, unknown>) => Promise<unknown>
type CommandHandler = (args: string, context: Record<string, unknown>) => Promise<unknown>

interface InstalledPlugin {
  handlers: Map<string, EventHandler>
  commands: Map<string, CommandHandler>
}

function installPlugin(): InstalledPlugin {
  const handlers = new Map<string, EventHandler>()
  const commands = new Map<string, CommandHandler>()
  powercontextPi({
    on: (event: string, handler: EventHandler) => handlers.set(event, handler),
    registerCommand: (name: string, spec: { handler: CommandHandler }) => commands.set(name, spec.handler),
    registerTool: vi.fn(),
    registerProvider: vi.fn(),
  } as never)
  return { handlers, commands }
}

function makeContext(
  sessionId: string,
  notifications: Array<{ message: string; level: 'info' | 'error' }>,
  options: {
    hasUI?: boolean
    confirm?: () => Promise<boolean>
    branch?: unknown[]
  } = {},
) {
  return {
    cwd: '/workspace/repo',
    hasUI: options.hasUI ?? true,
    sessionManager: {
      getSessionId: () => sessionId,
      getBranch: () => options.branch ?? [],
    },
    ui: {
      confirm: options.confirm ?? (async () => true),
      notify: (message: string, level: 'info' | 'error') => notifications.push({ message, level }),
    },
  }
}

function readJsonBody(request: IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    request.on('data', (chunk) => chunks.push(Buffer.from(chunk)))
    request.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8')
      resolve(raw ? JSON.parse(raw) as Record<string, unknown> : {})
    })
    request.on('error', reject)
  })
}

function writeJson(response: ServerResponse, status: number, payload: unknown): void {
  response.writeHead(status, { 'content-type': 'application/json' })
  response.end(JSON.stringify(payload))
}

afterEach(() => {
  resetProcessCapturePauseState()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('Pi automatic capture pause and resume', () => {
  it('satisfies the release-date demo scenario (A -> pause -> B -> resume -> C) and isolates a second session', async () => {
    const capturedSources: Array<Record<string, unknown>> = []
    const flushCalls: Array<Record<string, unknown>> = []
    const prepareCalls: Array<Record<string, unknown>> = []
    const searchCalls: Array<Record<string, unknown>> = []
    let nextPosition = 0

    const server = createServer(async (request, response) => {
      const body = await readJsonBody(request)
      if (request.url === '/v1/scope-bindings/resolve') {
        writeJson(response, 200, { scope_id: 'project:release-plan' })
        return
      }
      if (request.url === '/v1/context/prepare') {
        prepareCalls.push(body)
        writeJson(response, 200, {
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content: 'Prior release policy: Wednesdays.',
          content_bytes: 33,
        })
        return
      }
      if (request.url === '/v1/sources/content') {
        capturedSources.push(body)
        nextPosition += 1
        writeJson(response, 202, { status: 'accepted', position: nextPosition })
        return
      }
      if (request.url === '/v1/memory/flush') {
        flushCalls.push(body)
        writeJson(response, 200, {
          status: nextPosition ? 'processed' : 'idle',
          previous_cursor: 0,
          current_cursor: nextPosition,
          high_watermark: nextPosition,
          processed_source_count: nextPosition,
          remaining_work: false,
        })
        return
      }
      if (request.url === '/v1/memory/search') {
        searchCalls.push(body)
        writeJson(response, 200, { items: [{ text: 'We normally release on Wednesday' }] })
        return
      }
      writeJson(response, 404, { error: { code: 'not_found' } })
    })

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()))
    try {
      const { port } = server.address() as AddressInfo
      vi.stubEnv('POWERCONTEXT_PI_BASE_URL', `http://127.0.0.1:${port}`)
      vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:release-plan')

      const session1 = installPlugin()
      const session1Notes: Array<{ message: string; level: 'info' | 'error' }> = []
      const branch1: unknown[] = []
      const ctx1 = makeContext('session-release-1', session1Notes, { branch: branch1 })
      const pc1 = session1.commands.get('pc')!
      const beforeStart1 = session1.handlers.get('before_agent_start')!
      const beforeCompact1 = session1.handlers.get('session_before_compact')!

      // Submit A while active
      const promptA = 'We normally release on Wednesday'
      const resultA = await beforeStart1({ prompt: promptA, systemPrompt: 'Base' }, ctx1)
      branch1.push({ type: 'message', message: { role: 'user' } })
      expect(resultA).toEqual({
        systemPrompt: `Base\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nPrior release policy: Wednesdays.`,
      })
      await beforeCompact1({ signal: new AbortController().signal }, ctx1)
      expect(flushCalls).toHaveLength(1)

      // Pause capture in session 1 and check local status
      await pc1('capture pause', ctx1)
      await pc1('capture status', ctx1)
      expect(session1Notes.at(-1)?.message).toContain('Automatic capture: paused')

      // Submit B while paused: recall and /pc search still work, B is never captured or queued for flush
      const promptB = 'What if we moved to Thursday?'
      const resultB = await beforeStart1({ prompt: promptB, systemPrompt: 'Base' }, ctx1)
      branch1.push({ type: 'message', message: { role: 'user' } })
      expect(resultB).toEqual({
        systemPrompt: `Base\n\n${GUIDANCE}\n\nPowerContext host-supplied context.\n\nPrior release policy: Wednesdays.`,
      })
      await pc1('search release day', ctx1)
      expect(searchCalls).toHaveLength(1)
      expect(searchCalls[0]?.query).toBe('release day')
      // Triggering compaction after B must NOT flush anything new because B never entered the deferred queue
      await beforeCompact1({ signal: new AbortController().signal }, ctx1)
      expect(flushCalls).toHaveLength(1)

      // Second session starts with configured defaults even while session 1 is paused
      const session2 = installPlugin()
      const session2Notes: Array<{ message: string; level: 'info' | 'error' }> = []
      const ctx2 = makeContext('session-release-2', session2Notes)
      await session2.commands.get('pc')!('capture status', ctx2)
      expect(session2Notes[0]?.message).toContain('Automatic capture: active (resumed)')
      await session2.handlers.get('before_agent_start')!({
        prompt: 'Independent second session prompt',
        systemPrompt: 'Base',
      }, ctx2)

      // Resume capture in session 1 and submit C
      await pc1('capture resume', ctx1)
      await pc1('capture status', ctx1)
      expect(session1Notes.at(-1)?.message).toContain('Automatic capture: active (resumed)')

      const promptC = 'Friday is confirmed for the release'
      await beforeStart1({ prompt: promptC, systemPrompt: 'Base' }, ctx1)
      branch1.push({ type: 'message', message: { role: 'user' } })

      // Verify exact records received by the test server for session 1: A and C once each, never B or commands
      const session1Captured = capturedSources.filter(
        (record) => (record.metadata as Record<string, unknown>)?.session_id === 'session-release-1',
      )
      expect(session1Captured.map((record) => record.content)).toEqual([promptA, promptC])
      expect(capturedSources.some((record) => String(record.content).includes('Thursday'))).toBe(false)
      expect(capturedSources.some((record) => String(record.content).includes('/pc capture'))).toBe(false)

      // Verify session 2 captured its own prompt independently
      const session2Captured = capturedSources.filter(
        (record) => (record.metadata as Record<string, unknown>)?.session_id === 'session-release-2',
      )
      expect(session2Captured.map((record) => record.content)).toEqual(['Independent second session prompt'])
      expect(prepareCalls).toHaveLength(4)
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()))
    }
  })

  it('decides capture eligibility at turn start: in-flight A finishes after pause, paused B stays uncaptured after resume', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')

    const captured: string[] = []
    const flushRequests: string[] = []
    let releasePrepareA!: () => void
    const prepareAGate = new Promise<void>((resolve) => { releasePrepareA = resolve })
    let releasePrepareB!: () => void
    const prepareBGate = new Promise<void>((resolve) => { releasePrepareB = resolve })
    let position = 0

    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/scope-bindings/resolve')) {
        return new Response(JSON.stringify({ scope_id: 'project:demo' }))
      }
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (url.endsWith('/v1/context/prepare')) {
        if (body.query === 'turn A') await prepareAGate
        if (body.query === 'turn B') await prepareBGate
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        captured.push(String(body.content))
        position += 1
        return new Response(JSON.stringify({ position }))
      }
      if (url.endsWith('/v1/memory/flush')) {
        flushRequests.push(String(body.scope_id))
        return new Response(JSON.stringify({
          status: 'processed',
          previous_cursor: 0,
          current_cursor: position,
          high_watermark: position,
          processed_source_count: position,
          remaining_work: false,
        }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = installPlugin()
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-inflight', notes)
    const pc = commands.get('pc')!
    const beforeStart = handlers.get('before_agent_start')!
    const beforeCompact = handlers.get('session_before_compact')!

    // Start turn A while active, then pause before A finishes preparing
    const turnAPromise = beforeStart({ prompt: 'turn A', systemPrompt: 'Base' }, ctx)
    await pc('capture pause', ctx)
    releasePrepareA()
    await turnAPromise

    expect(captured).toEqual(['turn A'])
    // Flush A so pending queue is empty
    await beforeCompact({ signal: new AbortController().signal }, ctx)
    expect(flushRequests).toHaveLength(1)

    // Start turn B while paused, then resume before B finishes preparing
    const turnBPromise = beforeStart({ prompt: 'turn B', systemPrompt: 'Base' }, ctx)
    await pc('capture resume', ctx)
    releasePrepareB()
    await turnBPromise

    // B must NOT be captured and must NOT enter the deferred flush queue
    expect(captured).toEqual(['turn A'])
    await beforeCompact({ signal: new AbortController().signal }, ctx)
    expect(flushRequests).toHaveLength(1)
  })

  it('preserves explicit save confirmation flow while automatic capture is paused', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const writeBodies: Array<Record<string, unknown>> = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/scope-bindings/resolve')) {
        return new Response(JSON.stringify({ scope_id: 'project:demo' }))
      }
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (url.endsWith('/v1/memory/remember') || url.endsWith('/v1/memories')) {
        writeBodies.push(body)
        return new Response(JSON.stringify({ entry: { text: body.text } }))
      }
      if (url.endsWith('/v1/memory/search')) {
        return new Response(JSON.stringify({ items: [] }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    const { commands } = installPlugin()
    const pc = commands.get('pc')!
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []

    await pc('capture pause', makeContext('session-explicit', notes))

    // Without interactive UI, explicit remember is refused
    const log = vi.spyOn(console, 'log').mockImplementation(() => undefined)
    await pc('remember Friday is confirmed', makeContext('session-explicit', notes, { hasUI: false }))
    expect(JSON.parse(String(log.mock.calls[0]?.[0]))).toMatchObject({
      ok: false,
      code: 'confirmation_required',
    })
    expect(writeBodies).toHaveLength(0)

    // With interactive UI declining, explicit remember is cancelled
    const declineNotes: Array<{ message: string; level: 'info' | 'error' }> = []
    await pc('remember Friday is confirmed', makeContext('session-explicit', declineNotes, {
      hasUI: true,
      confirm: async () => false,
    }))
    expect(JSON.parse(declineNotes[0]?.message ?? '{}')).toMatchObject({
      ok: false,
      code: 'cancelled',
    })
    expect(writeBodies).toHaveLength(0)

    // With interactive UI confirming, explicit remember proceeds even while automatic capture is paused
    const confirmNotes: Array<{ message: string; level: 'info' | 'error' }> = []
    const confirmSpy = vi.fn(async () => true)
    await pc('remember Friday is confirmed', makeContext('session-explicit', confirmNotes, {
      hasUI: true,
      confirm: confirmSpy,
    }))
    expect(confirmSpy).toHaveBeenCalledOnce()
    expect(JSON.parse(confirmNotes[0]?.message ?? '{}')).toMatchObject({ ok: true })
  })

  it('produces no automatic writes after resume when global capture is disabled', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = installPlugin()
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-global-off', notes)
    const pc = commands.get('pc')!

    await pc('capture pause', ctx)
    await pc('capture resume', ctx)
    await pc('capture status', ctx)
    await handlers.get('before_agent_start')!({ prompt: 'should not capture', systemPrompt: 'Base' }, ctx)

    expect(notes.at(-1)?.message).toContain('POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
    expect(fetch.mock.calls.some(([url]) => String(url).endsWith('/v1/sources/content'))).toBe(false)
  })

  it('sends no requests while paused when prompt recall is also off', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = installPlugin()
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-no-recall', notes)

    await commands.get('pc')!('capture pause', ctx)
    const result = await handlers.get('before_agent_start')!({
      prompt: 'What if we moved to Thursday?',
      systemPrompt: 'Base',
    }, ctx)

    expect(result).toEqual({ systemPrompt: `Base\n\n${GUIDANCE}` })
    expect(fetch).not.toHaveBeenCalled()
  })

  it('isolates pause state across different session IDs within the same plugin runtime', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const captured: Array<{ sessionId: string; content: string }> = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/scope-bindings/resolve')) {
        return new Response(JSON.stringify({ scope_id: 'project:demo' }))
      }
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        const metadata = body.metadata as Record<string, unknown>
        captured.push({ sessionId: String(metadata.session_id), content: String(body.content) })
        return new Response(JSON.stringify({ position: captured.length }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = installPlugin()
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []

    await commands.get('pc')!('capture pause', makeContext('session-1', notes))
    await handlers.get('before_agent_start')!({ prompt: 'from paused session 1', systemPrompt: 'Base' }, makeContext('session-1', notes))
    await handlers.get('before_agent_start')!({ prompt: 'from fresh session 2', systemPrompt: 'Base' }, makeContext('session-2', notes))

    expect(captured).toEqual([{ sessionId: 'session-2', content: 'from fresh session 2' }])
  })

  it('preserves session A pause across new_session B and switch_session back to A within the same process', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const captured: Array<{ sessionId: string; content: string }> = []
    const prepareCalls: string[] = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/scope-bindings/resolve')) {
        return new Response(JSON.stringify({ scope_id: 'project:demo' }))
      }
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (url.endsWith('/v1/context/prepare')) {
        prepareCalls.push(String(body.query))
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        const metadata = body.metadata as Record<string, unknown>
        captured.push({ sessionId: String(metadata.session_id), content: String(body.content) })
        return new Response(JSON.stringify({ position: captured.length }))
      }
      if (url.endsWith('/v1/memory/flush')) {
        return new Response(JSON.stringify({
          status: 'processed',
          previous_cursor: 0,
          current_cursor: captured.length,
          high_watermark: captured.length,
          processed_source_count: captured.length,
          remaining_work: false,
        }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    // 1. Start session A and pause automatic capture
    const loadA1 = installPlugin()
    const notesA1: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctxA1 = makeContext('session-A', notesA1)
    await loadA1.commands.get('pc')!('capture pause', ctxA1)
    await loadA1.commands.get('pc')!('capture status', ctxA1)
    expect(notesA1.at(-1)?.message).toContain('Automatic capture: paused')

    // 2. Simulate Pi `new_session`: tears down A with reason='new' and loads extension fresh for B
    await loadA1.handlers.get('session_before_switch')!({ type: 'session_before_switch', reason: 'new' }, ctxA1)
    await loadA1.handlers.get('session_shutdown')!({ type: 'session_shutdown', reason: 'new' }, ctxA1)

    const loadB = installPlugin()
    const notesB: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctxB = makeContext('session-B', notesB)
    await loadB.commands.get('pc')!('capture status', ctxB)
    expect(notesB.at(-1)?.message).toContain('Automatic capture: active (resumed)')

    // Session B starts at configured defaults and captures normally
    await loadB.handlers.get('before_agent_start')!({
      prompt: 'prompt in fresh session B',
      systemPrompt: 'Base',
    }, ctxB)
    expect(captured).toEqual([{ sessionId: 'session-B', content: 'prompt in fresh session B' }])

    // 3. Simulate Pi `switch_session` back to A's saved file: tears down B with reason='resume' and reloads extension for A
    await loadB.handlers.get('session_before_switch')!({ type: 'session_before_switch', reason: 'resume' }, ctxB)
    await loadB.handlers.get('session_shutdown')!({ type: 'session_shutdown', reason: 'resume' }, ctxB)

    const loadA2 = installPlugin()
    const notesA2: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctxA2 = makeContext('session-A', notesA2)
    await loadA2.commands.get('pc')!('capture status', ctxA2)
    expect(notesA2.at(-1)?.message).toContain('Automatic capture: paused')

    // Next prompt in A must NOT be captured while still paused
    await loadA2.handlers.get('before_agent_start')!({
      prompt: 'prompt in returned paused session A',
      systemPrompt: 'Base',
    }, ctxA2)
    expect(captured).toEqual([{ sessionId: 'session-B', content: 'prompt in fresh session B' }])
    expect(prepareCalls).toEqual(['prompt in fresh session B', 'prompt in returned paused session A'])

    // 4. Reloading extension in A preserves pause; quitting clears it
    await loadA2.handlers.get('session_shutdown')!({ type: 'session_shutdown', reason: 'reload' }, ctxA2)
    const loadA3 = installPlugin()
    const notesA3: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctxA3 = makeContext('session-A', notesA3)
    await loadA3.commands.get('pc')!('capture status', ctxA3)
    expect(notesA3.at(-1)?.message).toContain('Automatic capture: paused')

    // Explicit resume restores automatic capture in A
    await loadA3.commands.get('pc')!('capture resume', ctxA3)
    await loadA3.handlers.get('before_agent_start')!({
      prompt: 'prompt after resume in session A',
      systemPrompt: 'Base',
    }, ctxA3)
    expect(captured).toEqual([
      { sessionId: 'session-B', content: 'prompt in fresh session B' },
      { sessionId: 'session-A', content: 'prompt after resume in session A' },
    ])

    // Process quit clears pause state for the exiting session
    await loadA3.commands.get('pc')!('capture pause', ctxA3)
    await loadA3.handlers.get('session_shutdown')!({ type: 'session_shutdown', reason: 'quit' }, ctxA3)
    const loadA4 = installPlugin()
    const notesA4: Array<{ message: string; level: 'info' | 'error' }> = []
    await loadA4.commands.get('pc')!('capture status', makeContext('session-A', notesA4))
    expect(notesA4.at(-1)?.message).toContain('Automatic capture: active (resumed)')
  })

  it('retains the input-receipt pause decision across automatic compaction before before_agent_start (A -> pause -> B -> compaction -> resume -> C)', async () => {
    const capturedSources: Array<Record<string, unknown>> = []
    const flushCalls: Array<Record<string, unknown>> = []
    let nextPosition = 0

    const server = createServer(async (request, response) => {
      const body = await readJsonBody(request)
      if (request.url === '/v1/scope-bindings/resolve') {
        writeJson(response, 200, { scope_id: 'project:compaction-race' })
        return
      }
      if (request.url === '/v1/context/prepare') {
        writeJson(response, 200, {
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        })
        return
      }
      if (request.url === '/v1/sources/content') {
        capturedSources.push(body)
        nextPosition += 1
        writeJson(response, 202, { status: 'accepted', position: nextPosition })
        return
      }
      if (request.url === '/v1/memory/flush') {
        flushCalls.push(body)
        writeJson(response, 200, {
          status: nextPosition ? 'processed' : 'idle',
          previous_cursor: 0,
          current_cursor: nextPosition,
          high_watermark: nextPosition,
          processed_source_count: nextPosition,
          remaining_work: false,
        })
        return
      }
      writeJson(response, 404, { error: { code: 'not_found' } })
    })

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()))
    try {
      const { port } = server.address() as AddressInfo
      vi.stubEnv('POWERCONTEXT_PI_BASE_URL', `http://127.0.0.1:${port}`)
      vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:compaction-race')

      const { handlers, commands } = installPlugin()
      const notes: Array<{ message: string; level: 'info' | 'error' }> = []
      const branch: unknown[] = []
      const ctx = makeContext('session-compaction-race', notes, { branch })
      const pc = commands.get('pc')!
      const onInput = handlers.get('input')!
      const beforeStart = handlers.get('before_agent_start')!
      const beforeCompact = handlers.get('session_before_compact')!

      // 1. Submit A while active
      const promptA = 'We normally release on Wednesday'
      expect(await onInput({ type: 'input', text: promptA, source: 'rpc' }, ctx)).toEqual({ action: 'continue' })
      await beforeStart({ prompt: promptA, systemPrompt: 'Base' }, ctx)
      branch.push({ type: 'message', message: { role: 'user' } })

      // 2. Pause capture and submit B
      await pc('capture pause', ctx)
      const promptB = 'What if we moved to Thursday?'
      expect(await onInput({ type: 'input', text: promptB, source: 'rpc' }, ctx)).toEqual({ action: 'continue' })

      // 3. Pi triggers automatic compaction after receiving B and before before_agent_start;
      //    user resumes capture during compaction_start before the summary completes.
      await beforeCompact({ type: 'session_before_compact', reason: 'threshold', signal: new AbortController().signal }, ctx)
      expect(flushCalls).toHaveLength(1) // flushes A
      await pc('capture resume', ctx)

      // 4. Compaction finishes and Pi now fires before_agent_start for B
      await beforeStart({ prompt: promptB, systemPrompt: 'Base' }, ctx)
      branch.push({ type: 'message', message: { role: 'user' } })
      // B must not have been captured or queued for flush
      await beforeCompact({ type: 'session_before_compact', reason: 'manual', signal: new AbortController().signal }, ctx)
      expect(flushCalls).toHaveLength(1)

      // 5. Submit C after resume
      const promptC = 'Friday is confirmed for the release'
      expect(await onInput({ type: 'input', text: promptC, source: 'rpc' }, ctx)).toEqual({ action: 'continue' })
      await beforeStart({ prompt: promptC, systemPrompt: 'Base' }, ctx)
      branch.push({ type: 'message', message: { role: 'user' } })

      // Only A and C are posted to Server; B is never written
      expect(capturedSources.map((record) => record.content)).toEqual([promptA, promptC])
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()))
    }
  })

  it('preserves active input-receipt decision when paused during compaction and ignores streaming/handled inputs', async () => {
    vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
    const captured: string[] = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/v1/scope-bindings/resolve')) {
        return new Response(JSON.stringify({ scope_id: 'project:demo' }))
      }
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
      if (url.endsWith('/v1/context/prepare')) {
        return new Response(JSON.stringify({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        }))
      }
      if (url.endsWith('/v1/sources/content')) {
        captured.push(String(body.content))
        return new Response(JSON.stringify({ position: captured.length }))
      }
      if (url.endsWith('/v1/memory/flush')) {
        return new Response(JSON.stringify({
          status: 'processed',
          previous_cursor: 0,
          current_cursor: captured.length,
          high_watermark: captured.length,
          processed_source_count: captured.length,
          remaining_work: false,
        }))
      }
      throw new Error(`unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', fetch)

    const { handlers, commands } = installPlugin()
    const notes: Array<{ message: string; level: 'info' | 'error' }> = []
    const ctx = makeContext('session-compaction-reverse', notes)
    const pc = commands.get('pc')!
    const onInput = handlers.get('input')!
    const beforeStart = handlers.get('before_agent_start')!
    const beforeCompact = handlers.get('session_before_compact')!

    // Submit A while active, then pause during compaction before before_agent_start
    await onInput({ type: 'input', text: 'turn A before pause', source: 'rpc' }, ctx)
    await beforeCompact({ type: 'session_before_compact', reason: 'threshold', signal: new AbortController().signal }, ctx)
    await pc('capture pause', ctx)
    // A steer/followUp input arriving while streaming must not clobber the pending turn's decision
    await onInput({ type: 'input', text: 'steer while streaming', source: 'rpc', streamingBehavior: 'steer' }, ctx)
    await beforeStart({ prompt: 'turn A before pause', systemPrompt: 'Base' }, ctx)
    expect(captured).toEqual(['turn A before pause'])

    // An input intercepted/handled by another extension while paused must not block a later resumed turn
    await onInput({ type: 'input', text: 'handled by other extension', source: 'interactive' }, ctx)
    await pc('capture resume', ctx)
    await onInput({ type: 'input', text: 'turn C after resume', source: 'interactive' }, ctx)
    await beforeStart({ prompt: 'turn C after resume', systemPrompt: 'Base' }, ctx)
    expect(captured).toEqual(['turn A before pause', 'turn C after resume'])
  })
})
