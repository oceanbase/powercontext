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
import { useEffect, useMemo, useRef, useState } from "react";
import { Alert, Button, Card, Empty, Flex, Input, Select, Spin, Typography } from "@oceanbase/design";
import { ReloadOutlined, SearchOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useRetrieve } from "../hooks";
import { isAccessDenied, service } from "../services";
import {
  COMPARE_LIMIT,
  COMPARE_MODES,
  COMPARE_MODE_LABELS,
  analyzeComparison,
  canRunRetrieval,
  type CompareColumns,
  type CompareMode,
  type MatchBadgeKind,
} from "../compare";
import type { KB, Location } from "../types";
import { SearchHit } from "../components/SearchHit";
import { Failure } from "../components/Feedback";

type ComparisonSession = {
  runId: number;
  space: string;
  scopes: string[];
  query: string;
  changesKey: string;
  columns: CompareColumns;
  accessDeniedError: unknown | null;
};

function badgeColor(kind: MatchBadgeKind): string | undefined {
  if (kind === "all") return "green";
  if (kind === "shared") return "blue";
  if (kind === "exclusive") return "gold";
  return undefined;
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
  const [compareSession, setCompareSession] = useState<ComparisonSession | null>(null);
  const [compareStaleNotice, setCompareStaleNotice] = useState(false);
  const compareRunRef = useRef(0);
  const prevSpaceRef = useRef(space);

  const mutation = useRetrieve();
  const changes = useDocumentChanges(scopes);
  const changesKey = JSON.stringify(changes);
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const hits = submitted === signature ? mutation.data?.hits : undefined;
  const runnable = canRunRetrieval(query, scopes);

  const activeComparison =
    compareSession && compareSession.space === space && compareSession.changesKey === changesKey
      ? compareSession
      : null;

  const analysis = useMemo(
    () => (activeComparison && !activeComparison.accessDeniedError ? analyzeComparison(activeComparison.columns) : null),
    [activeComparison],
  );

  // Clear comparison and single-mode results if the parent space prop changes without remounting.
  useEffect(() => {
    if (prevSpaceRef.current !== space) {
      prevSpaceRef.current = space;
      compareRunRef.current += 1;
      setCompareSession(null);
      setCompareStaleNotice(false);
      setSubmitted("");
      setGeneration((value) => value + 1);
      mutation.reset();
    }
  }, [space, mutation]);

  // Discard any in-flight comparison responses when underlying documents change or lose access.
  useEffect(() => {
    if (compareSession && compareSession.changesKey !== changesKey) {
      compareRunRef.current += 1;
      setCompareSession(null);
      setCompareStaleNotice(true);
    }
  }, [compareSession, changesKey]);

  const cancelComparison = () => {
    compareRunRef.current += 1;
    setCompareSession(null);
    setCompareStaleNotice(false);
  };

  const invalidate = () => {
    setGeneration((value) => value + 1);
    mutation.reset();
    cancelComparison();
  };

  const runSingle = () => {
    if (!canRunRetrieval(query, scopes) || mutation.isPending) return;
    cancelComparison();
    setSubmitted(signature);
    mutation.mutate({ space, scopes, query, mode });
  };

  const runCompareMode = (
    runId: number,
    snapshot: { space: string; scopes: string[]; query: string },
    targetMode: CompareMode,
  ) => {
    void service.retrieve(snapshot.space, snapshot.scopes, snapshot.query, targetMode, COMPARE_LIMIT).then(
      (data) => {
        if (compareRunRef.current !== runId) return;
        setCompareSession((previous) => {
          if (!previous || previous.runId !== runId || previous.accessDeniedError) return previous;
          return {
            ...previous,
            columns: {
              ...previous.columns,
              [targetMode]: { status: "success", hits: data.hits.slice(0, COMPARE_LIMIT) },
            },
          };
        });
      },
      (error: unknown) => {
        if (compareRunRef.current !== runId) return;
        if (isAccessDenied(error)) {
          compareRunRef.current += 1;
          setCompareSession((previous) =>
            previous && previous.runId === runId
              ? {
                  ...previous,
                  columns: {
                    fts: { status: "error", error },
                    vector: { status: "error", error },
                    hybrid: { status: "error", error },
                  },
                  accessDeniedError: error,
                }
              : previous,
          );
          return;
        }
        setCompareSession((previous) => {
          if (!previous || previous.runId !== runId || previous.accessDeniedError) return previous;
          return {
            ...previous,
            columns: {
              ...previous.columns,
              [targetMode]: { status: "error", error },
            },
          };
        });
      },
    );
  };

  const runCompare = () => {
    if (!canRunRetrieval(query, scopes)) return;
    setSubmitted("");
    setGeneration((value) => value + 1);
    mutation.reset();
    setCompareStaleNotice(false);

    const runId = ++compareRunRef.current;
    const snapshot = { space, scopes: [...scopes], query };
    setCompareSession({
      runId,
      ...snapshot,
      changesKey,
      columns: {
        fts: { status: "loading" },
        vector: { status: "loading" },
        hybrid: { status: "loading" },
      },
      accessDeniedError: null,
    });
    for (const targetMode of COMPARE_MODES) {
      runCompareMode(runId, snapshot, targetMode);
    }
  };

  const retryCompareMode = (targetMode: CompareMode) => {
    if (!activeComparison || activeComparison.accessDeniedError) return;
    if (activeComparison.columns[targetMode].status !== "error") return;
    const runId = activeComparison.runId;
    const snapshot = {
      space: activeComparison.space,
      scopes: activeComparison.scopes,
      query: activeComparison.query,
    };
    setCompareSession((previous) => {
      if (!previous || previous.runId !== runId || previous.accessDeniedError) return previous;
      return {
        ...previous,
        columns: {
          ...previous.columns,
          [targetMode]: { status: "loading" },
        },
      };
    });
    runCompareMode(runId, snapshot, targetMode);
  };

  return (
    <Flex vertical gap="middle">
      <Card title="检索测试">
        <Flex vertical gap="middle">
          <Typography.Text type="secondary">
            选择当前空间内的知识库，检查哪些分块能回答你的问题；也可并排对比全文、向量与混合检索的前 5 条命中。仅展示检索结果，不生成回答。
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
              style={{ flex: 1, minWidth: 240 }}
              placeholder="例如：重启数据库前需要检查什么？"
              maxLength={2000}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidate();
              }}
              onPressEnter={runSingle}
            />
            <Select
              aria-label="检索方式"
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                setGeneration((v) => v + 1);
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
              disabled={!runnable}
              onClick={runSingle}
            >
              检索
            </Button>
            <Button
              loading={Boolean(analysis?.anyLoading)}
              disabled={!runnable}
              onClick={runCompare}
            >
              对比检索
            </Button>
          </Flex>
          <Typography.Text type="secondary">最多选择 20 个知识库；未选择时不会搜索其他知识库。</Typography.Text>
        </Flex>
      </Card>

      <Failure error={submitted === signature ? mutation.error : null} />
      {((submitted && submitted !== signature) || compareStaleNotice) && (
        <Alert type="info" showIcon message="内容或检索条件已变化，请重新检索。" />
      )}

      {activeComparison?.accessDeniedError ? (
        <Failure error={activeComparison.accessDeniedError} />
      ) : activeComparison && analysis ? (
        <Flex vertical gap="middle">
          {analysis.anyError && (
            <Alert
              type="warning"
              showIcon
              message="部分检索方式失败，已保留其余结果。可单独重试失败方式；全部三种方式成功后显示独占命中标记。"
            />
          )}
          <div className="compare-grid" aria-label="三种检索方式对比结果">
            {COMPARE_MODES.map((targetMode) => {
              const column = activeComparison.columns[targetMode];
              const entries = analysis.entriesByMode[targetMode];
              const label = COMPARE_MODE_LABELS[targetMode];
              return (
                <section key={targetMode} className="compare-column" aria-label={label}>
                  <Card
                    size="small"
                    title={label}
                    extra={
                      column.status === "success" ? (
                        <Typography.Text type="secondary">Top {entries.length}</Typography.Text>
                      ) : null
                    }
                  >
                    {column.status === "loading" && (
                      <Flex justify="center" style={{ padding: "24px 0" }}>
                        <Spin />
                      </Flex>
                    )}
                    {column.status === "error" && (
                      <Flex vertical gap="small">
                        <Failure error={column.error} />
                        <Button
                          size="small"
                          icon={<ReloadOutlined aria-hidden />}
                          onClick={() => retryCompareMode(targetMode)}
                        >
                          重试{label}
                        </Button>
                      </Flex>
                    )}
                    {column.status === "success" && entries.length === 0 && (
                      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={`${label}没有匹配结果`} />
                    )}
                    {column.status === "success" && entries.length > 0 && (
                      <Flex vertical gap="small">
                        {entries.map((entry) => (
                          <SearchHit
                            key={entry.match.key}
                            hit={entry.hit}
                            library={libraries.find((k) => k.scope_id === entry.hit.scope_id)?.value.title}
                            onOpen={onOpen}
                            rank={entry.rank}
                            matchBadge={
                              entry.match.badgeLabel
                                ? { label: entry.match.badgeLabel, color: badgeColor(entry.match.kind) }
                                : null
                            }
                            rankSummary={entry.match.rankSummary}
                            compact
                          />
                        ))}
                      </Flex>
                    )}
                  </Card>
                </section>
              );
            })}
          </div>
        </Flex>
      ) : null}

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
      {!submitted && !activeComparison && !compareStaleNotice && (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="输入问题，验证知识库的召回效果" />
      )}
    </Flex>
  );
}
