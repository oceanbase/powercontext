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
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent'
import type { CaptureState } from './capture.ts'
import {
  confirmDurableWrite,
  invokeOperation,
  invokeScopedOperation,
  unavailableResult,
  type ToolResult,
} from './invoke.ts'
import type { PluginRuntime } from './recall.ts'

type CommandContext = {
  mode?: ExtensionContext['mode']
  cwd: string
  hasUI: boolean
  signal?: AbortSignal
  sessionManager: {
    getSessionId: () => string
  }
  ui: {
    onTerminalInput?: ExtensionContext['ui']['onTerminalInput']
    confirm: (title: string, message: string) => Promise<boolean>
    notify: (message: string, level: 'info' | 'error') => void
  }
}

const PC_USAGE =
  'Usage: /pc [help | doctor | search <query> | remember <text> | flush | stats | capture <pause|resume|status>]'
const CAPTURE_USAGE = 'Usage: /pc capture <pause|resume|status>'
const CAPTURE_BOUNDARY_NOTE =
  "Controls only this Pi plugin's automatic capture of user input in the current session. "
  + 'Host history, model requests, and independent Gateway capture follow their own settings.'

const CAPTURE_DISABLED_NOTE =
  'POWERCONTEXT_PI_CAPTURE_PROMPTS disables automatic prompt capture globally, so resuming this session makes no '
  + 'automatic writes.'

function captureSummary({ configured, paused, active }: CaptureState): string {
  const effective = active ? 'active' : configured ? 'paused' : 'disabled'
  return `${effective} (session=${paused ? 'paused' : 'resumed'}, global=${configured ? 'enabled' : 'disabled'})`
}

function formatCaptureState(state: CaptureState, headline?: string): string {
  const lines = [`capture=${captureSummary(state)}`]
  if (headline) lines.unshift(headline)
  if (!state.configured) lines.push(CAPTURE_DISABLED_NOTE)
  lines.push(CAPTURE_BOUNDARY_NOTE)
  return lines.join('\n')
}

function handleCaptureCommand(tokens: string[], runtime: PluginRuntime, context: CommandContext): void {
  const action = tokens[1]
  if (tokens.length !== 2 || (action !== 'pause' && action !== 'resume' && action !== 'status')) {
    report(context, CAPTURE_USAGE, true)
    return
  }
  const sessionId = context.sessionManager.getSessionId()
  if (action === 'status') {
    report(context, formatCaptureState(runtime.capture.status(sessionId)))
    return
  }
  const { state, changed } = action === 'pause'
    ? runtime.capture.pause(sessionId)
    : runtime.capture.resume(sessionId, context.mode === 'tui' ? context.ui.onTerminalInput : undefined)
  const verb = action === 'pause' ? 'paused' : 'resumed'
  report(context, formatCaptureState(state, changed ? `Session capture ${verb}.` : `Session capture is already ${verb}.`))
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
    const capture = () => captureSummary(runtime.capture.status(context.sessionManager.getSessionId()))
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      report(
        context,
        `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\ncapture=${capture()}\n${CAPTURE_BOUNDARY_NOTE}\nUse /pc doctor to check Server readiness or /pc help for commands.`,
      )
    } catch {
      report(
        context,
        `scope=unavailable\nbaseUrl=${runtime.config.baseUrl}\ncapture=${capture()}\n${CAPTURE_BOUNDARY_NOTE}\nPowerContext is unavailable, continue the task. Use /pc doctor to check Server readiness or /pc capture status for local capture state.`,
        true,
      )
    }
    return
  }
  if (command === 'help') {
    report(context, `${PC_USAGE}\n${CAPTURE_BOUNDARY_NOTE}`)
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
    `Unknown /pc subcommand. ${PC_USAGE}`,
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
