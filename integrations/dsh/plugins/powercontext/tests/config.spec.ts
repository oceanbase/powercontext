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

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { resolveConfig, type PluginConfig } from '../src/config.ts'
import { Config } from '../src/index.ts'

let home: string

beforeEach(() => {
  home = mkdtempSync(join(tmpdir(), 'powercontext-dsh-config-'))
})
afterEach(() => rmSync(home, { recursive: true, force: true }))

function env(overrides: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv {
  return { HOME: home, DSH_HOME: home, POWERCONTEXT_CLIENT_CONFIG_FILE: join(home, 'clients.json'), ...overrides }
}

function saveCredential(serverUrl = 'http://127.0.0.1:8000') {
  mkdirSync(join(home, 'powercontext'), { recursive: true })
  writeFileSync(join(home, 'powercontext', 'credentials.json'), JSON.stringify({
    version: 1, server_url: serverUrl, authorization: 'Bearer saved-token',
  }), { mode: 0o600 })
}

describe('DSH environment booleans', () => {
  const names = [
    'POWERCONTEXT_DSH_PROMPT_RECALL',
    'POWERCONTEXT_DSH_CAPTURE_PROMPTS',
    'POWERCONTEXT_DSH_FLUSH_ON_CAPTURE',
    'POWERCONTEXT_DSH_OWNER_LOCAL',
  ]

  it.each(names)('rejects an unrecognized %s instead of falling back', name => {
    expect(() => resolveConfig({}, env({ [name]: 'flase' }))).toThrow(`${name} must be a boolean`)
  })

  it('rejects a misspelled capture switch even when the patch turns capture off', () => {
    expect(() => resolveConfig({ capturePrompts: false }, env({ POWERCONTEXT_DSH_CAPTURE_PROMPTS: 'flase' })))
      .toThrow('POWERCONTEXT_DSH_CAPTURE_PROMPTS must be a boolean')
  })

  it.each(['', '  '])('treats %j as unset so the patch value applies', value => {
    const resolved = resolveConfig(
      { promptRecall: false, capturePrompts: false, flushOnCapture: true, ownerLocal: true },
      env(Object.fromEntries(names.map(name => [name, value]))),
    )
    expect(resolved).toMatchObject({ promptRecall: false, capturePrompts: false, flushOnCapture: true, ownerLocal: true })
  })

  it('accepts the recognized spellings in any case', () => {
    expect(resolveConfig({}, env({
      POWERCONTEXT_DSH_PROMPT_RECALL: ' OFF ',
      POWERCONTEXT_DSH_CAPTURE_PROMPTS: 'No',
      POWERCONTEXT_DSH_FLUSH_ON_CAPTURE: 'YES',
      POWERCONTEXT_DSH_OWNER_LOCAL: '1',
    }))).toMatchObject({ promptRecall: false, capturePrompts: false, flushOnCapture: true, ownerLocal: true })
  })

  it('reports the rejection to DSH as a configuration issue', () => {
    // Config.validate reads the process environment, like the running plugin.
    withProcessEnv(env({ POWERCONTEXT_DSH_CAPTURE_PROMPTS: 'flase' }), () => {
      expect(Config['~standard'].validate({}).issues).toEqual([
        { message: 'POWERCONTEXT_DSH_CAPTURE_PROMPTS must be a boolean' },
      ])
    })
  })

  it('rejects an empty POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP', () => {
    expect(() => resolveConfig({}, env({ POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP: '' })))
      .toThrow('POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP must be a boolean')
  })
})

describe('DSH patch switches', () => {
  const switches = [
    ['promptRecall', 'POWERCONTEXT_DSH_PROMPT_RECALL'],
    ['capturePrompts', 'POWERCONTEXT_DSH_CAPTURE_PROMPTS'],
    ['flushOnCapture', 'POWERCONTEXT_DSH_FLUSH_ON_CAPTURE'],
    ['ownerLocal', 'POWERCONTEXT_DSH_OWNER_LOCAL'],
  ] as const

  it.each(switches)('rejects a %s that is not a boolean, even when %s is set', (name, variable) => {
    for (const value of ['false', 'off', 0]) {
      const patch = { [name]: value } as unknown as PluginConfig
      expect(() => resolveConfig(patch, env())).toThrow(`${name} must be a boolean`)
      expect(() => resolveConfig(patch, env({ [variable]: 'false' }))).toThrow(`${name} must be a boolean`)
    }
  })

  it('uses the defaults for empty YAML switches, which arrive as null', () => {
    const empty = { promptRecall: null, capturePrompts: null, flushOnCapture: null, ownerLocal: null } as unknown as PluginConfig
    expect(resolveConfig(empty, env())).toMatchObject({ promptRecall: true, capturePrompts: true, flushOnCapture: false })
    expect(resolveConfig(empty, env()).ownerLocal).toBeUndefined()
    withProcessEnv(env(), () => {
      expect(Config['~standard'].validate(empty)).toEqual({ value: empty })
    })
  })

  it('reports a quoted switch to DSH as a configuration issue', () => {
    withProcessEnv(env(), () => {
      expect(Config['~standard'].validate({ capturePrompts: 'false' }).issues).toEqual([
        { message: 'capturePrompts must be a boolean' },
      ])
    })
  })
})

describe('DSH patch numbers', () => {
  it('keeps the shipped defaults', () => {
    expect(resolveConfig({}, env())).toMatchObject({ timeoutMs: 4000, requestTimeoutMs: 3000, maxBytes: 8000, flushMaxCalls: 4 })
  })

  it.each([
    ['timeoutMs', 1, 2_147_483_647],
    ['requestTimeoutMs', 1, 2_147_483_647],
    ['maxBytes', 512, 32_768],
    ['flushMaxCalls', 1, 16],
  ] as const)('accepts %s at its bounds %i and %i', (name, minimum, maximum) => {
    expect(resolveConfig({ [name]: minimum }, env())[name]).toBe(minimum)
    expect(resolveConfig({ [name]: maximum }, env())[name]).toBe(maximum)
  })

  it.each([
    ['timeoutMs', 1, 2_147_483_647, [0, -1, 2_147_483_648, 3e9, 1.5, '4000', Number.NaN, Number.NEGATIVE_INFINITY]],
    ['requestTimeoutMs', 1, 2_147_483_647, [0, 2_147_483_648, 3e9, 2.5, '3000', Number.POSITIVE_INFINITY]],
    ['maxBytes', 512, 32_768, [511, 32_769, 8000.5, '8000']],
    ['flushMaxCalls', 1, 16, [0, 17, 2.5, '4']],
  ] as const)('rejects an invalid %s', (name, minimum, maximum, values) => {
    for (const value of values) {
      expect(() => resolveConfig({ [name]: value } as unknown as PluginConfig, env()))
        .toThrow(`${name} must be an integer between ${minimum} and ${maximum}`)
    }
  })

  it('uses the defaults for empty YAML values, which arrive as null', () => {
    const empty = { timeoutMs: null, requestTimeoutMs: null, maxBytes: null, flushMaxCalls: null } as unknown as PluginConfig
    expect(resolveConfig(empty, env())).toMatchObject({ timeoutMs: 4000, requestTimeoutMs: 3000, maxBytes: 8000, flushMaxCalls: 4 })
    withProcessEnv(env(), () => {
      expect(Config['~standard'].validate(empty)).toEqual({ value: empty })
    })
  })

  it('allows a request timeout above the step budget for long readiness probes', () => {
    expect(resolveConfig({ timeoutMs: 4000, requestTimeoutMs: 60_000 }, env()))
      .toMatchObject({ timeoutMs: 4000, requestTimeoutMs: 60_000 })
  })
})

describe('DSH authorization source', () => {
  it('reports a setup-saved credential as saved', () => {
    saveCredential()
    expect(resolveConfig({}, env())).toMatchObject({
      authorization: 'Bearer saved-token', sources: { authorization: 'saved' },
    })
  })

  it('reports default when no credential is configured or saved', () => {
    const resolved = resolveConfig({}, env())
    expect(resolved.authorization).toBeUndefined()
    expect(resolved.sources.authorization).toBe('default')
  })

  it('reports default when the saved credential belongs to another endpoint', () => {
    saveCredential('https://other.example')
    const resolved = resolveConfig({}, env())
    expect(resolved.authorization).toBeUndefined()
    expect(resolved.sources.authorization).toBe('default')
  })

  it('prefers the environment and then the patch over a saved credential', () => {
    saveCredential()
    expect(resolveConfig({ authorization: 'Bearer patch' }, env()))
      .toMatchObject({ authorization: 'Bearer patch', sources: { authorization: 'plugin' } })
    expect(resolveConfig({ authorization: 'Bearer patch' }, env({ POWERCONTEXT_DSH_AUTHORIZATION: 'Bearer env' })))
      .toMatchObject({ authorization: 'Bearer env', sources: { authorization: 'environment' } })
  })
})

function withProcessEnv(values: NodeJS.ProcessEnv, run: () => void): void {
  const previous = Object.fromEntries(Object.keys(values).map(name => [name, process.env[name]]))
  Object.assign(process.env, values)
  try {
    run()
  } finally {
    for (const [name, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[name]
      else process.env[name] = value
    }
  }
}
