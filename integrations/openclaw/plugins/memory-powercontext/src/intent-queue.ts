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

import { createHash } from "node:crypto";
import { existsSync, lstatSync, mkdirSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import type { DatabaseSync } from "node:sqlite";
import type { PowerContextConfig } from "./config.js";
import { PowerContextRequestError, type PowerContextClient } from "./http.js";
import { containsSecret } from "./prompt-privacy.js";
import type { ScopeBindingKey } from "./scope.js";

export function fingerprint(...values: unknown[]): string {
  return createHash("sha256").update(JSON.stringify(values)).digest("hex");
}

export function owner(config: PowerContextConfig): string | undefined {
  const token = process.env[config.tokenEnv]?.trim();
  if (!config.autoCapture || !config.capture || !config.endpoint || !token) return undefined;
  return fingerprint(config.endpoint, token, config.scopeId, config.capture, config.captureMaxChars);
}

export type Delivery = {
  keys: ScopeBindingKey[];
  body: {
    scope_id: string;
    source_id: string;
    content: string;
    metadata: Record<string, string>;
  };
};

type Pending = { id: string; payload: string; attempts: number; lease: number };

function retryDelay(attempts: number): number {
  return Math.min(300_000, 1000 * 2 ** Math.min(attempts, 9));
}

function isSqliteContention(error: unknown): boolean {
  if (!error || typeof error !== "object" || !("code" in error) || error.code !== "ERR_SQLITE_ERROR" ||
      !("errcode" in error) || typeof error.errcode !== "number") return false;
  // SQLite extended result codes keep SQLITE_BUSY and SQLITE_LOCKED in the low byte.
  const primary = error.errcode & 0xff;
  return primary === 5 || primary === 6;
}

function transaction<T>(stateDir: string, run: (db: DatabaseSync) => T): T {
  if (!isAbsolute(stateDir)) throw new Error("Missing private state directory");
  const root = join(stateDir, "memory-powercontext-intent-v1");
  mkdirSync(root, { recursive: true, mode: 0o700 });
  const file = join(root, "capture.sqlite");
  const info = lstatSync(root);
  if (!info.isDirectory() || (process.platform !== "win32" && (info.mode & 0o077)) ||
    (existsSync(file) && !lstatSync(file).isFile())) throw new Error("Unsafe capture directory");
  // Resolve lazily so default capture still works on hosts without node:sqlite.
  const sqlite = process.getBuiltinModule("node:sqlite") as typeof import("node:sqlite");
  const db = new sqlite.DatabaseSync(file);
  try {
    db.exec(`PRAGMA busy_timeout=100;
      PRAGMA secure_delete=ON;
      BEGIN IMMEDIATE;
      CREATE TABLE IF NOT EXISTS deliveries (
        id TEXT PRIMARY KEY, owner TEXT, expires INTEGER, payload TEXT,
        attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0
      )`);
    db.prepare("DELETE FROM deliveries WHERE expires<=?").run(Date.now());
    const value = run(db);
    db.exec("COMMIT");
    return value;
  } finally {
    db.close();
  }
}

/** A single immutable body per run, including after a lost acknowledgement or process restart. */
export function enqueue(stateDir: string, account: string, delivery: Delivery): void {
  transaction(stateDir, (db) => {
    db.prepare(`INSERT OR IGNORE INTO deliveries(id,owner,expires,payload)
      SELECT ?,?,?,? WHERE (SELECT count(*) FROM deliveries WHERE payload IS NOT NULL)<64`)
      .run(delivery.body.source_id, account, Date.now() + 86_400_000, JSON.stringify(delivery));
    db.exec(`DELETE FROM deliveries WHERE id IN
      (SELECT id FROM deliveries WHERE payload IS NULL ORDER BY expires DESC LIMIT -1 OFFSET 1024)`);
  });
}

async function upload(
  item: Delivery, account: string, config: () => PowerContextConfig, client: PowerContextClient,
): Promise<number | undefined> {
  const current = config();
  if (owner(current) !== account || containsSecret(item.body.content, process.env[current.tokenEnv]?.trim())) return;
  const scope = await client.post<{ scope_id: string }>("/v1/scope-bindings/resolve", {
    ...(current.scopeId ? { explicit_scope_id: current.scopeId } : {}),
    binding_keys: item.keys,
  });
  if (scope?.scope_id !== item.body.scope_id || owner(config()) !== account) return;
  const response = await client.post<{ position: number }>("/v1/sources/content", item.body);
  if (!Number.isSafeInteger(response?.position) || response.position < 1) {
    throw new Error("Invalid capture receipt");
  }
  return response.position;
}

export function createUploader(
  directory: () => string, config: () => PowerContextConfig, client: PowerContextClient,
  accepted: (scope: string, position: number) => void,
) {
  let timer: NodeJS.Timeout | undefined;
  let running = false;
  let stopped = false;
  let lockFailures = 0;
  function wake(delay = 0) {
    if (stopped || running || (timer && delay)) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      timer = undefined;
      void run();
    }, delay);
    timer.unref();
  }

  async function run() {
    running = true;
    let next: number | undefined;
    try {
      next = await drain();
      lockFailures = 0;
    } catch (error) {
      // Claim and acknowledgement can both contend. Reopen the queue and respect any existing lease.
      if (isSqliteContention(error)) next = retryDelay(lockFailures++);
    } finally {
      running = false;
    }
    if (next !== undefined) wake(next);
  }

  async function drain(): Promise<number | undefined> {
    const account = owner(config());
    if (!account) return;
    const dir = directory();
    for (let i = 0; i < 64; i++) {
      if (stopped || owner(config()) !== account) return;
      const row = transaction(dir, (db) => {
        const next = db.prepare(`SELECT id,payload,attempts,due FROM deliveries
          WHERE owner=? AND payload IS NOT NULL ORDER BY due,expires LIMIT 1`)
          .get(account) as { id: string; payload: string; attempts: number; due: number } | undefined;
        if (!next || next.due > Date.now()) return next;
        const lease = Date.now() + 60_000;
        db.prepare("UPDATE deliveries SET due=? WHERE id=?").run(lease, next.id);
        return { ...next, lease };
      });
      if (!row) return;
      if (!("lease" in row)) return Math.max(1, row.due - Date.now());
      await deliver(dir, account, row as Pending);
    }
    return 1000;
  }

  async function deliver(dir: string, account: string, row: Pending) {
    let retry = false;
    try {
      const item = JSON.parse(row.payload) as Delivery;
      const position = await upload(item, account, config, client);
      if (position) accepted(item.body.scope_id, position);
    } catch (error) {
      const status = error instanceof PowerContextRequestError ? error.status : undefined;
      retry = !status || status === 408 || status === 429 || status >= 500;
    }
    const delay = retryDelay(row.attempts);
    transaction(dir, (db) => {
      db.prepare("UPDATE deliveries SET payload=?, attempts=attempts+1, due=? WHERE id=? AND due=?")
        .run(retry ? row.payload : null, Date.now() + delay, row.id, row.lease);
    });
  }

  return { wake, stop: () => { stopped = true; clearTimeout(timer); } };
}
