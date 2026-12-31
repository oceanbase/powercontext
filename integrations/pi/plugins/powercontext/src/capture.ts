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

import { AsyncLocalStorage } from 'node:async_hooks'
import { createHash } from 'node:crypto'
import type { PowerContextClient } from './client.ts'
import type { ResolvedConfig } from './config.ts'
import { InvalidResponseError } from './errors.ts'
import { flushProgress } from './flush.ts'
import { containsSecret } from './prompt-privacy.ts'

export { containsSecret }

export const MAX_SOURCE_BYTES = 200_000

type Submission = { sessionId: string; key: string; paused: boolean }

// Input handlers can overlap while Pi compacts or expands a prompt. The input and
// before_agent_start events have no shared ID. Keep the decision with the async
// submission and use a fingerprint if another extension breaks that association.
export function createCaptureDecisions(pausedSessions: Set<string>) {
  const submission = new AsyncLocalStorage<Submission | undefined>()
  const pending = new Set<Submission>()
  const keyFor = (text: string) => createHash('sha256').update(text).digest('hex')
  return {
    receive(sessionId: string, text: string) {
      const decision = { sessionId, key: keyFor(text), paused: pausedSessions.has(sessionId) }
      pending.add(decision)
      submission.enterWith(decision)
    },
    takePause(sessionId: string, prompt: string): boolean {
      const local = submission.getStore()
      submission.enterWith(undefined)
      const key = keyFor(prompt)
      if (local?.sessionId === sessionId && local.key === key && pending.delete(local)) return local.paused

      const candidates = [...pending].filter((item) => item.sessionId === sessionId)
      if (!candidates.length) return pausedSessions.has(sessionId)
      const exact = candidates.filter((item) => item.key === key)
      if (!exact.length && local?.sessionId === sessionId && pending.delete(local)) return local.paused

      // Repeated or rewritten inputs can be indistinguishable. If one of them
      // was paused, do not allow the other turns to publish it on its behalf.
      const possible = exact.length ? exact : candidates
      const paused = possible.some((item) => item.paused)
      if (paused) for (const item of possible) item.paused = true
      pending.delete(possible[0])
      return paused
    },
    close() {
      submission.disable()
      pending.clear()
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
