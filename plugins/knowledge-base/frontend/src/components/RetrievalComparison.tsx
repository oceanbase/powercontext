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
import { Alert, Button, Flex, Spin, Tag, Typography } from "@oceanbase/design";
import type { useRetrieve } from "../hooks";
import { ApiError } from "../services";
import type { Hit, KB, Location } from "../types";
import { hitLocation } from "./SearchHit";

export const comparisonModes = ["fts", "vector", "hybrid"] as const;
type Mode = (typeof comparisonModes)[number];
const names = { fts: "全文", vector: "向量", hybrid: "混合" };

function identity(hit: Hit) {
  return JSON.stringify([hit.scope_id, hit.document.artifact_id, hit.document.revision, hit.chunk_id]);
}

export function RetrievalComparison({
  columns,
  libraries,
  onRetry,
  onOpen,
}: {
  columns: Record<Mode, ReturnType<typeof useRetrieve>>;
  libraries: KB[];
  onRetry(mode: Mode): void;
  onOpen(location: Location): void;
}) {
  const denied = comparisonModes.some((mode) => {
    const error = columns[mode].error;
    return error instanceof ApiError && (error.status === 401 || error.status === 403);
  });
  if (denied) {
    return <Alert type="error" showIcon message="无法访问所选知识库，请检查登录状态和访问权限后重新检索。" />;
  }

  const complete = comparisonModes.every((mode) => columns[mode].isSuccess);
  const ranks = new Map<string, string[]>();
  for (const mode of comparisonModes) {
    columns[mode].data?.hits.forEach((hit, index) => {
      const key = identity(hit);
      const matches = ranks.get(key) ?? [];
      matches.push(`${names[mode]} #${index + 1}`);
      ranks.set(key, matches);
    });
  }

  return (
    <Flex vertical gap="small">
      <Typography.Text type="secondary">
        {complete
          ? "仅对比各方式的前 5 个分块。点击结果可定位到命中的文档版本和分块。"
          : "三种检索均成功后显示共同命中和独有分块。"}
      </Typography.Text>
      <div className="retrieval-comparison">
        {comparisonModes.map((mode) => {
          const search = columns[mode];
          const hits = search.data?.hits;
          const title = names[mode] + "检索";
          return (
            <section key={mode} aria-label={title} aria-busy={search.isPending}>
              <Flex align="center" justify="space-between">
                <h3>{title}</h3>
                {hits && <Typography.Text type="secondary">{hits.length} 个分块</Typography.Text>}
              </Flex>
              {search.isPending && <Spin aria-label="检索中" />}
              {search.isError && (
                <Alert
                  type="warning"
                  message={title + "失败"}
                  action={
                    <Button size="small" onClick={() => onRetry(mode)}>
                      重试
                    </Button>
                  }
                />
              )}
              {hits?.length === 0 && <Typography.Text type="secondary">没有匹配结果</Typography.Text>}
              {hits?.map((hit, index) => {
                const key = identity(hit);
                const matches = ranks.get(key)!;
                const library = libraries.find((kb) => kb.scope_id === hit.scope_id);
                const name = hit.relative_path?.split("/").pop() || hit.heading_path.at(-1) || hit.document.artifact_id;
                return (
                  <button type="button" key={key} className="comparison-hit" onClick={() => onOpen(hitLocation(hit))}>
                    <strong>
                      <span>#{index + 1}</span> {name}
                    </strong>
                    <Typography.Text type="secondary">{library?.value.title} · v{hit.document.revision}</Typography.Text>
                    <span className="comparison-snippet">{hit.text}</span>
                    {complete && (
                      <Flex component="span" align="center" wrap gap="small">
                        <Tag color={matches.length === 1 ? "gold" : matches.length === 3 ? "green" : "blue"}>
                          {matches.length === 1 ? "仅" + title : matches.length === 3 ? "三种均命中" : "两种命中"}
                        </Tag>
                        {matches.length > 1 && <small>{matches.join(" · ")}</small>}
                      </Flex>
                    )}
                  </button>
                );
              })}
            </section>
          );
        })}
      </div>
    </Flex>
  );
}
