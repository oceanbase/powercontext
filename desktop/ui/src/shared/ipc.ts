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

import { invoke, isTauri } from "@tauri-apps/api/core";
import type {
  ExactScopeStatistics,
  StatsPeriod,
  FoundationInfo,
  WriteOutcome,
  AtomicMemoryDetail,
  AtomicMemoryEditOutcome,
  AtomicMemoryStateResponse,
  ArtifactReference,
  AtomicMemoryState,
  ListAtomicMemoryResponse,
  MemorySearchResponse,
  RuntimeFact,
  RuntimeCapabilities,
  HealthResponse,
  ReadinessStatus,
  DesktopState,
  ProfileInput,
  ScopeExternalReference,
  ScopeMutationResult,
  ScopePage,
  ScopeDescriptor,
  SessionSummary,
} from "../generated/ipc";
export async function getFoundationInfo(): Promise<FoundationInfo | null> {
  if (!isTauri()) return null;
  return invoke<FoundationInfo>("foundation_info");
}

export const desktopApi = {
  setMenuLanguage: (language: "zh" | "en") =>
    invoke<void>("set_menu_language", { language }),
  observeRuntimeLiveness: (generation: number) =>
    invoke<RuntimeFact<HealthResponse>>("observe_runtime_liveness", {
      generation,
    }),
  observeRuntimeCapabilities: (generation: number) =>
    invoke<RuntimeFact<RuntimeCapabilities>>("observe_runtime_capabilities", {
      generation,
    }),
  probeRuntimeReadiness: (generation: number) =>
    invoke<RuntimeFact<ReadinessStatus>>("probe_runtime_readiness", {
      generation,
    }),
  cancelRuntime: (generation: number) =>
    invoke<void>("cancel_runtime_reads", { generation }),
  stats: (generation: number, period: StatsPeriod) =>
    invoke<ExactScopeStatistics>("get_stats", { generation, period }),
  cancelStats: (generation: number) =>
    invoke<void>("cancel_stats_reads", { generation }),
  sessionSummary: () => invoke<SessionSummary>("session_summary"),
  resetSessionObservations: () => invoke<void>("reset_session_observations"),
  previewSessionDiagnostics: () =>
    invoke<string>("preview_session_diagnostics"),
  remember: (generation: number, text: string) =>
    invoke<WriteOutcome>("remember_memory", { generation, text }),
  listMemories: (
    generation: number,
    lifecycle: AtomicMemoryState | null,
    cursor: string | null,
  ) =>
    invoke<ListAtomicMemoryResponse>("list_atomic_memories", {
      generation,
      lifecycle,
      cursor,
    }),
  search: (generation: number, query: string) =>
    invoke<MemorySearchResponse>("search_memory", { generation, query }),
  atomicEntry: (generation: number, artifact: ArtifactReference) =>
    invoke<AtomicMemoryDetail>("atomic_memory_entry", { generation, artifact }),
  atomicMemoryState: (generation: number, artifactId: string) =>
    invoke<AtomicMemoryStateResponse>("atomic_memory_state", {
      generation,
      artifactId,
    }),
  replaceAtomicMemory: (
    generation: number,
    artifact: ArtifactReference,
    kind: string,
    text: string,
    description?: string,
  ) =>
    invoke<AtomicMemoryEditOutcome>("replace_atomic_memory", {
      generation,
      artifact,
      kind,
      text,
      description,
    }),
  forgetAtomicMemory: (
    generation: number,
    artifact: ArtifactReference,
    stateVersion: number,
  ) =>
    invoke<WriteOutcome>("forget_atomic_memory", {
      generation,
      artifact,
      stateVersion,
    }),
  cancelMemory: (generation: number) =>
    invoke<void>("cancel_memory_reads", { generation }),
  state: () => invoke<DesktopState>("desktop_state"),
  save: (input: ProfileInput) =>
    invoke<DesktopState>("save_profile", { input }),
  remove: (id: string, revision: number) =>
    invoke<DesktopState>("remove_profile", { id, revision }),
  check: (id: string, activate: boolean) =>
    invoke<DesktopState>("check_connection", { id, activate }),
  retryConnection: (generation: number, recheckActive = false) =>
    invoke<DesktopState>(
      "retry_connection",
      recheckActive ? { generation, recheckActive } : { generation },
    ),
  probeReadiness: (id: string, revision: number) =>
    invoke<DesktopState>("probe_readiness", { id, revision }),
  disconnect: () => invoke<DesktopState>("disconnect"),
  invalidate: (id: string) =>
    invoke<DesktopState>("invalidate_profile", { id }),
  scopes: (generation: number, query: string, cursor: string | null) =>
    invoke<ScopePage>("list_scopes", { generation, query, cursor }),
  defaultScope: (generation: number) =>
    invoke<ScopeDescriptor>("default_scope", { generation }),
  cancelScopes: (generation: number) =>
    invoke<void>("cancel_scope_reads", { generation }),
  selectScope: (generation: number, id: string) =>
    invoke<DesktopState>("select_scope", { generation, id }),
  createScope: (
    generation: number,
    title: string,
    summary: string,
    idempotencyKey: string,
    parentScopeId?: string | null,
    contextReferences?: string[],
  ) =>
    invoke<ScopeMutationResult>("create_scope", {
      generation,
      title,
      summary,
      idempotencyKey,
      parentScopeId: parentScopeId ?? null,
      contextReferences,
    }),
  updateScope: (
    generation: number,
    scopeId: string,
    expectedVersion: number,
    title: string,
    summary: string,
    parentScopeId?: string | null,
    contextReferences?: string[],
    externalReferences?: ScopeExternalReference[],
  ) =>
    invoke<ScopeMutationResult>("update_scope", {
      generation,
      scopeId,
      expectedVersion,
      title,
      summary,
      parentScopeId: parentScopeId ?? null,
      contextReferences,
      externalReferences,
    }),
};
