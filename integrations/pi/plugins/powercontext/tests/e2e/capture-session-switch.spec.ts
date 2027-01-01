/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 * http://www.apache.org/licenses/LICENSE-2.0
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const packageRoot = join(dirname(fileURLToPath(import.meta.url)), '..', '..')
const piBinary = join(packageRoot, 'node_modules', '.bin', process.platform === 'win32' ? 'pi.cmd' : 'pi')

type RpcRecord = {
  id?: string
  type?: string
  success?: boolean
  command?: string
  method?: string
  message?: string
  data?: { sessionId?: string; sessionFile?: string; cancelled?: boolean }
}

function rpcEnvironment(agentDirectory: string, baseUrl: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env }
  for (const name of Object.keys(env)) {
    if (name.startsWith('POWERCONTEXT_') || /^(http|https|all)_proxy$/i.test(name)) delete env[name]
  }
  return {
    ...env,
    NO_PROXY: '127.0.0.1,localhost',
    FORCE_COLOR: '0',
    NO_COLOR: '1',
    PI_CODING_AGENT_DIR: agentDirectory,
    PI_OFFLINE: '1',
    POWERCONTEXT_CLIENT_CONFIG_FILE: join(agentDirectory, 'clients.json'),
    POWERCONTEXT_PI_BASE_URL: baseUrl,
    POWERCONTEXT_PI_SCOPE_ID: 'project:session-switch',
    POWERCONTEXT_PI_CAPTURE_PROMPTS: 'true',
    POWERCONTEXT_PI_PROMPT_RECALL: 'true',
  }
}

describe('Pi capture across real RPC session switches', () => {
  it('keeps A paused after creating B and reopening A; captures only after explicit resume', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'powercontext-pi-capture-switch-'))
    const captured: Array<{ content: string; metadata: { session_id: string } }> = []
    const recalled: string[] = []
    const modelCalls: string[] = []
    const server = createServer(async (req, res) => {
      const chunks: Buffer[] = []
      for await (const chunk of req) chunks.push(Buffer.from(chunk))
      const data = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')
      const json = (body: unknown) => {
        res.setHeader('content-type', 'application/json')
        res.end(JSON.stringify(body))
      }
      if (req.url === '/v1/scope-bindings/resolve') return json({ scope_id: 'project:session-switch' })
      if (req.url === '/v1/context/prepare') {
        recalled.push(data.query)
        return json({ schema: 'powercontext.prepared-context.v1', status: 'empty', content: null, content_bytes: 0 })
      }
      if (req.url === '/v1/sources/content') {
        captured.push(data)
        return json({ position: captured.length })
      }
      if (req.url === '/v1/chat/completions') {
        modelCalls.push(data.model)
        res.writeHead(200, { 'content-type': 'text/event-stream' })
        const packet = (delta: unknown, reason: string | null) => {
          res.write('data: ' + JSON.stringify({
            id: 'fixture-response',
            object: 'chat.completion.chunk',
            created: 0,
            model: 'fixture',
            choices: [{ index: 0, delta, finish_reason: reason }],
          }) + '\n\n')
        }
        packet({ role: 'assistant', content: 'Fixture reply' }, null)
        packet({}, 'stop')
        return res.end('data: [DONE]\n\n')
      }
      res.writeHead(404)
      res.end()
    })
    let child: ChildProcess | undefined
    let reader: ReturnType<typeof createInterface> | undefined
    try {
      await new Promise<void>((resolve, reject) => {
        server.once('error', reject)
        server.listen(0, '127.0.0.1', resolve)
      })
      const address = server.address()
      if (address === null || typeof address === 'string') throw new Error('fixture listener unavailable')
      const baseUrl = `http://127.0.0.1:${address.port}`
      await writeFile(join(directory, 'models.json'), JSON.stringify({
        providers: { fixture: { baseUrl: baseUrl + '/v1', api: 'openai-completions', apiKey: 'fixture-key', models: [{ id: 'fixture' }] } },
      }))
      const env = rpcEnvironment(directory, baseUrl)
      const installed = spawnSync(piBinary, ['install', packageRoot], {
        cwd: packageRoot, env, encoding: 'utf8', shell: process.platform === 'win32', timeout: 30_000,
      })
      expect(installed.error).toBeUndefined()
      expect(installed.status).toBe(0)
      child = spawn(piBinary, [
        '--mode', 'rpc', '--no-context-files', '--no-skills', '--provider', 'fixture', '--model', 'fixture',
      ], { cwd: packageRoot, env, shell: process.platform === 'win32', stdio: 'pipe' })

      const records: RpcRecord[] = []
      let diagnostic = ''
      child.stderr?.on('data', (chunk) => { diagnostic += String(chunk) })
      reader = createInterface({ input: child.stdout! })
      reader.on('line', (line) => {
        try { records.push(JSON.parse(line) as RpcRecord) } catch { diagnostic += line + '\n' }
      })
      let nextId = 0
      async function waitForRecord(predicate: (record: RpcRecord) => boolean, from: number): Promise<RpcRecord> {
        const deadline = Date.now() + 8000
        while (Date.now() < deadline) {
          const match = records.slice(from).find(predicate)
          if (match) return match
          if (child?.exitCode !== null) break
          await new Promise((resolve) => setTimeout(resolve, 10))
        }
        throw new Error('RPC response missing: ' + diagnostic.slice(-1000))
      }
      async function rpc(type: string, payload: Record<string, unknown> = {}): Promise<RpcRecord> {
        const id = String(++nextId)
        const from = records.length
        child!.stdin!.write(JSON.stringify({ id, type, ...payload }) + '\n')
        const record = await waitForRecord((record) => record.type === 'response' && record.id === id, from)
        expect(record.success).toBe(true)
        return record
      }
      async function prompt(message: string): Promise<void> {
        const from = records.length
        await rpc('prompt', { message })
        await waitForRecord((record) => record.type === 'agent_end', from)
      }
      async function status(command: 'pause' | 'resume' | 'status'): Promise<{ paused: boolean }> {
        const from = records.length
        await rpc('prompt', { message: '/pc capture ' + command })
        const notification = await waitForRecord((record) => record.type === 'extension_ui_request'
          && record.method === 'notify' && !!record.message?.includes('"paused"'), from)
        return JSON.parse(notification.message!)
      }

      await prompt('Original session A')
      const first = (await rpc('get_state')).data!
      expect(first.sessionFile).toBeTruthy()
      expect((await status('pause')).paused).toBe(true)
      expect((await rpc('new_session')).data?.cancelled).toBe(false)
      const second = (await rpc('get_state')).data!
      expect(second.sessionId).not.toBe(first.sessionId)
      expect((await status('status')).paused).toBe(false)
      await prompt('Independent session B')

      expect((await rpc('switch_session', { sessionPath: first.sessionFile })).data?.cancelled).toBe(false)
      expect((await rpc('get_state')).data?.sessionId).toBe(first.sessionId)
      expect((await status('status')).paused).toBe(true)
      await prompt('Keep this A turn private')
      expect((await status('resume')).paused).toBe(false)
      await prompt('Resumed session A')
      expect(captured.map((source) => [source.content, source.metadata.session_id])).toEqual([
        ['Original session A', first.sessionId],
        ['Independent session B', second.sessionId],
        ['Resumed session A', first.sessionId],
      ])
      expect(recalled).toEqual(['Original session A', 'Independent session B', 'Keep this A turn private', 'Resumed session A'])
      expect(modelCalls).toEqual(['fixture', 'fixture', 'fixture', 'fixture'])
    } finally {
      reader?.close()
      if (child && child.exitCode === null) {
        const exited = new Promise<void>((resolve) => child!.once('exit', () => resolve()))
        child.kill()
        await exited
      }
      server.closeAllConnections()
      await new Promise<void>((resolve) => server.close(() => resolve()))
      await rm(directory, { force: true, recursive: true })
    }
  }, 45_000)
})
