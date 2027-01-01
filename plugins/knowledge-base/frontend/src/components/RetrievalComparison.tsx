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
import { Alert, Button, Empty, Flex, Spin, Tag, Typography } from "@oceanbase/design";
import { ArrowRightOutlined, ReloadOutlined } from "@oceanbase/icons";
import type { useRetrieve } from "../hooks";
import { ApiError } from "../services";
import { retrievalModes, type Hit, type KB, type Location, type RetrievalMode } from "../types";
import { hitKey, hitLocation } from "./SearchHit";

export const modeNames = { fts: "全文", vector: "向量", hybrid: "混合" };
type Searches = Record<RetrievalMode, ReturnType<typeof useRetrieve>>;
type Rank = { mode: RetrievalMode; rank: number };

function compareRanks(searches: Searches) {
  const matches = new Map<string, Rank[]>();
  for (const mode of retrievalModes) {
    const search = searches[mode];
    if (!search.isSuccess) return;
    search.data.forEach((hit, index) => {
      const key = hitKey(hit);
      matches.set(key, [...(matches.get(key) || []), { mode, rank: index + 1 }]);
    });
  }
  return matches;
}

function summary(matches?: Map<string, Rank[]>) {
  if (!matches) return "三种检索均成功后，才会标注分块的重合情况。";
  const counts = [0, 0, 0, 0];
  for (const ranks of matches.values()) counts[ranks.length]++;
  return `共 ${matches.size} 个不同分块 · 三种均命中 ${counts[3]} 个 · 两种命中 ${counts[2]} 个 · 仅一种命中 ${counts[1]} 个`;
}

function Match({ mode, ranks }: { mode: RetrievalMode; ranks: Rank[] }) {
  const others = ranks.filter((item) => item.mode !== mode);
  return (
    <span className="comparison-match">
      <Tag color={others.length === 2 ? "green" : others.length ? "blue" : "default"}>
        {others.length === 2 ? "三种均命中" : others.length ? "两种命中" : `仅${modeNames[mode]}命中`}
      </Tag>
      {others.map((item) => `${modeNames[item.mode]} #${item.rank}`).join(" · ")}
    </span>
  );
}

export function RetrievalComparison({
  searches,
  libraries,
  onRetry,
  onOpen,
}: {
  searches: Searches;
  libraries: KB[];
  onRetry(mode: RetrievalMode): void;
  onOpen(location: Location): void;
}) {
  const matches = compareRanks(searches);
  const renderHit = (mode: RetrievalMode, hit: Hit, index: number) => {
    const key = hitKey(hit);
    const ranks = matches?.get(key);
    const library = libraries.find((item) => item.scope_id === hit.scope_id);
    const heading = hit.heading_path.at(-1);
    const title = hit.relative_path?.split("/").at(-1) || heading || hit.document.artifact_id;
    const source = [library?.value.title, `v${hit.document.revision}`, heading].filter(Boolean).join(" · ");
    // Avoid repeating the section heading in the excerpt when Markdown starts with that same heading.
    const firstLine = hit.text.match(/^#{1,6}[ \t]+([^\n]+)\n/);
    const snippet = firstLine && firstLine[1].trim() === heading ? hit.text.slice(firstLine[0].length).trim() : hit.text;
    return (
      <li key={key}>
        <button type="button" className="comparison-hit" onClick={() => onOpen(hitLocation(hit))}>
          <span className="comparison-title">
            <strong>#{index + 1}</strong>
            <span title={hit.relative_path || title}>{title}</span>
            <ArrowRightOutlined aria-hidden />
          </span>
          <span className="comparison-source" title={source}>{source}</span>
          <span className="comparison-snippet">{snippet || hit.text}</span>
          {ranks && <Match mode={mode} ranks={ranks} />}
        </button>
      </li>
    );
  };
  return (
    <Flex vertical gap="middle">
      <Flex justify="space-between" gap="small" wrap>
        <Typography.Text role="status">{summary(matches)}</Typography.Text>
        <Typography.Text type="secondary">点击分块查看命中版本的原文</Typography.Text>
      </Flex>
      <div className="comparison-grid">
        {retrievalModes.map((mode) => {
          const { data: hits, error, isPending } = searches[mode];
          const name = `${modeNames[mode]}检索`;
          const timeout = error instanceof ApiError && [408, 504].includes(error.status);
          return (
            <section key={mode} aria-label={name} aria-busy={isPending}>
              <Flex className="comparison-heading" justify="space-between" align="center">
                <h3>{name}</h3>
                {hits && <Typography.Text type="secondary">{hits.length} 个分块</Typography.Text>}
              </Flex>
              {isPending && <Spin size="small" />}
              {error && (
                <Alert
                  type="error"
                  showIcon
                  message={timeout ? "检索超时" : "检索失败"}
                  description={error.message}
                  action={
                    <Button
                      size="small"
                      aria-label={`重试${name}`}
                      icon={<ReloadOutlined aria-hidden />}
                      onClick={() => onRetry(mode)}
                    >
                      重试
                    </Button>
                  }
                />
              )}
              {hits?.length === 0 && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配结果" />}
              {hits && hits.length > 0 && <ol>{hits.map((hit, index) => renderHit(mode, hit, index))}</ol>}
            </section>
          );
        })}
      </div>
    </Flex>
  );
}
