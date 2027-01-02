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
import { Alert, Button, Card, Col, Empty, Flex, Row, Space, Spin, Tag, Typography } from "@oceanbase/design";
import { ReloadOutlined } from "@oceanbase/icons";
import { useCopy } from "../hooks";
import {
  COMPARE_MODES,
  type CompareAnalysis,
  type CompareMode,
  type CompareModesState,
  type HitComparison,
} from "../retrievalCompare";
import type { KB, Location } from "../types";
import { SearchHit } from "./SearchHit";

type Copy = ReturnType<typeof useCopy>;
type Props = {
  analysis: CompareAnalysis;
  modes: CompareModesState;
  libraries: KB[];
  onRetry(mode: CompareMode): void;
  onOpen(location: Location): void;
};

function MatchTags({ item, mode, allSucceeded, copy }: { item: HitComparison; mode: CompareMode; allSucceeded: boolean; copy: Copy }) {
  const { kind, matchedModes, ranks } = item;
  return (
    <Flex wrap gap={4}>
      {kind === "all" && <Tag color="success">{copy.compare.allThreeBadge}</Tag>}
      {kind === "shared" && allSucceeded && <Tag color="processing">{copy.compare.sharedTwoBadge}</Tag>}
      {kind === "exclusive" && <Tag color="warning">{copy.compare.exclusiveBadge(mode)}</Tag>}
      {matchedModes.length > 1 &&
        matchedModes.map((m) => (
          <Tag key={m} color={m === mode ? "blue" : undefined}>
            {copy.compare.rankSummaryLabel(m, ranks[m]!)}
          </Tag>
        ))}
    </Flex>
  );
}

function CompareColumn({ mode, analysis, modes, libraries, onRetry, onOpen }: Props & { mode: CompareMode }) {
  const copy = useCopy();
  const { status, error } = modes[mode];
  const items = analysis.columns[mode];
  const tag = {
    idle: null,
    loading: <Tag color="processing">{copy.compare.statusLoading}</Tag>,
    error: <Tag color="error">{copy.compare.statusFailed}</Tag>,
    success: <Tag>{copy.compare.statusHits(items.length)}</Tag>,
  }[status];
  return (
    <Card size="small" data-compare-mode={mode} aria-label={copy.modeNames[mode]} title={copy.modeNames[mode]} extra={tag}>
      <Flex vertical gap="small" align="stretch">
        {status === "loading" && <Spin />}
        {status === "error" && (
          <>
            <Alert type="error" showIcon message={copy.compare.statusFailed} description={error instanceof Error ? error.message : String(error)} />
            <Button icon={<ReloadOutlined aria-hidden />} onClick={() => onRetry(mode)}>
              {copy.compare.retryMode(mode)}
            </Button>
          </>
        )}
        {status === "success" && !items.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={copy.compare.noMatches} />}
        {items.map((item) => (
          <SearchHit
            key={item.key}
            className="compare-hit-card"
            hit={item.hit}
            rank={item.rank}
            library={libraries.find((k) => k.scope_id === item.hit.scope_id)?.value.title}
            onOpen={onOpen}
          >
            <MatchTags item={item} mode={mode} allSucceeded={analysis.allSucceeded} copy={copy} />
          </SearchHit>
        ))}
      </Flex>
    </Card>
  );
}

export function RetrievalComparePanel(props: Props) {
  const copy = useCopy();
  const { exclusiveCounts, totalUnique, allThreeCount, twoModesCount } = props.analysis.summary;
  return (
    <Flex vertical gap="middle" className="compare-panel">
      <Typography.Text strong>{copy.compare.heading}</Typography.Text>
      <Typography.Text type="secondary">{copy.compare.topFiveHint}</Typography.Text>
      {exclusiveCounts ? (
        <Space wrap size={[6, 6]}>
          <Tag>{copy.compare.summaryUnique(totalUnique)}</Tag>
          <Tag color="success">{`${copy.compare.allThreeBadge} ${allThreeCount}`}</Tag>
          <Tag color="processing">{`${copy.compare.sharedTwoBadge} ${twoModesCount}`}</Tag>
          {COMPARE_MODES.map((mode) => (
            <Tag key={mode} color="warning">{`${copy.compare.exclusiveBadge(mode)} ${exclusiveCounts[mode]}`}</Tag>
          ))}
        </Space>
      ) : (
        <Alert type="info" showIcon message={copy.compare.exclusiveWithheldNote} />
      )}
      <Row gutter={[16, 16]}>
        {COMPARE_MODES.map((mode) => (
          <Col key={mode} xs={24} lg={8}>
            <CompareColumn mode={mode} {...props} />
          </Col>
        ))}
      </Row>
    </Flex>
  );
}
