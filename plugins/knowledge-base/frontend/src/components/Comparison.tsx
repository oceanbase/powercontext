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
import { Alert, Button, Card, Empty, Flex, Spin, Tag, Typography } from "@oceanbase/design";
import { ReloadOutlined } from "@oceanbase/icons";
import { ApiError, service } from "../services";
import type { Hit, KB, Location } from "../types";

const modes = ["fts", "vector", "hybrid"] as const;
type Mode = (typeof modes)[number];
const names = { fts: "全文", vector: "向量", hybrid: "混合" };
type Request = { space: string; scopes: string[]; query: string };
type Column = "pending" | "failed" | Hit[];
type Run = { request: Request; columns: Record<Mode, Column> | null };

export function useComparison() {
  const [run, setRun] = useState<Run>();

  // Each click captures a distinct request, including a repeat of the same question.
  // A denied run discards every column and cannot be revived by a late response.
  const load = async (request: Request, mode: Mode) => {
    const update = (column: Column | null) =>
      setRun((current) => {
        if (!current?.columns || current.request !== request) return current;
        return { request, columns: column === null ? null : { ...current.columns, [mode]: column } };
      });
    try {
      const { space, scopes, query } = request;
      const { hits } = await service.retrieve(space, scopes, query, mode, 5);
      update(hits.slice(0, 5));
    } catch (error) {
      update(error instanceof ApiError && [401, 403].includes(error.status) ? null : "failed");
    }
  };

  return {
    run,
    clear: () => setRun(undefined),
    start(request: Request) {
      setRun({ request, columns: { fts: "pending", vector: "pending", hybrid: "pending" } });
      modes.forEach((mode) => void load(request, mode));
    },
    retry(mode: Mode) {
      if (run?.columns?.[mode] !== "failed") return;
      setRun((current) =>
        current?.request === run.request && current.columns?.[mode] === "failed"
          ? { ...current, columns: { ...current.columns, [mode]: "pending" } }
          : current,
      );
      void load(run.request, mode);
    },
  };
}

function identity(hit: Hit) {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export function Comparison({
  run,
  libraries,
  retry,
  onOpen,
}: {
  run: Run;
  libraries: KB[];
  retry(mode: Mode): void;
  onOpen(location: Location): void;
}) {
  const { columns } = run;
  const [highlight, setHighlight] = useState<string>();
  if (!columns) return <Alert type="warning" showIcon message="检索权限已变化，请重新选择知识库。" />;

  const complete = modes.every((mode) => Array.isArray(columns[mode]));
  const ranks = new Map<string, string[]>();
  for (const mode of modes) {
    const column = columns[mode];
    if (Array.isArray(column)) {
      column.forEach((hit, i) => {
        const key = identity(hit);
        ranks.set(key, [...(ranks.get(key) ?? []), `${names[mode]} #${i + 1}`]);
      });
    }
  }

  const multiModeCount = Array.from(ranks.values()).filter((items) => items.length > 1).length;

  return (
    <Card>
      {complete && ranks.size > 0 && (
        <div style={{ marginBottom: 12 }}>
          <Typography.Text type="secondary">
            各取前 5 条，共 {ranks.size} 个不同分块，{multiModeCount} 个在多种方式中命中。
          </Typography.Text>
        </div>
      )}
      <div className="retrieval-comparison">
        {modes.map((mode) => {
          const column = columns[mode];
          const name = `${names[mode]}检索`;
          return (
            <section key={mode} aria-label={name}>
              <div className="comparison-col-header">
                <Typography.Text strong>{name}</Typography.Text>
                {Array.isArray(column) && <Tag bordered={false}>{column.length} 条</Tag>}
              </div>
              {column === "pending" && (
                <div className="comparison-state">
                  <Spin aria-label={`${name}中`} />
                </div>
              )}
              {column === "failed" && (
                <div className="comparison-state">
                  <Alert
                    type="error"
                    showIcon
                    message="检索暂时失败"
                    description={
                      <Button
                        size="small"
                        icon={<ReloadOutlined aria-hidden />}
                        aria-label={`重试${name}`}
                        onClick={() => retry(mode)}
                      >
                        重试
                      </Button>
                    }
                  />
                </div>
              )}
              {Array.isArray(column) && column.length === 0 && (
                <div className="comparison-state">
                  <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配结果" />
                </div>
              )}
              {Array.isArray(column) && column.map((hit, index) => {
                const key = identity(hit);
                const matches = ranks.get(key)!;
                const library = run.request.scopes.length > 1
                  ? libraries.find((kb) => kb.scope_id === hit.scope_id)?.value.title : undefined;
                const title = hit.relative_path || hit.heading_path.at(-1) || hit.document.artifact_id;
                const unique = complete && matches.length === 1;
                return (
                  <button
                    type="button"
                    key={key}
                    className={`comparison-hit${key === highlight ? " is-highlighted" : ""}`}
                    onMouseEnter={() => setHighlight(key)}
                    onMouseLeave={() => setHighlight(undefined)}
                    onFocus={() => setHighlight(key)}
                    onBlur={() => setHighlight(undefined)}
                    onClick={() => onOpen({
                      scope: hit.scope_id, id: hit.document.artifact_id,
                      revision: hit.document.revision, chunk: hit.chunk_id,
                    })}
                  >
                    <Flex align="center" gap={6} wrap="wrap" className="comparison-hit-head">
                      <Tag color="blue" bordered={false} className="comparison-rank">#{index + 1}</Tag>
                      <strong className="comparison-title">{title}</strong>
                      <Typography.Text type="secondary" className="comparison-meta">
                        {library && `${library} · `}v{hit.document.revision}
                      </Typography.Text>
                    </Flex>
                    <span className="comparison-snippet">{hit.text}</span>
                    <div className="comparison-footer">
                      <Tag bordered={false} color={unique ? "default" : "geekblue"} className="comparison-overlap">
                        {unique ? `仅${name}命中` : matches.join(" · ")}
                      </Tag>
                    </div>
                  </button>
                );
              })}
            </section>
          );
        })}
      </div>
    </Card>
  );
}
