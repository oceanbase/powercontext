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
import { combineSignals, readLimitedBody } from '../../dsh/plugins/powercontext/src/client.ts'
import {
  BUDGET_MS, capture, connection, eligible, failure, recall, resolveScope, serverUrl, sourceId, validToken,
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
async function local(path: string, signal: AbortSignal) {
  const port = process.env.ALMA_PORT ?? '23001'
  if (!/^\d{1,5}$/.test(port)) throw new Error('invalid_port')
  const url = 'http://127.0.0.1:' + port + '/api/' + path
  const response = await fetch(url, { signal, redirect: 'error' })
  if (!response.ok) throw new Error('alma_unavailable')
  const data = JSON.parse(new TextDecoder().decode(await readLimitedBody(response)))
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

async function inspectThread(context: Context, threadId: string, signal: AbortSignal): Promise<ThreadView | undefined> {
  // The plugin API enforces chat:read and isolation but omits isIncognito and workspaceId.
  if (!validId(threadId) || (await context.chat.getThread(threadId))?.id !== threadId) throw new Error('thread_unavailable')
  // A selected native backend owns even disabled and unbound projects. Never fall through to plugin settings.
  const settings = await local('settings', signal)
  if (settings.memory?.source === 'powercontext') return undefined
  const thread = await local('threads/' + encodeURIComponent(threadId) + '?tail=2', signal)
  if (thread.id !== threadId || thread.isIncognito !== false || thread.metadata?.isolated
    || !Array.isArray(thread.messages) || thread.messages.length > 2) throw new Error('thread_unavailable')
  const kind = context.settings.get('bindingMode', 'thread')
  if (kind !== 'thread' && kind !== 'project') throw new Error('invalid_binding_mode')
  const key = kind === 'project' ? await projectKey(thread.workspaceId, signal) : threadId
  return { messages: thread.messages, binding: { kind, external_id: key } }
}

const AUTOMATED = new Set(['cron', 'heartbeat', 'system', 'loop', 'goal', 'background-resume', 'auto', 'recovery'])

function stored(row: Row | undefined, threadId: string, role: Message['role']): Message {
  if (!row || row.threadId !== threadId || !validId(row.message.id) || row.parentToolCallId
    || row.message.role !== role || row.metadata?.isCompactionIndicator) throw new Error('message_unavailable')
  const content = text(row.message.parts)
  const metadata = row.metadata
  if (role === 'user' && (metadata?.automated || metadata?.isRecoveryInjected || AUTOMATED.has(metadata?.source ?? '')
    || content.startsWith('[System Event - CronJob "') || content.startsWith('[System: The app was restarted mid-task')
    || content.startsWith('[System: The app was restarted while you were in the middle of a task'))) {
    throw new Error('automated_message')
  }
  // Alma stores thread-prefixed row IDs but its native Source contract uses the UI message ID.
  return { id: row.message.id, role, text: content }
}

type Turn = { url?: string; promptId?: string; recall: string; prompt: string; reply: string }

export function activate(context: Context): Disposable {
  const { settings, storage, events, commands, ui } = context
  const lifetime = new AbortController()
  // Keep a bounded correlation record, never message bodies. An old reply must not follow a new binding.
  const turns = new Map<string, Turn>()
  const enabled = (key: string) => settings.get(key, false) === true
  const deadline = () => combineSignals([lifetime.signal, AbortSignal.timeout(BUDGET_MS)])

  async function beforeSend(input: Send, output: Output) {
    const { threadId, content, parts } = input
    turns.delete(threadId)
    const prepare = enabled('recall')
    const prompts = enabled('capturePrompts')
    const replies = enabled('captureReplies')
    if ((!prepare && !prompts && !replies) || output.cancel || output.parts || output.content !== undefined) return
    // Claim the slot before awaiting the host. A slower, older send cannot replace a later turn.
    const turn: Turn = {
      recall: prepare ? 'skipped' : 'disabled',
      prompt: prompts ? 'skipped' : 'disabled',
      reply: replies ? 'skipped' : 'disabled',
    }
    if (turns.size >= 256) turns.delete(turns.keys().next().value!)
    turns.set(threadId, turn)
    const signal = deadline()
    const prepareSignal = prompts ? combineSignals([signal, AbortSignal.timeout(BUDGET_MS - 500)]) : signal
    try {
      if (!content || text(parts) !== content) return
      const view = await inspectThread(context, threadId, signal)
      if (!view) return
      const row = view.messages.at(-1)
      if (!row) return
      const user = stored(row, threadId, 'user')
      // Alma prepends separate sent-at and citation parts to its model view.
      // Match the complete stored text suffix; only the stored message belongs to the user.
      if (user.text !== text(parts.slice(-row.message.parts.length))) return
      const config = await connection(settings, storage.secrets)
      if (!eligible(user.text, config.client)) return
      const scope = await resolveScope(config, view.binding, signal)
      if (turns.get(threadId) !== turn) return
      turn.url = config.url
      turn.promptId = sourceId(threadId, scope, user)
      if (replies) turn.reply = 'pending'
      if (prepare) {
        try {
          const part = await recall(config.client, scope, user.text, config.maxBytes, prepareSignal)
          prepareSignal.throwIfAborted()
          if (turns.get(threadId) !== turn) return
          if (part) output.parts = [...parts, part]
          turn.recall = part ? 'prepared' : 'empty'
        } catch (error) { turn.recall = failure(error) }
      }
      if (prompts && turns.get(threadId) === turn) {
        turn.prompt = await capture(config.client, threadId, scope, user, signal)
      }
    } catch (error) {
      if (prepare) turn.recall = failure(error)
      if (prompts) turn.prompt = 'not_sent'
    }
  }

  async function afterReceive({ threadId, message }: Receive) {
    const turn = turns.get(threadId)
    if (!turn || turn.reply !== 'pending' || !enabled('captureReplies')) return
    const signal = deadline()
    try {
      const view = await inspectThread(context, threadId, signal)
      if (!view) {
        turn.reply = 'skipped'
        return
      }
      const rows = view.messages
      const user = stored(rows.at(-2), threadId, 'user')
      const reply = stored(rows.at(-1), threadId, 'assistant')
      if (!message.id || message.role !== 'assistant' || message.id !== rows.at(-1)?.message.id
        || text(message.parts) !== reply.text) return
      const config = await connection(settings, storage.secrets)
      if (config.url !== turn.url || !eligible(reply.text, config.client)) {
        turn.reply = 'skipped'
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
    } catch {
      turn.reply = 'unavailable'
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
      const view = await inspectThread(context, threadId, signal)
      if (!view) {
        ui.showNotification('Alma manages PowerContext in Settings → Memory. Plugin hooks are inactive.')
        return { threadId, backend: 'native' }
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
      const url = serverUrl(settings)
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
