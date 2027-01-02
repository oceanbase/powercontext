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

import { captureUserPrompt } from './capture.ts'
import { combineSignals, createTimeoutSignal, type PowerContextClient } from './client.ts'
import type { ResolvedConfig } from './config.ts'
import type { DiagnosticEvent } from './diagnostics.ts'
import type { PendingFlushResult } from './flush.ts'
import { validatePreparedContext } from './prepared-context.ts'
import { scrubSecrets } from './prompt-privacy.ts'
import { boundedRecallQuery } from './recall-query.ts'

export interface PluginRuntime {
  client: PowerContextClient
  config: ResolvedConfig
  resolveScope: (cwd: string) => Promise<string>
  recordCapture?: (scopeId: string, position: number) => void
  flushPending?: (lifecycleEvent: string, signal?: AbortSignal) => Promise<PendingFlushResult>
  diagnostic?: (event: string, error: unknown, extra?: Record<string, unknown>) => void
  observe?: (event: DiagnosticEvent) => void
}

// Pi recreates the plugin runtime on new_session/switch_session and can re-import extension modules with
// moduleCache: false, so process-scoped pause state lives on globalThis under a shared symbol.
const PAUSED_CAPTURE_SESSIONS_KEY = Symbol.for('powercontext.pi.pausedCaptureSessionIds')

function pausedCaptureSessions(): Set<string> {
  const store = globalThis as Record<PropertyKey, unknown>
  if (!(store[PAUSED_CAPTURE_SESSIONS_KEY] instanceof Set)) {
    store[PAUSED_CAPTURE_SESSIONS_KEY] = new Set<string>()
  }
  return store[PAUSED_CAPTURE_SESSIONS_KEY] as Set<string>
}

export function pausePromptCapture(value: string): void {
  pausedCaptureSessions().add(sessionId(value))
}

export function resumePromptCapture(value: string): void {
  pausedCaptureSessions().delete(sessionId(value))
}

export function resetPausedPromptCaptures(): void {
  pausedCaptureSessions().clear()
}

export function promptCaptureState(runtime: PluginRuntime, value: string): 'disabled' | 'paused' | 'active' {
  if (!runtime.config.capturePrompts) return 'disabled'
  return pausedCaptureSessions().has(sessionId(value)) ? 'paused' : 'active'
}

type LatchedCaptureDecision = {
  sessionId: string
  shouldCapture: boolean
  text: string
}

type LatchedCaptureSlots = {
  compacting?: LatchedCaptureDecision
  pending?: LatchedCaptureDecision
}

const latchedCaptureDecisions = new WeakMap<PluginRuntime, LatchedCaptureSlots>()

export function latchPromptCapture(runtime: PluginRuntime, value: string, text: string): void {
  const id = sessionId(value)
  const shouldCapture = promptCaptureState(runtime, id) === 'active'
  const slots = latchedCaptureDecisions.get(runtime) ?? {}
  slots.pending = { sessionId: id, shouldCapture, text: text.trim() }
  latchedCaptureDecisions.set(runtime, slots)
}

export function promotePromptCaptureForCompaction(runtime: PluginRuntime, reason?: string): void {
  if (reason === 'manual') {
    clearLatchedPromptCapture(runtime)
    return
  }
  const slots = latchedCaptureDecisions.get(runtime)
  if (!slots?.pending || slots.compacting) return
  slots.compacting = slots.pending
  delete slots.pending
}

export function clearPendingPromptCapture(runtime: PluginRuntime): void {
  const slots = latchedCaptureDecisions.get(runtime)
  if (!slots) return
  delete slots.pending
  if (!slots.compacting) latchedCaptureDecisions.delete(runtime)
}

export function clearLatchedPromptCapture(runtime: PluginRuntime): void {
  latchedCaptureDecisions.delete(runtime)
}

function consumePromptCaptureDecision(runtime: PluginRuntime, value: string, prompt: string): boolean {
  const id = sessionId(value)
  const slots = latchedCaptureDecisions.get(runtime)
  if (!slots) return promptCaptureState(runtime, id) === 'active'

  if (slots.compacting && slots.compacting.sessionId !== id) delete slots.compacting
  if (slots.pending && slots.pending.sessionId !== id) delete slots.pending

  let decision: LatchedCaptureDecision | undefined
  const normalized = prompt.trim()
  if (slots.compacting && slots.pending) {
    if (slots.pending.text === normalized && slots.compacting.text !== normalized) {
      decision = slots.pending
      delete slots.pending
    } else {
      decision = slots.compacting
      delete slots.compacting
    }
  } else if (slots.compacting) {
    decision = slots.compacting
    delete slots.compacting
  } else if (slots.pending) {
    decision = slots.pending
    delete slots.pending
  }

  if (!slots.compacting && !slots.pending) latchedCaptureDecisions.delete(runtime)
  return decision ? decision.shouldCapture : promptCaptureState(runtime, id) === 'active'
}

export interface BeforeAgentStartInput {
  prompt: string
  systemPrompt: string
  cwd: string
  sessionId: string
  branch: unknown
  signal?: AbortSignal
  runtime: PluginRuntime
}

function nextTurnId(branch: unknown): string {
  if (!Array.isArray(branch)) return '1'
  const userMessages = branch.filter((entry) => {
    if (!entry || typeof entry !== 'object') return false
    const message = (entry as { message?: unknown }).message
    return Boolean(message && typeof message === 'object' && (message as { role?: unknown }).role === 'user')
  }).length
  return String(userMessages + 1)
}

function sessionId(value: string): string {
  return value.trim() || 'unknown'
}

export function formatUntrustedContext(content: string): string {
  return `PowerContext host-supplied context.\n\n${content}`
}

export async function recallBeforeAgentStart(input: BeforeAgentStartInput): Promise<{ systemPrompt: string } | undefined> {
  const prompt = input.prompt.trim()
  const { promptRecall } = input.runtime.config
  // Use the decision latched when Pi received the input (before pre-prompt compaction), or live state when called directly.
  // A pause or resume during compaction, Scope resolution, or recall only affects subsequent inputs.
  const shouldCapture = consumePromptCaptureDecision(input.runtime, input.sessionId, prompt)
  if (!prompt || (!promptRecall && !shouldCapture)) return undefined

  let scopeId: string
  try {
    scopeId = await input.runtime.resolveScope(input.cwd)
  } catch (error) {
    try {
      input.runtime.diagnostic?.(promptRecall ? 'context_prepare' : 'capture_source', error)
    } catch {
      // Diagnostics are best effort and must not affect the turn.
    }
    return undefined
  }

  try {
    const signals = [createTimeoutSignal(input.runtime.config.httpBudgetMs)]
    if (input.signal) signals.push(input.signal)
    const signal = combineSignals(signals)
    const safePrompt = scrubSecrets(prompt, input.runtime.config.authorization)
    if (safePrompt !== prompt) {
      try {
        input.runtime.observe?.({ event: 'capture_source', outcome: 'skipped', reason: 'sensitive_content' })
      } catch {
        // Diagnostic delivery must not change preparation or capture behavior.
      }
    }
    let content: string | undefined
    // Behind the gateway, Core rejects any prepared-context block that the gateway did not inject itself.
    if (promptRecall) {
      try {
        const response = await input.runtime.client.request('prepare_context', {
          scope_id: scopeId,
          query: boundedRecallQuery(safePrompt),
          max_bytes: input.runtime.config.maxBytes,
          ...(input.runtime.config.contextAssembly === undefined ? {} : { assembly: input.runtime.config.contextAssembly }),
        }, signal)
        const prepared = validatePreparedContext(
          response.kind === 'json' ? response.value : undefined,
          input.runtime.config.maxBytes,
        )
        content = prepared.status === 'ready' && typeof prepared.content === 'string' ? prepared.content : undefined
      } catch (error) {
        // Recall is an optional augmentation and must not block Pi.
        try {
          input.runtime.diagnostic?.('context_prepare', error)
        } catch {
          // Diagnostics are best effort and must not affect the turn.
        }
      }
    }

    const recalled = content ? { systemPrompt: `${input.systemPrompt}\n\n${formatUntrustedContext(content)}` } : undefined
    if (!shouldCapture) return recalled

    const position = await captureUserPrompt({
      client: input.runtime.client,
      config: input.runtime.config,
      scopeId,
      prompt,
      cwd: input.cwd,
      sessionId: sessionId(input.sessionId),
      turnId: nextTurnId(input.branch),
      signal,
      onFlushFailure: (position) => input.runtime.recordCapture?.(scopeId, position),
      onFailure: (event, error) => input.runtime.diagnostic?.(event, error),
    })
    if (position !== undefined && !input.runtime.config.flushOnCapture) {
      input.runtime.recordCapture?.(scopeId, position)
    }

    return recalled
  } catch {
    return undefined
  }
}
