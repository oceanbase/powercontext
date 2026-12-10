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
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { tmpdir } from 'node:os'
import { after, before, beforeEach, test } from 'node:test'
import { queryObservations } from '../shared/observations.mjs'

const pluginRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const hookPath = join(pluginRoot, 'hooks', 'user_prompt_submit.mjs')
const { cases: privacyCases } = JSON.parse(await readFile(
  new URL('../../../../../tests/fixtures/automatic_prompt_privacy.json', import.meta.url), 'utf8',
))
const { cases: queryBoundCases } = JSON.parse(await readFile(
  new URL('../../../../../tests/fixtures/recall_query_bound.json', import.meta.url), 'utf8',
))
const expand = segments => segments.map(({ text, repeat = 1 }) => text.repeat(repeat)).join('')
let server
let serverUrl
const requests = []
let override = {}
let dataDir

test('automatic prompt privacy preserves preparation and original accepted events', async t => {
  const scenarios = [
    ...privacyCases.map(sample => ({ sample, capture: true })),
    ...privacyCases.filter(sample => sample.id.endsWith('-header')).map(sample => ({ sample, capture: false })),
  ]
  for (const { sample, capture } of scenarios) {
    await t.test(`${sample.id}-capture-${capture}`, async () => {
      requests.length = 0
      const result = await invoke({
        hookEventName: 'UserPromptSubmit', cwd: dataDir, sessionId: `privacy-${sample.id}`,
        turnId: '1', prompt: sample.prompt,
      }, {
        POWERCONTEXT_ZCODE_AUTHORIZATION: sample.authorization ?? '',
        POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: String(capture),
      })
      const prepares = requests.filter(item => item.path === '/v1/context/prepare')
      const captures = requests.filter(item => item.path === '/v1/sources/content')
      assert.equal(prepares.length, 1, result.stderr)
      assert.equal(captures.length, sample.sensitive || !capture ? 0 : 1)
      if (sample.sensitive) {
        assert.doesNotMatch(JSON.stringify(requests), /synthetic[-_]?value[-_]?2084/i)
        assert.doesNotMatch(JSON.stringify(result), /synthetic[-_]?value[-_]?2084/i)
      } else {
        assert.equal(captures[0].body.content, sample.prompt)
        assert.equal(prepares[0].body.query, sample.prompt)
      }
    })
  }
})

beforeEach(() => {
  requests.length = 0
  override = {}
})

test('the recall query keeps the end of a long prompt', async t => {
  for (const sample of queryBoundCases) {
    await t.test(sample.id, async () => {
      requests.length = 0
      const result = await invoke({
        hookEventName: 'UserPromptSubmit', cwd: dataDir, sessionId: `query-${sample.id}`,
        turnId: '1', prompt: expand(sample.prompt),
      })
      const prepares = requests.filter(item => item.path === '/v1/context/prepare')
      assert.equal(prepares.length, 1, result.stderr)
      assert.equal(prepares[0].body.query, expand(sample.query))
    })
  }
})

before(async () => {
  dataDir = await mkdtemp(join(tmpdir(), 'pc-zcode-observations-'))
  server = createServer(async (request, response) => {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    requests.push({ path: request.url, body })
    response.setHeader('Content-Type', 'application/json')
    const replacement = override[request.url]
    if (replacement) {
      if (replacement.delayMs) await new Promise(resolve => setTimeout(resolve, replacement.delayMs))
      response.statusCode = replacement.status
      response.end(JSON.stringify(replacement.body))
      return
    }
    if (request.url === '/v1/scope-bindings/resolve') {
      response.end(JSON.stringify({ scope_id: 'scope-test' }))
    } else if (request.url === '/v1/context/prepare') {
      const content = 'Remember the blue deployment.'
      response.end(JSON.stringify({
        schema: 'powercontext.prepared-context.v1', status: 'ready',
        content, content_bytes: Buffer.byteLength(content),
      }))
    } else if (request.url === '/v1/sources/content') {
      response.statusCode = 202
      response.end(JSON.stringify({
        status: 'accepted', source: { name: 'content', source_id: body.source_id }, position: 1,
      }))
    } else {
      response.statusCode = 404
      response.end('{}')
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  serverUrl = `http://127.0.0.1:${server.address().port}`
})

after(async () => {
  await rm(dataDir, { recursive: true, force: true })
  await new Promise(resolve => server.close(resolve))
})

function invoke(payload, environment = {}, script = hookPath) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [script], {
      env: { ...process.env, POWERCONTEXT_ZCODE_SERVER_URL: serverUrl, ZCODE_PLUGIN_DATA: dataDir, ...environment },
      stdio: ['pipe', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk })
    child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk })
    child.on('error', reject)
    child.on('close', code => resolve({ code, stdout, stderr }))
    child.stdin.end(JSON.stringify(payload))
  })
}

test('plugin declares a ZCode prompt hook and Server MCP endpoint', async () => {
  const manifest = JSON.parse(await readFile(join(pluginRoot, '.zcode-plugin', 'plugin.json'), 'utf8'))
  const hooks = JSON.parse(await readFile(join(pluginRoot, 'hooks', 'hooks.json'), 'utf8'))
  const mcp = JSON.parse(await readFile(join(pluginRoot, '.mcp.json'), 'utf8'))
  assert.equal(manifest.name, 'powercontext')
  assert.equal(hooks.hooks.UserPromptSubmit[0].hooks[0].type, 'process')
  assert.equal(mcp.mcpServers.powercontext.url, 'http://127.0.0.1:8000/mcp')
})

test('hook resolves Scope, injects prepared context and captures one Source', async t => {
  // Outside any Git repository, so the workspace keys do not depend on where the suite is checked out.
  const cwd = await mkdtemp(join(tmpdir(), 'pc-zcode-hook-'))
  t.after(() => rm(cwd, { recursive: true, force: true }))
  const payload = {
    hookEventName: 'UserPromptSubmit', sessionId: 'session-1', turnId: 'turn-2',
    cwd, prompt: 'What color is the deployment?',
  }
  const result = await invoke(payload)
  assert.equal(result.code, 0)
  assert.equal(result.stderr, '')
  const output = JSON.parse(result.stdout)
  assert.equal(output.hookSpecificOutput.hookEventName, 'UserPromptSubmit')
  assert.match(output.hookSpecificOutput.additionalContext,
    /\}\n\nPowerContext context for this request\.\n\nRemember the blue deployment\.$/)
  assert.deepEqual(requests.map(request => request.path), [
    '/v1/scope-bindings/resolve', '/v1/context/prepare', '/v1/sources/content',
  ])
  assert.deepEqual(
    requests[0].body.binding_keys.map(key => `${key.integration}:${key.kind}`),
    ['zcode:session', 'shared:workspace', 'zcode:workspace'],
  )
  assert.equal(requests[1].body.scope_id, 'scope-test')
  assert.equal(requests[2].body.scope_id, 'scope-test')
  assert.match(requests[2].body.source_id, /^zcode-user-prompt:[0-9a-f]{64}$/)
  const repeated = await invoke(payload)
  assert.equal(JSON.parse(repeated.stdout).hookSpecificOutput.hookEventName, 'UserPromptSubmit')
  assert.equal(requests.at(-1).body.source_id, requests[2].body.source_id)
  await invoke({ ...payload, turnId: 'turn-3' })
  assert.notEqual(requests.at(-1).body.source_id, requests[2].body.source_id)
  await invoke({ ...payload, turnId: undefined })
  const fallbackId = requests.at(-1).body.source_id
  await invoke({ ...payload, turnId: undefined })
  assert.equal(requests.at(-1).body.source_id, fallbackId)
})

test('capture can be disabled without skipping recall', async () => {
  const result = await invoke({
    hook_event_name: 'UserPromptSubmit', session_id: 'session-2', turnId: 'turn-3',
    cwd: pluginRoot, prompt: 'Recall the deployment.',
  }, { POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: 'false' })
  assert.equal(result.code, 0)
  assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
  assert.deepEqual(requests.map(request => request.path), [
    '/v1/scope-bindings/resolve', '/v1/context/prepare',
  ])
})

test('prompt recall can be turned off while capture continues', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'session-recall-off', turnId: 'turn-1',
    cwd: pluginRoot, prompt: 'Recall the deployment.' }
  for (const value of ['false', 'OFF', '0', 'no']) {
    requests.length = 0
    const result = await invoke(payload, { POWERCONTEXT_ZCODE_PROMPT_RECALL: value })
    assert.equal(result.code, 0)
    assert.equal(result.stderr, '')
    // No prepared context and no binding note: the PowerContext gateway owns prompt-time context.
    assert.equal(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, '')
    assert.deepEqual(requests.map(request => request.path), ['/v1/scope-bindings/resolve', '/v1/sources/content'])
    assert.equal(requests[1].body.content, payload.prompt)
  }
  const { observation } = await queryObservations(payload, { serverUrl }, dataDir)
  assert.equal(observation.stages.prepare.reason, 'prompt_recall_disabled')
  assert.equal(observation.stages.capture.state, 'accepted')
  assert.equal(observation.stages.context_output.reason, 'prompt_recall_disabled')
  for (const value of ['true', 'on', 'unexpected']) {
    requests.length = 0
    const result = await invoke({ ...payload, sessionId: 'session-recall-on' }, { POWERCONTEXT_ZCODE_PROMPT_RECALL: value })
    assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /current-request binding[\s\S]*blue deployment/)
    assert.ok(requests.some(request => request.path === '/v1/context/prepare'))
  }
})

test('with prompt recall and capture off the hook sends no request', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'session-both-off', turnId: 'turn-1',
    cwd: pluginRoot, prompt: 'Recall the deployment.' }
  const result = await invoke(payload, {
    POWERCONTEXT_ZCODE_PROMPT_RECALL: 'false', POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: 'false',
  })
  assert.equal(result.code, 0)
  assert.equal(result.stderr, '')
  assert.equal(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, '')
  assert.deepEqual(requests, [])
  const { observation } = await queryObservations(payload, { serverUrl }, dataDir)
  assert.deepEqual(Object.fromEntries(Object.entries(observation.stages).map(([name, stage]) => [name, stage.reason])), {
    scope: 'not_requested', prepare: 'prompt_recall_disabled', capture: 'capture_disabled',
    flush: 'awaiting_stop', context_output: 'prompt_recall_disabled',
  })
})

test('unavailable Server yields a valid empty result and does not block the turn', async () => {
  const result = await invoke({
    hookEventName: 'UserPromptSubmit', sessionId: 'session-3', turnId: 'turn-4',
    cwd: pluginRoot, prompt: 'Continue working.',
  }, { POWERCONTEXT_ZCODE_SERVER_URL: 'http://127.0.0.1:1' })
  assert.equal(result.code, 0)
  assert.equal(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, '')
  assert.match(result.stderr, /"stage":"scope"/)
  assert.doesNotMatch(result.stderr, /Continue working|scope-test/)
})

test('empty recall is silent, while authentication and Scope failures have distinct diagnostics', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'session-4', turnId: 'turn-5',
    cwd: pluginRoot, prompt: 'Recall a fact.' }
  override['/v1/context/prepare'] = {
    status: 200, body: { schema: 'powercontext.prepared-context.v1', status: 'empty',
      content: null, content_bytes: 0 },
  }
  const empty = await invoke(payload)
  assert.match(JSON.parse(empty.stdout).hookSpecificOutput.additionalContext, /current-request binding/)
  assert.doesNotMatch(JSON.parse(empty.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
  assert.equal(empty.stderr, '')
  assert.ok(requests.some(request => request.path === '/v1/sources/content'))

  requests.length = 0
  override = { '/v1/scope-bindings/resolve': { status: 401, body: {} } }
  const unauthorized = await invoke(payload)
  assert.equal(JSON.parse(unauthorized.stdout).hookSpecificOutput.additionalContext, '')
  assert.match(unauthorized.stderr, /"stage":"scope","code":"unauthorized"/)
  assert.deepEqual(requests.map(request => request.path), ['/v1/scope-bindings/resolve'])

  override = { '/v1/scope-bindings/resolve': { status: 200, body: { scope_id: null } } }
  const unresolved = await invoke(payload)
  assert.match(unresolved.stderr, /"stage":"scope","code":"scope_unresolved"/)
})

test('prepare and capture failures remain independent and do not expose their bodies', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'session-5', turnId: 'turn-6',
    cwd: pluginRoot, prompt: 'Inspect the deployment.' }
  override['/v1/context/prepare'] = {
    status: 200, body: { schema: 'wrong', status: 'ready', content: 'private server body', content_bytes: 19 },
  }
  const prepareFailure = await invoke(payload)
  assert.match(JSON.parse(prepareFailure.stdout).hookSpecificOutput.additionalContext, /current-request binding/)
  assert.match(prepareFailure.stderr, /"stage":"prepare","code":"invalid_response"/)
  assert.doesNotMatch(prepareFailure.stderr, /private server body|Inspect the deployment/)
  assert.ok(requests.some(request => request.path === '/v1/sources/content'))

  requests.length = 0
  override = { '/v1/sources/content': { status: 503, body: { detail: 'private server body' } } }
  const captureFailure = await invoke(payload)
  assert.match(JSON.parse(captureFailure.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
  assert.match(captureFailure.stderr, /"stage":"capture","code":"server_unavailable"/)
  assert.doesNotMatch(captureFailure.stderr, /private server body|Inspect the deployment/)
})

test('sensitive prompts are recalled but not automatically captured', async () => {
  for (const prompt of [
    'Check API_KEY=example-not-real-secret.',
    '{"password":"synthetic-password-for-review"}',
    '{"access_token":"synthetic-token-for-review"}',
  ]) {
    requests.length = 0
    const result = await invoke({ hookEventName: 'UserPromptSubmit', sessionId: 'session-6', turnId: 'turn-7',
      cwd: pluginRoot, prompt })
    assert.equal(result.code, 0)
    assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
    assert.deepEqual(requests.map(request => request.path), [
      '/v1/scope-bindings/resolve', '/v1/context/prepare',
    ])
  }
})

test('large multibyte prompts are captured without changing their content', async () => {
  const prompt = `Deployment note: ${'中'.repeat(100_000)}`
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'session-utf8', turnId: 'turn-utf8',
    cwd: pluginRoot, prompt }
  const first = await invoke(payload)
  assert.equal(first.code, 0)
  const captured = requests.find(request => request.path === '/v1/sources/content')?.body
  assert.equal(captured?.content, prompt)
  const firstId = captured.source_id

  requests.length = 0
  const repeated = await invoke(payload)
  assert.equal(repeated.code, 0)
  assert.equal(requests.find(request => request.path === '/v1/sources/content')?.body.source_id, firstId)
})

for (const event of ['UserPromptSubmit', 'SessionStart']) {
  test(`${event} accepts context preparation taking longer than one second`, { timeout: 10_000 }, async () => {
    const content = 'Remember the blue deployment.'
    override['/v1/context/prepare'] = {
      status: 200, delayMs: 1500,
      body: { schema: 'powercontext.prepared-context.v1', status: 'ready',
        content, content_bytes: Buffer.byteLength(content) },
    }
    const result = await invoke({ hookEventName: event, source: 'resume', sessionId: `slow-${event}`,
      cwd: pluginRoot, prompt: 'Recall the deployment.' }, {},
    join(pluginRoot, 'hooks', event === 'SessionStart' ? 'session_start.mjs' : 'user_prompt_submit.mjs'))
    assert.equal(result.code, 0)
    assert.equal(result.stderr, '')
    assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
    assert.equal(requests.filter(request => request.path === '/v1/sources/content').length,
      event === 'UserPromptSubmit' ? 1 : 0)
  })
}

test('slow prepare times out without losing independent Source capture', async () => {
  override['/v1/context/prepare'] = { status: 200, body: {}, delayMs: 3500 }
  const result = await invoke({ hookEventName: 'UserPromptSubmit', sessionId: 'session-7', turnId: 'turn-8',
    cwd: pluginRoot, prompt: 'Keep working after slow recall.' })
  assert.equal(result.code, 0)
  assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /current-request binding/)
  assert.match(result.stderr, /"stage":"prepare","code":"timeout"/)
  assert.ok(requests.some(request => request.path === '/v1/sources/content'))
})

test('sequential requests share the four-second Hook budget', { timeout: 10_000 }, async () => {
  override['/v1/scope-bindings/resolve'] = { status: 200, body: { scope_id: 'scope-test' }, delayMs: 2000 }
  override['/v1/context/prepare'] = { status: 200, body: {}, delayMs: 2500 }
  const started = performance.now()
  const result = await invoke({ hookEventName: 'UserPromptSubmit', sessionId: 'shared-budget',
    cwd: pluginRoot, prompt: 'Keep working after the Hook budget expires.' })
  assert.ok(performance.now() - started < 5000, 'Hook must finish within the host timeout')
  assert.equal(result.code, 0)
  assert.match(result.stderr, /"stage":"prepare","code":"timeout"/)
  assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /current-request binding/)
  assert.ok(!requests.some(request => request.path === '/v1/sources/content'), 'Expired budget must not send a write')
})

test('installed Server URL keeps Hook aligned with MCP despite a stale environment override', async () => {
  const plugin = await mkdtemp(join(tmpdir(), 'powercontext-zcode-hook-'))
  try {
    await mkdir(join(plugin, 'hooks'))
    const installedHook = join(plugin, 'hooks', 'user_prompt_submit.mjs')
    await cp(join(pluginRoot, 'hooks'), join(plugin, 'hooks'), { recursive: true })
    await cp(join(pluginRoot, 'shared'), join(plugin, 'shared'), { recursive: true })
    await writeFile(join(plugin, 'powercontext.json'), JSON.stringify({ server_url: serverUrl, capture_prompts: false }))
    const result = await invoke({ hookEventName: 'UserPromptSubmit', sessionId: 'session-8', turnId: 'turn-9',
      cwd: pluginRoot, prompt: 'Recall the deployment.' },
    { POWERCONTEXT_ZCODE_SERVER_URL: 'http://127.0.0.1:1' }, installedHook)
    assert.equal(result.stderr, '')
    assert.match(JSON.parse(result.stdout).hookSpecificOutput.additionalContext, /blue deployment/)
    assert.deepEqual(requests.map(request => request.path), [
      '/v1/scope-bindings/resolve', '/v1/context/prepare',
    ])
  } finally {
    await rm(plugin, { recursive: true, force: true })
  }
})

test('remote workspace requires an explicit Scope and never derives a path binding', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'remote-session', turnId: 'turn-1',
    cwd: '/workspace/project', prompt: 'Recall remote context.' }
  const missing = await invoke(payload, { POWERCONTEXT_ZCODE_REMOTE_WORKSPACE: 'true' })
  assert.match(missing.stderr, /"stage":"scope","code":"scope_unresolved"/)
  assert.deepEqual(requests, [])

  const explicit = await invoke(payload, {
    POWERCONTEXT_ZCODE_REMOTE_WORKSPACE: 'true', POWERCONTEXT_ZCODE_SCOPE_ID: 'scope-test',
  })
  assert.equal(explicit.stderr, '')
  assert.deepEqual(requests[0].body.binding_keys, [])
  assert.equal(requests[0].body.explicit_scope_id, 'scope-test')
})
