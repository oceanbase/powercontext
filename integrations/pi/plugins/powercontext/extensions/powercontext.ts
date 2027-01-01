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

// Pi reloads extensions on session switches. Only the pause follows a saved session ID.
// A hot reload keeps the same session manager, including submissions waiting for agent start.
const PAUSED_SESSIONS = Symbol.for('powercontext.pi.paused-capture-sessions.v1')
const PENDING_INPUTS = Symbol.for('powercontext.pi.pending-inputs.v1')
type PendingInputs = { open: number; mayBePaused: boolean }
const processState = globalThis as typeof globalThis & {
  [PAUSED_SESSIONS]?: Set<string>
  [PENDING_INPUTS]?: WeakMap<ExtensionContext['sessionManager'], PendingInputs>
}

function createRuntime(): PluginRuntime {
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
    pausedCaptureSessions: processState[PAUSED_SESSIONS] ??= new Set<string>(),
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
  let runtime: PluginRuntime | undefined
  try {
    runtime = createRuntime()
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
  const pendingInputs = processState[PENDING_INPUTS] ??= new WeakMap()
  if (runtime?.config.capturePrompts) {
    const { pausedCaptureSessions } = runtime
    pi.on('input', (event, ctx) => {
      // Pi decides whether to queue a streaming input only *after* all input handlers finish.
      const session = ctx.sessionManager
      const paused = pausedCaptureSessions.has(session.getSessionId())
      const pending = pendingInputs.get(session) ?? { open: 0, mayBePaused: false }
      pending.open++
      pending.mayBePaused ||= paused
      pendingInputs.set(session, pending)

      // Pi 0.82 keeps a supplied image list when a later transform omits images. An empty
      // list adds no message blocks. Only the absence of a list can rule out a paused input:
      // both text and list identities can be replaced or reused by another extension.
      if (paused && event.images === undefined) return { action: 'transform', text: event.text, images: [] }
    })
  }

  // Compaction and branch summaries are standalone model requests inside the Pi session. They are not turns of the
  // gateway conversation, so they carry no conversation header and are marked internal. Pi emits no end event for a
  // cancelled or failed summary, so the next agent turn also ends the summary window.
  let summarizing = false
  // The workspace Scope sent to the gateway provider, resolved once per user message so a changed binding applies to
  // the next prompt and every request of one prompt's tool loop uses the same Scope.
  let gatewayScope: { cwd: string; scopeId: Promise<string | undefined> } | undefined

  pi.on('before_agent_start', async (event, ctx) => {
    summarizing = false
    if (!runtime) return undefined
    const systemPrompt = `${event.systemPrompt}\n\n${GUIDANCE}`
    const session = ctx.sessionManager
    const sessionId = session.getSessionId()
    const pending = pendingInputs.get(session)
    const capturePaused = pending
      ? pending.mayBePaused && event.images !== undefined
      : event.images !== undefined || runtime.pausedCaptureSessions.has(sessionId)
    // No completion event identifies inputs consumed by another extension. Only a start for
    // every input rules out a delayed paused turn. Keep just two scalars per live session.
    if (pending && --pending.open === 0) pendingInputs.delete(session)
    const recalled = await recallBeforeAgentStart({
      prompt: event.prompt,
      systemPrompt,
      cwd: ctx.cwd,
      sessionId,
      capturePaused,
      branch: session.getBranch(),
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
