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

import { Failure, INSECURE_HTTP_RECOVERY, isScopeId, loadSettings, profileTools, request, resolveScope, workspaceKeys } from '../shared/runtime.mjs'
import { discoverTools } from '../shared/mcp.mjs'
import { parseArgs } from 'node:util'
import { queryObservations } from '../shared/observations.mjs'

const { values } = parseArgs({ options: { cwd: { type: 'string' }, 'session-id': { type: 'string' },
  runtime: { type: 'boolean', default: false }, mcp: { type: 'boolean', default: false } } })
const input = { cwd: values.cwd ?? process.cwd(), session_id: values['session-id'] }
const checks = {}
let settings
function result(error) {
  const failure = error instanceof Failure ? error : new Failure('invalid_response')
  return { status: 'failed', detail: failure.code === 'insecure_http_not_allowed' ?
    `${failure.code}: use HTTPS or an SSH tunnel, or allow this Server with ${INSECURE_HTTP_RECOVERY}` : failure.code }
}
try { settings = loadSettings() }
catch (error) { checks[['authentication_failed', 'invalid_credentials'].includes(error.code) ? 'credentials' : 'settings'] = result(error) }
if (settings) {
  checks.settings = { status: 'ok', detail: 'Installed endpoint, Scope and runtime credentials are valid.' }
  try {
    const { status, value } = await request(settings, 'GET', '/health/ready', undefined, AbortSignal.timeout(1500))
    const valid = status === 200 && value.checks && typeof value.checks === 'object' && !Array.isArray(value.checks) &&
      Object.values(value.checks).every(item => typeof item === 'string') && Object.keys(value).every(key => ['status', 'checks'].includes(key))
    checks.server = valid && ['ready', 'degraded'].includes(value.status) ? { status: value.status === 'ready' ? 'ok' : 'degraded',
      detail: value.status === 'ready' ? 'Server is ready.' : 'Server is available; optional capabilities are degraded.', checks: value.checks } :
      { status: 'failed', detail: 'Server is not ready.' }
  } catch (error) { checks.server = result(error) }
  let scopeId
  try {
    scopeId = await resolveScope(settings, AbortSignal.timeout(1500), input)
    checks.scope = { status: 'ok', detail: 'Current Scope is accessible.',
      checks: { scope_id: scopeId, selection: settings.scopeId ? 'explicit' : 'workspace_or_default' } }
  } catch (error) { checks.scope = result(error) }
  if (values.mcp) {
    try { checks.mcp_discovery = await discoverTools(settings, profileTools(settings.profile)) }
    catch (error) { checks.mcp_discovery = result(error) }
  }
  if (scopeId !== undefined && checks.scope?.status === 'ok') {
    if (settings.scopeId) {
      checks.scope.checks.matched_key = 'explicit'
    } else {
      const keySignal = AbortSignal.timeout(1500)
      let keyProbeFailed = false
      for (const candidate of workspaceKeys(input.cwd)) {
        try {
          const { status, value } = await request(settings, 'POST', '/v1/scope-bindings/resolve',
            { explicit_scope_id: null, binding_keys: [candidate], allow_default: false }, keySignal)
          if (status === 200 && isScopeId(value.scope_id)) {
            checks.scope.checks.matched_key = `${candidate.integration}:${candidate.kind}:${candidate.external_id}`
            break
          }
        } catch (error) {
          if (error.httpStatus === 404) continue
          keyProbeFailed = true
          break
        }
      }
      if (!keyProbeFailed && !checks.scope.checks.matched_key) {
        checks.scope.checks.matched_key = 'default'
      }
    }
  }
}
let runtime
if (values.runtime) {
  try {
    runtime = await queryObservations(input, loadSettings({ credentials: false }))
  } catch (error) {
    runtime = { status: 'failed', code: ['invalid_state', 'runtime_capacity_exceeded', 'invalid_settings', 'insecure_http_not_allowed',
      'invalid_session'].includes(error.code ?? error.message) ? error.code ?? error.message : 'runtime_unavailable' }
  }
}
process.stdout.write(JSON.stringify({ schema: 'powercontext.kimi-code.diagnostics.v2', checks,
  ...(runtime ? { runtime } : {}) }) + '\n', () => process.exit(0))
