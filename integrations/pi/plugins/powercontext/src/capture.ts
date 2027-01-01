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
import type { InputEvent } from '@earendil-works/pi-coding-agent'
import type { PowerContextClient } from './client.ts'
import type { ResolvedConfig } from './config.ts'
import { InvalidResponseError } from './errors.ts'
import { flushProgress } from './flush.ts'
import { containsSecret } from './prompt-privacy.ts'

export { containsSecret }

export const MAX_SOURCE_BYTES = 200_000

type CaptureDecision = { sessionId: string; paused: boolean }

// Pi does not report inputs consumed by a later extension. Group outstanding submissions
// with the same decision so handled inputs never leave a per-prompt record in memory.
export function createCaptureDecisions(pausedSessions: Set<string>) {
  let group: (CaptureDecision & { count: number }) | undefined
  let conflicts = 0
  const decisions = new WeakMap<NonNullable<InputEvent['images']>, CaptureDecision>()
  return {
    receive(sessionId: string, event: InputEvent) {
      const paused = pausedSessions.has(sessionId)
      group ??= { sessionId, paused, count: 0 }
      const same = group.sessionId === sessionId && group.paused === paused
      if (same) group.count++
      else conflicts++
      if (same && !event.images) return

      // Pi 0.82 forwards the public transform's image list through text rewrites and
      // template expansion. Only key on our own copies: extensions can reuse input arrays.
      // The blocks and text are unchanged, and the weak keys do not retain attachments.
      const images = event.images?.slice() ?? []
      decisions.set(images, same ? group : { sessionId, paused })
      return { action: 'transform' as const, text: event.text, images }
    },
    takePause(sessionId: string, images: InputEvent['images']): boolean {
      const decision = images && decisions.get(images)
      if (images) decisions.delete(images)
      if (decision && decision !== group) {
        conflicts--
        return decision.sessionId !== sessionId || decision.paused
      }
      // Pi preserves a supplied list when a transform omits images. A replacement list
      // can lose that association. With conflicting decisions, skip instead of guessing.
      if (conflicts && images && !decision) return true
      if (!group) return conflicts > 0 || pausedSessions.has(sessionId)
      const paused = group.sessionId !== sessionId || group.paused
      if (--group.count === 0) group = undefined
      return paused
    },
  }
}

export interface CaptureInput {
  client: PowerContextClient
  config: ResolvedConfig
  scopeId: string
  prompt: string
  cwd: string
  sessionId: string
  turnId: string
  signal?: AbortSignal
  onFlushFailure?: (position: number) => void
  onFailure?: (event: string, error: unknown) => void
}

export function buildSourceId(scopeId: string, sessionId: string, turnId: string, prompt: string): string {
  const identity = [scopeId, sessionId, turnId, prompt].join('\0')
  return `pi-user-prompt:${createHash('sha256').update(identity).digest('hex')}`
}

function sourcePosition(value: unknown): number {
  if (!value || typeof value !== 'object') throw new InvalidResponseError('/v1/sources/content')
  const position = (value as { position?: unknown }).position
  if (typeof position !== 'number' || !Number.isInteger(position) || position < 1) {
    throw new InvalidResponseError('/v1/sources/content')
  }
  return position
}

async function flushThrough(input: CaptureInput, position: number): Promise<boolean> {
  let acknowledged = false
  for (let index = 0; index < input.config.flushMaxCalls; index += 1) {
    try {
      const result = await input.client.request('flush_memory', { scope_id: input.scopeId }, input.signal)
      const progress = flushProgress(result.kind === 'json' ? result.value : undefined)
      acknowledged ||= progress.currentCursor >= position
      if (acknowledged && !progress.remainingWork) return true
    } catch (error) {
      // A transient flush failure should not discard the captured position.
      try {
        input.onFailure?.('flush_memory', error)
      } catch {
        // Diagnostics are best effort and must not affect the turn.
      }
      if (acknowledged) break
    }
  }
  return acknowledged
}

export async function captureUserPrompt(input: CaptureInput): Promise<number | undefined> {
  if (
    !input.config.capturePrompts
    || Buffer.byteLength(input.prompt, 'utf8') > MAX_SOURCE_BYTES
    || containsSecret(input.prompt, input.config.authorization)
  ) {
    return undefined
  }
  try {
    const result = await input.client.request('capture_content_source', {
      scope_id: input.scopeId,
      source_id: buildSourceId(input.scopeId, input.sessionId, input.turnId, input.prompt),
      content: input.prompt,
      metadata: {
        origin: 'pi',
        event: 'user_prompt_submit',
        cwd: input.cwd,
        session_id: input.sessionId,
        turn_id: input.turnId,
      },
    }, input.signal)
    const position = sourcePosition(result.kind === 'json' ? result.value : undefined)
    if (input.config.flushOnCapture && !(await flushThrough(input, position))) {
      try {
        input.onFlushFailure?.(position)
      } catch {
        // Pending-source bookkeeping is auxiliary; it must not affect the turn.
      }
    }
    return position
  } catch (error) {
    // Source persistence is auxiliary; it must not delay or break the Pi turn.
    try {
      input.onFailure?.('capture_source', error)
    } catch {
      // Diagnostics are best effort and must not affect the turn.
    }
    return undefined
  }
}
