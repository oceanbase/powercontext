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
import { resolveCapturePauseController } from './capture-control.ts'
import {
  confirmDurableWrite,
  invokeOperation,
  invokeScopedOperation,
  unavailableResult,
  type ToolResult,
} from './invoke.ts'
import type { PluginRuntime } from './recall.ts'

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
const CAPTURE_SCOPE_NOTE = 'Scope: current Pi session only. Controls only the Pi plugin\'s automatic capture of user input; '
  + 'host history, model requests, and independent Gateway capture follow their own settings.'

function captureStatusSummary(configured: boolean, paused: boolean): string {
  if (!configured) {
    return paused
      ? 'disabled (paused in this session; POWERCONTEXT_PI_CAPTURE_PROMPTS=false)'
      : 'disabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=false)'
  }
  return paused ? 'paused (current session)' : 'active'
}

function formatCaptureStatus(configured: boolean, paused: boolean): string {
  if (!configured) {
    const state = paused ? 'disabled (paused in this session)' : 'disabled'
    const override = paused ? 'paused' : 'none'
    return [
      `Automatic capture: ${state}`,
      'Global setting: disabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=false)',
      `Session override: ${override}`,
      'Note: Automatic capture is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false, so resuming still produces no automatic writes. Set POWERCONTEXT_PI_CAPTURE_PROMPTS=true and restart Pi to enable it.',
      CAPTURE_SCOPE_NOTE,
    ].join('\n')
  }
  if (paused) {
    return [
      'Automatic capture: paused',
      'Global setting: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)',
      'Session override: paused (automatic recall, /pc search, and explicit saves remain available)',
      CAPTURE_SCOPE_NOTE,
    ].join('\n')
  }
  return [
    'Automatic capture: active (resumed)',
    'Global setting: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)',
    'Session override: none',
    CAPTURE_SCOPE_NOTE,
  ].join('\n')
}

function handleCaptureCommand(tokens: string[], runtime: PluginRuntime, context: CommandContext): void {
  const action = tokens[1]
  if (!action || tokens.length > 2) {
    report(context, CAPTURE_USAGE, true)
    return
  }
  const sessionId = context.sessionManager?.getSessionId()
  const controller = resolveCapturePauseController(runtime)
  const configured = runtime.config.capturePrompts

  if (action === 'status') {
    report(context, formatCaptureStatus(configured, controller.isPaused(sessionId)))
    return
  }
  if (action === 'pause') {
    const wasPaused = controller.pause(sessionId)
    const headline = wasPaused
      ? 'Automatic capture is already paused for this Pi session.'
      : 'Automatic capture paused for this Pi session.'
    const detail = configured
      ? 'New turns will not be captured until you run /pc capture resume. Automatic recall, /pc search, and explicit saves remain available.'
      : 'Note: Automatic capture is already disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false.'
    report(context, [headline, detail, CAPTURE_SCOPE_NOTE].join('\n'))
    return
  }
  if (action === 'resume') {
    const wasPaused = controller.resume(sessionId)
    if (!configured) {
      const headline = wasPaused
        ? 'Session pause cleared, but automatic capture remains disabled because POWERCONTEXT_PI_CAPTURE_PROMPTS=false.'
        : 'Automatic capture is not paused in this session, and remains disabled globally because POWERCONTEXT_PI_CAPTURE_PROMPTS=false.'
      report(context, [
        headline,
        'No automatic writes will occur until POWERCONTEXT_PI_CAPTURE_PROMPTS=true is set and Pi is restarted.',
        CAPTURE_SCOPE_NOTE,
      ].join('\n'))
      return
    }
    const headline = wasPaused
      ? 'Automatic capture resumed for this Pi session.'
      : 'Automatic capture is already active for this Pi session.'
    const lines = [headline]
    if (wasPaused) {
      lines.push('New turns will be captured going forward; inputs sent while paused are not backfilled.')
    }
    lines.push(CAPTURE_SCOPE_NOTE)
    report(context, lines.join('\n'))
    return
  }
  report(context, CAPTURE_USAGE, true)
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
    const paused = resolveCapturePauseController(runtime).isPaused(context.sessionManager?.getSessionId())
    const captureLine = `capture=${captureStatusSummary(runtime.config.capturePrompts, paused)}`
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      report(
        context,
        `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\n${captureLine}\nUse /pc doctor to check Server readiness or /pc capture status for capture details.`,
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
    'Unknown /pc subcommand. Try capture <pause|resume|status>, doctor, search, remember, flush, or stats.',
    true,
  )
}

export function registerCommands(pi: ExtensionAPI, runtime: PluginRuntime): void {
  pi.registerCommand('pc', {
    description: 'PowerContext status, capture control, search, and diagnostics',
    handler: async (args, context) => {
      await handlePcCommand(args, runtime, context)
    },
  })
}
