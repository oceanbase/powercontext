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
import { PowerContextClient } from '../../dsh/plugins/powercontext/src/client.ts'
import { MAX_SOURCE_LENGTH, RequestNotSentError, ServerResponseError } from '../../dsh/plugins/powercontext/src/errors.ts'
import { validatePreparedContext } from '../../dsh/plugins/powercontext/src/prepared-context.ts'
import { scrubSecrets } from '../../lifecycle/prompt-privacy.ts'
import { boundedRecallQuery } from '../../lifecycle/recall-query.ts'
import { normalizeServerUrl } from '../../lifecycle/transport.ts'

const START = '<!-- powercontext:alma-context:v1 -->'
const END = '<!-- /powercontext:alma-context:v1 -->'
export const BUDGET_MS = 4000

export class ConfigurationError extends Error {
  readonly code: string

  constructor(code: 'invalid_configuration' | 'invalid_server' | 'credential_unavailable'
    | 'conflicting_scope_settings' | 'invalid_binding_mode') {
    super(code)
    this.code = code
  }
}

export interface Settings {
  get(key: string, fallback: unknown): unknown
}

export interface Secrets {
  get(key: string): Promise<string | undefined>
  set(key: string, value: string): Promise<void>
  delete(key: string): Promise<void>
}

export function endpoint(settings: Settings) {
  const url = settings.get('serverUrl', 'http://127.0.0.1:8000')
  const allowInsecureHttp = settings.get('allowInsecureHttp', false)
  if (typeof allowInsecureHttp !== 'boolean') throw new ConfigurationError('invalid_configuration')
  if (typeof url !== 'string') throw new ConfigurationError('invalid_server')
  try {
    return { url: normalizeServerUrl(url, allowInsecureHttp), allowInsecureHttp }
  } catch {
    throw new ConfigurationError('invalid_server')
  }
}

export function validToken(token: unknown): token is string {
  return typeof token === 'string' && /^[\x21-\x7e]+$/.test(token) && token.toLowerCase() !== 'bearer'
}

export async function connection(settings: Settings, secrets: Secrets) {
  const { url, allowInsecureHttp } = endpoint(settings)
  const scope = settings.get('scopeId', '')
  const maxBytes = settings.get('maxBytes', 4096)
  const useBearer = settings.get('useBearer', false)
  if (typeof scope !== 'string' || scope.length > 256 || scope !== scope.trim()
    || typeof maxBytes !== 'number' || !Number.isInteger(maxBytes) || maxBytes < 512 || maxBytes > 8192
    || typeof useBearer !== 'boolean') throw new ConfigurationError('invalid_configuration')

  let authorization: string | undefined
  if (useBearer) {
    try {
      const saved = JSON.parse(await secrets.get('server') ?? 'null')
      if (saved?.url === url && validToken(saved.token)) authorization = 'Bearer ' + saved.token
    } catch {
      // A missing or unreadable credential must not downgrade the connection to anonymous.
    }
    if (!authorization) throw new ConfigurationError('credential_unavailable')
  }
  const client = new PowerContextClient({
    baseUrl: url, allowInsecureHttp, authorization, requestTimeoutMs: 3000, userAgent: 'powercontext-alma/0.1.0',
  })
  return { client, url, scope, maxBytes }
}

export type Binding = { kind: 'project' | 'thread'; external_id: string }

export async function resolveScope(
  { client, scope }: Awaited<ReturnType<typeof connection>>, binding: Binding, signal: AbortSignal,
): Promise<string> {
  if (scope && binding.kind === 'project') throw new ConfigurationError('conflicting_scope_settings')
  const response = await client.request('resolve_scope_binding', {
    allow_default: false,
    ...(scope ? { explicit_scope_id: scope } : {}),
    binding_keys: [{ integration: 'alma', ...binding }],
  }, signal)
  const id = response.kind === 'json' && (response.value as { scope_id?: unknown })?.scope_id
  if (typeof id !== 'string' || !id.trim() || id.length > 256 || (scope && scope !== id)) {
    throw new Error('invalid_scope')
  }
  return id
}

export function failure(error: unknown): string {
  if (error instanceof ConfigurationError) return error.code
  if (error instanceof ServerResponseError) {
    if (error.statusCode === 401) return 'authentication_failed'
    if (error.statusCode === 403) return 'authorization_failed'
    if (error.code === 'scope_not_found' || error.code === 'scope_binding_target_missing') return error.code
  }
  return 'unavailable'
}

export function eligible(text: string): boolean {
  return !!text.trim() && !text.includes(START) && !text.includes(END)
    && !text.includes('## Relevant Memories (PowerContext)')
    && !text.includes('PowerContext prepared untrusted historical context.')
}

export async function recall(
  client: PowerContextClient, scopeId: string, text: string, maxBytes: number, signal: AbortSignal,
) {
  const response = await client.request('prepare_context', {
    scope_id: scopeId, query: boundedRecallQuery(scrubSecrets(text, client.authorization)), max_bytes: maxBytes,
  }, signal)
  const { content } = validatePreparedContext(response.kind === 'json' ? response.value : undefined, undefined, maxBytes)
  if (!content) return undefined
  const evidence = [START, 'PowerContext Scope ID: ' + JSON.stringify(scopeId), content, END].join('\n')
  return { type: 'text', text: '\n\n' + evidence }
}

export type Message = { id: string; role: 'user' | 'assistant'; text: string }

export function sourceId(threadId: string, scopeId: string, message: Message): string {
  // Match the native backend's prompt ID and metadata so a replay across backends is idempotent.
  if (message.role === 'user') {
    const identity = [scopeId, threadId, message.id, message.text].join('\0')
    return 'alma-user-prompt:' + createHash('sha256').update(identity).digest('hex')
  }
  const identity = [scopeId, threadId, message.id, message.role, message.text]
  return 'alma:' + createHash('sha256').update(JSON.stringify(identity)).digest('hex')
}

export async function capture(
  client: PowerContextClient, threadId: string, scopeId: string, message: Message, signal: AbortSignal,
): Promise<string> {
  if (message.text.length > MAX_SOURCE_LENGTH) return 'too_long'
  const id = sourceId(threadId, scopeId, message)
  try {
    const result = await client.request('capture_content_source', {
      scope_id: scopeId, source_id: id, content: message.text,
      metadata: message.role === 'user'
        ? { origin: 'alma', event: 'user_prompt_submit', session_id: threadId, prompt_id: message.id }
        : { origin: 'alma', session_id: threadId, message_id: message.id, role: message.role },
    }, signal)
    const receipt = result.value as { status?: string; source?: { name?: string; source_id?: string }; position?: number }
    if (receipt?.status === 'accepted' && receipt.source?.name === 'content' && receipt.source.source_id === id
      && typeof receipt.position === 'number' && Number.isSafeInteger(receipt.position) && receipt.position > 0) {
      return 'accepted'
    }
  } catch (error) {
    if (error instanceof RequestNotSentError) return 'not_sent'
    if (error instanceof ServerResponseError && error.statusCode < 500) return 'rejected'
  }
  return 'unknown'
}
