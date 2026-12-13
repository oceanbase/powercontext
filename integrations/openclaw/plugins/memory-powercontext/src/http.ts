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


import { readFileSync } from "node:fs";
import { request as httpsRequest } from "node:https";
import { isIP } from "node:net";
import { addAbortSignal, Readable } from "node:stream";
import * as tls from "node:tls";
import type { PowerContextConfig } from "./config.js";
import { normalizeServerUrl } from "./transport.js";

export class PowerContextRequestError extends Error {
  readonly status?: number;
  readonly path: string;
  readonly code?: string;

  constructor(path: string, message: string, status?: number, code?: string) {
    super(message);
    this.name = "PowerContextRequestError";
    this.path = path;
    this.status = status;
    this.code = code;
  }
}

export type PowerContextClient = ReturnType<typeof createPowerContextClient>;

const UNKNOWN_CA_ERRORS = new Set([
  "CERT_UNTRUSTED",
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "SELF_SIGNED_CERT_IN_CHAIN",
  "UNABLE_TO_GET_ISSUER_CERT",
  "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
]);

async function connectWithLegacyTrust(url: string, ca: Buffer, signal: AbortSignal): Promise<tls.TLSSocket> {
  const target = new URL(url);
  const host = target.hostname.replace(/^\[|\]$/g, "");
  function connect(ca?: Buffer): Promise<tls.TLSSocket> {
    return new Promise((resolve, reject) => {
      const socket = tls.connect({
        host,
        port: Number(target.port || 443),
        servername: isIP(host) ? undefined : host,
        rejectUnauthorized: true,
        ca,
      });
      socket.once("error", reject);
      socket.once("secureConnect", () => {
        socket.removeListener("error", reject);
        resolve(socket);
      });
      addAbortSignal(signal, socket);
    });
  }

  // Older Node versions can't enumerate their effective defaults. Try the private
  // bundle only for a trust-chain failure. Both handshakes precede any HTTP bytes.
  try {
    return await connect();
  } catch (error) {
    if (!UNKNOWN_CA_ERRORS.has((error as NodeJS.ErrnoException).code ?? "")) throw error;
    return connect(ca);
  }
}

// Send one HTTPS request that trusts the configured CA bundle in addition to the Node.js default roots.
// Trust stays scoped to this request: nothing touches the process trust store, other clients, or plain HTTP.
// Like fetch with `redirect: "manual"`, redirects come back as responses and are never followed.
async function requestWithCa(
  url: string,
  method: string,
  headers: Record<string, string>,
  body: string | undefined,
  signal: AbortSignal,
  ca: Buffer,
): Promise<Response> {
  const tlsOptions = typeof tls.getCACertificates === "function"
    ? { ca: [ca, ...tls.getCACertificates("default")], agent: false as const }
    : await connectWithLegacyTrust(url, ca, signal).then((socket) => ({ createConnection: () => socket }));
  return new Promise((resolve, reject) => {
    const requestHeaders: Record<string, string> = { "accept-encoding": "identity", ...headers };
    if (body !== undefined) requestHeaders["content-length"] = String(Buffer.byteLength(body));
    const outgoing = httpsRequest(url, {
      method,
      headers: requestHeaders,
      ...tlsOptions,
      rejectUnauthorized: true,
      signal,
    }, (incoming) => {
      try {
        const responseHeaders = new Headers();
        for (const [name, value] of Object.entries(incoming.headers)) {
          if (Array.isArray(value)) {
            for (const item of value) responseHeaders.append(name, item);
          } else if (value !== undefined) {
            responseHeaders.set(name, value);
          }
        }
        const status = incoming.statusCode ?? 0;
        const hasBody = ![204, 205, 304].includes(status);
        if (!hasBody) incoming.resume();
        // Node's stream/web and DOM declarations differ, but Response uses this stream at runtime.
        const stream = hasBody ? Readable.toWeb(incoming) as unknown as ReadableStream<Uint8Array> : null;
        resolve(new Response(stream, {
          status,
          statusText: incoming.statusMessage,
          headers: responseHeaders,
        }));
      } catch (error) {
        incoming.destroy();
        reject(error);
      }
    });
    outgoing.on("error", reject);
    if (body !== undefined) outgoing.write(body);
    outgoing.end();
  });
}

export function createPowerContextClient(getConfig: () => PowerContextConfig) {
  async function request<T>(
    method: "GET" | "POST" | "PUT",
    path: string,
    body?: Record<string, unknown>,
    signal?: AbortSignal,
    extraHeaders?: Record<string, string>,
  ): Promise<{ data: T; etag: string | null }> {
    const config = getConfig();
    if (!config.endpoint) {
      throw new PowerContextRequestError(path, "PowerContext endpoint is not configured");
    }
    const endpoint = normalizeServerUrl(config.endpoint, config.allowInsecureHttp);
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener("abort", abort, { once: true });
    if (signal?.aborted) {
      controller.abort();
    }
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, config.timeoutMs);
    try {
      const token = process.env[config.tokenEnv];
      const headers: Record<string, string> = { "content-type": "application/json", ...extraHeaders };
      if (token) {
        headers.authorization = `Bearer ${token}`;
      }
      let ca: Buffer | undefined;
      if (config.caFile && endpoint.startsWith("https:")) {
        try {
          ca = readFileSync(config.caFile);
        } catch (error) {
          const reason = error instanceof Error ? error.message : String(error);
          throw new PowerContextRequestError(path, `unable to read PowerContext CA file ${config.caFile}: ${reason}`);
        }
      }
      let response: Response;
      try {
        const serializedBody = body ? JSON.stringify(body) : undefined;
        response = ca
          ? await requestWithCa(`${endpoint}${path}`, method, headers, serializedBody, controller.signal, ca)
          : await fetch(`${endpoint}${path}`, {
            method,
            redirect: "manual",
            headers,
            ...(serializedBody ? { body: serializedBody } : {}),
            signal: controller.signal,
          });
      } catch (error) {
        const reason = timedOut
          ? `request timed out after ${config.timeoutMs}ms`
          : signal?.aborted
            ? "request aborted"
            : String(error);
        throw new PowerContextRequestError(path, reason);
      }
      const raw = await response.text();
      let payload: unknown = {};
      if (raw.trim()) {
        try {
          payload = JSON.parse(raw);
        } catch {
          payload = { raw };
        }
      }
      if (!response.ok) {
        const record = typeof payload === "object" && payload !== null ? payload : undefined;
        const error =
          record && "error" in record && typeof record.error === "object" && record.error !== null
            ? record.error
            : undefined;
        const detail =
          error && "message" in error && typeof error.message === "string"
            ? error.message
            : record && "detail" in record && typeof record.detail === "string"
              ? record.detail
              : `HTTP ${response.status}`;
        const code =
          error && "code" in error && typeof error.code === "string"
            ? error.code
            : undefined;
        throw new PowerContextRequestError(path, detail, response.status, code);
      }
      return { data: payload as T, etag: response.headers.get("etag") };
    } catch (error) {
      if (error instanceof PowerContextRequestError) {
        throw error;
      }
      throw new PowerContextRequestError(path, String(error));
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
    }
  }

  return {
    getResponse<T>(path: string, signal?: AbortSignal) {
      return request<T>("GET", path, undefined, signal);
    },
    put<T>(path: string, body: Record<string, unknown>, ifMatch: string, signal?: AbortSignal) {
      return request<T>("PUT", path, body, signal, { "If-Match": ifMatch }).then((result) => result.data);
    },
    get<T>(path: string, signal?: AbortSignal) {
      return request<T>("GET", path, undefined, signal).then((result) => result.data);
    },
    post<T>(path: string, body: Record<string, unknown>, signal?: AbortSignal) {
      return request<T>("POST", path, body, signal).then((result) => result.data);
    },
  };
}
