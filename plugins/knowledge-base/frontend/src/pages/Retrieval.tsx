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
import { useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Empty, Flex, Input, Select, Typography } from "@oceanbase/design";
import { SearchOutlined, SwapOutlined } from "@oceanbase/icons";
import { useDocumentChanges, useHostContext, useRetrieve } from "../hooks";
import { getRetrievalCopy, resolveLocale } from "../i18n";
import { MAX_COMPARE_SCOPES } from "../retrievalCompare";
import { isAccessDenied } from "../services";
import { useRetrievalCompare } from "../useRetrievalCompare";
import type { KB, Location } from "../types";
import { Failure } from "../components/Feedback";
import { RetrievalComparePanel } from "../components/RetrievalComparePanel";
import { SearchHit } from "../components/SearchHit";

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
  const host = useHostContext();
  const locale = resolveLocale(host.data?.language);
  const copy = getRetrievalCopy(locale);

  const [scopes, setScopes] = useState<string[]>(initialScope ? [initialScope] : libraries.map((k) => k.scope_id));
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [view, setView] = useState<"single" | "compare">("single");
  const [submitted, setSubmitted] = useState("");
  const [generation, setGeneration] = useState(0);
  const mutation = useRetrieve();
  const changes = useDocumentChanges(scopes);
  const documentChangeSignature = JSON.stringify(changes);
  const signature = JSON.stringify({ space, scopes, query, mode, generation, changes });
  const hits = view === "single" && submitted === signature ? mutation.data?.hits : undefined;

  const compare = useRetrievalCompare({
    space,
    scopes,
    query,
    documentChangeSignature,
  });

  const prevSpaceRef = useRef(space);
  useEffect(() => {
    if (prevSpaceRef.current !== space) {
      prevSpaceRef.current = space;
      setScopes(initialScope ? [initialScope] : libraries.map((k) => k.scope_id));
      setSubmitted("");
      setGeneration((value) => value + 1);
      mutation.reset();
    }
  }, [space, initialScope, libraries, mutation]);

  const invalidateSingle = () => {
    setGeneration((value) => value + 1);
    mutation.reset();
  };

  const invalidateAll = (showStaleNotice = true) => {
    invalidateSingle();
    compare.clear({ showStaleNotice });
  };

  const runSingleSearch = () => {
    if (!query.trim() || !scopes.length || scopes.length > MAX_COMPARE_SCOPES || mutation.isPending) return;
    setView("single");
    compare.clear({ showStaleNotice: false });
    setSubmitted(signature);
    mutation.mutate({ space, scopes, query, mode });
  };

  const runCompare = () => {
    invalidateSingle();
    setSubmitted("");
    setView("compare");
    compare.runCompare();
  };

  const singleError = view === "single" && submitted === signature ? mutation.error : null;
  const accessDenied = isAccessDenied(singleError) || isAccessDenied(compare.accessDeniedError);
  const scopeLimitWarning =
    scopes.length > MAX_COMPARE_SCOPES
      ? copy.validation({ code: "too_many_scopes", count: scopes.length, max: MAX_COMPARE_SCOPES })
      : null;
  const inlineValidation = compare.validationError ? copy.validation(compare.validationError) : scopeLimitWarning;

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
              invalidateAll(true);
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
                invalidateAll(true);
              }}
              onPressEnter={runSingleSearch}
            />
            <Select
              aria-label={copy.modeLabel}
              value={mode}
              style={{ minWidth: 130 }}
              onChange={(value) => {
                setMode(value);
                invalidateSingle();
              }}
              options={[
                { value: "hybrid", label: copy.modeNames.hybrid },
                { value: "fts", label: copy.modeNames.fts },
                { value: "vector", label: copy.modeNames.vector },
              ]}
            />
            <Button
              type="primary"
              icon={<SearchOutlined aria-hidden />}
              loading={mutation.isPending}
              disabled={!query.trim() || !scopes.length || scopes.length > MAX_COMPARE_SCOPES}
              onClick={runSingleSearch}
            >
              {copy.searchButton}
            </Button>
            <Button
              icon={<SwapOutlined aria-hidden />}
              loading={view === "compare" && compare.analysis.isLoadingAny}
              onClick={runCompare}
            >
              {copy.compareButton}
            </Button>
          </Flex>
          <Typography.Text type="secondary">{copy.scopeLimitHint}</Typography.Text>
          {inlineValidation && <Alert type="warning" showIcon message={inlineValidation} />}
        </Flex>
      </Card>

      {accessDenied ? (
        <Alert
          type="error"
          showIcon
          message={copy.accessDeniedNotice}
          description={
            (singleError || compare.accessDeniedError) instanceof Error
              ? (singleError || compare.accessDeniedError as Error).message
              : String(singleError || compare.accessDeniedError)
          }
        />
      ) : (
        <Failure error={singleError} />
      )}

      {view === "single" && submitted && submitted !== signature && (
        <Alert type="info" showIcon message={copy.criteriaChangedNotice} />
      )}
      {view === "compare" && compare.staleNotice && !compare.active && !inlineValidation && (
        <Alert type="info" showIcon message={copy.criteriaChangedNotice} />
      )}

      {view === "single" && (
        <>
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
          {!submitted && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={copy.singleEmptyPrompt} />}
        </>
      )}

      {view === "compare" && compare.active && (
        <RetrievalComparePanel
          analysis={compare.analysis}
          modes={compare.modes}
          libraries={libraries}
          locale={locale}
          onRetry={compare.retryMode}
          onOpen={onOpen}
        />
      )}
    </Flex>
  );
}
