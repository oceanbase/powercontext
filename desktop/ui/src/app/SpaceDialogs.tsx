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

import { useEffect, useEffectEvent, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { PageFeedback } from "@/components/ui/feedback";
import { Field, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import type { DesktopState, ScopeDescriptor } from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import {
  connectionError,
  connectionErrorCode,
  operationRestriction,
} from "./connection-messages";
import {
  connectionEndpointKey,
  canAttemptOperation,
  refreshConnectionState,
} from "./context";
import type { Language } from "./messages";
import { previewScopes } from "./preview-data";

const NO_PARENT_VALUE = "__none__";
const MAX_TITLE_LENGTH = 256;
const MAX_SUMMARY_LENGTH = 2000;

type PendingCreation = {
  target: string;
  title: string;
  summary: string;
  parent: string;
  // Only an unresolved write needs a replay key.
  key?: string;
};

type PendingRename = {
  version: number;
  submitted?: { title: string; summary: string };
  title: string;
  summary: string;
};

export type PendingCreations = Map<string, PendingCreation>;
export type PendingRenames = Map<string, PendingRename>;

type SpaceStateHandler = (state: DesktopState, uncertain?: boolean) => void;

function connectionTarget(state: DesktopState | null) {
  const active = state?.active;
  const profile = state?.profiles.find(
    (item) => item.id === active?.connectionId,
  );
  const report = active?.report;
  const identity = report?.connectionIdentity?.value;
  // Match the native mutation boundary. Discovery alone does not verify the account.
  if (!profile || !report?.compatibilityVerified || !identity?.server_id)
    return JSON.stringify([active?.connectionId, active?.generation]);
  return JSON.stringify([
    profile.id,
    connectionEndpointKey(profile.endpoint),
    identity.server_id,
    identity.authentication,
    identity.access_mode,
    identity.principal?.type,
    identity.principal?.id,
  ]);
}

export function renameTarget(state: DesktopState | null, scopeId: string) {
  return JSON.stringify([connectionTarget(state), scopeId]);
}

function confirmsRename(scope: ScopeDescriptor, attempt: PendingRename) {
  return (
    scope.title === attempt.submitted?.title &&
    scope.summary === attempt.submitted.summary
  );
}

function createIdempotencyKey(): string {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return `desktop-scope-${globalThis.crypto.randomUUID()}`;
  }
  return `desktop-scope-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function isDispatchedFailure(error: unknown): boolean {
  return (
    !!error &&
    typeof error === "object" &&
    "dispatched" in error &&
    Boolean((error as { dispatched?: unknown }).dispatched)
  );
}

function mergeUniqueScopes(
  base: ScopeDescriptor[],
  activeScope: ScopeDescriptor | null | undefined,
): ScopeDescriptor[] {
  const seen = new Set<string>();
  const result: ScopeDescriptor[] = [];
  for (const candidate of base) {
    if (seen.has(candidate.scope_id)) continue;
    seen.add(candidate.scope_id);
    if (activeScope && candidate.scope_id === activeScope.scope_id) {
      result.push(activeScope);
    } else {
      result.push(candidate);
    }
  }
  if (activeScope && !seen.has(activeScope.scope_id)) {
    result.push(activeScope);
  }
  return result;
}

function isUncertainDispatchedFailure(error: unknown): boolean {
  if (!isDispatchedFailure(error)) return false;
  const code = connectionErrorCode(error);
  return (
    code === "stale_context" ||
    code === "timeout" ||
    code === "network" ||
    code === "server" ||
    code === "invalid_response" ||
    code === "response_too_large"
  );
}

function localizedLabel(
  busy: boolean,
  zh: boolean,
  busyZh: string,
  busyEn: string,
  idleZh: string,
  idleEn: string,
): string {
  if (busy) return zh ? busyZh : busyEn;
  return zh ? idleZh : idleEn;
}

function getCreateTitleError(
  submitted: boolean,
  normalizedTitle: string,
  duplicateTitle: boolean,
  zh: boolean,
): string | null {
  if (!submitted) return null;
  if (!normalizedTitle) {
    return zh ? "请输入空间名称" : "Enter a space name";
  }
  if (duplicateTitle) {
    return zh
      ? "当前连接下已存在同名空间"
      : "A space with this name already exists in this connection";
  }
  return null;
}

function uncertainCreationMessage(language: Language) {
  return language === "zh"
    ? "空间可能已创建。请先核对。同一服务和账号使用相同内容重试时，会复用原请求标识以避免重复创建。"
    : "The space may already exist. Check before retrying. Retrying the same details on this service and account reuses the same idempotency key to avoid duplicates.";
}

function createScopeErrorMessage(error: unknown, language: Language): string {
  const zh = language === "zh";
  const code = connectionErrorCode(error);

  if (isUncertainDispatchedFailure(error))
    return uncertainCreationMessage(language);
  switch (code) {
    case "forbidden":
      return zh
        ? "当前身份没有创建记忆空间的权限（需要服务端管理员权限 server.admin）。"
        : "This identity does not have permission to create memory spaces (requires server.admin).";
    case "unauthorized":
      return zh
        ? "凭据无效或已过期，请前往「服务与 Agent」更新凭据后重试。"
        : "Credentials are invalid or expired. Update them in Services & Agents and try again.";
    case "conflict":
      return zh
        ? "创建请求与当前服务端状态冲突，请检查空间信息或刷新空间列表后重试。"
        : "This creation request conflicts with the current Server state. Review the space details or refresh spaces and try again.";
    case "not_found":
      return zh
        ? "所选父级空间不存在或当前身份无权访问，请重新选择后再试。"
        : "The selected parent space does not exist or is inaccessible. Choose another parent space and try again.";
    case "stale_context":
      return zh
        ? "当前连接或上下文已变化，请确认目标服务后重新创建。"
        : "The active connection or context changed. Confirm the target service and try again.";
    default:
      return connectionError(error, language);
  }
}

function updateScopeErrorMessage(error: unknown, language: Language): string {
  const zh = language === "zh";
  const code = connectionErrorCode(error);

  if (isUncertainDispatchedFailure(error)) {
    return zh
      ? "更新结果尚不确定，请刷新最新空间信息确认服务端状态后再试。"
      : "The update outcome is uncertain. Refresh the latest space details to confirm Server state before retrying.";
  }
  switch (code) {
    case "forbidden":
      return zh
        ? "当前身份没有编辑此记忆空间的权限（需要该空间的管理员权限 scope.admin）。"
        : "This identity does not have permission to edit this memory space (requires scope.admin on this space).";
    case "unauthorized":
      return zh
        ? "凭据无效或已过期，请前往「服务与 Agent」更新凭据后重试。"
        : "Credentials are invalid or expired. Update them in Services & Agents and try again.";
    case "conflict":
      return zh
        ? "该记忆空间在服务端已被更新，当前编辑基于旧版本。请先刷新最新空间信息，核对后再保存。"
        : "This memory space was updated on the Server since you opened it. Refresh the latest space details before saving again.";
    case "not_found":
      return zh
        ? "此记忆空间已不存在或不再可访问。"
        : "This memory space no longer exists or is inaccessible.";
    case "stale_context":
      return zh
        ? "当前连接或记忆空间已切换，请重新打开当前空间后再编辑。"
        : "The active connection or memory space changed. Reopen the current space before editing.";
    default:
      return connectionError(error, language);
  }
}

function ParentSpaceField({
  language,
  activeScope,
  preview,
  generation,
  onState,
  value,
  onChange,
}: {
  language: Language;
  activeScope?: ScopeDescriptor | null;
  preview: boolean;
  generation?: number;
  onState?: SpaceStateHandler;
  value: string;
  onChange: (value: string) => void;
}) {
  const zh = language === "zh";
  const [items, setItems] = useState<ScopeDescriptor[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [request, setRequest] = useState<{ cursor: string | null }>({
    cursor: null,
  });
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<{ reason: unknown } | null>(null);
  const reportState = useEffectEvent((next: DesktopState) => onState?.(next));
  useEffect(() => {
    if (generation === undefined) return;
    let current = true;
    setLoading(true);
    setLoadError(null);
    void desktopApi.scopes(generation, "", request.cursor).then(
      (page) => {
        if (!current) return;
        setItems((previous) =>
          request.cursor ? [...previous, ...page.items] : page.items,
        );
        setNextCursor(page.next_cursor ?? null);
        setLoading(false);
      },
      (error: unknown) => {
        if (!current) return;
        if (
          request.cursor !== null &&
          connectionErrorCode(error) === "cursor_expired"
        ) {
          setNextCursor(null);
          setRequest({ cursor: null });
          return;
        }
        if (onState) void refreshConnectionState(reportState);
        setLoadError({ reason: error });
        setLoading(false);
      },
    );
    return () => {
      current = false;
    };
  }, [generation, request]);

  const choices = mergeUniqueScopes(
    preview ? previewScopes(language) : items,
    activeScope,
  );
  const titles = new Set<string>();
  const duplicates = new Set<string>();
  for (const { title } of choices) {
    if (titles.has(title)) duplicates.add(title);
    titles.add(title);
  }
  const selectedOutsidePage =
    value !== NO_PARENT_VALUE &&
    !choices.some((choice) => choice.scope_id === value);
  if (!choices.length && !selectedOutsidePage && !loadError && !nextCursor)
    return null;
  return (
    <>
      <Field>
        <FieldLabel htmlFor="create-space-parent">
          {zh ? "父级空间（可选）" : "Parent space (optional)"}
        </FieldLabel>
        <Select value={value} onValueChange={onChange}>
          <SelectTrigger
            id="create-space-parent"
            aria-label={zh ? "父级空间（可选）" : "Parent space (optional)"}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NO_PARENT_VALUE}>
              {zh ? "无（顶层独立空间）" : "None (top-level space)"}
            </SelectItem>
            {selectedOutsidePage && (
              <SelectItem value={value}>{value}</SelectItem>
            )}
            {choices.map((candidate) => (
              <SelectItem key={candidate.scope_id} value={candidate.scope_id}>
                {duplicates.has(candidate.title)
                  ? `${candidate.title} (${candidate.scope_id})`
                  : candidate.title}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </Field>
      {loadError && (
        <PageFeedback
          compact
          kind="error"
          title={connectionError(loadError.reason, language)}
        />
      )}
      {(nextCursor || loadError) && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={loading}
          onClick={() =>
            setRequest({ cursor: loadError ? request.cursor : nextCursor })
          }
        >
          {loadError
            ? zh
              ? "重试加载父级空间"
              : "Retry loading parent spaces"
            : zh
              ? "加载更多父级空间"
              : "Load more parent spaces"}
        </Button>
      )}
    </>
  );
}

export function CreateSpaceDialog({
  language,
  state,
  onClose,
  onCreated,
  pendingCreations,
  onState,
  returnFocus,
  preview,
}: {
  language: Language;
  state: DesktopState | null;
  onClose: () => void;
  pendingCreations?: PendingCreations;
  onCreated: (scope: ScopeDescriptor, nextState?: DesktopState) => void;
  onState?: SpaceStateHandler;
  returnFocus: () => HTMLElement | null;
  preview?: boolean;
}) {
  const zh = language === "zh";
  const active = state?.active ?? null;
  const activeProfile = state?.profiles.find(
    (profile) => profile.id === active?.connectionId,
  );
  const previewScope =
    preview ?? Boolean(active?.scope?.scope_id.startsWith("preview-"));
  const canCreate =
    previewScope || canAttemptOperation(active?.report, "create_scope");
  const canListScopes =
    !previewScope && canAttemptOperation(active?.report, "list_scopes");
  const capabilityError = !canCreate
    ? (operationRestriction(active?.report, "create_scope", language) ??
      (zh
        ? "当前服务尚未提供创建记忆空间的能力"
        : "This service does not provide memory-space creation yet"))
    : null;

  const [localPending] = useState<PendingCreations>(() => new Map());
  const pending = pendingCreations ?? localPending;
  const target = connectionTarget(state);
  const [recovery] = useState(() =>
    Array.from(pending.entries())
      .reverse()
      .find(([, attempt]) => attempt.target === target),
  );
  const recovered = recovery?.[1];
  useEffect(() => {
    // A draft is handed back to the form once. Cancelling it must discard it.
    if (recovery && !recovery[1].key) pending.delete(recovery[0]);
  }, [pending, recovery]);
  const titleInput = useRef<HTMLInputElement>(null);
  const [title, setTitle] = useState(recovered?.title ?? "");
  const [summary, setSummary] = useState(recovered?.summary ?? "");
  const [parentScopeId, setParentScopeId] = useState(
    recovered?.parent ?? NO_PARENT_VALUE,
  );
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(
    recovered?.key ? uncertainCreationMessage(language) : null,
  );
  const [busy, setBusy] = useState(false);
  const activeGeneration = active?.generation;

  const normalizedTitle = title.trim();
  const normalizedSummary = summary.trim();
  const duplicateTitle =
    previewScope &&
    normalizedTitle.length > 0 &&
    mergeUniqueScopes(previewScopes(language), active?.scope).some(
      (scope) => scope.title.trim() === normalizedTitle,
    );

  const titleError = getCreateTitleError(
    submitted,
    normalizedTitle,
    duplicateTitle,
    zh,
  );
  const summaryError =
    submitted && !previewScope && !normalizedSummary
      ? zh
        ? "请输入空间描述"
        : "Enter a space description"
      : null;
  const submitLabel = localizedLabel(
    busy,
    zh,
    "正在创建…",
    "Creating…",
    "创建空间",
    "Create space",
  );

  const request = JSON.stringify([
    target,
    normalizedTitle,
    normalizedSummary,
    parentScopeId,
  ]);

  function rememberCreation(key?: string) {
    // Reopening should show the latest attempt, even when replaying an older key.
    pending.delete(request);
    pending.set(request, {
      target,
      title,
      summary,
      parent: parentScopeId,
      key,
    });
  }

  function reconcileCreation(next: DesktopState) {
    if (
      !next.active &&
      (title || summary || parentScopeId !== NO_PARENT_VALUE)
    ) {
      rememberCreation(pending.get(request)?.key);
    }
    onState?.(next);
  }

  async function create() {
    if (busy) return;
    if (!canCreate) {
      setError(capabilityError);
      return;
    }
    if (
      !normalizedTitle ||
      duplicateTitle ||
      (!previewScope && !normalizedSummary)
    ) {
      setSubmitted(true);
      return;
    }
    const previous = pending.get(request);
    const key = previous?.key ?? createIdempotencyKey();
    setBusy(true);
    setError(null);
    try {
      if (previewScope) {
        await new Promise((resolve) => globalThis.setTimeout(resolve, 180));
        const id = `preview-created-${Date.now()}`;
        onCreated({
          scope_id: id,
          title: normalizedTitle,
          summary: normalizedSummary,
          parent_scope_id:
            parentScopeId === NO_PARENT_VALUE ? null : parentScopeId,
          context_references: [],
          external_references: [],
          version: 1,
        });
        return;
      }
      if (!active) {
        setError(connectionError({ code: "not_connected" }, language));
        return;
      }
      const result = await desktopApi.createScope(
        active.generation,
        normalizedTitle,
        normalizedSummary,
        key,
        parentScopeId === NO_PARENT_VALUE ? null : parentScopeId,
      );
      pending.delete(request);
      onCreated(result.scope, result.state);
    } catch (reason: unknown) {
      const uncertain = isUncertainDispatchedFailure(reason);
      if (uncertain) rememberCreation(key);
      setError(createScopeErrorMessage(reason, language));
      if (onState)
        await refreshConnectionState((next) =>
          uncertain ? onState(next, true) : reconcileCreation(next),
        );
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent
        returnFocus={returnFocus}
        onOpenAutoFocus={(event) => {
          if (!titleInput.current?.matches(":enabled")) return;
          event.preventDefault();
          titleInput.current.focus();
        }}
      >
        <form
          className="quick-connect-form create-space-form contents"
          onSubmit={(event) => {
            event.preventDefault();
            void create();
          }}
        >
          <DialogHeader>
            <DialogTitle>
              {zh ? "创建记忆空间" : "Create memory space"}
            </DialogTitle>
            <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
          </DialogHeader>
          <DialogBody>
            {activeProfile && (
              <p className="meta">
                {zh
                  ? `目标服务：${activeProfile.name}`
                  : `Target service: ${activeProfile.name}`}
              </p>
            )}
            {capabilityError && (
              <PageFeedback compact kind="error" title={capabilityError} />
            )}
            {error && !capabilityError && (
              <PageFeedback compact kind="error" title={error} />
            )}
            <fieldset disabled={busy || !canCreate} className="form-fields">
              <Field>
                <FieldLabel>
                  {zh ? "空间名称" : "Space name"}
                  <Input
                    ref={titleInput}
                    value={title}
                    maxLength={MAX_TITLE_LENGTH}
                    placeholder={
                      zh
                        ? "例如：产品研发、个人项目"
                        : "e.g. Product Engineering, Personal Notes"
                    }
                    aria-invalid={titleError ? true : undefined}
                    aria-describedby={
                      titleError ? "space-title-error" : undefined
                    }
                    onChange={(event) => {
                      setTitle(event.target.value);
                      setError(null);
                    }}
                  />
                </FieldLabel>
                {titleError && (
                  <FieldError id="space-title-error">{titleError}</FieldError>
                )}
              </Field>
              <Field>
                <FieldLabel>
                  {zh ? "空间描述" : "Space description"}
                  <Textarea
                    value={summary}
                    rows={3}
                    maxLength={MAX_SUMMARY_LENGTH}
                    placeholder={
                      zh
                        ? "说明这个空间用于存放哪类记忆或上下文边界"
                        : "Describe the memories or project boundary for this space"
                    }
                    aria-invalid={summaryError ? true : undefined}
                    aria-describedby={
                      summaryError ? "space-summary-error" : undefined
                    }
                    onChange={(event) => {
                      setSummary(event.target.value);
                      setError(null);
                    }}
                  />
                </FieldLabel>
                {summaryError && (
                  <FieldError id="space-summary-error">
                    {summaryError}
                  </FieldError>
                )}
              </Field>
              <ParentSpaceField
                key={activeGeneration}
                language={language}
                activeScope={active?.scope}
                preview={previewScope}
                generation={canListScopes ? activeGeneration : undefined}
                onState={onState && reconcileCreation}
                value={parentScopeId}
                onChange={(value) => {
                  setParentScopeId(value);
                  setError(null);
                }}
              />
            </fieldset>
          </DialogBody>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={onClose}
            >
              {zh ? "取消" : "Cancel"}
            </Button>
            <Button type="submit" size="sm" disabled={busy || !canCreate}>
              {submitLabel}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function RenameSpaceDialog({
  language,
  state,
  scope,
  onClose,
  onUpdated,
  pendingRenames,
  onState,
  returnFocus,
  preview,
}: {
  language: Language;
  state: DesktopState | null;
  scope: ScopeDescriptor;
  onClose: () => void;
  onUpdated: (scope: ScopeDescriptor, nextState?: DesktopState) => void;
  pendingRenames?: PendingRenames;
  onState?: SpaceStateHandler;
  returnFocus: () => HTMLElement | null;
  preview?: boolean;
}) {
  const zh = language === "zh";
  const active = state?.active ?? null;
  const previewScope =
    preview ?? Boolean(scope.scope_id.startsWith("preview-"));
  const canUpdate =
    previewScope || canAttemptOperation(active?.report, "update_scope");
  const capabilityError = !canUpdate
    ? (operationRestriction(active?.report, "update_scope", language) ??
      (zh
        ? "当前服务尚未提供重命名记忆空间的能力"
        : "This service does not provide memory-space renaming yet"))
    : null;

  const [workingScope, setWorkingScope] = useState<ScopeDescriptor>(scope);
  const [refreshedGeneration, setRefreshedGeneration] = useState<number | null>(
    null,
  );
  const [localPending] = useState<PendingRenames>(() => new Map());
  const pending = pendingRenames ?? localPending;
  const pendingKey = renameTarget(state, scope.scope_id);
  const [recovered] = useState(() => pending.get(pendingKey));
  const confirmed = recovered && confirmsRename(scope, recovered);
  const unresolved = !!recovered?.submitted && !confirmed;
  const staleDraft =
    recovered && !confirmed && recovered.version !== scope.version;
  useEffect(() => {
    if (recovered && !unresolved && pending.get(pendingKey) === recovered)
      pending.delete(pendingKey);
  }, [pending, pendingKey, recovered, unresolved]);
  const titleInput = useRef<HTMLInputElement>(null);
  const [title, setTitle] = useState(recovered?.title ?? scope.title);
  const [summary, setSummary] = useState(recovered?.summary ?? scope.summary);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(
    unresolved
      ? updateScopeErrorMessage({ code: "timeout", dispatched: true }, language)
      : staleDraft
        ? updateScopeErrorMessage({ code: "conflict" }, language)
        : null,
  );
  const [needsRefresh, setNeedsRefresh] = useState(
    Boolean(unresolved || staleDraft),
  );
  const [refreshedNotice, setRefreshedNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);

  let effectiveGeneration: number | null = active ? active.generation : null;
  if (
    effectiveGeneration !== null &&
    refreshedGeneration !== null &&
    refreshedGeneration > effectiveGeneration
  ) {
    effectiveGeneration = refreshedGeneration;
  }

  const normalizedTitle = title.trim();
  const normalizedSummary = summary.trim();
  const unchanged =
    normalizedTitle === workingScope.title.trim() &&
    normalizedSummary === workingScope.summary.trim();

  const titleError =
    submitted && !normalizedTitle
      ? zh
        ? "请输入空间名称"
        : "Enter a space name"
      : null;
  const summaryError =
    submitted && !previewScope && !normalizedSummary
      ? zh
        ? "请输入空间描述"
        : "Enter a space description"
      : null;
  const refreshLabel = localizedLabel(
    refreshing,
    zh,
    "正在刷新…",
    "Refreshing…",
    "刷新最新空间信息",
    "Refresh latest space",
  );
  const saveLabel = localizedLabel(
    busy,
    zh,
    "正在保存…",
    "Saving…",
    "保存更改",
    "Save changes",
  );

  async function reloadLatestScope() {
    if (refreshing || busy || previewScope || effectiveGeneration === null)
      return;
    setRefreshing(true);
    setError(null);
    try {
      const nextState = await desktopApi.selectScope(
        effectiveGeneration,
        workingScope.scope_id,
      );
      onState?.(nextState);
      const latest = nextState.active?.scope;
      if (!latest || latest.scope_id !== workingScope.scope_id) {
        setError(
          zh
            ? "未能加载最新空间信息，请关闭后重试。"
            : "Could not load the latest space details. Close and try again.",
        );
        return;
      }
      const attempt = pending.get(pendingKey);
      const saved = attempt && confirmsRename(latest, attempt);
      if (saved) pending.delete(pendingKey);
      setWorkingScope(latest);
      setRefreshedGeneration(nextState.active?.generation ?? null);
      setNeedsRefresh(false);
      if (
        saved &&
        latest.title === normalizedTitle &&
        latest.summary === normalizedSummary
      ) {
        setRefreshedNotice(
          zh
            ? "已确认服务端保存了此次更改。"
            : "The Server confirmed your changes were saved.",
        );
        return;
      }
      setRefreshedNotice(
        zh
          ? `已加载服务端最新版本（v${latest.version}）：名称「${latest.title}」${latest.summary ? `，描述「${latest.summary}」` : ""}。请核对输入后再保存。`
          : `Loaded the latest Server version (v${latest.version}): name "${latest.title}"${latest.summary ? `, description "${latest.summary}"` : ""}. Review your changes before saving again.`,
      );
    } catch (reason: unknown) {
      setError(connectionError(reason, language));
      if (onState)
        await refreshConnectionState((next) => {
          if (!next.active)
            pending.set(pendingKey, {
              title,
              summary,
              version: workingScope.version,
              submitted: pending.get(pendingKey)?.submitted,
            });
          onState(next);
        });
    } finally {
      setRefreshing(false);
    }
  }

  async function save() {
    if (busy || refreshing || needsRefresh) return;
    if (!canUpdate) {
      setError(capabilityError);
      return;
    }
    if (!normalizedTitle || (!previewScope && !normalizedSummary)) {
      setSubmitted(true);
      return;
    }
    if (unchanged) {
      onClose();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (previewScope) {
        await new Promise((resolve) => globalThis.setTimeout(resolve, 140));
        onUpdated({
          ...workingScope,
          title: normalizedTitle,
          summary: normalizedSummary,
          version: workingScope.version + 1,
        });
        return;
      }
      if (effectiveGeneration === null) {
        setError(connectionError({ code: "not_connected" }, language));
        return;
      }
      const result = await desktopApi.updateScope(
        effectiveGeneration,
        workingScope.scope_id,
        workingScope.version,
        normalizedTitle,
        normalizedSummary,
        workingScope.parent_scope_id ?? null,
        workingScope.context_references,
        workingScope.external_references,
      );
      pending.delete(pendingKey);
      onUpdated(result.scope, result.state);
    } catch (reason: unknown) {
      const code = connectionErrorCode(reason);
      const uncertain = isUncertainDispatchedFailure(reason);
      const draft = {
        title,
        summary,
        version: workingScope.version,
        submitted: uncertain
          ? { title: normalizedTitle, summary: normalizedSummary }
          : undefined,
      };
      if (uncertain) pending.set(pendingKey, draft);
      if (code === "conflict" || uncertain) setNeedsRefresh(true);
      setError(updateScopeErrorMessage(reason, language));
      if (onState)
        await refreshConnectionState((next) => {
          if (!next.active && !uncertain) pending.set(pendingKey, draft);
          if (uncertain) onState(next, true);
          else onState(next);
        });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => !open && !busy && !refreshing && onClose()}
    >
      <DialogContent
        returnFocus={returnFocus}
        onOpenAutoFocus={(event) => {
          if (!titleInput.current?.matches(":enabled")) return;
          event.preventDefault();
          titleInput.current.focus();
        }}
      >
        <form
          className="quick-connect-form rename-space-form contents"
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <DialogHeader>
            <DialogTitle>
              {zh ? "重命名记忆空间" : "Rename memory space"}
            </DialogTitle>
            <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
          </DialogHeader>
          <DialogBody>
            <p className="meta break-all">
              {zh ? "空间标识：" : "Space ID: "}
              <code>{workingScope.scope_id}</code>
              {!previewScope && ` · v${workingScope.version}`}
            </p>
            {capabilityError && (
              <PageFeedback compact kind="error" title={capabilityError} />
            )}
            {error && !capabilityError && (
              <PageFeedback
                compact
                kind="error"
                title={error}
                action={
                  needsRefresh && !previewScope ? (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={refreshing}
                      onClick={() => void reloadLatestScope()}
                    >
                      {refreshLabel}
                    </Button>
                  ) : undefined
                }
              />
            )}
            {refreshedNotice && !error && (
              <PageFeedback compact kind="warning" title={refreshedNotice} />
            )}
            <fieldset
              disabled={busy || refreshing || !canUpdate}
              className="form-fields"
            >
              <Field>
                <FieldLabel>
                  {zh ? "空间名称" : "Space name"}
                  <Input
                    ref={titleInput}
                    value={title}
                    maxLength={MAX_TITLE_LENGTH}
                    aria-invalid={titleError ? true : undefined}
                    aria-describedby={
                      titleError ? "rename-space-title-error" : undefined
                    }
                    onChange={(event) => {
                      setTitle(event.target.value);
                      if (!needsRefresh) setError(null);
                    }}
                  />
                </FieldLabel>
                {titleError && (
                  <FieldError id="rename-space-title-error">
                    {titleError}
                  </FieldError>
                )}
              </Field>
              <Field>
                <FieldLabel>
                  {zh ? "空间描述" : "Space description"}
                  <Textarea
                    value={summary}
                    rows={3}
                    maxLength={MAX_SUMMARY_LENGTH}
                    aria-invalid={summaryError ? true : undefined}
                    aria-describedby={
                      summaryError ? "rename-space-summary-error" : undefined
                    }
                    onChange={(event) => {
                      setSummary(event.target.value);
                      if (!needsRefresh) setError(null);
                    }}
                  />
                </FieldLabel>
                {summaryError && (
                  <FieldError id="rename-space-summary-error">
                    {summaryError}
                  </FieldError>
                )}
              </Field>
            </fieldset>
          </DialogBody>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy || refreshing}
              onClick={onClose}
            >
              {zh ? "取消" : "Cancel"}
            </Button>
            <Button
              type="submit"
              size="sm"
              disabled={
                busy || refreshing || !canUpdate || needsRefresh || unchanged
              }
            >
              {saveLabel}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
