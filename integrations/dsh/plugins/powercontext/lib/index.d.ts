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

import { Context } from "@deepseek-ai/cordis";

//#region src/gateway-route.d.ts

interface GatewayRouteConfig {
  /** Gateway API root, for example `http://127.0.0.1:8787/gateway/v1`. */
  baseUrl: string;
  api?: 'openai-responses' | 'openai-completions';
  /** Name of the credential DSH sends as the bearer token; never the key itself. Omit for a gateway without a key. */
  apiKeyEnv?: string;
  /**
   * Models the route offers. A model without limits gets DSH's generic defaults, which can exceed what the model
   * accepts, so give `maxTokens` and `contextWindow` for models whose limits are known.
   */
  models: ReadonlyArray<GatewayModel>;
}
interface GatewayModel {
  id: string;
  contextWindow?: number;
  maxTokens?: number;
}
//#endregion
//#region src/config.d.ts
type PromptRecallMode = 'every-turn' | 'once';
interface PluginConfig {
  contextAssembly?: Record<string, unknown>;
  baseUrl?: string;
  allowInsecureHttp?: boolean;
  authorization?: string;
  scopeId?: string;
  timeoutMs?: number;
  requestTimeoutMs?: number;
  maxBytes?: number;
  /** Prepare and inject context before each model step; turn off when a gateway does this. */
  promptRecall?: boolean;
  /** Control recall frequency when promptRecall is enabled: 'every-turn' (default) or 'once' (first turn per session). */
  promptRecallMode?: PromptRecallMode;
  capturePrompts?: boolean;
  flushOnCapture?: boolean;
  flushMaxCalls?: number;
  /** Explicit owner assertion for an otherwise unverified local Web host. */
  ownerLocal?: boolean;
  updateChannel?: 'stable' | 'preview';
  updateHold?: boolean;
  /** Offer the PowerContext gateway as a model route; its sessions leave recall, capture and tools to the gateway. */
  gateway?: GatewayRouteConfig;
}
//#endregion
//#region src/trace-context.d.ts
/** Optional propagation from a trusted, in-process companion. Never accept arbitrary headers or baggage. */
interface TraceContext {
  traceparent: string;
}
//#endregion
//#region src/companion-memory.d.ts
declare const COMPANION_MEMORY_SERVICE = "powercontextCompanionMemory";
declare const COMPANION_MEMORY_PROTOCOL = "powercontext.companion-memory.v1";
interface CompanionMemoryRequest {
  sessionId: string;
  /** Omit to inspect the binding without retrieving memory. */
  query?: string;
  maxBytes?: number;
  signal?: AbortSignal;
  /** Optional W3C v00 parent for this recall; never grants access or changes Scope binding. */
  traceContext?: TraceContext;
}
type CompanionMemoryResult = {
  status: 'connected' | 'ready' | 'empty';
  /** Opaque connection + workspace + Scope identity; safe for local history partitioning. */
  bindingId: string;
  scopeId: string;
  workspace: string;
  content?: string;
} | {
  status: 'unavailable';
  reason: 'session-required' | 'workspace-unavailable' | 'scope-unavailable' | 'connection-unavailable';
};
interface CompanionMemoryService {
  readonly protocol: typeof COMPANION_MEMORY_PROTOCOL;
  prepare(request: CompanionMemoryRequest): Promise<CompanionMemoryResult>;
}
//#endregion
//#region src/index.d.ts
declare const name = "powercontext-dsh";
declare const inject: string[];
interface Config extends PluginConfig {}
declare const Config: {
  '~standard': {
    version: 1;
    vendor: string;
    validate(value: unknown): {
      value: PluginConfig;
      issues?: undefined;
    } | {
      issues: {
        message: string;
      }[];
      value?: undefined;
    };
  };
};
declare function apply(ctx: Context, config: Config): Promise<void>;
//#endregion
export { COMPANION_MEMORY_PROTOCOL, COMPANION_MEMORY_SERVICE, type CompanionMemoryRequest, type CompanionMemoryResult, type CompanionMemoryService, Config, apply, inject, name };
