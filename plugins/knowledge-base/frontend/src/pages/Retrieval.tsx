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
import { SearchOutlined, SwapOutlined } from "@oceanbase/icons";
import { useCopy, useDocumentChanges, useRetrieve } from "../hooks";
import { MAX_COMPARE_SCOPES } from "../retrievalCompare";
import { isAccessDenied } from "../services";
import { useRetrievalCompare } from "../useRetrievalCompare";
import type { KB, Location } from "../types";
import { SearchHit } from "../components/SearchHit";
import { Failure } from "../components/Feedback";
import { RetrievalComparePanel } from "../components/RetrievalComparePanel";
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
  const copy = useCopy();
  const [scopes, setScopes] = useState<string[]>(initialScope ? [initialScope] : libraries.map((k) => k.scope_id));
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [comparing, setComparing] = useState(false);
  const [submitted, setSubmitted] = useState("");
  const [generation, setGeneration] = useState(0);
  const mutation = useRetrieve();
  const changes = useDocumentChanges(scopes);
  const compare = useRetrievalCompare(JSON.stringify(changes));
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const current = !comparing && submitted === signature;
  const hits = current ? mutation.data?.hits : undefined;
  const error = current ? mutation.error : null;
  const denied = [error, compare.accessDeniedError].find(isAccessDenied) as Error | undefined;
  const stale = comparing ? compare.staleNotice && !compare.validationError : submitted && submitted !== signature;
  const invalidate = () => {
    setGeneration((value) => value + 1);
    mutation.reset();
  };
  const invalidateAll = () => {
    invalidate();
    compare.clear({ showStaleNotice: true });
  };
  const search = () => {
    if (!query.trim() || !scopes.length || scopes.length > MAX_COMPARE_SCOPES || mutation.isPending) return;
    setComparing(false);
    compare.clear();
    setSubmitted(signature);
    mutation.mutate({ space, scopes, query, mode });
  };
  const runCompare = () => {
    mutation.reset();
    setComparing(true);
    compare.runCompare(space, scopes, query);
  };
  return (
    <Flex vertical gap="middle">
      <Card title={copy.cardTitle}>
        <Flex vertical gap="middle">
          <Typography.Text type="secondary">{copy.description}</Typography.Text>
          <Select
            aria-label={copy.kbSelectLabel}
            mode="multiple"
            optionFilterProp="label"
            value={scopes}
            onChange={(value) => {
              setScopes(value);
              invalidateAll();
            }}
            placeholder={copy.kbSelectPlaceholder}
            options={libraries.map((k) => ({ value: k.scope_id, label: k.value.title }))}
          />
          <Flex gap="small" wrap>
            <Input
              aria-label={copy.queryLabel}
              placeholder={copy.queryPlaceholder}
              maxLength={2000}
              style={{ flex: 1, minWidth: 220 }}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                invalidateAll();
              }}
              onPressEnter={search}
            />
            <Select
              aria-label={copy.modeLabel}
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                invalidate();
              }}
              options={(["hybrid", "fts", "vector"] as const).map((value) => ({ value, label: copy.modeNames[value] }))}
            />
            <Button
              type="primary"
              icon={<SearchOutlined aria-hidden />}
              loading={mutation.isPending}
              disabled={!query.trim() || !scopes.length || scopes.length > MAX_COMPARE_SCOPES}
              onClick={search}
            >
              {copy.searchButton}
            </Button>
            <Button icon={<SwapOutlined aria-hidden />} loading={comparing && compare.analysis.isLoadingAny} onClick={runCompare}>
              {copy.compareButton}
            </Button>
          </Flex>
          <Typography.Text type="secondary">{copy.scopeLimitHint}</Typography.Text>
          {compare.validationError && <Alert type="warning" showIcon message={copy.validation(compare.validationError)} />}
        </Flex>
      </Card>
      {denied ? (
        <Alert type="error" showIcon message={copy.accessDeniedNotice} description={denied.message} />
      ) : (
        <Failure error={error} />
      )}
      {stale && <Alert type="info" showIcon message={copy.criteriaChangedNotice} />}
      {hits && <Typography.Text type="secondary">{copy.singleHitCount(hits.length)}</Typography.Text>}
      {hits?.map((hit) => (
        <SearchHit
          key={`${hit.scope_id}:${hit.document.artifact_id}:${hit.document.revision}:${hit.chunk_id}`}
          hit={hit}
          library={libraries.find((k) => k.scope_id === hit.scope_id)?.value.title}
          onOpen={onOpen}
        />
      ))}
      {hits?.length === 0 && <Empty description={copy.singleNoMatches} />}
      {!comparing && !submitted && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={copy.singleEmptyPrompt} />}
      {comparing && compare.active && (
        <RetrievalComparePanel
          analysis={compare.analysis}
          modes={compare.modes}
          libraries={libraries}
          onRetry={compare.retryMode}
          onOpen={onOpen}
        />
      )}
    </Flex>
  );
}
