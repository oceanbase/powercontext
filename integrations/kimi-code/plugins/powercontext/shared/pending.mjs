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
import { lstat, mkdir, opendir, rename, rmdir, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { directory, identity } from './observations.mjs'
import { authorization, Failure, isScopeId, request, resolveScope } from './runtime.mjs'

const hash = value => createHash('sha256').update(value).digest('hex')
const PENDING = /^([a-f0-9]{64})-([1-9][0-9]{0,15})\.(receipt|unknown)$/u

function owner(input, settings) {
  if (!input.session_id) throw new Failure('invalid_session')
  return pendingDirectory(identity(input, settings), settings)
}

function pendingDirectory({ session, workspace }, settings) {
  // Changing profiles or toggling recall must not bypass a paused write.
  const key = hash(JSON.stringify([settings.serverUrl, workspace, session]))
  return join(directory(), '..', 'pending', 'v1-' + key)
}

async function scan(root) {
  const records = [], unknown = new Map()
  let scanned = 0
  try {
    for await (const entry of await opendir(root)) {
      if (++scanned > 512) throw new Failure('pending_capacity_exceeded')
      const match = PENDING.exec(entry.name)
      if (!match) continue
      const position = Number(match[2])
      if (!entry.isFile() || !Number.isSafeInteger(position)) throw new Failure('invalid_pending')
      const key = match[1]
      const path = join(root, entry.name)
      if (match[3] === 'receipt') records.push({ key, position, path })
      else {
        if (unknown.has(key)) throw new Failure('invalid_pending')
        unknown.set(key, { position, path })
      }
    }
  } catch (error) { if (error.code !== 'ENOENT') throw error }
  return { records, unknown }
}

// Called only after the Server confirms acceptance and echoes the submitted Source ID.
export async function trackReceipt(input, settings, scopeId, position) {
  const root = owner(input, settings)
  if ((await scan(root)).records.length >= 256) throw new Failure('pending_capacity_exceeded')
  const path = join(root, hash(scopeId) + '-' + position + '.receipt')
  for (let attempt = 0; attempt < 2; attempt++) {
    await mkdir(root, { recursive: true, mode: 0o700 })
    try { return await writeFile(path, '', { flag: 'wx', mode: 0o600 }) }
    catch (error) {
      if (error.code === 'EEXIST') return
      // A concurrent Stop may have removed the empty directory.
      if (error.code !== 'ENOENT' || attempt) throw error
    }
  }
}

async function claim(root, key) {
  const path = join(root, key + '.pause')
  try {
    // The exclusive marker survives cancellation and process death during the request.
    await writeFile(path, '', { flag: 'wx', mode: 0o600 })
    return path
  } catch (error) {
    if (error.code !== 'EEXIST' && error.code !== 'ENOENT') throw error
  }
}

async function confirmedCursor(settings, scopeId, signal) {
  const path = '/v1/scopes/' + encodeURIComponent(scopeId) + '/processing-status?family=memory'
  const { status, value } = await request(settings, 'GET', path, undefined, signal)
  const progress = value.progress
  if (status !== 200 || value.scope_id !== scopeId || value.family !== 'memory' ||
      value.source_consumption_applicable !== true || !Number.isSafeInteger(progress?.source_cursor) ||
      !Number.isSafeInteger(progress.source_head) || progress.source_cursor < 0 ||
      progress.source_cursor > progress.source_head) throw new Failure('invalid_response', status)
  return progress.source_cursor
}

async function retire(records, cursor) {
  for (const record of records) {
    if (record.position <= cursor) await unlink(record.path)
  }
}

export async function flushBoundary(input, settings, signal) {
  if (!settings.boundaryFlush || !input.session_id) return
  const root = owner(input, settings)
  const { records: pending } = await scan(root)
  if (!pending.length) return
  settings.authorization = authorization(settings.useToken)
  const scopeId = await resolveScope(settings, signal, input)
  const key = hash(scopeId)
  if (!pending.some(record => record.key === key)) return
  signal.throwIfAborted()
  const pause = await claim(root, key)
  if (!pause) return
  // A concurrent Stop may have completed between our first scan and acquiring the claim.
  let cursor, eligible
  try {
    const { records, unknown } = await scan(root)
    eligible = records.filter(record => record.key === key)
    const previous = unknown.get(key)
    if (previous) {
      // Keep the claim through reconciliation so another Stop cannot release a newer pause.
      const covered = await confirmedCursor(settings, scopeId, signal)
      if (covered < previous.position) {
        await unlink(pause)
        return
      }
      await unlink(previous.path)
      await retire(eligible, covered)
      eligible = eligible.filter(record => record.position > covered)
    }
  } catch (error) {
    await unlink(pause)
    throw error
  }
  if (!eligible.length || signal.aborted) {
    await unlink(pause)
    return
  }
  try {
    const { status, value } = await request(settings, 'POST', '/v1/memory/flush', { scope_id: scopeId }, signal)
    if (status !== 200 || !['idle', 'processed'].includes(value.status) ||
        !['previous_cursor', 'current_cursor', 'high_watermark', 'processed_source_count']
          .every(name => Number.isSafeInteger(value[name]) && value[name] >= 0) ||
        value.previous_cursor > value.current_cursor || value.current_cursor > value.high_watermark) {
      throw new Failure('invalid_response', status, true)
    }
    cursor = value.current_cursor
  } catch (error) {
    if (error instanceof Failure && (!error.requestSent || [400, 401, 403, 404, 422].includes(error.httpStatus))) {
      await unlink(pause)
      throw error
    }
    // Publish the exact pre-request boundary atomically as we relinquish the exclusive claim.
    // A crash before the rename leaves the original manual-only pause in place.
    const target = Math.max(...eligible.map(record => record.position))
    await rename(pause, join(root, key + '-' + target + '.unknown'))
    throw new Failure('unknown_flush_paused', error.httpStatus)
  }
  await retire(eligible, cursor)
  await unlink(pause)
  try { await rmdir(root) }
  catch (error) { if (!['ENOENT', 'ENOTEMPTY', 'EEXIST'].includes(error.code)) throw error }
}

async function markerInfo(path) {
  try {
    const info = await lstat(path)
    if (!info.isFile() || info.size !== 0) throw new Failure('invalid_pending')
    return info
  } catch (error) { if (error.code !== 'ENOENT') throw error }
}

export async function pendingStatus(selection, settings, scopeId, resume = false) {
  if (!isScopeId(scopeId)) throw new Failure('invalid_arguments')
  const root = pendingDirectory(selection, settings)
  const key = hash(scopeId)
  const state = await scan(root)
  const records = state.records.filter(record => record.key === key)
  const previous = state.unknown.get(key)
  const pause = join(root, key + '.pause')
  const active = await markerInfo(pause)
  const info = active ?? (previous && await markerInfo(previous.path))
  if (info && resume) {
    // A killed Stop can leave a claim with or without a previous unknown outcome.
    if (Date.now() - info.mtimeMs < 5000) throw new Failure('claim_busy')
    const lock = active ? pause : await claim(root, key)
    if (!lock) throw new Failure('claim_busy')
    try { if (previous) await unlink(previous.path) }
    finally { await unlink(lock) }
  }
  return { schema: 'powercontext.kimi-code.pending-status.v1', receipt_count: records.length,
    target_position: records.length ? Math.max(...records.map(record => record.position)) : null,
    flush_paused: Boolean(info && !resume), retry_authorized: Boolean(info && resume) }
}
