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
import { lstat, mkdir, opendir, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { directory, identity } from './observations.mjs'

const TTL_MS = 24 * 60 * 60 * 1000
const root = () => join(directory(), '..', 'restore')

function marker(input, settings) {
  // Disabling recall also cancels a pending restore for this configuration.
  const key = identity(input, { ...settings, promptRecall: true })
  return join(root(), createHash('sha256').update(JSON.stringify(key)).digest('hex') + '.once')
}

async function remove(path) {
  try { await unlink(path) } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return false
  }
  return true
}

export async function markRestore(input, settings) {
  if (!input.session_id) return
  const path = marker(input, settings)
  if (!settings.promptRecall || ['startup', 'clear'].includes(input.source)) {
    await remove(path)
    return
  }
  if (input.hook_event_name === 'SessionStart' && input.source !== 'resume') return
  await mkdir(root(), { recursive: true, mode: 0o700 })
  // Bound abandoned sessions without ever reading a transcript or storing context.
  let count = 0, retained = 0
  for await (const entry of await opendir(root())) {
    if (++count > 256) throw new Error()
    retained++
    if (entry.isFile() && /^[a-f0-9]{64}\.once$/u.test(entry.name)) {
      const file = join(root(), entry.name)
      try {
        if ((file === path || Date.now() - (await lstat(file)).mtimeMs > TTL_MS) && await remove(file)) retained--
      } catch (error) { if (error.code !== 'ENOENT') throw error }
    }
  }
  if (retained >= 128) throw new Error()
  try { await writeFile(path, '', { flag: 'wx', mode: 0o600 }) }
  catch (error) { if (error.code !== 'EEXIST') throw error }
}

export async function consumeRestore(input, settings) {
  if (!input.session_id) return false
  const file = marker(input, settings)
  let info
  try { info = await lstat(file) }
  catch (error) { if (error.code === 'ENOENT') return false; throw error }
  // Only the successful unlink may initiate a second prepare for this session.
  return info.isFile() && info.size === 0 && await remove(file) && Date.now() - info.mtimeMs <= TTL_MS
}
