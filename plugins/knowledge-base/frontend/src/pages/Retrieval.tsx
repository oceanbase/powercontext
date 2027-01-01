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
import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Empty, Flex, Input, Select, Space, Spin, Tag, Typography } from "@oceanbase/design";
import { SearchOutlined, SwapOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useHead, useRetrieve } from "../hooks";
import { service } from "../services";
import type { Hit, KB, Location } from "../types";
import {
  COMPARE_LIMIT,
  COMPARE_MODE_LABELS,
  COMPARE_MODES,
  analyzeComparison,
  buildScopeKey,
  canRunComparison,
  createCompareController,
  formatMatchBadge,
  formatRankSummary,
  hitLocation,
  hitMatchKey,
  isForbiddenStatus,
  type CompareRunState,
  type MatchEntry,
} from "../retrievalCompare";
import { SearchHit } from "../components/SearchHit";
import { Markdown } from "../components/Markdown";
import { Failure } from "../components/Feedback";

function CompareHitCard({
  hit,
  rank,
  library,
  entry,
  allSucceeded,
  onOpen,
  onForbidden,
}: {
  hit: Hit;
  rank: number;
  library?: string;
  entry: MatchEntry;
  allSucceeded: boolean;
  onOpen(location: Location): void;
  onForbidden(error: unknown): void;
}) {
  const document = useHead(hit.scope_id, hit.document.artifact_id);
  useEffect(() => {
    if (isForbiddenStatus(document.error)) onForbidden(document.error);
  }, [document.error, onForbidden]);
  const title = document.data?.content.title || hit.heading_path.at(-1) || "文档";
  const badge = formatMatchBadge(entry, allSucceeded);
  const showRankSummary = allSucceeded || entry.modes.length >= 2;
  const open = () => onOpen(hitLocation(hit));
  return (
    <Card
      size="small"
      className="compare-hit-card"
      title={
        <Flex vertical gap={2}>
          <Space size="small" wrap>
            <Tag>#{rank}</Tag>
            <Button type="link" className="compare-hit-title" onClick={open}>
              {title}
            </Button>
          </Space>
          <Typography.Text type="secondary">
            {library ? `${library} · ` : ""}v{hit.document.revision}
          </Typography.Text>
        </Flex>
      }
      extra={
        <Button size="small" onClick={open}>
          定位分块
        </Button>
      }
    >
      <Flex vertical gap="small">
        <Space size="small" wrap>
          <Tag color={badge.color}>{badge.label}</Tag>
          {showRankSummary && <Typography.Text type="secondary">{formatRankSummary(entry)}</Typography.Text>}
        </Space>
        <Typography.Text type="secondary">
          {document.data?.content.relative_path}
          {hit.heading_path.length > 0 && ` / ${hit.heading_path.join(" / ")}`}
          {hit.manually_modified ? " · 人工修改" : ""}
        </Typography.Text>
        <Markdown controls={false} text={hit.text} />
      </Flex>
    </Card>
  );
}

export function Retrieval({
  space,
  libraries,
  initialScope,
  onOpen,
}: {
  space: string;
  libraries: KB[];
  initialScope?: string;
  onOpen(location: Location): void;
}) {
  const [scopes, setScopes] = useState<string[]>(initialScope ? [initialScope] : libraries.map((k) => k.scope_id));
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [submitted, setSubmitted] = useState("");
  const [generation, setGeneration] = useState(0);
  const [compareState, setCompareState] = useState<CompareRunState | null>(null);
  const mutation = useRetrieve();
  const changes = useDocumentChanges(scopes);
  const canCompare = canRunComparison(query, scopes);
  const scopeKey = buildScopeKey(space, scopes, query, changes);
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const hits = submitted === signature ? mutation.data?.hits : undefined;
  const latestScopeRef = useRef({ space, scopes, query, scopeKey });
  latestScopeRef.current = { space, scopes, query, scopeKey };

  const mutationResetRef = useRef(mutation.reset);
  mutationResetRef.current = mutation.reset;

  const controllerRef = useRef<ReturnType<typeof createCompareController> | null>(null);
  if (!controllerRef.current) {
    controllerRef.current = createCompareController({
      retrieve: (reqSpace, reqScopes, reqQuery, reqMode, limit) =>
        service.retrieve(reqSpace, reqScopes, reqQuery, reqMode, limit),
      onChange: setCompareState,
      onAccessDenied: () => {
        setSubmitted("");
        mutationResetRef.current();
      },
    });
  }

  useEffect(() => {
    const controller = controllerRef.current;
    return () => {
      controller?.dispose();
    };
  }, []);

  useEffect(() => {
    const controller = controllerRef.current;
    const current = controller?.getState();
    if (current && current.snapshot.scopeKey !== scopeKey) {
      controller?.clear();
    }
  }, [scopeKey]);

  useEffect(() => {
    if (submitted === signature && isForbiddenStatus(mutation.error)) {
      controllerRef.current?.clearOnAccessDenied(latestScopeRef.current, mutation.error);
      setSubmitted("");
      mutationResetRef.current();
    }
  }, [mutation.error, submitted, signature]);

  const handleForbidden = useCallback((error: unknown) => {
    setSubmitted("");
    mutationResetRef.current();
    controllerRef.current?.clearOnAccessDenied(latestScopeRef.current, error);
  }, []);

  const invalidate = () => {
    setGeneration((value) => value + 1);
    mutation.reset();
    controllerRef.current?.clear();
  };

  const activeRun = compareState && compareState.snapshot.scopeKey === scopeKey ? compareState : null;
  const accessDeniedError = activeRun?.accessDeniedError ?? null;
  const hasComparison = !!activeRun && !accessDeniedError;
  const analysis = hasComparison ? analyzeComparison(activeRun.modes) : null;
  const isComparing = hasComparison && COMPARE_MODES.some((item) => activeRun.modes[item].status === "loading");
  const hasModeError = hasComparison && COMPARE_MODES.some((item) => activeRun.modes[item].status === "error");

  const startCompare = () => {
    if (!canCompare) return;
    controllerRef.current?.start({ space, scopes, query, scopeKey });
  };

  return (
    <Flex vertical gap="middle">
      <Card title="检索测试">
        <Flex vertical gap="middle">
          <Typography.Text type="secondary">
            选择当前空间内的知识库，检查哪些分块能回答你的问题。仅展示检索结果，不生成回答。
          </Typography.Text>
          <Select
            aria-label="检索知识库"
            mode="multiple"
            value={scopes}
            onChange={(value) => {
              setScopes(value);
              invalidate();
            }}
            placeholder="选择知识库"
            options={libraries.map((k) => ({ value: k.scope_id, label: k.value.title }))}
          />
          <Flex gap="small" wrap>
            <Input
              aria-label="检索问题"
              style={{ flex: 1, minWidth: 220 }}
              placeholder="例如：重启数据库前需要检查什么？"
              maxLength={2000}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidate();
              }}
              onPressEnter={() => {
                if (canCompare && !mutation.isPending) {
                  setSubmitted(signature);
                  mutation.mutate({ space, scopes, query, mode });
                }
              }}
            />
            <Select
              aria-label="检索方式"
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                setGeneration((value) => value + 1);
                mutation.reset();
              }}
              options={[
                { value: "hybrid", label: "混合检索" },
                { value: "fts", label: "全文检索" },
                { value: "vector", label: "向量检索" },
              ]}
            />
            <Button
              type="primary"
              icon={<SearchOutlined aria-hidden />}
              loading={mutation.isPending}
              disabled={!canCompare}
              onClick={() => {
                setSubmitted(signature);
                mutation.mutate({ space, scopes, query, mode });
              }}
            >
              检索
            </Button>
            <Button
              icon={<SwapOutlined aria-hidden />}
              loading={isComparing}
              disabled={!canCompare}
              onClick={startCompare}
            >
              对比三种方式
            </Button>
          </Flex>
          <Typography.Text type="secondary">
            最多选择 20 个知识库；未选择时不会搜索其他知识库。点击“对比三种方式”将并行请求全文、向量与混合检索各前{" "}
            {COMPARE_LIMIT} 条结果。
          </Typography.Text>
        </Flex>
      </Card>
      {accessDeniedError ? (
        <Alert
          type="error"
          showIcon
          message="无权访问当前检索范围，已清除旧的检索结果。"
          description={accessDeniedError instanceof Error ? accessDeniedError.message : String(accessDeniedError)}
        />
      ) : null}
      {hasComparison && analysis && (
        <Flex vertical gap="middle">
          {!analysis.allSucceeded && hasModeError && (
            <Alert
              type="warning"
              showIcon
              message="部分检索模式失败，已保留其他模式结果。全部三种模式均成功后，才会显示“仅某模式命中”标签。"
            />
          )}
          {!analysis.allSucceeded && !hasModeError && isComparing && (
            <Alert
              type="info"
              showIcon
              message="正在并行执行三种检索模式，全部成功后才会显示“仅某模式命中”标签。"
            />
          )}
          {analysis.allSucceeded && (
            <Typography.Text type="secondary">
              已按知识库范围、文档 ID、版本和分块 ID 对齐三种模式的前 {COMPARE_LIMIT} 条结果（不比较跨模式原始分数）。
            </Typography.Text>
          )}
          <div className="compare-grid" aria-label="三种检索方式对比结果">
            {COMPARE_MODES.map((item) => {
              const column = activeRun.modes[item];
              return (
                <Card
                  key={item}
                  className="compare-column"
                  size="small"
                  title={
                    <Space size="small">
                      <span>{`${COMPARE_MODE_LABELS[item]} (${item})`}</span>
                      {column.status === "success" && <Tag>{column.hits.length} 条</Tag>}
                    </Space>
                  }
                >
                  <Flex vertical gap="small">
                    {column.status === "loading" && (
                      <Flex justify="center" align="center" gap="small" style={{ padding: "16px 0" }}>
                        <Spin />
                        <Typography.Text type="secondary">正在检索...</Typography.Text>
                      </Flex>
                    )}
                    {column.status === "error" && (
                      <Flex vertical gap="small">
                        <Failure error={column.error} />
                        <Button
                          size="small"
                          onClick={() => controllerRef.current?.retry(item)}
                        >
                          {`重试${COMPARE_MODE_LABELS[item]}`}
                        </Button>
                      </Flex>
                    )}
                    {column.status === "success" && column.hits.length === 0 && (
                      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配结果（0 条）" />
                    )}
                    {column.status === "success" &&
                      column.hits.map((hit, index) => {
                        const matchKey = hitMatchKey(hit);
                        const entry = analysis.byKey[matchKey];
                        return (
                          <CompareHitCard
                            key={`${item}:${matchKey}`}
                            hit={hit}
                            rank={index + 1}
                            library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
                            entry={entry}
                            allSucceeded={analysis.allSucceeded}
                            onOpen={onOpen}
                            onForbidden={handleForbidden}
                          />
                        );
                      })}
                  </Flex>
                </Card>
              );
            })}
          </div>
        </Flex>
      )}
      <Failure error={submitted === signature ? mutation.error : null} />
      {submitted && submitted !== signature && !hasComparison && !accessDeniedError && (
        <Alert type="info" showIcon message="内容或检索条件已变化，请重新检索。" />
      )}
      {hits && <Typography.Text type="secondary">找到 {hits.length} 个相关分块</Typography.Text>}
      {hits?.map((hit) => (
        <SearchHit
          key={`${hit.scope_id}:${hit.document.artifact_id}:${hit.document.revision}:${hit.chunk_id}`}
          hit={hit}
          library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
          onOpen={onOpen}
        />
      ))}
      {hits?.length === 0 && <Empty description="没有匹配结果，请调整关键词或知识库范围" />}
      {!submitted && !hasComparison && !accessDeniedError && (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="输入问题，验证知识库的召回效果" />
      )}
    </Flex>
  );
}
