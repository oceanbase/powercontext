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

import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { mkdirSync, mkdtempSync, realpathSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, expect, it, vi } from 'vitest'
import { formatScopeRouting, resolveScopeId } from '../src/scope.ts'

type BindingInput = { binding_keys: { integration: string; kind: string; external_id: string }[] }

// A checkout and a linked worktree of it, each with the same subdirectory, under a real temporary directory.
function gitLayout(): { root: string; checkout: string; worktree: string } {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'pc-worktree-')))
  const identity = ['-c', 'user.name=test', '-c', 'user.email=test@example.com']
  const git = (...args: string[]) => execFileSync('git', [...identity, ...args], { stdio: 'ignore' })
  const checkout = join(root, 'checkout')
  const worktree = join(root, 'worktree')
  git('init', '-q', checkout)
  git('-C', checkout, 'commit', '-q', '--allow-empty', '-m', 'init')
  git('-C', checkout, 'worktree', 'add', '-q', worktree)
  mkdirSync(join(checkout, 'sub'))
  mkdirSync(join(worktree, 'sub'))
  return { root, checkout, worktree }
}

const pathHash = (path: string) => createHash('sha256').update(path).digest('hex')

describe('Scope binding', () => {
  it('formats host-resolved routing metadata without exposing the workspace path', () => {
    const text = formatScopeRouting('scope-a', 'C:/workspace/project')
    expect(text).toContain('"scope-a"')
    expect(text).toContain('workspace binding key')
    expect(text).not.toContain('C:/workspace/project')
    expect(text).toContain('Do not call mcp__powercontext__resolve_scope_binding')
  })

  it('delegates explicit, durable, and default precedence to the Server', async () => {
    const dir = realpathSync(mkdtempSync(join(tmpdir(), 'pc-dsh-scope-')))
    try {
      const request = vi.fn().mockResolvedValue({ value: { scope_id: 'scp_00000000000000000000000000' } })
      const client = { request } as never

      await expect(resolveScopeId(client, dir, 'explicit-scope')).resolves.toBe(
        'scp_00000000000000000000000000',
      )
      const [operation, input] = request.mock.calls[0]
      expect(operation).toBe('resolve_scope_binding')
      expect(input.explicit_scope_id).toBe('explicit-scope')
      expect(input.binding_keys).toHaveLength(2)
      expect(input.binding_keys[0]).toMatchObject({ integration: 'shared', kind: 'workspace' })
      expect(input.binding_keys[1]).toMatchObject({ integration: 'dsh', kind: 'workspace' })
      expect(input.binding_keys[0].external_id).not.toContain(dir)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  it('allows companion callers to refuse an implicit default Scope', async () => {
    const request = vi.fn().mockResolvedValue({ value: { scope_id: 'project' } })
    await resolveScopeId({ request } as never, '/workspace', undefined, undefined, false)
    expect(request.mock.calls[0][1].allow_default).toBe(false)
  })

  it('uses the Server default when cwd is absent', async () => {
    const request = vi.fn().mockResolvedValue({ value: { scope_id: 'default-scope' } })
    await expect(resolveScopeId({ request } as never, undefined)).resolves.toBe('default-scope')
    expect(request.mock.calls[0].slice(0, 2)).toEqual(['resolve_scope_binding', {
      explicit_scope_id: undefined,
      binding_keys: [],
    }])
  })

  it('resolves a linked worktree to its checkout binding until the worktree has its own', async () => {
    const { root, checkout, worktree } = gitLayout()
    try {
      const checkoutSub = join(checkout, 'sub')
      const worktreeSub = join(worktree, 'sub')
      const keyOf = (integration: string, id: string) => `${integration}:${id}`
      const bindings = new Map<string, string>([[keyOf('dsh', pathHash(checkoutSub)), 'checkout-scope']])
      const request = vi.fn(async (_operation: string, input: BindingInput) => ({
        value: {
          scope_id: input.binding_keys.map(key => bindings.get(keyOf(key.integration, key.external_id))).find(Boolean) ?? 'default',
        },
      }))
      const resolveIn = (cwd: string) => resolveScopeId({ request } as never, cwd)

      await expect(resolveIn(worktreeSub)).resolves.toBe('checkout-scope')
      expect(request.mock.calls[0]?.[1].binding_keys).toEqual([
        { integration: 'shared', kind: 'workspace', external_id: pathHash(worktree) },
        { integration: 'dsh', kind: 'workspace', external_id: pathHash(worktreeSub) },
        { integration: 'shared', kind: 'workspace', external_id: pathHash(checkout) },
        { integration: 'dsh', kind: 'workspace', external_id: pathHash(checkoutSub) },
      ])
      bindings.set(keyOf('dsh', pathHash(worktreeSub)), 'worktree-scope')
      await expect(resolveIn(worktreeSub)).resolves.toBe('worktree-scope')
      bindings.set(keyOf('shared', pathHash(worktree)), 'shared-worktree-scope')
      await expect(resolveIn(worktreeSub)).resolves.toBe('shared-worktree-scope')
      await expect(resolveIn(checkoutSub)).resolves.toBe('checkout-scope')
      expect(request.mock.calls.at(-1)?.[1].binding_keys).toHaveLength(2)
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })

    it('sends only its own key from a checkout whose Git directory is separate', async () => {
    const root = realpathSync(mkdtempSync(join(tmpdir(), 'pc-separate-')))
    try {
      const checkout = join(root, 'checkout')
      mkdirSync(join(root, 'store'))
      execFileSync('git', ['init', '-q', '--separate-git-dir', join(root, 'store', '.git'), checkout], {
        stdio: 'ignore',
      })
      const request = vi.fn().mockResolvedValue({ value: { scope_id: 'default' } })
      await resolveScopeId({ request } as never, checkout)
      expect(request.mock.calls[0]?.[1].binding_keys).toEqual([
        { integration: 'shared', kind: 'workspace', external_id: pathHash(checkout) },
        { integration: 'dsh', kind: 'workspace', external_id: pathHash(checkout) },
      ])
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })

  it('caches the shared workspace key across repeated routing formatting for the same cwd', () => {
    const root = realpathSync(mkdtempSync(join(tmpdir(), 'pc-dsh-git-cache-')))
    try {
      const checkout = join(root, 'checkout')
      const cachedSub = join(checkout, 'cached-sub')
      const uncachedSub = join(checkout, 'uncached-sub')
      execFileSync('git', ['init', '-q', checkout], { stdio: 'ignore' })
      mkdirSync(cachedSub)
      mkdirSync(uncachedSub)

      const first = formatScopeRouting('scope-a', cachedSub)
      expect(first).toContain(pathHash(checkout))

      rmSync(join(checkout, '.git'), { recursive: true, force: true })
      const second = formatScopeRouting('scope-b', cachedSub)
      const freshAfterRemoval = formatScopeRouting('scope-b', uncachedSub)
      expect(second).toContain(pathHash(checkout))
      expect(freshAfterRemoval).toContain(pathHash(uncachedSub))
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })

  it('refreshes the advertised workspace key when resolution detects a new Git root', async () => {
    const root = realpathSync(mkdtempSync(join(tmpdir(), 'pc-dsh-git-init-')))
    try {
      const project = join(root, 'project')
      const api = join(project, 'packages', 'api')
      mkdirSync(api, { recursive: true })
      const bindings = new Map<string, string>()
      const keyOf = (key: { integration: string; external_id: string }) => `${key.integration}:${key.external_id}`
      const request = vi.fn(async (_operation: string, input: BindingInput) => ({
        value: {
          scope_id: input.binding_keys.map(key => bindings.get(keyOf(key))).find(Boolean) ?? 'default',
        },
      }))

      await expect(resolveScopeId({ request } as never, api)).resolves.toBe('default')
      expect(formatScopeRouting('default', api)).toContain(pathHash(api))

      execFileSync('git', ['init', '-q', project], { stdio: 'ignore' })
      await expect(resolveScopeId({ request } as never, api)).resolves.toBe('default')
      const refreshed = formatScopeRouting('default', api)
      expect(refreshed).toContain(pathHash(project))
      expect(refreshed).not.toContain(pathHash(api))

      bindings.set(`shared:${pathHash(project)}`, 'project-scope')
      await expect(resolveScopeId({ request } as never, api)).resolves.toBe('project-scope')
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })
})
