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
import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolveConfig } from '../src/config.ts'
import { registerHandoffBridge } from '../src/handoff/host.ts'
import type { PluginRuntime } from '../src/invoke.ts'
import { registerStatusBridge } from '../src/status-bridge.ts'
import { registerUpdateBridge } from '../src/update-bridge.ts'
import { UPDATE_ACTION_HEADER } from '../src/update-contract.ts'

type Peer = { principal?: { kind: string } }
type Handler = (req: IncomingMessage, res: ServerResponse, peer?: Peer) => void | Promise<void>
const owner = { principal: { kind: 'owner' } }
const delegated = { principal: { kind: 'delegated' } }
const routes = ['status', 'dashboard', 'targets', 'updates']
const cleanup: Array<() => unknown> = []
afterEach(async () => {
  for (const dispose of cleanup.splice(0).reverse()) await dispose()
  vi.unstubAllGlobals()
})

async function host(options: {
  root?: 'legacy' | 'missing'
  profileMissing?: boolean
  ownerLocal?: boolean
  connection?: object
} = {}) {
  const handlers = new Map<string, Handler>()
  const manager = { listVersions: vi.fn(), updateBundle: vi.fn(), listBundles: vi.fn(() => []) }
  const root = { get: (name: string) => name === 'pluginManager' ? manager : undefined }
  const rootKey = Symbol('application root')
  class CurrentContext {
    static readonly root = rootKey
    readonly [rootKey] = options.root === 'missing' ? undefined : root
  }
  const services: Record<string, unknown> = {
    profileContext: options.profileMissing ? undefined : { name: 'web', home: process.cwd() },
    launchEnvironment: { getFrom: () => ({ value: '' }) },
    // An ambient service must not confer update authority without a managed root and profile.
    pluginManager: options.root === 'missing' || options.profileMissing ? manager : undefined,
  }
  const scope = Object.assign(options.root === 'legacy' ? { root } : new CurrentContext(), {
    get: (name: string) => services[name],
    connection: options.connection ?? { admit: () => { throw new Error('Use the WebServer peer') } },
    webServer: {
      host: '127.0.0.1',
      register({ path, handler }: { path: string; handler: Handler }) {
        handlers.set(path, handler)
        return () => handlers.delete(path)
      },
    },
    effect: (start: () => () => unknown) => cleanup.push(start()),
  })
  const ctx = { inject: (_deps: string[], setup: (host: typeof scope) => void) => setup(scope) } as never
  const request = vi.fn(async () => ({ kind: 'json', status: 200, value: { package_version: '1.0.0' } }))
  const runtime = {
    config: resolveConfig({ ownerLocal: options.ownerLocal ?? true }, {}), client: { request },
  } as unknown as PluginRuntime
  registerStatusBridge(ctx, runtime)
  registerUpdateBridge(ctx, runtime)
  registerHandoffBridge(ctx, runtime, [])

  const localFetch = globalThis.fetch
  vi.stubGlobal('fetch', async () => Response.json([{
    tag_name: 'powercontext-v1.0.0', published_at: '2026-10-01T00:00:00Z', draft: false, prerelease: false,
  }]))
  const peers: Record<string, Peer | undefined> = { owner, delegated, unknown: {} }
  const server = createServer((req, res) => {
    const [identity, ...path] = (req.url ?? '').slice(1).split('/')
    req.url = '/' + path.join('/')
    const handle = handlers.get(req.url)
    if (!handle) return res.writeHead(404).end()
    Promise.resolve().then(() => handle(req, res, peers[identity])).catch(() => res.writeHead(500).end())
  })
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  cleanup.push(() => new Promise<void>(resolve => server.close(() => resolve())))
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('no listener address')
  const call = (path: string, identity = 'anonymous', action?: string) => {
    return localFetch(`http://127.0.0.1:${address.port}/${identity}/powercontext/${path}`,
      action ? { method: 'POST', headers: { [UPDATE_ACTION_HEADER]: action } } : {})
  }
  return { call, request, manager }
}

describe('DSH WebServer admission', () => {
  it('requires the server-supplied owner on current routes, independently of local deployment', async () => {
    const { call, request } = await host()
    for (const path of routes) {
      expect((await call(path)).status).toBe(401)
      expect((await call(path, 'unknown')).status).toBe(403)
      expect((await call(path, 'delegated')).status).toBe(403)
    }
    expect((await call('updates', 'delegated', 'check')).status).toBe(403)
    expect((await call('updates', 'delegated', 'install')).status).toBe(403)
    expect(request).not.toHaveBeenCalled()
    for (const path of routes) expect((await call(path, 'owner')).status).toBe(200)
    expect((await call('updates', 'owner', 'install')).status).toBe(409)
  })

  it('still requires explicit local Web configuration for an authenticated owner', async () => {
    const { call } = await host({ ownerLocal: false })
    for (const path of routes) expect((await call(path, 'owner')).status).toBe(403)
  })

  it('honors legacy rejection even when an owner peer is supplied', async () => {
    const denied = await host({ connection: { requestRejection: () => 401 } })
    for (const path of routes) expect((await denied.call(path, 'owner')).status).toBe(401)
  })

  it('checks legacy admission even without a WebServer peer', async () => {
    const { call } = await host({ root: 'legacy', connection: {
      requestRejection: () => undefined, admit: () => ({ peer: delegated }),
    } })
    for (const path of routes) expect((await call(path)).status).toBe(403)
  })

  it('keeps owner-only legacy browser auth for reads and never uses it alone for an update install', async () => {
    const { call } = await host({ root: 'legacy', connection: { requestRejection: () => undefined } })
    for (const path of routes) {
      expect((await call(path)).status).toBe(200)
      expect((await call(path, 'delegated')).status).toBe(403)
    }
    expect((await call('updates', undefined, 'install')).status).toBe(403)
  })

  it.each([
    ['current root', {}, true],
    ['legacy root', { root: 'legacy' }, true],
    ['missing root', { root: 'missing' }, false],
    ['missing profile', { profileMissing: true }, false],
  ] as const)('restricts native update discovery with %s', async (_label, options, available) => {
    const { call, manager } = await host(options)
    for (const path of routes) {
      expect((await call(path)).status).toBe(401)
      expect((await call(path, 'delegated')).status).toBe(403)
    }
    expect((await call('updates', 'delegated', 'check')).status).toBe(403)
    expect((await call('updates', 'owner', 'check')).status).toBe(202)
    await vi.waitFor(async () => expect(await (await call('updates', 'owner')).json()).toMatchObject({ phase: 'manual' }))
    expect(manager.listBundles.mock.calls.length > 0).toBe(available)
    expect(manager.updateBundle).not.toHaveBeenCalled()
  })
})
