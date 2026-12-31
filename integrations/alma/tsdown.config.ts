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
import { copyFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const output = new URL('./dist/powercontext/', import.meta.url)

export default {
  entry: { main: fileURLToPath(new URL('./src/main.ts', import.meta.url)) },
  outDir: fileURLToPath(output),
  format: ['esm'],
  outExtensions: () => ({ js: '.mjs' }),
  platform: 'node',
  target: 'es2022',
  dts: false,
  clean: true,
  onSuccess() {
    copyFileSync(new URL('./manifest.json', import.meta.url), new URL('manifest.json', output))
  },
}
