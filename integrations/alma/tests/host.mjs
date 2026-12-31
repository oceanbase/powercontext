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
// Simulate only the Alma surface. The caller supplies the PowerContext transport.
export function host(activate, options = {}) {
  const settings = { recall: true, capturePrompts: true, captureReplies: true, ...options }
  const hooks = new Map()
  const commands = new Map()
  const secrets = new Map()
  const notifications = []
  const thread = { id: 'thread-1', isIncognito: false, messages: [] }
  const register = (registry, id, handler) => {
    registry.set(id, handler)
    return { dispose: () => registry.delete(id) }
  }
  const context = {
    settings: { get: (key, fallback) => Object.hasOwn(settings, key) ? settings[key] : fallback },
    storage: { secrets },
    chat: { getThread: async () => thread, getActiveThread: async () => thread },
    events: { on: (name, handler) => register(hooks, name, handler) },
    commands: { register: (id, command) => register(commands, id, command.handler) },
    ui: { showNotification: value => notifications.push(value) },
  }
  function threadView(url) {
    const count = Number(new URL(url).searchParams.get('tail'))
    return Response.json({ ...thread, messages: thread.messages.slice(-count) })
  }
  const plugin = activate(context)
  async function send(content = 'Almaprobe', id = 'user-1', parts = [{ type: 'text', text: content }], output = {}) {
    thread.messages = [{ id: thread.id + '--' + id, threadId: thread.id, metadata: { source: 'app' }, message: { id, role: 'user', parts } }]
    await hooks.get('chat.message.willSend')({ threadId: thread.id, parts, content }, output)
    return output
  }
  async function reply(content = 'Assistant text') {
    const message = { id: 'reply-1', role: 'assistant', parts: [{ type: 'text', text: content }] }
    thread.messages.push({ id: 'stored-reply', threadId: thread.id, message })
    await hooks.get('chat.message.didReceive')({ threadId: thread.id, message })
  }
  return { plugin, context, hooks, thread, threadView, commands, notifications, settings, send, reply }
}
