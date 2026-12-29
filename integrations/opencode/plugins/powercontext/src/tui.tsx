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

import type { TuiPlugin, TuiPluginApi, TuiPluginModule } from '@opencode-ai/plugin/tui'
import { createElement, insert, setProp } from '@opentui/solid'
import { createSignal, onCleanup } from 'solid-js'

import { combineSignals, PowerContextClient } from './client.ts'
import { PC_COMMAND_USAGE, handlePcCommand, type PcCommandResult, type PcCommandRuntime } from './commands.ts'
import { resolveConfig } from './config.ts'
import { PLUGIN_NAME, ServerResponseError, UnavailableError } from './errors.ts'
import { scopedPayload } from './invoke.ts'
import type { TuiContext } from './opencode-v2.ts'
import { resolveScopeId } from './scope.ts'

const COMMAND_NAME = 'powercontext.pc'
const STATUS_REFRESH_MS = 30_000
const STATUS_TIMEOUT_MS = 3_000

type TokenTotals = {
  preparations: number
  ready_preparations: number
  comparable_preparations: number
  baseline_tokens: number
  recalled_tokens: number
  token_reduction: number
}

type StatuslineState = {
  connected: boolean
  label: string
  todayReduction?: number
  monthReduction?: number
}

// Returns the connection to use now. OpenCode 1 loads both parts of the plugin once, so they share the connection they
// started with. In OpenCode 2, the background service can load the plugin again while a terminal client stays open.
// The terminal client reads the connection for each use, so that it reaches the same Server as the tools.
type Connect = () => PcCommandRuntime

// What the command and the status view need from the OpenCode version that loaded the plugin.
interface TuiHost {
  readonly signal: AbortSignal
  colors(): { success: unknown; error: unknown; textMuted: unknown }
  directory(sessionID?: string): string | undefined
  sessionID(): string | undefined
  show(result: PcCommandResult): void
}

function v1Host(api: TuiPluginApi): TuiHost {
  return {
    signal: api.lifecycle.signal,
    colors: () => api.theme.current,
    directory(sessionID) {
      if (sessionID) {
        const directory = api.state.session.get(sessionID)?.directory?.trim()
        if (directory) return directory
      }
      return api.state.path.directory?.trim() || undefined
    },
    sessionID() {
      const route = api.route.current
      if (
        route.name === 'session'
        && 'params' in route
        && route.params
        && typeof route.params.sessionID === 'string'
      ) return route.params.sessionID
      return undefined
    },
    show(result) {
      const DialogAlert = api.ui.DialogAlert
      api.ui.dialog.setSize('large')
      api.ui.dialog.replace(() => DialogAlert({
        title: resultTitle(result),
        message: result.text,
        onConfirm: () => api.ui.dialog.clear(),
      }))
    },
  }
}

function v2Host(context: TuiContext, signal: AbortSignal): TuiHost {
  return {
    signal,
    colors: () => context.theme,
    directory(sessionID) {
      if (sessionID) {
        const directory = context.data.session.get(sessionID)?.location?.directory?.trim()
        if (directory) return directory
      }
      return context.location?.directory?.trim() || undefined
    },
    sessionID() {
      const route = context.ui.router.current()
      return route.type === 'session' && typeof route.sessionID === 'string' ? route.sessionID : undefined
    },
    show(result) {
      // A dialog closed while the plugin unloads rejects; the command already ran.
      context.ui.dialog.alert({ title: resultTitle(result), message: result.text }).catch(() => undefined)
    },
  }
}

function resultTitle(result: PcCommandResult): string {
  return result.kind === 'success' ? 'PowerContext' : 'PowerContext error'
}

function compactTokens(value: number): string {
  const absolute = Math.abs(value)
  const format = (scaled: number, suffix: string) => {
    const digits = scaled < 10 ? 1 : 0
    return `${scaled.toFixed(digits).replace(/\.0$/, '')}${suffix}`
  }
  if (absolute >= 1_000_000) return format(value / 1_000_000, 'm')
  if (absolute >= 1_000) return format(value / 1_000, 'k')
  return String(value)
}

function tokenTotals(value: unknown): TokenTotals | undefined {
  if (!value || typeof value !== 'object') return undefined
  const recall = (value as { recall?: unknown }).recall
  if (!recall || typeof recall !== 'object') return undefined
  const totals = (recall as { totals?: unknown }).totals
  if (!totals || typeof totals !== 'object') return undefined
  const candidate = totals as Record<string, unknown>
  const preparations = candidate.preparations
  const ready = candidate.ready_preparations
  const comparable = candidate.comparable_preparations
  const baseline = candidate.baseline_tokens
  const recalled = candidate.recalled_tokens
  const reduction = candidate.token_reduction
  if (
    !Number.isInteger(preparations) || Number(preparations) < 0
    || !Number.isInteger(ready) || Number(ready) < 0
    || !Number.isInteger(comparable) || Number(comparable) < 0
    || !Number.isInteger(baseline) || Number(baseline) < 0
    || !Number.isInteger(recalled) || Number(recalled) < 0
    || !Number.isInteger(reduction)
  ) return undefined
  return {
    preparations: Number(preparations),
    ready_preparations: Number(ready),
    comparable_preparations: Number(comparable),
    baseline_tokens: Number(baseline),
    recalled_tokens: Number(recalled),
    token_reduction: Number(reduction),
  }
}

function reductionOf(value: unknown): number | undefined {
  return tokenTotals(value)?.token_reduction
}

function savingsPhrase(reduction: number | undefined, suffix: string): string {
  if (reduction === undefined) return `no data ${suffix}`
  const amount = compactTokens(Math.abs(reduction))
  return `${reduction >= 0 ? 'saved' : 'cost'} ${amount} ${suffix}`
}

function savingsColor(reduction: number | undefined, host: TuiHost): unknown {
  if (reduction === undefined || reduction === 0) return host.colors().textMuted
  return reduction > 0 ? host.colors().success : host.colors().error
}

export function formatPowerContextStatus(today: unknown, month: unknown): string {
  return `PC online · ${savingsPhrase(reductionOf(today), 'today')} · ${savingsPhrase(reductionOf(month), 'in 30d')}`
}

export type FailureOutcome = 'authentication_failed' | 'version_mismatch' | 'server_unavailable' | 'invalid_response'

const FAILURE_LABELS: Record<FailureOutcome, string> = {
  authentication_failed: 'PC auth failed',
  version_mismatch: 'PC version mismatch',
  server_unavailable: 'PC offline · run powercontext doctor',
  invalid_response: 'PC invalid response',
}

export function failureLabel(outcome: FailureOutcome): string {
  return FAILURE_LABELS[outcome]
}

class StatusTimeoutError extends Error {
  constructor() {
    super('PowerContext status timed out')
    this.name = 'StatusTimeoutError'
  }
}

function httpOutcome(status: number, code: string | undefined): FailureOutcome {
  if (status === 401) return 'authentication_failed'
  // Only a Server without the route answers 404 without an error code. A coded 404, such as
  // scope_not_found for a configured Scope that does not exist, comes from a Server that has it.
  if (status === 404 && code === undefined) return 'version_mismatch'
  if (status === 503) return 'server_unavailable'
  return 'invalid_response'
}

function requestFailureOutcome(error: unknown): FailureOutcome {
  if (error instanceof StatusTimeoutError) return 'server_unavailable'
  if (error instanceof ServerResponseError) return httpOutcome(error.statusCode, error.code)
  if (error instanceof UnavailableError) return 'server_unavailable'
  return 'invalid_response'
}

// The statusline reads statistics from the client rather than through invokeOperation, whose tool
// result gives an uncoded 404 the not_found code and so hides whether the Server sent one.
async function loadStats(client: PowerContextClient, period: string, scopeId: string, signal?: AbortSignal) {
  const result = await client.request('get_stats', scopedPayload('get_stats', { period }, scopeId), signal)
  return result.value
}

function textNode(text: string, color: unknown, onMouseUp?: () => void): any {
  const node = createElement('text')
  setProp(node, 'fg', color)
  if (onMouseUp) setProp(node, 'onMouseUp', onMouseUp)
  insert(node, text)
  return node
}

export function withTimeout<Value>(promise: Promise<Value>, timeoutMs: number): Promise<Value> {
  return new Promise<Value>((resolve, reject) => {
    const timer = setTimeout(() => reject(new StatusTimeoutError()), timeoutMs)
    promise.then(
      (value) => {
        clearTimeout(timer)
        resolve(value)
      },
      (error) => {
        clearTimeout(timer)
        reject(error)
      },
    )
  })
}

export async function loadStatuslineStatus(
  runtime: PcCommandRuntime,
  sessionID: string,
  cwd: string | undefined,
  signal?: AbortSignal,
): Promise<StatuslineState> {
  if (!cwd && !runtime.config.scopeId) return { connected: false, label: 'PC unavailable' }
  let scopeId: string
  try {
    scopeId = await withTimeout(
      resolveScopeId(runtime.client, {
        cwd,
        sessionID,
        configuredScopeId: runtime.config.scopeId,
      }, signal),
      STATUS_TIMEOUT_MS,
    )
  } catch (error) {
    return { connected: false, label: failureLabel(requestFailureOutcome(error)) }
  }
  try {
    const [today, month] = await Promise.all([
      withTimeout(loadStats(runtime.client, 'today', scopeId, signal), STATUS_TIMEOUT_MS),
      withTimeout(loadStats(runtime.client, '30d', scopeId, signal), STATUS_TIMEOUT_MS),
    ])
    const todayTotals = tokenTotals(today)
    const monthTotals = tokenTotals(month)
    if (!todayTotals || !monthTotals) return { connected: false, label: failureLabel('invalid_response') }
    return {
      connected: true,
      label: formatPowerContextStatus(today, month),
      todayReduction: todayTotals.token_reduction,
      monthReduction: monthTotals.token_reduction,
    }
  } catch (error) {
    return { connected: false, label: failureLabel(requestFailureOutcome(error)) }
  }
}

function tokenSavingsView(host: TuiHost, connect: Connect, sessionID: string): any {
  const [state, setState] = createSignal<StatuslineState>({ connected: false, label: 'PC offline' })
  const controller = new AbortController()
  let disposed = false
  const root = createElement('box')
  setProp(root, 'flexDirection', 'row')
  setProp(root, 'gap', 1)
  setProp(root, 'alignItems', 'center')

  const loadStatus = async (): Promise<StatuslineState> =>
    loadStatuslineStatus(
      connect(),
      sessionID,
      host.directory(sessionID),
      combineSignals([host.signal, controller.signal]),
    )

  const refresh = () => {
    void withTimeout(loadStatus(), STATUS_TIMEOUT_MS * 2 + 1_000).then(
      (value) => {
        if (!disposed) setState(value)
      },
      () => {
        if (!disposed) setState({ connected: false, label: failureLabel('server_unavailable') })
      },
    )
  }

  insert(root, () => {
    const current = state()
    const colors = host.colors()
    const connectionColor = current.connected ? colors.success : colors.error
    if (!current.connected) {
      return [
        textNode('●', connectionColor, () => void refresh()),
        textNode(current.label, colors.textMuted),
      ]
    }
    return [
      textNode('●', connectionColor, () => void refresh()),
      textNode('PC online · ', colors.textMuted),
      textNode(savingsPhrase(current.todayReduction, 'today'), savingsColor(current.todayReduction, host)),
      textNode(' · ', colors.textMuted),
      textNode(savingsPhrase(current.monthReduction, 'in 30d'), savingsColor(current.monthReduction, host)),
    ]
  })
  void refresh()
  const timer = setInterval(() => void refresh(), STATUS_REFRESH_MS)
  // The status view is a component slot: the plugin lifetime outlives it, so the
  // poll and any in-flight request must stop when the view itself is disposed.
  onCleanup(() => {
    disposed = true
    clearInterval(timer)
    controller.abort()
  })
  return root
}

async function runCommand(host: TuiHost, connect: Connect, rawInput: string): Promise<void> {
  let runtime: PcCommandRuntime
  try {
    runtime = connect()
  } catch (error) {
    host.show({ kind: 'error', text: `PowerContext configuration rejected: ${String(error)}` })
    return
  }
  try {
    const sessionID = host.sessionID()
    const cwd = host.directory(sessionID)
    if (!cwd && !runtime.config.scopeId) {
      host.show({ kind: 'error', text: 'PowerContext could not resolve the current OpenCode project directory.' })
      return
    }
    const scopeId = await resolveScopeId(runtime.client, {
      cwd,
      sessionID,
      configuredScopeId: runtime.config.scopeId,
    }, host.signal)
    host.show(await handlePcCommand(rawInput, runtime, scopeId, host.signal))
  } catch {
    host.show({ kind: 'error', text: 'PowerContext is unavailable; continue normal work.' })
  }
}

function showCommandPrompt(api: TuiPluginApi, host: TuiHost, connect: Connect): void {
  const DialogPrompt = api.ui.DialogPrompt
  api.ui.dialog.setSize('large')
  api.ui.dialog.replace(() => DialogPrompt({
    title: 'PowerContext /pc',
    placeholder: PC_COMMAND_USAGE,
    onConfirm: (value) => {
      api.ui.dialog.clear()
      void runCommand(host, connect, value)
    },
    onCancel: () => api.ui.dialog.clear(),
  }))
}

function createRuntime(): PcCommandRuntime {
  const config = resolveConfig()
  return {
    config,
    client: new PowerContextClient({
      baseUrl: config.baseUrl,
      allowInsecureHttp: config.allowInsecureHttp,
      authorization: config.authorization,
      requestTimeoutMs: config.requestTimeoutMs,
    }),
  }
}

export const PowerContextTuiPlugin: TuiPlugin = async (api) => {
  let runtime: PcCommandRuntime
  try {
    runtime = createRuntime()
  } catch (error) {
    api.ui.toast({
      variant: 'error',
      title: 'PowerContext',
      message: `configuration rejected: ${String(error)}`,
    })
    return
  }
  const host = v1Host(api)
  const connect = () => runtime
  api.keymap.registerLayer({
    commands: [{
      name: COMMAND_NAME,
      title: 'PowerContext command',
      category: 'PowerContext',
      namespace: 'palette',
      slashName: 'pc',
      slashAliases: ['powercontext'],
      run: () => showCommandPrompt(api, host, connect),
    }],
  })
  api.slots.register({
    order: 50,
    slots: {
      session_prompt_right(_context, props) {
        return tokenSavingsView(host, connect, props.session_id)
      },
    },
  })
}

export async function PowerContextTuiSetup(context: TuiContext): Promise<(() => void) | void> {
  try {
    createRuntime()
  } catch (error) {
    context.ui.toast.show({
      variant: 'error',
      title: 'PowerContext',
      message: `configuration rejected: ${String(error)}`,
    })
    return
  }
  const lifecycle = new AbortController()
  const host = v2Host(context, lifecycle.signal)
  // Without a mode, the layer's commands are not offered in the prompt's slash list.
  context.keymap.layer(() => ({
    mode: 'global',
    commands: [{
      id: COMMAND_NAME,
      title: 'PowerContext command',
      group: 'PowerContext',
      palette: true,
      slash: { name: 'pc', aliases: ['powercontext'] },
      run: () => {
        context.ui.dialog.prompt({ title: 'PowerContext /pc', placeholder: PC_COMMAND_USAGE }).then((value) => {
          if (value !== undefined) void runCommand(host, createRuntime, value)
        }, () => undefined)
      },
    }],
  }))
  const release = context.ui.slot({
    append: 'prompt.footer.status',
    render: (input) => input.sessionID ? tokenSavingsView(host, createRuntime, input.sessionID) : null,
  })
  return () => {
    release()
    lifecycle.abort()
  }
}

// OpenCode 1 calls `tui` and OpenCode 2 calls `setup`; each ignores the other.
const plugin: TuiPluginModule & { setup: typeof PowerContextTuiSetup } = {
  id: `${PLUGIN_NAME}-tui`,
  tui: PowerContextTuiPlugin,
  setup: PowerContextTuiSetup,
}
export default plugin
