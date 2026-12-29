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

// @vitest-environment jsdom
import React, { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { HandoffAction } from '../src/ui/handoff/panel.tsx'
import { HandoffHttp, HandoffHttpError } from '../src/ui/handoff/client.ts'
import type { HandoffPorts } from '../src/ui/handoff/client.ts'
import { saveLocale } from '../src/ui/locale.ts'

const source = { sessionId: 's1', messageId: 'm1', throughSeq: 5, cwd: '/work', workspaceObservedAt: '2026-11-13T00:00:00.000Z' }
const ready = { preflightId: 'p1', revision: 2, source, targetId: 'codex-desktop', state: 'ready' }
const delivery = (preparationState: string, id = 'd1') => ({ deliveryId: id, source,
  preparationState, binding: { targetId: 'codex-desktop', preflightId: 'p1' }, recoveryActions: preparationState === 'needs_input' ? ['supply_work_input', 'create_new_version'] : ['export_package'] })
const snapshot = (item: ReturnType<typeof delivery>, attempts: unknown[] = []) => ({ delivery: item, preflight: { ...ready, source: item.source }, launchAttempts: attempts })
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } })
let element: HTMLDivElement
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  localStorage.clear()
  element = document.createElement('div'); document.body.append(element); root = createRoot(element)
})
afterEach(async () => {
  await act(async () => root.unmount())
  element.remove(); vi.unstubAllGlobals(); vi.useRealTimers()
})
const flush = async () => { await act(async () => { await Promise.resolve(); await Promise.resolve() }) }
function button(label: string) {
  const found = [...document.body.querySelectorAll('button')].find(b => b.textContent?.includes(label) || b.getAttribute('aria-label')?.includes(label))
  if (!found) throw new Error(`Missing button ${label}: ${document.body.textContent}`)
  return found
}
async function click(label: string) {
  await act(async () => { button(label).click(); await Promise.resolve() })
  await flush()
}
async function closeMenu() {
  await act(async () => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })) })
  await flush()
}
async function openHistory() {
  if (![...document.body.querySelectorAll('button')].some(item => item.textContent === '交接记录')) await click('返回')
  await click('交接记录')
  await flush()
}
async function select(index: number, value: string) {
  const item = document.body.querySelectorAll('select')[index]
  await act(async () => { item.value = value; item.dispatchEvent(new Event('change', { bubbles: true })) })
}
async function input(index: number, value: string) {
  const item = document.body.querySelectorAll('textarea')[index]
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(item, value)
    item.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
type TestTurn = { end?: { data: { reason: { kind: string } } } }
function props(ports: HandoffPorts, id = 'm1', latestId = 'm1', turns?: ReadonlyMap<number, TestTurn>) {
  const chat = { timeline: { turnOrder: [1], ...(turns && { turns }) }, locations: { getTurn: () => ['last'] },
    nodes: { get: () => ({ kind: 'turn-tail', data: { closing: { finalNode: { messageId: latestId } } } }) } }
  return { sessionId: 's1', messageId: id, ports, useChat: <T,>(selector: (value: typeof chat) => T) => selector(chat) }
}

it('requires the latest turn to be completed even when rc.5 projects a durable closing message ID', async () => {
  const resolveBoundary = vi.fn().mockRejectedValue(new HandoffHttpError('stale_preflight', 409))
  const ports = { resolveBoundary, readReceipt: vi.fn() }
  const fetcher = vi.fn(async () => json({ targets: [{ targetId: 'codex-desktop', availability: 'requires_preflight' }] }))
  vi.stubGlobal('fetch', fetcher)
  const renderTurn = async (turn?: TestTurn) => {
    const turns = new Map<number, TestTurn>(turn ? [[1, turn]] : [])
    await act(async () => root.render(React.createElement(HandoffAction, props(ports, 'm1', 'm1', turns))))
  }
  await renderTurn({ end: { data: { reason: { kind: 'max-tokens' } } } })
  expect(element.querySelector('button')).toBeNull()
  await renderTurn({})
  expect(element.querySelector('button')).toBeNull()
  await renderTurn()
  expect(element.querySelector('button')).toBeNull()
  expect(resolveBoundary).not.toHaveBeenCalled()
  expect(fetcher).not.toHaveBeenCalled()
  await renderTurn({ end: { data: { reason: { kind: 'completed' } } } })
  await click('交接给其他 Agent')
  expect(resolveBoundary).toHaveBeenCalledWith('s1', 'm1', expect.any(AbortSignal))
  expect(button('Codex Desktop').getAttribute('aria-disabled')).toBe('true')
  expect(document.body.querySelector('[role="alert"]')).not.toBeNull()
})

it('opens the three native targets in a right-side portal and returns focus on outside dismissal', async () => {
  const fetcher = vi.fn(async () => json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] }))
  vi.stubGlobal('fetch', fetcher)
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  const trigger = button('交接给其他 Agent')
  expect(trigger.textContent).toBe('')
  await click('交接给其他 Agent')
  const menu = document.body.querySelector('[role="menu"]')!
  expect(menu.parentElement).toBe(document.body)
  expect(menu.getAttribute('data-side')).toBe('right')
  expect(menu.getAttribute('data-portal')).toBe('true')
  expect([...menu.querySelectorAll('[role="menuitem"]')].map(item => item.textContent)).toEqual(['Codex Desktop', 'Claude Desktop (Code)', 'Claude Code CLI'])
  expect(document.activeElement?.textContent).toBe('Codex Desktop')
  await act(async () => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true })) })
  expect(document.activeElement?.textContent).toBe('Claude Desktop (Code)')
  await act(async () => { document.body.dispatchEvent(new Event('pointerdown', { bubbles: true })) })
  expect(document.body.querySelector('[role="menu"]')).toBeNull()
  expect(document.activeElement).toBe(trigger)
  expect(fetcher).toHaveBeenCalledTimes(1)
})

it('rebinds the toolbar anchor when switching compact secondary views and back', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => String(url) === '/powercontext/targets'
    ? json({ targets: [] }) : json({ deliveries: [] })))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  const firstMenu = document.body.querySelector('[role="menu"]')!
  expect(firstMenu.getAttribute('data-trigger-anchor')).toBe('交接给其他 Agent')
  await click('安装检查')
  const diagnosticsMenu = document.body.querySelector('[role="menu"]')!
  expect(diagnosticsMenu).not.toBe(firstMenu)
  expect(diagnosticsMenu.getAttribute('data-trigger-anchor')).toBe('交接给其他 Agent')
  expect(document.activeElement?.className).toBe('pc-handoff-panel')
  await click('返回')
  const returnedMenu = document.body.querySelector('[role="menu"]')!
  expect(returnedMenu).not.toBe(diagnosticsMenu)
  expect(returnedMenu.getAttribute('data-trigger-anchor')).toBe('交接给其他 Agent')
  expect(document.activeElement?.textContent).toBe('Codex Desktop')
  await click('交接记录')
  expect(document.body.textContent).toContain('此会话没有已保存的交接')
  expect(document.body.querySelector('details')).toBeNull()
  await click('返回')
  expect(document.body.querySelector('[role="menu"]')?.getAttribute('data-trigger-anchor')).toBe('交接给其他 Agent')
})

it.each(['boundary', 'targets'] as const)('retries %s discovery after reopening without starting a handoff', async failedRead => {
  const fetcher = vi.fn(async (url: RequestInfo | URL) => {
    if (String(url) === '/powercontext/targets') {
      return json({ targets: [{ targetId: 'codex-desktop', diagnostics: 'available', availability: 'requires_preflight' }] })
    }
    if (String(url) === '/powercontext/targets/codex-desktop/diagnose') {
      return json({ targetId: 'codex-desktop', state: 'present', version: '1.2.3' })
    }
    throw new Error(`unexpected request ${url}`)
  })
  const resolveBoundary = vi.fn(async () => source)
  if (failedRead === 'boundary') resolveBoundary.mockRejectedValueOnce(new HandoffHttpError('integration_unavailable', 503))
  else fetcher.mockResolvedValueOnce(json({ code: 'integration_unavailable' }, 503))
  vi.stubGlobal('fetch', fetcher)
  localStorage.setItem('powercontext.dsh.locale', 'en')
  const ports: HandoffPorts = { resolveBoundary, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('Hand off to another agent')
  expect(button('Codex Desktop').getAttribute('aria-disabled')).toBe('true')
  if (failedRead === 'boundary') {
    await click('Installation checks')
    expect(document.body.textContent).toContain('Installed, version: 1.2.3')
    await click('Back')
  }
  await closeMenu()
  await click('Hand off to another agent')
  expect(button('Codex Desktop').getAttribute('aria-disabled')).not.toBe('true')
  expect(resolveBoundary).toHaveBeenCalledTimes(failedRead === 'boundary' ? 2 : 1)
  expect(fetcher.mock.calls.filter(([url]) => url === '/powercontext/targets')).toHaveLength(failedRead === 'targets' ? 2 : 1)
  expect(fetcher.mock.calls.some(([url]) => /preflights|deliveries/u.test(String(url)))).toBe(false)
})

it('checks installation without allowing unqualified targets to prepare or launch', async () => {
  const ids = ['codex-desktop', 'claude-desktop', 'claude-code-cli']
  const targets = ids.map(targetId => ({ targetId, name: targetId, diagnostics: 'available', availability: 'unavailable', action: 'manual_setup_or_export' }))
  const saved = { ...delivery('prepared', 'saved'), createdAt: '2026-11-12T00:00:00Z', pinned: false }
  const calls: string[] = []
  let codexChecks = 0
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url); calls.push(path)
    if (path === '/powercontext/targets') return json({ targets })
    if (path === '/powercontext/targets/codex-desktop/diagnose') return ++codexChecks === 1
      ? json({ targetId: ids[0], state: 'present', version: '1.2.3' }) : json({ code: 'integration_unavailable' }, 503)
    if (path === '/powercontext/targets/claude-desktop/diagnose') return json({ targetId: ids[1], state: 'missing' })
    if (path === '/powercontext/targets/claude-code-cli/diagnose') return json({ targetId: ids[2], state: 'unqualified', version: '2.1.324' })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/saved?sessionId=s1') return json(snapshot(saved))
    throw new Error(`unexpected request ${path}`)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  expect(button('Codex Desktop').getAttribute('aria-disabled')).toBe('true')
  expect(button('Codex Desktop').title).toContain('尚未通过交接验证')
  expect(document.body.querySelector('a[download]')).toBeNull()
  await click('安装检查')
  expect(document.body.querySelectorAll('.pc-handoff-diagnostic-row button')).toHaveLength(0)
  expect(document.body.textContent).toContain('已安装，版本: 1.2.3')
  expect(document.body.textContent).toContain('未检测到安装')
  expect(document.body.textContent).toContain('已安装，版本: 2.1.324 · 当前版本尚未通过交接验证')
  await click('返回'); await click('安装检查')
  expect(document.body.textContent).not.toContain('已安装，版本: 1.2.3')
  expect(document.body.textContent).toContain('检查失败')
  await openHistory()
  await flush(); await click('查看交付')
  expect(button('打开目标').disabled).toBe(true)
  expect(document.body.querySelector('a[download]')?.getAttribute('href')).toContain('/deliveries/saved/export')
  expect(calls.filter(path => path.includes('/diagnose'))).toHaveLength(6)
  expect(calls.some(path => path.includes('/preflights') || path.endsWith('/launch'))).toBe(false)
})

it('shows the English unsupported diagnostic without claiming a verified handoff', async () => {
  localStorage.setItem('powercontext.dsh.locale', 'en')
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => String(url) === '/powercontext/targets'
    ? json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', diagnostics: 'available', availability: 'unavailable', action: 'manual_setup_or_export' }] })
    : json({ targetId: 'codex-desktop', state: 'unsupported' })))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('Hand off to another agent'); await click('Installation checks')
  expect(document.body.textContent).toContain('Installation check is not supported on this platform')
  expect(document.body.textContent).not.toContain('Current version not yet validated for handoff')
  await click('Back'); expect(button('Codex Desktop').getAttribute('aria-disabled')).toBe('true')
})

it('runs available installation checks in parallel and ignores results from closed or earlier views', async () => {
  const requests: Array<{ path: string; signal: AbortSignal; resolve(value: Response): void }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [
      { targetId: 'codex-desktop', diagnostics: 'available', availability: 'unavailable' },
      { targetId: 'claude-desktop', diagnostics: 'available', availability: 'unavailable' },
      { targetId: 'claude-code-cli', diagnostics: 'unavailable', availability: 'unavailable' },
    ] })
    if (path.endsWith('/diagnose')) return await new Promise<Response>(resolve => requests.push({ path, signal: init!.signal as AbortSignal, resolve }))
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('安装检查')
  expect(requests.map(item => item.path)).toEqual(['/powercontext/targets/codex-desktop/diagnose', '/powercontext/targets/claude-desktop/diagnose'])
  expect(document.body.querySelectorAll('.pc-handoff-diagnostic-status .pc-handoff-spinner')).toHaveLength(2)
  expect(document.body.textContent).toContain('检查不可用')
  await act(async () => { requests[0].resolve(json({ targetId: 'codex-desktop', state: 'present', version: '1.0' })) }); await flush()
  expect(document.body.textContent).toContain('已安装，版本: 1.0')
  expect(document.body.querySelectorAll('.pc-handoff-diagnostic-status .pc-handoff-spinner')).toHaveLength(1)
  expect(button('返回').disabled).toBe(false)
  await click('返回')
  expect(requests[0].signal.aborted && requests[1].signal.aborted).toBe(true)
  await click('安装检查')
  expect(requests).toHaveLength(4)
  await act(async () => { requests[1].resolve(json({ targetId: 'claude-desktop', state: 'present', version: 'old' })) }); await flush()
  expect(document.body.textContent).not.toContain('old')
  expect(document.body.querySelectorAll('.pc-handoff-diagnostic-status .pc-handoff-spinner')).toHaveLength(2)
  await closeMenu()
  expect(requests[2].signal.aborted && requests[3].signal.aborted).toBe(true)
  await click('交接给其他 Agent')
  expect(requests).toHaveLength(6)
  await act(async () => {
    requests[2].resolve(json({ targetId: 'codex-desktop', state: 'present', version: 'stale' }))
    requests[3].resolve(json({ targetId: 'claude-desktop', state: 'missing' }))
    requests[4].resolve(json({ code: 'integration_unavailable' }, 503))
    requests[5].resolve(json({ targetId: 'claude-desktop', state: 'unsupported' }))
  }); await flush()
  expect(document.body.textContent).not.toContain('stale')
  expect(document.body.textContent).toContain('检查失败')
  expect(document.body.textContent).toContain('当前平台不支持检查')
  expect(document.body.querySelectorAll('.pc-handoff-diagnostic-status .pc-handoff-spinner')).toHaveLength(0)
})

function manualFlow(targetId: string, detectedVersion = '9.12.3-beta.4', preflightId = 'p1') {
  const detectOnly = targetId === 'claude-desktop'
  const target = detectOnly ? { targetId, availability: 'unavailable', manualDelivery: true, action: 'manual_setup_or_export' }
    : { targetId, availability: 'requires_preflight', action: 'preflight' }
  const check = { ...ready, preflightId, targetId, detectedVersion, state: 'needs_user_action', agent: 'present',
    nextAction: detectOnly ? 'manual_only' : 'version_not_verified' }
  const binding = { targetId, source, targetVersion: detectedVersion, preflightId: check.preflightId, revision: 4,
    scopeId: 'scope-project', deliveryMode: 'manual' }
  const approved = { ...ready, preflightId, targetId, detectedVersion, state: 'manual_ready', binding, revision: binding.revision }
  const saved = (state = 'prepared', id = 'manual-1') => ({
    delivery: { ...delivery(state, id), binding, createdAt: '2026-11-13T00:00:00Z' }, preflight: approved, launchAttempts: [],
  })
  return { target, check, approved, saved }
}

it.each([
  { locale: 'zh-CN', targetId: 'codex-desktop', name: 'Codex Desktop', open: '交接给其他 Agent', prepare: '准备手动交接',
    reason: '此版本的自动打开和草稿预填尚未通过验证', warning: '不会自动启动应用、安装插件或发送消息', copy: '复制提示词',
    refresh: '刷新接收确认', accepted: '接收方已确认', prompt: '请读取交接包。' },
  { locale: 'en', targetId: 'claude-code-cli', name: 'Claude Code CLI', open: 'Hand off to another agent', prepare: 'Prepare for manual handoff',
    reason: 'have not been verified for this version', warning: 'won’t launch an app, install a plugin or send a message', copy: 'Copy prompt',
    refresh: 'Refresh receipt', accepted: 'accepted', prompt: 'Read this handoff package.' },
  { locale: 'en', targetId: 'claude-desktop', name: 'Claude Desktop (Code)', open: 'Hand off to another agent', prepare: 'Prepare for manual handoff',
    reason: 'Only installation detection is supported', warning: 'won’t launch an app, install a plugin or send a message', copy: 'Copy prompt',
    refresh: 'Refresh receipt', accepted: 'accepted', prompt: 'Read this handoff package.' },
])('requires explicit manual delivery for $targetId and offers a localized prompt without launching or polling', async ui => {
  const { target, check, approved, saved } = manualFlow(ui.targetId)
  const prompt = `${ui.prompt}\n"~/.powercontext-dsh-handoff/owner/manual-1.package.json"`
  const writeText = vi.fn(async (_value: string) => {})
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  localStorage.setItem('powercontext.dsh.locale', ui.locale)
  const requests: { path: string; body?: unknown; method: string }[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [target] })
    requests.push({ path, body: init?.body && JSON.parse(String(init.body)), method: init?.method ?? 'GET' })
    if (path.endsWith('/preflights')) return json(check)
    if (path.endsWith('/p1/manual')) return json(approved)
    if (path.endsWith('/deliveries')) return json(saved())
    if (path.includes('/prompt?')) return json({ deliveryId: 'manual-1', prompt })
    throw new Error(path)
  }))
  const readReceipt = vi.fn().mockResolvedValue({ deliveryId: 'manual-1', state: 'accepted', readState: 'verified' })
  await act(async () => root.render(React.createElement(HandoffAction, props({ resolveBoundary: async () => source, readReceipt }))))
  await click(ui.open); await click(ui.name)
  expect(requests).toEqual([{ path: '/powercontext/preflights', method: 'POST', body: expect.objectContaining({ source, targetId: ui.targetId }) }])
  for (const text of [check.detectedVersion, ui.reason, ui.warning, 'PowerContext Server', 'Scope']) expect(document.body.textContent).toContain(text)
  expect(document.body.textContent).not.toMatch(/configure|配置目标|重新检查|check again|Allow installation|同意安装/i)
  await click(ui.prepare)
  expect(requests.slice(1)).toEqual([
    { path: '/powercontext/preflights/p1/manual', method: 'POST', body: { sessionId: 's1', expectedRevision: 2 } },
    { path: '/powercontext/deliveries', method: 'POST', body: { source, preflightId: 'p1', expectedRevision: 4, locale: ui.locale, requestId: expect.any(String) } },
    { path: `/powercontext/deliveries/manual-1/prompt?sessionId=s1&locale=${ui.locale}`, method: 'GET', body: undefined },
  ])
  for (const text of [source.cwd, approved.binding.scopeId, 'PowerContext Server']) expect(document.body.textContent).toContain(text)
  if (ui.targetId === 'claude-desktop') expect(document.body.textContent).toContain('local Code session')
  expect(document.body.textContent).not.toMatch(/打开目标|重试打开|Open target|Retry opening|prefilled draft|发送预填/)
  expect(document.body.querySelector('a[download]')?.getAttribute('href')).toBe('/powercontext/deliveries/manual-1/export?sessionId=s1')
  const guidance = ui.locale === 'zh-CN'
    ? ['带引号的原始路径', '单独占一行', '导出的交接包仅供查看', '发送后请刷新接收确认']
    : ['original quoted path unchanged on its own line', 'exported package is for inspection only', 'Refresh the receipt after sending']
  for (const text of guidance) expect(document.body.textContent).toContain(text)
  expect(document.body.textContent).not.toMatch(/更新提示词中的路径|update the path in the prompt/i)
  expect(document.body.querySelector('textarea')?.value).toBe(prompt)
  expect(writeText).not.toHaveBeenCalled()
  await click(ui.copy)
  expect(writeText.mock.calls).toEqual([[prompt]])
  expect(readReceipt).not.toHaveBeenCalled()
  await click(ui.refresh)
  expect(readReceipt.mock.calls).toEqual([['manual-1', 's1']])
  expect(document.body.textContent).toContain(ui.accepted)
  expect(document.body.textContent).not.toMatch(/核对后发送|review and send/)
})

it('rechecks a manual offer on target reselection and can detect a qualified version without preparing or opening it', async () => {
  const original = manualFlow('codex-desktop', '9.2.0')
  const updated = manualFlow('codex-desktop', '9.2.1', 'p2')
  const ids: string[] = []
  const unexpected: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [original.target] })
    if (path.endsWith('/preflights')) {
      ids.push(JSON.parse(String(init?.body)).requestId)
      if (ids.length === 1) return json(original.check)
      if (ids.length === 2) return json(updated.check)
      return json({ ...ready, preflightId: 'p3' })
    }
    unexpected.push(path)
    throw new Error(path)
  }))
  const ports = { resolveBoundary: async () => source, readReceipt: vi.fn() }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(document.body.textContent).toContain('9.2.0')
  await click('更换目标'); await click('Codex Desktop')
  expect(document.body.textContent).toContain('9.2.1')
  expect(document.body.textContent).not.toContain('9.2.0')
  await click('重新检测版本')
  expect(new Set(ids).size).toBe(3)
  expect(button('整理交接').disabled).toBe(false)
  expect(document.body.textContent).not.toContain('准备手动交接')
  expect(unexpected).toEqual([])
})

it('refreshes a rejected manual offer and copies only the current target’s prompt after a switch', async () => {
  const first = manualFlow('codex-desktop', '9.2.0')
  const updated = manualFlow('codex-desktop', '9.2.1', 'p2')
  const second = manualFlow('claude-desktop', '1.8.0', 'p3')
  let finishCopy!: () => void
  const writeText = vi.fn((_prompt: string) => new Promise<void>(resolve => { finishCopy = resolve }))
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  let finishOld!: (response: Response) => void
  let oldSignal!: AbortSignal
  let checks = 0
  let selected = first
  const unexpected: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [first.target, second.target] })
    if (path.endsWith('/preflights')) {
      selected = JSON.parse(String(init?.body)).targetId === 'claude-desktop' ? second : ++checks === 1 ? first : updated
      return json(selected.check)
    }
    if (path.endsWith(`/${selected.check.preflightId}/manual`)) return json(selected === first
      ? { ...first.check, state: 'failed', code: 'binding_mismatch', nextAction: 'run_preflight_again' } : selected.approved)
    if (path.endsWith('/deliveries')) return json(selected.saved('prepared', selected.target.targetId))
    if (path.includes('/codex-desktop/prompt?')) {
      oldSignal = init!.signal as AbortSignal
      return new Promise<Response>(resolve => { finishOld = resolve })
    }
    if (path.includes('/claude-desktop/prompt?')) return json({ deliveryId: 'claude-desktop', prompt: 'Continue in Code.' })
    unexpected.push(path)
    throw new Error(path)
  }))
  localStorage.setItem('powercontext.dsh.locale', 'en')
  const ports = { resolveBoundary: async () => source, readReceipt: vi.fn() }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('Hand off to another agent'); await click('Codex Desktop'); await click('Prepare for manual handoff')
  expect(document.body.textContent).toContain('target version or source environment')
  await click('Detect version again')
  expect(document.body.textContent).toContain('9.2.1')
  await click('Prepare for manual handoff')
  expect(document.body.textContent).toContain('Loading prompt')
  await click('Change target'); await click('Claude Desktop'); await click('Prepare for manual handoff')
  expect(oldSignal.aborted).toBe(true)
  await act(async () => finishOld(json({ deliveryId: 'codex-desktop', prompt: 'Old prompt' })))
  expect(document.body.querySelector('textarea')?.value).toBe('Continue in Code.')
  expect(writeText).not.toHaveBeenCalled()
  await click('Copy prompt')
  expect(button('Copy prompt').disabled).toBe(true)
  expect(document.body.textContent).not.toContain('Prompt copied')
  await act(async () => finishCopy())
  expect(writeText.mock.calls).toEqual([['Continue in Code.']])
  expect(document.body.textContent).toContain('Prompt copied')
  expect(unexpected).toEqual([])
})

it('recovers a saved manual delivery using its own folder and scope and falls back to selectable text on clipboard denial', async () => {
  const { saved } = manualFlow('claude-desktop')
  const item = saved().delivery
  const old = { ...source, cwd: '/old/project', messageId: 'older', throughSeq: 1 }
  const original = { ...item, source: old, binding: { ...item.binding, source: old } }
  const calls: string[] = []
  const writeText = vi.fn().mockRejectedValue(new Error('clipboard blocked'))
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url); calls.push(path)
    if (path.endsWith('/targets')) return json({ targets: [{ targetId: 'claude-desktop', availability: 'requires_preflight' }] })
    if (path.endsWith('/deliveries?sessionId=s1')) return json({ deliveries: [original] })
    if (path.endsWith('/manual-1?sessionId=s1')) return json({ delivery: original, preflight: null, launchAttempts: [] })
    if (path.endsWith('/prompt?sessionId=s1&locale=zh-CN')) return json({ deliveryId: 'manual-1', prompt: '请读取原交接包。' })
    throw new Error(path)
  }))
  const readReceipt = vi.fn().mockResolvedValue({ deliveryId: 'manual-1', state: 'awaiting', readState: 'not_found' })
  await act(async () => root.render(React.createElement(HandoffAction, props({ resolveBoundary: async () => source, readReceipt }))))
  await click('交接给其他 Agent'); await openHistory(); await click('查看交付')
  expect(document.body.textContent).toContain(old.cwd)
  expect(document.body.textContent).toContain(original.binding.scopeId)
  expect(document.body.textContent).not.toMatch(/打开目标|重试打开/)
  expect(writeText).not.toHaveBeenCalled()
  await click('复制提示词')
  const field = document.body.querySelector('textarea')!
  expect(field.readOnly).toBe(true)
  expect(field.value.slice(field.selectionStart, field.selectionEnd)).toBe('请读取原交接包。')
  expect(document.body.textContent).toContain('手动复制')
  expect(document.body.textContent).not.toContain('clipboard blocked')
  expect(document.body.querySelector('a[download]')?.getAttribute('href')).toContain('/manual-1/export')
  expect(readReceipt).not.toHaveBeenCalled()
  await click('刷新接收确认')
  expect(document.body.textContent).toContain('未找到回执')
  expect(calls.some(path => /preflights|launch|install/.test(path))).toBe(false)
})

it('keeps manual approval and preparation retries bound to the detected target, then accepts edited work without opening', async () => {
  const { target, check, approved, saved } = manualFlow('claude-desktop')
  const approvals: unknown[] = []
  const preparations: { requestId: string }[] = []
  const unexpected: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [target] })
    if (path.endsWith('/preflights')) return json(check)
    if (path.endsWith('/p1/manual')) {
      approvals.push(JSON.parse(String(init?.body)))
      if (approvals.length === 1) throw new TypeError('lost response')
      return json(approved)
    }
    if (path.endsWith('/deliveries')) {
      preparations.push(JSON.parse(String(init?.body)))
      if (preparations.length === 1) throw new TypeError('lost response')
      return json(preparations.length === 2 ? saved('needs_input') : saved('prepared', 'successor'))
    }
    if (path.includes('/successor/prompt?')) return json({ deliveryId: 'successor', prompt: '请继续。' })
    unexpected.push(path)
    throw new Error(path)
  }))
  const ports = { resolveBoundary: async () => source, readReceipt: vi.fn() }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Claude Desktop')
  await click('准备手动交接')
  expect(preparations).toHaveLength(0)
  await click('准备手动交接'); await click('准备手动交接')
  expect(approvals).toEqual([{ sessionId: 's1', expectedRevision: 2 }, { sessionId: 's1', expectedRevision: 2 }])
  expect(preparations).toHaveLength(2)
  expect(preparations[1]).toEqual(preparations[0])
  await click('手动填写'); await select(0, 'blocked'); await input(0, '修复'); await input(1, '尚未验证')
  await click('使用填写内容准备')
  expect(preparations[2]).toMatchObject({ source, expectedRevision: 4, preflightId: 'p1', supersedesDeliveryId: 'manual-1',
    workInput: { objective: '修复', disposition: 'blocked' } })
  expect(preparations[2].requestId).not.toBe(preparations[1].requestId)
  expect(document.body.textContent).not.toContain('打开目标')
  expect(document.body.querySelector('textarea')?.value).toBe('请继续。')
  expect(unexpected).toEqual([])
})

it.each(['changed reply', 'wrong boundary', 'missing manual binding'])('stops before preparation on %s during manual approval', async problem => {
  const { target, check, approved } = manualFlow('claude-code-cli')
  let finish!: (value: Response) => void
  const unexpected: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [target] })
    if (path.endsWith('/preflights')) return json(check)
    if (path.endsWith('/p1/manual')) return new Promise<Response>(resolve => { finish = resolve })
    unexpected.push(path)
    throw new Error(path)
  }))
  const ports = { resolveBoundary: async () => source, readReceipt: vi.fn() }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Claude Code CLI'); await click('准备手动交接')
  if (problem === 'changed reply') await act(async () => root.render(React.createElement(HandoffAction, props(ports, 'm1', 'm2'))))
  await act(async () => finish(json(problem === 'wrong boundary' ? { ...approved, source: { ...source, cwd: '/other' } }
    : problem === 'missing manual binding' ? { ...approved, binding: undefined } : approved)))
  expect(document.body.querySelector('[role="alert"]')).not.toBeNull()
  if (problem === 'changed reply') expect(button('准备手动交接').disabled).toBe(true)
  expect(unexpected).toEqual([])
})

it('keeps export and receipt available when the native launch fails and rejects a prompt for a different delivery', async () => {
  const prompt = 'Please read the package.'
  const calls: string[] = []
  const writeText = vi.fn()
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url); calls.push(path)
    if (path.endsWith('/targets')) return json({ targets: [{ targetId: 'codex-desktop', availability: 'requires_preflight' }] })
    if (path.endsWith('/preflights')) return json(ready)
    if (path.endsWith('/deliveries')) return json(snapshot(delivery('prepared')))
    if (path.endsWith('/launch')) return json({ launchAttemptId: 'l1', state: 'failed' })
    if (path.endsWith('/d1/prompt?sessionId=s1&locale=zh-CN')) return json({ deliveryId: 'd2', prompt: 'wrong package' })
    if (path.endsWith('/d1/prompt?sessionId=s1&locale=en')) return json({ deliveryId: 'd1', prompt })
    throw new Error(path)
  }))
  const readReceipt = vi.fn()
  await act(async () => root.render(React.createElement(HandoffAction, props({ resolveBoundary: async () => source, readReceipt }))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(document.body.textContent).toContain('无法读取提示词')
  expect(document.body.querySelector('textarea')).toBeNull()
  expect(document.body.querySelector('a[download]')?.getAttribute('href')).toContain('/d1/export')
  expect(button('刷新接收确认').disabled).toBe(false)
  await act(async () => saveLocale('en')); await flush()
  expect(button('Retry opening explicitly').disabled).toBe(false)
  expect(writeText).not.toHaveBeenCalled()
  await click('Copy prompt')
  expect(writeText.mock.calls).toEqual([[prompt]])
  expect(readReceipt).not.toHaveBeenCalled()
  expect(calls.filter(path => path.endsWith('/launch'))).toHaveLength(1)
})

it('preflights, prepares and opens once from the target selection without showing a form', async () => {
  const operations: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight' }] })
    operations.push(path)
    const body = JSON.parse(String(init?.body))
    if (path.endsWith('/preflights')) { expect(body.source).toEqual(source); return json(ready) }
    if (path.endsWith('/deliveries')) {
      expect(body).toMatchObject({ source, preflightId: ready.preflightId, expectedRevision: ready.revision, locale: 'zh-CN' })
      expect(body).not.toHaveProperty('workInput')
      return json(snapshot(delivery('prepared')))
    }
    if (path.endsWith('/d1/launch')) {
      expect(body).toMatchObject({ sessionId: 's1', targetId: 'codex-desktop', locale: 'zh-CN' })
      expect(body).not.toHaveProperty('retryOf')
      return json({ launchAttemptId: 'l1', state: 'opened', createdAt: new Date().toISOString() })
    }
    throw new Error(path)
  }))
  await act(async () => root.render(React.createElement(HandoffAction, props({ resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(operations).toEqual(['/powercontext/preflights', '/powercontext/deliveries', '/powercontext/deliveries/d1/launch'])
  expect(document.body.querySelector('textarea')).toBeNull()
  expect(document.body.textContent).toContain('发送预填草稿')
  await closeMenu(); await click('交接给其他 Agent')
  expect(operations).toHaveLength(3)
})

it('does not auto-open if a cancelled preparation returns a saved package late', async () => {
  let complete!: (response: Response) => void
  const launched = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight' }] })
    if (path.endsWith('/preflights')) return json(ready)
    if (path.endsWith('/deliveries')) return new Promise<Response>(resolve => { complete = resolve })
    launched()
    throw new Error(path)
  }))
  await act(async () => root.render(React.createElement(HandoffAction, props({ resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('取消交接')
  await act(async () => complete(json(snapshot(delivery('prepared')))))
  expect(launched).not.toHaveBeenCalled()
  expect(button('打开目标').disabled).toBe(false)
})

it('can change targets during preparation and after launch without deleting or reopening an earlier delivery', async () => {
  const boundary = { ...source, sessionId: 'target-switch' }
  const ids = ['codex-desktop', 'claude-desktop', 'claude-code-cli']
  const checked: string[] = []
  const launches: Array<{ id: string; locale: string }> = []
  let firstSignal: AbortSignal | undefined
  let complete!: () => void
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path.endsWith('/targets')) return json({ targets: ids.map(targetId => ({ targetId, availability: 'requires_preflight' })) })
    const body = JSON.parse(String(init?.body))
    if (path.endsWith('/preflights')) {
      checked.push(body.targetId)
      expect(body.source).toEqual(boundary)
      return json({ ...ready, source: boundary, targetId: body.targetId, preflightId: body.targetId })
    }
    if (path.endsWith('/deliveries')) {
      const item = { ...delivery('prepared', body.preflightId), source: boundary,
        binding: { targetId: body.preflightId, preflightId: body.preflightId } }
      const response = () => json({ ...snapshot(item), preflight: { ...ready, source: boundary, ...item.binding } })
      if (body.preflightId === 'codex-desktop') {
        firstSignal = init!.signal as AbortSignal
        return new Promise<Response>(resolve => { complete = () => resolve(response()) })
      }
      return response()
    }
    if (path.endsWith('/launch')) {
      launches.push({ id: body.targetId, locale: body.locale })
      return json({ launchAttemptId: body.targetId, state: 'opened', createdAt: new Date().toISOString() })
    }
    throw new Error(path)
  }))
  await act(async () => root.render(React.createElement(HandoffAction, {
    ...props({ resolveBoundary: async () => boundary, readReceipt: async () => { throw new Error('unused') } }),
    sessionId: boundary.sessionId,
  })))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  await click('更换目标')
  expect(firstSignal?.aborted).toBe(true)
  await act(async () => complete())
  for (const name of ['Codex Desktop', 'Claude Desktop (Code)', 'Claude Code CLI']) {
    expect(button(name).getAttribute('aria-disabled')).not.toBe('true')
  }
  expect(launches).toEqual([])
  // A preference changed while the slot is already mounted applies to the next launch.
  await act(async () => { saveLocale('en') })
  await click('Claude Desktop (Code)')
  await click('Change target'); await click('Claude Code CLI')
  expect(checked).toEqual(ids)
  expect(launches).toEqual([{ id: 'claude-desktop', locale: 'en' }, { id: 'claude-code-cli', locale: 'en' }])
})

it('uses the selected boundary, preserves a manual handoff, and keeps an accepted receipt when a later read fails', async () => {
  const sent: Array<{ path: string; body: Record<string, unknown> }> = []
  const fetcher = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>
    sent.push({ path, body })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries') return json(body.workInput ? snapshot(delivery('prepared', 'd2')) : snapshot(delivery('needs_input')))
    if (path === '/powercontext/deliveries/d2/launch') return json({ launchAttemptId: 'l1', state: 'opened', createdAt: new Date().toISOString() })
    throw new Error(`unexpected request ${path}`)
  })
  vi.stubGlobal('fetch', fetcher)
  const receipt = vi.fn().mockResolvedValueOnce({ deliveryId: 'd2', state: 'accepted', readState: 'verified',
    observedAt: new Date().toISOString(), attribution: { kind: 'self_reported', receiver: 'receiver-a' } })
    .mockRejectedValue(new HandoffHttpError('integration_unavailable', 503))
  const ports = { resolveBoundary: vi.fn(async () => source), readReceipt: receipt }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await click('Codex Desktop'); await click('手动填写')
  for (const field of [document.body.querySelector('textarea')!, document.body.querySelector('select')!]) {
    field.focus()
    for (const key of ['ArrowDown', 'ArrowUp', 'Home', 'End']) {
      const arrow = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })
      await act(async () => { field.dispatchEvent(arrow) })
      expect(arrow.defaultPrevented).toBe(false)
      expect(document.activeElement).toBe(field)
    }
    for (const shiftKey of [false, true]) {
      const tab = new KeyboardEvent('keydown', { key: 'Tab', shiftKey, bubbles: true, cancelable: true })
      await act(async () => { field.dispatchEvent(tab) })
      expect(tab.defaultPrevented).toBe(false)
      expect(document.body.querySelector('[role="menu"]')).not.toBeNull()
    }
  }
  await select(0, 'blocked'); await input(0, 'Fix bug'); await input(1, 'Checks failed'); await input(2, 'Investigate'); await input(3, 'Old state unknown')
  await click('使用填写内容准备')
  const request = sent.filter(x => x.path === '/powercontext/deliveries').at(-1)!.body
  expect(request).toMatchObject({ source, preflightId: 'p1', expectedRevision: 2, supersedesDeliveryId: 'd1',
    workInput: { objective: 'Fix bug', disposition: 'blocked', state: [{ text: 'Checks failed', basis: 'declared' }] } })
  await click('打开目标'); await flush()
  expect(document.body.textContent).toContain('接收方已确认')
  expect(document.body.textContent).toContain('接收方自行报告')
  const refresh = [...document.body.querySelectorAll('button')].filter(b => b.textContent === '刷新状态').at(-1)!
  await act(async () => { refresh.click(); await Promise.resolve() }); await flush()
  expect(document.body.textContent).toContain('接收方已确认')
  expect(document.body.textContent).toContain('服务不可用')
  await closeMenu()
  expect(document.body.querySelector('[role="menu"]')).toBeNull()
  await click('交接给其他 Agent')
  expect(document.body.textContent).toContain('接收方已确认')
})

it('resolves boundaries and reads receipt through the exact owner-local HTTP routes', async () => {
  const fetcher = vi.fn(async (url: RequestInfo | URL) => {
    if (String(url).startsWith('/powercontext/boundaries?')) return json({ source })
    return json({ deliveryId: 'd1', state: 'awaiting', readState: 'not_found', observedAt: '2026-11-13T00:00:00.000Z' })
  })
  const api = new HandoffHttp(fetcher as typeof fetch)
  expect(await api.resolveBoundary('s1', 'm1')).toEqual(source)
  expect((await api.readReceipt('d1', 's1')).readState).toBe('not_found')
  expect(fetcher.mock.calls.map(call => String(call[0]))).toEqual([
    '/powercontext/boundaries?sessionId=s1&messageId=m1', '/powercontext/deliveries/d1/receipt?sessionId=s1',
  ])
  await expect(api.resolveBoundary('s1', 'other')).rejects.toThrow('binding_mismatch')
})

it('shows how to enable a disabled Claude user plugin before checking again', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    if (String(url) === '/powercontext/targets') return json({ targets: [{ targetId: 'claude-code-cli', availability: 'requires_preflight' }] })
    if (String(url) === '/powercontext/preflights') return json({ ...ready, targetId: 'claude-code-cli',
      state: 'needs_user_action', integration: 'disabled', nextAction: 'configure_target' })
    throw new Error(`unexpected request ${url}`)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await click('Claude Code CLI')
  expect(document.body.textContent).toContain('claude plugin enable powercontext@powercontext --scope user')
  expect(document.body.textContent).not.toContain('同意安装')
})

it('lists session history and requires an explicit deletion confirmation', async () => {
  const previous = { ...delivery('prepared', 'previous'), source: { ...source, messageId: 'old' },
    createdAt: '2026-11-12T00:00:00Z', pinned: false, preview: { objective: 'Previous work' } }
  let stored = previous
  const calls: Array<{ path: string; body?: any }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ path, body })
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'claude-code-cli', availability: 'requires_preflight' }] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [stored] })
    if (path === '/powercontext/deliveries/previous?sessionId=s1') return json(snapshot(previous))
    if (path === '/powercontext/deliveries/previous/pin') { stored = { ...stored, pinned: body.pinned }; return json(stored) }
    if (path === '/powercontext/deliveries/previous/delete') return json({ deleted: true })
    if (path === '/powercontext/preflights') return json({ ...ready, targetId: 'claude-code-cli', preflightId: 'after-delete', state: 'needs_user_action' })
    throw new Error(`unexpected request ${path}`)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unavailable') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await openHistory()
  await flush()
  expect(document.body.textContent).toContain('Previous work')
  await click('固定')
  expect(calls.find(call => call.path.endsWith('/pin'))?.body).toEqual({ sessionId: 's1', pinned: true })
  await click('取消固定')
  expect(calls.filter(call => call.path.endsWith('/pin')).at(-1)?.body).toEqual({ sessionId: 's1', pinned: false })
  await click('查看交付')
  expect(document.body.textContent).toContain('previous')
  await openHistory()
  await click('删除')
  expect(calls.some(call => call.path.endsWith('/delete'))).toBe(false)
  await click('确认删除')
  expect(calls.find(call => call.path.endsWith('/delete'))?.body).toEqual({ sessionId: 's1' })
  await click('返回'); await click('Claude Code CLI')
  expect(calls.find(call => call.path.endsWith('/preflights'))?.body).toMatchObject({ source, targetId: 'claude-code-cli' })
})

it('pauses receipt polling while hidden and after five minutes, but permits manual refresh', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-13T00:00:00Z'))
  let visible = true
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visible ? 'visible' : 'hidden')
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => !visible)
  const saved = { ...delivery('prepared', 'd1'), createdAt: new Date().toISOString(), pinned: false }
  const attempt = { launchAttemptId: 'l1', state: 'opened', createdAt: new Date().toISOString() }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/d1?sessionId=s1') return json(snapshot(saved, [attempt]))
    throw new Error(path)
  }))
  const reader = vi.fn(async () => ({ deliveryId: 'd1', state: 'awaiting' as const, readState: 'not_found' as const, observedAt: new Date().toISOString() }))
  const ports = { resolveBoundary: async () => source, readReceipt: reader }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await openHistory()
  await flush(); await click('查看交付')
  expect(reader).toHaveBeenCalledTimes(1)
  await act(async () => { visible = false; document.dispatchEvent(new Event('visibilitychange')); await vi.advanceTimersByTimeAsync(60_000) })
  expect(reader).toHaveBeenCalledTimes(1)
  await act(async () => { visible = true; document.dispatchEvent(new Event('visibilitychange')); await Promise.resolve() })
  expect(reader).toHaveBeenCalledTimes(2)
  await act(async () => { await vi.advanceTimersByTimeAsync(240_000) })
  expect(document.body.textContent).toContain('五分钟内尚未确认')
  const count = reader.mock.calls.length
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
  expect(reader).toHaveBeenCalledTimes(count)
  const refresh = [...document.body.querySelectorAll('button')].filter(b => b.textContent === '刷新状态').at(-1)!
  await act(async () => { refresh.click(); await Promise.resolve() })
  expect(reader).toHaveBeenCalledTimes(count + 1)
})

it('can stop a busy request without claiming cancellation, and explicitly retries the same preflight ID', async () => {
  const requests: Array<{ body: any; signal: AbortSignal }> = []
  const fetcher = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (String(url) === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (String(url) === '/powercontext/preflights') {
      const signal = init!.signal as AbortSignal
      requests.push({ body: JSON.parse(String(init!.body)), signal })
      if (requests.length === 1) return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      return json(ready)
    }
    throw new Error(String(url))
  })
  vi.stubGlobal('fetch', fetcher)
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(button('取消交接').disabled).toBe(false)
  await click('取消交接')
  expect(requests[0].signal.aborted).toBe(true)
  expect(requests).toHaveLength(1)
  expect(document.body.textContent).toContain('结果还未确认')
  await closeMenu(); await click('交接给其他 Agent')
  expect(requests).toHaveLength(1)
  expect(document.body.textContent).toContain('结果还未确认')
  await click('重新检查目标')
  expect(requests).toHaveLength(2)
  expect(requests[1].body.requestId).toBe(requests[0].body.requestId)
})

it('declines installation without sending installation consent', async () => {
  const calls: Array<{ path: string; body: any }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    const body = JSON.parse(String(init?.body ?? '{}')); calls.push({ path, body })
    if (path === '/powercontext/preflights') return json({ ...ready, state: 'needs_install_consent' })
    if (path === '/powercontext/preflights/p1/install') return json({ ...ready, revision: 3, state: 'cancelled' })
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('不安装并取消')
  expect(calls.find(call => call.path.endsWith('/install'))?.body).toEqual({ sessionId: 's1', expectedRevision: 2, consent: false })
  expect(document.body.textContent).toContain('已取消')
})

it('closing the panel does not abort an in-flight check and reopening retains its result', async () => {
  let finish!: (value: Response) => void
  let requestSignal!: AbortSignal
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (String(url) === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (String(url) === '/powercontext/preflights') {
      requestSignal = init!.signal as AbortSignal
      return await new Promise<Response>(resolve => { finish = resolve })
    }
    throw new Error(String(url))
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  await closeMenu()
  expect(requestSignal.aborted).toBe(false)
  await act(async () => { finish(json(ready)); await Promise.resolve() }); await flush()
  await click('交接给其他 Agent')
  expect(document.body.textContent).toContain('已就绪')
})

it('shows the authenticated principal from a validated receipt', async () => {
  const saved = { ...delivery('prepared', 'd1'), createdAt: new Date().toISOString(), pinned: false }
  const attempt = { launchAttemptId: 'l1', state: 'opened', createdAt: new Date().toISOString() }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/d1?sessionId=s1') return json(snapshot(saved, [attempt]))
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => ({
    deliveryId: 'd1', state: 'accepted', readState: 'stale', observedAt: new Date().toISOString(),
    attribution: { kind: 'authenticated', receiver: 'receiver-a', principal: { type: 'user', id: 'receiver-a' } },
  }) }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await openHistory()
  await flush(); await click('查看交付'); await flush()
  expect(document.body.textContent).toContain('历史确认，未重新查询')
  expect(document.body.textContent).toContain('接收方已确认')
  expect(document.body.textContent).toContain('已认证的接收方')
  expect(document.body.textContent).toContain('user · receiver-a')
})

it.each(['before', 'during'])('keeps original-reply confirmation separate when the source advances %s consent', async timing => {
  const original = { ...ready, preflightId: `original-install-${timing}` }
  const decisions: unknown[] = []
  const preparations: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', availability: 'requires_preflight' }] })
    const body = JSON.parse(String(init?.body ?? '{}'))
    if (path === '/powercontext/preflights') return json({ ...original, revision: timing === 'before' ? 3 : 2, state: 'needs_install_consent' })
    if (path === `/powercontext/preflights/${original.preflightId}/install`) {
      decisions.push(body)
      if (body.expectedRevision === 2) return json({ ...original, revision: 3, state: 'needs_user_action', nextAction: 'reselect_source' })
      if (body.expectedRevision === 3) return json({ ...original, revision: 4, state: 'needs_install_consent' })
      return json({ ...original, revision: 5 })
    }
    if (path === '/powercontext/deliveries') {
      preparations.push(body)
      const item = delivery('needs_input')
      return json({ ...snapshot({ ...item, binding: { ...item.binding, preflightId: original.preflightId } }), preflight: { ...original, revision: 5 } })
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  if (timing === 'during') await click('同意安装')
  await act(async () => root.render(React.createElement(HandoffAction, props(ports, 'm1', 'm2'))))
  if (timing === 'before') expect(button('同意安装').disabled).toBe(true)
  await click('继续使用原来的回复')
  expect(decisions).toEqual([
    ...(timing === 'during' ? [{ sessionId: 's1', expectedRevision: 2, consent: true }] : []),
    { sessionId: 's1', expectedRevision: 3, verify: true, confirmOriginal: true },
  ])
  expect(preparations).toEqual([])
  expect(button('同意安装').disabled).toBe(false)
  await click('同意安装')
  expect(decisions.at(-1)).toEqual({ sessionId: 's1', expectedRevision: 4, consent: true })
  expect(preparations).toEqual([expect.objectContaining({ preflightId: original.preflightId, expectedRevision: 5, source })])
})

it('only starts installation after an explicit affirmative decision', async () => {
  const calls: Array<{ path: string; body: any }> = []
  const installing = { ...ready, preflightId: 'install-preflight' }
  const installed = { ...installing, revision: 3 }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    const body = JSON.parse(String(init?.body ?? '{}')); calls.push({ path, body })
    if (path === '/powercontext/preflights') return json({ ...installing, state: 'needs_install_consent' })
    if (path === '/powercontext/preflights/install-preflight/install') return json(installed)
    if (path === '/powercontext/deliveries') {
      const item = delivery('prepared', 'after-install')
      return json({ ...snapshot({ ...item, binding: { ...item.binding, preflightId: installed.preflightId } }), preflight: installed })
    }
    if (path === '/powercontext/deliveries/after-install/launch') return json({ launchAttemptId: 'l1', state: 'opened', createdAt: new Date().toISOString() })
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(calls.map(call => call.path)).toEqual(['/powercontext/preflights'])
  await click('同意安装')
  expect(calls.find(call => call.path.endsWith('/install'))?.body).toEqual({ sessionId: 's1', expectedRevision: 2, consent: true })
  expect(calls.map(call => call.path)).toEqual(['/powercontext/preflights', '/powercontext/preflights/install-preflight/install', '/powercontext/deliveries', '/powercontext/deliveries/after-install/launch'])
  expect(calls[2].body.expectedRevision).toBe(3)
  expect(document.body.textContent).toContain('发送预填草稿')
})

it('supports English labels, keyboard dismissal, and does not expose the action on an older reply', async () => {
  localStorage.setItem('powercontext.dsh.locale', 'en')
  vi.stubGlobal('fetch', vi.fn(async () => json({ targets: [] })))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports, 'old'))))
  expect(document.body.querySelector('button')).toBeNull()
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  const trigger = button('Hand off to another agent'); trigger.focus()
  await click('Hand off to another agent')
  expect(document.activeElement?.textContent).toBe('Codex Desktop')
  await act(async () => { document.body.querySelector('[role="menu"]')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })) })
  expect(document.body.querySelector('[role="menu"]')).toBeNull()
  expect(document.activeElement).toBe(trigger)
})

it('isolates the panel when a mounted slot is rebound to a different session and message', async () => {
  let resolveOld!: (value: typeof source) => void
  const second = { ...source, sessionId: 's2', messageId: 'm2', cwd: '/other', throughSeq: 9 }
  const sent: any[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') { const body = JSON.parse(String(init!.body)); sent.push(body); return json({ ...ready, source: second }) }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async session => session === 's1'
    ? await new Promise<typeof source>(resolve => { resolveOld = resolve }) : second,
  readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  const secondProps = { ...props(ports, 'm2'), sessionId: 's2',
    useChat: <T,>(selector: (value: any) => T) => selector({ timeline: { turnOrder: [1] }, locations: { getTurn: () => ['last'] },
      nodes: { get: () => ({ kind: 'turn-tail', data: { closing: { finalNode: { messageId: 'm2' } } } }) } }) }
  await act(async () => root.render(React.createElement(HandoffAction, secondProps)))
  expect(document.body.querySelector('[role="menu"]')).toBeNull()
  await click('交接给其他 Agent')
  await act(async () => { resolveOld(source); await Promise.resolve() }); await flush()
  await click('Codex Desktop')
  expect(sent).toHaveLength(1)
  expect(sent[0].source).toEqual(second)
})

it('retries an interrupted preparation with the same identity and no automatic resend', async () => {
  const calls: Array<{ body: any; signal: AbortSignal }> = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries') {
      const signal = init!.signal as AbortSignal
      calls.push({ body: JSON.parse(String(init!.body)), signal })
      if (calls.length === 1) return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      return json(snapshot(delivery('needs_input')))
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  await click('取消交接')
  expect(calls).toHaveLength(1)
  expect(calls[0].signal.aborted).toBe(true)
  await click('整理交接')
  expect(calls).toHaveLength(2)
  expect(calls[1].body).toEqual(calls[0].body)
})

it('uses a fresh request ID only after recovering the exact unknown launch attempt', async () => {
  const launches: Array<{ body: any; signal: AbortSignal }> = []
  const saved = { ...delivery('prepared'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const unknown = { launchAttemptId: 'l1', state: 'unknown', createdAt: new Date().toISOString() }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries') return json(snapshot(saved))
    if (path === '/powercontext/deliveries/d1?sessionId=s1') return json(snapshot(saved, [unknown]))
    if (path === '/powercontext/deliveries/d1/launch') {
      const signal = init!.signal as AbortSignal
      launches.push({ body: JSON.parse(String(init!.body)), signal })
      if (launches.length === 1) return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      return json({ launchAttemptId: 'l2', state: 'opened', createdAt: new Date().toISOString() })
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('取消交接')
  expect(launches).toHaveLength(1)
  const deliveryRefresh = button('刷新交付状态')
  await act(async () => { deliveryRefresh.click(); await Promise.resolve() }); await flush()
  expect(launches).toHaveLength(1)
  await click('明确重试打开')
  expect(launches).toHaveLength(2)
  expect(launches[1].body.retryOf).toBe('l1')
  expect(launches[1].body.requestId).not.toBe(launches[0].body.requestId)
})

it('recovers an exact delivery from history after the slot unmounts and remounts', async () => {
  const saved = { ...delivery('prepared', 'saved'), createdAt: '2026-11-13T00:00:00Z', pinned: true, preview: { objective: 'Saved work' } }
  let historyReads = 0
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [] })
    if (path === '/powercontext/deliveries?sessionId=s1') { historyReads++; return json({ deliveries: [saved] }) }
    if (path === '/powercontext/deliveries/saved?sessionId=s1') return json(snapshot(saved))
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  const showHistory = async () => {
    await click('交接给其他 Agent')
    await openHistory()
    await flush(); await click('查看交付')
    expect(document.body.textContent).toContain('saved')
  }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await showHistory()
  await act(async () => root.render(null))
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await showHistory()
  expect(historyReads).toBeGreaterThanOrEqual(2)
})

it('keeps the retry request ID if recovery still shows only the prior launch attempt', async () => {
  const launches: any[] = []
  const saved = { ...delivery('prepared'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const previous = { launchAttemptId: 'l1', state: 'unknown', createdAt: new Date().toISOString() }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/d1?sessionId=s1') return json(snapshot(saved, [previous]))
    if (path === '/powercontext/deliveries/d1/launch') {
      const signal = init!.signal as AbortSignal
      launches.push(JSON.parse(String(init!.body)))
      if (launches.length === 1) return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      return json({ launchAttemptId: 'l2', state: 'opened', createdAt: new Date().toISOString() })
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent')
  await openHistory()
  await flush(); await click('查看交付'); await click('明确重试打开'); await click('取消交接')
  const deliveryRefresh = button('刷新交付状态')
  await act(async () => { deliveryRefresh.click(); await Promise.resolve() }); await flush()
  expect(launches).toHaveLength(1)
  await click('明确重试打开')
  expect(launches).toHaveLength(2)
  expect(launches[1]).toEqual(launches[0])
})

it('explicitly retries an opened history delivery with no receipt and reuses the ID after a lost response', async () => {
  const saved = { ...delivery('prepared', 'opened-delivery'), createdAt: new Date(Date.now() - 600_000).toISOString(), pinned: false }
  const previous = { launchAttemptId: 'opened-first', state: 'opened', createdAt: saved.createdAt }
  const attempts = [previous]
  const launches: Array<{ requestId: string; retryOf: string }> = []
  const fetcher = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', availability: 'requires_preflight' }] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/opened-delivery?sessionId=s1') return json(snapshot(saved, attempts))
    if (path === '/powercontext/deliveries/opened-delivery/launch') {
      launches.push(JSON.parse(String(init?.body)))
      if (launches.length === 1) throw new TypeError('Lost launch response')
      const opened = { launchAttemptId: `opened-${launches.length}`, state: 'opened', createdAt: new Date().toISOString() }
      attempts.push(opened)
      return json(opened)
    }
    throw new Error(path)
  })
  vi.stubGlobal('fetch', fetcher)
  const readReceipt = vi.fn(async () => ({ deliveryId: saved.deliveryId, state: 'awaiting' as const,
    readState: 'not_found' as const, observedAt: new Date().toISOString() }))
  const ports = { resolveBoundary: async () => source, readReceipt }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await openHistory(); await click('查看交付')
  expect(launches).toHaveLength(0)
  expect(document.body.textContent).toContain('未找到回执')
  await click('明确重试打开')
  expect(launches).toEqual([expect.objectContaining({ requestId: expect.any(String), retryOf: previous.launchAttemptId })])

  await click('刷新交付状态')
  expect(launches).toHaveLength(1)
  await click('明确重试打开')
  expect(launches[1]).toEqual(launches[0])
  await click('明确重试打开')
  expect(launches[2].retryOf).toBe(attempts[1].launchAttemptId)
  expect(launches[2].requestId).not.toBe(launches[1].requestId)
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST').map(([path]) => path))
    .toEqual(Array(3).fill('/powercontext/deliveries/opened-delivery/launch'))
})

it('waits for the receipt on an opened history delivery and does not retry after acknowledgement', async () => {
  const saved = { ...delivery('prepared', 'acknowledged'), createdAt: new Date(Date.now() - 600_000).toISOString(), pinned: false }
  const previous = { launchAttemptId: 'opened-first', state: 'opened', createdAt: saved.createdAt }
  const fetcher = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') throw new Error('Unexpected mutation')
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', availability: 'requires_preflight' }] })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/acknowledged?sessionId=s1') return json(snapshot(saved, [previous]))
    throw new Error(path)
  })
  vi.stubGlobal('fetch', fetcher)
  const observed = { deliveryId: saved.deliveryId, observedAt: new Date().toISOString() }
  let confirm!: (value: Awaited<ReturnType<HandoffPorts['readReceipt']>>) => void
  const readReceipt = vi.fn<HandoffPorts['readReceipt']>()
    .mockImplementationOnce(() => new Promise(resolve => { confirm = resolve }))
    .mockResolvedValue({ ...observed, state: 'awaiting', readState: 'invalid' })
  const ports = { resolveBoundary: async () => source, readReceipt }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await openHistory(); await click('查看交付')
  expect(document.body.textContent).not.toContain('明确重试打开')
  expect(readReceipt).toHaveBeenCalledWith(saved.deliveryId, source.sessionId)
  await act(async () => confirm({ ...observed, state: 'accepted', readState: 'verified' }))
  expect(document.body.textContent).toContain('接收方已确认')
  expect(document.body.textContent).not.toContain('明确重试打开')
  await click('刷新接收确认')
  expect(document.body.textContent).toContain('接收方已确认')
  expect(document.body.textContent).not.toContain('明确重试打开')
  expect(fetcher.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false)
})

it('recovers a delivery from history after aborting preparation before its ID was returned', async () => {
  const saved = { ...delivery('prepared', 'saved-after-abort'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  let prepares = 0
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries') {
      prepares++
      const signal = init!.signal as AbortSignal
      return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
    }
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/saved-after-abort?sessionId=s1') return json(snapshot(saved))
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('取消交接')
  await openHistory()
  await flush(); await click('查看交付')
  expect(document.body.textContent).toContain('saved-after-abort')
  expect(prepares).toBe(1)
})

it('allows a manual successor after recovering a needs-input delivery created before an interrupted response', async () => {
  const saved = { ...delivery('needs_input', 'saved-needs-input'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const requests: any[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/saved-needs-input?sessionId=s1') return json(snapshot(saved))
    if (path === '/powercontext/deliveries') {
      requests.push(JSON.parse(String(init!.body)))
      if (requests.length === 1) {
        const signal = init!.signal as AbortSignal
        return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      }
      return json(snapshot(delivery('prepared', 'successor')))
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('取消交接')
  await openHistory()
  await flush(); await click('查看交付'); await click('手动填写')
  expect(document.body.querySelector('textarea')?.disabled).toBe(false)
  await select(0, 'blocked'); await input(0, 'Original goal'); await input(1, 'Known issue'); await click('使用填写内容准备')
  expect(requests).toHaveLength(2)
  expect(requests[1].supersedesDeliveryId).toBe('saved-needs-input')
  expect(requests[1].requestId).not.toBe(requests[0].requestId)
})

it('isolates an uncertain launch request from another delivery in the same session', async () => {
  const localReady = { ...ready, preflightId: 'p-isolated-launch' }
  const launches: Array<{ path: string; body: any }> = []
  const d1 = { ...delivery('prepared', 'isol-d1'), binding: { targetId: 'codex-desktop', preflightId: localReady.preflightId }, createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const d2 = { ...delivery('prepared', 'isol-d2'), binding: { targetId: 'codex-desktop', preflightId: localReady.preflightId }, createdAt: '2026-11-13T00:00:00Z', pinned: false }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(localReady)
    if (path === '/powercontext/deliveries') return json({ ...snapshot(d1), preflight: localReady })
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [d2, d1] })
    if (path === '/powercontext/deliveries/isol-d1?sessionId=s1') return json({ ...snapshot(d1), preflight: localReady })
    if (path === '/powercontext/deliveries/isol-d2?sessionId=s1') return json({ ...snapshot(d2), preflight: localReady })
    if (path.endsWith('/launch')) {
      const signal = init!.signal as AbortSignal
      launches.push({ path, body: JSON.parse(String(init!.body)) })
      if (launches.length === 1) return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      return json({ launchAttemptId: `attempt-${launches.length}`, state: 'opened', createdAt: new Date().toISOString() })
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop')
  expect(launches.map(item => item.path)).toEqual(['/powercontext/deliveries/isol-d1/launch'])
  await click('取消交接')
  await openHistory(); await flush()
  const selectHistory = async (id: string) => {
    if (!document.body.querySelector('.pc-handoff-history-item')) await openHistory()
    const card = [...document.body.querySelectorAll('.pc-handoff-history-item')].find(item => item.querySelector('code')?.textContent === id)!
    await act(async () => { [...card.querySelectorAll('button')].find(item => item.textContent === '查看交付')!.click(); await Promise.resolve() }); await flush()
  }
  await selectHistory('isol-d2'); await click('打开目标')
  await selectHistory('isol-d1'); await click('打开目标')
  expect(launches.map(item => item.path)).toEqual(['/powercontext/deliveries/isol-d1/launch', '/powercontext/deliveries/isol-d2/launch', '/powercontext/deliveries/isol-d1/launch'])
  expect(launches[1].body.requestId).not.toBe(launches[0].body.requestId)
  expect(launches[2].body).toEqual(launches[0].body)
})

it('keeps an interrupted manual payload and request ID bound to its original delivery after switching history', async () => {
  const submissions: any[] = []
  const d1 = { ...delivery('needs_input', 'd1'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const d2 = { ...delivery('needs_input', 'd2'), createdAt: '2026-11-13T00:00:00Z', pinned: false }
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(ready)
    if (path === '/powercontext/deliveries?sessionId=s1') return json({ deliveries: [d2, d1] })
    if (path === '/powercontext/deliveries/d1?sessionId=s1') return json(snapshot(d1))
    if (path === '/powercontext/deliveries/d2?sessionId=s1') return json(snapshot(d2))
    if (path === '/powercontext/deliveries') {
      const body = JSON.parse(String(init!.body))
      if (!body.workInput) return json(snapshot(d1))
      submissions.push(body)
      if (submissions.length === 1) {
        const signal = init!.signal as AbortSignal
        return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      }
      return json(snapshot(delivery('prepared', 'successor')))
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => source, readReceipt: async () => { throw new Error('unused') } }
  await act(async () => root.render(React.createElement(HandoffAction, props(ports))))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('手动填写')
  await select(0, 'blocked'); await input(0, 'First objective'); await input(1, 'First status'); await click('使用填写内容准备'); await click('取消交接')
  await openHistory(); await flush()
  const selectHistory = async (id: string) => {
    if (!document.body.querySelector('.pc-handoff-history-item')) await openHistory()
    const card = [...document.body.querySelectorAll('.pc-handoff-history-item')].find(item => item.textContent?.includes(id))!
    await act(async () => { [...card.querySelectorAll('button')].find(item => item.textContent === '查看交付')!.click(); await Promise.resolve() }); await flush()
  }
  await selectHistory('d2'); await click('手动填写'); await input(0, 'Different objective'); await input(1, 'Different status')
  await selectHistory('d1')
  expect(document.body.querySelectorAll('textarea')[0].value).toBe('First objective')
  expect(document.body.querySelectorAll('textarea')[0].disabled).toBe(true)
  await click('使用填写内容准备')
  expect(submissions).toHaveLength(2)
  expect(submissions[1]).toEqual(submissions[0])
})

it('retains an interrupted preflight request ID across component remounts', async () => {
  const boundary = { ...source, sessionId: 'remount-session', messageId: 'remount-message' }
  const calls: any[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') {
      calls.push(JSON.parse(String(init!.body)))
      if (calls.length === 1) {
        const signal = init!.signal as AbortSignal
        return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      }
      return json({ ...ready, source: boundary })
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => boundary, readReceipt: async () => { throw new Error('unused') } }
  const slot = { ...props(ports, 'remount-message'), sessionId: 'remount-session',
    useChat: <T,>(selector: (value: any) => T) => selector({ timeline: { turnOrder: [1] }, locations: { getTurn: () => ['last'] },
      nodes: { get: () => ({ kind: 'turn-tail', data: { closing: { finalNode: { messageId: 'remount-message' } } } }) } }) }
  await act(async () => root.render(React.createElement(HandoffAction, slot)))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('取消交接')
  await act(async () => root.render(null))
  await act(async () => root.render(React.createElement(HandoffAction, slot)))
  await click('交接给其他 Agent')
  await click('Codex Desktop')
  expect(calls).toHaveLength(2)
  expect(calls[1]).toEqual(calls[0])
})

it('preserves an uncertain manual request across remount but unlocks it after a definite validation rejection', async () => {
  const boundary = { ...source, sessionId: 'draft-session', messageId: 'draft-message' }
  const draftReady = { ...ready, source: boundary }
  const saved = { ...delivery('needs_input', 'draft-delivery'), source: boundary, createdAt: '2026-11-13T00:00:00Z', pinned: false }
  const draftSnapshot = (item: typeof saved) => ({ delivery: item, preflight: draftReady, launchAttempts: [] })
  const writes: any[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url)
    if (path === '/powercontext/targets') return json({ targets: [{ targetId: 'codex-desktop', name: 'Codex', availability: 'requires_preflight', action: 'preflight' }] })
    if (path === '/powercontext/preflights') return json(draftReady)
    if (path === '/powercontext/deliveries?sessionId=draft-session') return json({ deliveries: [saved] })
    if (path === '/powercontext/deliveries/draft-delivery?sessionId=draft-session') return json(draftSnapshot(saved))
    if (path === '/powercontext/deliveries') {
      const body = JSON.parse(String(init!.body))
      if (!body.workInput) return json(draftSnapshot(saved))
      writes.push(body)
      if (writes.length === 1) {
        const signal = init!.signal as AbortSignal
        return await new Promise<Response>((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
      }
      if (body.workInput.objective.length > 8192) return json({ code: 'payload_invalid' }, 400)
      return json(draftSnapshot({ ...saved, preparationState: 'prepared', deliveryId: 'draft-successor' }))
    }
    throw new Error(path)
  }))
  const ports: HandoffPorts = { resolveBoundary: async () => boundary, readReceipt: async () => { throw new Error('unused') } }
  const slot = { ...props(ports, 'draft-message'), sessionId: 'draft-session',
    useChat: <T,>(selector: (value: any) => T) => selector({ timeline: { turnOrder: [1] }, locations: { getTurn: () => ['last'] },
      nodes: { get: () => ({ kind: 'turn-tail', data: { closing: { finalNode: { messageId: 'draft-message' } } } }) } }) }
  await act(async () => root.render(React.createElement(HandoffAction, slot)))
  await click('交接给其他 Agent'); await click('Codex Desktop'); await click('手动填写')
  const longGoal = 'x'.repeat(8193)
  await select(0, 'blocked'); await input(0, longGoal); await input(1, 'Known failure'); await click('使用填写内容准备'); await click('取消交接')
  await act(async () => root.render(null)); await act(async () => root.render(React.createElement(HandoffAction, slot)))
  await click('交接给其他 Agent')
  await openHistory(); await flush()
  await click('查看交付')
  expect(document.body.querySelectorAll('textarea')[0].value).toBe(longGoal)
  expect(document.body.querySelectorAll('textarea')[0].disabled).toBe(true)
  await click('使用填写内容准备')
  expect(writes).toHaveLength(2)
  expect(writes[1]).toEqual(writes[0])
  expect(document.body.textContent).toContain('交接内容未通过校验')
  expect(document.body.querySelectorAll('textarea')[0].disabled).toBe(false)
  expect(document.body.querySelectorAll('textarea')[0].value).toBe(longGoal)
  expect(document.body.querySelectorAll('textarea')[1].value).toBe('Known failure')
  await input(0, 'Corrected goal'); await click('使用填写内容准备')
  expect(writes).toHaveLength(3)
  expect(writes[2]).toMatchObject({ supersedesDeliveryId: 'draft-delivery', workInput: { objective: 'Corrected goal' } })
  expect(writes[2].requestId).not.toBe(writes[0].requestId)
})
