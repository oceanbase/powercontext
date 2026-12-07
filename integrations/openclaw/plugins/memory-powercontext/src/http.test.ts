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
import type { IncomingMessage, ServerResponse } from "node:http";
import { createServer as createHttpsServer } from "node:https";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { resolvePowerContextConfig } from "./config.js";
import { createPowerContextClient } from "./http.js";

const loopbackCaFile = fileURLToPath(
  new URL("../../../../../tests/fixtures/loopback_test_ca.pem", import.meta.url),
);
const localhostOnlyCaFile = fileURLToPath(
  new URL("../../../../../tests/fixtures/loopback_localhost_test_ca.pem", import.meta.url),
);

function serverCredentials(caFile: string): { cert: string; key: string } {
  const pem = readFileSync(caFile, "utf8");
  const match = /-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----/.exec(pem);
  if (!match) throw new Error(`test CA fixture ${caFile} has no private key`);
  return { cert: pem.slice(0, match.index).trim(), key: pem.slice(match.index).trim() };
}

async function startLoopbackServer(
  caFile: string,
  handler: (request: IncomingMessage, response: ServerResponse) => void,
): Promise<{ port: number; close: () => Promise<void> }> {
  const server = createHttpsServer(serverCredentials(caFile), handler);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("loopback HTTPS server did not bind a port");
  return {
    port: address.port,
    close: () => new Promise<void>((resolve, reject) => {
      server.close((error) => (error ? reject(error) : resolve()));
    }),
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("PowerContext HTTP errors", () => {
  it("rejects non-boolean consent from direct JavaScript callers", async () => {
    const config = resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" });
    config.endpoint = "http://powercontext.test";
    config.allowInsecureHttp = "false" as unknown as boolean;
    const fetchMock = vi.fn(async () => new Response("{}"));
    vi.stubGlobal("fetch", fetchMock);
    await expect(createPowerContextClient(() => config).get("/v1/scopes")).rejects.toThrow(/boolean/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not follow redirects even with explicit HTTP consent", async () => {
    const fetchMock = vi.fn(async (_url, init) => {
      expect(init.redirect).toBe("manual");
      return new Response("", { status: 302, headers: { location: "http://another.test" } });
    });
    vi.stubGlobal("fetch", fetchMock);
    const config = resolvePowerContextConfig(undefined, {
      endpoint: "http://powercontext.test", allowInsecureHttp: true,
    });
    await expect(createPowerContextClient(() => config).get("/v1/scopes")).rejects.toMatchObject({
      status: 302,
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("forwards the configured bearer token and preserves Access denial details", async () => {
    const tokenEnv = "POWERCONTEXT_OPENCLAW_TEST_TOKEN";
    process.env[tokenEnv] = "integration-token";
    try {
      vi.stubGlobal(
        "fetch",
        vi.fn(async (_url, init) => {
          expect(new Headers(init?.headers).get("authorization")).toBe("Bearer integration-token");
          return new Response(
            JSON.stringify({ error: { code: "access_denied", message: "scope access denied" } }),
            { status: 403, headers: { "content-type": "application/json" } },
          );
        }),
      );
      const config = resolvePowerContextConfig(undefined, {
        endpoint: "https://powercontext.test",
        tokenEnv,
      });
      const client = createPowerContextClient(() => config);

      await expect(client.get("/v1/scopes/scope%3Afeature")).rejects.toMatchObject({
        path: "/v1/scopes/scope%3Afeature",
        status: 403,
        code: "access_denied",
      });
    } finally {
      delete process.env[tokenEnv];
    }
  });

  it("preserves the structured error code from an actual endpoint response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(
        JSON.stringify({ error: { code: "source_conflict", message: "source already exists" } }),
        { status: 409, headers: { "content-type": "application/json" } },
      )),
    );
    const config = resolvePowerContextConfig(undefined, { endpoint: "https://powercontext.test" });
    const client = createPowerContextClient(() => config);

    await expect(client.post("/v1/sources/content", {})).rejects.toMatchObject({
      path: "/v1/sources/content",
      status: 409,
      code: "source_conflict",
    });
  });
});

describe("PowerContext HTTPS CA trust", () => {
  it("trusts the configured CA file only for its own PowerContext requests", async () => {
    const tokenEnv = "POWERCONTEXT_OPENCLAW_CA_TEST_TOKEN";
    process.env[tokenEnv] = "integration-token";
    let authorization: string | undefined;
    const { port, close } = await startLoopbackServer(loopbackCaFile, (request, response) => {
      authorization = request.headers.authorization;
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ items: [] }));
    });
    try {
      const endpoint = `https://127.0.0.1:${port}`;
      const trusted = resolvePowerContextConfig(undefined, {
        endpoint,
        caFile: loopbackCaFile,
        tokenEnv,
      });
      await expect(createPowerContextClient(() => trusted).get("/v1/scopes")).resolves.toEqual({ items: [] });
      expect(authorization).toBe("Bearer integration-token");

      const defaultTrust = resolvePowerContextConfig(undefined, { endpoint, tokenEnv });
      await expect(createPowerContextClient(() => defaultTrust).get("/v1/scopes"))
        .rejects.toThrow(/fetch failed/i);
    } finally {
      delete process.env[tokenEnv];
      await close();
    }
  });

  it("rejects a certificate that the configured CA did not sign", async () => {
    const { port, close } = await startLoopbackServer(loopbackCaFile, (_request, response) => {
      response.writeHead(200, { "content-type": "application/json" });
      response.end("{}");
    });
    try {
      const config = resolvePowerContextConfig(undefined, {
        endpoint: `https://127.0.0.1:${port}`,
        caFile: localhostOnlyCaFile,
      });
      await expect(createPowerContextClient(() => config).get("/v1/scopes"))
        .rejects.toThrow(/certificate/i);
    } finally {
      await close();
    }
  });

  it("rejects a trusted certificate whose hostname does not match the endpoint", async () => {
    const { port, close } = await startLoopbackServer(localhostOnlyCaFile, (_request, response) => {
      response.writeHead(200, { "content-type": "application/json" });
      response.end("{}");
    });
    try {
      const config = resolvePowerContextConfig(undefined, {
        endpoint: `https://127.0.0.1:${port}`,
        caFile: localhostOnlyCaFile,
      });
      await expect(createPowerContextClient(() => config).get("/v1/scopes"))
        .rejects.toThrow(/does not match certificate's altnames/i);
    } finally {
      await close();
    }
  });

  it("reports an unreadable CA file instead of falling back to default trust", async () => {
    const config = resolvePowerContextConfig(undefined, {
      endpoint: "https://powercontext.test",
      caFile: join(tmpdir(), "powercontext-missing-ca.pem"),
    });

    await expect(createPowerContextClient(() => config).get("/v1/scopes"))
      .rejects.toThrow(/unable to read PowerContext CA file .*powercontext-missing-ca\.pem/);
  });

  it("keeps redirects manual while using the configured CA", async () => {
    let requests = 0;
    const { port, close } = await startLoopbackServer(loopbackCaFile, (_request, response) => {
      requests += 1;
      response.writeHead(302, { location: "https://another.test" });
      response.end();
    });
    try {
      const config = resolvePowerContextConfig(undefined, {
        endpoint: `https://127.0.0.1:${port}`,
        caFile: loopbackCaFile,
      });
      await expect(createPowerContextClient(() => config).get("/v1/scopes"))
        .rejects.toMatchObject({ status: 302 });
      expect(requests).toBe(1);
    } finally {
      await close();
    }
  });
});
