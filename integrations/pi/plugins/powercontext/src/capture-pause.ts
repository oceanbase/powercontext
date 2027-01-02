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
  /** Notes that Pi began to compact the session before the turn of the input it is processing. */
  delay(): void
  /** Whether the turn that starts with this prompt may be captured. */
  take(sessionId: string, prompt: string): boolean
  /** Forgets inputs that never started a turn. */
  clear(): void
}

interface Received {
  capture: boolean
  /** Pi accepted the input and compacts the session before its turn. */
  delayed: boolean
  /** Another input arrived although nothing delayed this one, so it most likely never starts a turn. */
  superseded: boolean
}

/** Whether Pi expands this input into this prompt, which starts with the skill's block and ends with the arguments. */
function invokesSkill(text: string, prompt: string): boolean {
  const match = /^\/skill:([^ ]+)(?: ([\s\S]*))?$/.exec(text)
  if (!match) return false
  const args = match[2]?.trim()
  return prompt.startsWith(`<skill name="${match[1]}" `) && prompt.endsWith(args ? `</skill>\n\n${args}` : '</skill>')
}

/**
 * Pi can compact the session, or run other extensions, between receiving an input and starting its turn. A pause or
 * resume in that time applies to the next input, so the decision is made when Pi receives the input.
 *
 * Pi does not report an input that it rejects, for example because the user is not logged in, or that another extension
 * handles. Such an input must not permit the capture of a later one, even when both have the same text.
 */
export function createTurnCapture(): TurnCapture {
  const received = new Map<string, Received>()
  return {
    receive(sessionId, text) {
      for (const input of received.values()) input.superseded = !input.delayed
      received.set(text, { capture: !isCapturePaused(sessionId), delayed: false, superseded: false })
    },
    delay() {
      for (const input of received.values()) input.delayed = !input.superseded
    },
    take(sessionId, prompt) {
      const matches = [...received].filter(([text]) => text === prompt || invokesSkill(text, prompt))
      const match = matches.find(([, input]) => !input.superseded)
      if (match) {
        received.delete(match[0])
        return match[1].capture
      }
      if (received.size === 0) return !isCapturePaused(sessionId)
      // No waiting input identifies the prompt: a prompt template or another extension rewrote one, or a superseded
      // input with the same text was only slow to start. Skip the capture unless every input that can have started this
      // turn arrived while capture was on.
      const inputs = [...received.values()]
      const waiting = inputs.filter((input) => !input.superseded)
      const candidates = [...matches.map(([, input]) => input), ...waiting]
      return (candidates.length > 0 ? candidates : inputs).every((input) => input.capture)
    },
    clear() {
      received.clear()
    },
  }
}
