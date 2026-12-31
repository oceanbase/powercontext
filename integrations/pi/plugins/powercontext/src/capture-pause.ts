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

const PAUSED_SESSIONS = Symbol.for('powercontext.pi.capture-paused-sessions.v1')

/**
 * Pi creates the extension again when the session changes, and evaluates its modules again on `/reload`. The pause is
 * kept on the process, so neither one silently resumes a paused session.
 */
function pausedSessions(): Set<string> {
  const shared = globalThis as { [PAUSED_SESSIONS]?: Set<string> }
  return (shared[PAUSED_SESSIONS] ??= new Set())
}

export function isCapturePaused(sessionId: string): boolean {
  return pausedSessions().has(sessionId)
}

export function setCapturePaused(sessionId: string, paused: boolean): void {
  if (paused) pausedSessions().add(sessionId)
  else pausedSessions().delete(sessionId)
}

export interface TurnCapture {
  /** Fixes whether the turn that this input starts may be captured. */
  receive(sessionId: string, text: string): void
  /** Whether the turn that starts with this prompt may be captured. */
  take(sessionId: string, prompt: string): boolean
  /** Forgets inputs that never started a turn. */
  clear(): void
}

/**
 * Pi can compact the session, or run other extensions, between receiving an input and starting its turn. A pause or
 * resume in that time applies to the next input, so the decision is made when Pi receives the input.
 */
export function createTurnCapture(): TurnCapture {
  const received = new Map<string, boolean>()
  return {
    receive(sessionId, text) {
      received.set(text, !isCapturePaused(sessionId))
    },
    take(sessionId, prompt) {
      const decision = received.get(prompt)
      if (decision !== undefined) {
        received.delete(prompt)
        return decision
      }
      if (received.size === 0) return !isCapturePaused(sessionId)
      // A skill, a prompt template or another extension rewrote the input, so the prompt matches none of them exactly.
      // Its input is still among them; skip the capture unless every one of them arrived while capture was on.
      return [...received.values()].every(Boolean)
    },
    clear() {
      received.clear()
    },
  }
}
