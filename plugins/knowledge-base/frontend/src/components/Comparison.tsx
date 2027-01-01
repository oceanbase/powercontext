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
import { Alert, Button, Flex, Spin, Typography } from "@oceanbase/design";
import { ReloadOutlined } from "@oceanbase/icons";
import { ApiError, service } from "../services";
import type { Hit, KB, Location } from "../types";

const modes = ["fts", "vector", "hybrid"] as const;
type Mode = (typeof modes)[number];
const labels = { fts: "全文检索", vector: "向量检索", hybrid: "混合检索" };
type Request = { space: string; scopes: string[]; query: string };
type Column = "pending" | "failed" | Hit[];
type Run = { request: Request; columns: Record<Mode, Column> | null };

export function useComparison() {
  const [run, setRun] = useState<Run>();

  async function retrieve(request: Request, mode: Mode) {
    // 每次提交持有独立的请求对象。换范围、重新提交或权限失效后丢弃迟到的响应。
    const update = (column: Column | null) => {
      setRun((current) => {
        if (current?.request !== request || !current.columns) return current;
        return { request, columns: column === null ? null : { ...current.columns, [mode]: column } };
      });
    };
    try {
      const response = await service.retrieve(request.space, request.scopes, request.query, mode, 5);
      update(response.hits.slice(0, 5));
    } catch (error) {
      update(error instanceof ApiError && [401, 403].includes(error.status) ? null : "failed");
    }
  }
  return {
    run,
    reset: () => setRun(undefined),
    start(request: Request) {
      setRun({ request, columns: { fts: "pending", vector: "pending", hybrid: "pending" } });
      for (const mode of modes) void retrieve(request, mode);
    },
    retry(mode: Mode) {
      if (run?.columns?.[mode] !== "failed") return;
      setRun((current) => {
        if (current?.request !== run.request || current.columns?.[mode] !== "failed") return current;
        return { ...current, columns: { ...current.columns, [mode]: "pending" } };
      });
      void retrieve(run.request, mode);
    },
  };
}

function identity(hit: Hit) {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export function Comparison({
  columns,
  libraries,
  retry,
  onOpen,
}: {
  columns: Run["columns"];
  libraries: KB[];
  retry(mode: Mode): void;
  onOpen(location: Location): void;
}) {
  const [active, setActive] = useState("");
  if (!columns) return <Alert type="warning" showIcon message="没有访问权限，已清除对比结果。请检查所选知识库。" />;
  const complete = modes.every((mode) => Array.isArray(columns[mode]));
  const keys = modes.map((mode) => {
    const hits = columns[mode];
    return new Set(Array.isArray(hits) ? hits.map(identity) : []);
  });
  const count = (id: string) => keys.filter((set) => set.has(id)).length;
  const unique = [...new Set(keys.flatMap((set) => [...set]))];

  return (
    <Flex vertical gap="small">
      <Typography.Text type="secondary" role="status">
        {complete
          ? `各取前 5 条，共 ${unique.length} 个不同分块，${unique.filter((key) => count(key) === 3).length} 个被三种方式同时命中。`
          : "每种方式最多展示 5 个分块，全部检索成功后标注重合情况。"}
      </Typography.Text>
      <div className="comparison-grid">
        {modes.map((mode) => {
          const result = columns[mode];
          const name = labels[mode];
          return (
            <section key={mode} aria-label={name + "结果"}>
              <Flex align="center" justify="space-between" className="comparison-header">
                <Typography.Text strong>{name}</Typography.Text>
                {Array.isArray(result) && <Typography.Text type="secondary">{result.length} 条</Typography.Text>}
              </Flex>
              {result === "pending" ? (
                <Spin aria-label="检索中" />
              ) : result === "failed" ? (
                <Alert
                  type="error"
                  showIcon
                  message="检索失败"
                  action={
                    <Button size="small" aria-label="重试" icon={<ReloadOutlined aria-hidden />} onClick={() => retry(mode)}>
                      重试
                    </Button>
                  }
                />
              ) : !result.length ? (
                <Typography.Text type="secondary">没有匹配的分块</Typography.Text>
              ) : (
                result.map((hit, index) => {
                  const key = identity(hit);
                  const shared = count(key);
                  const title = hit.relative_path?.split("/").at(-1) || hit.heading_path[0] || hit.document.artifact_id;
                  const library = libraries.find((kb) => kb.scope_id === hit.scope_id);
                  return (
                    <button
                      key={key}
                      className="comparison-hit"
                      data-active={active === key}
                      onMouseEnter={() => setActive(key)}
                      onMouseLeave={() => setActive("")}
                      onFocus={() => setActive(key)}
                      onBlur={() => setActive("")}
                      onClick={() => onOpen({
                        scope: hit.scope_id,
                        id: hit.document.artifact_id,
                        revision: hit.document.revision,
                        chunk: hit.chunk_id,
                      })}
                    >
                      <span className="comparison-title">
                        <strong>#{index + 1}</strong>
                        <b title={hit.relative_path || title}>{title}</b>
                      </span>
                      <span className="comparison-snippet">
                        {hit.text.replace(/^#{1,6}[ \t]+(.+)\r?\n\s*(?=\S)/, "$1 · ")}
                      </span>
                      <span className="comparison-meta">
                        <span>{library?.value.title || hit.scope_id} · v{hit.document.revision}</span>
                        {complete && (
                          <span data-shared={shared}>
                            {shared === 3 ? "三种均命中" : shared === 2 ? "两种命中" : "仅" + name}
                          </span>
                        )}
                      </span>
                    </button>
                  );
                })
              )}
            </section>
          );
        })}
      </div>
    </Flex>
  );
}
