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
import { copyFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { after, before, beforeEach, test } from 'node:test'
import { queryObservations } from '../shared/observations.mjs'

const pluginRoot = dirname(dirname(fileURLToPath(import.meta.url)))
const BOOLEANS = ['POWERCONTEXT_ZCODE_CAPTURE_PROMPTS', 'POWERCONTEXT_ZCODE_PROMPT_RECALL',
  'POWERCONTEXT_ZCODE_BOUNDARY_FLUSH', 'POWERCONTEXT_ZCODE_REMOTE_WORKSPACE']
const FIELDS = {
  POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: 'capturePrompts', POWERCONTEXT_ZCODE_PROMPT_RECALL: 'promptRecall',
  POWERCONTEXT_ZCODE_BOUNDARY_FLUSH: 'boundaryFlush', POWERCONTEXT_ZCODE_REMOTE_WORKSPACE: 'remoteWorkspace',
}
const SETTINGS_VARIABLES = [...BOOLEANS, 'POWERCONTEXT_ZCODE_SCOPE_ID', 'POWERCONTEXT_ZCODE_SERVER_URL']
let server, serverUrl, temporary, dataDir
const requests = []

before(async () => {
  temporary = await mkdtemp(join(tmpdir(), 'pc-zcode-settings-'))
  dataDir = join(temporary, 'data')
  server = createServer(async (request, response) => {
    const chunks = []
    for await (const chunk of request) chunks.push(chunk)
    requests.push({ path: request.url, body: chunks.length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : null })
    response.setHeader('Content-Type', 'application/json')
    if (request.url === '/v1/scope-bindings/resolve') response.end(JSON.stringify({ scope_id: 'scope-test' }))
    else if (request.url === '/v1/context/prepare') {
      response.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 }))
    } else if (request.url === '/v1/sources/content') {
      response.statusCode = 202
      response.end(JSON.stringify({ status: 'accepted', source: { name: 'content', source_id: requests.at(-1).body.source_id }, position: 1 }))
    } else { response.statusCode = 404; response.end('{}') }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  serverUrl = `http://127.0.0.1:${server.address().port}`
})

beforeEach(() => { requests.length = 0 })

after(async () => {
  await rm(temporary, { recursive: true, force: true })
  await new Promise(resolve => server.close(resolve))
})

// loadSettings reads powercontext.json beside its plugin root, so each installed file gets its own copy of the module.
let copies = 0
async function installedSettings(installed) {
  const root = join(temporary, `installed-${++copies}`)
  await mkdir(join(root, 'shared'), { recursive: true })
  await copyFile(join(pluginRoot, 'shared', 'settings.mjs'), join(root, 'shared', 'settings.mjs'))
  if (installed) await writeFile(join(root, 'powercontext.json'), JSON.stringify(installed))
  const { loadSettings } = await import(pathToFileURL(join(root, 'shared', 'settings.mjs')).href)
  return environment => {
    const saved = Object.fromEntries(SETTINGS_VARIABLES.map(name => [name, process.env[name]]))
    for (const name of SETTINGS_VARIABLES) delete process.env[name]
    Object.assign(process.env, environment)
    try { return loadSettings() } finally {
      for (const [name, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[name]
        else process.env[name] = value
      }
    }
  }
}

function run(script, payload, environment = {}, args = []) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [join(pluginRoot, script), ...args], {
      env: { ...process.env, POWERCONTEXT_ZCODE_SERVER_URL: serverUrl, ZCODE_PLUGIN_DATA: dataDir, ...environment },
      stdio: ['pipe', 'pipe', 'pipe'],
    })
    let stdout = '', stderr = ''
    child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk })
    child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk })
    child.on('error', reject)
    child.on('close', code => resolve({ code, stdout, stderr }))
    child.stdin.end(payload === undefined ? '' : JSON.stringify(payload))
  })
}

test('environment booleans accept trimmed spellings in any case', async () => {
  const load = await installedSettings()
  for (const name of BOOLEANS) {
    for (const value of ['1', 'true', ' TRUE ', 'Yes', 'on\n']) {
      assert.equal(load({ [name]: value })[FIELDS[name]], true, `${name}=${JSON.stringify(value)}`)
    }
    for (const value of ['0', 'false', '  false', 'No', '\tOFF']) {
      assert.equal(load({ [name]: value })[FIELDS[name]], false, `${name}=${JSON.stringify(value)}`)
    }
  }
})

test('an empty environment boolean is unset, so the installed value or the default applies', async () => {
  const defaults = await installedSettings({ server_url: serverUrl })
  const saved = await installedSettings({ server_url: serverUrl, capture_prompts: false, boundary_flush: true })
  for (const value of ['', '   ']) {
    const environment = Object.fromEntries(BOOLEANS.map(name => [name, value]))
    assert.deepEqual(Object.fromEntries(BOOLEANS.map(name => [name, defaults(environment)[FIELDS[name]]])), {
      POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: true, POWERCONTEXT_ZCODE_PROMPT_RECALL: true,
      POWERCONTEXT_ZCODE_BOUNDARY_FLUSH: false, POWERCONTEXT_ZCODE_REMOTE_WORKSPACE: false,
    })
    assert.equal(saved(environment).capturePrompts, false)
    assert.equal(saved(environment).boundaryFlush, true)
  }
})

test('an unrecognized environment boolean rejects the settings', async () => {
  const load = await installedSettings({ server_url: serverUrl, capture_prompts: false })
  for (const name of BOOLEANS) {
    for (const value of ['flase', 'ture', 'enabled', '2', 'f']) {
      assert.throws(() => load({ [name]: value }), /^Error: invalid_settings$/, `${name}=${JSON.stringify(value)}`)
    }
  }
})

test('the explicit Scope ID is trimmed and a blank one is unset', async () => {
  const load = await installedSettings()
  assert.equal(load({ POWERCONTEXT_ZCODE_SCOPE_ID: '  scope-test\t' }).explicitScopeId, 'scope-test')
  for (const value of ['', '   ']) assert.equal(load({ POWERCONTEXT_ZCODE_SCOPE_ID: value }).explicitScopeId, undefined)
})

test('the prompt hook skips recall and capture when the settings are rejected', async () => {
  for (const name of BOOLEANS) {
    requests.length = 0
    const payload = { hookEventName: 'UserPromptSubmit', sessionId: `rejected-${name}`, turnId: 'turn-1',
      cwd: pluginRoot, prompt: 'Recall the deployment.' }
    const result = await run('hooks/user_prompt_submit.mjs', payload, { [name]: 'flase' })
    assert.equal(result.code, 0)
    assert.deepEqual(JSON.parse(result.stdout), { hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: '' } })
    assert.equal(result.stderr, '{"component":"powercontext.zcode","stage":"settings","code":"invalid_settings"}\n')
    assert.deepEqual(requests, [])
    assert.equal((await queryObservations(payload, { serverUrl }, dataDir)).status, 'not_observed')
  }
})

test('the SessionStart and Stop hooks send nothing when the settings are rejected', async () => {
  const start = await run('hooks/session_start.mjs', {
    hookEventName: 'SessionStart', source: 'resume', sessionId: 'rejected-start', cwd: pluginRoot,
  }, { POWERCONTEXT_ZCODE_PROMPT_RECALL: 'ture' })
  assert.equal(start.code, 0)
  assert.equal(start.stdout, '')
  assert.equal(start.stderr, '{"component":"powercontext.zcode","stage":"settings","code":"invalid_settings"}\n')

  const stop = await run('hooks/stop.mjs', { hookEventName: 'Stop', sessionId: 'rejected-stop', cwd: pluginRoot },
    { POWERCONTEXT_ZCODE_BOUNDARY_FLUSH: 'ture' })
  assert.equal(stop.code, 0)
  assert.equal(stop.stdout, '{}\n')
  assert.equal(stop.stderr, '{"component":"powercontext.zcode","stage":"flush","code":"invalid_settings"}\n')
  assert.deepEqual(requests, [])
})

test('the prompt hook trims the capture switch and the explicit Scope ID', async () => {
  const payload = { hookEventName: 'UserPromptSubmit', sessionId: 'trimmed', turnId: 'turn-1',
    cwd: pluginRoot, prompt: 'Recall the deployment.' }
  const result = await run('hooks/user_prompt_submit.mjs', payload, {
    POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: ' false', POWERCONTEXT_ZCODE_SCOPE_ID: '  scope-test  ',
  })
  assert.equal(result.stderr, '')
  assert.deepEqual(requests.map(request => request.path), ['/v1/scope-bindings/resolve', '/v1/context/prepare'])
  assert.equal(requests[0].body.explicit_scope_id, 'scope-test')

  requests.length = 0
  await run('hooks/user_prompt_submit.mjs', { ...payload, turnId: 'turn-2' }, { POWERCONTEXT_ZCODE_SCOPE_ID: '   ' })
  assert.equal(requests[0].body.explicit_scope_id, null)
})

test('the doctor, status and Scope scripts report rejected settings', async () => {
  const environment = { POWERCONTEXT_ZCODE_CAPTURE_PROMPTS: 'flase' }
  const doctor = await run('scripts/doctor.mjs', undefined, environment, ['--data-dir', dataDir])
  assert.equal(doctor.code, 1)
  assert.deepEqual(JSON.parse(doctor.stdout), { schema: 'powercontext.zcode.diagnostics.v2', checks: {
    server: { status: 'failed', code: 'invalid_settings' },
    protected_api: { status: 'failed', code: 'invalid_settings' },
    scope_probe: { status: 'failed', code: 'invalid_settings' },
    runtime: { status: 'failed', code: 'invalid_settings' },
    mcp_session: { status: 'skipped', code: 'not_observed' },
  } })

  const status = await run('scripts/status.mjs', undefined, environment, ['--cwd', pluginRoot, '--latest'])
  assert.equal(status.code, 1)
  assert.equal(JSON.parse(status.stdout).code, 'invalid_settings')

  const scope = await run('scripts/scope.mjs', undefined, environment, ['resolve', '--cwd', pluginRoot])
  assert.equal(scope.code, 1)
  assert.equal(JSON.parse(scope.stdout).code, 'invalid_settings')
  assert.deepEqual(requests, [])
})
