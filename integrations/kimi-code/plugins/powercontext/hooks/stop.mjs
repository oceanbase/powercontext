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

import { flushBoundary } from '../shared/pending.mjs'
import { diagnostic, Failure, loadSettings } from '../shared/runtime.mjs'

const signal = AbortSignal.timeout(800)
const deadline = setTimeout(() => process.exit(0), 1000)
try {
  const chunks = []
  let size = 0
  for await (const chunk of process.stdin) {
    size += chunk.length
    if (size > 1048576) throw new Failure('invalid_input')
    chunks.push(chunk)
  }
  const input = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)))
  if (input?.hook_event_name === 'Stop' && !input.stop_hook_active) {
    await flushBoundary(input, loadSettings({ credentials: false }), signal)
  }
} catch (error) { diagnostic('stop', error instanceof Failure ? error : new Failure('runtime_unavailable')) }
finally {
  // Stop never writes a continuation or waits for cancelled transport handles.
  await new Promise(resolve => process.stderr.write('', resolve))
  clearTimeout(deadline)
  process.exit(0)
}
