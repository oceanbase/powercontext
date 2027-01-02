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

import type { ActiveView, ArtifactReference } from "../generated/ipc";
import { connectionErrorCode } from "./connection-messages";
import { connectionPrincipal, reportServerId } from "./context";

export type MemoryReadKind = "search" | "detail";

export type MemoryReadErrorKind =
  | "transient"
  | "access_denied"
  | "context_lost"
  | "revision_unavailable"
  | "other";

const TRANSIENT_READ_ERROR_CODES = new Set([
  "timeout",
  "network",
  "server",
  "busy",
  "runtime_not_ready",
  "authentication_unavailable",
]);

const ACCESS_DENIED_ERROR_CODES = new Set(["unauthorized", "forbidden"]);

const CONTEXT_LOST_ERROR_CODES = new Set([
  "stale_context",
  "not_connected",
  "scope_required",
]);

export function classifyMemoryReadError(
  error: unknown,
  kind: MemoryReadKind,
): MemoryReadErrorKind {
  const code = connectionErrorCode(error);
  if (!code) return "other";
  if (ACCESS_DENIED_ERROR_CODES.has(code)) return "access_denied";
  if (CONTEXT_LOST_ERROR_CODES.has(code)) return "context_lost";
  if (kind === "detail" && code === "not_found") return "revision_unavailable";
  if (TRANSIENT_READ_ERROR_CODES.has(code)) return "transient";
  return "other";
}

export function isRetryableMemoryReadError(
  error: unknown,
  kind: MemoryReadKind,
): boolean {
  return classifyMemoryReadError(error, kind) === "transient";
}

export function memoryReadContextKey(
  nativeContext: ActiveView | undefined,
  scopeId: string,
): string {
  if (!nativeContext) return `preview:${scopeId}`;
  const principal = connectionPrincipal(nativeContext.report);
  const serverId = reportServerId(nativeContext.report) ?? "";
  const principalKey = principal ? `${principal.type}:${principal.id}` : "";
  return JSON.stringify([
    nativeContext.generation,
    nativeContext.connectionId,
    scopeId,
    serverId,
    principalKey,
    nativeContext.report.anonymousAccess,
  ]);
}

export function matchesExactArtifact(
  actual: ArtifactReference,
  expected: ArtifactReference,
): boolean {
  return (
    actual.family === expected.family &&
    actual.artifact_id === expected.artifact_id &&
    actual.revision === expected.revision
  );
}

export type ReadAttemptTicket = {
  readonly id: number;
  readonly contextVersion: number;
  readonly contextKey: string;
  readonly targetKey: string;
};

/**
 * Synchronous single-in-flight and staleness guard for a memory read channel
 * (search or exact-revision detail).
 *
 * - `start` supersedes any previous request when the read target changes.
 * - `tryStart` deduplicates rapid retry bursts synchronously while a request
 *   for the same context and target is already in flight.
 * - `invalidate` discards pending responses when the query or selection changes.
 * - `invalidateContext` discards both successes and errors (including access
 *   denials) from a superseded space, connection, or identity.
 */
export class MemoryReadController {
  private nextId = 0;
  private contextVersion = 0;
  private currentContextKey = "";
  private activeId: number | null = null;
  private inFlight: ReadAttemptTicket | null = null;

  start(contextKey: string, targetKey: string): ReadAttemptTicket {
    if (this.currentContextKey !== contextKey) {
      this.contextVersion++;
      this.currentContextKey = contextKey;
    }
    const ticket: ReadAttemptTicket = {
      id: ++this.nextId,
      contextVersion: this.contextVersion,
      contextKey,
      targetKey,
    };
    this.activeId = ticket.id;
    this.inFlight = ticket;
    return ticket;
  }

  tryStart(contextKey: string, targetKey: string): ReadAttemptTicket | null {
    if (
      this.inFlight &&
      this.inFlight.contextKey === contextKey &&
      this.inFlight.targetKey === targetKey &&
      this.inFlight.contextVersion === this.contextVersion
    ) {
      return null;
    }
    return this.start(contextKey, targetKey);
  }

  finish(ticket: ReadAttemptTicket): void {
    if (this.inFlight?.id === ticket.id) {
      this.inFlight = null;
    }
  }

  isCurrent(ticket: ReadAttemptTicket): boolean {
    return (
      this.activeId === ticket.id &&
      this.contextVersion === ticket.contextVersion &&
      this.currentContextKey === ticket.contextKey
    );
  }

  matchesContext(ticket: ReadAttemptTicket): boolean {
    return (
      this.contextVersion === ticket.contextVersion &&
      this.currentContextKey === ticket.contextKey
    );
  }

  isInFlight(): boolean {
    return this.inFlight !== null;
  }

  invalidate(): void {
    this.activeId = null;
    this.inFlight = null;
  }

  invalidateContext(nextContextKey?: string): void {
    this.contextVersion++;
    this.currentContextKey = nextContextKey ?? "";
    this.activeId = null;
    this.inFlight = null;
  }
}
