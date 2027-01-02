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
import type { DesktopState } from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionError } from "./connection-messages";
import {
  canAttemptOperation,
  connectionPrincipal,
  refreshConnectionState,
} from "./context";
import type { MemorySubmissions } from "./memory-submissions";
import { messages, type Language } from "./messages";
import { ConnectionRequiredGuide } from "./ConnectionRequiredGuide";
import { MemoryWorkspaceContent } from "./MemoryWorkspaceContent";
import {
  previewDataScopeId,
  previewWorkspaceMemoryCount,
} from "./preview-data";

type Props = {
  state: DesktopState | null;
  language: Language;
  onState?: (state: DesktopState, readError?: unknown) => boolean | void;
  submissions?: MemorySubmissions;
  onManageConnections?: () => void;
  onOpenExistingServer?: () => void;
  onOpenLocalServer?: () => void;
  contextPending?: boolean;
  onDraftChange?: (dirty: boolean) => void;
  preview?: boolean;
};

function InterruptedMemoryWorkspace({
  retryGeneration,
  language,
  contextPending,
  onState,
}: {
  retryGeneration: number;
  language: Language;
  contextPending: boolean;
  onState?: (state: DesktopState, readError?: unknown) => boolean | void;
}) {
  const t = messages[language];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const request = useRef(0);

  useEffect(() => {
    setError(null);
    return () => {
      request.current++;
      setBusy(false);
    };
  }, [retryGeneration]);

  async function retryRead() {
    if (contextPending || busy) return;
    const ticket = ++request.current;
    setBusy(true);
    try {
      const next = await desktopApi.retryConnection(retryGeneration);
      // App reconciles native generations even after navigation unmounts this page.
      onState?.(next);
    } catch (failure) {
      if (ticket !== request.current) return;
      setError(failure);
      if (!onState) return;
      await refreshConnectionState((next) => {
        if (ticket !== request.current) return;
        setBusy(false);
        onState(next, failure);
      });
    } finally {
      if (ticket === request.current) setBusy(false);
    }
  }

  return (
    <PageFeedback
      kind="error"
      title={
        error == null
          ? t.interruptedConnection
          : connectionError(error, language)
      }
      action={
        <Button
          size="sm"
          variant="outline"
          disabled={busy || contextPending}
          onClick={() => void retryRead()}
        >
          {t.retryRead}
        </Button>
      }
    />
  );
}

/**
 * The memory route has one UI. During frontend development the active scope
 * only supplies fixture data; it never selects a different page implementation.
 */
export function MemoryWorkspace({
  state,
  language,
  onState,
  submissions,
  onManageConnections,
  onOpenExistingServer,
  onOpenLocalServer,
  contextPending = false,
  onDraftChange,
  preview = false,
}: Props) {
  if (!state) return null;

  const active = state.active;
  if (state.retryGeneration !== undefined) {
    return (
      <InterruptedMemoryWorkspace
        retryGeneration={state.retryGeneration}
        language={language}
        contextPending={contextPending}
        onState={onState}
      />
    );
  }
  if (!active?.scope && canAttemptOperation(active?.report, "list_scopes")) {
    const t = messages[language];
    return (
      <PageFeedback kind="empty" title={t.chooseSpace}>
        <p>{t.chooseSpaceHint}</p>
      </PageFeedback>
    );
  }
  if (!active?.scope) {
    return (
      <ConnectionRequiredGuide
        title={
          language === "zh"
            ? "暂无可访问的记忆空间"
            : "No accessible memory spaces"
        }
        language={language}
        onDeploy={onOpenLocalServer}
        onConnect={onOpenExistingServer ?? onManageConnections ?? (() => {})}
      />
    );
  }

  if (contextPending) return null;

  const activeProfile = state.profiles.find(
    (profile) => profile.id === active.connectionId,
  );
  const fixtureCount =
    preview && active.scope.scope_id === previewDataScopeId
      ? previewWorkspaceMemoryCount
      : 0;

  const principal = connectionPrincipal(active.report);
  // Scope and identity also delimit private read results during a state refresh.
  const target = JSON.stringify([
    active.generation,
    active.connectionId,
    active.scope.scope_id,
    active.report.connectionIdentity?.value?.server_id ??
      active.report.discovery?.server?.server_id,
    principal?.type,
    principal?.id,
  ]);
  return (
    <MemoryWorkspaceContent
      key={preview ? "preview" : target}
      language={language}
      scopeId={active.scope.scope_id}
      scopeTitle={active.scope.title}
      serviceName={activeProfile?.name ?? active.connectionId}
      serviceEndpoint={activeProfile?.endpoint ?? "—"}
      initialCount={fixtureCount}
      nativeContext={preview ? undefined : active}
      onState={onState}
      submissions={submissions}
      onDraftChange={onDraftChange}
    />
  );
}
