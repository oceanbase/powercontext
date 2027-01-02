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

import { memoryProtocolCheck, memoryProtocolRecovery } from './memory-compatibility.ts'
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent'
import {
  confirmDurableWrite,
  invokeOperation,
  invokeScopedOperation,
  unavailableResult,
  type ToolResult,
} from './invoke.ts'
import { getSessionCaptureController, type PluginRuntime } from './recall.ts'

type CommandContext = {
  cwd: string
  hasUI: boolean
  signal?: AbortSignal
  sessionManager?: {
    getSessionId: () => string
  }
  ui: {
    confirm: (title: string, message: string) => Promise<boolean>
    notify: (message: string, level: 'info' | 'error') => void
  }
}

const CAPTURE_USAGE = 'Usage: /pc capture <pause|resume|status>'
const CAPTURE_SCOPE_NOTE =
  "Controls only the Pi plugin's automatic capture of user input in the current session. "
  + 'Host history, model requests, and independent Gateway capture follow their own settings.'

function captureStatus(runtime: PluginRuntime, sessionId: string): Record<string, unknown> {
  const globalCaptureEnabled = runtime.config.capturePrompts
  const paused = getSessionCaptureController(runtime).isPaused(sessionId)
  const effectiveCaptureEnabled = globalCaptureEnabled && !paused
  const reason = !globalCaptureEnabled ? 'disabled_globally' : paused ? 'paused_in_session' : 'enabled'
  const message = !globalCaptureEnabled
    ? 'Automatic prompt capture is disabled globally (POWERCONTEXT_PI_CAPTURE_PROMPTS=false). Resuming in this session does not enable automatic writes.'
    : paused
      ? 'Automatic prompt capture is paused for this Pi session. Prompts received while paused will not be captured or backfilled after resuming.'
      : 'Automatic prompt capture is active for this Pi session.'
  return {
    ok: true,
    paused,
    global_capture_enabled: globalCaptureEnabled,
    effective_capture_enabled: effectiveCaptureEnabled,
    reason,
    message,
    scope_note: CAPTURE_SCOPE_NOTE,
  }
}

function handleCaptureCommand(tokens: string[], runtime: PluginRuntime, context: CommandContext): void {
  const subcommand = tokens[1]
  if (tokens.length !== 2 || (subcommand !== 'pause' && subcommand !== 'resume' && subcommand !== 'status')) {
    report(context, CAPTURE_USAGE, true)
    return
  }
  const sid = context.sessionManager?.getSessionId() ?? 'unknown'
  const controller = getSessionCaptureController(runtime)
  if (subcommand === 'pause') controller.setPaused(sid, true)
  if (subcommand === 'resume') controller.setPaused(sid, false)
  report(context, format(captureStatus(runtime, sid)), false)
}

function format(result: ToolResult | Record<string, unknown>): string {
  return JSON.stringify(result, null, 2)
}

function report(context: CommandContext, message: string, isError = false): void {
  if (context.hasUI) {
    context.ui.notify(message, isError ? 'error' : 'info')
    return
  }
  console.log(message)
}

async function handleRemember(runtime: PluginRuntime, context: CommandContext, text: string): Promise<ToolResult> {
  if (!text) return { ok: false, code: 'invalid_request', message: 'Usage: /pc remember <text>' }
  const confirmation = await confirmDurableWrite(context, 'remember operation')
  if (confirmation) return confirmation
  return invokeScopedOperation(runtime, context, 'remember_memory', { kind: 'agent-note', text })
}

export async function handlePcCommand(
  rawInput: string,
  runtime: PluginRuntime,
  context: CommandContext,
): Promise<void> {
  const tokens = rawInput.trim().split(/\s+/).filter(Boolean)
  const command = tokens[0]
  if (!command) {
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      report(
        context,
        `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\n`
        + 'Use /pc doctor to check Server readiness or /pc capture status for local capture state.',
      )
    } catch {
      report(context, format(unavailableResult()), true)
    }
    return
  }
  if (command === 'capture') {
    handleCaptureCommand(tokens, runtime, context)
    return
  }
  if (command === 'doctor') {
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      const [live, ready] = await Promise.all([
        invokeOperation(runtime.client, 'get_liveness', {}, scopeId, context.signal),
        invokeOperation(runtime.client, 'get_readiness', {}, scopeId, context.signal),
      ])
      const info = await invokeOperation(runtime.client, 'get_server_info', {}, scopeId, context.signal)
      const memory = info.ok ? memoryProtocolCheck((info.data as { feature_contracts?: unknown })?.feature_contracts, 'server-info', 'pi')
        : { ...info, recovery: 'Memory compatibility is unverified. Check the discovery endpoint and its permissions. ' + memoryProtocolRecovery('pi') }
      const ok = live.ok && ready.ok && memory.ok
      report(context, format({ ok, live, ready, memory }), !ok)
    } catch {
      report(context, format(unavailableResult()), true)
    }
    return
  }
  if (command === 'search') {
    const query = tokens.slice(1).join(' ')
    const result = query
      ? await invokeScopedOperation(runtime, context, 'search_memory', { query, limit: 8, mode: 'auto' })
      : { ok: false, code: 'invalid_request', message: 'Usage: /pc search <query>' }
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'remember') {
    const result = await handleRemember(runtime, context, tokens.slice(1).join(' '))
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'flush') {
    const confirmation = await confirmDurableWrite(context, 'flush operation')
    const result = confirmation ?? await invokeScopedOperation(runtime, context, 'flush_memory', {})
    report(context, format(result), !result.ok)
    return
  }
  if (command === 'stats') {
    const result = await invokeScopedOperation(runtime, context, 'get_stats', {})
    report(context, format(result), !result.ok)
    return
  }
  report(
    context,
    'Unknown /pc subcommand. Try doctor, search, remember, flush, stats, or capture <pause|resume|status>.',
    true,
  )
}

export function registerCommands(pi: ExtensionAPI, runtime: PluginRuntime): void {
  pi.registerCommand('pc', {
    description: 'PowerContext status, search, capture control, and diagnostics',
    handler: async (args, context) => {
      await handlePcCommand(args, runtime, context)
    },
  })
}
