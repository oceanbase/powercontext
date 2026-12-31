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
import { Alert, Button, Card, Empty, Flex, Input, Select, Spin, Typography } from "@oceanbase/design";
import { SearchOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useRetrieve } from "../hooks";
import { isForbidden, isNotFound } from "../services";
import type { KB, Location } from "../types";
import { SearchHit } from "../components/SearchHit";
import { Failure } from "../components/Feedback";
import { compareModes, hitKey, matchRanks, type CompareMode } from "../compare";
const labels: Record<CompareMode, string> = { fts: "全文检索", vector: "向量检索", hybrid: "混合检索" };
const short: Record<CompareMode, string> = { fts: "全文", vector: "向量", hybrid: "混合" };
// Retrieval hides inaccessible spaces with a 404.
const refused = (error: unknown) => isForbidden(error) || isNotFound(error);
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
  const [compared, setCompared] = useState("");
  const mutation = useRetrieve();
  const runs = { fts: useRetrieve(), vector: useRetrieve(), hybrid: useRetrieve() };
  const changes = useDocumentChanges(scopes);
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const target = JSON.stringify({ space, scopes, query, changes });
  const hits = submitted === signature ? mutation.data?.hits : undefined;
  const comparing = !!compared && compared === target;
  const denied = comparing && compareModes.some((m) => refused(runs[m].error));
  const complete = compareModes.every((m) => runs[m].isSuccess);
  const ranks = matchRanks(Object.fromEntries(compareModes.map((m) => [m, runs[m].data?.hits])));
  const invalid = !query.trim() || !scopes.length || scopes.length > 20;
  const invalidate = () => {
    setGeneration((value) => value + 1);
    mutation.reset();
  };
  const clearComparison = () => {
    setCompared("");
    for (const m of compareModes) runs[m].reset();
  };
  const search = () => {
    if (compared && (!comparing || denied || compareModes.some((m) => runs[m].isPending))) clearComparison();
    setSubmitted(signature);
    mutation.mutate({ space, scopes, query, mode }, { onError: (error) => refused(error) && clearComparison() });
  };
  const compare = (modes: readonly CompareMode[]) => {
    if (submitted && (submitted !== signature || !mutation.isSuccess)) {
      setSubmitted("");
      mutation.reset();
    }
    setCompared(target);
    for (const m of modes)
      runs[m].mutate(
        { space, scopes, query, mode: m, limit: 5 },
        { onError: (error) => refused(error) && mutation.reset() },
      );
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
              clearComparison();
            }}
            placeholder="选择知识库"
            options={libraries.map((k) => ({ value: k.scope_id, label: k.value.title }))}
          />
          <Flex gap="small">
            <Input
              aria-label="检索问题"
              placeholder="例如：重启数据库前需要检查什么？"
              maxLength={2000}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidate();
                clearComparison();
              }}
              onPressEnter={() => {
                if (!invalid && !mutation.isPending) search();
              }}
            />
            <Select
              aria-label="检索方式"
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                invalidate();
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
              disabled={invalid}
              onClick={search}
            >
              检索
            </Button>
            <Button disabled={invalid} onClick={() => compare(compareModes)}>
              对比三种方式
            </Button>
          </Flex>
          <Typography.Text type="secondary">最多选择 20 个知识库；未选择时不会搜索其他知识库。</Typography.Text>
        </Flex>
      </Card>
      <Failure error={submitted === signature ? mutation.error : null} />
      {((submitted && submitted !== signature) || (compared && !comparing)) && (
        <Alert type="info" showIcon message="内容或检索条件已变化，请重新检索。" />
      )}
      {denied && <Alert type="warning" showIcon message="无权检索所选知识库或登录已过期，已清除检索结果。" />}
      {comparing && !denied && (
        <div className="compare-grid">
          {compareModes.map((m) => {
            const run = runs[m];
            return (
              <section key={m} aria-label={`${labels[m]}结果`}>
                <Flex vertical gap="small">
                  <Typography.Title level={5}>{labels[m]} · 前 5</Typography.Title>
                  {run.isPending && <Spin />}
                  {run.isError && (
                    <Alert
                      type="error"
                      showIcon
                      message={`${labels[m]}失败：${run.error.message}`}
                      action={
                        <Button size="small" onClick={() => compare([m])}>
                          重试{labels[m]}
                        </Button>
                      }
                    />
                  )}
                  {run.data?.hits.length === 0 && <Empty description="没有匹配结果" />}
                  {run.data?.hits.map((hit, index) => {
                    const found = ranks.get(hitKey(hit))!;
                    const matched = compareModes.filter((other) => found[other]);
                    return (
                      <SearchHit
                        key={hitKey(hit)}
                        hit={hit}
                        rank={index + 1}
                        library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
                        onOpen={onOpen}
                      >
                        <Typography.Text type="secondary">
                          {complete && matched.length === 1
                            ? `仅${labels[m]}命中`
                            : matched.map((other) => `${short[other]} #${found[other]}`).join(" · ")}
                        </Typography.Text>
                      </SearchHit>
                    );
                  })}
                </Flex>
              </section>
            );
          })}
        </div>
      )}
      {hits && <Typography.Text type="secondary">找到 {hits.length} 个相关分块</Typography.Text>}
      {hits?.map((hit) => (
        <SearchHit
          key={hitKey(hit)}
          hit={hit}
          library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
          onOpen={onOpen}
        />
      ))}
      {hits?.length === 0 && <Empty description="没有匹配结果，请调整关键词或知识库范围" />}
      {!submitted && !compared && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="输入问题，验证知识库的召回效果" />}
    </Flex>
  );
}
