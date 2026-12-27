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
import type { JsonObject, PowerContextClient } from './client.ts'
import { InvalidResponseError, RequestTimeoutError, ServerResponseError, UnknownOperationError } from './errors.ts'
import { OPERATIONS, type OperationId } from './operations.generated.ts'
import { MemoryOperationError, requestMemoryOperation } from './memory-operations.ts'
import { containsSecret } from './prompt-privacy.ts'

export interface ToolResult {
  ok: boolean
  code?: string
  message?: string
  recovery?: string
  status?: number
  request_id?: string
  etag?: string
  data?: unknown
}

const WRITE_OPERATIONS = new Set<OperationId>([
  'remember_memory',
  'capture_content_source',
  'capture_working_note',
  'record_task_outcome',
  'revise_memory_entry',
  'retire_memory_entry',
  'replace_artifact',
  'change_atomic_memory_lifecycle',
  'activate_handoff',
  'commit_handoff',
  'generate_experience',
  'generate_skill',
])

export function operationMutates(id: OperationId): boolean {
  return WRITE_OPERATIONS.has(id)
}

function hasSecret(value: unknown): boolean {
  if (typeof value === 'string') return containsSecret(value)
  if (Array.isArray(value)) return value.some(hasSecret)
  return Boolean(value && typeof value === 'object' && Object.values(value).some(hasSecret))
}

function errorResult(error: unknown): ToolResult {
  if (error instanceof MemoryOperationError) return { ok: false, code: error.code, message: error.message }
  if (error instanceof ServerResponseError) {
    if (error.statusCode === 422 && error.code === 'legacy_memory_operation_unsupported') return {
      ok: false, code: error.code, message: 'This request uses the unsupported legacy Memory collection protocol.',
      recovery: memoryProtocolRecovery('opencode'), status: 422, request_id: error.requestId,
    }
    if (error.statusCode === 401) {
      return { ok: false, code: 'authentication_failed', message: 'PowerContext authentication failed.', status: 401 }
    }
    if (error.statusCode === 409) {
      return {
        ok: false,
        code: error.code ?? 'conflict',
        message: error.serverMessage ?? 'Citation conflict; refresh and retry once.',
        status: 409,
        request_id: error.requestId,
      }
    }
    return {
      ok: false,
      code: error.code ?? (error.statusCode === 404 ? 'not_found' : 'invalid_request'),
      message: error.serverMessage ?? `PowerContext returned HTTP ${error.statusCode}.`,
      status: error.statusCode,
      request_id: error.requestId,
    }
  }
  if (error instanceof UnknownOperationError) return { ok: false, code: 'unknown_operation', message: error.message }
  if (error instanceof InvalidResponseError) return { ok: false, code: 'invalid_response', message: error.message }
  return { ok: false, code: 'unavailable', message: 'PowerContext is unavailable; continue the task.' }
}

function unknownWriteOutcome(operationId: OperationId): ToolResult | undefined {
  if (operationId === 'generate_experience' || operationId === 'generate_skill') {
    return {
      ok: false,
      code: 'unknown_write_outcome',
      message: 'Generation timed out. Use pc_review_list with status "pending" and again with status "approved" to check for the candidate. Empty results leave the write outcome unknown. Retrying may create a duplicate.',
    }
  }
  if (operationId === 'activate_handoff') {
    return {
      ok: false,
      code: 'unknown_write_outcome',
      message: 'Handoff activation timed out. Its boundary may already be consumed and a Draft may exist. Do not retry activation for this boundary.',
    }
  }
  return undefined
}

export function scopedPayload(operationId: OperationId, payload: JsonObject, scopeId: string): JsonObject {
  const mode = OPERATIONS[operationId].scopeMode
  return mode === 'selection'
    ? { ...payload, selection: { mode: 'exact', scope_ids: [scopeId] } }
    : mode === 'current' || operationId === 'get_atomic_memory_state'
      ? { ...payload, scope_id: scopeId }
      : payload
}

export async function invokeOperation(
  client: PowerContextClient,
  operationId: OperationId,
  payload: JsonObject,
  scopeId: string,
  signal?: AbortSignal,
): Promise<ToolResult> {
  const body = scopedPayload(operationId, payload, scopeId)
  if (operationMutates(operationId) && hasSecret(body)) {
    return { ok: false, code: 'secret_rejected', message: 'Refused to send secret-like content to PowerContext.' }
  }
  try {
    const memory = await requestMemoryOperation(client, operationId, body, scopeId, signal)
    const result = memory ?? await client.request(operationId, body, signal)
    return { ok: true, status: result.status, request_id: result.requestId,
      ...(result.etag === undefined ? {} : { etag: result.etag }), data: result.value }
  } catch (error) {
    if (error instanceof RequestTimeoutError) return unknownWriteOutcome(operationId) ?? errorResult(error)
    return errorResult(error)
  }
}
