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

import { createHash } from 'node:crypto'
import { realpathSync } from 'node:fs'
import { resolve } from 'node:path'
import {
  SHARED_WORKSPACE_INTEGRATION,
  workspaceIdentity,
  workspaceLocationsSync,
} from './git-worktree.mjs'
import { nonempty } from './settings.mjs'
import { request } from './transport.mjs'

export function sha256(value) {
  return createHash('sha256').update(value).digest('hex')
}

export function isScopeId(value) {
  // Scope IDs are opaque; the built-in contract counts Unicode characters and rejects blank values.
  return typeof value === 'string' && [...value].length <= 256 && /[^\p{White_Space}\u001c-\u001f]/u.test(value)
}

export function sessionIdentity(input) {
  const ids = [input.sessionId, input.session_id, process.env.ZCODE_SESSION_ID].map(nonempty).filter(Boolean)
  if (new Set(ids).size > 1) throw new Error('session_conflict')
  const id = ids[0]
  if (id && (id.length > 256 || /[\r\n\0]/u.test(id))) throw new Error('invalid_session')
  return id
}

function realPath(path) {
  if (!path) return undefined
  try { return realpathSync(path) } catch { return undefined }
}

// ZCode's own workspace keys keep their pre-RFC derivation byte for byte: Git discovery from `path.resolve(cwd)`, the
// top level as a real path (or that directory outside Git), then a linked worktree's main checkout root. Shared keys
// follow the raw cwd as on the other hosts, so after a symbolic link and `..` the two can name different checkouts.
function legacyWorkspaces(directory, locations = workspaceLocationsSync(directory, true, 500)) {
  const [root, main] = locations.flatMap(([, hostPath]) => hostPath === undefined ? [] : [hostPath])
  const own = realPath(root) ?? realPath(directory) ?? directory
  return main === undefined ? [own] : [own, main]
}

// Binding writes the shared key; clearing removes both the shared key and ZCode's legacy key.
export function workspaceKey(cwd) {
  const [sharedRoot = cwd] = workspaceLocationsSync(cwd, true, 500)[0] ?? [cwd]
  const externalId = workspaceIdentity(sharedRoot)
  if (externalId === undefined) throw new Error('invalid_arguments')
  return { integration: SHARED_WORKSPACE_INTEGRATION, kind: 'workspace', external_id: externalId }
}

export function legacyWorkspaceKey(cwd) {
  return { integration: 'zcode', kind: 'workspace', external_id: sha256(legacyWorkspaces(resolve(cwd))[0]) }
}

export function bindingKeys(input, settings) {
  if (settings.remoteWorkspace) return []
  const keys = []
  const sessionId = sessionIdentity(input)
  if (sessionId) keys.push({ integration: 'zcode', kind: 'session', external_id: sessionId })
  if (nonempty(input.cwd)) {
    const directory = resolve(input.cwd)
    const locations = workspaceLocationsSync(input.cwd, true, 500)
    // The two discoveries can only differ when path.resolve changes the cwd.
    const legacy = legacyWorkspaces(directory, directory === input.cwd ? locations : undefined)
    // Each checkout level tries the shared key before ZCode's own.
    for (let index = 0; index < Math.max(locations.length, legacy.length); index += 1) {
      const externalId = index < locations.length ? workspaceIdentity(locations[index][0] ?? input.cwd) : undefined
      if (externalId !== undefined) {
        keys.push({ integration: SHARED_WORKSPACE_INTEGRATION, kind: 'workspace', external_id: externalId })
      }
      if (index < legacy.length) keys.push({ integration: 'zcode', kind: 'workspace', external_id: sha256(legacy[index]) })
    }
  }
  return keys
}

export async function resolveScope(input, settings, budgetSignal, keys = bindingKeys(input, settings)) {
  if (settings.remoteWorkspace && !settings.explicitScopeId) throw new Error('scope_unresolved')
  const result = await request(settings, 'POST', '/v1/scope-bindings/resolve', {
    explicit_scope_id: settings.explicitScopeId ?? null, binding_keys: keys,
  }, budgetSignal)
  const scopeId = result.body.scope_id
  if (result.status !== 200 || !isScopeId(scopeId)) throw new Error('scope_unresolved')
  return { scopeId, keys }
}
