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

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cp, mkdir, mkdtemp, readFile, readdir, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const website = fileURLToPath(new URL('..', import.meta.url));
const require = createRequire(import.meta.url);

test('the site fonts build and export without network access', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'pc-font-build-'));
  try {
    await mkdir(path.join(root, 'app'));
    await symlink(path.join(website, 'node_modules'), path.join(root, 'node_modules'), 'junction');
    await cp(path.join(website, 'src/app/fonts.ts'), path.join(root, 'app/fonts.ts'));
    const fonts = path.join(website, 'src/app/fonts');
    if (await stat(fonts).catch(() => null)) {
      await cp(fonts, path.join(root, 'app/fonts'), { recursive: true });
    }
    await writeFile(path.join(root, 'package.json'), JSON.stringify({ private: true, type: 'module' }));
    await writeFile(path.join(root, 'next.config.mjs'), "export default { output: 'export' };\n");
    await writeFile(path.join(root, 'app/layout.tsx'), `
import { fontVariables } from './fonts';
export default function Layout({ children }: { children: React.ReactNode }) {
  return <html lang="en" className={fontVariables}><body>{children}</body></html>;
}
`);
    await writeFile(path.join(root, 'app/page.tsx'), `
export default function Page() { return <main>Offline fonts: café, Ελληνικά, Кириллица.</main>; }
`);
    const guard = path.join(root, 'offline.cjs');
    await writeFile(guard, `
const deny = () => { throw new Error('Font build attempted network access'); };
for (const protocol of ['node:http', 'node:https']) {
  const client = require(protocol);
  client.request = deny;
  client.get = deny;
}
globalThis.fetch = deny;
`);
    const build = spawnSync(process.execPath, [require.resolve('next/dist/bin/next'), 'build', '--webpack', root], {
      cwd: root,
      encoding: 'utf8',
      env: {
        ...process.env,
        NEXT_TELEMETRY_DISABLED: '1',
        NODE_OPTIONS: `${process.env.NODE_OPTIONS ?? ''} --require=${JSON.stringify(guard)}`,
      },
    });
    assert.equal(build.status, 0, `${build.error ?? ''}\n${build.stdout}\n${build.stderr}`);
    const cssRoot = path.join(root, 'out/_next/static/css');
    const styles = await Promise.all((await readdir(cssRoot)).filter((name) => name.endsWith('.css'))
      .map((name) => readFile(path.join(cssRoot, name), 'utf8')));
    const css = styles.join('\n');
    for (const variable of ['--font-latin-display', '--font-latin-sans', '--font-latin-mono']) {
      assert.ok(css.includes(variable), `Missing font variable ${variable}`);
    }
    const urls = [...css.matchAll(/src:url\(([^)]+)\)/g)].map((match) => match[1].replace(/["']/g, ''));
    assert.ok(urls.length >= 3, 'Each font family must export a font file');
    for (const url of urls) {
      assert.ok(url.startsWith('/_next/static/media/'), `Font is not self-hosted: ${url}`);
      assert.ok((await stat(path.join(root, 'out', url))).size > 0, `Missing exported font: ${url}`);
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
