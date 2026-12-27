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

// Generated from integrations/lifecycle/request-construction.ts; do not edit.
// Edit the source and run `make integration-lifecycle` instead.

import type { JsonObject } from './client.ts'
import type { OperationSpec } from './operations.generated.ts'

export type FetchFn = (input: string, init: RequestInit) => Promise<Response>

function queryString(payload: JsonObject | undefined): string {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(payload ?? {})) {
    if (value === undefined || value === null) continue
    for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item))
  }
  const encoded = params.toString()
  return encoded ? `?${encoded}` : ''
}

export interface PreparedRequest {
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

export function prepareRequest(spec: OperationSpec, payload: JsonObject | undefined): PreparedRequest {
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

export function hasStatus(statuses: readonly number[], status: number): boolean {
  return statuses.includes(status)
}

export function isRedirect(status: number): boolean {
  return status >= 300 && status < 400
}
