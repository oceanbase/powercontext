/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { PageFeedback } from "@/components/ui/feedback";
import { Textarea } from "@/components/ui/textarea";
import type {
  ArtifactReference,
  MemoryContext,
  WriteRecord,
} from "../generated/ipc";
import type { Language } from "./messages";

type Draft = {
  id: number;
  target: MemoryContext;
  serviceName: string;
  scopeTitle: string;
  editedArtifact?: ArtifactReference;
  phase: "pending" | "unknown" | "failed" | "unconfirmed";
  acknowledged: boolean;
} & (
  | { text: string; discardedFingerprint?: never }
  | { text: null; discardedFingerprint: { length: number; hash: bigint } }
);

function fingerprint(text: string) {
  // FNV-1a over UTF-16 code units. A collision can only keep the retry guard on.
  let hash = 0xcbf29ce484222325n;
  for (let index = 0; index < text.length; index++) {
    hash = BigInt.asUintN(
      64,
      (hash ^ BigInt(text.charCodeAt(index))) * 0x100000001b3n,
    );
  }
  return hash;
}

export type RetryTarget = Pick<
  MemoryContext,
  "connectionId" | "endpoint" | "serverId" | "generation" | "scopeId"
>;

function normalizeEndpoint(endpoint: string) {
  const trimmed = endpoint.trim().replace(/\/+$/, "");
  return trimmed === "—" ? "" : trimmed;
}

function sameRetryTarget(recorded: MemoryContext, current: RetryTarget) {
  if (recorded.scopeId !== current.scopeId) return false;
  if (
    recorded.connectionId === current.connectionId &&
    recorded.generation === current.generation
  ) {
    return true;
  }
  const recordedServerId = recorded.serverId?.trim() || null;
  const currentServerId = current.serverId?.trim() || null;
  if (recordedServerId || currentServerId) {
    return recordedServerId === currentServerId;
  }
  if (recorded.connectionId !== current.connectionId) return false;
  const recordedEndpoint = normalizeEndpoint(recorded.endpoint);
  const currentEndpoint = normalizeEndpoint(current.endpoint);
  if (recordedEndpoint && currentEndpoint) {
    return recordedEndpoint === currentEndpoint;
  }
  return true;
}

function requiresCheck(draft: Draft) {
  return (
    !draft.acknowledged &&
    (draft.phase === "unknown" || draft.phase === "unconfirmed")
  );
}

export function useMemorySubmissions() {
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const sequence = useRef(0);

  function begin(
    text: string,
    target: MemoryContext,
    serviceName: string,
    scopeTitle: string,
    editedArtifact?: ArtifactReference,
  ) {
    const id = ++sequence.current;
    setDrafts((current) => [
      ...current,
      {
        id,
        text,
        target,
        serviceName,
        scopeTitle,
        editedArtifact,
        phase: "pending",
        acknowledged: false,
      },
    ]);
    return (record: WriteRecord | null, dispatched?: boolean) => {
      // A late receipt can only update the draft that started this write.
      setDrafts((current) =>
        current.flatMap((draft) => {
          if (draft.id !== id) return [draft];
          if (record?.status === "succeeded") return [];
          return [
            {
              ...draft,
              target: record?.context ?? draft.target,
              phase:
                record?.status ??
                (dispatched === false ? "failed" : "unconfirmed"),
            },
          ];
        }),
      );
    };
  }

  function acknowledge(id: number) {
    setDrafts((current) =>
      current.flatMap((draft) => {
        if (draft.id !== id || !requiresCheck(draft)) return [draft];
        return draft.text === null ? [] : [{ ...draft, acknowledged: true }];
      }),
    );
  }

  function discard(id: number) {
    setDrafts((current) =>
      current.flatMap((draft) => {
        if (draft.id !== id || draft.text === null || draft.phase === "pending")
          return [draft];
        if (!requiresCheck(draft)) return [];
        const normalized = draft.text.trim();
        return [
          {
            ...draft,
            text: null,
            discardedFingerprint: {
              length: normalized.length,
              hash: fingerprint(normalized),
            },
          },
        ];
      }),
    );
  }

  function blocksRetry(
    target: RetryTarget,
    text: string,
    editedArtifact?: ArtifactReference,
  ) {
    const normalized = text.trim();
    let matchFingerprint: bigint | undefined;
    return drafts.some((draft) => {
      if (!requiresCheck(draft) || !sameRetryTarget(draft.target, target))
        return false;
      if (
        draft.editedArtifact?.artifact_id !== editedArtifact?.artifact_id ||
        draft.editedArtifact?.revision !== editedArtifact?.revision
      )
        return false;
      if (draft.text !== null) return draft.text.trim() === normalized;
      if (draft.discardedFingerprint.length !== normalized.length) return false;
      matchFingerprint ??= fingerprint(normalized);
      return matchFingerprint === draft.discardedFingerprint.hash;
    });
  }

  return { drafts, begin, acknowledge, discard, blocksRetry };
}

export type MemorySubmissions = ReturnType<typeof useMemorySubmissions>;

const recoveryCopy = {
  zh: {
    label: "恢复记忆提交",
    pending: "正在保存记忆",
    failed: "记忆未保存",
    unknown: "记忆保存结果未知",
    copy: "复制恢复副本",
    discard: "丢弃恢复副本",
    acknowledge: "已核对，允许再次提交",
    service: "原服务：",
    space: "原空间：",
    edited: "编辑的记忆及版本：",
    check: "再次提交前，请在原服务和空间中搜索这条记忆。",
    discarded: "恢复副本已丢弃。再次提交相同内容前，请在原服务和空间中核对。",
    copied: "已复制恢复内容。",
    clipboardUnavailable: "无法访问剪贴板。请选中文本并手动复制。",
  },
  en: {
    label: "Recover a memory submission",
    pending: "Saving memory",
    failed: "Memory was not saved",
    unknown: "Memory save outcome is unknown",
    copy: "Copy recovery text",
    discard: "Discard recovery copy",
    acknowledge: "I checked. Allow another submission",
    service: "Original service: ",
    space: "Original space: ",
    edited: "Edited memory and revision: ",
    check:
      "Search for this memory in its original service and space before submitting it again.",
    discarded:
      "Recovery copy discarded. Check the original service and space before submitting the same text again.",
    copied: "Recovery text copied.",
    clipboardUnavailable:
      "Clipboard unavailable. Select the text to copy it manually.",
  },
} as const;

const recoveryKind = {
  pending: "loading",
  failed: "error",
  unknown: "warning",
} as const;

export function MemoryWriteRecovery({
  submissions,
  language,
}: {
  submissions: MemorySubmissions;
  language: Language;
}) {
  return submissions.drafts.map((draft) => (
    <MemoryRecoveryNotice
      key={draft.id}
      draft={draft}
      language={language}
      onAcknowledge={() => submissions.acknowledge(draft.id)}
      onDiscard={() => submissions.discard(draft.id)}
    />
  ));
}

function MemoryRecoveryNotice({
  draft,
  language,
  onAcknowledge,
  onDiscard,
}: {
  draft: Draft;
  language: Language;
  onAcknowledge: () => void;
  onDiscard: () => void;
}) {
  const [clipboardStatus, setClipboardStatus] = useState<
    "copied" | "clipboardUnavailable"
  >();
  const noticeRef = useRef<HTMLElement>(null);
  const focusNoticeAfterDiscard = useRef(false);
  const t = recoveryCopy[language];
  const phase = draft.phase === "unconfirmed" ? "unknown" : draft.phase;
  const pending = draft.phase === "pending";
  const needsCheck = requiresCheck(draft);

  useEffect(() => {
    if (draft.text === null && focusNoticeAfterDiscard.current) {
      focusNoticeAfterDiscard.current = false;
      noticeRef.current?.focus();
    }
  }, [draft.text]);

  function discardCopy() {
    if (needsCheck) focusNoticeAfterDiscard.current = true;
    onDiscard();
  }

  async function copy() {
    if (draft.text === null) return;
    try {
      await navigator.clipboard.writeText(draft.text);
      setClipboardStatus("copied");
    } catch {
      setClipboardStatus("clipboardUnavailable");
    }
  }

  return (
    <section ref={noticeRef} tabIndex={-1} aria-label={t.label}>
      <PageFeedback
        compact
        kind={recoveryKind[phase]}
        title={t[phase]}
        action={
          <>
            {draft.text !== null && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => void copy()}
              >
                {t.copy}
              </Button>
            )}
            {!pending && draft.text !== null && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={discardCopy}
              >
                {t.discard}
              </Button>
            )}
            {needsCheck && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onAcknowledge}
              >
                {t.acknowledge}
              </Button>
            )}
          </>
        }
      >
        <p>
          {t.service}
          {draft.serviceName} · {draft.target.endpoint}
        </p>
        <p>
          {t.space}
          {draft.scopeTitle} ({draft.target.scopeId})
        </p>
        {draft.editedArtifact && (
          <p>
            {t.edited}
            {draft.editedArtifact.artifact_id} · {draft.editedArtifact.revision}
          </p>
        )}
        {(draft.target.serverId || draft.target.principal) && (
          <p>
            {[draft.target.serverId, draft.target.principal?.id]
              .filter(Boolean)
              .join(" · ")}
          </p>
        )}
        {needsCheck && <p>{draft.text === null ? t.discarded : t.check}</p>}
        {draft.text !== null && (
          <>
            <Textarea
              rows={2}
              aria-label={t.label}
              value={draft.text}
              readOnly
            />
            {clipboardStatus && <p>{t[clipboardStatus]}</p>}
          </>
        )}
      </PageFeedback>
    </section>
  );
}
