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
import { TuiPlugin, TuiPluginModule } from "@opencode-ai/plugin/tui";

//#region src/request-construction.d.ts
type FetchFn = (input: string, init: RequestInit) => Promise<Response>;
//#endregion
//#region src/client.d.ts
type JsonObject = Record<string, unknown>;
type ClientSuccess = {
  kind: 'json';
  value: unknown;
  status: number;
  requestId: string | undefined;
  etag?: string;
};
interface ClientOptions {
  baseUrl: string;
  allowInsecureHttp?: boolean;
  authorization?: string;
  requestTimeoutMs: number;
  fetch?: FetchFn;
}
declare class PowerContextClient {
  private readonly options;
  private readonly fetchImpl;
  constructor(options: ClientOptions);
  request(id: string, payload?: JsonObject, signal?: AbortSignal): Promise<ClientSuccess>;
  private url;
  private init;
}
//#endregion
//#region src/config.d.ts
interface ResolvedConfig {
  contextAssembly?: Record<string, unknown>;
  baseUrl: string;
  allowInsecureHttp: boolean;
  scopeId: string | undefined;
  authorization: string | undefined;
  promptRecall: boolean;
  /** The OpenCode provider that routes model requests through the gateway; only it receives the Scope header. */
  gatewayProvider: string | undefined;
  capturePrompts: boolean;
  requestTimeoutMs: number;
  /** Generation calls run a Server-side model and need a longer bound than ordinary operations. */
  generationTimeoutMs: number;
  httpBudgetMs: number;
  maxBytes: number;
  flushOnCapture: boolean;
  flushMaxCalls: number;
}
//#endregion
//#region src/commands.d.ts
interface PcCommandRuntime {
  client: PowerContextClient;
  config: ResolvedConfig;
}
//#endregion
//#region src/opencode-v2.d.ts

type TuiContext = {
  readonly location?: {
    directory?: string;
  };
  readonly theme: {
    success: unknown;
    error: unknown;
    textMuted: unknown;
  };
  readonly data: {
    session: {
      get(sessionID: string): {
        location?: {
          directory?: string;
        };
      } | undefined;
    };
  };
  readonly keymap: {
    layer(factory: () => {
      mode?: string;
      commands: Array<{
        id: string;
        title: string;
        group?: string;
        palette?: true;
        slash?: {
          name: string;
          aliases?: string[];
        };
        run: () => void;
      }>;
    }): void;
  };
  readonly ui: {
    readonly dialog: {
      alert(options: {
        title: string;
        message: string;
      }): Promise<void>;
      prompt(options: {
        title: string;
        placeholder?: string;
      }): Promise<string | undefined>;
    };
    readonly toast: {
      show(options: {
        title?: string;
        message: string;
        variant?: 'info' | 'success' | 'warning' | 'error';
      }): void;
    };
    readonly router: {
      current(): {
        type: string;
        sessionID?: string;
      };
    };
    readonly slot: (claim: {
      append: 'prompt.footer.status';
      render: (input: {
        sessionID?: string;
      }) => unknown;
    }) => () => void;
  };
};
//#endregion
//#region src/tui.d.ts
type StatuslineState = {
  connected: boolean;
  label: string;
  todayReduction?: number;
  monthReduction?: number;
};
declare function formatPowerContextStatus(today: unknown, month: unknown): string;
type FailureOutcome = 'authentication_failed' | 'version_mismatch' | 'server_unavailable' | 'invalid_response';
declare function failureLabel(outcome: FailureOutcome): string;
declare function withTimeout<Value>(promise: Promise<Value>, timeoutMs: number): Promise<Value>;
declare function loadStatuslineStatus(runtime: PcCommandRuntime, sessionID: string, cwd: string | undefined, signal?: AbortSignal): Promise<StatuslineState>;
declare const PowerContextTuiPlugin: TuiPlugin;
declare function PowerContextTuiSetup(context: TuiContext): Promise<(() => void) | void>;
declare const plugin: TuiPluginModule & {
  setup: typeof PowerContextTuiSetup;
};
//#endregion
export { FailureOutcome, PowerContextTuiPlugin, PowerContextTuiSetup, plugin as default, failureLabel, formatPowerContextStatus, loadStatuslineStatus, withTimeout };
