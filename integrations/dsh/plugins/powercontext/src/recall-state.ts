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

import { createHash, randomUUID } from 'node:crypto'
import { lstatSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { isAbsolute, join } from 'node:path'

const MAX_TRACKED_SESSIONS = 1024
const STATE_DIR_ENV = 'POWERCONTEXT_DSH_STATE_DIR'

function resolveStateRoot(env: NodeJS.ProcessEnv, explicitDir?: string): string | undefined {
  const configured = explicitDir?.trim() || env[STATE_DIR_ENV]?.trim()
  if (!configured) return undefined
  const expanded = configured === '~'
    ? homedir()
    : configured.startsWith('~/') || configured.startsWith('~\\')
      ? join(homedir(), configured.slice(2))
      : configured
  return isAbsolute(expanded) ? expanded : undefined
}

function recallFilePath(root: string, sessionId: string): string {
  const digest = createHash('sha256').update(sessionId.trim()).digest('hex')
  return join(root, 'powercontext-bootstrap', `${digest}.recall.json`)
}

function readPersistedScope(path: string): string | undefined {
  try {
    const stats = lstatSync(path)
    if (stats.isSymbolicLink() || !stats.isFile()) return undefined
    const parsed = JSON.parse(readFileSync(path, 'utf8')) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return undefined
    const record = parsed as Record<string, unknown>
    const keys = Object.keys(record)
    if (keys.length !== 2 || !keys.includes('version') || !keys.includes('scope_id')) return undefined
    if (record.version !== 1 || typeof record.scope_id !== 'string') return undefined
    const scopeId = record.scope_id.trim()
    if (!scopeId || scopeId.length > 256) return undefined
    return scopeId
  } catch {
    return undefined
  }
}

function writePersistedScope(path: string, scopeId: string): void {
  const directory = join(path, '..')
  mkdirSync(directory, { recursive: true, mode: 0o700 })
  if (lstatSync(directory).isSymbolicLink()) return
  const temporary = join(directory, `.recall.${randomUUID()}.tmp`)
  const payload = JSON.stringify({ version: 1, scope_id: scopeId })
  try {
    writeFileSync(temporary, payload, { encoding: 'utf8', mode: 0o600, flag: 'wx' })
    renameSync(temporary, path)
  } finally {
    try { unlinkSync(temporary) } catch { /* already moved or absent */ }
  }
}

/**
 * Tracks per-session one-shot recall state for `promptRecallMode: 'once'`.
 *
 * Keeps a bounded in-memory LRU map for the running plugin and optionally mirrors the
 * `powercontext-bootstrap/<sha256(sessionId)>.recall.json` layout used by
 * `powercontext_integration_lifecycle.bootstrap_state` when `POWERCONTEXT_DSH_STATE_DIR`
 * (or an explicit directory) is configured. Filesystem errors fail open.
 */
export class SessionRecallState {
  private readonly recalled = new Map<string, string>()
  private readonly stateRoot: string | undefined

  constructor(env: NodeJS.ProcessEnv = process.env, stateDir?: string) {
    this.stateRoot = resolveStateRoot(env, stateDir)
  }

  hasRecalled(sessionId: string, scopeId: string): boolean {
    const key = sessionId.trim()
    if (!key) return false
    const cached = this.recalled.get(key)
    if (cached !== undefined) return cached === scopeId
    if (!this.stateRoot) return false
    const persisted = readPersistedScope(recallFilePath(this.stateRoot, key))
    if (persisted !== undefined) this.remember(key, persisted)
    return persisted === scopeId
  }

  markRecalled(sessionId: string, scopeId: string): void {
    const key = sessionId.trim()
    if (!key) return
    this.remember(key, scopeId)
    if (!this.stateRoot) return
    try {
      writePersistedScope(recallFilePath(this.stateRoot, key), scopeId)
    } catch {
      // Persistence is best-effort; the in-memory record still prevents duplicate recalls in-process.
    }
  }

  clear(sessionId: string): void {
    const key = sessionId.trim()
    if (!key) return
    this.recalled.delete(key)
    if (!this.stateRoot) return
    try {
      const path = recallFilePath(this.stateRoot, key)
      if (!lstatSync(path).isSymbolicLink()) unlinkSync(path)
    } catch {
      // Absent or inaccessible file needs no further action.
    }
  }

  private remember(key: string, scopeId: string): void {
    this.recalled.delete(key)
    this.recalled.set(key, scopeId)
    if (this.recalled.size > MAX_TRACKED_SESSIONS) {
      this.recalled.delete(this.recalled.keys().next().value as string)
    }
  }
}
