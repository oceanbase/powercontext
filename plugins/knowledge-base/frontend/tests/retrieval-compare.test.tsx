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
import { useState } from "react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ConfigProvider } from "@oceanbase/design";
import zhCN from "@oceanbase/design/es/locale/zh-CN";
import { QueryCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Retrieval } from "../src/pages/Retrieval";
import { Reader } from "../src/pages/Reader";
import { markDocumentChange } from "../src/hooks";
import { isAccessDenied } from "../src/services";
import type { Hit, KB, Location } from "../src/types";

type BridgeOptions = {
  query?: Record<string, unknown>;
  json?: unknown;
  body?: ArrayBuffer;
  contentType?: string;
  scopeId?: string;
  ifMatch?: string;
};

type BridgeResponse = { ok: boolean; status: number; json: unknown };

type Deferred<T> = {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
};

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function ok(json: unknown): BridgeResponse {
  return { ok: true, status: 200, json };
}

function err(status: number, message: string): BridgeResponse {
  return { ok: false, status, json: { error: { message } } };
}

function makeKB(index: number, space = "space-1"): KB {
  return {
    scope_id: `kb-${index}`,
    space_scope_id: space,
    version: 1,
    value: {
      title: `Library ${index}`,
      summary: `Summary ${index}`,
      chunking: { max_chars: 360, overlap: 40 },
      embedding_profile: "test-profile",
    },
  };
}

function makeHit(
  id: string,
  {
    scope_id = "kb-1",
    artifact_id = `doc-${id}`,
    revision = 1,
    chunk_id = `chunk-${id}`,
    text = `Snippet for ${id}`,
    heading_path = [`Heading ${id}`],
    score = 0.4219,
  }: Partial<Hit> & { artifact_id?: string; revision?: number } = {},
): Hit {
  return {
    scope_id,
    document: { artifact_id, revision, scope_id },
    chunk_id,
    text,
    heading_path,
    locator: { line_start: 1, line_end: 2 },
    manually_modified: false,
    score,
  };
}

beforeAll(() => {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
  if (typeof window.ResizeObserver === "undefined") {
    class ResizeObserverMock {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    Object.defineProperty(window, "ResizeObserver", { writable: true, value: ResizeObserverMock });
  }
  // Avoid jsdom's O(N^2) CSS-in-JS cascade recomputation during ARIA role queries while preserving hidden/visibility checks.
  window.getComputedStyle = ((elt: Element) => {
    const htmlEl = elt as HTMLElement;
    const display = htmlEl.hidden ? "none" : htmlEl.style?.display || "block";
    const visibility = htmlEl.style?.visibility || "visible";
    return {
      display,
      visibility,
      getPropertyValue: (prop: string) => {
        if (prop === "display") return display;
        if (prop === "visibility") return visibility;
        return htmlEl.style?.getPropertyValue?.(prop) ?? "";
      },
    } as unknown as CSSStyleDeclaration;
  }) as typeof window.getComputedStyle;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function createClient() {
  const client: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onError(error, query) {
        const scope = query.meta?.documentScope;
        if (typeof scope === "string" && isAccessDenied(error)) {
          markDocumentChange(client, scope);
        }
      },
    }),
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return client;
}

function installBridge({
  request,
  artifacts,
}: {
  request: (method: string, path: string, options?: BridgeOptions) => Promise<BridgeResponse>;
  artifacts?: (method: string, path: string, options?: BridgeOptions) => Promise<BridgeResponse>;
}) {
  const requestSpy = vi.fn(request);
  const artifactsSpy = vi.fn(
    artifacts ??
      (async (_method: string, path: string, options?: BridgeOptions) => {
        const id = path.replace(/^\//, "").split("/")[0];
        if (path.endsWith("/governance")) return ok({ lifecycle_state: "active", state_version: 1 });
        if (path.endsWith("/revisions")) return ok({ items: [{ revision: 1 }], next_cursor: null });
        return ok({
          artifact_id: id,
          revision: 1,
          content: {
            title: `Title ${id}`,
            relative_path: `${id}.md`,
            chunk_count: 1,
            manually_modified: false,
            original_source: null,
          },
          scope_id: options?.scopeId,
        });
      }),
  );
  window.powercontextPluginClient = () => ({
    context: async () => ({ scopeId: null }),
    request: requestSpy,
    artifacts: artifactsSpy,
  });
  return { requestSpy, artifactsSpy };
}

function renderWithProviders(ui: React.ReactElement, client = createClient()) {
  const result = render(
    <ConfigProvider locale={zhCN} card={{ divided: false }} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>{ui}</QueryClientProvider>
    </ConfigProvider>,
  );
  return {
    ...result,
    client,
    rerenderWithProviders: (nextUi: React.ReactElement) =>
      result.rerender(
        <ConfigProvider locale={zhCN} card={{ divided: false }} button={{ autoInsertSpace: false }}>
          <QueryClientProvider client={client}>{nextUi}</QueryClientProvider>
        </ConfigProvider>,
      ),
  };
}

describe("Knowledge Base retrieval side-by-side comparison", () => {
  it("guards blank questions, empty selections, >20 knowledge bases, and never triggers automatically on input", async () => {
    const { requestSpy } = installBridge({
      request: async () => ok({ hits: [] }),
    });
    const libs = Array.from({ length: 21 }, (_, i) => makeKB(i + 1));

    // 1. Blank question -> disabled, zero requests even on typing whitespace
    const { rerenderWithProviders } = renderWithProviders(
      <Retrieval space="space-1" libraries={libs.slice(0, 2)} initialScope="kb-1" onOpen={vi.fn()} />,
    );
    const input = screen.getByLabelText("检索问题");
    const compareBtn = screen.getByRole("button", { name: "对比检索" });
    const singleBtn = screen.getByRole("button", { name: "检索" });

    expect(compareBtn).toHaveProperty("disabled", true);
    fireEvent.change(input, { target: { value: "   " } });
    expect(compareBtn).toHaveProperty("disabled", true);
    fireEvent.click(compareBtn);
    expect(requestSpy).not.toHaveBeenCalled();

    // 2. Typing a valid question does NOT auto-trigger requests
    fireEvent.change(input, { target: { value: "backup check" } });
    expect(compareBtn).toHaveProperty("disabled", false);
    expect(singleBtn).toHaveProperty("disabled", false);
    expect(requestSpy).not.toHaveBeenCalled();

    // 3. Single-mode search continues to work with limit: 10
    fireEvent.click(singleBtn);
    await waitFor(() => expect(requestSpy).toHaveBeenCalledTimes(1));
    expect(requestSpy).toHaveBeenCalledWith("POST", "/retrieve", {
      json: {
        space_scope_id: "space-1",
        scope_ids: ["kb-1"],
        query: "backup check",
        mode: "hybrid",
        limit: 10,
      },
    });

    // 4. Empty library selection -> disabled, zero requests
    cleanup();
    requestSpy.mockClear();
    renderWithProviders(<Retrieval space="space-1" libraries={[]} onOpen={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "backup check" } });
    const emptyCompare = screen.getByRole("button", { name: "对比检索" });
    expect(emptyCompare).toHaveProperty("disabled", true);
    fireEvent.click(emptyCompare);
    expect(requestSpy).not.toHaveBeenCalled();

    // 5. More than 20 selected knowledge bases (21) -> disabled, zero requests
    cleanup();
    requestSpy.mockClear();
    renderWithProviders(<Retrieval space="space-1" libraries={libs} onOpen={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "backup check" } });
    const overLimitCompare = screen.getByRole("button", { name: "对比检索" });
    expect(overLimitCompare).toHaveProperty("disabled", true);
    fireEvent.click(overLimitCompare);
    expect(requestSpy).not.toHaveBeenCalled();
    void rerenderWithProviders;
  });

  it("compares [A, B], [B, C], [B, A] with exact ranks, shared/exclusive labels, and without raw score comparison", async () => {
    const hitA = makeHit("A", { text: "Alpha passage", score: 19.8765 });
    const hitB = makeHit("B", { text: "Beta passage", score: 0.91234 });
    const hitC = makeHit("C", { text: "Gamma passage", score: 0.77777 });

    const { requestSpy } = installBridge({
      request: async (_method, path, options) => {
        if (path === "/retrieve") {
          const payload = options?.json as { mode: string };
          if (payload.mode === "fts") return ok({ hits: [hitA, hitB] });
          if (payload.mode === "vector") return ok({ hits: [hitB, hitC] });
          if (payload.mode === "hybrid") return ok({ hits: [hitB, hitA] });
        }
        return ok({});
      },
      artifacts: async (_method, path) => {
        const titles: Record<string, string> = {
          "/doc-A": "Runbook A",
          "/doc-B": "Runbook B",
          "/doc-C": "Runbook C",
        };
        return ok({
          artifact_id: path.slice(1),
          revision: 1,
          content: {
            title: titles[path] ?? "Doc",
            relative_path: `${path.slice(1)}.md`,
            chunk_count: 1,
            manually_modified: false,
            original_source: null,
          },
        });
      },
    });

    const libs = [makeKB(1), makeKB(2)];
    renderWithProviders(<Retrieval space="space-1" libraries={libs} onOpen={vi.fn()} />);

    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "restart checklist" } });
    expect(requestSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    await waitFor(() => expect(requestSpy).toHaveBeenCalledTimes(3));
    const retrievePayloads = requestSpy.mock.calls.map((call) => call[2]?.json as Record<string, unknown>);
    expect(retrievePayloads.map((p) => p.mode)).toEqual(["fts", "vector", "hybrid"]);
    for (const payload of retrievePayloads) {
      expect(payload).toMatchObject({
        space_scope_id: "space-1",
        scope_ids: ["kb-1", "kb-2"],
        query: "restart checklist",
        limit: 5,
      });
    }

    const ftsCol = screen.getByRole("region", { name: "全文检索" });
    const vectorCol = screen.getByRole("region", { name: "向量检索" });
    const hybridCol = screen.getByRole("region", { name: "混合检索" });

    // Wait for document titles to load
    await waitFor(() => {
      expect(within(ftsCol).getByText("Runbook A")).toBeTruthy();
      expect(within(vectorCol).getByText("Runbook C")).toBeTruthy();
      expect(within(hybridCol).getByText("Runbook B")).toBeTruthy();
    });

    // Verify order in each column
    const ftsCards = ftsCol.querySelectorAll(".compare-hit");
    expect(ftsCards).toHaveLength(2);
    expect(ftsCards[0].textContent).toContain("#1");
    expect(ftsCards[0].textContent).toContain("Runbook A");
    expect(ftsCards[0].textContent).toContain("Alpha passage");
    expect(ftsCards[0].textContent).toContain("两路命中（全文 + 混合）");
    expect(ftsCards[0].textContent).toContain("全文 #1 · 混合 #2");

    expect(ftsCards[1].textContent).toContain("#2");
    expect(ftsCards[1].textContent).toContain("Runbook B");
    expect(ftsCards[1].textContent).toContain("Beta passage");
    expect(ftsCards[1].textContent).toContain("三路命中");
    expect(ftsCards[1].textContent).toContain("全文 #2 · 向量 #1 · 混合 #1");

    const vectorCards = vectorCol.querySelectorAll(".compare-hit");
    expect(vectorCards).toHaveLength(2);
    expect(vectorCards[0].textContent).toContain("#1");
    expect(vectorCards[0].textContent).toContain("Runbook B");
    expect(vectorCards[0].textContent).toContain("三路命中");
    expect(vectorCards[0].textContent).toContain("全文 #2 · 向量 #1 · 混合 #1");

    expect(vectorCards[1].textContent).toContain("#2");
    expect(vectorCards[1].textContent).toContain("Runbook C");
    expect(vectorCards[1].textContent).toContain("Gamma passage");
    expect(vectorCards[1].textContent).toContain("仅向量检索");

    const hybridCards = hybridCol.querySelectorAll(".compare-hit");
    expect(hybridCards).toHaveLength(2);
    expect(hybridCards[0].textContent).toContain("#1");
    expect(hybridCards[0].textContent).toContain("Runbook B");
    expect(hybridCards[0].textContent).toContain("三路命中");

    expect(hybridCards[1].textContent).toContain("#2");
    expect(hybridCards[1].textContent).toContain("Runbook A");
    expect(hybridCards[1].textContent).toContain("两路命中（全文 + 混合）");

    // Raw scores must never be rendered or compared
    expect(document.body.textContent).not.toContain("19.8765");
    expect(document.body.textContent).not.toContain("0.91234");
    expect(document.body.textContent).not.toContain("0.77777");
  });

  it("keeps chunks from different revisions separate even when document titles match", async () => {
    const rev1 = makeHit("rev1", {
      artifact_id: "doc-shared-title",
      revision: 1,
      chunk_id: "chunk-1",
      text: "Old revision text",
    });
    const rev2 = makeHit("rev2", {
      artifact_id: "doc-shared-title",
      revision: 2,
      chunk_id: "chunk-1",
      text: "New revision text",
    });

    installBridge({
      request: async (_method, path, options) => {
        if (path === "/retrieve") {
          const payload = options?.json as { mode: string };
          if (payload.mode === "fts") return ok({ hits: [rev1] });
          if (payload.mode === "vector") return ok({ hits: [rev2] });
          return ok({ hits: [] });
        }
        return ok({});
      },
      artifacts: async () =>
        ok({
          artifact_id: "doc-shared-title",
          revision: 2,
          content: {
            title: "Same Title Doc",
            relative_path: "same.md",
            chunk_count: 1,
            manually_modified: false,
            original_source: null,
          },
        }),
    });

    renderWithProviders(<Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "revision test" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    const ftsCol = await screen.findByRole("region", { name: "全文检索" });
    const vectorCol = screen.getByRole("region", { name: "向量检索" });

    await waitFor(() => {
      expect(within(ftsCol).getByText("Same Title Doc")).toBeTruthy();
      expect(within(vectorCol).getByText("Same Title Doc")).toBeTruthy();
    });

    expect(ftsCol.textContent).toContain("v1");
    expect(ftsCol.textContent).toContain("仅全文检索");
    expect(ftsCol.textContent).not.toContain("两路命中");
    expect(ftsCol.textContent).not.toContain("三路命中");

    expect(vectorCol.textContent).toContain("v2");
    expect(vectorCol.textContent).toContain("仅向量检索");
    expect(vectorCol.textContent).not.toContain("两路命中");
  });

  it("opens exact document revision in Reader and reports unavailable revisions without silently opening latest", async () => {
    const rev1Hit = makeHit("old", {
      artifact_id: "doc-versioned",
      revision: 1,
      chunk_id: "chunk-v1",
      text: "Historical v1 snippet",
    });
    const missingRevHit = makeHit("missing", {
      artifact_id: "doc-versioned",
      revision: 2,
      chunk_id: "chunk-v2",
      text: "Unavailable v2 snippet",
    });

    const requestedPaths: string[] = [];
    installBridge({
      request: async (_method, path, options) => {
        requestedPaths.push(path);
        if (path === "/retrieve") {
          const payload = options?.json as { mode: string };
          if (payload.mode === "fts") return ok({ hits: [rev1Hit] });
          if (payload.mode === "vector") return ok({ hits: [missingRevHit] });
          return ok({ hits: [] });
        }
        if (path === "/scopes/kb-1/documents") return ok({ items: [], next_cursor: null, requests: [] });
        if (path === "/scopes/kb-1/documents/doc-versioned/revisions/1/chunks") {
          return ok({
            items: [
              {
                chunk_id: "chunk-v1",
                ordinal: 0,
                heading_path: ["V1 Heading"],
                length: 20,
                locator: { line_start: 1, line_end: 2 },
                manually_modified: false,
                text: "Exact revision 1 body",
              },
            ],
            total: 1,
            next_offset: null,
          });
        }
        if (path === "/scopes/kb-1/documents/doc-versioned/revisions/1/chunks/chunk-v1") {
          return ok({
            chunk_id: "chunk-v1",
            ordinal: 0,
            heading_path: ["V1 Heading"],
            length: 20,
            locator: { line_start: 1, line_end: 2 },
            manually_modified: false,
            text: "Exact revision 1 body",
          });
        }
        if (path.startsWith("/scopes/kb-1/documents/doc-versioned/revisions/2/chunks")) {
          return err(404, "Document revision not found");
        }
        if (path.startsWith("/scopes/kb-1/documents/doc-versioned/revisions/3/chunks")) {
          return ok({
            items: [
              {
                chunk_id: "chunk-v3",
                ordinal: 0,
                heading_path: ["Latest V3"],
                length: 15,
                locator: { line_start: 1, line_end: 2 },
                manually_modified: false,
                text: "LATEST REVISION 3 SHOULD NOT OPEN",
              },
            ],
            total: 1,
            next_offset: null,
          });
        }
        return ok({});
      },
      artifacts: async (_method, path) => {
        if (path.endsWith("/governance")) return ok({ lifecycle_state: "active", state_version: 1 });
        if (path.endsWith("/revisions")) return ok({ items: [{ revision: 3 }, { revision: 1 }], next_cursor: null });
        return ok({
          artifact_id: "doc-versioned",
          revision: 3,
          content: {
            title: "Versioned Doc",
            relative_path: "versioned.md",
            chunk_count: 1,
            manually_modified: false,
            original_source: null,
          },
        });
      },
    });

    function Harness() {
      const [location, setLocation] = useState<Location>();
      return (
        <>
          {location && (
            <Reader
              key={`${location.scope}:${location.id}:${location.revision ?? ""}:${location.chunk ?? ""}`}
              location={location}
              libraryTitle="Library 1"
              onBack={() => setLocation(undefined)}
            />
          )}
          <div hidden={!!location}>
            <Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={setLocation} />
          </div>
        </>
      );
    }

    renderWithProviders(<Harness />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "versioned" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    // 1. Click v1 hit -> opens exact revision 1, NOT latest revision 3
    const ftsCol = await screen.findByRole("region", { name: "全文检索" });
    const ftsOpenBtn = await within(ftsCol).findByRole("button", { name: "定位分块" });
    fireEvent.click(ftsOpenBtn);

    await waitFor(() => expect(screen.getByText("Exact revision 1 body")).toBeTruthy());
    expect(document.body.textContent).not.toContain("LATEST REVISION 3 SHOULD NOT OPEN");
    expect(requestedPaths.some((p) => p.includes("/revisions/3/"))).toBe(false);

    // Go back to comparison view
    fireEvent.click(screen.getByRole("button", { name: "back" }));

    // 2. Click unavailable v2 hit -> shows clear unavailable message, NEVER opens latest v3
    const vectorCol = screen.getByRole("region", { name: "向量检索" });
    const vectorOpenBtn = within(vectorCol).getByRole("button", { name: "定位分块" });
    fireEvent.click(vectorOpenBtn);

    await waitFor(() => expect(screen.getByText("所选文档版本 v2 不可用")).toBeTruthy());
    expect(document.body.textContent).toContain("未自动打开最新版本（v3）");
    expect(document.body.textContent).not.toContain("LATEST REVISION 3 SHOULD NOT OPEN");
    expect(requestedPaths.some((p) => p.includes("/revisions/3/"))).toBe(false);
  });

  it("isolates single-mode failure, withholds exclusive labels until all succeed, retries only failed mode, and distinguishes empty vs error", async () => {
    const hitA = makeHit("A", { text: "Shared A" });
    const hitD = makeHit("D", { text: "FTS candidate D" });

    const vectorFirst = createDeferred<BridgeResponse>();
    let vectorCalls = 0;

    const { requestSpy } = installBridge({
      request: async (_method, path, options) => {
        if (path === "/retrieve") {
          const payload = options?.json as { mode: string };
          if (payload.mode === "fts") return ok({ hits: [hitA, hitD] });
          if (payload.mode === "hybrid") return ok({ hits: [hitA] });
          if (payload.mode === "vector") {
            vectorCalls += 1;
            if (vectorCalls === 1) return vectorFirst.promise;
            return ok({ hits: [] }); // Retry returns zero matches
          }
        }
        return ok({});
      },
    });

    renderWithProviders(<Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "timeout test" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    const ftsCol = await screen.findByRole("region", { name: "全文检索" });
    const vectorCol = screen.getByRole("region", { name: "向量检索" });
    const hybridCol = screen.getByRole("region", { name: "混合检索" });

    // While vector is still loading: fts + hybrid visible, exclusive label strictly withheld
    await waitFor(() => {
      expect(within(ftsCol).getByText("FTS candidate D")).toBeTruthy();
      expect(within(hybridCol).getByText("Shared A")).toBeTruthy();
    });
    expect(ftsCol.textContent).not.toContain("仅全文检索");

    // Now vector fails with HTTP 503
    vectorFirst.resolve(err(503, "Vector backend timeout"));

    // Vector shows error alert + retry button (NOT zero-match empty state)
    await waitFor(() => {
      expect(within(vectorCol).getByText(/503：Vector backend timeout/)).toBeTruthy();
      expect(within(vectorCol).getByRole("button", { name: "重试向量检索" })).toBeTruthy();
    });
    expect(vectorCol.textContent).not.toContain("向量检索没有匹配结果");

    // Other two columns stay visible, and exclusive label is STILL withheld
    expect(within(ftsCol).getByText("FTS candidate D")).toBeTruthy();
    expect(within(hybridCol).getByText("Shared A")).toBeTruthy();
    expect(ftsCol.textContent).not.toContain("仅全文检索");

    // Click retry on vector -> ONLY vector is requested (4th total call, not 6)
    expect(requestSpy).toHaveBeenCalledTimes(3);
    fireEvent.click(within(vectorCol).getByRole("button", { name: "重试向量检索" }));

    await waitFor(() => {
      expect(within(vectorCol).getByText("向量检索没有匹配结果")).toBeTruthy();
    });
    expect(requestSpy).toHaveBeenCalledTimes(4);
    expect((requestSpy.mock.calls[3][2]?.json as { mode: string }).mode).toBe("vector");

    // Zero matches state has NO error alert and NO retry button
    expect(within(vectorCol).queryByRole("button", { name: "重试向量检索" })).toBeNull();
    expect(within(vectorCol).queryByRole("alert")).toBeNull();

    // Now that all three modes succeeded, exclusive label appears on D
    expect(ftsCol.textContent).toContain("仅全文检索");
  });

  it("clears old comparison results on 401 and 403 access denial and ignores remaining in-flight responses", async () => {
    for (const deniedStatus of [401, 403] as const) {
      cleanup();
      const hitA = makeHit("A", { text: "Previously visible snippet" });
      const lateHybrid = createDeferred<BridgeResponse>();
      let run = 0;

      installBridge({
        request: async (_method, path, options) => {
          if (path === "/retrieve") {
            const payload = options?.json as { mode: string };
            if (run === 1) return ok({ hits: [hitA] });
            if (payload.mode === "fts") return ok({ hits: [makeHit("B", { text: "Should be cleared" })] });
            if (payload.mode === "vector") return err(deniedStatus, "Access denied");
            return lateHybrid.promise;
          }
          return ok({});
        },
      });

      renderWithProviders(<Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={vi.fn()} />);
      const input = screen.getByLabelText("检索问题");

      // Run 1 succeeds
      run = 1;
      fireEvent.change(input, { target: { value: "policy check" } });
      fireEvent.click(screen.getByRole("button", { name: "对比检索" }));
      await waitFor(() => expect(screen.getAllByText("Previously visible snippet")).toHaveLength(3));

      // Run 2 hits 401/403 on vector -> clears all comparison results and ignores late hybrid response
      run = 2;
      fireEvent.click(screen.getByRole("button", { name: "对比检索" }));
      await waitFor(() => expect(screen.getByText(new RegExp(`${deniedStatus}：Access denied`))).toBeTruthy());

      lateHybrid.resolve(ok({ hits: [makeHit("LATE", { text: "Late hybrid snippet" })] }));
      await Promise.resolve();

      expect(screen.queryByText("Previously visible snippet")).toBeNull();
      expect(screen.queryByText("Should be cleared")).toBeNull();
      expect(screen.queryByText("Late hybrid snippet")).toBeNull();
      expect(screen.queryByRole("region", { name: "全文检索" })).toBeNull();
    }
  });

  it("clears old comparison results on space change and scope change without sending new requests", async () => {
    const hitA = makeHit("A", { text: "Visible before change" });
    const { requestSpy } = installBridge({
      request: async (_method, path) => {
        if (path === "/retrieve") return ok({ hits: [hitA] });
        return ok({});
      },
    });

    const libs = [makeKB(1), makeKB(2)];
    const { rerenderWithProviders } = renderWithProviders(
      <Retrieval space="space-1" libraries={libs} initialScope="kb-1" onOpen={vi.fn()} />,
    );

    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "scope guard" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));
    await waitFor(() => expect(screen.getAllByText("Visible before change")).toHaveLength(3));
    expect(requestSpy).toHaveBeenCalledTimes(3);

    // Changing space clears comparison results immediately and sends NO requests
    rerenderWithProviders(<Retrieval space="space-2" libraries={libs} initialScope="kb-1" onOpen={vi.fn()} />);
    await waitFor(() => expect(screen.queryByText("Visible before change")).toBeNull());
    expect(requestSpy).toHaveBeenCalledTimes(3);

    // Run again in space-2, then change selected knowledge base scope via Select
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));
    await waitFor(() => expect(screen.getAllByText("Visible before change")).toHaveLength(3));
    expect(requestSpy).toHaveBeenCalledTimes(6);

    const scopeSelect = screen.getByRole("combobox", { name: "检索知识库" });
    fireEvent.mouseDown(scopeSelect);
    const option = await screen.findByText("Library 2");
    fireEvent.click(option);

    await waitFor(() => expect(screen.queryByText("Visible before change")).toBeNull());
    expect(requestSpy).toHaveBeenCalledTimes(6);
  });

  it("ignores late responses from earlier comparison requests", async () => {
    const oldFts = createDeferred<BridgeResponse>();
    const oldVector = createDeferred<BridgeResponse>();
    const oldHybrid = createDeferred<BridgeResponse>();

    installBridge({
      request: async (_method, path, options) => {
        if (path === "/retrieve") {
          const payload = options?.json as { query: string; mode: string };
          if (payload.query === "first query") {
            if (payload.mode === "fts") return oldFts.promise;
            if (payload.mode === "vector") return oldVector.promise;
            return oldHybrid.promise;
          }
          return ok({ hits: [makeHit(`new-${payload.mode}`, { text: `Fresh ${payload.mode} result` })] });
        }
        return ok({});
      },
    });

    renderWithProviders(<Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={vi.fn()} />);
    const input = screen.getByLabelText("检索问题");

    // Start slow run 1
    fireEvent.change(input, { target: { value: "first query" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    // Start fast run 2 before run 1 finishes
    fireEvent.change(input, { target: { value: "second query" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    await waitFor(() => {
      expect(screen.getByText("Fresh fts result")).toBeTruthy();
      expect(screen.getByText("Fresh vector result")).toBeTruthy();
      expect(screen.getByText("Fresh hybrid result")).toBeTruthy();
    });

    // Now run 1 resolves late -> must be completely ignored
    oldFts.resolve(ok({ hits: [makeHit("old-fts", { text: "STALE FTS RESULT" })] }));
    oldVector.resolve(ok({ hits: [makeHit("old-vec", { text: "STALE VECTOR RESULT" })] }));
    oldHybrid.resolve(ok({ hits: [makeHit("old-hyb", { text: "STALE HYBRID RESULT" })] }));
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(screen.queryByText("STALE FTS RESULT")).toBeNull();
    expect(screen.queryByText("STALE VECTOR RESULT")).toBeNull();
    expect(screen.queryByText("STALE HYBRID RESULT")).toBeNull();
    expect(screen.getByText("Fresh fts result")).toBeTruthy();
  });

  it("clears comparison results when a retry hits 403 or when a document read loses access", async () => {
    const hitA = makeHit("A", { text: "Initial FTS result" });
    let vectorCalls = 0;

    installBridge({
      request: async (_method, path, options) => {
        if (path === "/retrieve") {
          const payload = options?.json as { mode: string };
          if (payload.mode === "vector") {
            vectorCalls += 1;
            if (vectorCalls === 1) return err(500, "Transient backend error");
            return err(403, "Scope read revoked");
          }
          return ok({ hits: [hitA] });
        }
        return ok({});
      },
    });

    renderWithProviders(<Retrieval space="space-1" libraries={[makeKB(1)]} initialScope="kb-1" onOpen={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("检索问题"), { target: { value: "revocation test" } });
    fireEvent.click(screen.getByRole("button", { name: "对比检索" }));

    const vectorCol = await screen.findByRole("region", { name: "向量检索" });
    await waitFor(() => expect(within(vectorCol).getByRole("button", { name: "重试向量检索" })).toBeTruthy());
    expect(screen.getAllByText("Initial FTS result")).toHaveLength(2);

    // Retrying vector receives 403 -> clears previously succeeded fts & hybrid columns too
    fireEvent.click(within(vectorCol).getByRole("button", { name: "重试向量检索" }));
    await waitFor(() => expect(screen.getByText(/403：Scope read revoked/)).toBeTruthy());
    expect(screen.queryByText("Initial FTS result")).toBeNull();
    expect(screen.queryByRole("region", { name: "全文检索" })).toBeNull();
  });
});
