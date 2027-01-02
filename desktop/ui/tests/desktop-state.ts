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

import type {
  DesktopState,
  ExactScopeStatistics,
  ScopeDescriptor,
} from "../src/generated/ipc";

export function connectedState(
  supportedOperations: string[] = [
    "list_scopes",
    "get_scope",
    "get_default_scope",
    "create_scope",
    "update_scope",
    "remember_memory",
    "search_memory",
    "get_artifact_revision",
  ],
  scope: ScopeDescriptor = {
    scope_id: "scope-default",
    title: "Default Space",
    summary: "Initial space summary",
    parent_scope_id: "scope-root",
    context_references: ["ctx-1"],
    external_references: [{ kind: "repo", value: "oceanbase/powercontext" }],
    version: 3,
  },
  generation = 2,
  connectionId = "conn-1",
): DesktopState {
  const profile = {
    id: connectionId,
    revision: 1,
    name: "Team Server",
    endpoint: "https://memory.example.com",
    authentication: "bearer" as const,
    caPem: null,
    credentialState: "stored" as const,
  };
  const noFact = { value: null, error: null };
  const report = {
    connectionId: profile.id,
    revision: profile.revision,
    checkedAt: 100,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready" as const, checks: {} }, error: null },
    identity: noFact,
    capabilities: noFact,
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations,
  };
  return {
    generation,
    profiles: [profile],
    reports: [report],
    active: {
      connectionId: profile.id,
      generation,
      report,
      scope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

export function homeStatistics(
  scopeId: string,
  active = 12,
): ExactScopeStatistics {
  const period = {
    preset: "30d",
    start_date: "2026-11-01",
    end_date: "2026-11-30",
    timezone: "UTC",
  } as const;
  const scopeIds = [scopeId];
  const modelUsage = { requests: 0, input_tokens: 0, output_tokens: 0 };
  return {
    selection: { mode: "exact", scope_ids: scopeIds },
    scope_ids: scopeIds,
    as_of: "2026-11-30T00:00:00Z",
    inventory: {
      sources: { total: 0, memory_processed: 0, memory_pending: 0 },
      artifacts: { total: active, by_family: [] },
      candidates: {
        total: 0,
        pending: 0,
        approved: 0,
        rejected: 0,
        by_family: [],
      },
      memory: { entries: { total: active, active, inactive: 0, by_kind: [] } },
    },
    usage: {
      period,
      totals: { generation: modelUsage, embedding: modelUsage },
      by_purpose: [],
      daily: [],
    },
    recall: {
      period,
      estimator: null,
      daily: [],
      totals: {
        preparations: 0,
        ready_preparations: 0,
        comparable_preparations: 0,
        baseline_tokens: 0,
        recalled_tokens: 0,
        token_reduction: 0,
      },
    },
    by_scope: [],
  };
}
