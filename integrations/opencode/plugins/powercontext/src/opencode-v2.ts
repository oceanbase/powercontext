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

// The subset of the OpenCode 2 server plugin context (`@opencode/plugin` 2.4.1) that this plugin uses. OpenCode 2
// provides only `@opencode/plugin` and `effect` to plugins at run time, so the plugin declares the shapes it relies on
// here instead of importing a package that OpenCode 1 does not have.

export type Registration = unknown

export type PermissionRule = { action: string; resource: string; effect: 'allow' | 'ask' | 'deny' }

export type AgentInfo = { id: string; permissions?: PermissionRule[] }

export type AgentEditor = {
  list(): readonly AgentInfo[]
  update(id: string, update: (agent: AgentInfo) => void): void
}

export type ToolContext = {
  readonly sessionID: string
  readonly agent: string
  readonly messageID: string
  readonly id: string
  readonly signal: AbortSignal
}

export type ToolInfo = {
  name: string
  description: string
  input: Record<string, unknown>
  options?: { codemode?: boolean }
  execute: (input: unknown, context: ToolContext) => Promise<{ content: string }>
}

export type ToolEditor = { add(tool: ToolInfo): void }

export type TextPart = { type: 'text'; text: string }

export type SessionPrompt = {
  readonly sessionID: string
  readonly messageID: string
  readonly prompt: { text?: string }
}

export type SessionContext = {
  readonly sessionID: string
  system: Array<{ type: string; text?: string }>
  messages: Array<{ id: string; role: string; content: unknown }>
}

export type ModelRequest = {
  readonly sessionID: string
  readonly model: { readonly id: string; readonly providerID: string }
  headers: Record<string, string>
}

export type SessionInfo = { id: string; location?: { directory?: string } }

export type SessionEvent = { type: string; data?: { sessionID?: string } }

export type Context = {
  readonly agent: { transform(callback: (editor: AgentEditor) => void): Promise<Registration> }
  readonly event: {
    subscribe(options?: { types?: readonly string[]; signal?: AbortSignal }): AsyncIterable<SessionEvent>
  }
  readonly permission: {
    assert(input: {
      sessionID: string
      agent?: string
      action: string
      resources: string[]
      metadata?: Record<string, unknown>
      source?: { type: 'tool'; messageID: string; id: string }
    }): Promise<void>
  }
  readonly session: {
    get(input: { sessionID: string }): Promise<SessionInfo>
    hook(name: 'prompt', callback: (input: SessionPrompt) => Promise<void> | void): Promise<Registration>
    hook(name: 'context', callback: (input: SessionContext) => Promise<void> | void): Promise<Registration>
    hook(name: 'model.request', callback: (input: ModelRequest) => Promise<void> | void): Promise<Registration>
  }
  readonly tool: { transform(callback: (editor: ToolEditor) => void): Promise<Registration> }
}

export type Cleanup = () => Promise<void> | void

// The subset of the OpenCode 2 TUI plugin context (`@opencode/plugin/tui` 2.4.1) that this plugin uses. OpenCode 2
// provides `@opentui/solid` and `solid-js` to TUI plugins.
export type TuiContext = {
  readonly location?: { directory?: string }
  readonly theme: { success: unknown; error: unknown; textMuted: unknown }
  readonly data: { session: { get(sessionID: string): { location?: { directory?: string } } | undefined } }
  readonly keymap: {
    layer(factory: () => {
      mode?: string
      commands: Array<{
        id: string
        title: string
        group?: string
        palette?: true
        slash?: { name: string; aliases?: string[] }
        run: () => void
      }>
    }): void
  }
  readonly ui: {
    readonly dialog: {
      alert(options: { title: string; message: string }): Promise<void>
      prompt(options: { title: string; placeholder?: string }): Promise<string | undefined>
    }
    readonly toast: { show(options: { title?: string; message: string; variant?: 'info' | 'success' | 'warning' | 'error' }): void }
    readonly router: { current(): { type: string; sessionID?: string } }
    readonly slot: (claim: { append: 'prompt.footer.status'; render: (input: { sessionID?: string }) => unknown }) => () => void
  }
}
