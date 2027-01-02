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
import { Alert, Button, Card, Empty, Flex, Space, Spin, Tag, Typography } from "@oceanbase/design";
import { ReloadOutlined } from "@oceanbase/icons";
import { useHead } from "../hooks";
import { getRetrievalCopy, type Locale } from "../i18n";
import {
  COMPARE_MODES,
  extractHitDocumentName,
  type CompareAnalysis,
  type CompareMode,
  type CompareModesState,
  type HitComparison,
} from "../retrievalCompare";
import type { KB, Location } from "../types";
import { Markdown } from "./Markdown";

function CompareHitCard({
  mode,
  item,
  allSucceeded,
  libraryTitle,
  locale,
  highlighted,
  onHighlight,
  onOpen,
}: {
  mode: CompareMode;
  item: HitComparison;
  allSucceeded: boolean;
  libraryTitle?: string;
  locale: Locale;
  highlighted: boolean;
  onHighlight(key: string | null): void;
  onOpen(location: Location): void;
}) {
  const copy = getRetrievalCopy(locale);
  const { hit } = item;
  const head = useHead(hit.scope_id, hit.document.artifact_id);
  const documentName = extractHitDocumentName(hit, head.data?.content.title, copy.documentFallback);
  const openExactChunk = () =>
    onOpen({
      scope: hit.scope_id,
      id: hit.document.artifact_id,
      revision: hit.document.revision,
      chunk: hit.chunk_id,
    });

  return (
    <li className="compare-hit-item">
      <Card
        size="small"
        className={`compare-hit-card${highlighted ? " compare-hit-card--highlighted" : ""}`}
        data-compare-hit-key={item.key}
        data-compare-rank={item.rank}
        onMouseEnter={() => onHighlight(item.key)}
        onMouseLeave={() => onHighlight(null)}
        title={
          <Flex align="center" gap="small" className="compare-hit-header">
            <span className="compare-rank-badge" aria-label={`#${item.rank}`}>
              #{item.rank}
            </span>
            <Button
              type="link"
              size="small"
              className="compare-hit-title-btn"
              onClick={openExactChunk}
              onFocus={() => onHighlight(item.key)}
              onBlur={() => onHighlight(null)}
            >
              {documentName}
            </Button>
          </Flex>
        }
        extra={
          <Button size="small" onClick={openExactChunk}>
            {copy.locateChunk}
          </Button>
        }
      >
        <Flex vertical gap="small">
          <Typography.Text type="secondary" className="compare-hit-meta">
            {libraryTitle ? `${libraryTitle} · ` : ""}v{hit.document.revision}
            {hit.heading_path.length > 0 ? ` / ${hit.heading_path.join(" / ")}` : ""}
            {hit.manually_modified ? ` · ${copy.manuallyModified}` : ""}
          </Typography.Text>

          {item.kind !== "pending" && (
            <Flex wrap gap={4} align="center" className="compare-match-row">
              {item.kind === "all" && (
                <>
                  <Tag color="success">{copy.compare.allThreeBadge}</Tag>
                  {COMPARE_MODES.map((m) => (
                    <Tag key={m} color={m === mode ? "blue" : "default"}>
                      {copy.compare.rankSummaryLabel(m, item.ranks[m]!)}
                    </Tag>
                  ))}
                </>
              )}
              {item.kind === "shared" && (
                <>
                  {allSucceeded && <Tag color="processing">{copy.compare.sharedTwoBadge}</Tag>}
                  {item.matchedModes.map((m) => (
                    <Tag key={m} color={m === mode ? "blue" : "default"}>
                      {copy.compare.rankSummaryLabel(m, item.ranks[m]!)}
                    </Tag>
                  ))}
                </>
              )}
              {item.kind === "exclusive" && (
                <Tag color="warning">{copy.compare.exclusiveBadge(mode)}</Tag>
              )}
            </Flex>
          )}

          <div className="compare-hit-snippet">
            <Markdown controls={false} text={hit.text} />
          </div>
        </Flex>
      </Card>
    </li>
  );
}

function CompareColumn({
  mode,
  state,
  items,
  allSucceeded,
  libraries,
  locale,
  highlightedKey,
  onHighlight,
  onRetry,
  onOpen,
}: {
  mode: CompareMode;
  state: CompareModesState[CompareMode];
  items: HitComparison[];
  allSucceeded: boolean;
  libraries: KB[];
  locale: Locale;
  highlightedKey: string | null;
  onHighlight(key: string | null): void;
  onRetry(mode: CompareMode): void;
  onOpen(location: Location): void;
}) {
  const copy = getRetrievalCopy(locale);
  const modeTitle = copy.modeNames[mode];

  const statusTag =
    state.status === "loading" ? (
      <Tag color="processing">{copy.compare.statusLoading}</Tag>
    ) : state.status === "error" ? (
      <Tag color="error">{copy.compare.statusFailed}</Tag>
    ) : state.status === "success" ? (
      <Tag>{copy.compare.statusHits(items.length)}</Tag>
    ) : null;

  return (
    <section className="compare-column" data-compare-mode={mode} aria-label={modeTitle}>
      <Card
        size="small"
        className="compare-column-card"
        title={
          <Space size="small">
            <Typography.Text strong>{modeTitle}</Typography.Text>
            <Typography.Text type="secondary" code>
              {mode}
            </Typography.Text>
          </Space>
        }
        extra={statusTag}
      >
        {state.status === "loading" && (
          <Flex vertical align="center" justify="center" gap="small" className="compare-column-state">
            <Spin />
            <Typography.Text type="secondary">{copy.compare.searching}</Typography.Text>
          </Flex>
        )}

        {state.status === "error" && (
          <Flex vertical gap="middle" className="compare-column-error">
            <Alert
              type="error"
              showIcon
              message={copy.compare.statusFailed}
              description={state.error instanceof Error ? state.error.message : String(state.error)}
            />
            <div>
              <Button
                icon={<ReloadOutlined aria-hidden />}
                aria-label={copy.compare.retryModeAria(mode)}
                onClick={() => onRetry(mode)}
              >
                {copy.compare.retryMode}
              </Button>
            </div>
          </Flex>
        )}

        {state.status === "success" && items.length === 0 && (
          <div className="compare-column-state">
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                <Flex vertical gap={4}>
                  <Typography.Text strong>{copy.compare.noMatchesTitle}</Typography.Text>
                  <Typography.Text type="secondary">{copy.compare.noMatchesDescription}</Typography.Text>
                </Flex>
              }
            />
          </div>
        )}

        {state.status === "success" && items.length > 0 && (
          <ol className="compare-hit-list">
            {items.map((item) => (
              <CompareHitCard
                key={item.key}
                mode={mode}
                item={item}
                allSucceeded={allSucceeded}
                libraryTitle={libraries.find((k) => k.scope_id === item.hit.scope_id)?.value.title}
                locale={locale}
                highlighted={highlightedKey === item.key}
                onHighlight={onHighlight}
                onOpen={onOpen}
              />
            ))}
          </ol>
        )}
      </Card>
    </section>
  );
}

export function RetrievalComparePanel({
  analysis,
  modes,
  libraries,
  locale,
  onRetry,
  onOpen,
}: {
  analysis: CompareAnalysis;
  modes: CompareModesState;
  libraries: KB[];
  locale: Locale;
  onRetry(mode: CompareMode): void;
  onOpen(location: Location): void;
}) {
  const [highlightedKey, setHighlightedKey] = useState<string | null>(null);
  const copy = getRetrievalCopy(locale);

  return (
    <Flex vertical gap="middle" className="compare-panel">
      <Flex justify="space-between" align="center" wrap gap="small" className="compare-summary-bar">
        <Flex vertical gap={2}>
          <Typography.Text strong>{copy.compare.heading}</Typography.Text>
          <Typography.Text type="secondary">{copy.compare.topFiveHint}</Typography.Text>
        </Flex>
        {analysis.allSucceeded && (
          <Space wrap size={[6, 6]}>
            <Tag>{copy.compare.summaryUnique(analysis.summary.totalUnique)}</Tag>
            <Tag color="success">{copy.compare.summaryAllThree(analysis.summary.allThreeCount)}</Tag>
            <Tag color="processing">{copy.compare.summaryTwoModes(analysis.summary.twoModesCount)}</Tag>
            {analysis.summary.exclusiveCounts &&
              COMPARE_MODES.map((mode) => (
                <Tag key={mode} color="warning">
                  {copy.compare.exclusiveBadge(mode)} {analysis.summary.exclusiveCounts![mode]}
                </Tag>
              ))}
          </Space>
        )}
      </Flex>

      {!analysis.allSucceeded && (
        <Alert type="info" showIcon message={copy.compare.exclusiveWithheldNote} />
      )}

      <div className="compare-grid">
        {COMPARE_MODES.map((mode) => (
          <CompareColumn
            key={mode}
            mode={mode}
            state={modes[mode]}
            items={analysis.columns[mode]}
            allSucceeded={analysis.allSucceeded}
            libraries={libraries}
            locale={locale}
            highlightedKey={highlightedKey}
            onHighlight={setHighlightedKey}
            onRetry={onRetry}
            onOpen={onOpen}
          />
        ))}
      </div>
    </Flex>
  );
}
