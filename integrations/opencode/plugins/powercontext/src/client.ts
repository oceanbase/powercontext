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

import {
  InvalidResponseError,
  MAX_RESPONSE_BYTES,
  PLUGIN_USER_AGENT,
  REQUEST_ID_HEADER,
  ServerResponseError,
  RequestTimeoutError,
  UnavailableError,
  UnknownOperationError,
} from './errors.ts'
import { OPERATIONS, type OperationId, type OperationSpec } from './operations.generated.ts'
import { normalizeServerUrl } from './transport.ts'

export type JsonObject = Record<string, unknown>
export type FetchFn = (input: string, init: RequestInit) => Promise<Response>
export type ClientSuccess = { kind: 'json'; value: unknown; status: number; requestId: string | undefined; etag?: string }

export interface ClientOptions {
  baseUrl: string
  allowInsecureHttp?: boolean
  authorization?: string
  requestTimeoutMs: number
  fetch?: FetchFn
}

export function combineSignals(signals: readonly AbortSignal[]): AbortSignal {
  if (signals.length === 1) return signals[0]!
  if (typeof AbortSignal.any === 'function') return AbortSignal.any([...signals])
  const controller = new AbortController()
  for (const signal of signals) {
    if (signal.aborted) controller.abort(signal.reason)
    else signal.addEventListener('abort', () => controller.abort(signal.reason), { once: true })
  }
  return controller.signal
}

export function createTimeoutSignal(timeoutMs: number): AbortSignal {
  if (typeof AbortSignal.timeout === 'function') return AbortSignal.timeout(timeoutMs)
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  timer.unref()
  return controller.signal
}

async function readLimitedBody(response: Response): Promise<Uint8Array> {
  const declared = response.headers.get('content-length')
  const parsedLength = declared === null ? undefined : Number(declared)
  const declaredBytes = parsedLength !== undefined && Number.isFinite(parsedLength) && parsedLength >= 0
    ? parsedLength
    : undefined
  if (declaredBytes !== undefined && declaredBytes > MAX_RESPONSE_BYTES) {
    try {
      await response.body?.cancel()
    } catch {}
    throw new InvalidResponseError('/')
  }
  if (!response.body) return new Uint8Array()

  const reader = response.body.getReader()
  const chunks: Uint8Array[] = []
  let length = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      if (!value?.byteLength) continue
      if (length + value.byteLength > MAX_RESPONSE_BYTES) {
        try {
          await reader.cancel()
        } catch {}
        throw new InvalidResponseError('/')
      }
      chunks.push(value)
      length += value.byteLength
      if (declaredBytes === undefined && length === MAX_RESPONSE_BYTES) {
        // Unknown-length streams can prefetch the next chunk before cancellation.
        // Stop at the boundary instead of risking an allocation beyond the limit.
        try {
          await reader.cancel()
        } catch {}
        throw new InvalidResponseError('/')
      }
    }
  } finally {
    reader.releaseLock()
  }

  const body = new Uint8Array(length)
  let offset = 0
  for (const chunk of chunks) {
    body.set(chunk, offset)
    offset += chunk.byteLength
  }
  return body
}

function queryString(payload: JsonObject | undefined): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(payload ?? {})) {
    if (value === undefined || value === null) continue
    for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item))
  }
  const encoded = params.toString()
  return encoded ? `?${encoded}` : ''
}

interface PreparedRequest {
  path: string
  query: string
  headers: Record<string, string>
  body: JsonObject | undefined
}

function encodePathSegment(value: unknown): string {
  return encodeURIComponent(String(value)).replace(/[!'()*]/g, (character) => (
    `%${character.charCodeAt(0).toString(16).toUpperCase()}`
  ))
}

function headerPayloadKey(name: string): string {
  return name.toLowerCase().replaceAll('-', '_')
}

function prepareRequest(spec: OperationSpec, payload: JsonObject | undefined): PreparedRequest {
  const remaining = { ...(payload ?? {}) }
  let path = spec.path as string
  for (const name of spec.pathParameters as readonly string[]) {
    const value = remaining[name]
    if (value === undefined || value === null) {
      throw new TypeError(`${spec.method} ${spec.path} requires ${name}`)
    }
    path = path.replace(`{${name}}`, encodePathSegment(value))
    delete remaining[name]
  }

  const headers: Record<string, string> = {}
  for (const name of spec.headerParams as readonly string[]) {
    const alias = headerPayloadKey(name)
    const value = remaining[name] ?? remaining[alias]
    delete remaining[name]
    delete remaining[alias]
    if (value !== undefined && value !== null) headers[name] = String(value)
  }

  const queryPayload: JsonObject = {}
  for (const name of spec.queryParams as readonly string[]) {
    const value = remaining[name]
    delete remaining[name]
    if (value !== undefined && value !== null) queryPayload[name] = value
  }
  return {
    path,
    query: queryString(queryPayload),
    headers,
    body: spec.location === 'body' ? remaining : undefined,
  }
}

function hasStatus(statuses: readonly number[], status: number): boolean {
  return statuses.includes(status)
}

function isRedirect(status: number): boolean {
  return status >= 300 && status < 400
}

export class PowerContextClient {
  private readonly fetchImpl: FetchFn

  constructor(private readonly options: ClientOptions) {
    this.options = { ...options, baseUrl: normalizeServerUrl(options.baseUrl, options.allowInsecureHttp) }
    this.fetchImpl = options.fetch ?? fetch
  }

  async request(id: string, payload?: JsonObject, signal?: AbortSignal): Promise<ClientSuccess> {
    if (!(id in OPERATIONS)) throw new UnknownOperationError(id)
    const spec = OPERATIONS[id as OperationId]
    const prepared = prepareRequest(spec, payload)
    const timeoutSignal = createTimeoutSignal(this.options.requestTimeoutMs)
    const requestSignal = signal ? combineSignals([timeoutSignal, signal]) : timeoutSignal
    try {
      const response = await this.fetchImpl(this.url(prepared), this.init(spec, prepared, requestSignal))
      const success = (response.status >= 200 && response.status < 300)
        || hasStatus(spec.successStatuses as readonly number[], response.status)
      if (isRedirect(response.status) && !success) throw new InvalidResponseError(spec.path)
      const bytes = await readLimitedBody(response)
      const requestId = response.headers.get(REQUEST_ID_HEADER) ?? undefined
      if (!success) {
        let error: { error?: { code?: string; message?: string } } = {}
        try {
          error = JSON.parse(Buffer.from(bytes).toString('utf8'))
        } catch {}
        throw new ServerResponseError({
          statusCode: response.status,
          requestId,
          code: error.error?.code,
          message: error.error?.message,
        })
      }
      if (hasStatus(spec.emptyStatuses as readonly number[], response.status)) {
        if (bytes.byteLength !== 0) throw new InvalidResponseError(spec.path, requestId)
        return { kind: 'json', value: null, status: response.status, requestId, etag: response.headers.get('ETag') ?? undefined }
      }
      try {
        return { kind: 'json', value: JSON.parse(Buffer.from(bytes).toString('utf8')), status: response.status, requestId, etag: response.headers.get('ETag') ?? undefined }
      } catch {
        throw new InvalidResponseError(spec.path, requestId)
      }
    } catch (error) {
      if (error instanceof ServerResponseError || error instanceof InvalidResponseError || error instanceof UnknownOperationError) {
        throw error
      }
      if (timeoutSignal.aborted && requestSignal.reason === timeoutSignal.reason) {
        throw new RequestTimeoutError(prepared.path, error)
      }
      throw new UnavailableError(prepared.path, error)
    }
  }

  private url(request: PreparedRequest): string {
    return `${this.options.baseUrl.replace(/\/+$/, '')}${request.path}${request.query}`
  }

  private init(spec: OperationSpec, request: PreparedRequest, signal?: AbortSignal): RequestInit {
    const headers: Record<string, string> = {
      'X-PowerContext-Dream-Contract': '2',
      Accept: 'application/json',
      'User-Agent': PLUGIN_USER_AGENT,
      ...request.headers,
    }
    if (this.options.authorization) headers.Authorization = this.options.authorization
    const init: RequestInit = { method: spec.method, headers, redirect: 'manual', signal }
    if (spec.location === 'body') {
      headers['Content-Type'] = 'application/json'
      init.body = JSON.stringify(request.body ?? {})
    }
    return init
  }
}
