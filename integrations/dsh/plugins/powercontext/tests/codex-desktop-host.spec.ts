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

import { mkdtemp, rm } from 'node:fs/promises'
import { createServer, type RequestListener } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createHostConnectionResolvers, registerHandoffBridge } from '../src/handoff/host.ts'
import type { SourceBoundary, VerifiedPreflight } from '../src/handoff/contracts.ts'

const home = vi.hoisted(() => ({ path: '' }))
vi.mock('node:os', async importOriginal => ({
  ...await importOriginal<typeof import('node:os')>(), homedir: () => home.path, userInfo: () => ({ homedir: home.path }),
}))

const hosts: Array<() => Promise<void>> = []

beforeEach(async () => { vi.stubEnv('CODEX_HOME', undefined); home.path = await mkdtemp(join(tmpdir(), 'dsh-codex-host-')) })
afterEach(async () => {
  vi.unstubAllEnvs()
  try {
    for (const stop of hosts.splice(0).reverse()) await stop()
  } finally { await rm(home.path, { recursive: true, force: true }) }
})

async function startHost() {
  const disposals: Array<() => unknown> = []
  const routes = new Map<string, RequestListener>()
  const host = {
    get: (key: string) => {
      if (key === 'profileContext') return { home: home.path, name: 'web' }
      if (key === 'launchEnvironment') return { getFrom: () => ({ value: '' }) }
    },
    connection: { requestRejection: (request: Parameters<RequestListener>[0]) => request.headers['x-owner'] ? undefined : 401 },
    webServer: { host: '127.0.0.1', register(route: { path: string; kind: string; handler: RequestListener }) {
      if (route.kind === 'prefix') routes.set(route.path, route.handler)
      return () => { routes.delete(route.path) }
    } },
    effect: (register: () => () => unknown) => { disposals.push(register()) },
  }
  const ctx = { inject: (_names: string[], plugin: (ctx: typeof host) => void) => plugin(host) }
  registerHandoffBridge(ctx as never, { config: { baseUrl: 'http://127.0.0.1:1', ownerLocal: true } } as never)
  const server = createServer((req, res) => {
    const collection = req.url?.split('/').slice(0, 3).join('/')
    const handle = collection && routes.get(collection)
    if (handle) handle(req, res)
    else { res.writeHead(404); res.end() }
  })
  const address = await new Promise<number>(resolve => server.listen(0, '127.0.0.1', () => {
    resolve((server.address() as { port: number }).port)
  }))
  const stop = async () => {
    await new Promise<void>(resolve => server.close(() => resolve()))
    for (const dispose of disposals.reverse()) await dispose()
  }
  hosts.push(stop)
  const request = (path: string, authenticated = true) => fetch(`http://127.0.0.1:${address}/powercontext${path}`,
    { headers: authenticated ? { 'x-owner': 'yes' } : {} })
  return { request, async close() {
    hosts.splice(hosts.indexOf(stop), 1)
    await stop()
  } }
}

const diagnosePath = '/targets/codex-desktop/diagnose'
const deliveryPath = '/deliveries/missing?sessionId=session'

it('ships the default target catalog and diagnostics through the owner-local Host', async () => {
  const { request } = await startHost()
  expect((await request(diagnosePath, false)).status).toBe(401)
  const response = await request('/targets')
  expect(response.status).toBe(200)
  const catalog = await response.json() as { targets: Array<{ targetId: string }> }
  const availability = process.platform === 'darwin' ? 'requires_preflight' : 'unavailable'
  for (const targetId of ['codex-desktop', 'claude-code-cli']) {
    expect(catalog.targets.find(target => target.targetId === targetId)).toMatchObject({ diagnostics: 'available', availability })
  }
  expect(catalog.targets.find(target => target.targetId === 'claude-desktop')).toMatchObject({
    diagnostics: 'available', qualification: null, availability: 'unavailable', action: 'manual_setup_or_export',
  })
  const detection = await request(diagnosePath)
  expect(detection.status).toBe(200)
  expect(await detection.json()).toMatchObject({ targetId: 'codex-desktop',
    state: process.platform === 'darwin' ? expect.stringMatching(/^(present|unqualified|missing|unknown|unsupported)$/) : 'unsupported' })
}, 30_000)

it.skipIf(process.platform !== 'darwin')('initializes delivery services and releases the macOS writer lease on Host disposal', async () => {
  const { request: reader } = await startHost()
  const writer = await startHost()
  expect((await reader('/targets')).status).toBe(200)
  // Opening delivery services takes the real writer lease, even for a missing record.
  const opened = await writer.request(deliveryPath)
  expect(opened.status).toBe(404)
  expect(await opened.json()).toMatchObject({ code: 'not_found' })
  const blocked = await reader(deliveryPath)
  expect(blocked.status).toBe(503)
  expect(await blocked.json()).toMatchObject({ code: 'integration_unavailable' })
  expect((await reader('/targets')).status).toBe(200)
  expect((await reader(diagnosePath)).status).toBe(200)
  await writer.close()
  const recovered = await reader(deliveryPath)
  expect(recovered.status).toBe(404)
  expect(await recovered.json()).toMatchObject({ code: 'not_found' })
}, 30_000)

it('reads persisted receipts without probing inference readiness while retaining identity, auth, and Scope checks', async () => {
  const source: SourceBoundary = {
    sessionId: 'session-1',
    messageId: 'reply-1',
    throughSeq: 4,
    cwd: '/workspace/project',
    workspaceObservedAt: new Date(1000).toISOString(),
  }
  const context = { ownerId: 'local-owner:1', signal: new AbortController().signal }
  let readinessStatus: 'ready' | 'degraded' = 'ready'
  let serverId = 'server-alpha'
  let scopeId = 'scope-alpha'
  let principalId = 'user-1'
  let authHeader: string | undefined = 'Bearer token-1'
  let identityError: Error | undefined
  const requested: string[] = []
  const runtime = {
    get config() {
      return {
        baseUrl: 'http://127.0.0.1:8080',
        authorization: authHeader,
        allowInsecureHttp: true,
        scopeId: undefined,
      }
    },
    client: {
      request: vi.fn(async (id: string) => {
        requested.push(id)
        if (id === 'get_connection_identity') {
          if (identityError) throw identityError
          return {
            kind: 'json',
            value: {
              server_id: serverId,
              authentication: 'authenticated',
              access_mode: 'enforced',
              principal: { type: 'user', id: principalId },
            },
          }
        }
        if (id === 'get_readiness') {
          return {
            kind: 'json',
            value: {
              status: readinessStatus,
              checks: { database: 'ready', 'inference.generation': readinessStatus === 'ready' ? 'ready' : 'unavailable' },
            },
          }
        }
        if (id === 'get_capabilities') {
          return { kind: 'json', value: { source_types: ['content'] } }
        }
        throw new Error(`unexpected RPC ${id}`)
      }),
    },
    resolveScope: vi.fn(async () => scopeId),
  }
  const host = { get: () => undefined }
  const resolvers = createHostConnectionResolvers(host, runtime as never, Buffer.alloc(32, 7), () => {})

  for (const invalid of ['', '   ', '😀'.repeat(257)]) {
    runtime.resolveScope.mockResolvedValueOnce(invalid)
    await expect(resolvers.sourceConnection(context, source)).rejects.toMatchObject({ code: 'integration_unavailable' })
  }
  const live = await resolvers.sourceConnection(context, source)
  const binding: VerifiedPreflight = {
    preflightId: 'preflight-1',
    revision: 1,
    targetId: 'claude-code-cli',
    targetVersion: '2.1.323',
    adapterVersion: '1',
    effectiveCwd: source.cwd,
    serverIdentity: live.serverIdentity,
    scopeId: live.scopeId,
    connectionRef: live.connectionRef,
    connectionGeneration: live.connectionGeneration,
    source,
  }

  // Model outage degrades Server readiness: preflight/prepare rejects, but receipt reads still succeed.
  readinessStatus = 'degraded'
  await expect(resolvers.sourceConnection(context, source)).rejects.toMatchObject({ code: 'integration_unavailable' })

  requested.length = 0
  const receiptConnection = await resolvers.resolveReceiptConnection(context, binding)
  expect(receiptConnection).toEqual({ client: runtime.client, accessMode: 'enforced' })
  expect(requested).not.toContain('get_readiness')
  expect(requested).toEqual(expect.arrayContaining(['get_connection_identity', 'get_capabilities']))

  // Server identity, Scope, and authentication/principal changes must still invalidate receipt reads.
  serverId = 'server-beta'
  await expect(resolvers.resolveReceiptConnection(context, binding)).rejects.toMatchObject({ code: 'binding_mismatch' })
  serverId = 'server-alpha'

  scopeId = 'scope-beta'
  await expect(resolvers.resolveReceiptConnection(context, binding)).rejects.toMatchObject({ code: 'binding_mismatch' })
  scopeId = 'scope-alpha'

  principalId = 'user-2'
  await expect(resolvers.resolveReceiptConnection(context, binding)).rejects.toMatchObject({ code: 'binding_mismatch' })
  principalId = 'user-1'

  authHeader = 'Bearer token-rotated'
  const rotatedResolvers = createHostConnectionResolvers(host, runtime as never, Buffer.alloc(32, 7), () => {})
  await expect(rotatedResolvers.resolveReceiptConnection(context, binding)).rejects.toMatchObject({ code: 'binding_mismatch' })
  authHeader = 'Bearer token-1'

  identityError = new Error('401 Unauthorized')
  await expect(resolvers.resolveReceiptConnection(context, binding)).rejects.toThrow('401 Unauthorized')
})
