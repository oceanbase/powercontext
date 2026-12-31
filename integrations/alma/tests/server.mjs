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
import { readFileSync } from 'node:fs'
import { host } from './host.mjs'

const { activate } = process.argv[2] === 'bundle' ? await import('../dist/powercontext/main.mjs') : await import('../src/main.ts')
const { url, token, scope } = JSON.parse(readFileSync(0, 'utf8'))
const { send, reply, commands, context, thread, threadView, plugin } = host(activate, { serverUrl: url, useBearer: true })
const request = globalThis.fetch
globalThis.fetch = (target, init) => {
  if (new URL(target).pathname === '/api/settings') return Promise.resolve(Response.json({}))
  if (new URL(target).pathname.startsWith('/api/threads/')) return Promise.resolve(threadView(target))
  return request(target, init)
}
context.ui.showInputBox = async () => token
await commands.get('token')()
for (let i = 0; i < 2; i++) {
  const output = await send()
  assert.match(output.parts.at(-1).text, /Almaprobe uses cyan/)
  await reply()
  assert.deepEqual(await commands.get('status')(), {
    threadId: thread.id, scope, recall: 'prepared', prompt: 'accepted', reply: 'accepted',
  })
}
thread.id = 'missing'
assert.deepEqual(await send(), {})
assert.equal((await commands.get('status')()).scope, 'scope_not_found')
plugin.dispose()
