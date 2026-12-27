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

import { memoryProtocolRecovery } from './memory-compatibility.ts'
import { appendFileSync, mkdirSync } from 'node:fs'
import { dirname } from 'node:path'
import { InvalidResponseError, ServerResponseError, TransportError } from './errors.ts'

export interface DiagnosticEvent {
  event: string
  outcome: string
  http_status?: number
  error_code?: string
  recovery?: string
  [key: string]: unknown
}

const COMPATIBILITY_OR_AVAILABILITY_PATHS = new Set([
  '/health/live',
  '/health/ready',
  '/v1/capabilities',
  '/v1/context/prepare',
])

const AUTOMATIC_OPERATION_PATHS = new Map([
  ['context_prepare', '/v1/context/prepare'],
  ['capture_source', '/v1/sources/content'],
  ['flush_memory', '/v1/memory/flush'],
  ['pre_compaction_checkpoint', '/v1/memory/flush'],
  ['gateway_scope', '/v1/scope-bindings/resolve'],
])

function responseDiagnostic(event: string, outcome: string, error: ServerResponseError): DiagnosticEvent {
  return {
    event,
    outcome,
    http_status: error.statusCode,
    ...(error.statusCode === 422 && error.code === 'legacy_memory_operation_unsupported'
      ? { recovery: memoryProtocolRecovery('pi') } : {}),
    ...(error.code ? { error_code: error.code } : {}),
  }
}

function isDomainStatus(status: number): boolean {
  return status === 404 || status === 409 || status === 422
}

export function failureEvent(event: string, error: unknown): DiagnosticEvent | undefined {
  if (error instanceof ServerResponseError) {
    if (error.statusCode === 401) return responseDiagnostic(event, 'authentication_failed', error)
    if (error.statusCode === 404 && COMPATIBILITY_OR_AVAILABILITY_PATHS.has(error.path) && error.code === undefined) {
      return responseDiagnostic(event, 'version_mismatch', error)
    }
    if (error.statusCode === 503) {
      return {
        ...responseDiagnostic(event, 'server_unavailable', error),
        recovery: 'powercontext doctor',
      }
    }
    if (isDomainStatus(error.statusCode) && AUTOMATIC_OPERATION_PATHS.get(event) !== error.path) return undefined
    return responseDiagnostic(event, 'invalid_response', error)
  }
  if (error instanceof TransportError) {
    return { event, outcome: 'server_unavailable', recovery: 'powercontext doctor' }
  }
  if (error instanceof InvalidResponseError) return { event, outcome: 'invalid_response' }
  return { event, outcome: 'invalid_response' }
}

/**
 * Pi's ExtensionContext has no logger, and its TUI renders on stdout with cursor
 * positioning, so anything written to stderr lands inside the input bar. Keep
 * diagnostics silent unless the user routes them to stderr or a JSON-lines file.
 */
export function diagnosticWriter(
  sink: string,
  append: (path: string, line: string) => void = (path, line) => appendFileSync(path, line),
  warn: (line: string) => void = (line) => console.warn(line),
  ensureDirectory: (path: string) => void = (path) => mkdirSync(dirname(path), { recursive: true }),
): (line: string) => void {
  if (sink === 'off') return () => {}
  // Diagnostics are best effort and must never break the extension, whichever sink is used.
  if (sink === 'stderr') {
    return (line) => {
      try {
        warn(line)
      } catch {
        // ignore
      }
    }
  }
  // `~/.powercontext/pi-diagnostics.jsonl` is the natural choice and that directory
  // rarely exists yet; create it once so the first line is not silently lost.
  try {
    ensureDirectory(sink)
  } catch {
    // ignore: the append below fails the same silent way
  }
  return (line) => {
    try {
      append(sink, `${line}\n`)
    } catch {
      // ignore
    }
  }
}

export function createDiagnosticEmitter(
  write: (line: string) => void,
  now: () => number = Date.now,
  cooldownMs = 60_000,
): (event: Record<string, unknown>) => void {
  const lastEmitted = new Map<string, number>()
  return (event) => {
    const outcome = typeof event.outcome === 'string' ? event.outcome : undefined
    const normalized = {
      ...event,
      ...(outcome === 'server_unavailable' && event.recovery === undefined
        ? { recovery: 'powercontext doctor' }
        : {}),
    }
    if (outcome && !['ready', 'ok', 'empty', 'skipped'].includes(outcome)) {
      const key = [event.event, outcome, event.host, event.lifecycle_event, event.scope_correlation]
        .filter((value): value is string => typeof value === 'string')
        .join('\0')
      const timestamp = now()
      const previous = lastEmitted.get(key)
      if (previous !== undefined && timestamp - previous < cooldownMs) return
      lastEmitted.set(key, timestamp)
    }
    write(JSON.stringify(normalized))
  }
}
