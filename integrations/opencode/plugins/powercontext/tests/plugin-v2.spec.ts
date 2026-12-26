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
import { readFile, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'

import { afterEach, describe, expect, it, vi } from 'vitest'
import plugin, { PowerContextPlugin, PowerContextSetup } from '../src/index.ts'
import type { AgentInfo, Context, SessionContext, SessionPrompt, ToolInfo } from '../src/opencode-v2.ts'

const ENV_KEYS = [
  'POWERCONTEXT_OPENCODE_SCOPE_ID',
  'POWERCONTEXT_OPENCODE_PROMPT_RECALL',
  'POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER',
  'POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH',
  'POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE',
] as const

type Fake = {
  context: Context
  tools: ToolInfo[]
  agents: AgentInfo[]
  assert: ReturnType<typeof vi.fn>
  prompt: (event: SessionPrompt) => Promise<void>
  request: (event: SessionContext) => Promise<void>
  modelHeaders: (providerID: string, sessionID?: string) => Promise<Record<string, string>>
  emit: (event: { type: string; data?: { sessionID?: string } }) => Promise<void>
}

// A stand-in for the OpenCode 2 plugin context that records what the plugin registers.
function fakeContext(directories: Map<string, string> = new Map([['session-1', '/tmp/project']])): Fake {
  const hooks = new Map<string, (event: any) => Promise<void> | void>()
  const tools: ToolInfo[] = []
  const agents: AgentInfo[] = [
    { id: 'build', permissions: [{ action: '*', resource: '*', effect: 'allow' }, { action: 'doom_loop', resource: '*', effect: 'ask' }] },
    { id: 'plan', permissions: [{ action: '*', resource: '*', effect: 'allow' }, { action: 'edit', resource: '*', effect: 'deny' }] },
  ]
  const events: Array<(event: any) => void> = []
  const assert = vi.fn(async () => undefined)
  const context: Context = {
    agent: {
      async transform(callback) {
        callback({
          list: () => agents,
          update: (id, update) => {
            const agent = agents.find((candidate) => candidate.id === id)
            if (agent) update(agent)
          },
        })
      },
    },
    event: {
      subscribe: () => ({
        [Symbol.asyncIterator]: () => ({
          next: () => new Promise((resolve) => events.push((value) => resolve({ value, done: false }))),
        }),
      }),
    },
    permission: { assert },
    session: {
      async get({ sessionID }) {
        const directory = directories.get(sessionID)
        return { id: sessionID, location: directory ? { directory } : undefined }
      },
      async hook(name: string, callback: (event: any) => Promise<void> | void) {
        hooks.set(name, callback)
      },
    },
    tool: {
      async transform(callback) {
        callback({ add: (tool) => tools.push(tool) })
      },
    },
  }
  return {
    context,
    tools,
    agents,
    assert,
    prompt: async (event) => hooks.get('prompt')?.(event),
    request: async (event) => hooks.get('context')?.(event),
    modelHeaders: async (providerID, sessionID = 'session-1') => {
      const event = { sessionID, agent: 'build', model: { id: 'model', providerID }, kind: 'primary', headers: {} }
      await hooks.get('model.request')?.(event)
      return event.headers
    },
    emit: async (event) => {
      for (const listener of events.splice(0)) listener(event)
      await new Promise((resolve) => setTimeout(resolve, 0))
    },
  }
}

function toolCall(sessionID = 'session-1') {
  return { sessionID, agent: 'build', messageID: 'msg-1', id: 'call-1', signal: new AbortController().signal }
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

function serve(calls: Array<{ url: string; body: any }>, content = 'Parser decision: preserve the public token shape.') {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const body = init.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ url, body })
    const binding = bindingResponse(url, body)
    if (binding) return binding
    if (url.endsWith('/v1/context/prepare')) {
      return Response.json({
        schema: 'powercontext.prepared-context.v1',
        status: 'ready',
        content,
        content_bytes: Buffer.byteLength(content),
      })
    }
    return Response.json({ position: 7 }, { status: 202 })
  }))
}

function request(messageID: string): SessionContext {
  return {
    sessionID: 'session-1',
    system: [{ type: 'text', text: 'host instructions' }],
    messages: [
      { id: 'msg-0', role: 'user', content: [{ type: 'text', text: 'earlier prompt' }] },
      { id: 'reply-0', role: 'assistant', content: [{ type: 'text', text: 'earlier reply' }] },
      { id: messageID, role: 'user', content: [{ type: 'text', text: 'continue the parser work' }] },
    ],
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  for (const key of ENV_KEYS) delete process.env[key]
})

describe('PowerContext OpenCode 2 plugin', () => {
  it('exports the OpenCode 1 server and the OpenCode 2 setup from one module', () => {
    expect(plugin).toMatchObject({ id: 'powercontext-opencode', server: PowerContextPlugin, setup: PowerContextSetup })
  })

  it('signals successful activation with the doctor nonce', async () => {
    const path = join(tmpdir(), `powercontext-opencode-${randomUUID()}`)
    process.env.POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_PATH = path
    process.env.POWERCONTEXT_OPENCODE_ACTIVATION_PROBE_NONCE = 'expected-nonce'
    try {
      await PowerContextSetup(fakeContext().context)
      expect(await readFile(path, 'utf8')).toBe('expected-nonce')
    } finally {
      await rm(path, { force: true })
    }
  })

  it('registers direct tools with JSON Schema input', async () => {
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    const names = fake.tools.map((tool) => tool.name)
    expect(names).toContain('pc_search')
    expect(names).toContain('pc_prepare_context')
    for (const tool of fake.tools) expect(tool.options).toEqual({ codemode: false })
    const remember = fake.tools.find((tool) => tool.name === 'pc_remember')!
    expect(remember.input).toMatchObject({ type: 'object', required: ['kind', 'text'] })
    expect(remember.input).not.toHaveProperty('$schema')
    expect((remember.input.properties as any).kind.enum).toContain('decision')

    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const withoutRecall = fakeContext()
    await PowerContextSetup(withoutRecall.context)
    expect(withoutRecall.tools.map((tool) => tool.name)).not.toContain('pc_prepare_context')
  })

  it('asks before a durable tool operation and lets a rejection end the step', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    const remember = fake.tools.find((tool) => tool.name === 'pc_remember')!

    const result = await remember.execute({ kind: 'decision', text: 'Keep the stable plugin API.' }, toolCall())
    expect(fake.assert).toHaveBeenCalledWith({
      sessionID: 'session-1',
      agent: 'build',
      source: { type: 'tool', messageID: 'msg-1', id: 'call-1' },
      action: 'powercontext',
      resources: ['remember_memory'],
      metadata: { operation: 'remember_memory' },
    })
    expect(JSON.parse(result.content)).toMatchObject({ ok: true })

    const rejected = new Error('rejected')
    fake.assert.mockRejectedValueOnce(rejected)
    const before = calls.length
    await expect(remember.execute({ kind: 'decision', text: 'Rejected.' }, toolCall())).rejects.toBe(rejected)
    expect(calls).toHaveLength(before)
  })

  it('reads without asking and rejects arguments outside the schema', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    const search = fake.tools.find((tool) => tool.name === 'pc_search')!

    await search.execute({ query: 'parser' }, toolCall())
    expect(fake.assert).not.toHaveBeenCalled()
    expect(calls.at(-1)?.body).toMatchObject({ query: 'parser', limit: 8, mode: 'auto' })
    await expect(search.execute({ query: 7 }, toolCall())).rejects.toThrow(/query/)
  })

  it('adds an ask rule after each agent base rule so later rules still decide', async () => {
    const fake = fakeContext()
    // A transform that runs again on the same agents adds no second rule.
    await PowerContextSetup(fake.context)
    await PowerContextSetup(fake.context)
    expect(fake.agents[0]?.permissions).toEqual([
      { action: '*', resource: '*', effect: 'allow' },
      { action: 'powercontext', resource: '*', effect: 'ask' },
      { action: 'doom_loop', resource: '*', effect: 'ask' },
    ])
    expect(fake.agents[1]?.permissions?.[1]).toEqual({ action: 'powercontext', resource: '*', effect: 'ask' })
    expect(fake.agents[1]?.permissions?.[2]).toEqual({ action: 'edit', resource: '*', effect: 'deny' })
  })

  it('prepares and captures on prompt, then injects only into requests for that prompt', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const fake = fakeContext()
    await PowerContextSetup(fake.context)

    const prompt = { text: '  continue the parser work  ' }
    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-1', prompt })
    expect(prompt).toEqual({ text: '  continue the parser work  ' })
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/context/prepare',
      'http://127.0.0.1:8000/v1/sources/content',
    ])
    expect(calls[2]?.body).toMatchObject({
      content: 'continue the parser work',
      metadata: { origin: 'opencode', cwd: '/tmp/project', session_id: 'session-1', message_id: 'msg-1' },
    })

    const current = request('msg-1')
    await fake.request(current)
    expect(current.system.at(-1)?.text).toContain('PowerContext provides durable project history')
    expect(current.messages[2]?.content).toEqual([
      { type: 'text', text: 'continue the parser work' },
      {
        type: 'text',
        text: '\n\nPowerContext host-supplied context.\n\nParser decision: preserve the public token shape.',
      },
    ])
    expect(current.messages[0]?.content).toHaveLength(1)

    const later = request('msg-2')
    await fake.request(later)
    expect(later.messages[2]?.content).toHaveLength(1)
  })

  it('keeps each prompt\'s recall when a follow-up is admitted while the active turn runs', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    const calls: Array<{ url: string; body: any }> = []
    const recalled = new Map([
      ['continue the parser work', 'Parser decision: preserve the public token shape.'],
      ['then update the changelog', 'Changelog decision: group entries by package.'],
    ])
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      const body = init.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ url, body })
      const binding = bindingResponse(url, body)
      if (binding) return binding
      if (url.endsWith('/v1/context/prepare')) {
        const content = recalled.get(body.query)!
        return Response.json({
          schema: 'powercontext.prepared-context.v1',
          status: 'ready',
          content,
          content_bytes: Buffer.byteLength(content),
        })
      }
      return Response.json({ position: 7 }, { status: 202 })
    }))
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    const injected = (event: SessionContext) => {
      const content = event.messages.at(-1)?.content
      return Array.isArray(content) ? content.slice(1).map((part) => part.text) : []
    }

    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-1', prompt: { text: 'continue the parser work' } })
    const first = request('msg-1')
    await fake.request(first)
    // OpenCode admits the follow-up, and runs its prompt hook, before the active turn's next model call.
    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-2', prompt: { text: 'then update the changelog' } })
    const afterTool = request('msg-1')
    await fake.request(afterTool)
    const followUp = request('msg-2')
    await fake.request(followUp)

    const parser = '\n\nPowerContext host-supplied context.\n\nParser decision: preserve the public token shape.'
    expect(injected(first)).toEqual([parser])
    expect(injected(afterTool)).toEqual([parser])
    expect(injected(followUp)).toEqual([
      '\n\nPowerContext host-supplied context.\n\nChangelog decision: group entries by package.',
    ])
  })

  it('bounds the prompts it keeps per session and forgets them with the session', async () => {
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'project:test'
    serve([])
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    const recalls = async (messageID: string) => {
      const event = request(messageID)
      await fake.request(event)
      const content = event.messages[2]?.content
      return Array.isArray(content) && content.length > 1
    }

    for (let index = 1; index <= 9; index += 1) {
      await fake.prompt({ sessionID: 'session-1', messageID: `msg-${index}`, prompt: { text: `prompt ${index}` } })
    }
    expect(await recalls('msg-1')).toBe(false)
    expect(await recalls('msg-2')).toBe(true)
    expect(await recalls('msg-9')).toBe(true)

    await fake.emit({ type: 'session.deleted', data: { sessionID: 'session-1' } })
    expect(await recalls('msg-9')).toBe(false)
  })

  it('loads the session directory again after the session is deleted', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const directories = new Map([['session-1', '/tmp/project-before-delete']])
    const fake = fakeContext(directories)
    await PowerContextSetup(fake.context)

    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-1', prompt: { text: 'first prompt' } })
    directories.set('session-1', '/tmp/project-after-delete')
    await fake.emit({ type: 'session.deleted', data: { sessionID: 'session-1' } })
    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-2', prompt: { text: 'second prompt' } })

    const captured = calls.filter((call) => call.url.endsWith('/v1/sources/content'))
    expect(captured.map((call) => call.body.metadata.cwd)).toEqual([
      '/tmp/project-before-delete',
      '/tmp/project-after-delete',
    ])
  })

  it('sends the session Scope only to the gateway provider while prompt recall is off', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER = 'powercontext-gateway'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const fake = fakeContext()
    await PowerContextSetup(fake.context)

    expect(await fake.modelHeaders('powercontext-gateway')).toEqual({ 'X-PowerContext-Scope-ID': 'default-scope' })
    expect(await fake.modelHeaders('openai')).toEqual({})
    expect(calls.map((call) => call.url)).toEqual([
      'http://127.0.0.1:8000/v1/scope-bindings/resolve',
      'http://127.0.0.1:8000/v1/scope-bindings',
    ])

    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'true'
    const withRecall = fakeContext()
    await PowerContextSetup(withRecall.context)
    expect(await withRecall.modelHeaders('powercontext-gateway')).toEqual({})
  })

  it('sends no Scope header for a Scope ID the gateway header cannot carry', async () => {
    process.env.POWERCONTEXT_OPENCODE_PROMPT_RECALL = 'false'
    process.env.POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER = 'powercontext-gateway'
    process.env.POWERCONTEXT_OPENCODE_SCOPE_ID = 'team,alpha'
    const calls: Array<{ url: string; body: any }> = []
    serve(calls)
    const fake = fakeContext()
    await PowerContextSetup(fake.context)

    // OpenCode 2 gives plugins no log API, so the one warning per Session is dropped; the request goes on without
    // the header and the gateway uses its default Scope.
    expect(await fake.modelHeaders('powercontext-gateway')).toEqual({})
    expect(await fake.modelHeaders('powercontext-gateway')).toEqual({})
    expect(calls.find((call) => call.url.endsWith('/v1/scope-bindings/resolve'))?.body).toMatchObject({
      explicit_scope_id: 'team,alpha',
    })
  })

  it('fails open when the Server is unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new TypeError('connection refused')
    }))
    const fake = fakeContext()
    await PowerContextSetup(fake.context)
    await fake.prompt({ sessionID: 'session-1', messageID: 'msg-1', prompt: { text: 'continue' } })
    const current = request('msg-1')
    await fake.request(current)
    expect(current.messages[2]?.content).toHaveLength(1)
    const search = fake.tools.find((tool) => tool.name === 'pc_search')!
    expect(JSON.parse((await search.execute({ query: 'parser' }, toolCall())).content)).toMatchObject({
      ok: false,
      code: 'unavailable',
    })
  })
})
