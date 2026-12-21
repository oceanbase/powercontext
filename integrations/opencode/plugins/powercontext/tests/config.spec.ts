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

describe('resolveConfig', () => {
  afterEach(() => {
    delete process.env.POWERCONTEXT_OPENCODE_BASE_URL
  })

  it('uses bounded fail-open defaults', () => {
    const config = resolveConfig({})
    expect(config.baseUrl).toBe('http://127.0.0.1:8000')
    expect(config.promptRecall).toBe(true)
    expect(config.capturePrompts).toBe(true)
    expect(config.maxBytes).toBe(8000)
    expect(config.generationTimeoutMs).toBe(60_000)
  })

  it('bounds the generation timeout', () => {
    expect(resolveConfig({ POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS: '120000' }).generationTimeoutMs)
      .toBe(120_000)
    expect(() => resolveConfig({ POWERCONTEXT_OPENCODE_GENERATION_TIMEOUT_MS: '999' })).toThrow(/between 1000 and 300000/)
  })

  it('turns prompt recall off independently of prompt capture', () => {
    const config = resolveConfig({ POWERCONTEXT_OPENCODE_PROMPT_RECALL: 'false' })
    expect(config.promptRecall).toBe(false)
    expect(config.capturePrompts).toBe(true)
    expect(() => resolveConfig({ POWERCONTEXT_OPENCODE_PROMPT_RECALL: 'sometimes' })).toThrow(/must be a boolean/)
  })

  it('reads the gateway provider name', () => {
    expect(resolveConfig({}).gatewayProvider).toBeUndefined()
    expect(resolveConfig({ POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER: ' powercontext-gateway ' }).gatewayProvider)
      .toBe('powercontext-gateway')
  })

  it('rejects cleartext non-loopback servers', () => {
    expect(() => resolveConfig({ POWERCONTEXT_OPENCODE_BASE_URL: 'http://example.com' })).toThrow(/HTTPS/)
  })

  it('rejects request timeouts larger than the shared budget', () => {
    expect(() => resolveConfig({
      POWERCONTEXT_OPENCODE_REQUEST_TIMEOUT_MS: '2000',
      POWERCONTEXT_OPENCODE_HTTP_BUDGET_MS: '1000',
    })).toThrow(/must not exceed/)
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
    expect(resolveConfig({ POWERCONTEXT_OPENCODE_CONTEXT_ASSEMBLY: JSON.stringify(assembly) }).contextAssembly).toEqual(assembly)
  }
  for (const value of ['null', '[]', 'private-invalid-input']) {
    expect(() => resolveConfig({ POWERCONTEXT_OPENCODE_CONTEXT_ASSEMBLY: value })).toThrow('PowerContext context assembly must be a JSON object')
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
    root = mkdtempSync(join(tmpdir(), 'powercontext-opencode-credential-'))
    directory = root
    env = {
      OPENCODE_CONFIG_DIR: directory,
      POWERCONTEXT_CLIENT_CONFIG_FILE: join(root, 'clients.json'),
      POWERCONTEXT_OPENCODE_BASE_URL: 'https://memory.example.test/',
    }
  })
  afterEach(() => rmSync(root, { recursive: true, force: true }))

  it('uses the credential that setup saved for the same Server', () => {
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    expect(resolveConfig(env).authorization).toBe('Bearer saved-token')
  })

  it('lets POWERCONTEXT_OPENCODE_AUTHORIZATION override the saved credential', () => {
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    expect(resolveConfig({ ...env, POWERCONTEXT_OPENCODE_AUTHORIZATION: 'Bearer explicit-token' }).authorization)
      .toBe('Bearer explicit-token')
  })

  it('uses the Server URL and credential that setup saved together', () => {
    writeFileSync(join(root, 'clients.json'), JSON.stringify({
      version: 1, hosts: { opencode: { server_url: 'https://memory.example.test' } },
    }))
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    const { POWERCONTEXT_OPENCODE_BASE_URL: _, ...withoutUrl } = env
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
    directory = join(home, '.config', 'opencode')
    save({ version: 1, server_url: 'https://memory.example.test', authorization: 'Bearer saved-token' })
    const { OPENCODE_CONFIG_DIR: _, ...withoutDirectory } = env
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
