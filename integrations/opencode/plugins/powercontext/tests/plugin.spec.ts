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

import { randomUUID } from 'node:crypto'
import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'

import { afterEach, describe, expect, it, vi } from 'vitest'
import { tool } from '@opencode-ai/plugin'
import { PowerContextPlugin } from '../src/index.ts'

const ENV_KEYS = [
  'POWERCONTEXT_OPENCODE_BASE_URL',
  'POWERCONTEXT_OPENCODE_SCOPE_ID',
  'POWERCONTEXT_OPENCODE_AUTHORIZATION',
  'POWERCONTEXT_OPENCODE_PROMPT_RECALL',
  'POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER',
  'POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS',
  'POWERCONTEXT_OPENCODE_FLUSH_ON_CAPTURE',
  'POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS',
  'POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS',
  'POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH',
  'POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE',
  'OPENCODE_CONFIG_DIR',
] as const

function pluginInput(sessionDirectories: Map<string, string> = new Map([['session-1', '/tmp/project']])) {
  return {
    directory: '/tmp/project',
    worktree: '/tmp/project',
    serverUrl: new URL('http://127.0.0.1:4096'),
    project: {},
    $: {},
    client: {
      app: { log: vi.fn(async () => ({})) },
      session: {
        get: vi.fn(async ({ path }: { path: { id: string } }) => ({
          data: sessionDirectories.has(path.id) ? { directory: sessionDirectories.get(path.id) } : undefined,
        })),
      },
    },
  } as any
}

function userMessage() {
  return {
    info: { id: 'msg-1', sessionID: 'session-1', role: 'user' },
    parts: [{ type: 'text', text: 'continue the parser work', messageID: 'msg-1', sessionID: 'session-1' }],
  }
}

function bindingResponse(url: string, body: any): Response | undefined {
  if (url.endsWith('/v1/scope-bindings/resolve')) {
    return Response.json({ scope_id: body.explicit_scope_id ?? 'default-scope' })
  }
  if (url.endsWith('/v1/scope-bindings')) {
    return Response.json({ key: body.key, scope_id: body.scope_id })
  }
  return undefined
}

function controlRequestTimeouts() {
  const deadlines: Array<{ timeoutMs: number; controller: AbortController }> = []
  const schedule = vi.spyOn(AbortSignal, 'timeout').mockImplementation((timeoutMs) => {
    const controller = new AbortController()
    deadlines.push({ timeoutMs, controller })
    return controller.signal
  })
  return {
    schedule,
    expireThrough(timeoutMs: number) {
      for (const deadline of deadlines) {
        if (deadline.timeoutMs <= timeoutMs) deadline.controller.abort()
      }
    },
  }
}

async function modelHeaders(hooks: any, providerID: string, sessionID = 'session-1') {
  const output = { headers: {} as Record<string, string> }
  await hooks['chat.headers']?.(
    { sessionID, agent: 'build', model: { id: 'model', providerID }, provider: { info: { id: providerID } }, message: {} },
    output,
  )
  return output.headers
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
  for (const key of ENV_KEYS) delete process.env[key]
})

describe('PowerContextPlugin', () => {
  it('signals successful activation with the doctor nonce', async () => {
    const path = join(tmpdir(), `powercontext-opencode-${randomUUID()}`)
    process.env.POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH = path
    process.env.POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE = 'expected-nonce'
    try {
      const hooks = await PowerContextPlugin(pluginInput())
      expect(hooks.tool?.pc_remember).toBeDefined()
      expect(await readFile(path, 'utf8')).toBe('expected-nonce')
    } finally {
      await rm(path, { force: true })
    }
  })

  it('recalls, captures, and injects context once without persisting it through chat.message', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, body })
      const binding = bindingResponse(url, body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        const content = 'Parser decision: preserve the public token shape.'
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content,
          content_bytes: Buffer.byteLength(content),
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))

    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )
    expect(incoming.parts).toHaveLength(1)

    const transformed = { messages: [incoming] }
    await hooks['experimental.chat.messages.transform']?.({}, transformed as any)
    await hooks['experimental.chat.messages.transform']?.({}, transformed as any)

    expect(incoming.parts).toHaveLength(2)
    expect(incoming.parts[1]).toMatchObject({ synthetic: true, messageID: 'msg-1', sessionID: 'session-1' })
    expect(incoming.parts[1]?.text).toBe('PowerContext host-supplied context.\n\nParser decision: preserve the public token shape.')
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/context/prepare',
      'http://127.0.0.1:8000/v1/sources/content',
    ])
    expect(calls[2]?.body.source_id).toMatch(/^opencode-user-prompt:/)
    expect(calls[2]?.body.metadata.origin).toBe('opencode')
  })

  it.each([
    ['text whose preparation is empty', { type: 'text', text: 'revised: rename the parser instead' }, 'empty'],
    ['text whose preparation fails', { type: 'text', text: 'revised: rename the parser instead' }, 'failed'],
    ['blank text', { type: 'text', text: '  ' }, 'not requested'],
    ['only an attachment', { type: 'file', mime: 'image/png', url: 'data:image/png;base64,' }, 'not requested'],
  ] as const)(
    'drops the earlier context when a message ID is submitted again with %s',
    async (_label, revisedPart, outcome) => {
      process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
      const queries: string[] = []
      vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
        const body = init.body ? JSON.parse(String(init.body)) : undefined
        const binding = bindingResponse(url, body)
        if (binding) return binding
        if (url.endsWith('/v1/context/prepare')) {
          queries.push(body.query)
          if (String(body.query).includes('revised')) {
            if (outcome === 'failed') return Response.json({ detail: 'unavailable' }, { status: 503 })
            return Response.json({
              schema: 'powercontext.prepared-context.v1',
              status: 'empty',
              content: null,
              content_bytes: 0,
            })
          }
          const content = String(body.query).includes('changelog') ? 'Changelog context.' : 'Parser context.'
          return Response.json({
            schema: 'powercontext.prepared-context.v1',
            status: 'ready',
            content,
            content_bytes: Buffer.byteLength(content),
          })
        }
        return Response.json({ position: 7 }, { status: 202 })
      }))
      const hooks = await PowerContextPlugin(pluginInput())
      const message = (id: string, part: { type: string; text?: string }) => ({
        info: { id, sessionID: 'session-1', role: 'user' },
        parts: [{ ...part, messageID: id, sessionID: 'session-1' }],
      })
      const text = (value: string) => ({ type: 'text', text: value })
      const submit = async (incoming: ReturnType<typeof message>) => hooks['chat.message']?.(
        { sessionID: 'session-1', messageID: incoming.info.id },
        { message: incoming.info, parts: incoming.parts } as any,
      )

      await submit(message('msg-1', text('continue the parser work')))
      await submit(message('msg-2', text('then update the changelog')))
      const revised = message('msg-1', revisedPart)
      await submit(revised)
      expect(queries).toHaveLength(outcome === 'not requested' ? 2 : 3)

      await hooks['experimental.chat.messages.transform']?.({}, { messages: [revised] } as any)
      expect(revised.parts).toHaveLength(1)

      const other = message('msg-2', text('then update the changelog'))
      await hooks['experimental.chat.messages.transform']?.({}, { messages: [other] } as any)
      expect(other.parts[1]?.text).toBe('PowerContext host-supplied context.\n\nChangelog context.')
    },
  )

  it('captures without preparing or injecting context when prompt recall is disabled', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, body })
      return bindingResponse(url, body) ?? Response.json({ position: 7 }, { status: 202 })
    }))

    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )
    await hooks['experimental.chat.messages.transform']?.({}, { messages: [incoming] } as any)

    expect(incoming.parts).toHaveLength(1)
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/sources/content',
    ])
    expect(calls[1]?.body).toMatchObject({ scope_id: 'project:test', content: 'continue the parser work' })
  })

  it('authenticates with the credential that setup saved for the Server', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'powercontext-opencode-credential-'))
    process.env.OPENCODE_CONFIG_DIR = directory
    process.env.POWERCONTEXT_OPENCODE_BASE_URL = 'http://127.0.0.1:8000'
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const credentials = join(directory, 'powercontext', 'credentials.json')
    const calls: Array<{ url: string; authorization: string | null }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const authorization = new Headers(init.headers).get('Authorization')
      calls.push({ url, authorization })
      if (authorization !== 'Bearer saved-token') return Response.json({ detail: 'unauthorized' }, { status: 401 })
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      return bindingResponse(url, body) ?? Response.json({ position: 7 }, { status: 202 })
    }))
    async function sendPrompt(): Promise<void> {
      const hooks = await PowerContextPlugin(pluginInput())
      const incoming = userMessage()
      await expect(hooks['chat.message']?.(
        { sessionID: 'session-1', messageID: 'msg-1' },
        { message: incoming.info, parts: incoming.parts } as any,
      )).resolves.toBeUndefined()
    }
    try {
      await mkdir(join(directory, 'powercontext'))
      await writeFile(credentials, JSON.stringify({
        version: 1, server_url: 'http://127.0.0.1:8000', authorization: 'Bearer saved-token',
      }))
      await chmod(credentials, 0o600)
      await sendPrompt()
      expect(calls).toEqual([
        { url: 'http://127.0.0.1:8000/v1/scope-bindings/resolve', authorization: 'Bearer saved-token' },
        { url: 'http://127.0.0.1:8000/v1/sources/content', authorization: 'Bearer saved-token' },
      ])

      // Without a saved credential the plugin sends none, and the Server's refusal still fails open.
      calls.length = 0
      await rm(credentials)
      await sendPrompt()
      expect(calls).toEqual([{ url: 'http://127.0.0.1:8000/v1/scope-bindings/resolve', authorization: null }])
    } finally {
      await rm(directory, { recursive: true, force: true })
    }
  })

  it('offers the prepare tool only while prompt recall is on', async () => {
    const recall = Object.keys((await PowerContextPlugin(pluginInput())).tool ?? {})
    expect(recall).toContain('pc_prepare_context')

    // Behind the gateway a prepared-context tool result would make Core reject every later turn of the session.
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const gateway = Object.keys((await PowerContextPlugin(pluginInput())).tool ?? {})
    expect(gateway).toEqual(recall.filter((name) => name !== 'pc_prepare_context'))
    expect(gateway).toContain('pc_search')
  })

  it('sends no request for a prompt when prompt recall and capture are both disabled', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS = 'false'
    const fetch = vi.fn(async () => Response.json({}))
    vi.stubGlobal('fetch', fetch)

    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )
    await hooks['experimental.chat.messages.transform']?.({}, { messages: [incoming] } as any)

    expect(incoming.parts).toHaveLength(1)
    expect(fetch).not.toHaveBeenCalled()
  })

  it('fails open when the Server is unavailable', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    await expect(hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )).resolves.toBeUndefined()
    await hooks['experimental.chat.messages.transform']?.({}, { messages: [incoming] } as any)
    expect(incoming.parts).toHaveLength(1)
  })

  it('normalizes the JSON string representation emitted by opencode run', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init.body)) })
      const binding = bindingResponse(url, calls.at(-1)?.body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    incoming.parts[0]!.text = '"multi word prompt"'

    await hooks['chat.message']?.(
      { sessionID: 'session-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )

    expect(calls.find((call) => call.url.endsWith('/v1/context/prepare'))?.body.query).toBe('multi word prompt')
    expect(calls.find((call) => call.url.endsWith('/v1/sources/content'))?.body.content).toBe('multi word prompt')
  })

  it('preserves intentional outer quotes in an already-decoded chat message', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init.body)) })
      const binding = bindingResponse(url, calls.at(-1)?.body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    incoming.parts[0]!.text = '"preserve these quotes"'

    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )

    expect(calls.find((call) => call.url.endsWith('/v1/context/prepare'))?.body.query).toBe('"preserve these quotes"')
    expect(calls.find((call) => call.url.endsWith('/v1/sources/content'))?.body.content).toBe('"preserve these quotes"')
  })

  it('sends the end of a long prompt as the recall query and captures the whole prompt', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init.body)) })
      const binding = bindingResponse(url, calls.at(-1)?.body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    const prompt = `${'earlier context '.repeat(1_000)}Which service owns the retry?`
    incoming.parts[0]!.text = prompt

    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )

    expect(calls.find((call) => call.url.endsWith('/v1/context/prepare'))?.body.query).toBe(prompt.slice(-8_192))
    expect(calls.find((call) => call.url.endsWith('/v1/sources/content'))?.body.content).toBe(prompt)
  })

  it('guides the agent to record a task outcome only at an actual boundary', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body))
      calls.push({ url, body })
      return bindingResponse(url, body) ?? Response.json({ position: 7 }, { status: 202 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const output = { system: ['Existing host guidance.'] }
    await hooks['experimental.chat.system.transform']?.({ model: {} as never }, output)
    expect(output.system[0]).toBe('Existing host guidance.')
    const guidance = output.system.slice(1).join('\n')
    expect(guidance).toContain('pc_task_outcome')
    expect(guidance).toContain('actually complete or explicitly interrupted')
    expect(guidance).toContain('intermediate turns')
    for (const event of ['prompt boundary', 'Stop', 'session end']) expect(guidance).toContain(event)
    expect(calls).toEqual([])

    const ask = vi.fn(async () => undefined)
    const outcome = {
      schema: 'powercontext.task-outcome.v1', trust: 'untrusted_observation',
      objective: 'Fix the parser', status: 'succeeded', summary: 'The parser fix passed validation.',
      observations: [{ text: 'The regression passes.', basis: 'declared', evidence: [] }],
      checks: [], produced_artifacts: [], remaining_work: [],
    }
    const result = await hooks.tool?.pc_task_outcome?.execute(
      { source_id: 'parser-fix-outcome', outcome },
      {
        sessionID: 'session-1', messageID: 'msg-1', agent: 'build',
        directory: '/tmp/project', worktree: '/tmp/project',
        abort: new AbortController().signal, metadata: vi.fn(), ask,
      },
    )
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({
      permission: 'powercontext', patterns: ['record_task_outcome'],
    }))
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/work/outcomes/record',
    ])
    expect(calls[1]?.body).toEqual({ scope_id: 'project:test', source_id: 'parser-fix-outcome', outcome })
    expect(JSON.parse(String(result))).toMatchObject({ ok: true, status: 202 })
  })

  it('asks before a durable tool operation', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      return bindingResponse(url, body) ?? Response.json({ revision: 1 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const ask = vi.fn(async () => undefined)
    const result = await hooks.tool?.pc_remember?.execute(
      { kind: 'decision', text: 'Keep the stable v1 plugin API.' },
      {
        sessionID: 'session-1',
        messageID: 'msg-1',
        agent: 'build',
        directory: '/tmp/project',
        worktree: '/tmp/project',
        abort: new AbortController().signal,
        metadata: vi.fn(),
        ask,
      },
    )
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ permission: 'powercontext' }))
    expect(JSON.parse(String(result))).toMatchObject({ ok: true })
  })

  it('puts an ask rule for its permission ahead of the user permission rules', async () => {
    const hooks = await PowerContextPlugin(pluginInput())
    const configure = async (permission?: unknown) => {
      const config: any = permission === undefined ? {} : { permission }
      await hooks.config?.(config)
      return config.permission
    }
    // OpenCode applies the last matching rule, so each rule the user configures still decides what it matches.
    expect(await configure()).toEqual({ 'powercontex?': 'ask' })
    const rules = { bash: 'ask', powercontext: { commit_handoff: 'allow' }, '*': 'deny' }
    expect(Object.entries(await configure(rules))).toEqual([['powercontex?', 'ask'], ...Object.entries(rules)])
    const configured = await configure({ powercontext: 'allow' })
    expect(Object.entries(await configure(configured))).toEqual([['powercontex?', 'ask'], ['powercontext', 'allow']])
    // A user rule under the default's key keeps it, and the default takes the next key that matches the permission.
    const wildcard = { 'powercontex?': { commit_handoff: 'allow' } }
    const kept = await configure(wildcard)
    expect(Object.entries(kept)).toEqual([['powerconte?t', 'ask'], ...Object.entries(wildcard)])
    expect(Object.entries(await configure(kept))).toEqual(Object.entries(kept))
    expect(await configure('allow')).toBe('allow')
  })

  it('captures a Working Note through the scoped operation', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, body })
      return bindingResponse(url, body) ?? Response.json({ status: 'accepted' }, { status: 202 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const ask = vi.fn(async () => undefined)
    const result = await hooks.tool?.pc_capture_working_note?.execute(
      {
        source_id: 'note-1',
        content: 'Parser validation is still in progress.',
        session_id: 'session-1',
        note_kind: 'validation',
        expires_at: '2030-01-02T00:00:00Z',
      },
      {
        sessionID: 'session-1', messageID: 'msg-1', agent: 'build',
        directory: '/tmp/project', worktree: '/tmp/project',
        abort: new AbortController().signal, metadata: vi.fn(), ask,
      },
    )
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ permission: 'powercontext' }))
    expect(calls.find((call) => call.url.endsWith('/v1/sources/working-notes'))?.body).toEqual({
      source_id: 'note-1',
      content: 'Parser validation is still in progress.',
      session_id: 'session-1',
      note_kind: 'validation',
      expires_at: '2030-01-02T00:00:00Z',
      scope_id: 'project:test',
    })
    expect(JSON.parse(String(result))).toMatchObject({ ok: true, status: 202 })
  })

  it('forwards advisory rollover reasons through both Handoff draft tools', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body))
      calls.push({ url, body })
      return bindingResponse(url, body) ?? Response.json({ ok: true })
    }))
    const hooks = await PowerContextPlugin(pluginInput())
    const boundarySource = { name: 'content', source_id: 'turn-1' }
    const reasons = ['host_context_budget', 'context_quality']
    const context = {
      sessionID: 'session-1',
      messageID: 'msg-1',
      agent: 'build',
      directory: '/tmp/project',
      worktree: '/tmp/project',
      abort: new AbortController().signal,
      metadata: vi.fn(),
      ask: vi.fn(async () => undefined),
    }

    await hooks.tool?.pc_handoff_activate?.execute({
      boundary_source: boundarySource,
      objective: 'Continue in a fresh session.',
      rollover_reasons: reasons,
    }, context)
    await hooks.tool?.pc_handoff_prepare?.execute({
      objective: 'Continue in a fresh session.',
      evidence: [{ kind: 'source', source_ref: boundarySource }],
      rollover_reasons: reasons,
    }, context)

    expect(calls.filter((call) => call.url.includes('/v1/handoff/'))).toEqual([
      { url: 'http://127.0.0.1:8000/v1/handoff/activate', body: {
        boundary_source: boundarySource,
        objective: 'Continue in a fresh session.',
        evidence: [],
        rollover_reasons: reasons,
        scope_id: 'project:test',
      } },
      { url: 'http://127.0.0.1:8000/v1/handoff/prepare', body: {
        objective: 'Continue in a fresh session.',
        evidence: [{ kind: 'source', source_ref: boundarySource }],
        rollover_reasons: reasons,
        scope_id: 'project:test',
      } },
    ])
  })

  it('publishes strict generation references and preserves optional Source locators', async () => {
    const hooks = await PowerContextPlugin(pluginInput())
    for (const name of ['pc_experience_generate', 'pc_skill_generate'] as const) {
      const definition = hooks.tool?.[name]!
      const parameters = tool.schema.object(definition.args)
      const schema = tool.schema.toJSONSchema(parameters, { io: 'input' }) as any
      const valid = name === 'pc_experience_generate'
        ? { source_refs: [{ name: 'content', source_id: 'turn-1', locator: { kind: 'sequence', sequence: 1 } }], artifact_refs: [] }
        : { origin: 'source', source_refs: [{ name: 'content', source_id: 'turn-1' }], artifact_refs: [] }

      expect(parameters.safeParse(valid).success).toBe(true)
      expect(parameters.safeParse({ ...valid, target: { family: 'skill', artifact_id: 'one', revision: 1, kind: 'extra' } }).success).toBe(false)
      expect(parameters.safeParse({ ...valid, artifact_refs: [{ family: 'skill', artifact_id: 'one', revision: 1, kind: 'extra' }] }).success).toBe(false)
      expect(schema.properties.target.additionalProperties).toBe(false)
      expect(schema.properties.artifact_refs.items.additionalProperties).toBe(false)
      expect(schema.properties.source_refs.items.additionalProperties).toBe(false)
      expect(schema.properties.source_refs.items.properties).toHaveProperty('locator')
    }
  })

  it('uses the generation deadline for model-backed generation and Handoff Draft preparation', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    process.env.POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS = '50'
    process.env.POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS = '1000'
    const timeouts = controlRequestTimeouts()
    const pending = new Map<string, (response: Response) => void>()
    const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
      const binding = bindingResponse(url, init.body ? JSON.parse(String(init.body)) : undefined)
      if (binding) return binding
      return new Promise<Response>((resolve, reject) => {
        pending.set(new URL(url).pathname, resolve)
        init.signal?.addEventListener('abort', () => reject(init.signal?.reason), { once: true })
      })
    })
    vi.stubGlobal('fetch', fetchMock)
    const hooks = await PowerContextPlugin(pluginInput())
    const context = {
      sessionID: 'session-1', messageID: 'msg-1', agent: 'build', directory: '/tmp/project', worktree: '/tmp/project',
      abort: new AbortController().signal, metadata: vi.fn(), ask: vi.fn(async () => undefined),
    }
    const ordinary = hooks.tool?.pc_search?.execute({ query: 'timeout' }, context)
    const generation = hooks.tool?.pc_experience_generate?.execute({
      source_refs: [{ name: 'content', source_id: 'turn-1', locator: { kind: 'sequence', sequence: 1 } }],
      artifact_refs: [],
    }, context)

    await vi.waitFor(() => {
      expect(pending.has('/v1/memory/search')).toBe(true)
      expect(pending.has('/v1/experience/generate')).toBe(true)
    })
    timeouts.expireThrough(50)
    expect(JSON.parse(String(await ordinary))).toMatchObject({ ok: false, code: 'unavailable' })
    pending.get('/v1/experience/generate')!(Response.json({ ok: true }))
    expect(JSON.parse(String(await generation))).toMatchObject({ ok: true })
    const generatedRequest = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/v1/experience/generate'))![1]
    expect(JSON.parse(String(generatedRequest.body))).toMatchObject({
      source_refs: [{ name: 'content', source_id: 'turn-1', locator: { kind: 'sequence', sequence: 1 } }],
    })
    const prepared = hooks.tool?.pc_handoff_prepare?.execute({
      objective: 'Continue the work.', evidence: [{ kind: 'source', source_ref: { name: 'content', source_id: 'turn-1' } }],
    }, context)
    await vi.waitFor(() => expect(pending.has('/v1/handoff/prepare')).toBe(true))
    timeouts.expireThrough(50)
    pending.get('/v1/handoff/prepare')!(Response.json({ ok: true }))
    expect(JSON.parse(String(await prepared))).toMatchObject({ ok: true })
  })

  it('marks timed-out generation and Handoff activation as unknown write outcomes', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    process.env.POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS = '100'
    process.env.POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS = '1000'
    const timeouts = controlRequestTimeouts()
    const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
      const binding = bindingResponse(url, init.body ? JSON.parse(String(init.body)) : undefined)
      if (binding) return binding
      return new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
      })
    })
    vi.stubGlobal('fetch', fetchMock)
    const hooks = await PowerContextPlugin(pluginInput())
    const context = {
      sessionID: 'session-1', messageID: 'msg-1', agent: 'build', directory: '/tmp/project', worktree: '/tmp/project',
      abort: new AbortController().signal, metadata: vi.fn(), ask: vi.fn(async () => undefined),
    }
    const generation = hooks.tool?.pc_skill_generate?.execute({
      origin: 'source', source_refs: [{ name: 'content', source_id: 'turn-1' }], artifact_refs: [],
    }, context)
    const generationRequests = () => fetchMock.mock.calls.filter(([url]) => url.endsWith('/v1/skill/generate'))
    await vi.waitFor(() => expect(generationRequests()).toHaveLength(1))
    expect(timeouts.schedule).toHaveBeenLastCalledWith(1000)
    timeouts.expireThrough(1000)
    expect(JSON.parse(String(await generation))).toMatchObject({ ok: false, code: 'unknown_write_outcome' })
    expect(JSON.parse(String(await generation)).message).toContain('pc_review_list')
    expect(generationRequests()).toHaveLength(1)
    const activation = hooks.tool?.pc_handoff_activate?.execute({
      boundary_source: { name: 'content', source_id: 'turn-1' }, objective: 'Continue the work.',
    }, context)
    const activationRequests = () => fetchMock.mock.calls.filter(([url]) => url.endsWith('/v1/handoff/activate'))
    await vi.waitFor(() => expect(activationRequests()).toHaveLength(1))
    expect(timeouts.schedule).toHaveBeenLastCalledWith(1000)
    timeouts.expireThrough(1000)
    expect(JSON.parse(String(await activation))).toMatchObject({ ok: false, code: 'unknown_write_outcome' })
    expect(JSON.parse(String(await activation)).message).toContain('Do not retry activation')
    expect(activationRequests()).toHaveLength(1)
  })

  it('does not send secret-shaped prompts', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const fetchMock = vi.fn(async () => Response.json({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    }))
    vi.stubGlobal('fetch', fetchMock)
    const hooks = await PowerContextPlugin(pluginInput())
    const incoming = userMessage()
    incoming.parts[0]!.text = 'api_key=sk-1234567890'
    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-1' },
      { message: incoming.info, parts: incoming.parts } as any,
    )
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(JSON.stringify(fetchMock.mock.calls)).not.toContain('sk-1234567890')
  })

  it('resolves automatic scope and capture cwd per OpenCode session', async () => {
    const firstDirectory = await mkdtemp(join(tmpdir(), 'powercontext-opencode-a-'))
    const secondDirectory = await mkdtemp(join(tmpdir(), 'powercontext-opencode-b-'))
    try {
      const calls: Array<{ url: string; body: any }> = []
      vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
        calls.push({ url, body: JSON.parse(String(init.body)) })
        const binding = bindingResponse(url, calls.at(-1)?.body)
        if (binding) return binding
        if (url.endsWith('/v1/context/prepare')) {
          return Response.json({
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          })
        }
        return Response.json({ position: 7 }, { status: 202 })
      }))
      const sessionDirectories = new Map([
        ['session-a', firstDirectory],
        ['session-b', secondDirectory],
      ])
      const input = pluginInput(sessionDirectories)
      const hooks = await PowerContextPlugin(input)

      for (const [sessionID, messageID] of [['session-a', 'msg-a'], ['session-b', 'msg-b']] as const) {
        await hooks.event?.({
          event: { type: 'session.created', properties: { info: { id: sessionID, directory: sessionDirectories.get(sessionID) } } },
        } as any)
        const incoming = userMessage()
        incoming.info.sessionID = sessionID
        incoming.info.id = messageID
        incoming.parts[0]!.sessionID = sessionID
        incoming.parts[0]!.messageID = messageID
        await hooks['chat.message']?.(
          { sessionID, messageID },
          { message: incoming.info, parts: incoming.parts } as any,
        )
      }

      const prepared = calls.filter((call) => call.url.endsWith('/v1/context/prepare'))
      expect(prepared).toHaveLength(2)
      expect(new Set(prepared.map((call) => call.body.scope_id))).toEqual(new Set(['default-scope']))
      const captured = calls.filter((call) => call.url.endsWith('/v1/sources/content'))
      expect(captured.map((call) => call.body.metadata.cwd)).toEqual([firstDirectory, secondDirectory])
      expect(input.client.session.get).not.toHaveBeenCalled()
    } finally {
      await rm(firstDirectory, { recursive: true, force: true })
      await rm(secondDirectory, { recursive: true, force: true })
    }
  })

  it('loads uncached session directories without inventing workspace Scopes', async () => {
    const firstProject = await mkdtemp(join(tmpdir(), 'powercontext-opencode-shared-'))
    const secondProject = await mkdtemp(join(tmpdir(), 'powercontext-opencode-isolated-'))
    try {
      const calls: Array<{ url: string; body: any }> = []
      vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
        calls.push({ url, body: JSON.parse(String(init.body)) })
        const binding = bindingResponse(url, calls.at(-1)?.body)
        if (binding) return binding
        if (url.endsWith('/v1/context/prepare')) {
          return Response.json({
            schema: 'powercontext.prepared-context.v1',
            status: 'empty',
            content: null,
            content_bytes: 0,
          })
        }
        return Response.json({ position: 7 }, { status: 202 })
      }))
      const input = pluginInput(new Map([
        ['session-a', firstProject],
        ['session-a-peer', firstProject],
        ['session-b', secondProject],
      ]))
      const hooks = await PowerContextPlugin(input)

      for (const [sessionID, messageID] of [
        ['session-a', 'msg-a'],
        ['session-a-peer', 'msg-a-peer'],
        ['session-b', 'msg-b'],
      ] as const) {
        const incoming = userMessage()
        incoming.info.sessionID = sessionID
        incoming.info.id = messageID
        incoming.parts[0]!.sessionID = sessionID
        incoming.parts[0]!.messageID = messageID
        await hooks['chat.message']?.(
          { sessionID, messageID },
          { message: incoming.info, parts: incoming.parts } as any,
        )
      }

      const prepared = calls.filter((call) => call.url.endsWith('/v1/context/prepare'))
      expect(prepared).toHaveLength(3)
      expect(prepared.map((call) => call.body.scope_id)).toEqual([
        prepared[0]?.body.scope_id,
        prepared[0]?.body.scope_id,
        prepared[2]?.body.scope_id,
      ])
      expect(prepared[2]?.body.scope_id).toBe(prepared[0]?.body.scope_id)
      const captured = calls.filter((call) => call.url.endsWith('/v1/sources/content'))
      expect(captured.map((call) => call.body.metadata.cwd)).toEqual([firstProject, firstProject, secondProject])
    } finally {
      await rm(firstProject, { recursive: true, force: true })
      await rm(secondProject, { recursive: true, force: true })
    }
  })

  it('clears the cached session context when the session is deleted', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init.body)) })
      const binding = bindingResponse(url, calls.at(-1)?.body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'empty',
          content: null,
          content_bytes: 0,
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))
    const sessionDirectories = new Map([['session-1', '/tmp/project-before-delete']])
    const input = pluginInput(sessionDirectories)
    const hooks = await PowerContextPlugin(input)

    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-before' },
      { message: userMessage().info, parts: userMessage().parts } as any,
    )
    sessionDirectories.set('session-1', '/tmp/project-after-delete')
    await hooks.event?.({
      event: { type: 'session.deleted', properties: { info: { id: 'session-1' } } },
    } as any)
    await hooks['chat.message']?.(
      { sessionID: 'session-1', messageID: 'msg-after' },
      { message: { ...userMessage().info, id: 'msg-after' }, parts: userMessage().parts } as any,
    )

    const captured = calls.filter((call) => call.url.endsWith('/v1/sources/content'))
    expect(captured.map((call) => call.body.metadata.cwd)).toEqual([
      '/tmp/project-before-delete',
      '/tmp/project-after-delete',
    ])
  })

  it('sends the session Scope only to the gateway provider while prompt recall is off', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS = 'false'
    process.env.POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER = 'powercontext-gateway'
    const calls: Array<{ url: string; body: any }> = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(String(init.body)) })
      return bindingResponse(url, calls.at(-1)?.body) ?? Response.json({}, { status: 404 })
    }))
    const hooks = await PowerContextPlugin(pluginInput())

    expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({ 'X-PowerContext-Scope-ID': 'default-scope' })
    expect(await modelHeaders(hooks, 'openai')).toEqual({})
    expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({ 'X-PowerContext-Scope-ID': 'default-scope' })
    // The Session keeps the Scope it resolved first, so every request of the Session selects the same Scope.
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/scope-bindings',
    ])

    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'true'
    expect(await modelHeaders(await PowerContextPlugin(pluginInput()), 'powercontext-gateway')).toEqual({})
  })

  it('sends no Scope header without a configured gateway provider', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const fetchMock = vi.fn(async () => Response.json({}))
    vi.stubGlobal('fetch', fetchMock)
    const hooks = await PowerContextPlugin(pluginInput())

    expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({})
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('sends no Scope header and keeps the request when the session Scope cannot be resolved', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER = 'powercontext-gateway'
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ code: 'unavailable' }, { status: 503 })))
    const input = pluginInput()
    const hooks = await PowerContextPlugin(input)

    expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({})
    expect(await modelHeaders(await PowerContextPlugin(pluginInput(new Map())), 'powercontext-gateway')).toEqual({})
    expect(input.client.app.log).toHaveBeenCalledWith({
      body: expect.objectContaining({ level: 'warn', message: JSON.stringify({ event: 'gateway_scope', outcome: 'failed' }) }),
    })
  })

  it('sends no Scope header and warns once per Session for a Scope ID the gateway header cannot carry', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER = 'powercontext-gateway'
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => (
      bindingResponse(url, JSON.parse(String(init.body))) ?? Response.json({}, { status: 404 })
    )))

    for (const scopeId of ['team,alpha', '团队']) {
      process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = scopeId
      const input = pluginInput()
      const hooks = await PowerContextPlugin(input)

      expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({})
      expect(await modelHeaders(hooks, 'powercontext-gateway')).toEqual({})
      const warnings = input.client.app.log.mock.calls
        .map(([request]: any) => request.body)
        .filter((body: any) => body.level === 'warn')
      expect(warnings).toEqual([expect.objectContaining({
        message: JSON.stringify({ event: 'gateway_scope', outcome: 'skipped', reason: 'scope_id_unsupported' }),
      })])
      expect(JSON.stringify(input.client.app.log.mock.calls)).not.toContain(scopeId)
    }

    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    expect(await modelHeaders(await PowerContextPlugin(pluginInput()), 'powercontext-gateway'))
      .toEqual({ 'X-PowerContext-Scope-ID': 'project:test' })
  })

  it('fails open when the OpenCode session directory is unavailable', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const fetchMock = vi.fn(async () => Response.json({
      schema: 'powercontext.prepared-context.v1',
      status: 'empty',
      content: null,
      content_bytes: 0,
    }))
    vi.stubGlobal('fetch', fetchMock)
    const hooks = await PowerContextPlugin(pluginInput(new Map()))

    await hooks['chat.message']?.(
      { sessionID: 'missing-session', messageID: 'msg-1' },
      { message: userMessage().info, parts: userMessage().parts } as any,
    )

    expect(fetchMock).not.toHaveBeenCalled()
  })
})
