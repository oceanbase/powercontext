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

import { Checkbox } from "@/components/ui/checkbox";
import {
  Field,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field";
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  ArrowDown,
  ArrowUp,
  ChevronRight,
  CircleCheck,
  Info,
  LoaderCircle,
  Maximize2,
  Minimize2,
  ListFilter,
  Search,
  X,
} from "lucide-react";
import type { Language } from "./messages";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../components/ui/select";
import { PageActionButton } from "@/components/ui/page-action-button";
import { Button } from "@/components/ui/button";
import { Input, InputIcon } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { ActionNotification } from "@/components/ui/action-notification";
import { PageFeedback } from "@/components/ui/feedback";
import { ErrorFeedback } from "./ErrorFeedback";
import {
  connectionErrorCode,
  connectionMessages,
  operationRestriction,
} from "./connection-messages";
import { useConfirmation } from "./useConfirmation";
import { connectionPrincipal, canAttemptOperation } from "./context";
import { useMemoryInventory } from "./memory-inventory";
import type { MemorySubmissions } from "./memory-submissions";
import { desktopApi } from "../shared/ipc";
import type {
  ActiveView,
  ArtifactReference,
  AtomicMemoryDetail,
  AtomicMemoryState,
  DesktopState,
} from "../generated/ipc";

// Keep aligned with the compact list-detail layout in style.css.
const compactMemoryQuery = "(max-width: 900px)";

function subscribeToCompactLayout(onChange: () => void) {
  const media = window.matchMedia?.(compactMemoryQuery);
  media?.addEventListener("change", onChange);
  return () => media?.removeEventListener("change", onChange);
}

function isCompactLayout() {
  return window.matchMedia?.(compactMemoryQuery).matches ?? false;
}

type MemoryState = "active" | "stopped";
type MemorySource = "automatic" | "manual";
type SortMode = "created" | "used" | "recalls";

type MemoryItem = {
  id: string;
  text: string;
  source: MemorySource;
  state: MemoryState;
  createdAt: string;
  lastUsedAt: string;
  recalls: number;
  excerpts: string[];
};

type NativeMemoryItem = {
  id: string;
  text: string;
  reference: ArtifactReference;
  state: AtomicMemoryState;
};

type ForgetFeedback = { unknown?: boolean; error?: unknown };

type EditingTarget =
  | {
      kind: "native";
      entry: AtomicMemoryDetail;
      keepSummary: boolean;
      originalText: string;
    }
  | {
      kind: "preview";
      item: MemoryItem;
      originalText: string;
    };

// The API returns the stored summary without its origin. Only default to
// refreshing an exact match for the Server's single-line, 200-code-point prefix.
function looksLikeDefaultSummary(entry: AtomicMemoryDetail) {
  const line = entry.text
    .split(/\p{White_Space}+/u)
    .filter(Boolean)
    .join(" ");
  const chars = Array.from(line);
  return (
    entry.description ===
    (chars.length <= 200 ? line : chars.slice(0, 199).join("").trimEnd() + "…")
  );
}

const RETRYABLE_MEMORY_READ_ERRORS = new Set([
  "network",
  "timeout",
  "server",
  "busy",
  "authentication_unavailable",
  "runtime_not_ready",
]);

function isRetryableMemoryReadError(error: unknown): boolean {
  const code = connectionErrorCode(error);
  return !!code && RETRYABLE_MEMORY_READ_ERRORS.has(code);
}

function nativeMemoryItem(
  reference: ArtifactReference,
  text: string,
  state: AtomicMemoryState,
): NativeMemoryItem {
  return {
    id: JSON.stringify([
      reference.family,
      reference.artifact_id,
      reference.revision,
    ]),
    text,
    reference,
    state,
  };
}

const copy = {
  zh: {
    title: "记忆",
    demo: "演示数据",
    add: "录入记忆",
    search: "搜索记忆",
    status: "状态",
    allStates: "全部状态",
    forgotten: "已遗忘",
    merged: "已合并",
    retired: "已退役",
    loading: "正在读取记忆列表…",
    loadMore: "加载更多记忆",
    loadingMore: "正在加载更多记忆…",
    loaded: (count: number) => `已加载 ${count} 条记忆`,
    retry: "重试",
    retrying: "正在重试…",
    revisionNotFoundTitle: "该记忆版本已不可用",
    revisionNotFoundDetail:
      "无法找到所选的精确版本，系统不会自动替换为其他版本。",
    restartInventory: "从第一页重新读取",
    inventoryUnavailable: "此连接未提供记忆列表",
    savedHere: (count: number) => `本次录入 ${count} 条记忆`,
    active: "使用中",
    stopped: "已停止",
    source: "来源",
    allSources: "全部来源",
    automatic: "自动提取",
    manual: "手动记录",
    sort: "排序",
    created: "最近产生",
    used: "最近使用",
    recalls: "召回最多",
    result: (count: number) => `${count} 条记忆`,
    results: (count: number) => `${count} 条结果`,
    recallCount: (count: number) => `召回 ${count} 次`,
    lastUsed: "最近使用",
    details: "记忆详情",
    memoryContent: "记忆内容",
    basicInfo: "基础信息",
    original: "记忆来源",
    noSources: "没有关联来源",
    sourceSequence: (sequence: number) => `序号 ${sequence}`,
    sourceLines: (start: number, end: number) => `第 ${start}–${end} 行`,
    revisionDetails: "版本详情",
    artifactFamily: "类型",
    artifactId: "记忆标识",
    revision: "版本",
    copyContent: "复制内容",
    copyCitation: "复制引用",
    contentCopied: "已复制内容",
    citationCopied: "已复制引用",
    copyFailed: "复制失败。请选择文本并手动复制。",
    edit: "编辑",
    editTitle: "编辑记忆",
    closeEdit: "关闭记忆编辑",
    saveEdit: "保存修改",
    keepSummary: "保留现有摘要",
    summaryHint: "取消勾选后，服务端会根据新正文重新生成摘要。",
    updated: "已更新记忆内容",
    editUnknown: "修改结果未知。请关闭对话框，并在恢复区域核对原提交。",
    conflictTitle: "这条记忆已在服务端发生变化",
    conflictEditDetail:
      "当前编辑的版本已过期，或该记忆已不可编辑。请先重新加载最新版本，再决定是否重新提交。",
    conflictForgetDetail:
      "这条记忆在服务端已更新或状态已变化。请先重新加载最新版本，再确认是否遗忘。",
    reloadLatest: "重新加载最新版本",
    reloadingLatest: "正在加载最新版本…",
    notActiveNotice: "这条记忆已不在主动召回中，已从当前列表移除。",
    forget: "遗忘",
    forgetting: "正在遗忘…",
    forgetConfirmTitle: "遗忘这条记忆？",
    forgetConfirmMessage:
      "遗忘后，这条记忆会从当前空间的主动召回中移除，不再参与检索；历史版本记录仍会保留，不会永久销毁。",
    forgetConfirmAction: "确认遗忘",
    forgetSuccess: "已遗忘这条记忆，并已移出主动召回",
    alreadyForgotten: "这条记忆已经处于遗忘状态，已从当前列表移除",
    forgetUnknown: "遗忘结果未知。请重新搜索当前空间确认状态，不要盲目重试。",
    currentRevision: "当前版本",
    noChangesHint: "修改内容后即可保存新版本。",
    createdAt: "产生时间",
    previous: "上一条记忆",
    next: "下一条记忆",
    expand: "展开详情",
    collapse: "收起详情",
    closeDetails: "关闭详情",
    excerpt: (index: number) => `对话片段 ${index}`,
    expandExcerpt: "查看更多",
    collapseExcerpt: "收起",
    stop: "停止使用",
    restore: "开启使用",
    stoppedSuccessTitle: "已停止使用这条记忆",
    restoredSuccessTitle: "已开启使用这条记忆",
    closeNotification: "关闭通知",
    empty: "没有符合当前条件的记忆",
    noData: "当前空间暂无记忆",
    emptyHint: "尝试清除搜索词或调整筛选条件",
    newTitle: "录入记忆",
    content: "记忆内容",
    currentSpace: "当前空间",
    serviceName: "服务名称",
    serviceEndpoint: "服务地址",
    contentRequired: "请输入记忆内容",
    cancel: "取消",
    closeEntry: "关闭记忆录入",
    save: "保存到当前空间",
    saved: (count: number) => `已保存 ${count} 条记忆到当前空间`,
    noNewRecords: "保存请求已完成，未创建新记忆",
    searchPrompt: "输入关键词搜索当前空间的记忆",
    searching: "正在搜索记忆…",
    reading: "正在读取记忆…",
    saving: "正在保存…",
    saveUnknown: "保存结果未知。请关闭对话框，并在恢复区域核对原提交。",
    backToTop: "回到顶部",
  },
  en: {
    title: "Memories",
    demo: "Demo data",
    add: "Record memory",
    search: "Search memories",
    status: "Status",
    allStates: "All statuses",
    forgotten: "Forgotten",
    merged: "Merged",
    retired: "Retired",
    loading: "Loading memories…",
    loadMore: "Load more memories",
    loadingMore: "Loading more memories…",
    loaded: (count: number) =>
      count === 1 ? "1 memory loaded" : `${count} memories loaded`,
    retry: "Retry",
    retrying: "Retrying…",
    revisionNotFoundTitle: "This memory revision is no longer available",
    revisionNotFoundDetail:
      "The selected revision could not be found. It was not replaced with another revision.",
    restartInventory: "Start from the first page",
    inventoryUnavailable: "Memory browsing is unavailable for this connection",
    savedHere: (count: number) =>
      count === 1
        ? "1 memory recorded in this session"
        : `${count} memories recorded in this session`,
    active: "In use",
    stopped: "Stopped",
    source: "Source",
    allSources: "All sources",
    automatic: "Automatic",
    manual: "Manual",
    sort: "Sort",
    created: "Recently created",
    used: "Recently used",
    recalls: "Most recalled",
    result: (count: number) => (count === 1 ? "1 memory" : `${count} memories`),
    results: (count: number) => `${count} results`,
    recallCount: (count: number) => `${count} recalls`,
    lastUsed: "Last used",
    details: "Memory details",
    memoryContent: "Memory content",
    basicInfo: "Basic information",
    original: "Memory sources",
    noSources: "No sources attached",
    sourceSequence: (sequence: number) => `Sequence ${sequence}`,
    sourceLines: (start: number, end: number) => `Lines ${start}–${end}`,
    revisionDetails: "Revision details",
    artifactFamily: "Artifact family",
    artifactId: "Artifact ID",
    revision: "Revision",
    copyContent: "Copy content",
    copyCitation: "Copy citation",
    contentCopied: "Content copied",
    citationCopied: "Citation copied",
    copyFailed: "Could not copy. Select and copy the text manually.",
    edit: "Edit",
    editTitle: "Edit memory",
    closeEdit: "Close memory editor",
    saveEdit: "Save changes",
    keepSummary: "Keep the existing summary",
    summaryHint:
      "Clear this option to generate a summary from the updated text.",
    updated: "Memory updated",
    editUnknown:
      "The update outcome is unknown. Close this dialog and review the original submission in the recovery section.",
    conflictTitle: "This memory changed on the server",
    conflictEditDetail:
      "The revision you are editing is no longer current, or this memory can no longer be edited. Reload the latest version before saving.",
    conflictForgetDetail:
      "This memory was updated or changed state on the server. Reload the latest version before forgetting it.",
    reloadLatest: "Reload latest",
    reloadingLatest: "Reloading latest…",
    notActiveNotice:
      "This memory is no longer in active recall and has been removed from the current list.",
    forget: "Forget",
    forgetting: "Forgetting…",
    forgetConfirmTitle: "Forget this memory?",
    forgetConfirmMessage:
      "Forgetting removes this memory from active recall in this space so it will no longer appear in searches. Historical revisions are preserved and not permanently destroyed.",
    forgetConfirmAction: "Forget memory",
    forgetSuccess: "Memory forgotten and removed from active recall",
    alreadyForgotten:
      "This memory was already forgotten and has been removed from the current list",
    forgetUnknown:
      "The forget outcome is unknown. Search this space to confirm its status before trying again.",
    currentRevision: "Current revision",
    noChangesHint: "Edit the text to save a new revision.",
    createdAt: "Created",
    previous: "Previous memory",
    next: "Next memory",
    expand: "Expand details",
    collapse: "Collapse details",
    closeDetails: "Close details",
    excerpt: (index: number) => `Conversation excerpt ${index}`,
    expandExcerpt: "View more",
    collapseExcerpt: "Show less",
    stop: "Stop using",
    restore: "Enable",
    stoppedSuccessTitle: "This memory is no longer in use",
    restoredSuccessTitle: "This memory is now in use",
    closeNotification: "Close notification",
    empty: "No memories match these conditions",
    noData: "No memories in this space yet",
    emptyHint: "Clear the search or adjust the filters",
    newTitle: "Record a new memory",
    content: "Memory content",
    currentSpace: "Current space",
    serviceName: "Service name",
    serviceEndpoint: "Service address",
    contentRequired: "Enter memory content",
    cancel: "Cancel",
    closeEntry: "Close memory entry",
    save: "Save to current space",
    saved: (count: number) =>
      `Saved ${count} ${count === 1 ? "memory" : "memories"} to the current space`,
    noNewRecords: "Save completed without creating a new memory",
    searchPrompt: "Enter a keyword to search this space",
    searching: "Searching memories…",
    reading: "Reading memory…",
    saving: "Saving…",
    saveUnknown:
      "The save outcome is unknown. Close this dialog and review the original submission in the recovery section.",
    backToTop: "Back to top",
  },
} as const;

function formatDate(value: string, language: Language) {
  return new Intl.DateTimeFormat(language === "zh" ? "zh-CN" : "en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function Highlight({ text, query }: { text: string; query: string }) {
  const normalized = query.trim();
  if (!normalized) return <>{text}</>;
  const index = text
    .toLocaleLowerCase()
    .indexOf(normalized.toLocaleLowerCase());
  if (index < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, index)}
      <mark>{text.slice(index, index + normalized.length)}</mark>
      {text.slice(index + normalized.length)}
    </>
  );
}

function MemoryCopyAction({
  text,
  label,
  success,
  failure,
}: {
  text: string;
  label: string;
  success: string;
  failure: string;
}) {
  const [status, setStatus] = useState<"copying" | "copied" | "failed">();

  async function copyText() {
    if (status === "copying") return;
    setStatus("copying");
    try {
      await navigator.clipboard.writeText(text);
      setStatus("copied");
    } catch {
      setStatus("failed");
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        type="button"
        variant="secondary"
        size="sm"
        aria-disabled={status === "copying"}
        className="aria-disabled:opacity-60"
        onClick={() => void copyText()}
      >
        {label}
      </Button>
      <span
        role="status"
        className={
          status === "failed" ? "text-destructive" : "text-muted-foreground"
        }
      >
        {status === "copied" && success}
        {status === "failed" && failure}
      </span>
    </div>
  );
}

function NativeMemoryDetail({
  entry,
  language,
  canEdit,
  canForget,
  editRestriction,
  forgetRestriction,
  actionBusy,
  forgetting,
  forgetError,
  forgetUnknownOutcome,
  canReloadLatest,
  reloadingLatest,
  onEdit,
  onForget,
  onReloadLatest,
}: {
  entry: AtomicMemoryDetail;
  language: Language;
  canEdit: boolean;
  canForget: boolean;
  editRestriction: string | null;
  forgetRestriction: string | null;
  actionBusy: boolean;
  forgetting: boolean;
  forgetError: unknown;
  forgetUnknownOutcome: boolean;
  canReloadLatest: boolean;
  reloadingLatest: boolean;
  onEdit: () => void;
  onForget: () => void;
  onReloadLatest: () => void;
}) {
  const t = copy[language];
  const [revisionOpen, setRevisionOpen] = useState(false);
  const revisionId = useId();
  const editRestrictionId = useId();
  const forgetRestrictionId = useId();
  const { artifact, source_refs, text } = entry;
  const forgetIsConflict = connectionErrorCode(forgetError) === "conflict";
  const reloadLatestButton = canReloadLatest ? (
    <Button
      type="button"
      variant="outline"
      size="sm"
      disabled={reloadingLatest}
      onClick={onReloadLatest}
    >
      {reloadingLatest ? t.reloadingLatest : t.reloadLatest}
    </Button>
  ) : undefined;

  return (
    <>
      <section className="memory-detail-section">
        <h4>{t.memoryContent}</h4>
        <p className="memory-detail-text">{text}</p>
        <div className="flex flex-wrap items-center gap-2">
          <MemoryCopyAction
            text={text}
            label={t.copyContent}
            success={t.contentCopied}
            failure={t.copyFailed}
          />
          {canEdit ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={actionBusy}
              onClick={onEdit}
            >
              {t.edit}
            </Button>
          ) : (
            editRestriction && (
              <>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="inline-flex">
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled
                        aria-describedby={editRestrictionId}
                      >
                        {t.edit}
                      </Button>
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>{editRestriction}</TooltipContent>
                </Tooltip>
                <span id={editRestrictionId} className="sr-only">
                  {editRestriction}
                </span>
              </>
            )
          )}
          {canForget ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={actionBusy || forgetUnknownOutcome}
              onClick={onForget}
            >
              {forgetting ? t.forgetting : t.forget}
            </Button>
          ) : (
            forgetRestriction && (
              <>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="inline-flex">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled
                        aria-describedby={forgetRestrictionId}
                      >
                        {t.forget}
                      </Button>
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>{forgetRestriction}</TooltipContent>
                </Tooltip>
                <span id={forgetRestrictionId} className="sr-only">
                  {forgetRestriction}
                </span>
              </>
            )
          )}
        </div>
        {forgetUnknownOutcome && (
          <PageFeedback
            compact
            kind="warning"
            title={t.forgetUnknown}
            action={reloadLatestButton}
          />
        )}
        {forgetError != null &&
          (forgetIsConflict ? (
            <ErrorFeedback
              error={forgetError}
              language={language}
              title={t.conflictTitle}
              action={reloadLatestButton}
            >
              <p>{t.conflictForgetDetail}</p>
            </ErrorFeedback>
          ) : (
            <ErrorFeedback error={forgetError} language={language} />
          ))}
      </section>
      <section className="memory-detail-section">
        <h4>{t.original}</h4>
        {source_refs.length ? (
          <ul className="list-disc space-y-1 ps-5 text-muted-foreground">
            {source_refs.map(({ source_type, source_id, locator }, index) => (
              <li
                key={index}
                className="whitespace-pre-wrap [overflow-wrap:anywhere]"
              >
                {source_type} · {source_id}
                {locator?.kind === "sequence" &&
                  ` · ${t.sourceSequence(locator.sequence)}`}
                {locator?.kind === "line_range" &&
                  ` · ${t.sourceLines(locator.start_line, locator.end_line)}`}
                {locator?.kind === "line_range" &&
                  locator.heading_path &&
                  ` · ${locator.heading_path}`}
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">{t.noSources}</p>
        )}
      </section>
      <div className="memory-detail-section justify-items-start">
        <Button
          type="button"
          variant="text"
          size="sm"
          aria-expanded={revisionOpen}
          aria-controls={revisionId}
          onClick={() => setRevisionOpen((open) => !open)}
        >
          <ChevronRight
            aria-hidden="true"
            className={revisionOpen ? "rotate-90" : undefined}
          />
          {t.revisionDetails}
        </Button>
        <div
          id={revisionId}
          hidden={!revisionOpen}
          className="min-w-0 max-w-full"
        >
          {revisionOpen && (
            <>
              <dl className="mb-2 space-y-1 [overflow-wrap:anywhere]">
                <div>
                  <dt className="text-muted-foreground">{t.artifactFamily}</dt>
                  <dd>{artifact.family}</dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">{t.artifactId}</dt>
                  <dd>{artifact.artifact_id}</dd>
                </div>
                <div>
                  <dt className="text-muted-foreground">{t.revision}</dt>
                  <dd>{artifact.revision}</dd>
                </div>
              </dl>
              <MemoryCopyAction
                text={JSON.stringify(artifact)}
                label={t.copyCitation}
                success={t.citationCopied}
                failure={t.copyFailed}
              />
            </>
          )}
        </div>
      </div>
    </>
  );
}

function MemoryExcerpt({
  id,
  label,
  excerpt,
  expandLabel,
  collapseLabel,
}: {
  id: string;
  label: string;
  excerpt: string;
  expandLabel: string;
  collapseLabel: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [canExpand, setCanExpand] = useState(excerpt.length > 72);
  const excerptRef = useRef<HTMLQuoteElement>(null);

  useEffect(() => {
    if (expanded) return;
    const excerptElement = excerptRef.current;
    if (!excerptElement) return;

    const measure = () => {
      setCanExpand(
        excerpt.length > 72 ||
          excerptElement.scrollHeight > excerptElement.clientHeight + 1,
      );
    };
    measure();

    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(excerptElement);
    return () => observer.disconnect();
  }, [excerpt, expanded]);

  return (
    <article className="memory-excerpt">
      <span>{label}</span>
      <div className="memory-excerpt-content" data-expanded={expanded}>
        <blockquote id={id} ref={excerptRef}>
          {excerpt}
        </blockquote>
      </div>
      {canExpand && (
        <Button
          variant="text"
          size="sm"
          type="button"
          className="memory-excerpt-toggle"
          aria-controls={id}
          aria-expanded={expanded}
          onClick={() => setExpanded((current) => !current)}
        >
          {expanded ? collapseLabel : expandLabel}
        </Button>
      )}
    </article>
  );
}

function previewMemories(language: Language): MemoryItem[] {
  const zh = language === "zh";
  return [
    {
      id: "preview-memory-1",
      text: zh
        ? "用户偏好简洁、直接的中文回复，并希望先看到结论。"
        : "The user prefers concise, direct replies with the conclusion first.",
      source: "automatic",
      state: "active",
      createdAt: "2026-11-12T08:40:00Z",
      lastUsedAt: "2026-11-13T02:16:00Z",
      recalls: 18,
      excerpts: [
        zh
          ? "请先说结论，再补充必要的背景。"
          : "Lead with the conclusion, then add only the necessary context.",
        zh
          ? [
              "这次回复请先给出明确结论。",
              "随后说明最关键的判断依据。",
              "背景信息只保留与结论直接相关的部分。",
              "如果有多个要点，请按优先级排列。",
              "每个段落尽量简短，方便快速浏览。",
              "已经确认的信息不需要重复解释。",
              "遇到不确定内容时，请明确标注假设。",
              "需要用户选择时，再列出可选方案。",
              "界面文案也沿用同样的表达顺序。",
              "后续对话请持续保持这一回复习惯。",
            ].join("\n")
          : [
              "Start this reply with a clear conclusion.",
              "Then explain the most important reasoning.",
              "Keep only background that directly supports the conclusion.",
              "When there are several points, order them by priority.",
              "Keep paragraphs short so the reply is easy to scan.",
              "Do not repeat information that is already established.",
              "Label assumptions clearly when something is uncertain.",
              "Only present options when the user needs to choose.",
              "Use the same information order in interface copy.",
              "Keep following this reply style in future conversations.",
            ].join("\n"),
        zh
          ? "信息较多时，用简短段落帮助我快速浏览。"
          : "Use short paragraphs when there is more information to scan.",
        zh
          ? "不要重复解释已经确认过的内容。"
          : "Do not repeat details that have already been confirmed.",
        zh
          ? "如果结论依赖假设，请直接说明。"
          : "State any assumptions that the conclusion depends on.",
        zh
          ? "相关界面和后续对话都保持这一表达习惯。"
          : "Keep this style consistent across related screens and future conversations.",
      ],
    },
    {
      id: "preview-memory-2",
      text: zh
        ? "PowerContext Desktop 使用 React、TypeScript 与 Tauri 构建。"
        : "PowerContext Desktop is built with React, TypeScript, and Tauri.",
      source: "automatic",
      state: "active",
      createdAt: "2026-11-11T06:20:00Z",
      lastUsedAt: "2026-11-12T09:30:00Z",
      recalls: 12,
      excerpts: [
        zh
          ? "桌面端技术栈是 React、TypeScript 和 Tauri。"
          : "The desktop stack is React, TypeScript, and Tauri.",
      ],
    },
    {
      id: "preview-memory-3",
      text: zh
        ? "默认使用中文沟通，界面文案需要同时支持中英文。"
        : "Communicate in Chinese by default and keep UI copy bilingual.",
      source: "manual",
      state: "active",
      createdAt: "2026-11-10T03:15:00Z",
      lastUsedAt: "2026-11-12T05:42:00Z",
      recalls: 9,
      excerpts: [
        zh
          ? "请默认用中文，产品界面保留中英文能力。"
          : "Use Chinese by default while keeping the product bilingual.",
      ],
    },
    {
      id: "preview-memory-4",
      text: zh
        ? "界面应优先服务普通用户，避免直接暴露底层协议与诊断术语。"
        : "The UI should serve everyday users without exposing protocol or diagnostic jargon.",
      source: "automatic",
      state: "active",
      createdAt: "2026-11-09T11:05:00Z",
      lastUsedAt: "2026-11-11T07:18:00Z",
      recalls: 7,
      excerpts: [
        zh
          ? "不要让普通用户先理解 Server 内部概念。"
          : "Do not make everyday users understand Server internals first.",
      ],
    },
  ];
}

function buildPreviewMemories(language: Language, count: number): MemoryItem[] {
  const examples = previewMemories(language);
  const zh = language === "zh";
  const subjects = zh
    ? [
        "用户在查看记忆列表时，",
        "团队评审桌面端界面时，",
        "设计记忆管理流程时，",
        "连接新的 PowerContext 服务后，",
        "切换到其他记忆空间时，",
        "配置本地 Agent 时，",
        "搜索历史记忆时，",
        "处理空数据状态时，",
        "整理产品需求时，",
        "检查服务连接状态时，",
        "编写界面文案时，",
        "进行视觉验收时，",
      ]
    : [
        "When reviewing the memory list,",
        "During desktop UI reviews,",
        "When designing memory management flows,",
        "After connecting a new PowerContext service,",
        "When switching memory spaces,",
        "While configuring a local Agent,",
        "When searching previous memories,",
        "When handling an empty state,",
        "While refining product requirements,",
        "When checking service connectivity,",
        "When writing interface copy,",
        "During visual QA,",
      ];
  const details = zh
    ? [
        "希望先看到最重要的信息，再按需展开详情。",
        "偏好使用简短、明确的中文说明。",
        "需要保持页面结构稳定，避免内容加载后跳动。",
        "更关注最近使用时间，不需要暴露底层标识。",
        "希望操作结果立即反馈，并保留当前上下文。",
        "倾向于使用紧凑控件，减少不必要的页面高度。",
        "要求筛选条件清晰区分，避免与排序混淆。",
        "希望空状态只说明当前情况，不展示多余引导。",
        "会优先检查标题、主要操作和内容层级是否明确。",
        "要求同类按钮保持相同字号、尺寸与交互状态。",
        "希望服务、空间与记忆数据之间的归属关系清晰。",
        "倾向于把低频设置收进更多操作菜单。",
        "需要搜索结果即时更新，并高亮匹配内容。",
        "希望切换空间后只展示该空间所属的记忆。",
        "要求危险操作有明确说明，并且不会影响其他数据。",
        "偏好在列表中减少辅助标签，把详情留到侧栏查看。",
        "希望默认值能够直接使用，不重复要求用户填写。",
        "要求错误提示靠近问题字段，并保留已经输入的内容。",
        "希望状态信息紧跟对象名称，减少横向阅读距离。",
        "倾向于使用浅色背景表达悬停和选中状态。",
        "要求中文与英文界面保持一致的信息结构。",
        "希望页面宽度受控，避免信息在大屏上过度分散。",
        "需要主操作和次操作有清楚但不过度的视觉区分。",
        "希望模拟数据接近真实工作内容，便于判断最终效果。",
      ]
    : [
        "the most important information should appear before optional details.",
        "copy should stay concise, direct, and easy to scan.",
        "the page structure should remain stable while content loads.",
        "recent usage matters more than exposing internal identifiers.",
        "actions should provide immediate feedback without losing context.",
        "compact controls are preferred to unnecessary vertical space.",
        "filters must be visually distinct from sorting controls.",
        "empty states should explain the situation without extra guidance.",
        "the title, primary action, and content hierarchy are reviewed first.",
        "similar buttons should share the same type size and interaction states.",
        "ownership between services, spaces, and memories must stay clear.",
        "infrequent settings should live in an overflow menu.",
        "search results should update immediately and highlight matches.",
        "switching spaces should show only memories that belong to that space.",
        "destructive actions need clear scope and must not affect unrelated data.",
        "secondary labels should be removed from lists when details are available elsewhere.",
        "usable defaults should not require users to enter the same information again.",
        "field errors should appear locally without clearing entered content.",
        "status information should stay close to the object name.",
        "hover and selected states should use quiet background tokens.",
        "Chinese and English interfaces should preserve the same information structure.",
        "content width should stay controlled on large screens.",
        "primary and secondary actions need clear but restrained contrast.",
        "preview data should resemble real work so the final design is easier to judge.",
      ];
  return Array.from({ length: count }, (_, index) => {
    const sequence = index + 1;
    const example = examples[index % examples.length];
    const createdAt = new Date(example.createdAt);
    createdAt.setMinutes(createdAt.getMinutes() - index * 37);
    const lastUsedAt = new Date(example.lastUsedAt);
    lastUsedAt.setMinutes(lastUsedAt.getMinutes() - index * 11);
    const generatedIndex = index - examples.length;
    const subject = subjects[generatedIndex % subjects.length];
    const detail =
      details[Math.floor(generatedIndex / subjects.length) % details.length];
    const text =
      generatedIndex < 0 ? example.text : `${subject}${zh ? "" : " "}${detail}`;
    return {
      ...example,
      id: `preview-memory-${sequence}`,
      text,
      source: index % 5 === 0 ? "manual" : "automatic",
      createdAt: createdAt.toISOString(),
      lastUsedAt: lastUsedAt.toISOString(),
      recalls: 1 + ((index * 7) % 31),
      excerpts:
        generatedIndex < 0
          ? example.excerpts
          : [
              zh
                ? `此前讨论中确认：${text}`
                : `Earlier discussion confirmed: ${text}`,
              zh
                ? "团队在后续评审中确认，应继续遵循这条记忆。"
                : "The team confirmed in a later review that this memory should continue to guide the work.",
            ],
    };
  });
}

export function MemoryWorkspaceContent({
  language,
  scopeTitle,
  scopeId = scopeTitle,
  serviceName,
  serviceEndpoint,
  initialCount = 0,
  nativeContext,
  onState,
  submissions,
  onDraftChange,
}: {
  language: Language;
  scopeTitle: string;
  scopeId?: string;
  serviceName: string;
  serviceEndpoint: string;
  initialCount?: number;
  nativeContext?: ActiveView;
  onState?: (state: DesktopState) => void;
  submissions?: MemorySubmissions;
  onDraftChange?: (dirty: boolean) => void;
}) {
  const t = copy[language];
  const { confirm, confirmation } = useConfirmation(language);
  const [memoriesByScope, setMemoriesByScope] = useState<
    Record<string, MemoryItem[]>
  >(() => ({ [scopeId]: buildPreviewMemories(language, initialCount) }));
  const memories = memoriesByScope[scopeId] ?? [];
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState<MemoryState>("active");
  const [lifecycle, setLifecycle] = useState<AtomicMemoryState | null>(null);
  const [inventoryReload, setInventoryReload] = useState(0);
  const [source, setSource] = useState<MemorySource | "all">("all");
  const [sort, setSort] = useState<SortMode>("created");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detailsExpanded, setDetailsExpanded] = useState(false);
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState("");
  const [editing, setEditing] = useState<EditingTarget | null>(null);
  const [editDraft, setEditDraft] = useState("");
  const [editSubmitted, setEditSubmitted] = useState(false);
  const [editSaving, setEditSaving] = useState(false);
  const [editError, setEditError] = useState<unknown>(null);
  const [editUnknownOutcome, setEditUnknownOutcome] = useState(false);
  const [reloadingLatest, setReloadingLatest] = useState(false);
  const [forgettingId, setForgettingId] = useState<string | null>(null);
  const [forgetFeedback, setForgetFeedback] = useState(
    () => new Map<string, ForgetFeedback>(),
  );
  const [memoryNotice, setMemoryNotice] = useState<{
    tone: "success" | "default";
    title: string;
  } | null>(null);
  const hasAddDraft = draft.length > 0;
  const hasEditDraft = editing !== null && editDraft !== editing.originalText;
  const hasDraft = hasAddDraft || hasEditDraft;
  useLayoutEffect(() => {
    onDraftChange?.(hasDraft);
    return () => onDraftChange?.(false);
  }, [hasDraft, onDraftChange]);
  const [addSubmitted, setAddSubmitted] = useState(false);
  const [showBackToTop, setShowBackToTop] = useState(false);
  const [stateNotification, setStateNotification] =
    useState<MemoryState | null>(null);
  const generation = nativeContext?.generation;
  const native = generation !== undefined;
  const report = nativeContext?.report;
  const [contextBlocked, setContextBlocked] = useState(false);
  const [readAccessDenied, setReadAccessDenied] = useState(false);
  // Search errors belong to their query. This is the feedback for a detail read.
  const [readAccessError, setReadAccessError] = useState<unknown>(null);
  const [searchRetry, setSearchRetry] = useState(0);
  const [searchRetrying, setSearchRetrying] = useState(false);
  const [detailRetrying, setDetailRetrying] = useState(false);
  // Responses started before access was denied cannot restore private results.
  const readAccessVersion = useRef(0);
  const searchVersion = useRef(0);
  const detailVersion = useRef(0);
  const searchInFlightRef = useRef(false);
  const detailInFlightRef = useRef(false);
  const searchRetryButtonRef = useRef<HTMLButtonElement>(null);
  const detailRetryButtonRef = useRef<HTMLButtonElement>(null);
  const restoreSearchRetryFocusRef = useRef(false);
  const restoreDetailRetryFocusRef = useRef(false);

  function refreshSearchAfterMutation() {
    // Invalidate immediately, including a response racing React effect cleanup.
    searchVersion.current++;
    searchInFlightRef.current = false;
    restoreSearchRetryFocusRef.current = false;
    setSearchRetrying(false);
    if (searchTermRef.current) setSearchRetry((attempt) => attempt + 1);
  }

  const preloadedDetailRef = useRef<{
    itemId: string;
    entry: AtomicMemoryDetail;
  } | null>(null);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const capabilitiesUnavailable =
    report?.discovery?.operations.list_atomic_memories?.reason ===
      "capabilities_unavailable" ||
    report?.discovery?.operations.search_memory?.reason ===
      "capabilities_unavailable";
  const canList =
    native &&
    !contextBlocked &&
    canAttemptOperation(report, "list_atomic_memories");
  const canSearch =
    !native ||
    (!contextBlocked && canAttemptOperation(report, "search_memory"));
  const canRead =
    !native ||
    (!contextBlocked && canAttemptOperation(report, "get_artifact_revision"));
  const canSave =
    !native ||
    (!contextBlocked && canAttemptOperation(report, "remember_memory"));
  const canEdit =
    !native ||
    (!contextBlocked && canAttemptOperation(report, "replace_artifact"));
  const canReadState =
    !native ||
    (!contextBlocked && canAttemptOperation(report, "get_atomic_memory_state"));
  const canForget =
    !native ||
    (canReadState &&
      canAttemptOperation(report, "change_atomic_memory_lifecycle"));
  const editRestriction = nativeContext
    ? operationRestriction(nativeContext.report, "replace_artifact", language)
    : null;
  const forgetRestriction = nativeContext
    ? (operationRestriction(
        nativeContext.report,
        "change_atomic_memory_lifecycle",
        language,
      ) ??
      operationRestriction(
        nativeContext.report,
        "get_atomic_memory_state",
        language,
      ))
    : null;
  const searchTerm = query.trim();
  const searchTermRef = useRef(searchTerm);
  searchTermRef.current = searchTerm;
  const [search, setSearch] = useState<{
    term: string;
    items: NativeMemoryItem[];
    error?: unknown;
  }>();
  const [detail, setDetail] = useState<
    { id: string; entry: AtomicMemoryDetail } | { id: string; error: unknown }
  >();
  const [savedItems, setSavedItems] = useState<NativeMemoryItem[]>([]);
  const [savedSelection, setSavedSelection] = useState<NativeMemoryItem>();
  const [saving, setSaving] = useState(false);
  const [savedCount, setSavedCount] = useState<number | null>(null);
  const [saveError, setSaveError] = useState<unknown>(null);
  const writePending = submissions?.drafts.some(
    (submission) => submission.phase === "pending",
  );
  const activeTarget = nativeContext
    ? {
        connectionId: nativeContext.connectionId,
        endpoint: serviceEndpoint,
        serverId:
          nativeContext.report.connectionIdentity?.value?.server_id ??
          nativeContext.report.discovery?.server?.server_id ??
          null,
        principal: connectionPrincipal(nativeContext.report) ?? null,
        generation: nativeContext.generation,
        scopeId,
      }
    : null;
  const retryBlocked = activeTarget
    ? submissions?.blocksRetry(activeTarget, draft)
    : false;
  const editRetryBlocked =
    activeTarget && editing?.kind === "native"
      ? (submissions?.blocksRetry(
          activeTarget,
          editDraft,
          editing.entry.artifact,
        ) ?? false)
      : false;
  const workspaceRef = useRef<HTMLDivElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const selectedTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreDetailFocus = useRef(false);
  const listRef = useRef<HTMLElement>(null);
  const detailPanelRef = useRef<HTMLElement>(null);
  const detailHeadingRef = useRef<HTMLHeadingElement>(null);
  const detailToggleRef = useRef<HTMLButtonElement>(null);
  const suppressToggleTooltip = useRef(false);
  const detailBodyRef = useRef<HTMLDivElement>(null);
  const detailMainRef = useRef<HTMLDivElement>(null);
  const detailPropertiesRef = useRef<HTMLElement>(null);
  const compactLayout = useSyncExternalStore(
    subscribeToCompactLayout,
    isCompactLayout,
  );

  const contextKey = useMemo(
    () =>
      JSON.stringify([
        generation ?? null,
        scopeId,
        nativeContext?.connectionId ?? null,
        nativeContext?.report.connectionIdentity?.value?.server_id ??
          nativeContext?.report.discovery?.server?.server_id ??
          null,
        nativeContext?.report.connectionIdentity?.value?.authentication ?? null,
        nativeContext?.report.connectionIdentity?.value?.access_mode ?? null,
        connectionPrincipal(nativeContext?.report)?.type ?? null,
        connectionPrincipal(nativeContext?.report)?.id ?? null,
      ]),
    [generation, nativeContext, scopeId],
  );
  const contextKeyRef = useRef(contextKey);
  useLayoutEffect(() => {
    if (contextKeyRef.current === contextKey) return;
    contextKeyRef.current = contextKey;
    searchVersion.current++;
    detailVersion.current++;
    searchInFlightRef.current = false;
    detailInFlightRef.current = false;
    restoreSearchRetryFocusRef.current = false;
    restoreDetailRetryFocusRef.current = false;
    setSearchRetrying(false);
    setDetailRetrying(false);
    setSearch(undefined);
    setDetail(undefined);
    setSelectedId(null);
    setSavedSelection(undefined);
    setDetailsExpanded(false);
  }, [contextKey]);

  const clearPrivateResults = useCallback(() => {
    readAccessVersion.current++;
    searchInFlightRef.current = false;
    detailInFlightRef.current = false;
    restoreSearchRetryFocusRef.current = false;
    restoreDetailRetryFocusRef.current = false;
    setSearchRetrying(false);
    setDetailRetrying(false);
    preloadedDetailRef.current = null;
    setSavedItems([]);
    setSavedSelection(undefined);
    setInventoryReload((current) => current + 1);
    setSearch(undefined);
    setReadAccessError(null);
    setDetail(undefined);
    setSelectedId(null);
    setDetailsExpanded(false);
    setEditing(null);
    setEditDraft("");
    setEditSubmitted(false);
    setEditError(null);
    setEditUnknownOutcome(false);
    setForgetFeedback(new Map());
  }, []);

  const refreshAfterFailure = useCallback(
    (error: unknown, current = true) => {
      const code = connectionErrorCode(error);
      if (
        current &&
        (code === "stale_context" ||
          code === "not_connected" ||
          code === "scope_required")
      ) {
        setContextBlocked(true);
        clearPrivateResults();
        setSavedCount(null);
      }
      if (onState) {
        void desktopApi.state().then(
          (next) => {
            onState(next);
            if (
              next.active &&
              next.active.generation === generation &&
              next.active.scope
            )
              setContextBlocked(false);
          },
          () => {
            // Keep private results hidden until the context can be verified again.
          },
        );
      }
    },
    [clearPrivateResults, generation, onState],
  );

  const refreshAfterReadFailure = useCallback(
    (error: unknown, current: boolean) => {
      const code = connectionErrorCode(error);
      const denied = code === "forbidden" || code === "unauthorized";
      if (denied) {
        clearPrivateResults();
        setReadAccessDenied(true);
        // A superseded read can invalidate an in-flight search. Start it again
        // using the new access version without reporting the old read's error.
        if (!current) setSearchRetry((attempt) => attempt + 1);
      }
      refreshAfterFailure(error, current);
      return denied;
    },
    [clearPrivateResults, refreshAfterFailure],
  );

  useEffect(() => {
    if (
      generation === undefined ||
      !canSearch ||
      !searchTerm ||
      readAccessError != null
    )
      return;
    let current = true;
    const requestContext = contextKeyRef.current;
    const version = ++searchVersion.current;
    searchInFlightRef.current = false;
    restoreSearchRetryFocusRef.current = false;
    setSearchRetrying(false);
    const timer = window.setTimeout(() => {
      const access = readAccessVersion.current;
      void desktopApi.search(generation, searchTerm).then(
        ({ hits }) => {
          if (
            current &&
            mountedRef.current &&
            requestContext === contextKeyRef.current &&
            access === readAccessVersion.current &&
            version === searchVersion.current
          ) {
            setReadAccessDenied(false);
            setReadAccessError(null);
            setSearch({
              term: searchTerm,
              items: hits.map((hit) =>
                nativeMemoryItem(hit.artifact, hit.text, "active"),
              ),
            });
          }
        },
        (error: unknown) => {
          if (
            !mountedRef.current ||
            requestContext !== contextKeyRef.current ||
            access !== readAccessVersion.current
          )
            return;
          // A superseded denial still revokes cached access, but must not
          // replace a fresh query with an obsolete error.
          const latest = current && version === searchVersion.current;
          refreshAfterReadFailure(error, latest);
          if (latest) setSearch({ term: searchTerm, items: [], error });
        },
      );
    }, 250);
    return () => {
      current = false;
      window.clearTimeout(timer);
      searchVersion.current++;
      searchInFlightRef.current = false;
      restoreSearchRetryFocusRef.current = false;
      setSearchRetrying(false);
    };
  }, [
    canSearch,
    generation,
    readAccessError,
    refreshAfterReadFailure,
    searchRetry,
    searchTerm,
  ]);

  function retrySearch() {
    if (
      generation === undefined ||
      !canSearch ||
      !searchTerm ||
      readAccessError != null ||
      searchInFlightRef.current
    )
      return;
    const term = searchTerm;
    const currentGeneration = generation;
    const requestContext = contextKeyRef.current;
    const version = ++searchVersion.current;
    const access = readAccessVersion.current;
    searchInFlightRef.current = true;
    restoreSearchRetryFocusRef.current = true;
    setSearchRetrying(true);
    void desktopApi.search(currentGeneration, term).then(
      ({ hits }) => {
        if (
          !mountedRef.current ||
          requestContext !== contextKeyRef.current ||
          version !== searchVersion.current
        )
          return;
        searchInFlightRef.current = false;
        restoreSearchRetryFocusRef.current = false;
        setSearchRetrying(false);
        if (access !== readAccessVersion.current) return;
        setReadAccessDenied(false);
        setReadAccessError(null);
        setSearch({
          term,
          items: hits.map((hit) =>
            nativeMemoryItem(hit.artifact, hit.text, "active"),
          ),
        });
      },
      (error: unknown) => {
        if (!mountedRef.current || requestContext !== contextKeyRef.current)
          return;
        const latest = version === searchVersion.current;
        if (latest) {
          searchInFlightRef.current = false;
          setSearchRetrying(false);
        }
        if (access !== readAccessVersion.current) return;
        refreshAfterReadFailure(error, latest);
        if (latest) setSearch({ term, items: [], error });
      },
    );
  }

  useEffect(() => {
    if (
      !searchRetrying &&
      restoreSearchRetryFocusRef.current &&
      searchRetryButtonRef.current &&
      !searchRetryButtonRef.current.disabled
    ) {
      restoreSearchRetryFocusRef.current = false;
      if (
        document.activeElement === document.body ||
        document.activeElement === null
      ) {
        searchRetryButtonRef.current.focus({ preventScroll: true });
      }
    }
  }, [searchRetrying, search]);

  const onInventoryFailure = useCallback(
    (error: unknown) => {
      if (refreshAfterReadFailure(error, true)) setReadAccessError(error);
    },
    [refreshAfterReadFailure],
  );
  const { page: inventory, loadMore } = useMemoryInventory(
    canList && !searchTerm && readAccessError == null ? generation : undefined,
    lifecycle,
    inventoryReload,
    onInventoryFailure,
  );
  useEffect(() => {
    if (inventory && !inventory.error && !inventory.loadingMore)
      setReadAccessDenied(false);
  }, [inventory]);
  const inventoryExpired =
    connectionErrorCode(inventory?.error) === "cursor_expired";

  function restartInventory() {
    setSavedSelection(undefined);
    setInventoryReload((current) => current + 1);
  }

  useEffect(() => {
    setMemoriesByScope((current) =>
      Object.hasOwn(current, scopeId)
        ? current
        : {
            ...current,
            [scopeId]: buildPreviewMemories(language, initialCount),
          },
    );
    setQuery("");
    setSearch(undefined);
    setStatus("active");
    setSource("all");
    setSort("created");
    setSelectedId(null);
    setDetailsExpanded(false);
    setAdding(false);
    setDraft("");
    setAddSubmitted(false);
    setEditing(null);
    setEditDraft("");
    setEditSubmitted(false);
    setEditError(null);
    setEditUnknownOutcome(false);
    setReloadingLatest(false);
    setForgettingId(null);
    setForgetFeedback(new Map());
    setMemoryNotice(null);
    setStateNotification(null);
  }, [scopeId]);

  useEffect(() => {
    const scrollContainer = workspaceRef.current?.closest("main");
    if (!scrollContainer) return;
    const updateBackToTop = () =>
      setShowBackToTop(scrollContainer.scrollTop > 480);
    updateBackToTop();
    scrollContainer.addEventListener("scroll", updateBackToTop, {
      passive: true,
    });
    return () => scrollContainer.removeEventListener("scroll", updateBackToTop);
  }, []);

  function scrollToTop() {
    headingRef.current?.focus({ preventScroll: true });
    const reduceMotion = window.matchMedia?.(
      "(prefers-reduced-motion: reduce)",
    ).matches;
    workspaceRef.current?.closest("main")?.scrollTo({
      top: 0,
      behavior: reduceMotion ? "auto" : "smooth",
    });
  }

  function updateMemories(update: (current: MemoryItem[]) => MemoryItem[]) {
    setMemoriesByScope((current) => ({
      ...current,
      [scopeId]: update(current[scopeId] ?? []),
    }));
  }

  const visible = useMemo(() => {
    if (native) {
      if (contextBlocked || readAccessDenied) return [];
      if (!searchTerm) {
        if (!canList) return savedItems;
        return (inventory?.items ?? []).map((record) =>
          nativeMemoryItem(record.artifact, record.text, record.state),
        );
      }
      return search?.term === searchTerm ? search.items : [];
    }
    const normalized = query.trim().toLocaleLowerCase();
    return memories
      .filter((item) => item.state === status || item.id === selectedId)
      .filter((item) => source === "all" || item.source === source)
      .filter(
        (item) =>
          !normalized || item.text.toLocaleLowerCase().includes(normalized),
      )
      .sort((left, right) => {
        if (sort === "recalls") return right.recalls - left.recalls;
        const field = sort === "used" ? "lastUsedAt" : "createdAt";
        return Date.parse(right[field]) - Date.parse(left[field]);
      });
  }, [
    canList,
    contextBlocked,
    inventory?.items,
    memories,
    native,
    query,
    readAccessDenied,
    savedItems,
    search,
    searchTerm,
    selectedId,
    sort,
    source,
    status,
  ]);
  const selected =
    (native ? visible : memories).find((item) => item.id === selectedId) ??
    (savedSelection?.id === selectedId ? savedSelection : undefined);
  const previewSelection =
    selected && !("reference" in selected) ? selected : undefined;
  const selectedIndex = visible.findIndex((item) => item.id === selectedId);
  const selectedReference =
    selected && "reference" in selected ? selected.reference : undefined;
  const selectedFamily = selectedReference?.family;
  const selectedArtifact = selectedReference?.artifact_id;
  const selectedRevision = selectedReference?.revision;
  const nativeState =
    selected && "reference" in selected ? selected.state : undefined;
  const selectedNative =
    selected && "reference" in selected ? selected : undefined;
  const selectedNativeRef = useRef(selectedNative);
  useLayoutEffect(() => {
    selectedNativeRef.current = selectedNative;
  }, [selectedNative]);
  const feedback = selectedArtifact
    ? forgetFeedback.get(selectedArtifact)
    : undefined;
  const currentDetail =
    canRead && selectedReference && detail?.id === selectedId
      ? detail
      : undefined;
  const detailOpen = !!selected;
  const standaloneDetails = detailOpen && (compactLayout || detailsExpanded);
  const splitScroll = detailsExpanded && !compactLayout;

  useLayoutEffect(() => {
    if (!standaloneDetails || adding || editing !== null) return;
    detailPanelRef.current?.scrollIntoView({ block: "nearest" });
    const focused = document.activeElement;
    if (focused === document.body || listRef.current?.contains(focused))
      detailHeadingRef.current?.focus({ preventScroll: true });
  }, [adding, editing, standaloneDetails]);

  useLayoutEffect(() => {
    const focused = document.activeElement;
    const body = detailBodyRef.current;
    const main = detailMainRef.current;
    const properties = detailPropertiesRef.current;
    if (!focused || !body?.contains(focused)) return;

    if (splitScroll && focused === body) {
      main?.focus({ preventScroll: true });
    } else if (!splitScroll && (focused === main || focused === properties)) {
      body.focus({ preventScroll: true });
    } else {
      focused.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }, [splitScroll]);

  useLayoutEffect(() => {
    if (detailOpen) return;
    const trigger = selectedTriggerRef.current;
    selectedTriggerRef.current = null;
    if (!restoreDetailFocus.current) return;
    restoreDetailFocus.current = false;
    if (trigger?.isConnected && !trigger.disabled) trigger.focus();
    else headingRef.current?.focus();
  }, [detailOpen]);

  useLayoutEffect(() => {
    for (const region of [detailBodyRef, detailMainRef, detailPropertiesRef]) {
      if (region.current) region.current.scrollTop = 0;
    }
  }, [selectedId]);

  useEffect(() => {
    if (
      generation === undefined ||
      !canRead ||
      selectedFamily === undefined ||
      selectedArtifact === undefined ||
      selectedRevision === undefined ||
      !selectedId
    ) {
      detailVersion.current++;
      detailInFlightRef.current = false;
      restoreDetailRetryFocusRef.current = false;
      setDetailRetrying(false);
      setDetail(undefined);
      return;
    }
    if (preloadedDetailRef.current?.itemId === selectedId) {
      const preloaded = preloadedDetailRef.current.entry;
      preloadedDetailRef.current = null;
      detailVersion.current++;
      detailInFlightRef.current = false;
      restoreDetailRetryFocusRef.current = false;
      setDetailRetrying(false);
      setDetail({ id: selectedId, entry: preloaded });
      return;
    }
    setDetail(undefined);
    let current = true;
    const requestContext = contextKeyRef.current;
    const version = ++detailVersion.current;
    detailInFlightRef.current = false;
    restoreDetailRetryFocusRef.current = false;
    setDetailRetrying(false);
    const access = readAccessVersion.current;
    void desktopApi
      .atomicEntry(generation, {
        family: selectedFamily,
        artifact_id: selectedArtifact,
        revision: selectedRevision,
      })
      .then(
        (entry) => {
          if (
            current &&
            mountedRef.current &&
            requestContext === contextKeyRef.current &&
            access === readAccessVersion.current &&
            version === detailVersion.current
          )
            setDetail({ id: selectedId, entry });
        },
        (error: unknown) => {
          if (
            !mountedRef.current ||
            requestContext !== contextKeyRef.current ||
            access !== readAccessVersion.current
          )
            return;
          const latest = current && version === detailVersion.current;
          if (latest) setDetail({ id: selectedId, error });
          if (
            refreshAfterReadFailure(error, latest) &&
            (latest || !searchTermRef.current)
          )
            setReadAccessError(error);
        },
      );
    return () => {
      current = false;
      detailVersion.current++;
      detailInFlightRef.current = false;
      restoreDetailRetryFocusRef.current = false;
      setDetailRetrying(false);
    };
  }, [
    canRead,
    generation,
    refreshAfterReadFailure,
    selectedArtifact,
    selectedFamily,
    selectedId,
    selectedRevision,
  ]);

  function retryDetail() {
    if (
      generation === undefined ||
      !canRead ||
      !selectedId ||
      selectedFamily === undefined ||
      selectedArtifact === undefined ||
      selectedRevision === undefined ||
      detailInFlightRef.current
    )
      return;
    const targetId = selectedId;
    const targetReference: ArtifactReference = {
      family: selectedFamily,
      artifact_id: selectedArtifact,
      revision: selectedRevision,
    };
    const currentGeneration = generation;
    const requestContext = contextKeyRef.current;
    const version = ++detailVersion.current;
    const access = readAccessVersion.current;
    detailInFlightRef.current = true;
    restoreDetailRetryFocusRef.current = true;
    setDetailRetrying(true);
    void desktopApi.atomicEntry(currentGeneration, targetReference).then(
      (entry) => {
        if (
          !mountedRef.current ||
          requestContext !== contextKeyRef.current ||
          version !== detailVersion.current
        )
          return;
        detailInFlightRef.current = false;
        restoreDetailRetryFocusRef.current = false;
        setDetailRetrying(false);
        if (access !== readAccessVersion.current) return;
        setDetail({ id: targetId, entry });
      },
      (error: unknown) => {
        if (!mountedRef.current || requestContext !== contextKeyRef.current)
          return;
        const latest = version === detailVersion.current;
        if (latest) {
          detailInFlightRef.current = false;
          setDetailRetrying(false);
        }
        if (access !== readAccessVersion.current) return;
        if (latest) setDetail({ id: targetId, error });
        if (
          refreshAfterReadFailure(error, latest) &&
          (latest || !searchTermRef.current)
        )
          setReadAccessError(error);
      },
    );
  }

  useEffect(() => {
    if (
      !detailRetrying &&
      restoreDetailRetryFocusRef.current &&
      detailRetryButtonRef.current &&
      !detailRetryButtonRef.current.disabled
    ) {
      restoreDetailRetryFocusRef.current = false;
      if (
        document.activeElement === document.body ||
        document.activeElement === null
      ) {
        detailRetryButtonRef.current.focus({ preventScroll: true });
      }
    }
  }, [detailRetrying, detail]);

  useEffect(() => {
    if (selectedId && !selected) {
      setSelectedId(null);
      setDetailsExpanded(false);
    }
  }, [selectedId, selected]);

  const closeDetails = useCallback(() => {
    restoreDetailFocus.current = true;
    setSelectedId(null);
    setSavedSelection(undefined);
    setDetailsExpanded(false);
  }, []);

  const focusDetailToggle = useCallback(() => {
    const button = detailToggleRef.current;
    if (!button || document.activeElement === button) return;
    suppressToggleTooltip.current = true;
    try {
      button.focus({ preventScroll: true });
    } finally {
      suppressToggleTooltip.current = false;
    }
  }, []);

  useEffect(() => {
    if (!detailOpen || adding || editing !== null || confirmation !== null)
      return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      event.preventDefault();
      if (detailsExpanded && !compactLayout) {
        setDetailsExpanded(false);
        focusDetailToggle();
      } else {
        closeDetails();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    adding,
    closeDetails,
    compactLayout,
    confirmation,
    detailOpen,
    detailsExpanded,
    editing,
    focusDetailToggle,
  ]);

  function selectMemory(id: string, trigger?: HTMLButtonElement) {
    if (trigger) {
      selectedTriggerRef.current = trigger;
      setSavedSelection(undefined);
    }
    setSelectedId(id);
  }

  function selectRelative(offset: -1 | 1) {
    const nextIndex = selectedIndex + offset;
    const next = visible[nextIndex];
    if (!next) return;
    // The current navigation button becomes disabled at the end of the list.
    if (!visible[nextIndex + offset]) focusDetailToggle();
    selectMemory(next.id);
  }

  function toggleState(item: MemoryItem) {
    const next = item.state === "active" ? "stopped" : "active";
    updateMemories((current) =>
      current.map((memory) =>
        memory.id === item.id ? { ...memory, state: next } : memory,
      ),
    );
    setStateNotification(next);
  }

  function closeEntry() {
    setDraft("");
    setAdding(false);
    setAddSubmitted(false);
    setSaveError(null);
  }

  function closeEdit() {
    setEditing(null);
    setEditDraft("");
    setEditSubmitted(false);
    setEditError(null);
    setEditUnknownOutcome(false);
  }

  function startNativeEdit(entry: AtomicMemoryDetail) {
    setEditing({
      kind: "native",
      entry,
      keepSummary: !looksLikeDefaultSummary(entry),
      originalText: entry.text,
    });
    setEditDraft(entry.text);
    setEditSubmitted(false);
    setEditError(null);
    setEditUnknownOutcome(false);
  }

  function startPreviewEdit(item: MemoryItem) {
    setEditing({
      kind: "preview",
      item,
      originalText: item.text,
    });
    setEditDraft(item.text);
    setEditSubmitted(false);
    setEditError(null);
    setEditUnknownOutcome(false);
  }

  function applyUpdatedNativeItem(updated: AtomicMemoryDetail) {
    const nextItem = nativeMemoryItem(updated.artifact, updated.text, "active");
    preloadedDetailRef.current = { itemId: nextItem.id, entry: updated };
    setSavedItems((current) =>
      current.map((item) =>
        item.reference.artifact_id === updated.artifact.artifact_id
          ? nextItem
          : item,
      ),
    );
    setSearch((current) =>
      current
        ? {
            ...current,
            items: current.items.map((item) =>
              item.reference.artifact_id === updated.artifact.artifact_id
                ? nextItem
                : item,
            ),
          }
        : current,
    );
    if (canList) {
      setSavedSelection(nextItem);
      setInventoryReload((current) => current + 1);
    }
    setSelectedId(nextItem.id);
  }

  function removeNativeItem(artifactId: string) {
    refreshSearchAfterMutation();
    const currentSelection = selectedNativeRef.current;
    if (canList) {
      if (currentSelection?.reference.artifact_id !== artifactId)
        setSavedSelection(currentSelection);
      setInventoryReload((current) => current + 1);
    }
    setSavedItems((current) =>
      current.filter((item) => item.reference.artifact_id !== artifactId),
    );
    setSearch((current) =>
      current
        ? {
            ...current,
            items: current.items.filter(
              (item) => item.reference.artifact_id !== artifactId,
            ),
          }
        : current,
    );
    if (currentSelection?.reference.artifact_id === artifactId) {
      preloadedDetailRef.current = null;
      setDetail(undefined);
      closeDetails();
    }
  }

  function updateForgetFeedback(artifactId: string, value?: ForgetFeedback) {
    setForgetFeedback((current) => {
      const next = new Map(current);
      if (value) next.set(artifactId, value);
      else next.delete(artifactId);
      return next;
    });
  }

  async function requestCloseEdit() {
    if (
      editSaving ||
      reloadingLatest ||
      (hasEditDraft && !(await confirm(connectionMessages[language].discard)))
    )
      return;
    closeEdit();
  }

  async function reloadLatestEntry(artifactId: string, openInEditor: boolean) {
    if (!activeTarget || reloadingLatest || !canRead) return;
    if (!canReadState) {
      setSearchRetry((attempt) => attempt + 1);
      return;
    }
    setReloadingLatest(true);
    const access = readAccessVersion.current;
    try {
      const latestState = await desktopApi.atomicMemoryState(
        activeTarget.generation,
        artifactId,
      );
      if (!mountedRef.current || access !== readAccessVersion.current) return;
      if (latestState.state !== "active") {
        removeNativeItem(artifactId);
        closeEdit();
        updateForgetFeedback(artifactId);
        if (selectedNativeRef.current?.reference.artifact_id !== artifactId)
          return;
        setMemoryNotice({
          tone: "default",
          title:
            latestState.state === "forgotten"
              ? t.alreadyForgotten
              : t.notActiveNotice,
        });
        return;
      }
      const latestEntry = await desktopApi.atomicEntry(
        activeTarget.generation,
        latestState.artifact,
      );
      if (!mountedRef.current || access !== readAccessVersion.current) return;
      updateForgetFeedback(artifactId);
      if (selectedNativeRef.current?.reference.artifact_id !== artifactId)
        return;
      applyUpdatedNativeItem(latestEntry);
      if (openInEditor) {
        startNativeEdit(latestEntry);
      }
    } catch (error) {
      if (!mountedRef.current || access !== readAccessVersion.current) return;
      if (refreshAfterReadFailure(error, true)) setReadAccessError(error);
      else if (openInEditor) setEditError(error);
      else
        updateForgetFeedback(artifactId, {
          ...forgetFeedback.get(artifactId),
          error,
        });
    } finally {
      if (mountedRef.current) setReloadingLatest(false);
    }
  }

  async function saveEdit() {
    setEditSubmitted(true);
    if (!editing || editSaving || reloadingLatest) return;
    const text = editDraft.trim();
    if (!text) return;
    if (editDraft === editing.originalText) return;
    if (editing.kind === "preview") {
      updateMemories((current) =>
        current.map((memory) =>
          memory.id === editing.item.id ? { ...memory, text } : memory,
        ),
      );
      setMemoryNotice({ tone: "success", title: t.updated });
      closeEdit();
      return;
    }
    if (!activeTarget || !canEdit || writePending || editRetryBlocked) return;
    if (new TextEncoder().encode(editDraft).length > 8192) {
      setEditError({ code: "invalid_input" });
      return;
    }
    const finish = submissions?.begin(
      editDraft,
      activeTarget,
      serviceName,
      scopeTitle,
      editing.entry.artifact,
    );
    setEditSaving(true);
    setEditError(null);
    setEditUnknownOutcome(false);
    setMemoryNotice(null);
    const access = readAccessVersion.current;
    try {
      const outcome = await desktopApi.replaceAtomicMemory(
        activeTarget.generation,
        editing.entry.artifact,
        editing.entry.kind,
        editDraft,
        editing.keepSummary ? editing.entry.description : undefined,
      );
      finish?.(outcome.record);
      if (!mountedRef.current) return;
      if (
        outcome.record.status === "unknown" ||
        outcome.record.status === "pending"
      ) {
        setEditUnknownOutcome(true);
        refreshAfterFailure(outcome.record.error);
        return;
      }
      if (outcome.record.status === "failed") {
        const failure = outcome.record.error ?? { code: "server" };
        setEditError(failure);
        refreshAfterFailure(failure);
        return;
      }
      if (!outcome.result) {
        refreshAfterFailure({ code: "stale_context" });
        closeEdit();
        return;
      }
      if (access === readAccessVersion.current && !readAccessDenied) {
        refreshSearchAfterMutation();
        applyUpdatedNativeItem(outcome.result);
      }
      setMemoryNotice({ tone: "success", title: t.updated });
      closeEdit();
    } catch (error) {
      const dispatched =
        typeof error === "object" && error !== null && "dispatched" in error
          ? error.dispatched
          : undefined;
      finish?.(null, typeof dispatched === "boolean" ? dispatched : undefined);
      if (!mountedRef.current) return;
      setEditError(error);
      refreshAfterFailure(error);
    } finally {
      if (mountedRef.current) setEditSaving(false);
    }
  }

  async function forgetNativeMemory(entry: AtomicMemoryDetail) {
    const artifactId = entry.artifact.artifact_id;
    if (
      !activeTarget ||
      !canForget ||
      forgettingId ||
      writePending ||
      forgetFeedback.get(artifactId)?.unknown
    )
      return;
    const confirmed = await confirm({
      title: t.forgetConfirmTitle,
      message: t.forgetConfirmMessage,
      confirmLabel: t.forgetConfirmAction,
      destructive: true,
    });
    if (!confirmed || !mountedRef.current) return;
    setForgettingId(artifactId);
    updateForgetFeedback(artifactId);
    setMemoryNotice(null);
    const access = readAccessVersion.current;
    let readingState = true;
    try {
      const state = await desktopApi.atomicMemoryState(
        activeTarget.generation,
        entry.artifact.artifact_id,
      );
      if (!mountedRef.current || access !== readAccessVersion.current) return;
      if (state.state !== "active") {
        removeNativeItem(artifactId);
        if (selectedNativeRef.current?.reference.artifact_id !== artifactId)
          return;
        setMemoryNotice({
          tone: "default",
          title:
            state.state === "forgotten"
              ? t.alreadyForgotten
              : t.notActiveNotice,
        });
        return;
      }
      if (state.artifact.revision !== entry.artifact.revision) {
        updateForgetFeedback(artifactId, { error: { code: "conflict" } });
        return;
      }
      readingState = false;
      const outcome = await desktopApi.forgetAtomicMemory(
        activeTarget.generation,
        entry.artifact,
        state.state_version,
      );
      if (!mountedRef.current) return;
      if (
        outcome.record.status === "unknown" ||
        outcome.record.status === "pending"
      ) {
        updateForgetFeedback(artifactId, { unknown: true });
        refreshAfterFailure(outcome.record.error);
        return;
      }
      if (outcome.record.status === "failed") {
        const failure = outcome.record.error ?? { code: "server" };
        updateForgetFeedback(artifactId, { error: failure });
        refreshAfterFailure(failure);
        return;
      }
      if (!outcome.result) {
        refreshAfterFailure({ code: "stale_context" });
        return;
      }
      if (access === readAccessVersion.current && !readAccessDenied) {
        removeNativeItem(entry.artifact.artifact_id);
      }
      if (selectedNativeRef.current?.reference.artifact_id === artifactId)
        setMemoryNotice({ tone: "success", title: t.forgetSuccess });
    } catch (error) {
      if (!mountedRef.current || access !== readAccessVersion.current) return;
      if (readingState && refreshAfterReadFailure(error, true)) {
        setReadAccessError(error);
        return;
      }
      updateForgetFeedback(artifactId, { error });
      if (!readingState) refreshAfterFailure(error);
    } finally {
      if (mountedRef.current) setForgettingId(null);
    }
  }

  function updateQuery(value: string) {
    if (value.trim() !== searchTerm) {
      searchVersion.current++;
      searchInFlightRef.current = false;
      restoreSearchRetryFocusRef.current = false;
      setSearchRetrying(false);
      setSavedSelection(undefined);
      setSearch(undefined);
      setReadAccessError(null);
    }
    setQuery(value);
  }

  async function requestCloseEntry() {
    if (
      saving ||
      (hasDraft && !(await confirm(connectionMessages[language].discard)))
    )
      return;
    closeEntry();
  }

  async function addMemory() {
    setAddSubmitted(true);
    const text = draft.trim();
    if (!text || !canSave || saving || writePending || retryBlocked) return;
    if (activeTarget) {
      if (new TextEncoder().encode(draft).length > 8192) {
        setSaveError({ code: "invalid_input" });
        return;
      }
      const finish = submissions?.begin(
        draft,
        activeTarget,
        serviceName,
        scopeTitle,
      );
      setSaving(true);
      setSaveError(null);
      setSavedCount(null);
      const access = readAccessVersion.current;
      try {
        const outcome = await desktopApi.remember(
          activeTarget.generation,
          draft,
        );
        finish?.(outcome.record);
        if (
          outcome.record.status === "unknown" ||
          outcome.record.status === "pending"
        ) {
          refreshAfterFailure(outcome.record.error);
          return;
        }
        if (outcome.record.status === "failed") {
          const failure = outcome.record.error ?? { code: "server" };
          setSaveError(failure);
          refreshAfterFailure(failure);
          return;
        }
        if (!outcome.result) {
          refreshAfterFailure({ code: "stale_context" });
          closeEntry();
          return;
        }
        const { changed, records } = outcome.result;
        const createdCount = changed ? records.length : 0;
        if (
          createdCount > 0 &&
          access === readAccessVersion.current &&
          !readAccessDenied
        ) {
          const recorded = records.map((record) =>
            nativeMemoryItem(record.artifact, record.text, record.state),
          );
          const item = canRead ? recorded[0] : undefined;
          selectedTriggerRef.current = null;
          setQuery("");
          setSearch(undefined);
          setLifecycle(null);
          setSelectedId(item?.id ?? null);
          if (canList) {
            setInventoryReload((current) => current + 1);
            setSavedSelection(item);
          } else {
            setSavedItems((current) => [
              ...recorded,
              ...current.filter(
                (item) => !recorded.some((record) => record.id === item.id),
              ),
            ]);
          }
        }
        setSavedCount(createdCount);
        closeEntry();
      } catch (error) {
        const dispatched =
          typeof error === "object" && error !== null && "dispatched" in error
            ? error.dispatched
            : undefined;
        finish?.(
          null,
          typeof dispatched === "boolean" ? dispatched : undefined,
        );
        setSaveError(error);
        refreshAfterFailure(error);
      } finally {
        setSaving(false);
      }
      return;
    }
    const now = new Date().toISOString();
    const item: MemoryItem = {
      id: `memory-${Date.now()}`,
      text: draft.trim(),
      source: "manual",
      state: "active",
      createdAt: now,
      lastUsedAt: now,
      recalls: 0,
      excerpts: [draft.trim()],
    };
    updateMemories((current) => [item, ...current]);
    closeEntry();
    setStatus("active");
    setSelectedId(item.id);
  }

  const editFieldMissing = editSubmitted && !editDraft.trim();
  const editUnchanged = editing !== null && editDraft === editing.originalText;
  let editFieldDescribedBy: string | undefined;
  if (editFieldMissing) {
    editFieldDescribedBy = "memory-edit-content-error";
  } else if (editUnchanged) {
    editFieldDescribedBy = "memory-edit-unchanged-hint";
  }
  const editReloadAction =
    editing?.kind === "native" && canRead && canReadState ? (
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={reloadingLatest || editSaving}
        onClick={() =>
          void reloadLatestEntry(editing.entry.artifact.artifact_id, true)
        }
      >
        {reloadingLatest ? t.reloadingLatest : t.reloadLatest}
      </Button>
    ) : undefined;
  let countLabel: string | undefined;
  if (!native) {
    countLabel = t.result(visible.length);
  } else if (readAccessError == null && !contextBlocked) {
    if (searchTerm && search?.term === searchTerm && !search.error) {
      countLabel = t.results(visible.length);
    } else if (!searchTerm && canList && inventory) {
      if (inventory.next_cursor) countLabel = t.loaded(visible.length);
      else if (!inventory.error) countLabel = t.result(visible.length);
    } else if (!searchTerm && !canList && visible.length) {
      countLabel = t.savedHere(visible.length);
    }
  }

  return (
    <div ref={workspaceRef} className="memory-workspace">
      <div className="memory-page-heading">
        <h2 ref={headingRef} className="memory-page-title" tabIndex={-1}>
          {t.title}
        </h2>
        {countLabel && (
          <span className="memory-count-badge" aria-live="polite">
            {countLabel}
          </span>
        )}
      </div>

      <section className="memory-toolbar" aria-label={t.search}>
        <div className="memory-toolbar-controls">
          <label className="memory-search-field">
            <span className="sr-only">{t.search}</span>
            <InputIcon>
              <Search />
            </InputIcon>
            <Input
              adornment="leading"
              disabled={!canSearch}
              value={query}
              onChange={(event) => updateQuery(event.target.value)}
              placeholder={t.search}
            />
          </label>
          {canList && (
            <Select
              value={searchTerm ? "active" : (lifecycle ?? "all")}
              disabled={!!searchTerm}
              onValueChange={(value) => {
                setSavedSelection(undefined);
                setLifecycle(
                  value === "all" ? null : (value as AtomicMemoryState),
                );
              }}
            >
              <SelectTrigger aria-label={t.status}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t.allStates}</SelectItem>
                <SelectItem value="active">{t.active}</SelectItem>
                <SelectItem value="forgotten">{t.forgotten}</SelectItem>
                <SelectItem value="merged">{t.merged}</SelectItem>
                <SelectItem value="retired">{t.retired}</SelectItem>
              </SelectContent>
            </Select>
          )}
          {!native && (
            <>
              <Select
                value={status}
                onValueChange={(value) => setStatus(value as MemoryState)}
              >
                <SelectTrigger aria-label={t.status}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="active">{t.active}</SelectItem>
                  <SelectItem value="stopped">{t.stopped}</SelectItem>
                </SelectContent>
              </Select>
              <Select
                value={source}
                onValueChange={(value) =>
                  setSource(value as MemorySource | "all")
                }
              >
                <SelectTrigger aria-label={t.source}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t.allSources}</SelectItem>
                  <SelectItem value="automatic">{t.automatic}</SelectItem>
                  <SelectItem value="manual">{t.manual}</SelectItem>
                </SelectContent>
              </Select>
              <Select
                value={sort}
                onValueChange={(value) => setSort(value as SortMode)}
              >
                <SelectTrigger aria-label={t.sort}>
                  <ListFilter className="memory-sort-icon" aria-hidden="true" />
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="created">{t.created}</SelectItem>
                  <SelectItem value="used">{t.used}</SelectItem>
                  <SelectItem value="recalls">{t.recalls}</SelectItem>
                </SelectContent>
              </Select>
            </>
          )}
        </div>
        <PageActionButton disabled={!canSave} onClick={() => setAdding(true)}>
          {t.add}
        </PageActionButton>
      </section>

      <div
        className="memory-workspace-content"
        data-detail-open={detailOpen}
        data-detail-expanded={detailsExpanded}
      >
        <section
          ref={listRef}
          className="memory-list"
          aria-label={t.title}
          inert={standaloneDetails}
        >
          {readAccessError != null ? (
            <ErrorFeedback
              error={readAccessError}
              language={language}
              action={
                (searchTerm ? canSearch : canList) && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => setReadAccessError(null)}
                  >
                    {t.retry}
                  </Button>
                )
              }
            />
          ) : capabilitiesUnavailable && !contextBlocked && !visible.length ? (
            <PageFeedback
              kind="error"
              title={
                connectionMessages[language].operation_capabilities_unavailable
              }
            />
          ) : canList && !searchTerm && !inventory ? (
            <PageFeedback kind="loading" title={t.loading} />
          ) : canList &&
            !searchTerm &&
            inventory?.error &&
            !inventory.items.length ? (
            <div className="memory-list-page">
              <ErrorFeedback error={inventory.error} language={language} />
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={restartInventory}
              >
                {t.retry}
              </Button>
            </div>
          ) : native &&
            searchTerm &&
            search?.term === searchTerm &&
            search.error ? (
            <ErrorFeedback
              error={search.error}
              language={language}
              action={
                canSearch && isRetryableMemoryReadError(search.error) ? (
                  <>
                    <Button
                      ref={searchRetryButtonRef}
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={searchRetrying}
                      aria-busy={searchRetrying || undefined}
                      onClick={retrySearch}
                    >
                      {searchRetrying ? (
                        <>
                          <LoaderCircle
                            aria-hidden="true"
                            className="motion-safe:animate-spin motion-reduce:animate-none"
                          />
                          {t.retrying}
                        </>
                      ) : (
                        t.retry
                      )}
                    </Button>
                    {searchRetrying && (
                      <span
                        role="status"
                        aria-live="polite"
                        className="sr-only"
                      >
                        {t.searching}
                      </span>
                    )}
                  </>
                ) : undefined
              }
            />
          ) : native &&
            searchTerm &&
            canSearch &&
            search?.term !== searchTerm ? (
            <PageFeedback kind="loading" title={t.searching} />
          ) : visible.length ? (
            <ul>
              {visible.map((item) => (
                <li key={item.id}>
                  <Button
                    variant="row"
                    className="memory-list-row"
                    data-selected={selected?.id === item.id}
                    disabled={!canRead}
                    onClick={(event) =>
                      selectMemory(item.id, event.currentTarget)
                    }
                  >
                    <span className="memory-row-copy">
                      <span>
                        <Highlight text={item.text} query={query} />
                      </span>
                    </span>
                    {!("reference" in item) && (
                      <span className="memory-row-usage">
                        <span>{t.recallCount(item.recalls)}</span>
                        <small>
                          {t.lastUsed} {formatDate(item.lastUsedAt, language)}
                        </small>
                      </span>
                    )}
                    <ChevronRight aria-hidden="true" />
                  </Button>
                </li>
              ))}
            </ul>
          ) : (
            <div className="memory-list-empty">
              <Search aria-hidden="true" />
              <span>
                {native
                  ? searchTerm
                    ? t.empty
                    : canList
                      ? lifecycle
                        ? t.empty
                        : t.noData
                      : canSearch
                        ? t.searchPrompt
                        : t.inventoryUnavailable
                  : memories.length === 0
                    ? t.noData
                    : t.empty}
              </span>
            </div>
          )}
          {canList &&
            !searchTerm &&
            inventory?.next_cursor &&
            readAccessError == null && (
              <div className="memory-list-page">
                {inventory.error != null && (
                  <ErrorFeedback error={inventory.error} language={language} />
                )}
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  aria-disabled={inventory.loadingMore}
                  onClick={inventoryExpired ? restartInventory : loadMore}
                >
                  {inventoryExpired
                    ? t.restartInventory
                    : inventory.loadingMore
                      ? t.loadingMore
                      : t.loadMore}
                </Button>
              </div>
            )}
        </section>

        {selected && (
          <aside
            ref={detailPanelRef}
            className="memory-detail"
            aria-label={t.details}
          >
            <header className="memory-detail-header">
              <div className="memory-detail-heading">
                <h3 ref={detailHeadingRef} tabIndex={-1}>
                  {t.details}
                </h3>
              </div>
              <div className="memory-detail-actions">
                {detailsExpanded && (
                  <>
                    {selectedIndex >= 0 && (
                      <span
                        className="memory-detail-position"
                        aria-live="polite"
                      >
                        {selectedIndex + 1} / {visible.length}
                      </span>
                    )}
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <span className="inline-flex">
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            className="memory-detail-icon-button"
                            aria-label={t.previous}
                            disabled={selectedIndex <= 0}
                            onClick={() => selectRelative(-1)}
                          >
                            <ArrowUp aria-hidden="true" />
                          </Button>
                        </span>
                      </TooltipTrigger>
                      <TooltipContent>{t.previous}</TooltipContent>
                    </Tooltip>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <span className="inline-flex">
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            className="memory-detail-icon-button"
                            aria-label={t.next}
                            disabled={
                              selectedIndex < 0 ||
                              selectedIndex >= visible.length - 1
                            }
                            onClick={() => selectRelative(1)}
                          >
                            <ArrowDown aria-hidden="true" />
                          </Button>
                        </span>
                      </TooltipTrigger>
                      <TooltipContent>{t.next}</TooltipContent>
                    </Tooltip>
                  </>
                )}
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      ref={detailToggleRef}
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      className="memory-detail-icon-button"
                      aria-label={detailsExpanded ? t.collapse : t.expand}
                      onFocus={(event) => {
                        if (suppressToggleTooltip.current)
                          event.preventDefault();
                      }}
                      onClick={() => setDetailsExpanded(!detailsExpanded)}
                    >
                      {detailsExpanded ? (
                        <Minimize2
                          className="memory-detail-collapse-icon"
                          aria-hidden="true"
                        />
                      ) : (
                        <Maximize2
                          className="memory-detail-expand-icon"
                          aria-hidden="true"
                        />
                      )}
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>
                    {detailsExpanded ? t.collapse : t.expand}
                  </TooltipContent>
                </Tooltip>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      className="memory-detail-icon-button"
                      aria-label={t.closeDetails}
                      onClick={closeDetails}
                    >
                      <X aria-hidden="true" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>{t.closeDetails}</TooltipContent>
                </Tooltip>
              </div>
            </header>

            <div
              ref={detailBodyRef}
              className="memory-detail-body"
              data-detail-properties={!!previewSelection || !!nativeState}
              // Keep focus until the layout effect can move it to the active scroller.
              tabIndex={splitScroll ? -1 : 0}
            >
              <div
                ref={detailMainRef}
                className="memory-detail-main memory-detail-scroll-region"
                tabIndex={splitScroll ? 0 : -1}
              >
                {currentDetail && "entry" in currentDetail ? (
                  <NativeMemoryDetail
                    entry={currentDetail.entry}
                    language={language}
                    canEdit={canEdit && nativeState === "active"}
                    canForget={canForget && nativeState === "active"}
                    editRestriction={editRestriction}
                    forgetRestriction={forgetRestriction}
                    actionBusy={
                      !!forgettingId ||
                      editSaving ||
                      reloadingLatest ||
                      !!writePending
                    }
                    forgetting={forgettingId === selectedArtifact}
                    forgetError={feedback?.error}
                    forgetUnknownOutcome={!!feedback?.unknown}
                    canReloadLatest={!!canRead && canReadState}
                    reloadingLatest={reloadingLatest}
                    onEdit={() => startNativeEdit(currentDetail.entry)}
                    onForget={() =>
                      void forgetNativeMemory(currentDetail.entry)
                    }
                    onReloadLatest={() =>
                      void reloadLatestEntry(
                        currentDetail.entry.artifact.artifact_id,
                        false,
                      )
                    }
                  />
                ) : (
                  <section className="memory-detail-section">
                    <h4>{t.memoryContent}</h4>
                    {currentDetail && "error" in currentDetail ? (
                      <ErrorFeedback
                        error={currentDetail.error}
                        language={language}
                        title={
                          connectionErrorCode(currentDetail.error) ===
                          "not_found"
                            ? t.revisionNotFoundTitle
                            : undefined
                        }
                        action={
                          canRead &&
                          isRetryableMemoryReadError(currentDetail.error) ? (
                            <>
                              <Button
                                ref={detailRetryButtonRef}
                                type="button"
                                size="sm"
                                variant="outline"
                                disabled={detailRetrying}
                                aria-busy={detailRetrying || undefined}
                                onClick={retryDetail}
                              >
                                {detailRetrying ? (
                                  <>
                                    <LoaderCircle
                                      aria-hidden="true"
                                      className="motion-safe:animate-spin motion-reduce:animate-none"
                                    />
                                    {t.retrying}
                                  </>
                                ) : (
                                  t.retry
                                )}
                              </Button>
                              {detailRetrying && (
                                <span
                                  role="status"
                                  aria-live="polite"
                                  className="sr-only"
                                >
                                  {t.reading}
                                </span>
                              )}
                            </>
                          ) : undefined
                        }
                      >
                        {connectionErrorCode(currentDetail.error) ===
                          "not_found" && <p>{t.revisionNotFoundDetail}</p>}
                      </ErrorFeedback>
                    ) : native ? (
                      <PageFeedback compact kind="loading" title={t.reading} />
                    ) : (
                      <>
                        <p className="memory-detail-text">{selected.text}</p>
                        {previewSelection && (
                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              onClick={() => startPreviewEdit(previewSelection)}
                            >
                              {t.edit}
                            </Button>
                          </div>
                        )}
                      </>
                    )}
                  </section>
                )}
                {previewSelection && (
                  <section className="memory-excerpts">
                    <h4>{t.original}</h4>
                    {previewSelection.excerpts.map((excerpt, index) => (
                      <MemoryExcerpt
                        key={`${selected.id}-${index}`}
                        id={`memory-excerpt-${selected.id}-${index}`}
                        label={t.excerpt(index + 1)}
                        excerpt={excerpt}
                        expandLabel={t.expandExcerpt}
                        collapseLabel={t.collapseExcerpt}
                      />
                    ))}
                  </section>
                )}
              </div>

              {nativeState && (
                <aside
                  ref={detailPropertiesRef}
                  className="memory-detail-properties memory-detail-scroll-region"
                  tabIndex={splitScroll ? 0 : -1}
                >
                  <h4>{t.basicInfo}</h4>
                  <dl>
                    <div>
                      <dt>{t.status}</dt>
                      <dd>{t[nativeState]}</dd>
                    </div>
                  </dl>
                </aside>
              )}
              {previewSelection && (
                <aside
                  ref={detailPropertiesRef}
                  className="memory-detail-properties memory-detail-scroll-region"
                  tabIndex={splitScroll ? 0 : -1}
                >
                  <h4>{t.basicInfo}</h4>
                  <dl>
                    <div>
                      <dt>{t.status}</dt>
                      <dd>
                        {previewSelection.state === "active"
                          ? t.active
                          : t.stopped}
                      </dd>
                    </div>
                    <div>
                      <dt>{t.source}</dt>
                      <dd>
                        {previewSelection.source === "automatic"
                          ? t.automatic
                          : t.manual}
                      </dd>
                    </div>
                    <div>
                      <dt>{t.createdAt}</dt>
                      <dd>
                        {formatDate(previewSelection.createdAt, language)}
                      </dd>
                    </div>
                    <div>
                      <dt>{t.lastUsed}</dt>
                      <dd>
                        {formatDate(previewSelection.lastUsedAt, language)}
                      </dd>
                    </div>
                    <div>
                      <dt>{t.recalls}</dt>
                      <dd>{previewSelection.recalls}</dd>
                    </div>
                  </dl>
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => toggleState(previewSelection)}
                  >
                    {previewSelection.state === "active" ? t.stop : t.restore}
                  </Button>
                </aside>
              )}
            </div>
          </aside>
        )}
      </div>

      {stateNotification && (
        <ActionNotification
          icon={<CircleCheck />}
          title={
            stateNotification === "stopped"
              ? t.stoppedSuccessTitle
              : t.restoredSuccessTitle
          }
          closeLabel={t.closeNotification}
          onClose={() => setStateNotification(null)}
          tone="success"
        />
      )}
      {savedCount !== null && (
        <ActionNotification
          icon={savedCount > 0 ? <CircleCheck /> : <Info />}
          title={savedCount > 0 ? t.saved(savedCount) : t.noNewRecords}
          closeLabel={t.closeNotification}
          onClose={() => setSavedCount(null)}
          tone={savedCount > 0 ? "success" : "default"}
        />
      )}
      {memoryNotice && (
        <ActionNotification
          icon={memoryNotice.tone === "success" ? <CircleCheck /> : <Info />}
          title={memoryNotice.title}
          closeLabel={t.closeNotification}
          onClose={() => setMemoryNotice(null)}
          tone={memoryNotice.tone}
        />
      )}

      {adding && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) void requestCloseEntry();
          }}
        >
          <DialogContent>
            <form
              className="memory-entry-form contents"
              onSubmit={(event) => {
                event.preventDefault();
                void addMemory();
              }}
            >
              <DialogHeader>
                <DialogTitle>{t.newTitle}</DialogTitle>
                {!saving && <DialogCloseButton label={t.closeEntry} />}
              </DialogHeader>
              <DialogBody>
                {retryBlocked && (
                  <PageFeedback compact kind="warning" title={t.saveUnknown} />
                )}
                {saveError != null && (
                  <ErrorFeedback error={saveError} language={language} />
                )}
                <dl className="memory-entry-context">
                  <div>
                    <dt>{t.serviceName}</dt>
                    <dd>{serviceName}</dd>
                  </div>
                  <div>
                    <dt>{t.serviceEndpoint}</dt>
                    <dd title={serviceEndpoint}>{serviceEndpoint}</dd>
                  </div>
                  <div>
                    <dt>{t.currentSpace}</dt>
                    <dd>
                      {scopeTitle}
                      {native && (
                        <small className="block whitespace-normal break-all">
                          {scopeId}
                        </small>
                      )}
                    </dd>
                  </div>
                </dl>
                <Field>
                  <FieldLabel htmlFor="memory-content">{t.content}</FieldLabel>
                  <Textarea
                    id="memory-content"
                    autoFocus
                    readOnly={saving}
                    aria-invalid={addSubmitted && !draft.trim()}
                    aria-describedby={
                      addSubmitted && !draft.trim()
                        ? "memory-content-error"
                        : undefined
                    }
                    rows={5}
                    value={draft}
                    onChange={(event) => setDraft(event.target.value)}
                  />
                  {addSubmitted && !draft.trim() && (
                    <FieldError asChild>
                      <span id="memory-content-error">{t.contentRequired}</span>
                    </FieldError>
                  )}
                </Field>
              </DialogBody>
              <DialogFooter>
                <Button
                  variant="outline"
                  type="button"
                  disabled={saving}
                  onClick={() => void requestCloseEntry()}
                >
                  {t.cancel}
                </Button>
                <Button
                  type="submit"
                  disabled={!canSave || saving || writePending || retryBlocked}
                >
                  {saving ? t.saving : t.save}
                </Button>
              </DialogFooter>
            </form>
          </DialogContent>
        </Dialog>
      )}

      {editing && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) void requestCloseEdit();
          }}
        >
          <DialogContent>
            <form
              className="memory-entry-form contents"
              onSubmit={(event) => {
                event.preventDefault();
                void saveEdit();
              }}
            >
              <DialogHeader>
                <DialogTitle>{t.editTitle}</DialogTitle>
                {!editSaving && !reloadingLatest && (
                  <DialogCloseButton label={t.closeEdit} />
                )}
              </DialogHeader>
              <DialogBody>
                {(editUnknownOutcome || editRetryBlocked) && (
                  <PageFeedback
                    compact
                    kind="warning"
                    title={t.editUnknown}
                    action={editReloadAction}
                  />
                )}
                {editError != null &&
                  (connectionErrorCode(editError) === "conflict" &&
                  editing.kind === "native" ? (
                    <ErrorFeedback
                      error={editError}
                      language={language}
                      title={t.conflictTitle}
                      action={editReloadAction}
                    >
                      <p>{t.conflictEditDetail}</p>
                    </ErrorFeedback>
                  ) : (
                    <ErrorFeedback error={editError} language={language} />
                  ))}
                <dl className="memory-entry-context">
                  <div>
                    <dt>{t.serviceName}</dt>
                    <dd>{serviceName}</dd>
                  </div>
                  <div>
                    <dt>{t.serviceEndpoint}</dt>
                    <dd title={serviceEndpoint}>{serviceEndpoint}</dd>
                  </div>
                  <div>
                    <dt>{t.currentSpace}</dt>
                    <dd>
                      {scopeTitle}
                      {native && (
                        <small className="block whitespace-normal break-all">
                          {scopeId}
                        </small>
                      )}
                    </dd>
                  </div>
                  {editing.kind === "native" && (
                    <div>
                      <dt>{t.currentRevision}</dt>
                      <dd>{editing.entry.artifact.revision}</dd>
                    </div>
                  )}
                </dl>
                <Field>
                  <FieldLabel htmlFor="memory-edit-content">
                    {t.content}
                  </FieldLabel>
                  <Textarea
                    id="memory-edit-content"
                    autoFocus
                    readOnly={editSaving || reloadingLatest}
                    aria-invalid={editFieldMissing}
                    aria-describedby={editFieldDescribedBy}
                    rows={5}
                    value={editDraft}
                    onChange={(event) => {
                      setEditDraft(event.target.value);
                      setEditUnknownOutcome(false);
                    }}
                  />
                  {editFieldMissing && (
                    <FieldError asChild>
                      <span id="memory-edit-content-error">
                        {t.contentRequired}
                      </span>
                    </FieldError>
                  )}
                  {!editFieldMissing && editUnchanged && (
                    <span
                      id="memory-edit-unchanged-hint"
                      className="text-muted-foreground text-xs"
                    >
                      {t.noChangesHint}
                    </span>
                  )}
                </Field>
                {editing.kind === "native" && editing.entry.description && (
                  <Field>
                    <FieldLabel className="flex items-center gap-2">
                      <Checkbox
                        checked={editing.keepSummary}
                        disabled={editSaving || reloadingLatest}
                        aria-describedby="memory-summary-hint"
                        onCheckedChange={(checked) =>
                          setEditing({
                            ...editing,
                            keepSummary: checked === true,
                          })
                        }
                      />
                      {t.keepSummary}
                    </FieldLabel>
                    <FieldDescription
                      id="memory-summary-hint"
                      className="break-all"
                    >
                      {editing.entry.description}
                      <br />
                      {t.summaryHint}
                    </FieldDescription>
                  </Field>
                )}
              </DialogBody>
              <DialogFooter>
                <Button
                  variant="outline"
                  type="button"
                  disabled={editSaving || reloadingLatest}
                  onClick={() => void requestCloseEdit()}
                >
                  {t.cancel}
                </Button>
                <Button
                  type="submit"
                  disabled={
                    (editing.kind === "native" &&
                      (!canEdit || !!writePending || editRetryBlocked)) ||
                    editSaving ||
                    reloadingLatest ||
                    editDraft === editing.originalText
                  }
                >
                  {editSaving ? t.saving : t.saveEdit}
                </Button>
              </DialogFooter>
            </form>
          </DialogContent>
        </Dialog>
      )}

      {confirmation}

      {showBackToTop && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              variant="floating"
              size="icon"
              type="button"
              className="memory-back-to-top"
              aria-label={t.backToTop}
              onClick={scrollToTop}
            >
              <ArrowUp aria-hidden="true" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="left">{t.backToTop}</TooltipContent>
        </Tooltip>
      )}
    </div>
  );
}
