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
import { execFile, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { createServer } from 'node:http'
import { cp, mkdtemp, mkdir, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import { promisify } from 'node:util'

const plugin = fileURLToPath(new URL('..', import.meta.url))

function run(script, args, env, input, cwd) {
  return new Promise((resolve, reject) => {
    const environment = { ...process.env }
    for (const key of Object.keys(environment)) {
      if (key.startsWith('POWERCONTEXT_ZCODE_') || key === 'ZCODE_SESSION_ID') delete environment[key]
    }
    const child = spawn(process.execPath, [script, ...args], { cwd, env: { ...environment, ...env }, stdio: ['pipe', 'pipe', 'pipe'] })
    let stdout = '', stderr = ''
    child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk })
    child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk })
    child.on('error', reject)
    child.on('close', code => resolve({ code, stdout, stderr }))
    child.stdin.end(input ? JSON.stringify(input) : '')
  })
}

test('installed Scope resolver agrees with Hook and keeps binding writes distinct from effective Scope', async () => {
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-scope-')))
  const bindings = new Map()
  const seen = []
  let failResolve = false
  const keyOf = key => `${key.integration}:${key.kind}:${key.external_id}`
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const body = JSON.parse(raw)
    seen.push({ method: req.method, path: req.url, body })
    res.setHeader('Content-Type', 'application/json')
    if (req.url === '/v1/scope-bindings' && req.method === 'PUT') {
      bindings.set(keyOf(body.key), body.scope_id)
      // JSON property order is not part of the binding contract.
      res.end(JSON.stringify({ scope_id: body.scope_id, key: { external_id: body.key.external_id, kind: body.key.kind, integration: body.key.integration } }))
    } else if (req.url === '/v1/scope-bindings/clear' && req.method === 'POST') {
      res.end(JSON.stringify({ cleared: bindings.delete(keyOf(body.key)) }))
    } else if (req.url === '/v1/scope-bindings/resolve') {
      if (failResolve) { res.statusCode = 503; res.end('{}'); return }
      const scopeId = body.explicit_scope_id ?? body.binding_keys.map(key => bindings.get(keyOf(key))).find(Boolean) ?? 'default'
      res.end(JSON.stringify({ scope_id: scopeId }))
    } else if (req.url === '/v1/context/prepare') {
      res.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 }))
    } else { res.statusCode = 404; res.end('{}') }
  })
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const installed = join(root, 'plugin')
    await cp(plugin, installed, { recursive: true, filter: path => !path.includes('node_modules') })
    await writeFile(join(installed, 'powercontext.json'), JSON.stringify({ server_url: `http://127.0.0.1:${server.address().port}`, capture_prompts: false }))
    const cwd = join(root, '项目 with spaces')
    await mkdir(cwd)
    const script = join(installed, 'scripts', 'scope.mjs')
    const args = ['--cwd', cwd, '--session-id', 'session-one']
    const scope = async (action, env = {}, extra = []) => {
      const result = await run(script, [action, ...args, ...extra], env)
      assert.equal(result.stderr, '')
      return { ...result, body: JSON.parse(result.stdout) }
    }
    bindings.set('zcode:session:session-one', 'session-scope')
    const bound = await scope('bind', {}, ['--scope-id', 'workspace-scope'])
    assert.equal(bound.code, 0)
    assert.equal(bound.body.binding.status, 'saved')
    assert.equal(seen[0].body.key.integration, 'shared')
    assert.equal(bound.body.scope_id, 'session-scope')
    assert.equal(bound.body.bound_scope_is_current, false)
    const resolvedRequest = seen.at(-1).body
    const hooked = await run(join(installed, 'hooks', 'user_prompt_submit.mjs'), [], { ZCODE_PLUGIN_DATA: join(root, 'data') }, {
      hookEventName: 'UserPromptSubmit', cwd, sessionId: 'session-one', prompt: 'Look up the project.' })
    const context = JSON.parse(hooked.stdout).hookSpecificOutput.additionalContext
    const metadata = JSON.parse(context.split('\n')[1])
    assert.equal(metadata.scope_id, bound.body.scope_id)
    assert.equal(metadata.session_id, 'session-one')
    assert.equal(metadata.scope_script, script)
    assert.deepEqual(seen.at(-2).body, resolvedRequest)
    assert.equal((await scope('unbind')).body.scope_id, 'session-scope')
    assert.equal((await scope('unbind')).body.binding.status, 'absent')
    const explicit = await scope('bind', { POWERCONTEXT_ZCODE_SCOPE_ID: 'explicit-scope' }, ['--scope-id', 'workspace-scope'])
    assert.equal(explicit.body.resolution_note, 'explicit_scope_override')
    const opaqueScope = ' 项目.alpha / 🚀 '
    const opaque = await scope('resolve', { POWERCONTEXT_ZCODE_SCOPE_ID: opaqueScope })
    assert.equal(opaque.code, 0)
    // The explicit variable is trimmed; a binding keeps the Scope ID exactly as given.
    assert.equal(opaque.body.scope_id, '项目.alpha / 🚀')
    assert.equal(seen.at(-1).body.explicit_scope_id, '项目.alpha / 🚀')
    const opaqueBinding = await scope('bind', {}, ['--scope-id', opaqueScope])
    assert.equal(opaqueBinding.code, 0)
    assert.equal(opaqueBinding.body.binding.scope_id, opaqueScope)
    const before = seen.length
    const conflict = await scope('resolve', { ZCODE_SESSION_ID: 'different' })
    assert.equal(conflict.code, 1)
    assert.equal(conflict.body.code, 'session_conflict')
    assert.equal(seen.length, before)
    const remote = await scope('bind', { POWERCONTEXT_ZCODE_REMOTE_WORKSPACE: 'true' }, ['--scope-id', 'workspace-scope'])
    assert.equal(remote.body.code, 'remote_binding_disabled')
    assert.equal(seen.length, before)
    failResolve = true
    const partial = await scope('bind', {}, ['--scope-id', 'workspace-scope'])
    assert.equal(partial.code, 1)
    assert.equal(partial.body.binding.status, 'saved')
    assert.equal(partial.body.code, 'server_unavailable')
  } finally {
    await new Promise(resolve => server.close(resolve))
    await rm(root, { recursive: true, force: true })
  }
})

test('a linked Git worktree uses its checkout binding until it binds its own', async () => {
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-worktree-')))
  const bindings = new Map()
  const resolved = []
  const keyOf = key => `${key.integration}:${key.external_id}`
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const body = JSON.parse(raw)
    res.setHeader('Content-Type', 'application/json')
    if (req.url === '/v1/scope-bindings' && req.method === 'PUT') {
      bindings.set(keyOf(body.key), body.scope_id)
      res.end(JSON.stringify(body))
    } else if (req.url === '/v1/scope-bindings/clear') {
      res.end(JSON.stringify({ cleared: bindings.delete(keyOf(body.key)) }))
    } else if (req.url === '/v1/scope-bindings/resolve') {
      resolved.push(body.binding_keys)
      res.end(JSON.stringify({ scope_id: body.binding_keys.map(key => bindings.get(keyOf(key))).find(Boolean) ?? 'default' }))
    } else { res.statusCode = 404; res.end('{}') }
  })
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const installed = join(root, 'plugin')
    await cp(plugin, installed, { recursive: true, filter: path => !path.includes('node_modules') })
    await writeFile(join(installed, 'powercontext.json'), JSON.stringify({ server_url: `http://127.0.0.1:${server.address().port}`, capture_prompts: false }))
    const git = (...args) => promisify(execFile)('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.com', ...args])
    const checkout = join(root, 'checkout'), worktree = join(root, 'worktree')
    await git('init', '-q', checkout)
    await git('-C', checkout, 'commit', '-q', '--allow-empty', '-m', 'init')
    await git('-C', checkout, 'worktree', 'add', '-q', worktree)
    await mkdir(join(worktree, 'sub'))
    const scope = async (action, cwd, extra = []) => {
      const result = await run(join(installed, 'scripts', 'scope.mjs'), [action, '--cwd', cwd, ...extra], {})
      assert.equal(result.stderr, '')
      return JSON.parse(result.stdout)
    }
    const hash = path => createHash('sha256').update(path).digest('hex')

    bindings.set(`zcode:${hash(checkout)}`, 'legacy-checkout-scope')
    assert.equal((await scope('resolve', join(worktree, 'sub'))).scope_id, 'legacy-checkout-scope')
    assert.equal((await scope('bind', checkout, ['--scope-id', 'checkout-scope'])).binding.status, 'saved')
    assert.equal((await scope('resolve', join(worktree, 'sub'))).scope_id, 'checkout-scope')
    assert.deepEqual(resolved.at(-1), [
      { integration: 'shared', kind: 'workspace', external_id: hash(worktree) },
      { integration: 'zcode', kind: 'workspace', external_id: hash(worktree) },
      { integration: 'shared', kind: 'workspace', external_id: hash(checkout) },
      { integration: 'zcode', kind: 'workspace', external_id: hash(checkout) },
    ])
    assert.equal((await scope('bind', join(worktree, 'sub'), ['--scope-id', 'worktree-scope'])).binding.status, 'saved')
    assert.equal((await scope('resolve', worktree)).scope_id, 'worktree-scope')
    assert.equal((await scope('resolve', checkout)).scope_id, 'checkout-scope')
    assert.equal((await scope('unbind', worktree)).binding.status, 'cleared')
    assert.equal((await scope('resolve', worktree)).scope_id, 'checkout-scope')
    assert.equal((await scope('unbind', checkout)).binding.status, 'cleared')
    assert.equal((await scope('resolve', checkout)).scope_id, 'default')
  } finally {
    await new Promise(resolve => server.close(resolve))
    await rm(root, { recursive: true, force: true })
  }
})

test('trailing-whitespace checkout preserves legacy directory fallback and unifies shared root across subdirectories', async t => {
  if (process.platform === 'win32') { t.skip('Windows strips trailing spaces from directory names'); return }
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-trailing-ws-')))
  const bindings = new Map()
  const keyOf = key => `${key.integration}:${key.external_id}`
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const body = raw ? JSON.parse(raw) : {}
    res.setHeader('Content-Type', 'application/json')
    if (req.url === '/v1/scope-bindings' && req.method === 'PUT') {
      bindings.set(keyOf(body.key), body.scope_id)
      res.end(JSON.stringify(body))
    } else if (req.url === '/v1/scope-bindings/clear') {
      res.end(JSON.stringify({ cleared: bindings.delete(keyOf(body.key)) }))
    } else if (req.url === '/v1/scope-bindings/resolve') {
      const scopeId = body.binding_keys.map(key => bindings.get(keyOf(key))).find(Boolean)
      if (!scopeId && body.allow_default === false) { res.statusCode = 404; res.end('{}'); return }
      res.end(JSON.stringify({ scope_id: scopeId ?? 'default' }))
    } else { res.statusCode = 404; res.end('{}') }
  })
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const installed = join(root, 'plugin')
    await cp(plugin, installed, { recursive: true, filter: path => !path.includes('node_modules') })
    await writeFile(join(installed, 'powercontext.json'), JSON.stringify({ server_url: `http://127.0.0.1:${server.address().port}`, capture_prompts: false }))
    const git = (...args) => promisify(execFile)('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.com', ...args])
    const checkout = join(root, 'ws ')
    const sub = join(checkout, 'sub')
    await git('init', '-q', checkout)
    await mkdir(sub)
    const hash = path => createHash('sha256').update(path).digest('hex')
    const scope = async (action, cwd, extra = []) => {
      const result = await run(join(installed, 'scripts', 'scope.mjs'), [action, '--cwd', cwd, ...extra], {})
      assert.equal(result.stderr, '')
      return JSON.parse(result.stdout)
    }

    // Legacy ZCode binding made in `ws /sub` hashed realPath(`ws /sub`) when trimmed `ws` did not exist.
    bindings.set(`zcode:${hash(sub)}`, 'legacy-sub-scope')
    assert.equal((await scope('resolve', sub)).scope_id, 'legacy-sub-scope')
    assert.equal((await scope('unbind', sub)).binding.status, 'cleared')
    assert.equal((await scope('resolve', sub)).scope_id, 'default')

    // Shared binding set at `ws ` root covers `ws /sub` with the identical shared key.
    assert.equal((await scope('bind', checkout, ['--scope-id', 'shared-ws-scope'])).binding.status, 'saved')
    assert.equal((await scope('resolve', sub)).scope_id, 'shared-ws-scope')
  } finally {
    await new Promise(resolve => server.close(resolve))
    await rm(root, { recursive: true, force: true })
  }
})

test('doctor --prepare succeeds on a slow 800 ms Server with no workspace binding', async () => {
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-slow-doc-')))
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms))
  const server = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    await delay(800)
    res.setHeader('Content-Type', 'application/json')
    if (req.url === '/health/ready') {
      res.end(JSON.stringify({ status: 'ready', checks: {} }))
    } else if (req.url === '/v1/capabilities') {
      res.end(JSON.stringify({}))
    } else if (req.url === '/v1/scope-bindings/resolve') {
      const body = raw ? JSON.parse(raw) : {}
      if (body.allow_default === false) {
        res.statusCode = 404
        res.end(JSON.stringify({ error: { code: 'scope_not_found', message: 'not bound' } }))
      } else {
        res.end(JSON.stringify({ scope_id: 'default-scope' }))
      }
    } else if (req.url === '/v1/context/prepare') {
      res.end(JSON.stringify({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 }))
    } else { res.statusCode = 404; res.end('{}') }
  })
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const repo = join(root, 'repo')
    await promisify(execFile)('git', ['init', '-q', repo])
    const installed = join(root, 'plugin')
    await cp(plugin, installed, { recursive: true, filter: path => !path.includes('node_modules') })
    await writeFile(join(installed, 'powercontext.json'), JSON.stringify({ server_url: `http://127.0.0.1:${server.address().port}`, capture_prompts: false }))
    const result = await run(join(installed, 'scripts', 'doctor.mjs'), ['--prepare'], {}, undefined, repo)
    assert.equal(result.code, 0, result.stderr)
    const report = JSON.parse(result.stdout)
    assert.equal(report.checks.scope_probe.status, 'ok')
    assert.equal(report.checks.scope_probe.scope_id, 'default-scope')
    assert.equal(report.checks.prepare_probe.status, 'ok')
  } finally {
    await new Promise(resolve => server.close(resolve))
    await rm(root, { recursive: true, force: true })
  }
})

test('shared workspaceKey and bindingKeys preserve POSIX symlink .. traversal outside Git', { skip: process.platform === 'win32' }, async () => {
  const { workspaceKey, bindingKeys } = await import('../shared/scope.mjs')
  const { workspaceIdentity } = await import('../shared/git-worktree.mjs')
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-symlink-dotdot-')))
  try {
    const dirA = join(root, 'a')
    const dirB = join(root, 'b')
    const repoB = join(dirB, 'repo')
    await mkdir(dirA, { recursive: true })
    await mkdir(repoB, { recursive: true })
    await symlink(repoB, join(dirA, 'link'))
    const traversed = `${join(dirA, 'link')}/..`

    const expectedShared = workspaceIdentity(dirB)
    const expectedLegacy = createHash('sha256').update(dirA).digest('hex')
    assert.deepEqual(workspaceKey(traversed), {
      integration: 'shared',
      kind: 'workspace',
      external_id: expectedShared,
    })
    assert.deepEqual(bindingKeys({ cwd: traversed }, {}), [
      { integration: 'shared', kind: 'workspace', external_id: expectedShared },
      { integration: 'zcode', kind: 'workspace', external_id: expectedLegacy },
    ])
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})

test('legacy ZCode keys keep Git discovery from path.resolve(cwd) after symlink .. traversal', { skip: process.platform === 'win32' }, async t => {
  const { bindingKeys, legacyWorkspaceKey } = await import('../shared/scope.mjs')
  const { workspaceIdentity } = await import('../shared/git-worktree.mjs')
  const root = await realpath(await mkdtemp(join(tmpdir(), 'pc-zcode-legacy-dotdot-')))
  const git = (...args) => promisify(execFile)('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.com', ...args])
  const checkout = async path => {
    await git('init', '-q', path)
    await git('-C', path, 'commit', '-q', '--allow-empty', '-m', 'init')
  }
  const shared = path => ({ integration: 'shared', kind: 'workspace', external_id: workspaceIdentity(path) })
  const zcode = path => ({ integration: 'zcode', kind: 'workspace', external_id: createHash('sha256').update(path).digest('hex') })
  // Before the shared key, ZCode keyed the Git top level of path.resolve(cwd), so these bindings must still resolve.
  const assertKeys = (cwd, expected, legacy) => {
    assert.deepEqual(bindingKeys({ cwd }, {}), expected)
    assert.deepEqual(legacyWorkspaceKey(cwd), legacy)
  }
  try {
    await t.test('link into another checkout', async () => {
      const own = join(root, 'a1'), other = join(root, 'b1', 'repo')
      await checkout(own)
      await checkout(other)
      await mkdir(join(other, 'sub'))
      await symlink(join(other, 'sub'), join(own, 'link'))
      assertKeys(`${join(own, 'link')}/..`, [shared(other), zcode(own)], zcode(own))
    })
    await t.test('link from a plain directory into a checkout', async () => {
      const own = join(root, 'p2'), other = join(root, 'b2', 'repo')
      await mkdir(own, { recursive: true })
      await checkout(other)
      await mkdir(join(other, 'sub'))
      await symlink(join(other, 'sub'), join(own, 'link'))
      assertKeys(`${join(own, 'link')}/..`, [shared(other), zcode(own)], zcode(own))
    })
    await t.test('link from a checkout subdirectory to a plain directory', async () => {
      const own = join(root, 'a3'), plain = join(root, 'c3', 'x')
      await checkout(own)
      await mkdir(join(own, 'sub'))
      await mkdir(join(plain, 'sub'), { recursive: true })
      await symlink(join(plain, 'sub'), join(own, 'sub', 'link'))
      assertKeys(`${join(own, 'sub', 'link')}/..`, [shared(plain), zcode(own)], zcode(own))
    })
    await t.test('link into a linked worktree', async () => {
      const own = join(root, 'a4'), main = join(root, 'm4'), worktree = join(root, 'w4')
      await checkout(own)
      await checkout(main)
      await git('-C', main, 'worktree', 'add', '-q', worktree)
      await mkdir(join(worktree, 'sub'))
      await symlink(join(worktree, 'sub'), join(own, 'link'))
      assertKeys(`${join(own, 'link')}/..`, [shared(worktree), zcode(own), shared(main)], zcode(own))
    })
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
