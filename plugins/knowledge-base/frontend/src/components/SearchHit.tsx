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
import type { ReactNode } from "react";
import { Button, Card, Space, Typography } from "@oceanbase/design";
import { useCopy, useHead } from "../hooks";
import { extractHitDocumentName } from "../retrievalCompare";
import { Markdown } from "./Markdown";
import type { Hit, Location } from "../types";
export function SearchHit({
  hit,
  library,
  onOpen,
  rank,
  className,
  children,
}: {
  hit: Hit;
  library?: string;
  onOpen(location: Location): void;
  rank?: number;
  className?: string;
  children?: ReactNode;
}) {
  const copy = useCopy();
  const document = useHead(hit.scope_id, hit.document.artifact_id);
  return (
    <Card
      className={className}
      title={
        <Space wrap>
          {rank && <Typography.Text strong>#{rank}</Typography.Text>}
          <Typography.Text>{extractHitDocumentName(hit, document.data?.content.title, copy.documentFallback)}</Typography.Text>
          <Typography.Text type="secondary">
            {library} · v{hit.document.revision}
          </Typography.Text>
        </Space>
      }
      extra={
        <Button
          size="small"
          onClick={() =>
            onOpen({
              scope: hit.scope_id,
              id: hit.document.artifact_id,
              revision: hit.document.revision,
              chunk: hit.chunk_id,
            })
          }
        >
          {copy.locateChunk}
        </Button>
      }
    >
      <Space direction="vertical" style={{ width: "100%" }}>
        <Typography.Text type="secondary">
          {document.data?.content.relative_path} {hit.heading_path.length > 0 && ` / ${hit.heading_path.join(" / ")}`}
          {hit.manually_modified ? ` · ${copy.manuallyModified}` : ""}
        </Typography.Text>
        {children}
        <Markdown controls={false} text={hit.text} />
      </Space>
    </Card>
  );
}
