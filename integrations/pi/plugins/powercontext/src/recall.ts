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
import { resolveCapturePauseController, type CapturePauseController } from './capture-control.ts'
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
  captureControl?: CapturePauseController
  recordCapture?: (scopeId: string, position: number) => void
  flushPending?: (lifecycleEvent: string, signal?: AbortSignal) => Promise<PendingFlushResult>
  diagnostic?: (event: string, error: unknown, extra?: Record<string, unknown>) => void
  observe?: (event: DiagnosticEvent) => void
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
  const { promptRecall, capturePrompts } = input.runtime.config
  const normalizedSessionId = sessionId(input.sessionId)
  const controller = resolveCapturePauseController(input.runtime)
  // Bind capture eligibility to the input-receipt snapshot when available (preserving decisions across
  // pre-turn auto-compaction), otherwise fall back to the session's current pause state at turn start.
  const pausedForTurn = controller.consumeInputPaused
    ? controller.consumeInputPaused(normalizedSessionId, prompt)
    : controller.isPaused(normalizedSessionId)
  const captureEnabledForTurn = capturePrompts && !pausedForTurn
  if (!prompt || (!promptRecall && !captureEnabledForTurn)) return undefined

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

    if (captureEnabledForTurn) {
      const position = await captureUserPrompt({
        client: input.runtime.client,
        config: input.runtime.config,
        scopeId,
        prompt,
        cwd: input.cwd,
        sessionId: normalizedSessionId,
        turnId: nextTurnId(input.branch),
        signal,
        onFlushFailure: (position) => input.runtime.recordCapture?.(scopeId, position),
        onFailure: (event, error) => input.runtime.diagnostic?.(event, error),
      })
      if (position !== undefined && !input.runtime.config.flushOnCapture) {
        input.runtime.recordCapture?.(scopeId, position)
      }
    }

    return content ? { systemPrompt: `${input.systemPrompt}\n\n${formatUntrustedContext(content)}` } : undefined
  } catch {
    return undefined
  }
}
