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
import type { ExtensionUIContext } from '@earendil-works/pi-coding-agent'
import type { PowerContextClient } from './client.ts'
import type { ResolvedConfig } from './config.ts'
import { InvalidResponseError } from './errors.ts'
import { flushProgress } from './flush.ts'
import { containsSecret } from './prompt-privacy.ts'

export { containsSecret }

export const MAX_SOURCE_BYTES = 200_000

// Text that reaches the prompt path although it names this plugin's command, for example with a leading space or when
// another extension also registers `pc`, is addressed to the plugin and is not user content.
const PC_COMMAND_TEXT = /^\/pc(?::\d+)?(?:\s|$)/

export interface CaptureState {
  configured: boolean
  paused: boolean
  active: boolean
}

export interface CaptureTransition {
  state: CaptureState
  changed: boolean
}

export interface SessionCaptureControl {
  status(sessionId: string): CaptureState
  allowsInput(sessionId: string, interactive: boolean): boolean
  setCompacting(sessionId: string, compacting: boolean): void
  dispose(): void
  pause(sessionId: string): CaptureTransition
  resume(sessionId: string, onTerminalInput?: ExtensionUIContext['onTerminalInput']): CaptureTransition
}

// Pi rebuilds the extension on new_session and switch_session within one process, so a pause outlives the controller
// instance that recorded it and applies again when the user switches back to that session. Pi also evaluates this
// module again when the working directory changes or on /reload, so the set lives on the process, not the module.
const PAUSED_SESSIONS = Symbol.for('powercontext.pi.pausedSessions')
const processState = globalThis as { [PAUSED_SESSIONS]?: Set<string> }
const paused = (processState[PAUSED_SESSIONS] ??= new Set<string>())

export function createSessionCaptureControl(configured: boolean): SessionCaptureControl {
  const dispatch = new AsyncLocalStorage<{ sessionId: string; paused: boolean }>()
  const resuming = new Set<string>()
  const compacting = new Set<string>()

  const status = (sessionId: string): CaptureState => {
    const isPaused = paused.has(sessionId)
    return { configured, paused: isPaused, active: configured && !isPaused }
  }

  return {
    status,
    pause(sessionId) {
      const changed = !paused.has(sessionId)
      paused.add(sessionId)
      dispatch.enterWith({ sessionId, paused: true })
      return { state: status(sessionId), changed }
    },
    resume(sessionId, onTerminalInput) {
      const changed = paused.delete(sessionId)
      dispatch.enterWith({ sessionId, paused: false })
      if (changed && configured) {
        resuming.add(sessionId)
        if (onTerminalInput) {
          // The TUI executes commands during compaction but holds ordinary prompts until it replays the first
          // one through input. A new keystroke after compaction means the user is entering fresh input.
          const unsubscribe = onTerminalInput(() => {
            if (!compacting.has(sessionId)) {
              resuming.delete(sessionId)
              unsubscribe()
            }
            return undefined
          })
        } else {
          setImmediate(() => resuming.delete(sessionId))
        }
      }
      return { state: status(sessionId), changed }
    },
    allowsInput(sessionId, interactive) {
      if (interactive) {
        compacting.delete(sessionId)
        return !resuming.delete(sessionId) && status(sessionId).active
      }
      if (!configured || paused.has(sessionId)) return false
      // Earlier RPC lines may still be awaiting slash lookup or another input handler. Only later lines
      // in the same batch inherit the resume command's async context.
      const state = dispatch.getStore()
      return state?.sessionId === sessionId ? !state.paused : !resuming.has(sessionId)
    },
    setCompacting(sessionId, active) {
      if (active) compacting.add(sessionId)
      else compacting.delete(sessionId)
    },
    dispose: () => dispatch.disable(),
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
    || PC_COMMAND_TEXT.test(input.prompt)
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
