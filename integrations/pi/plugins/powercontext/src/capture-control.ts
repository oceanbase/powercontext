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

export interface CapturePauseController {
  isPaused: (sessionId?: string) => boolean
  /** Marks automatic capture paused for the session; returns true if it was already paused. */
  pause: (sessionId?: string) => boolean
  /** Clears the session pause; returns true if the session was previously paused. */
  resume: (sessionId?: string) => boolean
  /**
   * Snapshots the session's pause state when Pi receives user input, before
   * automatic compaction or other pre-turn work can delay `before_agent_start`.
   */
  recordInput?: (sessionId: string | undefined, text: string) => void
  /**
   * Consumes the snapshotted pause state for the matching pending input, or
   * falls back to the current session pause state when no input was recorded.
   */
  consumeInputPaused?: (sessionId: string | undefined, prompt: string) => boolean
  /** Drops pending input snapshots for a session without altering its pause state. */
  clearPendingInputs?: (sessionId?: string) => void
  /** Drops per-session pause state and pending input snapshots when a session shuts down. */
  clear?: (sessionId?: string) => void
}

interface PendingInputDecision {
  text: string
  paused: boolean
}

const DEFAULT_SESSION_KEY = '__default__'
const MAX_PENDING_INPUTS_PER_SESSION = 32
const PROCESS_PAUSED_SESSIONS_KEY = Symbol.for('powercontext.pi.capturePause.pausedSessions')
const PROCESS_PENDING_INPUTS_KEY = Symbol.for('powercontext.pi.capturePause.pendingInputs')

function normalizeSessionKey(sessionId?: string): string {
  const trimmed = sessionId?.trim()
  return trimmed ? trimmed : DEFAULT_SESSION_KEY
}

function getProcessPausedSessions(): Set<string> {
  const store = globalThis as Record<symbol, unknown>
  const existing = store[PROCESS_PAUSED_SESSIONS_KEY]
  if (existing instanceof Set) {
    return existing as Set<string>
  }
  const created = new Set<string>()
  store[PROCESS_PAUSED_SESSIONS_KEY] = created
  return created
}

function getProcessPendingInputs(): Map<string, PendingInputDecision[]> {
  const store = globalThis as Record<symbol, unknown>
  const existing = store[PROCESS_PENDING_INPUTS_KEY]
  if (existing instanceof Map) {
    return existing as Map<string, PendingInputDecision[]>
  }
  const created = new Map<string, PendingInputDecision[]>()
  store[PROCESS_PENDING_INPUTS_KEY] = created
  return created
}

export function createCapturePauseController(
  pausedSessions: Set<string> = new Set<string>(),
  pendingInputs: Map<string, PendingInputDecision[]> = new Map<string, PendingInputDecision[]>(),
): CapturePauseController {
  return {
    isPaused(sessionId?: string): boolean {
      return pausedSessions.has(normalizeSessionKey(sessionId))
    },
    pause(sessionId?: string): boolean {
      const key = normalizeSessionKey(sessionId)
      const wasPaused = pausedSessions.has(key)
      pausedSessions.add(key)
      return wasPaused
    },
    resume(sessionId?: string): boolean {
      const key = normalizeSessionKey(sessionId)
      return pausedSessions.delete(key)
    },
    recordInput(sessionId: string | undefined, text: string): void {
      const key = normalizeSessionKey(sessionId)
      const queue = pendingInputs.get(key) ?? []
      queue.push({ text: text.trim(), paused: pausedSessions.has(key) })
      if (queue.length > MAX_PENDING_INPUTS_PER_SESSION) {
        queue.splice(0, queue.length - MAX_PENDING_INPUTS_PER_SESSION)
      }
      pendingInputs.set(key, queue)
    },
    consumeInputPaused(sessionId: string | undefined, prompt: string): boolean {
      const key = normalizeSessionKey(sessionId)
      const queue = pendingInputs.get(key)
      if (!queue || queue.length === 0) {
        return pausedSessions.has(key)
      }
      const normalizedPrompt = prompt.trim()
      const matchIndex = queue.findIndex((entry) => entry.text === normalizedPrompt)
      if (matchIndex !== -1) {
        const matched = queue[matchIndex]!
        queue.splice(0, matchIndex + 1)
        if (queue.length === 0) {
          pendingInputs.delete(key)
        }
        return matched.paused
      }
      const latest = queue[queue.length - 1]!
      pendingInputs.delete(key)
      return latest.paused
    },
    clearPendingInputs(sessionId?: string): void {
      pendingInputs.delete(normalizeSessionKey(sessionId))
    },
    clear(sessionId?: string): void {
      const key = normalizeSessionKey(sessionId)
      pausedSessions.delete(key)
      pendingInputs.delete(key)
    },
  }
}

/**
 * Returns a controller backed by a process-wide Set keyed by session ID.
 * Pi reloads extensions on session switches (`new_session`, `switch_session`,
 * `fork`, `reload`) with jiti `moduleCache: false`, so storing paused session
 * IDs on `globalThis` preserves each session's pause across in-process
 * switches while keeping new sessions at their configured defaults.
 */
export function getProcessCapturePauseController(): CapturePauseController {
  return createCapturePauseController(getProcessPausedSessions(), getProcessPendingInputs())
}

export function resetProcessCapturePauseState(): void {
  getProcessPausedSessions().clear()
  getProcessPendingInputs().clear()
}

const fallbackControllers = new WeakMap<object, CapturePauseController>()

export function resolveCapturePauseController(
  runtime: { captureControl?: CapturePauseController },
): CapturePauseController {
  if (runtime.captureControl) return runtime.captureControl
  let controller = fallbackControllers.get(runtime)
  if (!controller) {
    controller = createCapturePauseController()
    fallbackControllers.set(runtime, controller)
  }
  return controller
}
