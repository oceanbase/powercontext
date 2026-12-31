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
import { Alert, Button, Card, Empty, Flex, Input, Select, Typography } from "@oceanbase/design";
import { BarChartOutlined, SearchOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useRetrieve } from "../hooks";
import { ApiError, isForbidden } from "../services";
import { retrievalModes, type KB, type Location, type RetrievalMode } from "../types";
import { hitKey, SearchHit } from "../components/SearchHit";
import { RetrievalComparison, modeNames } from "../components/RetrievalComparison";
import { Failure } from "../components/Feedback";

type Submission = { signature: string; view: "single" | "compare" | "denied" };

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
  const [mode, setMode] = useState<RetrievalMode>("hybrid");
  const [submitted, setSubmitted] = useState<Submission>();
  const [generation, setGeneration] = useState(0);
  const searches = { fts: useRetrieve("fts"), vector: useRetrieve("vector"), hybrid: useRetrieve("hybrid") };
  const changes = useDocumentChanges(scopes);
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const view = submitted?.signature === signature ? submitted.view : undefined;
  const single = view === "single" ? searches[mode] : undefined;
  const hits = single?.data;
  const valid = !!query.trim() && scopes.length > 0 && scopes.length <= 20;
  // Reset detaches each mutation observer, including its callbacks, from any in-flight request.
  const reset = () => retrievalModes.forEach((key) => searches[key].reset());
  const invalidate = () => {
    if (!view) return;
    setGeneration((value) => value + 1);
    reset();
  };
  const search = (key: RetrievalMode, limit: number) => {
    searches[key].mutate(
      { space, scopes, query, limit },
      {
        onError(error) {
          // The plugin also reports an inaccessible space as "Space not found".
          if (isForbidden(error) || (error instanceof ApiError && error.status === 404)) {
            reset();
            setSubmitted({ signature, view: "denied" });
          }
        },
      },
    );
  };
  const compare = (key: RetrievalMode) => search(key, 5);
  const submit = (kind: "single" | "compare") => {
    if (!valid) return;
    reset();
    setSubmitted({ signature, view: kind });
    if (kind === "single") search(mode, 10);
    else retrievalModes.forEach(compare);
  };
  return (
    <Flex vertical gap="middle">
      <Card title="检索测试">
        <Flex vertical gap="middle">
          <Typography.Text type="secondary">
            选择当前空间内的 1–20 个知识库。检索仅展示命中分块，不生成回答。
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
              style={{ flex: "1 1 240px" }}
              placeholder="例如：重启数据库前需要检查什么？"
              maxLength={2000}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidate();
              }}
              onPressEnter={() => {
                if (!single?.isPending) submit("single");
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
              options={retrievalModes.map((value) => ({ value, label: `${modeNames[value]}检索` }))}
            />
            <Button
              type="primary"
              icon={<SearchOutlined aria-hidden />}
              loading={single?.isPending}
              disabled={!valid}
              onClick={() => submit("single")}
            >
              检索
            </Button>
            <Button
              icon={<BarChartOutlined aria-hidden />}
              loading={view === "compare" && retrievalModes.some((key) => searches[key].isPending)}
              disabled={!valid}
              onClick={() => submit("compare")}
            >
              对比
            </Button>
          </Flex>
          <Typography.Text type={scopes.length > 20 ? "danger" : "secondary"}>
            {scopes.length > 20
              ? `已选择 ${scopes.length} 个知识库，请减少到 20 个以内。`
              : "按回车使用所选方式检索。点击“对比”查看全文、向量和混合检索各自排名前 5 的分块。"}
          </Typography.Text>
        </Flex>
      </Card>
      <Failure error={single?.error} />
      {submitted && !view && (
        <Alert type="info" showIcon message="内容或检索条件已变化，请重新检索。" />
      )}
      {view === "denied" && (
        <Alert type="warning" showIcon message="无法访问所选空间或知识库，已清空结果。请检查权限或重新选择知识库。" />
      )}
      {view === "compare" && (
        <RetrievalComparison searches={searches} libraries={libraries} onRetry={compare} onOpen={onOpen} />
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
      {!submitted && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="输入问题，验证知识库的召回效果" />}
    </Flex>
  );
}
