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


import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { normalizeAgentId, parseAgentSessionKey } from "openclaw/plugin-sdk/routing";
import type { PowerContextConfig } from "./config.js";
import { opaqueSessionId } from "./config.js";
import {
  captureTranscript,
  deterministicSourceId,
  escapePowerContextBoundary,
  lifecycleEventIdentity,
  latestUserText,
  truncateUtf8,
} from "./content.js";
import type { PowerContextClient } from "./http.js";
import { createDiagnosticEmitter, failureEvent } from "./diagnostics.js";
import { type FlushProgress, nonNegativeInteger, readFlushProgress, scopeCorrelation } from "./flush-progress.js";
import { boundedRecallQuery } from "./recall-query.js";
import { resolvePowerContextScope } from "./scope.js";
import { containsSecret, scrubSecrets } from "./prompt-privacy.js";
import { isPowerContextCapabilities, isPreparedContext } from "./types.js";
import { beginIntent, finishIntent, INTENT_GUIDANCE, intentBoundary, intentState, observeIntent, rememberMode } from "./intent.js";
import { createUploader, owner } from "./intent-queue.js";

type LifecycleDependencies = {
  client: PowerContextClient;
  getConfig: () => PowerContextConfig;
  isPrivateSession: (agentId: string, sessionKey: string | undefined) => boolean;
  createClosingSignal?: () => AbortSignal;
  // Defaults to state private to this registration.
  state?: LifecycleState;
};

const MAX_SESSION_SCOPES = 32;
const MAX_TRACKED_RUNS = 64;
const MAX_TRACKED_SESSIONS = 64;
const CLOSING_BUDGET_MS = 1000;

type CheckpointResult = {
  acknowledged: boolean;
  observedCursor?: number;
  error?: unknown;
};

type FlushCallBudget = {
  remaining: number;
};

type QueuedFlush = {
  run: () => Promise<void>;
  resolve: () => void;
  reject: (error: unknown) => void;
  signal?: AbortSignal;
  deadlineReported: boolean;
  onDeadline?: () => void;
};

/** What one plugin process knows about its sessions, runs, captured positions, and flush queue. */
export type LifecycleState = {
  intent: ReturnType<typeof intentState>;
  sessionScopes: Map<string, Set<string>>;
  activeRunProjects: Map<string, readonly string[]>;
  completedRunProjects: Map<string, readonly string[]>;
  sessionProjects: Map<string, readonly string[]>;
  pendingPositions: Map<string, number>;
  confirmedCursors: Map<string, number>;
  normalFlushQueue: QueuedFlush[];
  closingFlushQueue: QueuedFlush[];
  flushQueueRunning: boolean;
};

export function createLifecycleState(): LifecycleState {
  return {
    intent: intentState(),
    sessionScopes: new Map(),
    activeRunProjects: new Map(),
    completedRunProjects: new Map(),
    sessionProjects: new Map(),
    pendingPositions: new Map(),
    confirmedCursors: new Map(),
    normalFlushQueue: [],
    closingFlushQueue: [],
    flushQueueRunning: false,
  };
}

// OpenClaw registers the plugin more than once in one Gateway process: agent runs fire `agent_end` and
// `before_compaction` on a registration made for the run's plugin registry, while `session_end` and `gateway_stop`
// fire on the Gateway's own registration. Every registration must see the same captured positions, so a closing
// boundary can flush what any run captured. The state lives on `globalThis` because a registration is not guaranteed
// to share a module instance with the others. Change the key's version whenever `LifecycleState` changes shape, so a
// rebuilt plugin loaded into a running Gateway never adopts an older object.
const SHARED_STATE_KEY = Symbol.for("powercontext.openclaw.memory-lifecycle-state.v2");

export function sharedLifecycleState(): LifecycleState {
  const holder = globalThis as typeof globalThis & { [SHARED_STATE_KEY]?: LifecycleState };
  holder[SHARED_STATE_KEY] ??= createLifecycleState();
  return holder[SHARED_STATE_KEY];
}

// OpenClaw resolves a run's agent from its agent-scoped session key before any other source, and it gives every run
// such a key, so the key names the same agent that the run's other hooks report.
function agentIdFromSessionKey(sessionKey: string | undefined): string | undefined {
  const agentId = sessionKey ? parseAgentSessionKey(sessionKey)?.agentId : undefined;
  return agentId ? normalizeAgentId(agentId) : undefined;
}

function sourcePosition(value: unknown): number {
  if (!value || typeof value !== "object") {
    throw new Error("PowerContext returned an invalid Source capture payload");
  }
  const position = (value as { position?: unknown }).position;
  if (!nonNegativeInteger(position) || position < 1) {
    throw new Error("PowerContext returned an invalid Source position");
  }
  return position;
}

function flushProgress(value: unknown): FlushProgress {
  const progress = readFlushProgress(value);
  if (!progress) {
    throw new Error("PowerContext returned an invalid flush payload");
  }
  return progress;
}

// Fetch trims the Authorization header value, so the Server sees the trimmed token.
function serverToken(config: PowerContextConfig): string | undefined {
  return process.env[config.tokenEnv]?.trim() || undefined;
}

export function registerPowerContextLifecycle(api: OpenClawPluginApi, deps: LifecycleDependencies) {
  const safeWarn = (message: string) => {
    try {
      api.logger.warn(message);
    } catch {
      // Operational logging must not change lifecycle behavior.
    }
  };
  const safeDebug = (message: string) => {
    try {
      api.logger.debug?.(message);
    } catch {
      // Operational logging must not change lifecycle behavior.
    }
  };
  const emitDiagnostic = createDiagnosticEmitter(safeWarn);
  const createClosingSignal = deps.createClosingSignal ?? (() => AbortSignal.timeout(CLOSING_BUDGET_MS));
  const reportFailure = (event: string, error: unknown, extra: Record<string, unknown> = {}) => {
    const failure = failureEvent(event, error);
    if (!failure) {
      return;
    }
    emitDiagnostic({
      component: "powercontext.openclaw",
      ...failure,
      ...(extra.lifecycle_event ? { failure_class: failure.outcome } : {}),
      ...extra,
    });
  };
  const state = deps.state ?? createLifecycleState();
  const {
    sessionScopes,
    activeRunProjects,
    completedRunProjects,
    sessionProjects,
    pendingPositions,
    confirmedCursors,
    normalFlushQueue,
    closingFlushQueue,
  } = state;
  // OpenClaw supplies a run's active projects to `before_prompt_build` but not to `agent_end`; capture resolves
  // with the projects of the run it captures, so it reaches the same project binding as that run's recall.
  // A completed run moves to its own map instead of being dropped: a replayed `agent_end` must resolve the same
  // Scope, because Source deduplication holds only within one Scope, and completed runs must not evict runs that
  // are still in progress. Each map keeps its most recent runs.
  // `before_compaction` carries neither a run nor its active projects, only the session key. OpenClaw queues a
  // session's runs and compactions on one session lane, so the session's most recent prompt belongs to the run being
  // compacted, or to the session's last run when compaction happens between runs; the checkpoint resolves with
  // that run's projects. A prompt context without `activeProjectKeys` clears the session's entry.
  const trackRecent = (
    records: Map<string, readonly string[]>,
    key: string,
    projectKeys: readonly string[],
    limit: number,
  ) => {
    records.delete(key);
    records.set(key, projectKeys);
    if (records.size > limit) {
      records.delete(records.keys().next().value!);
    }
  };
  const rememberRunProjects = (runId: string | undefined, projectKeys: readonly string[] | undefined) => {
    if (runId && projectKeys) {
      trackRecent(activeRunProjects, runId, [...projectKeys], MAX_TRACKED_RUNS);
    }
  };
  const rememberSessionProjects = (sessionKey: string | undefined, projectKeys: readonly string[] | undefined) => {
    const key = sessionKey?.trim();
    if (!key) {
      return;
    }
    if (projectKeys) {
      trackRecent(sessionProjects, key, [...projectKeys], MAX_TRACKED_SESSIONS);
    } else {
      sessionProjects.delete(key);
    }
  };
  const latestSessionProjects = (sessionKey: string | undefined): readonly string[] | undefined => {
    const key = sessionKey?.trim();
    return key ? sessionProjects.get(key) : undefined;
  };
  const completeRunProjects = (runId: string | undefined): readonly string[] | undefined => {
    if (!runId) {
      return undefined;
    }
    const projectKeys = activeRunProjects.get(runId);
    if (projectKeys === undefined) {
      return completedRunProjects.get(runId);
    }
    activeRunProjects.delete(runId);
    trackRecent(completedRunProjects, runId, projectKeys, MAX_TRACKED_RUNS);
    return projectKeys;
  };
  const clearConfirmedPending = (scopeId: string): boolean => {
    const pending = pendingPositions.get(scopeId);
    if (pending === undefined || (confirmedCursors.get(scopeId) ?? -1) < pending) {
      return false;
    }
    pendingPositions.delete(scopeId);
    return true;
  };
  const reportDeadline = (
    event: string,
    lifecycleEvent: string,
    positions: Iterable<readonly [string, number]>,
  ) => {
    for (const [scopeId, targetPosition] of positions) {
      emitDiagnostic({
        component: "powercontext.openclaw",
        event,
        outcome: "deadline_exceeded",
        failure_class: "deadline_exceeded",
        host: "openclaw",
        lifecycle_event: lifecycleEvent,
        scope_correlation: scopeCorrelation(scopeId),
        target_position: targetPosition,
      });
    }
  };
  const reportBoundaryDeadline = (queued: QueuedFlush) => {
    if (queued.deadlineReported) return;
    queued.deadlineReported = true;
    try {
      queued.onDeadline?.();
    } catch {
      // Diagnostics are best effort and must not affect the host boundary.
    }
  };
  const drainFlushQueue = async () => {
    if (state.flushQueueRunning) return;
    state.flushQueueRunning = true;
    try {
      while (closingFlushQueue.length || normalFlushQueue.length) {
        const queued = closingFlushQueue.shift() ?? normalFlushQueue.shift()!;
        if (queued.signal?.aborted) {
          reportBoundaryDeadline(queued);
          queued.resolve();
          continue;
        }
        try {
          await queued.run();
          queued.resolve();
        } catch (error) {
          queued.reject(error);
        }
      }
    } finally {
      state.flushQueueRunning = false;
    }
  };
  const enqueueFlush = (
    task: () => Promise<void>,
    priority: "normal" | "closing" = "normal",
    signal?: AbortSignal,
    onDeadline?: () => void,
  ): Promise<void> => {
    let queued!: QueuedFlush;
    const execution = new Promise<void>((resolve, reject) => {
      queued = {
        run: task,
        resolve,
        reject,
        signal,
        deadlineReported: false,
        onDeadline,
      };
      (priority === "closing" ? closingFlushQueue : normalFlushQueue).push(queued);
    });
    if (!signal) {
      void drainFlushQueue();
      return execution;
    }
    const bounded = new Promise<void>((resolve, reject) => {
      const abort = () => {
        reportBoundaryDeadline(queued);
        resolve();
      };
      if (signal.aborted) {
        abort();
        return;
      }
      signal.addEventListener("abort", abort, { once: true });
      execution.then(
        () => {
          signal.removeEventListener("abort", abort);
          resolve();
        },
        (error) => {
          signal.removeEventListener("abort", abort);
          reject(error);
        },
      );
    });
    void drainFlushQueue();
    return bounded;
  };
  const readAgentId = (agentId: string | undefined): string | undefined => {
    const value = agentId?.trim();
    return value || undefined;
  };
  const rememberScope = (sessionId: string | undefined, scopeId: string) => {
    if (!sessionId) {
      return;
    }
    let scopes = sessionScopes.get(sessionId);
    if (!scopes) {
      scopes = new Set<string>();
      sessionScopes.set(sessionId, scopes);
    }
    scopes.add(scopeId);
    if (scopes.size > MAX_SESSION_SCOPES) {
      const oldest = scopes.values().next().value;
      if (oldest) {
        scopes.delete(oldest);
      }
      safeWarn(
        `memory-powercontext: session scope history exceeded ${MAX_SESSION_SCOPES}; oldest scope was dropped`,
      );
    }
  };
  const resolveScope = async (params: {
    agentId: string;
    sessionId?: string;
    sessionKey?: string;
    activeProjectKeys?: readonly string[];
  }) => {
    const config = deps.getConfig();
    const scopeId = await resolvePowerContextScope(deps.client, config, params);
    rememberScope(params.sessionId, scopeId);
    return scopeId;
  };

  const directory = () => api.runtime.state.resolveStateDir();
  const uploader = createUploader(directory, deps.getConfig, deps.client, (scope, position) => {
    if (position > (confirmedCursors.get(scope) ?? 0)) {
      pendingPositions.set(scope, Math.max(position, pendingPositions.get(scope) ?? 0));
    }
  });
  api.on("gateway_start", () => {
    if (owner(deps.getConfig())) uploader.wake();
  });

  const capture = async (params: {
    agentId: string;
    sessionId?: string;
    sessionKey?: string;
    activeProjectKeys?: readonly string[];
    channel?: string;
    messages: unknown[];
    eventIdentity: string;
    signal?: AbortSignal;
  }, resolvedScopeId?: string): Promise<number | undefined> => {
    const config = deps.getConfig();
    if (
      !config.endpoint ||
      !config.autoCapture ||
      config.capture ||
      !deps.isPrivateSession(params.agentId, params.sessionKey)
    ) {
      return;
    }
    // Check the whole latest user text, because truncation can shorten a credential below a recognizable shape.
    const text = latestUserText(params.messages);
    if (!text || containsSecret(text, serverToken(config))) {
      return;
    }
    const content = captureTranscript(params.messages, config.captureMaxChars);
    if (!content) {
      return;
    }
    const sessionIdentity = opaqueSessionId(params.sessionId, params.sessionKey);
    const sourceId = deterministicSourceId({
      agentId: params.agentId,
      opaqueSessionId: sessionIdentity,
      eventIdentity: params.eventIdentity,
      content,
    });
    const scopeId = resolvedScopeId ?? await resolveScope(params);
    const response = await deps.client.post<unknown>("/v1/sources/content", {
      scope_id: scopeId,
      source_id: sourceId,
      content,
      metadata: {
        origin: "openclaw",
        agent_id: params.agentId,
        ...(sessionIdentity ? { opaque_session_id: sessionIdentity } : {}),
        ...(params.channel ? { channel: params.channel } : {}),
        privacy_class: "private",
      },
    }, params.signal);
    const position = sourcePosition(response);
    const target = Math.max(pendingPositions.get(scopeId) ?? 0, position);
    if ((confirmedCursors.get(scopeId) ?? -1) >= target) {
      pendingPositions.delete(scopeId);
    } else {
      pendingPositions.set(scopeId, target);
    }
    return position;
  };

  const flush = async (
    scopeId: string,
    targetPosition: number,
    budget: FlushCallBudget,
    signal?: AbortSignal,
    onAcknowledged?: () => void,
  ): Promise<CheckpointResult> => {
    let acknowledged = false;
    let observedCursor: number | undefined;
    let failure: unknown;
    while (budget.remaining > 0) {
      budget.remaining -= 1;
      try {
        const response = await deps.client.post<unknown>("/v1/memory/flush", { scope_id: scopeId }, signal);
        if (signal?.aborted) {
          failure = signal.reason;
          break;
        }
        const progress = flushProgress(response);
        observedCursor = Math.max(observedCursor ?? 0, progress.currentCursor);
        confirmedCursors.set(scopeId, Math.max(confirmedCursors.get(scopeId) ?? 0, progress.currentCursor));
        acknowledged ||= progress.currentCursor >= targetPosition;
        if (acknowledged) {
          onAcknowledged?.();
          clearConfirmedPending(scopeId);
        }
        if (acknowledged && !progress.remainingWork) {
          break;
        }
      } catch (error) {
        failure = error;
        break;
      }
    }
    if (acknowledged) {
      return { acknowledged: true, ...(observedCursor === undefined ? {} : { observedCursor }) };
    }
    return {
      acknowledged: false,
      ...(observedCursor === undefined ? {} : { observedCursor }),
      error: failure ?? new Error("PowerContext did not acknowledge the captured Source position"),
    };
  };
  const canExtractMemory = async (signal?: AbortSignal) => {
    const capabilities = await deps.client.get<unknown>("/v1/capabilities", signal);
    if (!isPowerContextCapabilities(capabilities)) {
      throw new Error("PowerContext returned an invalid Capabilities payload");
    }
    if (!capabilities.memory_extraction) {
      safeDebug(
        "memory-powercontext: memory flush deferred because extraction is unavailable; captured sources remain pending",
      );
      return false;
    }
    return true;
  };

  api.on("before_prompt_build", async (event, ctx) => {
    rememberRunProjects(ctx.runId, ctx.activeProjectKeys);
    rememberSessionProjects(ctx.sessionKey, ctx.activeProjectKeys);
    const config = deps.getConfig();
    const agentId = readAgentId(ctx.agentId);
    const intent = owner(config);
    rememberMode(state.intent, ctx.sessionKey, !!config.capture);
    if (
      !config.endpoint ||
      (!config.autoRecall && !intent) ||
      !agentId ||
      !deps.isPrivateSession(agentId, ctx.sessionKey)
    ) {
      return undefined;
    }
    const query = intent ? event.prompt?.trim() : latestUserText(event.messages, event.prompt);
    if (!query) {
      return undefined;
    }
    let guidance: { appendSystemContext: string } | undefined;
    let scopeId: string | undefined;
    try {
      scopeId = await resolveScope({
        agentId,
        sessionId: ctx.sessionId,
        sessionKey: ctx.sessionKey,
        activeProjectKeys: ctx.activeProjectKeys,
      });
      if (intent && intent === owner(deps.getConfig()) && beginIntent(state.intent, ctx, config, event.prompt, scopeId)) {
        guidance = { appendSystemContext: INTENT_GUIDANCE };
      }
      if (!config.autoRecall) return guidance;
      const prepared = await deps.client.post<unknown>("/v1/context/prepare", {
        scope_id: scopeId,
        query: boundedRecallQuery(scrubSecrets(query, serverToken(config))),
        max_bytes: config.prepareMaxBytes,
        ...(config.contextAssembly !== undefined ? { assembly: config.contextAssembly } : {}),
      });
      if (!isPreparedContext(prepared, config.contextAssembly !== undefined ? config.prepareMaxBytes : undefined)) {
        throw new Error("PowerContext returned an invalid PreparedContext payload");
      }
      if (prepared.status !== "ready" || !prepared.content) {
        return guidance;
      }
      if (config.contextAssembly !== undefined) {
        return { ...guidance, prependContext: prepared.content };
      }
      const content = escapePowerContextBoundary(
        truncateUtf8(prepared.content, config.prepareMaxBytes),
      );
      return {
        ...guidance,
        prependContext: [
          "<powercontext_memory>",
          content,
          "</powercontext_memory>",
        ].join("\n"),
      };
    } catch (error) {
      reportFailure("context_prepare", error);
      if (intent && intent === owner(deps.getConfig()) && !scopeId &&
          beginIntent(state.intent, ctx, config, event.prompt, undefined, error)) {
        return { appendSystemContext: INTENT_GUIDANCE };
      }
      return guidance;
    }
  });

  api.on("after_tool_call", (event, ctx) => {
    const config = deps.getConfig();
    if (config.capture && ctx.agentId && deps.isPrivateSession(ctx.agentId, ctx.sessionKey)) {
      observeIntent(state.intent, ctx, config, event);
    }
  });

  api.on("agent_end", async (event, ctx) => {
    const runProjects = completeRunProjects(ctx.runId ?? event.runId);
    const agentId = readAgentId(ctx.agentId);
    const config = deps.getConfig();
    const run = { ...ctx, runId: ctx.runId ?? event.runId, activeProjectKeys: ctx.activeProjectKeys ?? runProjects };
    if (config.capture || intentBoundary(state.intent, run)) {
      try {
        const success = event.success && !!agentId && deps.isPrivateSession(agentId, ctx.sessionKey) &&
          !(ctx.runId && event.runId && ctx.runId !== event.runId);
        finishIntent(state.intent, run, config, success, event.messages, directory);
        if (owner(config)) uploader.wake();
      } catch (error) {
        reportFailure("capture_source", error);
      }
      return;
    }
    if (!event.success || !agentId) {
      return;
    }
    try {
      await capture({
        agentId,
        sessionId: ctx.sessionId,
        sessionKey: ctx.sessionKey,
        activeProjectKeys: ctx.activeProjectKeys ?? runProjects,
        channel: ctx.channel ?? ctx.messageProvider,
        messages: event.messages,
        eventIdentity: lifecycleEventIdentity(event.messages, { runId: event.runId }),
      });
    } catch (error) {
      reportFailure("capture_source", error);
    }
  });

  api.on("before_compaction", async (event, ctx) => {
    // The built-in runner's in-session auto-compaction supplies only the session key.
    const agentId = readAgentId(ctx.agentId) ?? agentIdFromSessionKey(ctx.sessionKey);
    if (!agentId || !deps.isPrivateSession(agentId, ctx.sessionKey)) {
      return;
    }
    // No OpenClaw compaction path reports active projects; resolve with those of the session's most recent prompt.
    const activeProjectKeys = ctx.activeProjectKeys ?? latestSessionProjects(ctx.sessionKey);
    let scopeId: string;
    try {
      scopeId = await resolveScope({
        agentId,
        sessionId: ctx.sessionId,
        sessionKey: ctx.sessionKey,
        activeProjectKeys,
      });
    } catch (error) {
      reportFailure("scope_binding", error);
      return;
    }
    let capturedPosition: number | undefined;
    if (!deps.getConfig().capture && !intentBoundary(state.intent, ctx) && event.messages?.length) {
      try {
        capturedPosition = await capture({
          agentId,
          sessionId: ctx.sessionId,
          sessionKey: ctx.sessionKey,
          activeProjectKeys,
          channel: ctx.channel ?? ctx.messageProvider,
          messages: event.messages,
          eventIdentity: lifecycleEventIdentity(event.messages, {
            messageCount: event.messageCount,
            compactingCount: event.compactingCount,
          }),
        }, scopeId);
      } catch (error) {
        reportFailure("capture_source", error, {
          host: "openclaw",
          lifecycle_event: "before_compaction",
          scope_correlation: scopeCorrelation(scopeId),
        });
      }
    }
    const targetPosition = capturedPosition ?? pendingPositions.get(scopeId);
    if (targetPosition === undefined) {
      return;
    }
    const signal = createClosingSignal();
    let targetAcknowledged = (confirmedCursors.get(scopeId) ?? -1) >= targetPosition;
    await enqueueFlush(async () => {
      const budget = { remaining: deps.getConfig().flushMaxCalls };
      if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
        targetAcknowledged = true;
        clearConfirmedPending(scopeId);
        return;
      }
      const currentTarget = pendingPositions.get(scopeId);
      if (currentTarget === undefined) {
        targetAcknowledged = (confirmedCursors.get(scopeId) ?? -1) >= targetPosition;
        return;
      }
      try {
        if (await canExtractMemory(signal)) {
          const result = await flush(scopeId, targetPosition, budget, signal, () => {
            targetAcknowledged = true;
          });
          if (!result.acknowledged && !signal.aborted) {
            reportFailure("pre_compaction_checkpoint", result.error, {
              host: "openclaw",
              lifecycle_event: "before_compaction",
              scope_correlation: scopeCorrelation(scopeId),
              target_position: targetPosition,
              ...(result.observedCursor === undefined ? {} : { observed_cursor: result.observedCursor }),
            });
          }
        } else {
          emitDiagnostic({
            component: "powercontext.openclaw",
            event: "pre_compaction_checkpoint",
            outcome: "extraction_unavailable",
            failure_class: "extraction_unavailable",
            host: "openclaw",
            lifecycle_event: "before_compaction",
            scope_correlation: scopeCorrelation(scopeId),
            target_position: targetPosition,
          });
        }
      } catch (error) {
        if (!signal.aborted) {
          reportFailure("pre_compaction_checkpoint", error, {
            host: "openclaw",
            lifecycle_event: "before_compaction",
            scope_correlation: scopeCorrelation(scopeId),
            target_position: targetPosition,
          });
        }
      }
    }, "normal", signal, () => {
      if (!targetAcknowledged && (confirmedCursors.get(scopeId) ?? -1) < targetPosition) {
        reportDeadline(
          "pre_compaction_checkpoint",
          "before_compaction",
          [[scopeId, targetPosition]],
        );
      }
    });
  });

  api.on("session_end", async (event, ctx) => {
    rememberMode(state.intent, ctx.sessionKey ?? event.sessionKey, false);
    for (const [id, turn] of state.intent.turns) {
      if (turn.sessionId === event.sessionId) state.intent.turns.delete(id);
    }
    const agentId = readAgentId(ctx.agentId);
    const sessionKey = ctx.sessionKey ?? event.sessionKey;
    if (!agentId || !deps.isPrivateSession(agentId, sessionKey)) {
      return;
    }
    const observedScopes = sessionScopes.get(event.sessionId);
    sessionScopes.delete(event.sessionId);
    const scopes = observedScopes?.size ? [...observedScopes] : [];
    const targets = new Map(
      scopes.flatMap((scopeId) => {
        const target = pendingPositions.get(scopeId);
        return target === undefined ? [] : [[scopeId, target] as const];
      }),
    );
    const acknowledgedTargets = new Set<string>();
    for (const [scopeId, targetPosition] of targets) {
      if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
        acknowledgedTargets.add(scopeId);
      }
    }
    const signal = createClosingSignal();
    await enqueueFlush(async () => {
      const budget = { remaining: deps.getConfig().flushMaxCalls };
      for (const [scopeId, targetPosition] of targets) {
        if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
          acknowledgedTargets.add(scopeId);
        }
        clearConfirmedPending(scopeId);
      }
      const pendingScopes = [...targets.keys()].filter((scopeId) => (
        pendingPositions.has(scopeId)
        && (confirmedCursors.get(scopeId) ?? -1) < targets.get(scopeId)!
      ));
      if (!pendingScopes.length) {
        return;
      }
      try {
        if (!(await canExtractMemory(signal))) {
          return;
        }
        for (const scopeId of pendingScopes) {
          if (budget.remaining === 0) {
            break;
          }
          const targetPosition = targets.get(scopeId)!;
          if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
            acknowledgedTargets.add(scopeId);
            clearConfirmedPending(scopeId);
            continue;
          }
          if (!pendingPositions.has(scopeId)) {
            acknowledgedTargets.add(scopeId);
            continue;
          }
          const result = await flush(scopeId, targetPosition, budget, signal, () => {
            acknowledgedTargets.add(scopeId);
          });
          if (!result.acknowledged && !signal.aborted) {
            reportFailure("session_end_flush", result.error, {
              host: "openclaw",
              lifecycle_event: "session_end",
              scope_correlation: scopeCorrelation(scopeId),
              target_position: targetPosition,
              ...(result.observedCursor === undefined ? {} : { observed_cursor: result.observedCursor }),
            });
          }
        }
      } catch (error) {
        if (!signal.aborted) {
          reportFailure("session_end_flush", error, {
            host: "openclaw",
            lifecycle_event: "session_end",
          });
        }
      }
    }, "closing", signal, () => {
      reportDeadline(
        "session_end_flush",
        "session_end",
        [...targets].filter(([scopeId, targetPosition]) => (
          !acknowledgedTargets.has(scopeId)
          && (confirmedCursors.get(scopeId) ?? -1) < targetPosition
        )),
      );
    });
  });

  api.on("gateway_stop", async () => {
    uploader.stop();
    state.intent.turns.clear();
    state.intent.bindings.clear();
    state.intent.protectedSessions.clear();
    const targets = new Map(pendingPositions);
    const acknowledgedTargets = new Set<string>();
    for (const [scopeId, targetPosition] of targets) {
      if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
        acknowledgedTargets.add(scopeId);
      }
    }
    const signal = createClosingSignal();
    await enqueueFlush(async () => {
      const budget = { remaining: deps.getConfig().flushMaxCalls };
      if (!pendingPositions.size) {
        return;
      }
      try {
        if (!(await canExtractMemory(signal))) {
          return;
        }
        for (const [scopeId, targetPosition] of targets) {
          if (budget.remaining === 0) break;
          if ((confirmedCursors.get(scopeId) ?? -1) >= targetPosition) {
            acknowledgedTargets.add(scopeId);
            clearConfirmedPending(scopeId);
            continue;
          }
          if (!pendingPositions.has(scopeId)) {
            acknowledgedTargets.add(scopeId);
            continue;
          }
          const result = await flush(scopeId, targetPosition, budget, signal, () => {
            acknowledgedTargets.add(scopeId);
          });
          if (!result.acknowledged && !signal.aborted) {
            reportFailure("shutdown_flush", result.error, {
              host: "openclaw",
              lifecycle_event: "gateway_stop",
              scope_correlation: scopeCorrelation(scopeId),
              target_position: targetPosition,
              ...(result.observedCursor === undefined ? {} : { observed_cursor: result.observedCursor }),
            });
          }
        }
      } catch (error) {
        if (!signal.aborted) {
          reportFailure("shutdown_flush", error, {
            host: "openclaw",
            lifecycle_event: "gateway_stop",
          });
        }
      }
    }, "closing", signal, () => {
      reportDeadline(
        "shutdown_flush",
        "gateway_stop",
        [...targets].filter(([scopeId, targetPosition]) => (
          !acknowledgedTargets.has(scopeId)
          && (confirmedCursors.get(scopeId) ?? -1) < targetPosition
        )),
      );
    });
  });
}
