/*
Copyright (c) 2026 OceanBase.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
import { build } from "esbuild";
import { mkdtemp, readdir, rm } from "node:fs/promises";
import { spawnSync } from "node:child_process";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const testsDir = path.join(root, "tests");
const entries = (await readdir(testsDir))
  .filter((name) => name.endsWith(".test.ts"))
  .map((name) => path.join(testsDir, name));

if (!entries.length) {
  throw new Error("No test files found under tests/");
}

const outDir = await mkdtemp(path.join(os.tmpdir(), "kb-frontend-tests-"));
try {
  await build({
    absWorkingDir: root,
    entryPoints: entries,
    outdir: outDir,
    bundle: true,
    format: "esm",
    platform: "node",
    target: "node22",
    outExtension: { ".js": ".mjs" },
  });
  const built = (await readdir(outDir))
    .filter((name) => name.endsWith(".mjs"))
    .map((name) => path.join(outDir, name));
  const result = spawnSync(process.execPath, ["--test", ...built], { stdio: "inherit" });
  process.exitCode = result.status ?? 1;
} finally {
  await rm(outDir, { recursive: true, force: true });
}
