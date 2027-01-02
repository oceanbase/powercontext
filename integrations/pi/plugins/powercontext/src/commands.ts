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
import type { PluginRuntime } from './recall.ts'

type CommandContext = {
  cwd: string
  sessionManager: { getSessionId: () => string }
  hasUI: boolean
  signal?: AbortSignal
  ui: {
    confirm: (title: string, message: string) => Promise<boolean>
    notify: (message: string, level: 'info' | 'error') => void
  }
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

function captureStatus(runtime: PluginRuntime, sessionId: string): string {
  const paused = runtime.pausedCaptureSessions.has(sessionId)
  const reason = runtime.config.capturePrompts ? '' : ' Disabled by POWERCONTEXT_PI_CAPTURE_PROMPTS=false.'
  return `Pi automatic input capture: ${paused ? 'paused' : 'not paused'} for this session.${reason}`
    + ' Recall, Pi history, model requests and Gateway capture are independent.'
}

export async function handlePcCommand(
  rawInput: string,
  runtime: PluginRuntime,
  context: CommandContext,
): Promise<void> {
  const tokens = rawInput.trim().split(/\s+/).filter(Boolean)
  const command = tokens[0]
  if (command === 'help') {
    report(context, [
      '/pc capture pause | resume | status    Automatic input capture in this session',
      '/pc search <query> | remember <text> | doctor | flush | stats',
      captureStatus(runtime, context.sessionManager.getSessionId()),
    ].join('\n'))
    return
  }
  if (command === 'capture') {
    const action = tokens[1]
    if (tokens.length !== 2 || !['pause', 'resume', 'status'].includes(action)) {
      report(context, 'Usage: /pc capture pause | resume | status', true)
      return
    }
    const sessionId = context.sessionManager.getSessionId()
    if (action === 'pause') runtime.pausedCaptureSessions.add(sessionId)
    if (action === 'resume') runtime.pausedCaptureSessions.delete(sessionId)
    report(context, captureStatus(runtime, sessionId))
    return
  }
  if (!command) {
    try {
      const scopeId = await runtime.resolveScope(context.cwd)
      report(context, `scope=${scopeId}\nbaseUrl=${runtime.config.baseUrl}\n${captureStatus(runtime, context.sessionManager.getSessionId())}\nUse /pc doctor to check Server readiness.`)
    } catch {
      report(context, format(unavailableResult()), true)
    }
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
    'Unknown /pc subcommand. Try capture (pause, resume, status), doctor, search, remember, flush, or stats.',
    true,
  )
}

export function registerCommands(pi: ExtensionAPI, runtime: PluginRuntime): void {
  pi.registerCommand('pc', {
    description: 'PowerContext help, status, capture pause/resume/status, search, and diagnostics',
    handler: async (args, context) => {
      await handlePcCommand(args, runtime, context)
    },
  })
}
