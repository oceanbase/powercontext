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
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { activate } from '../dist/powercontext/main.mjs'
import { host } from './host.mjs'

function fixture(t, settings) {
  const alma = host(activate, settings)
  const requests = []
  const local = []
  const content = 'Historical evidence 历史'
  const api = {
    memory: {},
    workspace: {},
    scope: 'project',
    prepared: { schema: 'powercontext.prepared-context.v1', status: 'ready', content, content_bytes: Buffer.byteLength(content) },
    write: ({ source_id }) => Response.json({ status: 'accepted', position: 1, source: { name: 'content', source_id } }, { status: 202 }),
  }
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const path = new URL(url).pathname
    if (path === '/api/settings') return Response.json({ memory: api.memory })
    if (path.startsWith('/api/workspaces/')) return Response.json(api.workspace)
    if (path.startsWith('/api/threads/')) {
      local.push({ url, init })
      return alma.threadView(url)
    }
    const body = JSON.parse(init.body)
    requests.push({ path, body, headers: new Headers(init.headers) })
    if (path === '/v1/scope-bindings/resolve') return Response.json({ scope_id: api.scope })
    if (path === '/v1/context/prepare') return api.prepare ? api.prepare(init) : Response.json(api.prepared)
    if (path === '/v1/sources/content') return api.write(body)
    throw new Error('unexpected operation')
  })
  const sources = () => requests.filter(r => r.path === '/v1/sources/content').map(r => r.body)
  return { ...alma, requests, sources, api, local }
}

test('appends evidence once, retains multipart input and captures original text by stable message identity', async t => {
  const { send, reply, api, sources, requests, commands, thread, hooks, plugin } = fixture(t)
  const parts = [{ type: 'text', text: 'one' }, { type: 'file', url: 'local-file' }, { type: 'text', text: 'two' }]
  const original = structuredClone(parts)
  const { parts: sent } = await send('one\ntwo', 'a', parts)
  assert.deepEqual(sent.slice(0, -1), original)
  assert.deepEqual(parts, original)
  assert.equal(sent.length, 4)
  assert.ok(sent.at(-1).text.includes(api.prepared.content))
  assert.deepEqual(requests[0].body, {
    allow_default: false, binding_keys: [{ integration: 'alma', kind: 'thread', external_id: thread.id }],
  })
  await reply()
  assert.deepEqual(sources().map(s => [s.scope_id, s.content]), [['project', 'one\ntwo'], ['project', 'Assistant text']])
  assert.equal((await commands.get('status')()).reply, 'accepted')
  await send('one\ntwo', 'a')
  await send('one\ntwo', 'b')
  assert.deepEqual(sources()[0], sources()[2])
  assert.notEqual(sources()[0].source_id, sources()[3].source_id)
  assert.ok(!JSON.stringify(requests).includes('local-file'))
  plugin.dispose()
  assert.equal(hooks.size, 0)
  assert.equal(commands.size, 0)
})

test('Alma sent-at and citation prefixes stay in the model view only', async t => {
  const { hooks, thread, sources, requests } = fixture(t)
  const original = { type: 'text', text: 'Almaprobe' }
  thread.messages = [{ id: 'row', threadId: thread.id, metadata: { source: 'app' }, message: { id: 'ui', role: 'user', parts: [original] } }]
  const parts = [{ type: 'text', text: '[Message sent-at: host time]' }, original]
  const output = {}
  await hooks.get('chat.message.willSend')({ threadId: thread.id, parts, content: parts.map(p => p.text).join('\n') }, output)
  assert.deepEqual(output.parts.slice(0, -1), parts)
  assert.equal(requests.find(r => r.path === '/v1/context/prepare').body.query, original.text)
  assert.equal(sources()[0].content, original.text)
  const identity = ['project', thread.id, 'ui', original.text].join('\0')
  assert.equal(sources()[0].source_id, 'alma-user-prompt:' + createHash('sha256').update(identity).digest('hex'))
  assert.deepEqual(sources()[0].metadata, {
    origin: 'alma', event: 'user_prompt_submit', session_id: thread.id, prompt_id: 'ui',
  })
})

test('native Memory selection owns the whole turn, including unbound and disabled projects', async t => {
  const { api, send, reply, requests, commands } = fixture(t, { scopeId: 'project' })
  api.memory = { source: 'powercontext', enabled: false }
  assert.deepEqual(await send(), {})
  api.memory.enabled = true
  assert.deepEqual(await send(), {})
  await reply()
  assert.equal((await commands.get('status')()).backend, 'native')
  assert.deepEqual(requests, [])
  api.memory.source = 'builtin'
  await send()
  api.memory.source = 'powercontext'
  await reply()
  assert.equal(requests.filter(r => r.path === '/v1/sources/content').length, 1)
})

test('project keys distinguish regular, worktree, personal and unresolvable workspaces', async t => {
  const { api, thread, send, requests, commands } = fixture(t, { bindingMode: 'project' })
  thread.workspaceId = 'tree'
  api.workspace = { id: 'tree', isWorktree: false, isSession: false, isTemporary: false }
  await send()
  api.workspace = { id: 'tree', isWorktree: true, parentWorkspaceId: 'parent' }
  assert.equal((await commands.get('status')()).projectId, 'parent')
  api.workspace = { id: 'tree', isWorktree: false, isSession: true }
  await send()
  api.workspace = { id: 'tree', isWorktree: true }
  assert.deepEqual(await send(), {})
  api.workspace = { id: 'mismatch', isWorktree: false, isTemporary: true }
  assert.deepEqual(await send(), {})
  thread.workspaceId = null
  await send()
  const resolutions = requests.filter(r => r.path === '/v1/scope-bindings/resolve')
  assert.deepEqual(resolutions.map(r => r.body), ['tree', 'parent', 'default', 'default'].map(external_id => ({
    binding_keys: [{ integration: 'alma', kind: 'project', external_id }], allow_default: false,
  })))
})

test('automated, recovery, compaction and subagent messages are not user submissions', async t => {
  const { thread, hooks, requests } = fixture(t)
  const parts = [{ type: 'text', text: 'Job' }]
  for (const fields of [
    { metadata: { source: 'app', automated: true } },
    { metadata: { source: 'heartbeat' } },
    { metadata: { source: 'app', isRecoveryInjected: true } },
    { metadata: { source: 'app', isCompactionIndicator: true } },
    { parentToolCallId: 't' },
  ]) {
    thread.messages = [{ id: 'row', threadId: thread.id, metadata: { source: 'app' }, message: { id: 'ui', role: 'user', parts }, ...fields }]
    await hooks.get('chat.message.willSend')({ threadId: thread.id, parts, content: 'Job' }, {})
  }
  assert.deepEqual(requests, [])
})

test('private, unverified, isolated, inaccessible and already modified turns never reach Server', async t => {
  const { send, thread, requests, context, reply } = fixture(t)
  for (const state of [true, null, undefined, 'false']) {
    thread.isIncognito = state
    assert.deepEqual(await send(), {})
    await reply()
  }
  thread.isIncognito = false
  thread.metadata = { isolated: true }
  await send()
  thread.metadata = {}
  const output = { content: 'earlier plugin' }
  assert.deepEqual(await send('test', 'a', undefined, output), { content: 'earlier plugin' })
  context.chat.getThread = async () => undefined
  await send()
  assert.deepEqual(requests, [])
})

test('credentials stay bound to the configured endpoint and never reach Alma or notifications', async t => {
  const { context, send, local, settings, commands, requests, notifications } = fixture(t, { useBearer: true })
  const token = 'fixture-only-value'
  context.ui.showInputBox = async () => token
  await commands.get('token')()
  await send()
  assert.equal(requests.length, 3)
  assert.ok(requests.every(r => r.headers.get('authorization') === 'Bearer ' + token))
  await send('hidden ' + token)
  assert.equal(requests.at(-1).body.query, 'hidden [REDACTED]')
  settings.serverUrl = 'https://other.example'
  await send()
  settings.serverUrl = 'http://other.example'
  settings.useBearer = false
  await send()
  assert.equal(requests.length, 5)
  assert.ok(!JSON.stringify([local, notifications]).includes(token))
})

test('shared privacy cases, echoed context and sensitive replies', async t => {
  const { send, reply, requests, sources, settings, commands, context } = fixture(t)
  const fixtureFile = new URL('../../../tests/fixtures/automatic_prompt_privacy.json', import.meta.url)
  for (const { id, prompt, sensitive, authorization } of JSON.parse(readFileSync(fixtureFile)).cases) {
    settings.useBearer = !!authorization
    if (authorization) {
      context.ui.showInputBox = async () => authorization.replace(/^Bearer /, '')
      await commands.get('token')()
    }
    requests.length = 0
    await send(prompt)
    assert.equal(sources().length, sensitive ? 0 : 1, id)
    const query = requests.find(r => r.path === '/v1/context/prepare')?.body.query
    if (sensitive) assert.ok(query?.includes('[REDACTED]'), id)
    else assert.equal(query, prompt.trim(), id)
  }
  requests.length = 0
  await send('How do bearer tokens expire?')
  await send('Rename ghs_x to ghs_y in the docs')
  assert.equal(sources().length, 2)
  requests.length = 0
  const result = await send()
  await reply('Authorization: Bearer example')
  await send(result.parts.at(-1).text)
  assert.equal(sources().length, 1)
})

test('privacy, active path and binding are checked again before a reply is stored', async t => {
  const { send, reply, api, thread, sources } = fixture(t, { capturePrompts: false })
  await send()
  thread.isIncognito = true
  await reply()
  thread.isIncognito = false
  await send()
  thread.messages[0].message.id = 'other-branch'
  await reply()
  await send()
  api.scope = 'other'
  await reply()
  assert.deepEqual(sources(), [])
})

test('fixed Scope, switches, response validation and unconfirmed writes', async t => {
  const { send, requests, commands, api, settings, sources } = fixture(t, { scopeId: 'project', capturePrompts: false })
  api.prepared.content_bytes++
  assert.deepEqual(await send(), {})
  assert.equal(requests[0].body.explicit_scope_id, 'project')
  assert.deepEqual(sources(), [])
  settings.capturePrompts = true
  settings.recall = false
  api.write = () => { throw new Error('lost response') }
  assert.deepEqual(await send(), {})
  assert.equal((await commands.get('status')()).prompt, 'unknown')
  assert.equal(sources().length, 1)
  settings.capturePrompts = settings.captureReplies = false
  requests.length = 0
  await send()
  assert.deepEqual(requests, [])
})

test('a late send cannot claim the next reply or inject its own history into a newer turn', async t => {
  const { send, reply, api, sources } = fixture(t)
  const entered = Promise.withResolvers()
  const release = Promise.withResolvers()
  api.prepare = async () => {
    entered.resolve()
    await release.promise
    return Response.json(api.prepared)
  }
  const earlier = send('first', 'one')
  await entered.promise
  api.prepare = undefined
  await send('second', 'two')
  release.resolve()
  assert.deepEqual(await earlier, {})
  await reply()
  assert.deepEqual(sources().map(s => s.content), ['second', 'Assistant text'])
})

test('recall deadline leaves time to capture original text', async t => {
  const { send, api, sources } = fixture(t)
  api.prepare = ({ signal }) => delay(5000, null, { signal })
  assert.deepEqual(await send(), {})
  assert.equal(sources()[0].content, 'Almaprobe')
})

test('inline host context stays out of recall and capture, and only app submissions participate', async t => {
  const { thread, hooks, sources, requests, commands } = fixture(t, { scopeId: 'project' })
  const original = 'Why did the rollback fail?'
  const row = {
    threadId: thread.id, message: { id: 'ui', role: 'user', parts: [{ type: 'text', text: original }] },
    metadata: { source: 'app' },
  }
  thread.messages = [row]
  const content = 'Alma ephemeral context\n\n' + original
  const parts = [{ type: 'text', text: content }]
  const send = async () => {
    const output = {}
    await hooks.get('chat.message.willSend')({ threadId: thread.id, parts, content }, output)
    return output
  }
  assert.deepEqual((await send()).parts[0], parts[0])
  assert.equal(requests[1].body.query, original)
  assert.equal(sources()[0].content, original)
  requests.length = 0
  for (const source of ['team', 'discord', 'telegram-group', 'feishu', 'weixin', 'dingtalk', 'loop', undefined]) {
    row.metadata = { source }
    assert.deepEqual(await send(), {})
  }
  row.metadata = { source: 'app', automated: true }
  assert.deepEqual(await send(), {})
  assert.deepEqual(requests, [])
  assert.equal((await commands.get('status')()).prompt, 'accepted')
  thread.isIncognito = true
  assert.equal((await commands.get('status')()).scope, 'incognito')
})

test('a delayed previous completion cannot consume a newer pending reply', async t => {
  const { hooks, send, reply, thread, sources } = fixture(t)
  await send('new question')
  const previous = { role: 'assistant', id: 'previous', parts: [{ type: 'text', text: 'old' }] }
  thread.messages.unshift({ threadId: thread.id, message: previous })
  await hooks.get('chat.message.didReceive')({ threadId: thread.id, message: previous })
  await reply('new answer')
  assert.deepEqual(sources().map(s => s.content), ['new question', 'new answer'])
})

test('regenerate recalls, ignores the previous completion and captures only the replacement', async t => {
  const { hooks, send, reply, thread, sources } = fixture(t)
  await send()
  await reply('old')
  const [question, old] = thread.messages
  const output = {}
  await hooks.get('chat.message.willSend')({
    threadId: thread.id, content: 'Almaprobe', parts: question.message.parts,
  }, output)
  assert.equal(output.parts.length, 2)
  await hooks.get('chat.message.didReceive')({ threadId: thread.id, message: old.message })
  const message = { id: 'new-id', role: 'assistant', parts: [{ type: 'text', text: 'new' }] }
  thread.messages[1] = { threadId: thread.id, message }
  await hooks.get('chat.message.didReceive')({ threadId: thread.id, message })
  assert.deepEqual(sources().map(s => s.content), ['Almaprobe', 'old', 'new'])
})

test('configuration diagnostics distinguish transport consent, authentication and conflicting scopes', async t => {
  const { settings, commands, requests, thread, send, reply, sources } = fixture(t, { serverUrl: 'http://lan.example' })
  const status = commands.get('status')
  assert.equal((await status()).scope, 'invalid_server')
  assert.deepEqual(requests, [])
  settings.allowInsecureHttp = true
  assert.equal((await status()).scope, 'project')
  settings.useBearer = true
  assert.equal((await status()).scope, 'credential_unavailable')
  settings.useBearer = false
  settings.bindingMode = 'project'
  thread.workspaceId = null
  settings.scopeId = 'project'
  assert.equal((await status()).scope, 'conflicting_scope_settings')
  settings.scopeId = ''
  await send('Deploy fails with password=temporary-fixture')
  assert.equal((await status()).prompt, 'sensitive_content')
  await reply('Here is a response')
  assert.deepEqual(sources(), [])
})
