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
import { createHash, randomUUID } from 'node:crypto'
import { execFile, spawn } from 'node:child_process'
import { cp, mkdir, mkdtemp, readdir, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import http from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const plugin = fileURLToPath(new URL('..', import.meta.url))
const manifest = JSON.parse(await readFile(new URL('../kimi.plugin.json', import.meta.url), 'utf8'))
// The parent stopwatch includes Node startup as well as the Hook's internal budget.
const hookTimeoutMs = manifest.hooks.find(hook => hook.event === 'UserPromptSubmit').timeout * 1000
const prompt = 'The deployment color is teal-731.'
const { cases: privacyCases } = JSON.parse(await readFile(
  new URL('../../../../../tests/fixtures/automatic_prompt_privacy.json', import.meta.url), 'utf8',
))
const { cases: queryBoundCases } = JSON.parse(await readFile(
  new URL('../../../../../tests/fixtures/recall_query_bound.json', import.meta.url), 'utf8',
))
const expand = segments => segments.map(({ text, repeat = 1 }) => text.repeat(repeat)).join('')

test('automatic prompt privacy preserves preparation and original accepted events', async t => {
  const scenarios = [
    ...privacyCases.map(sample => ({ sample, capture: true })),
    ...privacyCases.filter(sample => sample.id.endsWith('-header')).map(sample => ({ sample, capture: false })),
  ]
  for (const { sample, capture } of scenarios) {
    await t.test(`${sample.id}-capture-${capture}`, async t => {
      const state = await fixture(t, {}, { use_token: Boolean(sample.authorization), capture_prompts: capture })
      const result = await state.invoke({
        hook_event_name: 'UserPromptSubmit', cwd: state.workspace,
        session_id: `privacy-${sample.id}`, prompt: sample.prompt,
      }, sample.authorization ? { POWERCONTEXT_KIMI_TOKEN: sample.authorization.slice(7) } : {})
      const prepares = state.requests.filter(item => item.path === '/v1/context/prepare')
      assert.equal(prepares.length, 1, result.stderr)
      assert.equal(state.captures.length, sample.sensitive || !capture ? 0 : 1)
      if (sample.sensitive) {
        assert.doesNotMatch(JSON.stringify(state.requests.map(item => item.body)), /synthetic[-_]?value[-_]?2084/i)
        assert.doesNotMatch(JSON.stringify(result), /synthetic[-_]?value[-_]?2084/i)
      } else {
        assert.equal(state.captures[0].content, sample.prompt)
        assert.equal(prepares[0].body.query, sample.prompt)
      }
    })
  }
})
test('the recall query keeps the end of a long prompt', async t => {
  for (const sample of queryBoundCases) {
    await t.test(sample.id, async t => {
      const state = await fixture(t)
      const result = await state.invoke({
        hook_event_name: 'UserPromptSubmit', cwd: state.workspace,
        session_id: `query-${sample.id}`, prompt: expand(sample.prompt),
      })
      const prepares = state.requests.filter(item => item.path === '/v1/context/prepare')
      assert.equal(prepares.length, 1, result.stderr)
      assert.equal(prepares[0].body.query, expand(sample.query))
    })
  }
})
async function fixture(t, overrides = {}, settings = {}, listenHost = '127.0.0.1') {
  const root = await mkdtemp(join(tmpdir(), 'pc-kimi-'))
  const installed = join(root, 'plugin')
  const home = join(root, 'home')
  const workspace = join(root, 'workspace')
  await mkdir(workspace, { recursive: true })
  await cp(plugin, installed, { recursive: true, filter: path => !path.includes('tests') })
  const captures = []
  const requests = []
  const server = http.createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const body = raw ? JSON.parse(raw) : undefined
    requests.push({ path: req.url, body, authorization: req.headers.authorization })
    if (overrides[req.url]) return overrides[req.url](req, res, body)
    const answer = req.url === '/v1/scope-bindings/resolve' ? { scope_id: 'scope-test' } :
      req.url === '/v1/context/prepare' ? { schema: 'powercontext.prepared-context.v1', status: 'ready',
        content: 'Historical context: use uv.', content_bytes: Buffer.byteLength('Historical context: use uv.') } :
      req.url === '/health/ready' ? { status: 'ready', checks: {} } : undefined
    if (answer) { res.writeHead(200); res.end(JSON.stringify(answer)); return }
    if (req.url === '/v1/sources/content') {
      captures.push(body)
      res.writeHead(202)
      res.end(JSON.stringify({ status: 'accepted', source: { name: 'content', source_id: body.source_id }, position: captures.length }))
      return
    }
    res.writeHead(404); res.end('{}')
  })
  await new Promise(resolve => server.listen(0, listenHost, resolve))
  await writeFile(join(installed, 'powercontext.json'), JSON.stringify({
    server_url: 'http://' + listenHost + ':' + server.address().port, scope_id: 'scope-test', capture_prompts: true, use_token: false, ...settings,
  }))
  t.after(async () => { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); await rm(root, { recursive: true, force: true }) })
  async function invoke(input = { hook_event_name: 'UserPromptSubmit', session_id: 'session-test', cwd: workspace, prompt },
    environment = {}, hook = 'user_prompt_submit') {
    const env = { ...process.env, KIMI_CODE_HOME: home, ...environment }
    if (!Object.hasOwn(environment, 'POWERCONTEXT_KIMI_TOKEN')) delete env.POWERCONTEXT_KIMI_TOKEN
    if (!Object.hasOwn(environment, 'POWERCONTEXT_KIMI_BOUNDARY_FLUSH')) delete env.POWERCONTEXT_KIMI_BOUNDARY_FLUSH
    if (!Object.hasOwn(environment, 'POWERCONTEXT_KIMI_PROMPT_RECALL')) delete env.POWERCONTEXT_KIMI_PROMPT_RECALL
    const child = spawn(process.execPath, [join(installed, 'hooks', hook + '.mjs')], { cwd: installed,
      env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] })
    let stdout = '', stderr = ''
    child.stdout.on('data', chunk => stdout += chunk)
    child.stderr.on('data', chunk => stderr += chunk)
    child.stdin.end(JSON.stringify(input))
    const code = await new Promise(resolve => child.on('exit', resolve))
    assert.equal(code, 0, stderr)
    // No stdout is no hook result; Kimi would add even `{}` to the conversation.
    return { output: stdout ? JSON.parse(stdout) : {}, stdout, stderr }
  }
  // Diagnostics, like the Hook, see only the prompt recall setting a test passes.
  function scriptEnvironment(environment = {}) {
    const env = { ...process.env, KIMI_CODE_HOME: home, ...environment }
    if (!Object.hasOwn(environment, 'POWERCONTEXT_KIMI_BOUNDARY_FLUSH')) delete env.POWERCONTEXT_KIMI_BOUNDARY_FLUSH
    if (!Object.hasOwn(environment, 'POWERCONTEXT_KIMI_PROMPT_RECALL')) delete env.POWERCONTEXT_KIMI_PROMPT_RECALL
    return env
  }
  async function status(session = 'session-test', cwd = workspace, environment = {}) {
    const args = [join(installed, 'scripts/status.mjs'), '--cwd', cwd]
    if (session !== undefined) args.push('--session-id', session)
    const result = await promisify(execFile)(process.execPath, args,
      { env: scriptEnvironment(environment), windowsHide: true }).catch(error => error)
    return { exit_code: result.code ?? 0, ...JSON.parse(result.stdout) }
  }
  async function scope(action, scopeId, cwd = workspace) {
    const args = [join(installed, 'scripts/scope.mjs'), action]
    if (cwd !== null) args.push('--cwd', cwd)
    if (scopeId !== undefined) args.push('--scope-id', scopeId)
    const result = await promisify(execFile)(process.execPath, args,
      { env: scriptEnvironment(), windowsHide: true }).catch(error => error)
    return { exit_code: result.code ?? 0, ...JSON.parse(result.stdout) }
  }
  async function doctor(cwd = workspace, mcp = false, environment = {}, runtime = false) {
    const result = await promisify(execFile)(process.execPath, [join(installed, 'scripts/doctor.mjs'), '--cwd', cwd,
      ...(mcp ? ['--mcp'] : []), ...(runtime ? ['--runtime'] : [])], { env: scriptEnvironment(environment), windowsHide: true })
    return JSON.parse(result.stdout)
  }
  return { captures, requests, invoke, installed, home, workspace, status, scope, doctor }
}

test('context and capture use the explicit Scope and shared runtime token', async t => {
  const f = await fixture(t, {}, { use_token: true })
  const { output, stderr } = await f.invoke(undefined, { POWERCONTEXT_KIMI_TOKEN: 'synthetic-token' })
  assert.match(output.message, /scope-test/)
  // The Server's prepared content carries its own trust policy, so nothing goes between the binding and the content.
  assert.ok(output.message.endsWith('}\n\nHistorical context: use uv.'), output.message)
  assert.equal(stderr, '')
  assert.equal(f.captures[0].content, prompt)
  assert.equal(f.captures[0].scope_id, 'scope-test')
  assert.equal(f.captures[0].metadata.session_id, 'session-test')
  assert.ok(f.requests.every(r => r.authorization === 'Bearer synthetic-token'))
  assert.equal(f.requests[0].body.explicit_scope_id, 'scope-test')
  assert.deepEqual(f.requests[0].body.binding_keys, [])
  await f.invoke(undefined, { POWERCONTEXT_KIMI_TOKEN: 'synthetic-token' })
  assert.notEqual(f.captures[0].source_id, f.captures[1].source_id)
})

test('explicit Scope supplies context and captures without an absolute workspace', async t => {
  const f = await fixture(t)
  for (const cwd of ['relative/workspace', null, undefined]) {
    const result = await f.invoke({ hook_event_name: 'UserPromptSubmit', cwd, prompt })
    assert.match(result.output.message, /Historical context/)
    assert.equal(f.captures.at(-1).scope_id, 'scope-test')
  }
  assert.equal(f.captures.length, 3)
})

test('Scope script resolves explicit Scope without a workspace but binding operations still require one', async t => {
  const explicit = await fixture(t)
  for (const cwd of [null, 'relative/workspace']) {
    const result = await explicit.scope('resolve', undefined, cwd)
    assert.equal(result.status, 'resolved')
    assert.equal(result.scope_id, 'scope-test')
  }
  assert.equal((await explicit.scope('bind', 'scope-target', null)).code, 'workspace_required')
  assert.equal((await explicit.scope('unbind', undefined, 'relative/workspace')).code, 'workspace_required')
  assert.ok(explicit.requests.every(item => item.path === '/v1/scope-bindings/resolve'))
  const workspace = await fixture(t, {}, { scope_id: null })
  for (const cwd of [null, 'relative/workspace']) {
    assert.equal((await workspace.scope('resolve', undefined, cwd)).code, 'workspace_required')
  }
  assert.deepEqual(workspace.requests, [])
})

test('disabled capture still supplies context', async t => {
  const f = await fixture(t, {}, { capture_prompts: false })
  assert.match((await f.invoke()).output.message, /Historical context/)
  assert.deepEqual(f.captures, [])
})

test('prompt recall off prepares and injects nothing while capture keeps its setting', async t => {
  const f = await fixture(t)
  const { stdout, stderr } = await f.invoke(undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' })
  // Not even the binding note: the gateway that carries the model traffic injects context instead.
  assert.equal(stdout, '')
  assert.equal(stderr, '')
  assert.deepEqual(f.requests.map(item => item.path), ['/v1/scope-bindings/resolve', '/v1/sources/content'])
  assert.equal(f.captures[0].content, prompt)
  const observed = await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' })
  assert.deepEqual(observed.stages.prepare, { state: 'skipped', reason: 'disabled' })
  assert.equal(observed.stages.capture.state, 'accepted')
  assert.deepEqual(observed.stages.injection, { state: 'skipped', reason: 'disabled' })
  for (const value of ['0', 'no', ' OFF ']) {
    assert.equal((await f.invoke(undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: value })).stdout, '')
  }
  assert.ok(f.requests.every(item => item.path !== '/v1/context/prepare'))
  for (const value of ['true', '1', '']) {
    assert.match((await f.invoke(undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: value })).output.message, /Historical context/)
  }
})

test('prompt recall and capture both off send no request for a prompt', async t => {
  const f = await fixture(t, {}, { capture_prompts: false, scope_id: null })
  const { stdout, stderr } = await f.invoke(undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' })
  assert.equal(stdout, '')
  assert.equal(stderr, '')
  assert.deepEqual(f.requests, [])
  const observed = await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' })
  for (const name of ['scope', 'prepare', 'capture', 'injection']) {
    assert.deepEqual(observed.stages[name], { state: 'skipped', reason: 'disabled' }, name)
  }
})

test('runtime status reports a prompt recall setting that differs from the Hook', async t => {
  const f = await fixture(t)
  const off = { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' }
  await f.invoke()
  assert.equal((await f.status()).status, 'observed')
  assert.equal((await f.status(undefined, undefined, off)).status, 'configuration_mismatch')
  assert.equal((await f.doctor(undefined, false, off, true)).runtime.status, 'configuration_mismatch')
  await f.invoke(undefined, off)
  assert.equal((await f.status()).status, 'configuration_mismatch')
  assert.equal((await f.doctor(undefined, false, {}, true)).runtime.status, 'configuration_mismatch')
  // Every false spelling is the same setting.
  assert.equal((await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: ' OFF ' })).status, 'observed')
  assert.equal((await f.doctor(undefined, false, off, true)).runtime.status, 'observed')
})

test('runtime status still matches a record written before prompt recall was part of the configuration', async t => {
  const f = await fixture(t)
  await f.invoke()
  const directory = join(f.home, 'powercontext/runtime')
  const [name] = await readdir(directory)
  const stored = JSON.parse(await readFile(join(directory, name), 'utf8'))
  const settings = JSON.parse(await readFile(join(f.installed, 'powercontext.json'), 'utf8'))
  // The fingerprint those Hooks wrote, which only ever ran with recall on.
  const legacy = createHash('sha256').update(JSON.stringify([
    new URL(settings.server_url).origin, settings.scope_id, settings.capture_prompts, settings.use_token,
  ])).digest('hex')
  await writeFile(join(directory, name), JSON.stringify({ ...stored, identity: { ...stored.identity, configuration: legacy } }))
  assert.equal((await f.status()).status, 'observed')
  assert.equal((await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'true' })).status, 'observed')
  assert.equal((await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'false' })).status,
    'configuration_mismatch')
})

test('an invalid prompt recall value sends nothing and reports the setting', async t => {
  const f = await fixture(t)
  const { stdout, stderr } = await f.invoke(undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'sometimes' })
  assert.equal(stdout, '')
  assert.deepEqual(f.requests, [])
  assert.equal(JSON.parse(stderr).outcome, 'invalid_settings')
  const status = await f.status(undefined, undefined, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'sometimes' })
  assert.deepEqual([status.status, status.code], ['failed', 'invalid_settings'])
  const report = await f.doctor(undefined, false, { POWERCONTEXT_KIMI_PROMPT_RECALL: 'sometimes' })
  assert.deepEqual(report.checks.settings, { status: 'failed', detail: 'invalid_settings' })
})

test('doctor discovers paginated MCP tools without domain operations and reports missing tools', async t => {
  let missing = false
  const f = await fixture(t, { '/mcp/': (req, res, body) => {
    if (req.method === 'DELETE') { res.writeHead(204); res.end(); return }
    if (body.method === 'notifications/initialized') { res.writeHead(202); res.end(); return }
    let result
    if (body.method === 'initialize') {
      result = { protocolVersion: '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'fixture', version: '1' } }
      res.setHeader('mcp-session-id', 'fixture-session')
    } else {
      assert.equal(body.method, 'tools/list')
      assert.equal(req.headers['mcp-session-id'], 'fixture-session')
      result = body.params.cursor ? { tools: missing ? [] : [{ name: 'remember_memory' }, { name: 'get_artifact_revision' }] } :
        { tools: [{ name: 'search_memory' }], nextCursor: 'rest' }
    }
    res.writeHead(200, { 'content-type': 'text/event-stream' })
    res.end('event: message\ndata: ' + JSON.stringify({ jsonrpc: '2.0', id: body.id, result }) + '\n\n')
  } })
  const discovered = (await f.doctor(f.workspace, true)).checks.mcp_discovery
  assert.equal(discovered.status, 'ok')
  assert.equal(discovered.checks.expected_tools, '3')
  assert.match(discovered.detail, /operations are not verified/)
  missing = true
  const failed = (await f.doctor(f.workspace, true)).checks.mcp_discovery
  assert.equal(failed.status, 'failed')
  assert.equal(failed.checks.missing_tools, 'remember_memory, get_artifact_revision')
  assert.ok(f.requests.every(item => !item.body?.method || ['initialize', 'notifications/initialized', 'tools/list'].includes(item.body.method)))
  assert.deepEqual(f.captures, [])
})

test('sensitive text and the configured token are never captured', async t => {
  const f = await fixture(t, {}, { use_token: true })
  await f.invoke({ hook_event_name: 'UserPromptSubmit', prompt: 'api_key=private-value' }, { POWERCONTEXT_KIMI_TOKEN: 'synthetic-token' })
  await f.invoke({ hook_event_name: 'UserPromptSubmit', prompt: 'my opaque synthetic-token value' },
    { POWERCONTEXT_KIMI_TOKEN: 'synthetic-token' })
  assert.deepEqual(f.captures, [])
})

test('multimodal input captures text only and pure media is ignored', async t => {
  const f = await fixture(t)
  await f.invoke({ hook_event_name: 'UserPromptSubmit', prompt: [{ type: 'image', data: 'private-image' }, { type: 'text', text: prompt }] })
  assert.equal(f.captures[0].content, prompt)
  assert.deepEqual((await f.invoke({ hook_event_name: 'UserPromptSubmit', prompt: [{ type: 'image', data: 'private-image' }] })).output, {})
  assert.equal(f.captures.length, 1)
})

test('scope rejection never redirects writes and reports no secrets', async t => {
  const f = await fixture(t, { '/v1/scope-bindings/resolve': (_req, res) => { res.writeHead(401); res.end('private response') } })
  const { output, stderr } = await f.invoke()
  assert.deepEqual(output, {})
  assert.deepEqual(f.captures, [])
  assert.match(stderr, /authentication_failed/)
  assert.doesNotMatch(stderr, /private response|teal-731|127\.0\.0\.1/)
})

test('invalid prepared context is withheld while capture remains usable', async t => {
  const f = await fixture(t, { '/v1/context/prepare': (_req, res) => {
    res.writeHead(200); res.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'ready',
      content: 'bad history', content_bytes: 1 }))
  } })
  const { output, stderr } = await f.invoke()
  assert.doesNotMatch(output.message, /bad history/)
  assert.match(stderr, /invalid_response/)
  assert.equal(f.captures.length, 1)
})

test('an accepted write with a lost reply stays unknown without automatic retry', async t => {
  const writes = []
  const f = await fixture(t, { '/v1/sources/content': (req, _res, body) => { writes.push(body); req.socket.destroy() } })
  const { output, stderr } = await f.invoke()
  assert.match(output.message, /Historical context/)
  assert.equal(writes.length, 1)
  assert.equal(JSON.parse(stderr.trim()).result, 'unknown')
})

test('timeouts fail open within the automatic budget', async t => {
  const f = await fixture(t, { '/v1/scope-bindings/resolve': () => {} })
  const started = Date.now()
  const { stdout, stderr } = await f.invoke()
  assert.equal(stdout, '')
  assert.match(stderr, /server_unavailable/)
  assert.ok(Date.now() - started < hookTimeoutMs)
})

test('context preparation taking longer than one second is still injected', { timeout: 10000 }, async t => {
  const content = 'Historical context: deploy blue.'
  const f = await fixture(t, { '/v1/context/prepare': (_req, res) => setTimeout(() => {
    res.writeHead(200)
    res.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'ready',
      content, content_bytes: Buffer.byteLength(content) }))
  }, 1500) })
  const { output, stderr } = await f.invoke()
  assert.equal(stderr, '')
  assert.ok(output.message.endsWith(content), output.message)
  assert.equal(f.captures.length, 1)
})

test('a prepare request stops at its own limit and leaves budget for capture', { timeout: 10000 }, async t => {
  const f = await fixture(t, { '/v1/context/prepare': () => {} })
  const started = Date.now()
  const { output, stderr } = await f.invoke()
  const elapsed = Date.now() - started
  assert.doesNotMatch(output.message ?? '', /Historical context/)
  assert.match(stderr, /server_unavailable/)
  assert.equal(f.captures.length, 1)
  assert.ok(elapsed >= 2900 && elapsed < hookTimeoutMs, `elapsed ${elapsed} ms`)
})

test('a capture that never answers cannot withdraw context that was already prepared', { timeout: 10000 }, async t => {
  const content = 'Historical context: deploy blue.'
  const f = await fixture(t, {
    '/v1/scope-bindings/resolve': (_req, res) => setTimeout(() => {
      res.writeHead(200); res.end(JSON.stringify({ scope_id: 'scope-test' }))
    }, 500),
    '/v1/context/prepare': (_req, res) => setTimeout(() => {
      res.writeHead(200)
      res.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'ready',
        content, content_bytes: Buffer.byteLength(content) }))
    }, 800),
    '/v1/sources/content': () => {},
  })
  const started = Date.now()
  const { output, stderr } = await f.invoke()
  const elapsed = Date.now() - started
  assert.ok(output.message?.endsWith(content), JSON.stringify(output))
  assert.match(stderr, /capture_source/)
  assert.ok(elapsed < hookTimeoutMs, `elapsed ${elapsed} ms`)
  const status = await f.status()
  assert.equal(status.stages.prepare.state, 'ready')
  assert.equal(status.stages.capture.state, 'unknown')
  assert.equal(status.stages.injection.state, 'emitted')
})

test('loopback aliases support automatic context and Source capture', async t => {
  const f = await fixture(t, {}, {}, '127.0.0.2')
  const { output, stderr } = await f.invoke()
  assert.match(output.message, /Historical context: use uv/)
  assert.equal(stderr, '')
  assert.equal(f.captures[0].content, prompt)
  assert.equal(f.captures[0].scope_id, 'scope-test')
})

test('non-loopback plaintext settings are rejected before sending requests', async t => {
  const f = await fixture(t, {}, { server_url: 'http://127.0.0.1.example.test:8000' })
  const { output, stderr } = await f.invoke()
  assert.deepEqual(output, {})
  assert.match(stderr, /invalid_settings/)
  assert.deepEqual(f.requests, [])
})

test('runtime history records stages, stays private and queries without credentials or network', async t => {
  const f = await fixture(t, {}, { use_token: true })
  assert.equal((await f.status()).status, 'not_observed')
  await f.invoke(undefined, { POWERCONTEXT_KIMI_TOKEN: 'synthetic-token' })
  const count = f.requests.length
  const result = await f.status()
  assert.equal(result.status, 'observed')
  assert.equal(result.selection, 'session')
  assert.equal(result.freshness, 'recent')
  assert.equal(result.stages.scope.state, 'resolved')
  assert.equal(result.stages.prepare.state, 'ready')
  assert.equal(result.stages.capture.state, 'accepted')
  assert.equal(result.stages.injection.state, 'emitted')
  assert.equal(f.requests.length, count)
  assert.equal((await f.status('another-session')).status, 'not_observed')
  assert.equal((await f.status('session-test', '/another-workspace')).status, 'not_observed')
  const directory = join(f.home, 'powercontext/runtime')
  const files = await readdir(directory)
  const stored = await readFile(join(directory, files[0]), 'utf8')
  assert.doesNotMatch(stored, /teal-731|synthetic-token|session-test|\/workspace|Historical context|127\.0\.0\.1/)
  await writeFile(join(f.installed, 'powercontext.json'), JSON.stringify({
    server_url: 'http://127.0.0.1:1', scope_id: 'scope-test', capture_prompts: true, use_token: true,
  }))
  assert.equal((await f.status()).status, 'configuration_mismatch')
})

test('independent stages preserve preparation failure, capture unknown and disabled capture', async t => {
  const f = await fixture(t, {
    '/v1/context/prepare': (_req, res) => { res.writeHead(503); res.end('{}') },
    '/v1/sources/content': (req, _res) => req.socket.destroy(),
  })
  await f.invoke()
  const first = await f.status()
  assert.equal(first.stages.prepare.state, 'failed')
  assert.equal(first.stages.prepare.code, 'server_unavailable')
  assert.equal(first.stages.capture.state, 'unknown')
  assert.equal(first.stages.injection.state, 'skipped')
  const disabled = await fixture(t, {}, { capture_prompts: false })
  await disabled.invoke()
  assert.equal((await disabled.status()).stages.capture.reason, 'disabled')
})

test('runtime storage failure leaves context and capture usable', async t => {
  const f = await fixture(t)
  await mkdir(f.home)
  await writeFile(join(f.home, 'powercontext'), 'Not a directory')
  const result = await f.invoke()
  assert.match(result.output.message, /Historical context/)
  assert.equal(f.captures.length, 1)
  assert.match(result.stderr, /runtime_unavailable/)
  assert.equal((await f.status()).code, 'runtime_unavailable')
})

test('stale and incomplete history remain historical; corrupt records fail without leaking fields', async t => {
  const f = await fixture(t)
  await f.invoke()
  const directory = join(f.home, 'powercontext/runtime')
  const [name] = await readdir(directory)
  const path = join(directory, name)
  const value = JSON.parse(await readFile(path, 'utf8'))
  value.started_at -= 300001
  await writeFile(path, JSON.stringify(value))
  assert.equal((await f.status()).freshness, 'stale')
  value.completed_at = null
  value.private = 'private-answer'
  value.stages.prepare.private = 'private-answer'
  await writeFile(path, JSON.stringify(value))
  const incomplete = await f.status()
  assert.equal(incomplete.freshness, 'incomplete')
  assert.doesNotMatch(JSON.stringify(incomplete), /private-answer/)
  value.stages.prepare.state = 'private-body'
  await writeFile(path, JSON.stringify(value))
  const invalid = await f.status()
  assert.equal(invalid.status, 'failed')
  assert.equal(invalid.code, 'invalid_state')
  assert.doesNotMatch(JSON.stringify(invalid), /private-body/)
})

test('a later attempt stays latest when an earlier capture completes afterward', async t => {
  let release
  let signalArrival
  const arrived = new Promise(resolve => { signalArrival = resolve })
  let count = 0
  const f = await fixture(t, { '/v1/sources/content': (_req, res, body) => {
    const position = ++count
    const complete = () => { res.writeHead(202); res.end(JSON.stringify({
      status: 'accepted', source: { name: 'content', source_id: body.source_id }, position,
    })) }
    if (position === 1) { release = complete; signalArrival() } else complete()
  } })
  const first = f.invoke()
  await arrived
  try { await f.invoke() } finally { release() }
  await first
  assert.equal((await f.status()).stages.capture.source_position, 2)
})

test('overflowed history stays readable and concurrent Hooks recover without deleting unfinished or unowned files', async t => {
  const f = await fixture(t)
  await f.invoke()
  const directory = join(f.home, 'powercontext/runtime')
  const [name] = await readdir(directory)
  const value = JSON.parse(await readFile(join(directory, name), 'utf8'))
  let incomplete, oldest
  // Persist the 65-record state left by concurrent admissions below the retention threshold.
  for (let index = 0; index < 64; index++) {
    const copy = { ...value, attempt_id: randomUUID(), started_at: value.started_at - index - 1,
      completed_at: index === 63 ? null : value.completed_at }
    const path = join(directory, `attempt-${copy.attempt_id}.json`)
    await writeFile(path, JSON.stringify(copy))
    if (index === 63) incomplete = path
    if (index === 62) oldest = path
  }
  const unfinished = await readFile(incomplete, 'utf8')
  await writeFile(join(directory, 'unrelated.txt'), 'Keep me.')
  const before = (await readdir(directory)).sort()
  assert.equal((await f.status()).status, 'observed')
  assert.deepEqual((await readdir(directory)).sort(), before)
  const results = await Promise.all([f.invoke(), f.invoke()])
  for (const result of results) {
    assert.equal(result.stderr, '')
    assert.match(result.output.message, /Historical context/)
  }
  assert.equal((await f.status()).status, 'observed')
  assert.equal(await readFile(incomplete, 'utf8'), unfinished)
  assert.equal(await readFile(join(directory, 'unrelated.txt'), 'utf8'), 'Keep me.')
  assert.equal(await readFile(join(directory, name), 'utf8'), JSON.stringify(value))
  await assert.rejects(readFile(oldest), { code: 'ENOENT' })
})

test('retention preserves unowned files and incomplete attempts; capacity failures stay bounded', async t => {
  const f = await fixture(t)
  await f.invoke()
  const directory = join(f.home, 'powercontext/runtime')
  const [name] = await readdir(directory)
  const value = JSON.parse(await readFile(join(directory, name), 'utf8'))
  await writeFile(join(directory, 'unrelated.txt'), 'Keep me.')
  for (let index = 0; index < 63; index++) {
    const copy = { ...value, attempt_id: randomUUID(), started_at: value.started_at - index - 1,
      completed_at: index === 62 ? null : value.completed_at }
    await writeFile(join(directory, `attempt-${copy.attempt_id}.json`), JSON.stringify(copy))
  }
  await f.invoke()
  assert.equal((await f.status()).status, 'observed')
  assert.equal(await readFile(join(directory, 'unrelated.txt'), 'utf8'), 'Keep me.')
  const retained = await Promise.all((await readdir(directory)).filter(name => name.endsWith('.json'))
    .map(async name => JSON.parse(await readFile(join(directory, name), 'utf8'))))
  assert.ok(retained.some(item => item.completed_at === null))
  for (let index = 0; index < 128; index++) await writeFile(join(directory, `attempt-${randomUUID()}.json`), '{}')
  const failure = await f.status()
  assert.equal(failure.code, 'runtime_capacity_exceeded')
  const result = await f.invoke()
  assert.match(result.output.message, /Historical context/)
  assert.match(result.stderr, /runtime_unavailable/)
})

test('workspace bindings route Hooks and doctor while explicit Scope still overrides a saved binding', async t => {
  const bindings = new Map()
  function reply(res, value) { res.writeHead(200); res.end(JSON.stringify(value)) }
  const f = await fixture(t, {
    '/v1/scope-bindings': (_req, res, body) => {
      bindings.set(body.key.external_id, body.scope_id); reply(res, body)
    },
    '/v1/scope-bindings/clear': (_req, res, body) => {
      reply(res, { cleared: bindings.delete(body.key.external_id) })
    },
    '/v1/scope-bindings/resolve': (_req, res, body) => {
      reply(res, { scope_id: body.explicit_scope_id ?? bindings.get(body.binding_keys[0]?.external_id) ?? 'scope-default' })
    },
  }, { scope_id: null })
  assert.equal((await f.scope('resolve')).scope_id, 'scope-default')
  const other = join(f.workspace, '..', 'other-workspace')
  for (const [cwd, scopeId] of [[f.workspace, 'scope-first'], [other, 'scope-second']]) {
    await mkdir(cwd, { recursive: true })
    const bound = await f.scope('bind', scopeId, cwd)
    assert.equal(bound.binding.status, 'saved')
    assert.equal(bound.bound_scope_is_current, true)
    const result = await f.invoke({ cwd, session_id: 'session-test', hook_event_name: 'UserPromptSubmit', prompt })
    assert.equal(result.stderr, '')
    assert.match(result.output.message, new RegExp(scopeId))
    assert.equal(f.captures.at(-1).scope_id, scopeId)
    assert.equal((await f.status('session-test', cwd)).scope_id, scopeId)
    assert.equal((await f.doctor(cwd)).checks.scope.checks.scope_id, scopeId)
  }
  const aliasParent = join(f.workspace, '..', 'alias-parent')
  await mkdir(aliasParent)
  const alias = join(aliasParent, 'workspace-alias')
  await symlink(f.workspace, alias, process.platform === 'win32' ? 'junction' : 'dir')
  const variants = [alias, ...(process.platform === 'win32' ? [f.workspace.toLowerCase(), f.workspace.toUpperCase()] : [])]
  for (const cwd of variants) {
    assert.equal((await f.scope('resolve', undefined, cwd)).scope_id, 'scope-first')
    const result = await f.invoke({ cwd, session_id: 'session-test', hook_event_name: 'UserPromptSubmit', prompt })
    assert.match(result.output.message, /scope-first/)
    assert.equal(f.captures.at(-1).scope_id, 'scope-first')
    assert.equal((await f.doctor(cwd)).checks.scope.checks.scope_id, 'scope-first')
  }
  const lexical = join(aliasParent, 'workspace')
  await mkdir(lexical)
  await f.scope('bind', 'scope-parent', lexical)
  const compound = alias + '/../workspace'
  const expected = process.platform === 'win32' ? 'scope-parent' : 'scope-first'
  const untouched = process.platform === 'win32' ? f.workspace : lexical
  const untouchedScope = process.platform === 'win32' ? 'scope-first' : 'scope-parent'
  assert.equal((await f.scope('resolve', undefined, compound)).scope_id, expected)
  assert.equal((await f.doctor(compound)).checks.scope.checks.scope_id, expected)
  const hook = await f.invoke({ cwd: compound, hook_event_name: 'UserPromptSubmit', prompt })
  assert.match(hook.output.message, new RegExp(expected))
  assert.equal(f.captures.at(-1).scope_id, expected)
  assert.equal((await f.scope('bind', 'scope-compound', compound)).scope_id, 'scope-compound')
  assert.equal((await f.scope('resolve', undefined, untouched)).scope_id, untouchedScope)
  assert.equal((await f.scope('unbind', undefined, compound)).binding.status, 'cleared')
  assert.equal((await f.scope('resolve', undefined, compound)).scope_id, 'scope-default')
  assert.equal((await f.scope('resolve', undefined, untouched)).scope_id, untouchedScope)
  assert.equal((await f.scope('bind', 'scope-alias', alias)).binding.status, 'saved')
  assert.equal((await f.scope('resolve')).scope_id, 'scope-alias')
  assert.equal((await f.scope('unbind', undefined, alias)).binding.status, 'cleared')
  assert.equal((await f.scope('resolve')).scope_id, 'scope-default')
  assert.ok(f.requests.filter(item => item.body?.key).every(item => !JSON.stringify(item.body.key).includes(f.workspace)))
  const settingsPath = join(f.installed, 'powercontext.json')
  const settings = JSON.parse(await readFile(settingsPath, 'utf8'))
  await writeFile(settingsPath, JSON.stringify({ ...settings, scope_id: 'scope-explicit' }))
  const overridden = await f.scope('bind', 'scope-third')
  assert.equal(overridden.binding.scope_id, 'scope-third')
  assert.equal(overridden.scope_id, 'scope-explicit')
  assert.equal(overridden.bound_scope_is_current, false)
  await writeFile(settingsPath, JSON.stringify(settings))
  assert.equal((await f.scope('resolve')).scope_id, 'scope-third')
  assert.equal((await f.scope('unbind')).binding.status, 'cleared')
  assert.equal((await f.scope('unbind')).binding.status, 'absent')
  assert.equal((await f.scope('resolve')).scope_id, 'scope-default')
  assert.equal((await f.scope('resolve', undefined, other)).scope_id, 'scope-second')
})

// A checkout and a linked worktree of it, each with the same subdirectory.
async function gitLayout(parent) {
  await mkdir(parent, { recursive: true })
  const root = await realpath(parent)
  const git = (...args) => promisify(execFile)('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.com', ...args])
  const checkout = join(root, 'checkout'), worktree = join(root, 'worktree')
  await git('init', '-q', checkout)
  await git('-C', checkout, 'commit', '-q', '--allow-empty', '-m', 'init')
  await git('-C', checkout, 'worktree', 'add', '-q', worktree)
  await mkdir(join(checkout, 'sub'))
  await mkdir(join(worktree, 'sub'))
  return { checkoutRoot: checkout, worktreeRoot: worktree, checkout: join(checkout, 'sub'), worktree: join(worktree, 'sub') }
}

test('a linked Git worktree uses its checkout binding until it binds its own', async t => {
  const bindings = new Map()
  const keyOf = key => `${key.integration}:${key.external_id}`
  function reply(res, value) { res.writeHead(200); res.end(JSON.stringify(value)) }
  const f = await fixture(t, {
    '/v1/scope-bindings': (_req, res, body) => { bindings.set(keyOf(body.key), body.scope_id); reply(res, body) },
    '/v1/scope-bindings/clear': (_req, res, body) => reply(res, { cleared: bindings.delete(keyOf(body.key)) }),
    '/v1/scope-bindings/resolve': (_req, res, body) => {
      const scopeId = body.explicit_scope_id ?? body.binding_keys.map(key => bindings.get(keyOf(key))).find(Boolean)
      if (!scopeId && body.allow_default === false) { res.writeHead(404); res.end('{"error":{"code":"scope_not_found"}}'); return }
      reply(res, { scope_id: scopeId ?? 'scope-default' })
    },
  }, { scope_id: null })
  const { checkoutRoot, worktreeRoot, checkout, worktree } = await gitLayout(join(f.workspace, '..', 'git'))
  const hash = path => createHash('sha256').update(path).digest('hex')
  bindings.set(`kimi-code:${hash(checkout)}`, 'legacy-checkout-scope')
  assert.equal((await f.scope('resolve', undefined, worktree)).scope_id, 'legacy-checkout-scope')
  assert.equal((await f.doctor(worktree)).checks.scope.checks.matched_key, `kimi-code:workspace:${hash(checkout)}`)
  assert.equal((await f.scope('bind', 'scope-checkout', checkout)).binding.status, 'saved')
  assert.equal((await f.scope('resolve', undefined, worktree)).scope_id, 'scope-checkout')
  assert.equal((await f.doctor(worktree)).checks.scope.checks.matched_key, `shared:workspace:${hash(checkoutRoot)}`)
  const result = await f.invoke({ cwd: worktree, session_id: 'session-test', hook_event_name: 'UserPromptSubmit', prompt })
  assert.equal(result.stderr, '')
  assert.equal(f.captures.at(-1).scope_id, 'scope-checkout')
  const resolved = f.requests.filter(item => item.path === '/v1/scope-bindings/resolve').at(-1)
  assert.deepEqual(resolved.body.binding_keys, [
    { integration: 'shared', kind: 'workspace', external_id: hash(worktreeRoot) },
    { integration: 'kimi-code', kind: 'workspace', external_id: hash(worktree) },
    { integration: 'shared', kind: 'workspace', external_id: hash(checkoutRoot) },
    { integration: 'kimi-code', kind: 'workspace', external_id: hash(checkout) },
  ])
  assert.equal((await f.scope('bind', 'scope-worktree', worktree)).binding.status, 'saved')
  assert.equal((await f.scope('resolve', undefined, worktree)).scope_id, 'scope-worktree')
  assert.equal((await f.scope('resolve', undefined, checkout)).scope_id, 'scope-checkout')
  assert.equal((await f.scope('unbind', undefined, worktree)).binding.status, 'cleared')
  assert.equal((await f.scope('resolve', undefined, worktree)).scope_id, 'scope-checkout')
  assert.equal((await f.scope('resolve', undefined, checkout)).scope_id, 'scope-checkout')
  assert.equal((await f.scope('unbind', undefined, checkout)).binding.status, 'cleared')
  assert.equal((await f.scope('resolve', undefined, checkout)).scope_id, 'scope-default')
})

test('a confirmed binding survives later resolution failure and failed resolution never captures', async t => {
  const f = await fixture(t, {
    '/v1/scope-bindings': (_req, res, body) => { res.writeHead(200); res.end(JSON.stringify(body)) },
    '/v1/scope-bindings/resolve': (_req, res) => { res.writeHead(409); res.end('{}') },
  }, { scope_id: null })
  const result = await f.scope('bind', 'scope-saved')
  assert.equal(result.exit_code, 1)
  assert.equal(result.binding.status, 'saved')
  assert.equal(result.binding.scope_id, 'scope-saved')
  assert.equal(result.status, 'failed')
  const hook = await f.invoke()
  assert.equal(hook.stdout, '')
  assert.deepEqual(f.captures, [])
  assert.ok(f.requests.every(item => !['/v1/context/prepare', '/v1/sources/content'].includes(item.path)))
  const history = await f.status()
  assert.equal(history.status, 'observed')
  assert.equal(history.scope_id, null)
  assert.equal(history.stages.scope.state, 'failed')
})

function stop(f, overrides = {}, env = {}) {
  return f.invoke({ hook_event_name: 'Stop', cwd: f.workspace, session_id: 'session-test',
    stop_hook_active: false, ...overrides }, env, 'stop')
}

async function pending(f, action = 'status', ...extra) {
  const args = [join(f.installed, 'scripts/pending.mjs'), action, '--cwd', f.workspace,
    '--session-id', 'session-test', '--scope-id', 'scope-test', ...extra]
  const result = await promisify(execFile)(process.execPath, args, {
    env: { KIMI_CODE_HOME: f.home, PATH: process.env.PATH }, windowsHide: true,
  }).catch(error => error)
  return JSON.parse(result.stdout)
}

test('Stop is opt-in and requires a confirmed receipt for the current session and Scope', async t => {
  let scope = 'scope-test'
  const f = await fixture(t, {
    '/v1/scope-bindings/resolve': (_, res) => res.end(JSON.stringify({ scope_id: scope })),
  }, { scope_id: null })
  await f.invoke()
  const before = f.requests.length
  const enabled = { POWERCONTEXT_KIMI_BOUNDARY_FLUSH: 'true' }
  assert.equal((await stop(f)).stdout, '')
  await stop(f, {}, enabled)
  assert.equal(f.requests.length, before)
  await f.invoke(undefined, enabled)
  assert.equal((await pending(f)).receipt_count, 1)
  scope = 'another-scope'
  const start = f.requests.length
  await stop(f, { stop_hook_active: true }, enabled)
  await stop(f, { session_id: 'other' }, enabled)
  await stop(f, { cwd: f.home }, enabled)
  await stop(f)
  assert.equal(f.requests.length, start)
  await stop(f, {}, enabled)
  assert.deepEqual(f.requests.slice(start).map(r => r.path), ['/v1/scope-bindings/resolve'])
  assert.equal((await pending(f)).target_position, 2)
})

test('concurrent Stops claim once, retain newer receipts and clean up only covered positions', async t => {
  let cursor = 1
  const f = await fixture(t, {
    '/v1/memory/flush': (_, res) => setTimeout(() => res.end(JSON.stringify({
      status: 'processed', previous_cursor: cursor - 1, current_cursor: cursor, high_watermark: 2,
      processed_source_count: 1,
    })), 150),
  }, { boundary_flush: true })
  await f.invoke()
  await f.invoke()
  const result = await Promise.all([stop(f), stop(f)])
  assert.ok(result.every(r => !r.stdout && !r.stderr))
  assert.deepEqual(f.requests.filter(r => r.path === '/v1/memory/flush').map(r => r.body), [{ scope_id: 'scope-test' }])
  const partial = await pending(f)
  assert.equal(partial.receipt_count, 1)
  assert.equal(partial.target_position, 2)
  cursor = 2
  await stop(f)
  assert.equal((await pending(f)).receipt_count, 0)
  const before = f.requests.length
  await stop(f)
  assert.equal(f.requests.length, before)
})

test('ambiguous Stop results with no progress evidence require explicit offline acknowledgement', async t => {
  const f = await fixture(t, {
    '/v1/memory/flush': (_, res) => res.end(JSON.stringify({ status: 'processed',
      previous_cursor: 1, current_cursor: 2, high_watermark: 1, processed_source_count: 1 })),
  }, { boundary_flush: true })
  await f.invoke()
  const outcome = await stop(f, { response_text: 'private-response' })
  assert.equal(outcome.stdout, '')
  assert.match(outcome.stderr, /unknown_flush_paused/u)
  assert.doesNotMatch(outcome.stderr, /private-response/u)
  await f.invoke()
  await stop(f)
  assert.equal(f.requests.filter(r => r.path === '/v1/memory/flush').length, 1)
  const start = f.requests.length
  const paused = await pending(f)
  assert.equal(paused.receipt_count, 2)
  assert.equal(paused.flush_paused, true)
  assert.equal((await pending(f, 'resume-flush')).code, 'invalid_arguments')
  assert.equal((await pending(f, 'resume-flush', '--accept-unknown-outcome')).code, 'claim_busy')
  await new Promise(resolve => setTimeout(resolve, 5100))
  const resumed = await pending(f, 'resume-flush', '--accept-unknown-outcome')
  assert.equal(resumed.retry_authorized, true)
  assert.equal(resumed.receipt_count, 2)
  assert.equal(f.requests.length, start)
  await stop(f)
  assert.equal(f.requests.filter(r => r.path === '/v1/memory/flush').length, 2)
})

test('Stop keeps receipts after rejection and pauses on a lost flush reply', async t => {
  let rejected = true
  const f = await fixture(t, {
    '/v1/memory/flush': (_, res) => {
      if (!rejected) return res.destroy()
      res.writeHead(403)
      res.end('forbidden')
    },
  }, { boundary_flush: true })
  await f.invoke()
  assert.match((await stop(f)).stderr, /forbidden/u)
  assert.equal((await pending(f)).flush_paused, false)
  rejected = false
  assert.match((await stop(f)).stderr, /unknown_flush_paused/u)
  const status = await pending(f)
  assert.equal(status.flush_paused, true)
  assert.equal(status.receipt_count, 1)
  await stop(f)
  assert.equal(f.requests.filter(r => r.path === '/v1/memory/flush').length, 2)
})

test('a paused Stop only flushes newer receipts after confirmed Memory progress, even concurrently', async t => {
  let writes = 0
  const progress = { scope_id: 'scope-test', family: 'memory', source_consumption_applicable: true,
    progress: { source_cursor: 0, source_head: 3 } }
  const f = await fixture(t, {
    '/v1/memory/flush': (_, res) => {
      if (++writes === 1) return res.destroy()
      setTimeout(() => res.end(JSON.stringify({ status: 'processed', previous_cursor: 2, current_cursor: 3,
        high_watermark: 3, processed_source_count: 1 })), 100)
    },
    '/v1/scopes/scope-test/processing-status?family=memory': (req, res) => {
      assert.equal(req.method, 'GET')
      res.end(JSON.stringify(progress))
    },
  }, { boundary_flush: true })
  await f.invoke()
  await f.invoke()
  await stop(f)
  await f.invoke()
  progress.progress.source_cursor = 1
  await stop(f)
  assert.equal(writes, 1)
  progress.progress.source_cursor = 2
  progress.scope_id = 'other'
  await stop(f)
  assert.equal(writes, 1)
  progress.scope_id = 'scope-test'
  await Promise.all([stop(f), stop(f)])
  assert.equal(writes, 2)
  assert.equal((await pending(f)).receipt_count, 0)
  assert.equal((await pending(f)).flush_paused, false)
})

test('offline status shows a slow flush and a later Stop clears it without a duplicate write', async t => {
  const f = await fixture(t, {
    '/v1/memory/flush': () => {},
    '/v1/scopes/scope-test/processing-status?family=memory': (_, res) => res.end(JSON.stringify({
      scope_id: 'scope-test', family: 'memory', source_consumption_applicable: true,
      progress: { source_cursor: 1, source_head: 1 },
    })),
  }, { boundary_flush: true })
  await f.invoke()
  assert.match((await stop(f)).stderr, /unknown_flush_paused/u)
  const start = f.requests.length
  const result = await promisify(execFile)(process.execPath,
    [join(f.installed, 'scripts/status.mjs'), '--cwd', f.workspace],
    { env: { KIMI_CODE_HOME: f.home, PATH: process.env.PATH }, windowsHide: true })
  const status = JSON.parse(result.stdout)
  assert.equal(status.pending.flush_paused, true)
  assert.equal(status.pending.receipt_count, 1)
  assert.doesNotMatch(result.stdout, /session-test/)
  assert.equal(f.requests.length, start)
  await stop(f)
  assert.equal((await f.status()).pending.flush_paused, false)
  assert.equal((await pending(f)).receipt_count, 0)
  assert.equal(f.requests.filter(r => r.path === '/v1/memory/flush').length, 1)
})

test('a lost capture response creates no receipt or automatic flush', async t => {
  const f = await fixture(t, { '/v1/sources/content': (_, res) => res.destroy() }, { boundary_flush: true })
  const result = await f.invoke()
  assert.match(result.stderr, /unknown/u)
  assert.equal((await pending(f)).receipt_count, 0)
  const start = f.requests.length
  await stop(f)
  assert.equal(f.requests.length, start)
})

test('an unconfirmed binding write stays unknown without retry and invalid workspace input sends nothing', async t => {
  const f = await fixture(t, { '/v1/scope-bindings': req => req.socket.destroy() }, { scope_id: null })
  assert.equal((await f.scope('bind', 'scope-target', 'relative')).code, 'workspace_required')
  assert.deepEqual(f.requests, [])
  const result = await f.scope('bind', 'scope-target')
  assert.equal(result.binding.status, 'unknown')
  assert.equal(result.status, 'failed')
  assert.equal(f.requests.filter(item => item.path === '/v1/scope-bindings').length, 1)
})
