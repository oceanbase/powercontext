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

import type { UserMessage } from '@deepseek-ai/dsh-session'
import { combineSignals, type PowerContextClient } from './client.ts'
import type { ResolvedConfig } from './config.ts'
import { captureUserPrompt } from './capture.ts'
import { logSafely, reportFailure } from './diagnostics.ts'
import { InvalidResponseError, PLUGIN_NAME, TransportError } from './errors.ts'
import { validatePreparedContext } from './prepared-context.ts'
import { boundedRecallQuery } from './recall-query.ts'
import type { SessionRecallState } from './recall-state.ts'
import { formatScopeRouting, sessionCwd } from './scope.ts'
import { scrubSecrets } from './prompt-privacy.ts'
import { cancellationReason, type RuntimeStatus, type StatusAttempt, type SkipReason } from './status.ts'

export interface TextBlock {
  readonly type: string
  readonly text?: string
}

export type PromptMessage = Pick<UserMessage, 'content' | 'source'>

export interface EnterDecision {
  kind: 'enter'
  messages: unknown[]
  startsRequestSeries?: true
}

export type PreStepDecision = { kind: 'reject' } | EnterDecision | { kind: string; messages?: unknown[] }

export const POWERCONTEXT_SNAPSHOT_SECTION = 'PowerContext'
export const SCOPE_ROUTING_SNAPSHOT_SECTION = 'PowerContext Scope routing'
export type PowerContextSnapshotSection =
  | typeof POWERCONTEXT_SNAPSHOT_SECTION
  | typeof SCOPE_ROUTING_SNAPSHOT_SECTION

const POWERCONTEXT_SNAPSHOT_SECTIONS: ReadonlySet<string> = new Set([
  POWERCONTEXT_SNAPSHOT_SECTION,
  SCOPE_ROUTING_SNAPSHOT_SECTION,
])

const HOST_NOTIFICATION_KINDS: ReadonlySet<string> = new Set([
  'subagent-settled',
  'subagent-result',
  'host-notification',
  'system-notification',
])

export interface RecallInput {
  messages: PromptMessage[]
  next: () => Promise<PreStepDecision>
  cwd?: string
  sessionId: string
  turnId: string
  signal?: AbortSignal
  client: PowerContextClient
  config: ResolvedConfig
  resolveScope: (cwd?: string, signal?: AbortSignal) => Promise<string | undefined>
  wrapContent: (text: string) => unknown
  wrapScope?: (text: string) => unknown
  recallState?: SessionRecallState
  pruneSessionSnapshots?: (supersededSections: ReadonlySet<PowerContextSnapshotSection>) => void
  log: (event: Record<string, unknown>) => void
  status?: RuntimeStatus
}

function messageText(message: unknown): string {
  if (!message || typeof message !== 'object') return ''
  const content = (message as { content?: unknown }).content
  if (!Array.isArray(content)) return ''
  return content
    .filter((block): block is TextBlock & { readonly text: string } => (
      !!block && typeof block === 'object'
      && (block as TextBlock).type === 'text' && typeof (block as TextBlock).text === 'string'
    ))
    .map((block) => block.text)
    .join('')
    .trim()
}

function messagesToText(messages: readonly unknown[]): string {
  return messages
    .map(messageText)
    .filter(Boolean)
    .join('\n\n')
}

function isRuntimeContextSnapshot(message: unknown): boolean {
  if (!message || typeof message !== 'object') return false
  const source = (message as { source?: unknown }).source
  if (!source || typeof source !== 'object') return false
  const value = source as { kind?: unknown; plugin?: unknown; form?: unknown }
  return value.kind === 'runtime-context'
    || value.kind === 'plugin'
    && value.plugin === '@deepseek-ai/dsh-system-prompt'
    && value.form === 'snapshot'
}

function isHostSkillMessage(message: unknown): boolean {
  if (!message || typeof message !== 'object') return false
  const source = (message as { source?: unknown }).source
  if (!source || typeof source !== 'object') return false
  const kind = (source as { kind?: unknown }).kind
  return kind === 'skill-catalog' || kind === 'skill-invocation'
}

function isHostNotificationMessage(message: unknown): boolean {
  if (!message || typeof message !== 'object') return false
  const source = (message as { source?: unknown }).source
  if (!source || typeof source !== 'object') return false
  const kind = (source as { kind?: unknown }).kind
  return typeof kind === 'string' && HOST_NOTIFICATION_KINDS.has(kind)
}

export function isPowerContextSnapshot(
  message: unknown,
  sections: ReadonlySet<string> = POWERCONTEXT_SNAPSHOT_SECTIONS,
): boolean {
  if (!message || typeof message !== 'object') return false
  const source = (message as { source?: unknown }).source
  if (!source || typeof source !== 'object') return false
  const value = source as { kind?: unknown; plugin?: unknown; form?: unknown; sections?: unknown }
  const isPowerContextPlugin = value.kind === `plugin:${PLUGIN_NAME}`
    || (value.kind === 'plugin' && value.plugin === PLUGIN_NAME)
  if (!isPowerContextPlugin || value.form !== 'snapshot' || !Array.isArray(value.sections)) return false
  return value.sections.some((section) => (
    !!section && typeof section === 'object'
    && typeof (section as { name?: unknown }).name === 'string'
    && sections.has((section as { name: string }).name)
  ))
}

export function replaceSupersededSnapshots(
  messages: readonly unknown[],
  additions: readonly unknown[],
  supersededSections: ReadonlySet<string>,
): unknown[] {
  if (supersededSections.size === 0) return [...messages, ...additions]
  return [
    ...messages.filter((message) => !isPowerContextSnapshot(message, supersededSections)),
    ...additions,
  ]
}

export function pruneSupersededSnapshotsInPlace(
  messages: unknown[],
  supersededSections: ReadonlySet<string>,
): number {
  if (supersededSections.size === 0) return 0
  let removed = 0
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (isPowerContextSnapshot(messages[index], supersededSections)) {
      messages.splice(index, 1)
      removed += 1
    }
  }
  return removed
}

export function messagesToQuery(messages: readonly unknown[]): string {
  return messagesToText(messages.filter((message) => (
    !isRuntimeContextSnapshot(message)
    && !isHostSkillMessage(message)
    && !isHostNotificationMessage(message)
    && !isPowerContextSnapshot(message)
  )))
}

export function messagesToUserPrompt(messages: readonly unknown[]): string {
  return messagesToText(messages.filter((message) => {
    if (!message || typeof message !== 'object') return false
    const source = (message as { source?: unknown }).source
    return !!source && typeof source === 'object' && (source as { kind?: unknown }).kind === 'user'
  }))
}

export function formatUntrustedContext(content: string): string {
  return `PowerContext context prepared for this request, superseding earlier PowerContext context snapshots.\n\n${content}`
}

async function recallContent(input: RecallInput, query: string, scopeId: string,
  observation?: StatusAttempt): Promise<{ content: string | undefined; completed: boolean }> {
  observation?.record('prepare', { state: 'running' })
  let response: { status: number; requestId?: string } | undefined
  try {
    if (input.signal?.aborted) throw new TransportError('', input.signal.reason)
    const result = await input.client.request('prepare_context', {
      scope_id: scopeId,
      query: boundedRecallQuery(scrubSecrets(query, input.config.authorization)),
      max_bytes: input.config.maxBytes,
      ...(input.config.contextAssembly === undefined ? {} : { assembly: input.config.contextAssembly }),
    }, input.signal)
    response = result
    if (input.signal?.aborted) throw new TransportError('', input.signal.reason)
    const prepared = validatePreparedContext(
      result.kind === 'json' ? result.value : undefined,
      '/v1/context/prepare',
      input.config.maxBytes,
    )
    if (prepared.status === 'empty') {
      observation?.record('prepare', { state: 'empty', http_status: result.status, content_bytes: 0 })
      logSafely(input.log, { event: 'context_prepare', outcome: 'empty', http_status: 200, context_status: 'empty', content_bytes: 0 })
      return { content: undefined, completed: true }
    }
    logSafely(input.log, { event: 'context_prepare', outcome: 'ready', http_status: 200, context_status: 'ready', content_bytes: prepared.content_bytes })
    observation?.record('prepare', { state: 'ready', http_status: result.status, content_bytes: prepared.content_bytes })
    return { content: prepared.content ?? undefined, completed: true }
  } catch (error) {
    const observedError = error instanceof InvalidResponseError && response
      ? new InvalidResponseError(error.path, response.requestId, response.status, error.issue) : error
    observation?.fail('prepare', observedError, false, input.signal)
    reportFailure(input.log, 'context_prepare', error)
    return { content: undefined, completed: false }
  }
}

export async function runRecallPreStep(input: RecallInput): Promise<PreStepDecision> {
  const observation = input.status?.begin(input.sessionId, input.cwd, input.turnId)
  const skipAll = (reason: SkipReason) => {
    for (const stage of ['scope', 'prepare', 'capture', 'flush', 'injection'] as const) observation?.skip(stage, reason)
  }
  let downstream: PreStepDecision
  try {
    downstream = await input.next()
  } catch (error) {
    for (const stage of ['scope', 'prepare', 'capture', 'flush'] as const) observation?.skip(stage, 'downstream_failed')
    observation?.record('injection', { state: 'unavailable', code: 'downstream_failed',
      message: 'The downstream pre-step failed; no PowerContext message was appended.' })
    throw error
  }
  if (downstream.kind !== 'enter') {
    skipAll('downstream_rejected')
    return downstream
  }
  // Own the deadline through the operation; composed timeout signals can lose it during GC.
  const deadline = new AbortController()
  const timer = setTimeout(() => deadline.abort(new DOMException('Automatic operation timed out', 'TimeoutError')),
    input.config.timeoutMs)
  try {
    const signal = combineSignals([
      ...(input.signal ? [input.signal] : []),
      deadline.signal,
    ])
    const automaticInput = { ...input, signal }
    if (signal.aborted) {
      skipAll(cancellationReason(signal))
      return downstream
    }
    const messages = downstream.messages ?? []
    if (messages.length === 0) {
      skipAll('no_messages')
      return downstream
    }
    const query = messagesToQuery(messages)
    if (!query) {
      skipAll('empty_input')
      return downstream
    }
    const userPrompt = messagesToUserPrompt(messages)
    const recalled = await recallThenCapture(automaticInput, query, userPrompt, observation)
    // Behind a gateway the latest user message that is not a standalone host reminder is the turn: any appended
    // message would replace the prompt as the gateway's recall query, injection target and captured user text. The
    // Scope routing goes to the session's runtime context instead, which DSH sends as such a reminder.
    if (!input.config.promptRecall) {
      observation?.skip('injection', 'recall_disabled')
      return downstream
    }
    if (recalled.alreadyRecalled) {
      observation?.skip('injection', 'already_recalled')
      return downstream
    }
    if (recalled.content) observation?.record('injection', { state: 'running' })
    // The automatic deadline only bounds waiting; host cancellation still withdraws results that settled in time.
    const cancelled = input.signal?.aborted === true
    if ((!recalled.scopeId && !recalled.content) || cancelled) {
      observation?.skip('injection', cancelled ? cancellationReason(input.signal)
        : signal.aborted ? cancellationReason(signal) : 'no_prepared_content')
      return downstream
    }
    try {
      if (input.signal?.aborted) throw new TransportError('', input.signal.reason)
      const additions = []
      const supersededSections = new Set<PowerContextSnapshotSection>()
      if (recalled.scopeId && input.wrapScope) {
        additions.push(input.wrapScope(formatScopeRouting(recalled.scopeId, input.cwd)))
        supersededSections.add(SCOPE_ROUTING_SNAPSHOT_SECTION)
      }
      if (recalled.content) {
        additions.push(input.wrapContent(formatUntrustedContext(recalled.content)))
        supersededSections.add(POWERCONTEXT_SNAPSHOT_SECTION)
      }
      if (input.pruneSessionSnapshots && supersededSections.size > 0) {
        try {
          input.pruneSessionSnapshots(supersededSections)
        } catch {
          // Session history pruning is fail-open; current-step replacement still applies.
        }
      }
      const decision = {
        ...downstream,
        messages: replaceSupersededSnapshots(downstream.messages ?? [], additions, supersededSections),
      }
      if (input.config.promptRecallMode === 'once' && recalled.scopeId && recalled.prepareCompleted) {
        input.recallState?.markRecalled(input.sessionId, recalled.scopeId)
      }
      if (recalled.content) observation?.record('injection', { state: 'appended' })
      else observation?.skip('injection', 'no_prepared_content')
      return decision
    } catch (error) {
      observation?.record('injection', { state: 'unavailable', code: 'message_wrap_failed',
        message: 'The host message wrapper failed; no PowerContext message was appended.' })
      reportFailure(input.log, 'context_inject', error)
      return downstream
    }
  } finally {
    clearTimeout(timer)
  }
}

async function recallThenCapture(
  input: RecallInput,
  query: string,
  userPrompt: string,
  observation?: StatusAttempt,
): Promise<{ scopeId?: string; content?: string; prepareCompleted?: boolean; alreadyRecalled?: boolean }> {
  let scopeId: string | undefined
  observation?.record('scope', { state: 'running' })
  try {
    if (input.signal?.aborted) throw new TransportError('', input.signal.reason)
    scopeId = await input.resolveScope(input.cwd, input.signal)
    if (input.signal?.aborted) throw new TransportError('', input.signal.reason)
  } catch (error) {
    observation?.fail('scope', error, false, input.signal)
    for (const stage of ['prepare', 'capture', 'flush'] as const) observation?.skip(stage, 'scope_failed')
    reportFailure(input.log, 'scope_resolve', error)
    return {}
  }
  if (!scopeId) {
    for (const stage of ['scope', 'prepare', 'capture', 'flush'] as const) observation?.skip(stage, 'scope_unresolved')
    logSafely(input.log, { event: 'scope_resolve', outcome: 'skipped', reason: 'scope_unresolved' })
    return {}
  }
  observation?.scope(scopeId)
  const alreadyRecalled = input.config.promptRecall
    && input.config.promptRecallMode === 'once'
    && input.recallState?.hasRecalled(input.sessionId, scopeId) === true
  if (!input.config.promptRecall) observation?.skip('prepare', 'recall_disabled')
  else if (alreadyRecalled) observation?.skip('prepare', 'already_recalled')
  const prepared = input.config.promptRecall && !alreadyRecalled
    ? await recallContent(input, query, scopeId, observation)
    : { content: undefined, completed: false }
  // Preparation results are final once they settle before the deadline; later capture/flush cannot withdraw them.
  const settled = input.signal?.aborted
    ? {}
    : { scopeId, content: prepared.content, prepareCompleted: prepared.completed, alreadyRecalled }
  observation?.skip('capture', input.signal?.aborted ? cancellationReason(input.signal) : 'no_user_text')
  observation?.skip('flush', 'capture_skipped')
  if (userPrompt && !input.signal?.aborted) {
    try {
      await captureUserPrompt({
        client: input.client,
        config: input.config,
        scopeId,
        prompt: userPrompt,
        cwd: sessionCwd(input.cwd),
        sessionId: input.sessionId,
        turnId: input.turnId,
        signal: input.signal,
        log: input.log,
        observation,
      })
    } catch (error) {
      observation?.fail('capture', error, true, input.signal)
      reportFailure(input.log, 'capture_content_source', error)
    }
  }
  return settled
}
