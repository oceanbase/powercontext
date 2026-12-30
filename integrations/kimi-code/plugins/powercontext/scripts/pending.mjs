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

import { parseArgs } from 'node:util'
import { identity } from '../shared/observations.mjs'
import { pendingStatus } from '../shared/pending.mjs'
import { Failure, loadSettings } from '../shared/runtime.mjs'

try {
  const { values, positionals } = parseArgs({ allowPositionals: true, options: {
    cwd: { type: 'string' }, 'session-id': { type: 'string' }, 'scope-id': { type: 'string' },
    'accept-unknown-outcome': { type: 'boolean', default: false },
  } })
  const resume = positionals[0] === 'resume-flush'
  if (positionals.length !== 1 || (!resume && positionals[0] !== 'status') ||
      resume !== values['accept-unknown-outcome']) throw new Failure('invalid_arguments')
  const input = { cwd: values.cwd, session_id: values['session-id'] }
  if (!input.session_id) throw new Failure('invalid_session')
  const settings = loadSettings({ credentials: false })
  const status = await pendingStatus(identity(input, settings), settings, values['scope-id'], resume)
  console.log(JSON.stringify(status))
} catch (error) {
  console.log(JSON.stringify({ status: 'failed', code: error instanceof Failure ? error.code : 'pending_unavailable' }))
  process.exitCode = 1
}
