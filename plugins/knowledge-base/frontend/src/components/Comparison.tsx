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
import { Alert, Button, Card, Empty, Flex, Spin, Tag, Typography } from "@oceanbase/design";
import { comparisonModes, type ComparisonColumns, type ComparisonMode } from "../hooks";
import type { Hit, KB, Location } from "../types";
const labels: Record<ComparisonMode, string> = { fts: "全文检索", vector: "向量检索", hybrid: "混合检索" };
const shortLabels: Record<ComparisonMode, string> = { fts: "全文", vector: "向量", hybrid: "混合" };
const shared = ["", "", "两种方式共有", "三种方式共有"];
const identity = (hit: Hit) =>
  JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
export function Comparison({
  columns,
  libraries,
  onRetry,
  onOpen,
}: {
  columns: ComparisonColumns;
  libraries: KB[];
  onRetry(mode: ComparisonMode): void;
  onOpen(location: Location): void;
}) {
  const complete = comparisonModes.every((mode) => columns[mode].state === "success");
  const failed = comparisonModes.some((mode) => columns[mode].state === "error");
  const ranks = new Map<string, Partial<Record<ComparisonMode, number>>>();
  for (const mode of comparisonModes) {
    const column = columns[mode];
    if (column.state !== "success") continue;
    column.hits.forEach((hit, index) =>
      ranks.set(identity(hit), { ...ranks.get(identity(hit)), [mode]: index + 1 }),
    );
  }
  return (
    <Flex vertical gap="small">
      <Typography.Text type="secondary" role="status">
        {complete
          ? "名次是各方式内部的顺序；共有和独有标签只比较每种方式的前 5 条。"
          : failed
            ? "部分方式检索失败，三种方式都成功后才会标注共有和独有结果。"
            : "正在对比三种检索方式…"}
      </Typography.Text>
      <div className="comparison-grid">
        {comparisonModes.map((mode) => {
          const column = columns[mode];
          return (
            <Card key={mode} size="small" role="region" aria-label={labels[mode]} title={labels[mode]}>
              {column.state === "pending" && (
                <Flex justify="center">
                  <Spin />
                </Flex>
              )}
              {column.state === "error" && (
                <Alert
                  type="error"
                  showIcon
                  message={`${labels[mode]}失败`}
                  description={column.message}
                  action={
                    <Button size="small" aria-label={`重试${labels[mode]}`} onClick={() => onRetry(mode)}>
                      重试
                    </Button>
                  }
                />
              )}
              {column.state === "success" && !column.hits.length && (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配结果" />
              )}
              {column.state === "success" && column.hits.length > 0 && (
                <ol className="comparison-hits">
                  {column.hits.map((hit, index) => {
                    const found = comparisonModes.filter((other) => ranks.get(identity(hit))?.[other]);
                    const library = libraries.find((k) => k.scope_id === hit.scope_id)?.value.title;
                    return (
                      <li key={identity(hit)} className="comparison-hit">
                        <Flex gap="small" align="baseline">
                          <Typography.Text strong>#{index + 1}</Typography.Text>
                          {/* The hit carries the path of its own revision, so naming it needs no request for the current one. */}
                          <Button
                            type="link"
                            className="comparison-open"
                            title={hit.relative_path || undefined}
                            onClick={() =>
                              onOpen({
                                scope: hit.scope_id,
                                id: hit.document.artifact_id,
                                revision: hit.document.revision,
                                chunk: hit.chunk_id,
                              })
                            }
                          >
                            {hit.relative_path?.split("/").at(-1) || hit.heading_path.at(-1) || "文档"}
                          </Button>
                        </Flex>
                        <Typography.Text type="secondary">
                          {[library, `v${hit.document.revision}`, ...hit.heading_path].filter(Boolean).join(" · ")}
                        </Typography.Text>
                        <div className="comparison-snippet">{hit.text}</div>
                        {(complete || found.length > 1) && (
                          <Flex gap="small" align="center" wrap>
                            {complete && (
                              <Tag color={found.length > 1 ? "blue" : "gold"}>
                                {shared[found.length] || `仅${labels[mode]}`}
                              </Tag>
                            )}
                            <Typography.Text type="secondary">
                              {found.map((other) => `${shortLabels[other]} #${ranks.get(identity(hit))![other]}`).join(" · ")}
                            </Typography.Text>
                          </Flex>
                        )}
                      </li>
                    );
                  })}
                </ol>
              )}
            </Card>
          );
        })}
      </div>
    </Flex>
  );
}
