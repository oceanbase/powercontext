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

import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { resolveConfig } from '../src/config.ts'

describe('Pi configuration', () => {
  it('reads PowerContext Pi environment overrides', () => {
    expect(resolveConfig({
      POWERCONTEXT_PI_BASE_URL: 'https://memory.example.test/',
      POWERCONTEXT_PI_SCOPE_ID: 'project:demo',
      POWERCONTEXT_PI_AUTHORIZATION: 'Bearer token',
      POWERCONTEXT_PI_CAPTURE_PROMPTS: 'false',
      POWERCONTEXT_PI_PROMPT_RECALL: 'off',
      POWERCONTEXT_PI_GATEWAY_PROVIDER: ' powercontext-gateway ',
      POWERCONTEXT_PI_REQUEST_TIMEOUT_MS: '1200',
      POWERCONTEXT_PI_HTTP_BUDGET_MS: '5000',
      POWERCONTEXT_PI_GENERATION_TIMEOUT_MS: '20000',
      POWERCONTEXT_PI_MAX_BYTES: '12000',
      POWERCONTEXT_PI_CONFIRM_DURABLE_WRITES: 'false',
    })).toEqual({
      baseUrl: 'https://memory.example.test',
      allowInsecureHttp: false,
      scopeId: 'project:demo',
      authorization: 'Bearer token',
      capturePrompts: false,
      promptRecall: false,
      gatewayProvider: 'powercontext-gateway',
      requestTimeoutMs: 1200,
      generationTimeoutMs: 20000,
      httpBudgetMs: 5000,
      maxBytes: 12000,
      flushOnCapture: false,
      flushMaxCalls: 4,
      confirmDurableWrites: false,
      diagnostics: 'off',
    })
  })

  it('keeps durable write confirmation enabled unless explicitly disabled', () => {
    expect(resolveConfig({})).toMatchObject({ confirmDurableWrites: true })
    expect(resolveConfig({ POWERCONTEXT_PI_CONFIRM_DURABLE_WRITES: 'false' })).toMatchObject({ confirmDurableWrites: false })
    expect(() => resolveConfig({ POWERCONTEXT_PI_CONFIRM_DURABLE_WRITES: 'sometimes' })).toThrow(
      'POWERCONTEXT_PI_CONFIRM_DURABLE_WRITES must be a boolean',
    )
  })

  it('prepares context for each prompt unless prompt recall is turned off', () => {
    expect(resolveConfig({}).promptRecall).toBe(true)
    expect(resolveConfig({ POWERCONTEXT_PI_PROMPT_RECALL: 'false' }).promptRecall).toBe(false)
    expect(() => resolveConfig({ POWERCONTEXT_PI_PROMPT_RECALL: 'sometimes' })).toThrow(
      'POWERCONTEXT_PI_PROMPT_RECALL must be a boolean',
    )
  })

  it('keeps diagnostics silent unless a sink is configured', () => {
    expect(resolveConfig({}).diagnostics).toBe('off')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: 'stderr' }).diagnostics).toBe('stderr')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: '/tmp/pc.log' }).diagnostics).toBe('/tmp/pc.log')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: '~/pc.log', HOME: '/home/demo' }).diagnostics).toBe(
      join('/home/demo', 'pc.log'),
    )
  })

  it('accepts the sink keywords in any case, like the boolean flags', () => {
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: 'STDERR' }).diagnostics).toBe('stderr')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: 'Off' }).diagnostics).toBe('off')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: ' stderr ' }).diagnostics).toBe('stderr')
  })

  it('treats only absolute or ~/ paths as a file sink and stays silent for anything else', () => {
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: 'pc.log' }).diagnostics).toBe('off')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: 'STDER' }).diagnostics).toBe('off')
    expect(resolveConfig({ POWERCONTEXT_PI_DIAGNOSTICS: './logs/pc.log' }).diagnostics).toBe('off')
  })
})


it('opts into standard text only for explicit assembly configuration', () => {
  expect(resolveConfig({}).contextAssembly).toBeUndefined()
  for (const assembly of [
    {},
    { sections: [] },
    { sections: [{ family: 'experience', limit: 2 }] },
    { sections: [
      { family: 'profile', limit: 1 },
      { family: 'topic-memory', limit: 2 },
      { family: 'memory', limit: 3 },
      { family: 'experience', limit: 2 },
    ] },
  ]) {
    expect(resolveConfig({ POWERCONTEXT_PI_CONTEXT_ASSEMBLY: JSON.stringify(assembly) }).contextAssembly).toEqual(assembly)
  }
  for (const value of ['null', '[]', 'private-invalid-input']) {
    expect(() => resolveConfig({ POWERCONTEXT_PI_CONTEXT_ASSEMBLY: value })).toThrow('PowerContext context assembly must be a JSON object')
  }
})

describe('saved credential', () => {
  let root: string
  let directory: string
  let env: NodeJS.ProcessEnv

  function save(record: unknown, mode = 0o600): void {
    mkdirSync(join(directory, 'powercontext'), { recursive: true })
    const path = join(directory, 'powercontext', 'credentials.json')
    writeFileSync(path, typeof record === 'string' ? record : JSON.stringify(record), { mode })
    chmodSync(path, mode)
  }

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'powercontext-pi-credential-'))
    directory = root
    env = {
      PI_CODING_AGENT_DIR: directory,
      POWERCONTEXT_CLIENT_CONFIG_FILE: join(root, 'clients.json'),
      POWERCONTEXT_PI_BASE_URL: 'https://memory.example.test/',
    }
  })
  afterEach(() => rmSync(root, { recursive: true, force: true }))

  it('uses the credential that setup saved for the same Server', () => {
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    expect(resolveConfig(env).authorization).toBe('Bearer saved-token')
  })

  it('lets POWERCONTEXT_PI_AUTHORIZATION override the saved credential', () => {
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    expect(resolveConfig({ ...env, POWERCONTEXT_PI_AUTHORIZATION: 'Bearer explicit-token' }).authorization)
      .toBe('Bearer explicit-token')
  })

  it('uses the Server URL and credential that setup saved together', () => {
    writeFileSync(join(root, 'clients.json'), JSON.stringify({
      version: 1, hosts: { pi: { server_url: 'https://memory.example.test' } },
    }))
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    const { POWERCONTEXT_PI_BASE_URL: _, ...withoutUrl } = env
    expect(resolveConfig(withoutUrl)).toMatchObject({
      baseUrl: 'https://memory.example.test',
      authorization: 'Bearer saved-token',
    })
  })

  it('does not send a credential saved for another Server', () => {
    save({ version: 1, server_url: 'https://other.example.test', authorization: 'Bearer saved-token' })
    expect(resolveConfig(env).authorization).toBeUndefined()
  })

  it('finds the saved credential below the home directory by default', () => {
    const home = join(root, 'home')
    directory = join(home, '.pi', 'agent')
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    const { PI_CODING_AGENT_DIR: _, ...withoutDirectory } = env
    expect(resolveConfig({ ...withoutDirectory, HOME: home }).authorization).toBe('Bearer saved-token')
  })

  it('sends no credential when none is saved', () => {
    expect(resolveConfig(env).authorization).toBeUndefined()
  })

  it.each([
    ['malformed JSON', '{'],
    ['an unknown version', { version: 2, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' }],
    ['no Bearer scheme', { version: 1, server_url: 'https://memory.example.test', authorization: 'saved-token' }],
    ['a credential with spaces', { version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved token' }],
    ['an invalid Server URL', { version: 1, server_url: 'not a url', authorization: 'Bearer saved-token' }],
  ])('ignores a record with %s', (_name, record) => {
    save(record)
    expect(resolveConfig(env).authorization).toBeUndefined()
  })

  it.skipIf(process.platform === 'win32')('ignores a record that other users can read', () => {
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' }, 0o644)
    expect(resolveConfig(env).authorization).toBeUndefined()
  })

  it.skipIf(process.platform === 'win32')('ignores a symbolic link in place of the record', () => {
    const target = join(directory, 'elsewhere.json')
    writeFileSync(target, JSON.stringify({
      version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token',
    }), { mode: 0o600 })
    mkdirSync(join(directory, 'powercontext'))
    symlinkSync(target, join(directory, 'powercontext', 'credentials.json'))
    expect(resolveConfig(env).authorization).toBeUndefined()
  })
})
