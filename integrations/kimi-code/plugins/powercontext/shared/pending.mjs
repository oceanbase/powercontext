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
import { lstat, mkdir, opendir, rmdir, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { directory, identity } from './observations.mjs'
import { authorization, Failure, isScopeId, request, resolveScope } from './runtime.mjs'

const hash = value => createHash('sha256').update(value).digest('hex')
const RECEIPT = /^([a-f0-9]{64})-([1-9][0-9]{0,15})\.receipt$/u

function owner(input, settings) {
  if (!input.session_id) throw new Failure('invalid_session')
  const { session, workspace } = identity(input, settings)
  // Changing profiles or toggling recall must not bypass a paused write.
  const key = hash(JSON.stringify([settings.serverUrl, workspace, session]))
  return join(directory(), '..', 'pending', 'v1-' + key)
}

async function receipts(root) {
  const result = []
  let scanned = 0
  try {
    for await (const entry of await opendir(root)) {
      if (++scanned > 512) throw new Failure('pending_capacity_exceeded')
      const match = RECEIPT.exec(entry.name)
      if (!match) continue
      const position = Number(match[2])
      if (!entry.isFile() || !Number.isSafeInteger(position)) throw new Failure('invalid_pending')
      result.push({ key: match[1], position, path: join(root, entry.name) })
    }
  } catch (error) { if (error.code !== 'ENOENT') throw error }
  return result
}

// Called only after the Server confirms acceptance and echoes the submitted Source ID.
export async function trackReceipt(input, settings, scopeId, position) {
  const root = owner(input, settings)
  if ((await receipts(root)).length >= 256) throw new Failure('pending_capacity_exceeded')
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

export async function flushBoundary(input, settings, signal) {
  if (!settings.boundaryFlush || !input.session_id) return
  const root = owner(input, settings)
  const pending = await receipts(root)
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
    eligible = (await receipts(root)).filter(record => record.key === key)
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
    throw new Failure('unknown_flush_paused', error.httpStatus)
  }
  for (const record of eligible) {
    if (record.position <= cursor) await unlink(record.path)
  }
  await unlink(pause)
  try { await rmdir(root) }
  catch (error) { if (!['ENOENT', 'ENOTEMPTY', 'EEXIST'].includes(error.code)) throw error }
}

export async function pendingStatus(input, settings, scopeId, resume) {
  if (!isScopeId(scopeId)) throw new Failure('invalid_arguments')
  const root = owner(input, settings)
  const key = hash(scopeId)
  const records = (await receipts(root)).filter(record => record.key === key)
  const pause = join(root, key + '.pause')
  let info
  try { info = await lstat(pause) }
  catch (error) { if (error.code !== 'ENOENT') throw error }
  if (info && (!info.isFile() || info.size !== 0)) throw new Failure('invalid_pending')
  if (info && resume) {
    // Allow the Stop process to finish before authorizing another attempt.
    if (Date.now() - info.mtimeMs < 5000) throw new Failure('claim_busy')
    await unlink(pause)
  }
  return { schema: 'powercontext.kimi-code.pending-status.v1', receipt_count: records.length,
    target_position: records.length ? Math.max(...records.map(record => record.position)) : null,
    flush_paused: Boolean(info && !resume), retry_authorized: Boolean(info && resume) }
}
