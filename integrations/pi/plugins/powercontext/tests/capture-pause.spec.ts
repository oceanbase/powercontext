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

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import powercontextPi from '../extensions/powercontext.ts'

const A = 'We normally release on Wednesday'
const B = 'What if we moved to Thursday?'
const C = 'Friday is confirmed for the release'
const USAGE = 'Usage: /pc capture <pause|resume|status>'

type Handler = (event: Record<string, unknown>, context: Record<string, unknown>) => Promise<unknown>
type Respond = (path: string) => Response | undefined | Promise<Response | undefined>

let sessions = 0
/** Each test gets its own session, because a pause belongs to the process. */
let session = ''

const requests: Array<{ path: string; body: Record<string, any> }> = []

/** A PowerContext Server that accepts every request; `respond` can hold or replace a response. */
function serve(respond: Respond = () => undefined): void {
  let position = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname
    requests.push({ path, body: init?.body ? JSON.parse(String(init.body)) : {} })
    const response = await respond(path)
    if (response) return response
    if (path === '/v1/scope-bindings/resolve') return Response.json({ scope_id: 'project:demo' })
    if (path === '/v1/context/prepare') {
      return Response.json({
        schema: 'powercontext.prepared-context.v1', status: 'ready', content: 'Prior', content_bytes: 5,
      })
    }
    if (path === '/v1/sources/content') return Response.json({ position: ++position })
    if (path === '/v1/memory/flush') {
      return Response.json({
        status: 'processed', previous_cursor: 0, current_cursor: position, high_watermark: position,
        processed_source_count: 1, remaining_work: false,
      })
    }
    return Response.json({ items: [] })
  }))
}

function sent(path: string): Array<Record<string, any>> {
  return requests.filter((request) => request.path === path).map((request) => request.body)
}

const captured = () => sent('/v1/sources/content').map((body) => body.content)
const recalled = () => sent('/v1/context/prepare').map((body) => body.query)

/** Loads the extension as Pi does for a session, and delivers inputs and commands in Pi's order. */
function openSession(sessionId = session, confirm = async () => true) {
  const handlers = new Map<string, Handler>()
  let command: ((args: string, context: Record<string, unknown>) => Promise<void>) | undefined
  powercontextPi({
    on: (event: string, handler: Handler) => handlers.set(event, handler),
    registerCommand: (_name: string, options: { handler: typeof command }) => {
      command = options.handler
    },
    registerTool: vi.fn(),
    registerProvider: vi.fn(),
  } as never)
  const notices: Array<{ message: string; level: string }> = []
  const context = {
    cwd: '/workspace/repo',
    hasUI: true,
    sessionManager: { getSessionId: () => sessionId, getBranch: () => [] },
    ui: { confirm, notify: (message: string, level: string) => notices.push({ message, level }) },
  }
  const emit = async (event: string, payload: Record<string, unknown> = {}) => handlers.get(event)?.(payload, context)
  const input = (text: string, streamingBehavior?: string) => emit('input', { text, streamingBehavior })
  const start = (prompt: string) => emit('before_agent_start', { prompt, systemPrompt: 'Base' }) as Promise<{
    systemPrompt: string
  }>
  return {
    emit,
    input,
    start,
    async submit(text: string) {
      await input(text)
      const result = await start(text)
      await emit('agent_end')
      return result
    },
    async pc(args: string) {
      await command?.(args, context)
      return notices.at(-1)!
    },
  }
}

function gate(): { opened: Promise<void>; open: () => void } {
  let open = () => {}
  const opened = new Promise<void>((resolve) => {
    open = resolve
  })
  return { opened, open }
}

beforeEach(() => {
  requests.length = 0
  sessions += 1
  session = `capture-pause-${sessions}`
  vi.stubEnv('POWERCONTEXT_PI_SCOPE_ID', 'project:demo')
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

describe('pausing automatic capture in a Pi session', () => {
  it.each(['false', 'true'])('captures only the prompts sent while capture is on (flush on capture: %s)', async (flush) => {
    vi.stubEnv('POWERCONTEXT_PI_FLUSH_ON_CAPTURE', flush)
    serve()
    const pi = openSession()

    await pi.submit(A)
    await pi.pc('capture pause')
    const flushes = sent('/v1/memory/flush').length
    const answer = await pi.submit(B)
    await pi.emit('session_before_compact')
    expect(sent('/v1/memory/flush')).toHaveLength(flushes)
    await pi.pc('capture resume')
    await pi.submit(C)
    await pi.emit('session_before_switch')
    await pi.emit('session_shutdown')

    expect(captured()).toEqual([A, C])
    expect(recalled()).toEqual([A, B, C])
    expect(answer.systemPrompt).toContain('Prior')
  })

  it('sends no request for a paused prompt when recall is off', async () => {
    vi.stubEnv('POWERCONTEXT_PI_PROMPT_RECALL', 'false')
    serve()
    const pi = openSession()

    await pi.pc('capture pause')
    await pi.submit(B)

    expect(requests).toEqual([])
  })

  it('keeps a repeated pause or resume in the same state', async () => {
    serve()
    const pi = openSession()

    await pi.pc('capture pause')
    expect((await pi.pc('capture pause')).message).toContain('Automatic capture: paused in this session.')
    await pi.submit(B)
    await pi.pc('capture resume')
    expect((await pi.pc('capture resume')).message).toContain('Automatic capture: on in this session.')
    await pi.submit(C)

    expect(captured()).toEqual([C])
  })

  it('reports the local state without a request and without changing it', async () => {
    serve(() => {
      throw new TypeError('network unavailable')
    })
    const pi = openSession()

    expect(await pi.pc('capture status')).toEqual({
      level: 'info',
      message: expect.stringContaining('Automatic capture: on in this session.'),
    })
    await pi.pc('capture pause')
    for (let index = 0; index < 2; index += 1) {
      const status = await pi.pc('capture status')
      expect(status.level).toBe('info')
      expect(status.message).toContain('Automatic capture: paused in this session.')
      expect(status.message).toContain("Pi's history, model requests, and Gateway capture follow their own settings.")
    }
    expect(requests).toEqual([])
  })

  it.each(['capture', 'capture stop', 'capture resume now'])('shows usage for /pc %s and stays paused', async (args) => {
    serve()
    const pi = openSession()
    await pi.pc('capture pause')

    expect(await pi.pc(args)).toEqual({ level: 'error', message: USAGE })
    expect((await pi.pc('capture status')).message).toContain('paused in this session')
  })

  it('shows the capture state in /pc and names the command for an unknown subcommand', async () => {
    serve()
    const pi = openSession()
    await pi.pc('capture pause')

    expect((await pi.pc('')).message).toContain('Automatic capture: paused in this session.')
    expect((await pi.pc('unknown')).message).toContain('capture')
  })

  it('keeps search and the confirmation of explicit saves while paused', async () => {
    serve()
    const confirm = vi.fn(async () => false)
    const pi = openSession(session, confirm)
    await pi.pc('capture pause')

    expect(JSON.parse((await pi.pc('search release day')).message).ok).toBe(true)
    expect(JSON.parse((await pi.pc(`remember ${A}`)).message).ok).toBe(false)
    expect(sent('/v1/memory/remember')).toEqual([])
    confirm.mockResolvedValue(true)
    expect(JSON.parse((await pi.pc(`remember ${A}`)).message).ok).toBe(true)

    expect(sent('/v1/memory/search')).toHaveLength(1)
    expect(sent('/v1/memory/remember')).toEqual([expect.objectContaining({ text: A })])
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(captured()).toEqual([])
  })

  it('decides when Pi receives the input, not when its turn or capture runs', async () => {
    let held = gate()
    serve(async (path) => {
      if (path === '/v1/context/prepare') await held.opened
      return undefined
    })
    const pi = openSession()

    // Pause while recall holds A's turn, and resume while it holds B's.
    await pi.input(A)
    const first = pi.start(A)
    await pi.pc('capture pause')
    held.open()
    await first
    held = gate()
    await pi.input(B)
    const second = pi.start(B)
    await pi.pc('capture resume')
    held.open()
    await second
    expect(captured()).toEqual([A])

    // Pi can also compact the session between receiving an input and starting its turn.
    requests.length = 0
    await pi.input(C)
    await pi.pc('capture pause')
    await pi.start(C)
    await pi.input(B)
    await pi.pc('capture resume')
    await pi.start(B)
    expect(captured()).toEqual([C])
  })

  it('keeps the decision of each input when Pi receives another before the first turn starts', async () => {
    serve()
    const pi = openSession()

    await pi.pc('capture pause')
    await pi.input(B)
    await pi.pc('capture resume')
    await pi.input(C)
    await pi.start(B)
    await pi.start(C)

    expect(captured()).toEqual([C])
  })

  it('keeps the decision when Pi expands the input into another prompt', async () => {
    serve()
    const pi = openSession()
    const expanded = (prompt: string) => `Template text. ${prompt}`

    await pi.input('/template a')
    await pi.pc('capture pause')
    await pi.start(expanded(A))
    await pi.emit('agent_end')
    await pi.input('/template b')
    await pi.pc('capture resume')
    await pi.start(expanded(B))
    await pi.emit('agent_end')

    expect(captured()).toEqual([expanded(A)])
  })

  it('ignores an input that never started a turn', async () => {
    serve()
    const pi = openSession()

    // Pi rejected B before its turn started, for example because no model was selected.
    await pi.input(B)
    await pi.pc('capture pause')
    await pi.submit(B)
    await pi.pc('capture resume')
    // Pi hands a message sent during a run to the running agent without starting another turn.
    await pi.pc('capture pause')
    await pi.input(B, 'steer')
    await pi.pc('capture resume')
    await pi.input('/template c')
    await pi.start(C)

    expect(captured()).toEqual([C])
  })

  const skill = (name: string, args = '') =>
    `<skill name="${name}" location="/skills/${name}/SKILL.md">\nSteps.\n</skill>${args && `\n\n${args}`}`

  it.each([
    ['a skill', B, '/skill:release now', skill('release', 'now')],
    ['the same skill with other arguments', '/skill:release later', '/skill:release now', skill('release', 'now')],
    ['a prompt template', B, '/template c', `Template text. ${C}`],
    ['the same template with other arguments', '/template b', '/template c', `Template text. ${C}`],
  ])('captures %s after a resume although Pi rejected a paused input', async (_case, rejected, text, prompt) => {
    serve()
    const pi = openSession()

    // Pi reports no event when it rejects an input, for example because the user is not logged in.
    await pi.pc('capture pause')
    await pi.input(rejected)
    await pi.emit('session_before_compact', { reason: 'manual' })
    await pi.pc('capture resume')
    await pi.input(text)
    await pi.start(prompt)

    expect(captured()).toEqual([prompt])
  })

  it.each([
    ['skill', '/skill:release now', skill('release', 'now')],
    ['prompt template', '/template b', `Template text. ${B}`],
  ])('does not capture a paused %s that compaction delays past a resume and another input', async (_case, text, prompt) => {
    serve()
    const pi = openSession()

    await pi.pc('capture pause')
    await pi.input(text)
    await pi.emit('session_before_compact', { reason: 'threshold' })
    await pi.pc('capture resume')
    await pi.input('/template c')
    await pi.start(prompt)

    expect(captured()).toEqual([])
  })

  it.each([
    ['a prompt template', B, '/proposal', B],
    ['a skill', '/skill:release  now', '/skill:release now', skill('release', 'now')],
  ])('does not capture %s sent while paused that matches an input another extension handled', async (_case, handled, text, prompt) => {
    serve()
    const pi = openSession()

    // Pi reports no event when a later extension handles an input.
    await pi.input(handled)
    await pi.pc('capture pause')
    await pi.input(text)
    await pi.start(prompt)
    await pi.emit('agent_end')
    await pi.pc('capture resume')
    await pi.submit(C)

    expect(captured()).toEqual([C])
  })

  it('belongs to one session and outlives a reload of the extension', async () => {
    serve()
    const paused = openSession()
    await paused.pc('capture pause')
    const other = `${session}-other`

    const second = openSession(other)
    expect((await second.pc('capture status')).message).toContain('on in this session')
    await second.submit(C)
    // Pi creates the extension again after /reload and when the user returns to a session.
    const reloaded = openSession()
    expect((await reloaded.pc('capture status')).message).toContain('paused in this session')
    await reloaded.submit(B)
    await second.pc('capture resume')
    await reloaded.submit(B)

    expect(captured()).toEqual([C])
    expect(sent('/v1/sources/content')[0].metadata.session_id).toBe(other)
  })

  it('writes nothing after a resume when capture is disabled, and says why', async () => {
    vi.stubEnv('POWERCONTEXT_PI_CAPTURE_PROMPTS', 'false')
    serve()
    const pi = openSession()

    expect((await pi.pc('capture pause')).message).toContain('also paused in this session')
    for (const args of ['capture resume', 'capture status']) {
      const { message } = await pi.pc(args)
      expect(message).toContain('off, because POWERCONTEXT_PI_CAPTURE_PROMPTS=false')
      expect(message).toContain('/pc capture resume cannot turn it on')
      expect(message).not.toContain('paused in this session')
    }
    await pi.submit(C)
    await pi.emit('session_shutdown')

    expect(recalled()).toEqual([C])
    expect(captured()).toEqual([])
    expect(sent('/v1/memory/flush')).toEqual([])
  })
})
