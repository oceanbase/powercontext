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
  /** Drops per-session pause state when a session shuts down. */
  clear?: (sessionId?: string) => void
}

const DEFAULT_SESSION_KEY = '__default__'
const PROCESS_PAUSED_SESSIONS_KEY = Symbol.for('powercontext.pi.capturePause.pausedSessions')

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

export function createCapturePauseController(
  pausedSessions: Set<string> = new Set<string>(),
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
    clear(sessionId?: string): void {
      pausedSessions.delete(normalizeSessionKey(sessionId))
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
  return createCapturePauseController(getProcessPausedSessions())
}

export function resetProcessCapturePauseState(): void {
  getProcessPausedSessions().clear()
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
