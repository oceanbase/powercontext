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

import { describe, expect, it, vi } from 'vitest'
import { createBoundaryReader } from '../src/handoff/boundary-reader.ts'
import { collectMaterials, deterministicWork, unsafeCommandEvidence } from '../src/handoff/materials.ts'

const source = { sessionId: 'session', messageId: 'answer', throughSeq: 5, cwd: '/work',
  workspaceObservedAt: new Date(6).toISOString() }
const rows = [
  { seq: 0, time: 1, type: 'turn/start', data: { turn: 1 } },
  { seq: 1, time: 2, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Fix the defect' }] } },
  { seq: 2, time: 3, type: 'step/start', data: { turn: 1 } },
  { seq: 3, time: 4, type: 'assistant/message', data: { turn: 1, message: { id: 'answer', content: [{ type: 'text', text: 'Work in progress' }] } } },
  { seq: 4, time: 5, type: 'step/end', data: { turn: 1 } },
  { seq: 5, time: 6, type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } },
]
const context = { ownerId: 'owner', signal: new AbortController().signal }
function fixture(events: readonly { seq: number; time: number; type: string; data: unknown }[] = rows) {
  const snapshotEvents = vi.fn((from: number, to: number) => events.slice(from, to))
  const session = { header: { id: 'session' }, seq: events.length, snapshotEvents }
  const host = { get: (name: string) => name === 'sessions' ? { get: (id: string) => id === 'session' ? session : undefined }
    : name === 'workingDirectory' ? { get: () => '/work' } : undefined }
  return { read: createBoundaryReader(host as never), snapshotEvents }
}

describe('DSH boundary reader', () => {
  it('requires manual input when the original request is too large even if a later request fits', async () => {
    const events = rows.map(row => row.seq === 1 ? { ...row,
      data: { source: { kind: 'user' }, content: [{ type: 'text', text: '长'.repeat(2700) }] } } : row.seq === 2
      ? { ...row, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Continue' }] } } : row)
    const { read } = fixture(events)
    const evidence = await read(context, source, { maxEvents: 511, maxBytes: 32768, maxWorkspaceBytes: 8192 })
    expect(evidence.objective).toBeNull()
    expect(evidence.events).toContainEqual(expect.objectContaining({ seq: 2, text: expect.stringContaining('Continue') }))
    expect(await collectMaterials(context, source, read, 32768)).toBeUndefined()
  })

  it('reads only the fixed session and boundary, retaining honest omissions', async () => {
    const { read, snapshotEvents } = fixture([...rows, { seq: 6, time: 7, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'later task' }] } }])
    const materials = await collectMaterials(context, source, read, 32768)
    expect(materials?.objective).toBe('Fix the defect')
    const content = JSON.parse(materials!.serialized)
    expect(content.selectedReply).toMatchObject({ messageId: 'answer', seq: 3, text: 'Work in progress' })
    expect(content.workspace).toBeNull()
    expect(content.omissions.join(' ')).toContain('workspace')
    expect(content.omissions.join(' ')).toContain('check')
    expect(snapshotEvents.mock.calls.every(([from, to]) => to === from + 1 && to <= 6)).toBe(true)
  })

  it('rejects a missing, unfinished or mismatched reply and incorrect cutoff', async () => {
    const { read } = fixture()
    const limits = { maxEvents: 511, maxBytes: 32768, maxWorkspaceBytes: 8192 }
    await expect(read(context, { ...source, messageId: 'other' }, limits)).rejects.toMatchObject({ code: 'binding_mismatch' })
    await expect(read(context, { ...source, workspaceObservedAt: new Date(7).toISOString() }, limits)).rejects.toMatchObject({ code: 'binding_mismatch' })
    const unfinished = fixture(rows.map(row => row.seq === 5 ? { ...row, data: { turn: 1, reason: { kind: 'cancelled' } } } : row))
    await expect(unfinished.read(context, source, limits)).rejects.toMatchObject({ code: 'binding_mismatch' })
  })

  it('does not turn plugin-injected text into a human objective', async () => {
    const plugin = fixture(rows.map(row => row.seq === 1 ? { ...row, data: { source: { kind: 'plugin' }, content: [{ type: 'text', text: 'injected' }] } } : row))
    const value = await plugin.read(context, source, { maxEvents: 511, maxBytes: 32768, maxWorkspaceBytes: 8192 })
    expect(value.objective).toBeNull()
    expect(await collectMaterials(context, source, plugin.read, 32768)).toBeUndefined()
  })
})

it('keeps original human request, later instructions, assistant reports, and bounded check output without inventing a pass', async () => {
  const rows: any[] = [
    { seq: 0, time: 1, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Fix the original regression' }] } },
    { seq: 1, time: 2, type: 'assistant/message', data: { turn: 1, message: { id: 'earlier', content: [{ type: 'text', text: 'The first change is in place.' }] } } },
    { seq: 2, time: 3, type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } },
    { seq: 3, time: 4, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Continue, but do not change the profile.' }] } },
    { seq: 4, time: 5, type: 'tool/call', data: { turn: 2, step: 1, callId: 'check', name: 'bash', arguments: JSON.stringify({ command: 'pnpm test "ordinary case"' }) } },
    { seq: 5, time: 6, type: 'tool/result', data: { turn: 2, step: 1, message: { toolCallId: 'check', content: [{ type: 'text', text: '2 tests failed\n[exit code: 1]' }] } } },
    { seq: 6, time: 7, type: 'assistant/message', data: { turn: 2, message: { id: 'answer', content: [{ type: 'text', text: 'The failure remains.' }] } } },
    { seq: 7, time: 8, type: 'turn/end', data: { turn: 2, reason: { kind: 'completed' } } },
    { seq: 8, time: 9, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'A different later task' }] } },
  ]
  const session = { header: { id: 'session' }, seq: rows.length, snapshotEvents: (from: number, to: number) => rows.slice(from, to) }
  const read = createBoundaryReader({ get: (name: string) => name === 'sessions' ? { get: () => session } : { get: () => '/work' } } as never)
  const boundary = { ...source, throughSeq: 7, workspaceObservedAt: new Date(8).toISOString() }
  const result = await collectMaterials(context, boundary, read, 32768)
  expect(result?.objective).toBe('Fix the original regression')
  const material = JSON.parse(result!.serialized)
  expect(material.selectedReply.text).toBe('The failure remains.')
  expect(material.events).toEqual(expect.arrayContaining([
    expect.objectContaining({ kind: 'observation', text: expect.stringContaining('do not change the profile') }),
    expect.objectContaining({ kind: 'observation', text: expect.stringContaining('The first change is in place') }),
    expect.objectContaining({ kind: 'check', command: 'pnpm test "ordinary case"', status: 'unknown', details: expect.stringContaining('2 tests failed') }),
  ]))
  expect(JSON.stringify(material)).not.toContain('A different later task')
  expect(material.omissions.join(' ')).toContain('exit status')
})

it.each([
  'Task A is complete. Switch to task B: fix the login timeout.',
  '任务 A 已完成。接下来修复登录超时。',
  'Continue, but do not change the profile. Switch to fixing the login timeout.',
])('requires an explicit objective when later instructions may change the task (%s)', async nextRequest => {
  const firstRequest = rows[1]
  const events = rows.map(row => row.seq === 2 ? { ...firstRequest, seq: row.seq, time: row.time,
    data: { ...firstRequest.data, content: [{ type: 'text', text: nextRequest }] } } : row)
  const { read } = fixture(events)
  const evidence = await read(context, source, { maxEvents: 511, maxBytes: 32768, maxWorkspaceBytes: 8192 })
  expect(evidence.selectedReply.messageId).toBe('answer')
  expect(evidence.events).toContainEqual(expect.objectContaining({ kind: 'observation', text: expect.stringContaining(nextRequest) }))
  expect(evidence.objective).toBeNull()
  expect(await collectMaterials(context, source, read, 32768)).toBeUndefined()
})

function shellMaterials(command: string, output: string) {
  const events = [
    ...rows.slice(0, 3),
    { seq: 3, time: 4, type: 'tool/call', data: { turn: 1, step: 1, name: 'bash', callId: 'shell',
      arguments: JSON.stringify({ command }) } },
    { seq: 4, time: 5, type: 'tool/result', data: { turn: 1, step: 1,
      message: { toolCallId: 'shell', content: [{ type: 'text', text: output }] } } },
    ...rows.slice(3).map(row => ({ ...row, seq: row.seq + 2, time: row.time + 2 })),
  ]
  const boundary = { ...source, throughSeq: 7, workspaceObservedAt: new Date(8).toISOString() }
  return collectMaterials(context, boundary, fixture(events).read, 32768)
}

it.each([
  ["curl --user 'alice:fixture-basic' https://example.invalid/status", 'observation'],
  ['curl "--us"er=alice:fixture-basic', 'observation'],
  ['curl -u alice:fixture-basic', 'observation'],
  ['curl -ualice:fixture-basic', 'observation'],
  ['curl -fsSu alice:fixture-basic', 'observation'],
  ['curl --proxy-user=alice:fixture-basic', 'observation'],
  ['curl -Ualice:fixture-basic', 'observation'],
  ['curl https://alice:fixture-basic@example.invalid/status', 'observation'],
  ['curl -\\u alice:fixture-basic && pnpm test', 'check'],
  ['pytest --user=alice:fixture-basic', 'check'],
  ['python3 publish.py --api_key', 'observation'],
  ["python3 publish.py '--api_key'", 'observation'],
  ['python3 publish.py --api\\_key', 'observation'],
  ['python3 publish.py \\-\\-api_key', 'observation'],
  ['python3 publish.py --{api,other}_key', 'observation'],
  ['python3 publish.py --api?key', 'observation'],
  ['python3 publish.py $OPT', 'observation'],
  ['python3 publish.py "$(echo --api_key)"', 'observation'],
  ['python3 publish.py `--api_key`', 'observation'],
  ["python3 publish.py $'\\x2d\\x2dapi_key'", 'observation'],
  ['pytest --api_key', 'check'],
  ['pytest "--api_key"', 'check'],
  ["pytest --'api_key'=", 'check'],
])('omits sensitive shell evidence from %s', async (prefix, kind) => {
  const value = 'fixture-option-value'
  const command = prefix.includes('alice:') ? prefix : prefix + (prefix.endsWith('=') ? '' : ' ') + value
  const omission = kind === 'check' ? 'A check was observed but its command could not be included.'
    : 'A shell observation was omitted because the command could not be included safely.'
  const materials = await shellMaterials(command, 'fixture-sensitive-output')
  expect(materials?.content.objective).toBe('Fix the defect')
  expect(materials?.serialized).not.toContain(value)
  expect(materials?.serialized).not.toContain('fixture-basic')
  expect(materials?.serialized).not.toContain('fixture-sensitive-output')
  expect(materials?.content.omissions).toContain(omission)
  const work = materials && deterministicWork(materials)
  expect(work?.objective).toBe('Fix the defect')
  expect(JSON.stringify(work)).not.toContain(value)
})

it.each([
  'redis-cli -a demo-pass PING',
  'redis-cli 2>&1 -a demo-pass PING',
  'redis-cli -ademo-pass PING',
  'env LANG=C /usr/bin/redis-cli -h localhost "-a" demo-pass PING',
  "sh -c 'redis-cli -\\a demo-pass PING'",
  "printf ready && sudo redis-'cli' -\\\na demo-pass PING | cat",
  'redis-cli -a demo-pass PING && pnpm test',
  'valkey-cli -a demo-pass PING',
  'REDISCLI_AUTH=demo-pass redis-cli PING',
  'redis-cli AUTH demo-pass',
  'http -a alice:demo-pass https://example.invalid',
  'sshpass -pdemo-pass ssh host',
  'mysql -pdemo-pass database',
  'docker login -p demo-pass registry.example',
  'curl -b session=demo-pass https://example.invalid',
])('omits both the credential-bearing command and its result (%#)', async command => {
  const materials = await shellMaterials(command, 'private-result')
  expect(materials?.content.objective).toBe('Fix the defect')
  expect(materials?.serialized).not.toMatch(/demo-pass|private-result/)
  expect(materials?.content.events).not.toContainEqual(expect.objectContaining({ seq: 4 }))
  expect(JSON.stringify(deterministicWork(materials!))).not.toMatch(/demo-pass|private-result/)
})

it.each([
  'ls -a',
  'git commit -am "update"',
  'redis-cli -p 6379 PING',
  'redis-cli PING && ls -a',
  'redis-cli PING | grep -a PONG',
  'docker run -p 8080:80 example',
  'cargo test -p example',
])('keeps unrelated short flags and their output (%s)', async command => {
  const materials = await shellMaterials(command, 'public-result')
  expect(materials?.serialized).toContain('public-result')
})

it.each([
  ['pnpm test', '+ curl --user alice:fixture-echo'],
  ['sh run.sh', '+ curl --user alice:fixture-echo'],
  ['pnpm test', '+ redis-cli -a fixture-echo PING'],
  ['sh run.sh', "+ /bin/redis-cli '-a' fixture-echo PING"],
  ['pnpm test', 'trace: `redis-cli -a fixture-echo PING`'],
])('omits credentials echoed by %s', async (command, output) => {
  const materials = await shellMaterials(command, output)
  expect(materials?.serialized).not.toContain('fixture-echo')
  expect(materials?.content.omissions).toContain('Shell output containing possible credentials was omitted.')
  if (command === 'pnpm test') expect(materials?.content.events).toContainEqual(expect.objectContaining({ kind: 'check', command }))
})

it('screens check commands and echoed details from other boundary readers', async () => {
  const materials = await collectMaterials(context, source, async () => ({
    source, objective: 'Fix the defect', selectedReply: { messageId: 'answer', seq: 3, text: 'Done' }, workspace: null,
    events: [
      { sessionId: 'session', seq: 1, kind: 'check', status: 'failed', command: 'redis-cli -a demo-pass PING', details: 'private-result' },
      { sessionId: 'session', seq: 2, kind: 'check', status: 'passed', command: 'pnpm test', details: '+ redis-cli -\\a demo-pass PING' },
    ],
  }), 32768)
  expect(materials?.content.events).toEqual([expect.objectContaining({ command: 'pnpm test' })])
  expect(materials?.serialized).not.toMatch(/demo-pass|private-result/)
  expect(materials?.content.omissions).toContain('At least one observed check failed but its command could not be included.')
})

it('requires manual input when the original objective is outside the bounded event window', async () => {
  const rows = Array.from({ length: 520 }, (_, seq) => ({ seq, time: seq + 1, type: 'other', data: {} })) as any[]
  rows[510] = { seq: 510, time: 511, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Continue' }] } }
  rows[518] = { seq: 518, time: 519, type: 'assistant/message', data: { turn: 1, message: { id: 'answer', content: [{ type: 'text', text: 'Done for now' }] } } }
  rows[519] = { seq: 519, time: 520, type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } }
  const session = { header: { id: 'session' }, seq: rows.length, snapshotEvents: (from: number, to: number) => rows.slice(from, to) }
  const read = createBoundaryReader({ get: (name: string) => name === 'sessions' ? { get: () => session } : { get: () => '/work' } } as never)
  const boundary = { ...source, throughSeq: 519, workspaceObservedAt: new Date(520).toISOString() }
  expect(await collectMaterials(context, boundary, read, 32768)).toBeUndefined()
})

it('retains a selected reply longer than 8 KiB when it fits the generation budget', async () => {
  const longReply = 'x'.repeat(9000)
  const changed = rows.map(row => row.seq === 3 ? { ...row, data: { turn: 1, message: { id: 'answer', content: [{ type: 'text', text: longReply }] } } } : row)
  const result = await collectMaterials(context, source, fixture(changed).read, 32768)
  expect(JSON.parse(result!.serialized).selectedReply.text).toBe(longReply)
})

it.each([
  'pytest C:\\repo\\tests\\test_a.py',
  '.\\scripts\\check.ps1',
  'pytest tests/test_[ab].py',
  'cargo test --features {a,b}',
  'cargo test --features {foo-a,foo-b}',
  'git commit -m "fix: done!"',
  'ls ~/src',
  'pnpm test',
  'curl --user-agent integration-test https://example.invalid',
  'pytest -k "basic validation"',
  'cargo test --locked -p pc-gateway-core',
  "awk '{print $1}' report.txt",
  'pytest --filter=test_[ab].py',
])('retains ordinary non-secret commands containing Windows paths, globs, braces, or punctuation (%s)', command => {
  expect(unsafeCommandEvidence(command)).toBe(false)
})

it.each([
  "python3 publish.py '--api_key' fixture-value",
  'python3 publish.py "--api-key=fixture-value"',
  "pytest --'api_key'=fixture-value",
  'python3 publish.py --api\\_key fixture-value',
  'python3 publish.py \\-\\-token fixture-value',
  'python3 publish.py --{api,alt}_key fixture-value',
  'python3 publish.py {--api_key,x} fixture-value',
  'python3 publish.py --api[ _-]key fixture-value',
  'python3 publish.py --api* fixture-value',
  'python3 publish.py --token $SECRET',
  'python3 publish.py --token "$SECRET"',
  'python3 publish.py $(printf -- --api_key) fixture-value',
  'python3 publish.py ${OPT} fixture-value',
  'python3 publish.py `printf -- --api_key` fixture-value',
  "python3 publish.py $'\\x2d\\x2dapi_key' fixture-value",
])('rejects credential options disguised with quotes, escapes, or shell expansions (%s)', command => {
  expect(unsafeCommandEvidence(command)).toBe(true)
})
