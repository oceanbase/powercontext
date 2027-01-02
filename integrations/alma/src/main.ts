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
import { containsSecret } from '../../lifecycle/prompt-privacy.ts'
import { combineSignals, readLimitedBody } from '../../dsh/plugins/powercontext/src/client.ts'
import {
  BUDGET_MS, ConfigurationError, capture, connection, eligible, endpoint, failure, recall, resolveScope, sourceId, validToken,
  type Binding, type Message, type Secrets, type Settings,
} from './powercontext.ts'

type Part = { type: string; text?: string }
type Thread = { id: string }
type Send = { threadId: string; content: string; parts: Part[] }
type Output = { content?: string; parts?: Part[]; cancel?: boolean }
type Receive = { threadId: string; message: { id: string; role: string; parts: Part[] } }
type Disposable = { dispose(): void }

// The subset of the native Alma plugin API used here.
interface Context {
  settings: Settings
  storage: { secrets: Secrets }
  chat: {
    getThread(id: string): Promise<Thread | undefined>
    getActiveThread(): Promise<Thread | undefined>
  }
  events: {
    on(name: 'chat.message.willSend', handler: (input: Send, output: Output) => Promise<void>): Disposable
    on(name: 'chat.message.didReceive', handler: (input: Receive) => Promise<void>): Disposable
  }
  commands: {
    register(id: string, command: { title: string; handler(): Promise<unknown> }): Disposable
  }
  ui: {
    showNotification(message: string): void
    showInputBox(options: { title: string; prompt: string; password: boolean }): Promise<string | undefined>
  }
}

function text(parts: Part[]): string {
  return parts.filter(part => part.type === 'text').map(part => {
    if (typeof part.text !== 'string') throw new Error('invalid_text')
    return part.text
  }).join('\n')
}

type Row = {
  id: string
  threadId: string
  parentToolCallId?: string
  metadata?: { source?: string; automated?: boolean; isCompactionIndicator?: boolean; isRecoveryInjected?: boolean }
  message: { id: string; role: string; parts: Part[] }
}

function validId(id: unknown): id is string {
  return typeof id === 'string' && !!id.trim() && id.length <= 256 && id !== '.' && id !== '..' && !id.includes('\0')
}

// Only talk to the local Alma instance. Never forward a Server credential or follow a redirect.
async function local(path: string, signal: AbortSignal, maxBytes?: number) {
  const port = process.env.ALMA_PORT ?? '23001'
  if (!/^\d{1,5}$/.test(port)) throw new Error('invalid_port')
  const url = 'http://127.0.0.1:' + port + '/api/' + path
  const response = await fetch(url, { signal, redirect: 'error' })
  if (!response.ok) throw new Error('alma_unavailable')
  const data = JSON.parse(new TextDecoder().decode(await readLimitedBody(response, maxBytes)))
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('invalid_response')
  return data
}

async function projectKey(id: unknown, signal: AbortSignal): Promise<string> {
  if (id === null || id === '' || id === 'default') return 'default'
  if (!validId(id)) throw new Error('missing_workspace')
  const workspace = await local('workspaces/' + encodeURIComponent(id), signal)
  if (workspace.id !== id) throw new Error('wrong_workspace')
  if (workspace.isWorktree === true) {
    if (!validId(workspace.parentWorkspaceId)) throw new Error('missing_parent')
    return workspace.parentWorkspaceId
  }
  if (workspace.isWorktree !== false) throw new Error('unknown_workspace')
  if (workspace.isTemporary === true || workspace.isSession === true) return 'default'
  if (workspace.isTemporary !== false || workspace.isSession !== false) throw new Error('unknown_workspace')
  return id
}

type ThreadView = { messages: Row[]; binding: Binding }

type ThreadState = ThreadView | 'native' | 'incognito' | 'isolated' | 'privacy_unknown'

async function inspectThread(
  context: Context, threadId: string, signal: AbortSignal, tail: 1 | 2,
): Promise<ThreadState> {
  // The plugin API enforces chat:read and isolation but omits isIncognito and workspaceId.
  if (!validId(threadId) || (await context.chat.getThread(threadId))?.id !== threadId) return 'privacy_unknown'
  // A selected native backend owns even disabled and unbound projects. Never fall through to plugin settings.
  const settings = await local('settings', signal)
  if (settings.memory?.source === 'powercontext') return 'native'
  // The active path can include large tool results. Keep a separate bound for this local view.
  const thread = await local('threads/' + encodeURIComponent(threadId) + '?tail=' + tail, signal, 8 * 1024 * 1024)
  if (thread.id !== threadId || !Array.isArray(thread.messages) || thread.messages.length > tail) {
    throw new Error('thread_unavailable')
  }
  if (thread.metadata?.isolated) return 'isolated'
  if (thread.isIncognito === true) return 'incognito'
  if (thread.isIncognito !== false) return 'privacy_unknown'
  const kind = context.settings.get('bindingMode', 'thread')
  if (kind !== 'thread' && kind !== 'project') throw new ConfigurationError('invalid_binding_mode')
  const key = kind === 'project' ? await projectKey(thread.workspaceId, signal) : threadId
  return { messages: thread.messages, binding: { kind, external_id: key } }
}

function stored(row: Row | undefined, threadId: string, role: Message['role']): Message | undefined {
  if (!row || row.threadId !== threadId || !validId(row.message.id) || row.parentToolCallId
    || row.message.role !== role || row.metadata?.isCompactionIndicator) return undefined
  const content = text(row.message.parts)
  const metadata = row.metadata
  if (role === 'user' && (metadata?.automated || metadata?.isRecoveryInjected || metadata?.source !== 'app'
    || content.startsWith('[System Event - CronJob "') || content.startsWith('[System: The app was restarted mid-task')
    || content.startsWith('[System: The app was restarted while you were in the middle of a task'))) {
    return undefined
  }
  // Alma stores thread-prefixed row IDs but its native Source contract uses the UI message ID.
  return { id: row.message.id, role, text: content }
}

type Turn = {
  sequence: number
  url?: string
  promptId?: string
  replacedId?: string
  recall: string
  prompt: string
  reply: string
}

export function activate(context: Context): Disposable {
  const { settings, storage, events, commands, ui } = context
  const lifetime = new AbortController()
  // Keep a bounded correlation record, never message bodies. An old reply must not follow a new binding.
  const turns = new Map<string, Turn>()
  let sequence = 0
  const enabled = (key: string) => settings.get(key, false) === true
  const deadline = () => combineSignals([lifetime.signal, AbortSignal.timeout(BUDGET_MS)])

  async function beforeSend(input: Send, output: Output) {
    const { threadId, content, parts } = input
    const prepare = enabled('recall')
    const prompts = enabled('capturePrompts')
    const replies = enabled('captureReplies')
    if ((!prepare && !prompts && !replies) || output.cancel || output.parts || output.content !== undefined) return
    const order = ++sequence
    const signal = deadline()
    const prepareSignal = prompts ? combineSignals([signal, AbortSignal.timeout(BUDGET_MS - 500)]) : signal
    let turn: Turn | undefined
    try {
      if (!content || text(parts) !== content) return
      let view = await inspectThread(context, threadId, signal, 1)
      if (typeof view === 'string') return
      const last = view.messages.at(-1)
      const retry = last?.message.role === 'assistant'
      if (retry) {
        // On regeneration Alma keeps the old reply in storage until it has a replacement.
        view = await inspectThread(context, threadId, signal, 2)
        if (typeof view === 'string' || view.messages.at(-1)?.message.id !== last.message.id) return
      }
      const user = stored(view.messages.at(retry ? -2 : -1), threadId, 'user')
      // Alma can prepend separate parts or prefix the first text part with ephemeral context.
      if (!user || !eligible(user.text) || !('\n' + content).endsWith('\n' + user.text)) return

      // Only eligible submissions supersede an interactive turn, in original host invocation order.
      if ((turns.get(threadId)?.sequence ?? 0) > order) return
      turn = {
        sequence: order,
        replacedId: retry ? last.message.id : undefined,
        recall: prepare ? 'skipped' : 'disabled',
        prompt: prompts ? 'skipped' : 'disabled',
        reply: replies ? 'skipped' : 'disabled',
      }
      turns.delete(threadId)
      if (turns.size >= 256) turns.delete(turns.keys().next().value!)
      turns.set(threadId, turn)
      const config = await connection(settings, storage.secrets)
      const sensitive = containsSecret(user.text, config.client.authorization)
      if (sensitive) {
        if (prompts) turn.prompt = 'sensitive_content'
        if (replies) turn.reply = 'sensitive_content'
        if (!prepare) return
      }
      const scope = await resolveScope(config, view.binding, signal)
      if (turns.get(threadId) !== turn) return
      turn.url = config.url
      turn.promptId = sourceId(threadId, scope, user)
      if (replies && !sensitive) turn.reply = 'pending'
      if (prepare) {
        try {
          const part = await recall(config.client, scope, user.text, config.maxBytes, prepareSignal)
          prepareSignal.throwIfAborted()
          if (turns.get(threadId) !== turn) return
          if (part) output.parts = [...parts, part]
          turn.recall = part ? 'prepared' : 'empty'
        } catch (error) { turn.recall = failure(error) }
      }
      if (prompts && !retry && !sensitive && turns.get(threadId) === turn) {
        turn.prompt = await capture(config.client, threadId, scope, user, signal)
      }
    } catch (error) {
      if (!turn) return
      if (prepare) turn.recall = failure(error)
      if (turn.prompt === 'skipped') turn.prompt = 'not_sent'
    }
  }

  async function afterReceive({ threadId, message }: Receive) {
    const turn = turns.get(threadId)
    if (!turn || turn.reply !== 'pending' || !enabled('captureReplies')) return
    if (message?.role !== 'assistant' || !validId(message.id) || message.id === turn.replacedId) return
    const signal = deadline()
    try {
      const view = await inspectThread(context, threadId, signal, 2)
      if (typeof view === 'string') {
        turn.reply = 'skipped'
        return
      }
      const rows = view.messages
      // An older completion can arrive while only the next question has been persisted.
      if (rows.at(-1)?.message.id !== message.id || turns.get(threadId) !== turn) return
      const user = stored(rows.at(-2), threadId, 'user')
      const reply = stored(rows.at(-1), threadId, 'assistant')
      if (!user || !reply || text(message.parts) !== reply.text) return
      const config = await connection(settings, storage.secrets)
      if (config.url !== turn.url || !eligible(reply.text)) {
        turn.reply = 'skipped'
        return
      }
      if (containsSecret(reply.text, config.client.authorization)) {
        turn.reply = 'sensitive_content'
        return
      }
      const scope = await resolveScope(config, view.binding, signal)
      if (turns.get(threadId) !== turn || turn.reply !== 'pending') return
      if (sourceId(threadId, scope, user) !== turn.promptId) {
        turn.reply = 'skipped'
        return
      }
      turn.reply = 'sending'
      turn.reply = await capture(config.client, threadId, scope, reply, signal)
    } catch (error) {
      if (turn.reply === 'pending') turn.reply = failure(error)
    }
  }

  async function status() {
    let threadId: string | undefined
    let projectId: string | undefined
    let result: string
    try {
      const signal = deadline()
      threadId = (await context.chat.getActiveThread())?.id
      if (!threadId) throw new Error('thread_unavailable')
      const view = await inspectThread(context, threadId, signal, 1)
      if (view === 'native') {
        ui.showNotification('Alma manages PowerContext in Settings → Memory. Plugin hooks are inactive.')
        return { threadId, backend: 'native' }
      }
      if (typeof view === 'string') {
        ui.showNotification('PowerContext skipped · ' + view)
        return { threadId, scope: view, recall: 'skipped', prompt: 'skipped', reply: 'skipped' }
      }
      if (view.binding.kind === 'project') projectId = view.binding.external_id
      const config = await connection(settings, storage.secrets)
      result = await resolveScope(config, view.binding, signal)
    } catch (error) { result = failure(error) }
    const turn = threadId ? turns.get(threadId) : undefined
    const summary = ['PowerContext', 'Thread ' + (threadId || 'unavailable'), 'Scope ' + result]
    if (projectId) summary.push('Project ' + projectId)
    if (turn) summary.push('Recall ' + turn.recall, 'Prompt ' + turn.prompt, 'Reply ' + turn.reply)
    ui.showNotification(summary.join(' · '))
    return { threadId, ...(projectId ? { projectId } : {}), scope: result, recall: turn?.recall, prompt: turn?.prompt, reply: turn?.reply }
  }

  async function token() {
    try {
      const { url } = endpoint(settings)
      const value = await ui.showInputBox({
        title: 'PowerContext', prompt: 'Token for ' + url + ' (submit empty to remove)', password: true,
      })
      if (value === undefined || lifetime.signal.aborted) return
      if (!value) await storage.secrets.delete('server')
      else {
        if (!validToken(value)) throw new Error('invalid_token')
        await storage.secrets.set('server', JSON.stringify({ url, token: value }))
      }
      ui.showNotification(value ? 'PowerContext token saved' : 'PowerContext token removed')
    } catch { ui.showNotification('PowerContext token update failed') }
  }

  const subscriptions = [
    events.on('chat.message.willSend', beforeSend),
    events.on('chat.message.didReceive', afterReceive),
    commands.register('status', { title: 'PowerContext status', handler: status }),
    commands.register('token', { title: 'PowerContext token', handler: token }),
  ]
  return {
    dispose() {
      lifetime.abort()
      turns.clear()
      for (const subscription of subscriptions) subscription.dispose()
    },
  }
}
