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
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent'
import { PowerContextClient } from '../src/client.ts'
import { registerCommands } from '../src/commands.ts'
import { resolveConfig } from '../src/config.ts'
import { configurationWarning, showConfigurationWarning } from '../src/config-notice.ts'
import { createPendingSourceFlusher } from '../src/flush.ts'
import { createDiagnosticEmitter, diagnosticWriter, failureEvent } from '../src/diagnostics.ts'
import { recallBeforeAgentStart, type PluginRuntime } from '../src/recall.ts'
import { resolveScopeId } from '../src/scope.ts'
import { registerTools } from '../src/tools.ts'
import { GUIDANCE } from '../src/guidance.ts'

/** The gateway prepares once per user message and captures turns per conversation named by this header. */
const CONVERSATION_HEADER = 'X-PowerContext-Conversation-ID'
// The gateway accepts 1-256 visible ASCII characters and ignores anything else.
const CONVERSATION_ID = /^[\x21-\x7e]{1,256}$/
/** Marks a model request that is not a conversation turn, so the gateway neither prepares, injects nor captures it. */
const TURN_HEADER = 'X-PowerContext-Turn'
/** Selects the Scope in which the gateway prepares, checks and captures a request, instead of its default Scope. */
const SCOPE_HEADER = 'X-PowerContext-Scope-ID'
// The gateway rejects a Scope header outside 1-256 visible ASCII characters or with a comma, so such an ID is not sent.
const GATEWAY_SCOPE_ID = /^[\x21-\x2b\x2d-\x7e]{1,256}$/
/**
 * Registered as a configured header of the gateway provider. Pi adds a provider's configured headers only to the
 * requests it prepares with that provider's configuration, so the header marks such a request whatever model the
 * session selects meanwhile, which the headers hook cannot tell. The hook removes it, so it is never sent.
 */
const GATEWAY_REQUEST_MARKER = 'x-powercontext-pi-gateway-request'

// Pi can replace the extension instance on reload and on session switch.
// Keep only paused IDs and one-use input decisions for the life of this host.
// A new process starts empty, even when it reopens the same session file.
const CAPTURE_STATE = Symbol.for('powercontext.pi.capture.v1')
interface CaptureState {
  paused: Set<string>
  inputs?: CaptureInputs
}

type Session = ExtensionContext['sessionManager']
interface PendingInputs {
  sessionId: string
  total: number
  paused: number
}

// Pi 0.82 has no common event ID. An extension may handle one input without
// starting a turn, then reuse its attachments on another prompt. Bind each
// decision to the prompt's async continuation and never to its images or text.
class CaptureInputs {
  private readonly current = new AsyncLocalStorage<{ group: PendingInputs; paused: boolean; used: boolean }>()
  private readonly pending = new WeakMap<Session, PendingInputs>()

  begin(session: Session, paused: boolean): void {
    const sessionId = session.getSessionId()
    let group = this.pending.get(session)
    if (!group || group.sessionId !== sessionId) {
      group = { sessionId, total: 0, paused: 0 }
      this.pending.set(session, group)
    }
    group.total++
    if (paused) group.paused++
    this.current.enterWith({ group, paused, used: false })
  }

  consume(session: Session, images: readonly unknown[] | undefined): boolean {
    const input = this.current.getStore()
    const group = this.pending.get(session)
    if (!group || group.sessionId !== session.getSessionId()) return false
    if (input && (input.used || input.group !== group)) return false
    // Each input can start at most once. After all starts, even ambiguous
    // pauses cannot affect the next group of overlapping prompts.
    if (--group.total === 0) this.pending.delete(session)
    if (!input) {
      // An earlier handler can make Pi await input outside our async context.
      // Pi preserves a supplied list across transforms (images ?? previousImages),
      // so a list-free prompt can never be one of our paused inputs.
      return !images || group.paused === 0
    }
    input.used = true
    if (input.paused) group.paused--
    return !input.paused
  }
}

function createRuntime(capture: CaptureState): PluginRuntime {
  const config = resolveConfig()
  const client = new PowerContextClient({
    baseUrl: config.baseUrl,
    allowInsecureHttp: config.allowInsecureHttp,
    authorization: config.authorization,
    requestTimeoutMs: config.requestTimeoutMs,
  })
  const emitDiagnostic = createDiagnosticEmitter(diagnosticWriter(config.diagnostics))
  const diagnostic = (event: string, error: unknown, extra: Record<string, unknown> = {}) => {
    const failure = failureEvent(event, error)
    if (failure) {
      emitDiagnostic({
        component: 'powercontext.pi',
        ...failure,
        ...(extra.lifecycle_event ? { failure_class: failure.outcome } : {}),
        ...extra,
      })
    }
  }
  const flusher = createPendingSourceFlusher(client, config, diagnostic)
  return {
    client,
    config,
    pausedCaptureSessions: capture.paused,
    resolveScope(cwd) {
      return resolveScopeId(client, cwd, config.scopeId)
    },
    recordCapture: (scopeId, position) => flusher.record(scopeId, position),
    flushPending: (lifecycleEvent, signal) => flusher.flush(lifecycleEvent, signal),
    diagnostic,
    observe: emitDiagnostic,
  }
}

export default function powercontextPi(pi: ExtensionAPI): void {
  const host = globalThis as typeof globalThis & { [CAPTURE_STATE]?: CaptureState }
  const capture: CaptureState = host[CAPTURE_STATE] ??= { paused: new Set<string>() }
  let runtime: PluginRuntime | undefined
  try {
    runtime = createRuntime(capture)
  } catch (error) {
    // Invalid local configuration must not prevent Pi from starting. Pi's UI is not available yet while it loads
    // extensions, so the warning waits for the session to start.
    const warning = configurationWarning(error)
    // Pi loads the extension again for every session, so this flag lasts for one session. Pi 0.82.1 in RPC mode sends
    // session_start twice for a session that replaces another.
    let shown = false
    pi.on('session_start', (_event, ctx) => {
      if (shown) return
      shown = true
      showConfigurationWarning(ctx, warning)
    })
  }

  if (runtime) {
    registerTools(pi, runtime)
    registerCommands(pi, runtime)
  }

  // Compaction and branch summaries are standalone model requests inside the Pi session. They are not turns of the
  // gateway conversation, so they carry no conversation header and are marked internal. Pi emits no end event for a
  // cancelled or failed summary, so the next agent turn also ends the summary window.
  let summarizing = false
  // The workspace Scope sent to the gateway provider, resolved once per user message so a changed binding applies to
  // the next prompt and every request of one prompt's tool loop uses the same Scope.
  let gatewayScope: { cwd: string; scopeId: Promise<string | undefined> } | undefined

  if (runtime?.config.capturePrompts) {
    pi.on('input', (event, ctx) => {
      const sessionId = ctx.sessionManager.getSessionId()
      const paused = capture.paused.has(sessionId)
      capture.inputs ??= new CaptureInputs()
      capture.inputs.begin(ctx.sessionManager, paused)
      // Preserve text and attachments. Only a paused text-only input needs
      // an empty list for the conservative fallback in consume().
      if (paused && !event.images) return { action: 'transform', text: event.text, images: [] }
      return { action: 'continue' }
    })
  }

  pi.on('before_agent_start', async (event, ctx) => {
    summarizing = false
    if (!runtime) return undefined
    const systemPrompt = `${event.systemPrompt}\n\n${GUIDANCE}`
    const sessionId = ctx.sessionManager.getSessionId()
    const captureAtInput = capture.inputs?.consume(ctx.sessionManager, event.images)
    const recalled = await recallBeforeAgentStart({
      prompt: event.prompt,
      systemPrompt,
      cwd: ctx.cwd,
      sessionId,
      captureAtInput,
      branch: ctx.sessionManager.getBranch(),
      signal: ctx.signal,
      runtime,
    })
    return recalled ?? { systemPrompt }
  })

  // Prompt recall is off when the gateway injects context. Only then does the Pi session id name the gateway
  // conversation, so a provider that Pi calls directly does not receive it as a header.
  if (runtime && !runtime.config.promptRecall) {
    const active = runtime
    const gatewayProvider = active.config.gatewayProvider
    if (gatewayProvider !== undefined) {
      // A headers-only registration keeps the provider's models, address, credentials and models.json headers.
      pi.registerProvider(gatewayProvider, { headers: { [GATEWAY_REQUEST_MARKER]: '1' } })
    }
    const workspaceScope = (cwd: string): Promise<string | undefined> => {
      if (gatewayScope?.cwd !== cwd) {
        // An unresolved or unsupported Scope yields undefined, and the request is then marked internal. Diagnostics are
        // best effort and must not affect the request.
        const scopeId = active.resolveScope(cwd).then(
          (resolved) => {
            if (GATEWAY_SCOPE_ID.test(resolved)) return resolved
            try {
              active.observe?.({
                component: 'powercontext.pi',
                event: 'gateway_scope',
                outcome: 'skipped',
                reason: 'scope_id_unsupported',
              })
            } catch {
              // ignore
            }
            return undefined
          },
          (error: unknown) => {
            try {
              active.diagnostic?.('gateway_scope', error)
            } catch {
              // ignore
            }
            return undefined
          },
        )
        gatewayScope = { cwd, scopeId }
      }
      return gatewayScope.scopeId
    }
    pi.on('before_provider_headers', async (event, ctx) => {
      // Only the gateway reads the Scope, so a provider that Pi calls directly does not receive it.
      let toGateway = false
      for (const name of Object.keys(event.headers)) {
        if (name.toLowerCase() !== GATEWAY_REQUEST_MARKER) continue
        toGateway = true
        event.headers[name] = null
      }
      let unscoped = false
      if (toGateway) {
        const scopeId = await workspaceScope(ctx.cwd)
        if (scopeId !== undefined) {
          event.headers[SCOPE_HEADER] = scopeId
        } else {
          // Without the header the gateway would prepare and capture the turn in its default Scope, not the
          // workspace's. An internal request is still checked by Core, but is neither prepared nor captured.
          unscoped = true
        }
      }
      if (unscoped || summarizing) {
        event.headers[TURN_HEADER] = 'internal'
        return
      }
      const conversation = ctx.sessionManager.getSessionId()
      if (CONVERSATION_ID.test(conversation)) event.headers[CONVERSATION_HEADER] = conversation
    })
    // Pi 0.82 emits a user message_start before the next model request for every prompt, including steer and
    // follow-up prompts queued while the agent runs, which skip before_agent_start. Tool-loop steps emit none.
    pi.on('message_start', (event) => {
      if (event.message.role === 'user') gatewayScope = undefined
    })
    pi.on('turn_start', () => {
      summarizing = false
    })
    pi.on('session_compact', () => {
      summarizing = false
    })
    pi.on('session_before_tree', () => {
      summarizing = true
    })
    pi.on('session_tree', () => {
      summarizing = false
    })
  }

  pi.on('agent_end', (_event, ctx) => {
    void runtime?.flushPending?.('agent_end', ctx.signal)
  })

  pi.on('session_before_compact', async (event, _ctx) => {
    summarizing = true
    await runtime?.flushPending?.('session_before_compact', event.signal)
  })

  pi.on('session_before_switch', async (_event, ctx) => {
    await runtime?.flushPending?.('session_before_switch', ctx.signal)
  })

  pi.on('session_shutdown', async (_event, ctx) => {
    await runtime?.flushPending?.('session_shutdown', ctx.signal)
  })
}
