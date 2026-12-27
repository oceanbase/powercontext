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
import { resolve } from 'node:path'
import type { PowerContextClient } from './client.ts'
import {
  SHARED_WORKSPACE_INTEGRATION,
  workspaceIdentity,
  workspaceLocations,
  workspaceLocationsSync,
} from './git-worktree.ts'

export const UNSCOPED_MESSAGE = 'PowerContext could not resolve the current Scope.'
const GIT_TIMEOUT_MS = 500
const SHARED_KEY_CACHE_LIMIT = 256
const sharedKeys = new Map<string, ScopeBindingKey | undefined>()

export type ScopeBindingKey = { integration: string; kind: string; external_id: string }

export function sessionCwd(cwd: string | undefined): string | undefined {
  const value = cwd?.trim()
  return value ? value : undefined
}

function cacheSharedWorkspaceKey(cwd: string, key: ScopeBindingKey | undefined): ScopeBindingKey | undefined {
  if (sharedKeys.has(cwd)) {
    sharedKeys.delete(cwd)
  } else if (sharedKeys.size >= SHARED_KEY_CACHE_LIMIT) {
    const oldest = sharedKeys.keys().next().value
    if (oldest !== undefined) sharedKeys.delete(oldest)
  }
  sharedKeys.set(cwd, key)
  return key
}

export function sharedWorkspaceBindingKey(cwd: string): ScopeBindingKey | undefined {
  if (!sharedKeys.has(cwd)) {
    const [sharedRoot = cwd] = workspaceLocationsSync(cwd, false, GIT_TIMEOUT_MS)[0] ?? [cwd]
    const externalId = workspaceIdentity(sharedRoot)
    return cacheSharedWorkspaceKey(
      cwd,
      externalId === undefined
        ? undefined
        : {
            integration: SHARED_WORKSPACE_INTEGRATION,
            kind: 'workspace',
            external_id: externalId,
          },
    )
  }
  return sharedKeys.get(cwd)
}

export function legacyWorkspaceBindingKey(cwd: string): ScopeBindingKey {
  return {
    integration: 'dsh',
    kind: 'workspace',
    external_id: createHash('sha256').update(resolve(cwd)).digest('hex'),
  }
}

/** Return the workspace keys that resolution tries in order, shared before legacy at both checkout levels. */
export async function workspaceBindingKeys(cwd: string): Promise<ScopeBindingKey[]> {
  const keys: ScopeBindingKey[] = []
  const locations = await workspaceLocations(cwd, false, GIT_TIMEOUT_MS)
  let ownSharedKey: ScopeBindingKey | undefined
  for (const [index, [sharedRoot = cwd, hostPath]] of locations.entries()) {
    const externalId = workspaceIdentity(sharedRoot)
    if (externalId !== undefined) {
      const sharedKey: ScopeBindingKey = {
        integration: SHARED_WORKSPACE_INTEGRATION,
        kind: 'workspace',
        external_id: externalId,
      }
      if (index === 0) ownSharedKey = sharedKey
      keys.push(sharedKey)
    }
    if (hostPath !== undefined) keys.push(legacyWorkspaceBindingKey(hostPath))
  }
  cacheSharedWorkspaceKey(cwd, ownSharedKey)
  return keys
}

export function formatScopeRouting(scopeId: string, cwd?: string): string {
  const workspace = sessionCwd(cwd)
  const bindingKey = workspace ? sharedWorkspaceBindingKey(workspace) : undefined
  return [
    'PowerContext host Scope routing is authoritative for this DSH session.',
    `Use exactly this scope_id for every mcp__powercontext__ operation that accepts one: ${JSON.stringify(scopeId)}.`,
    bindingKey
      ? `The workspace binding key already used by the host is ${JSON.stringify(bindingKey)}.`
      : 'No workspace binding key is available for this session.',
    'Do not call mcp__powercontext__resolve_scope_binding with allow_default=true to select another Scope.',
    'If this routing metadata is unavailable, report the Scope as unavailable instead of guessing an identifier.',
  ].join('\n')
}

export async function resolveScopeId(
  client: PowerContextClient,
  cwd: string | undefined,
  configuredScopeId?: string,
  signal?: AbortSignal,
  allowDefault = true,
): Promise<string | undefined> {
  const workspace = sessionCwd(cwd)
  const response = await client.request('resolve_scope_binding', {
    explicit_scope_id: configuredScopeId,
    ...(allowDefault ? {} : { allow_default: false }),
    binding_keys: workspace ? await workspaceBindingKeys(workspace) : [],
  }, signal)
  const value = response.value
  const scopeId = value && typeof value === 'object' ? (value as { scope_id?: unknown }).scope_id : undefined
  return typeof scopeId === 'string' && scopeId.trim() ? scopeId : undefined
}
