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

import { useEffect, useId, useRef, useState } from "react";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Check, ChevronsUpDown, Pencil, Plus } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type {
  DesktopState,
  ScopeDescriptor,
  ScopePage,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { connectionError, connectionErrorCode } from "./connection-messages";
import {
  activeCheckReport,
  connectionCheckReport,
  connectionVerified,
  canAttemptOperation,
  refreshConnectionState,
} from "./context";
import { messages, type Language } from "./messages";
import { previewScopes } from "./preview-data";

type Props = {
  state: DesktopState | null;
  language: Language;
  loading?: boolean;
  contextPending?: boolean;
  preview?: boolean;
  onManageConnections: (profileId?: string) => void;
  onState?: (state: DesktopState) => void;
  onSelectConnection?: (profileId: string) => void;
  onSelectScope?: (generation: number, scopeId: string) => Promise<void>;
  onScopeError?: (error: unknown) => void;
  fallbackFocus?: () => HTMLElement | null;
  onCreateScope?: (trigger: HTMLElement) => void;
  onRenameScope?: (scope: ScopeDescriptor, trigger: HTMLElement) => void;
  onOpenScopes?: (trigger: HTMLElement) => void;
  /** Kept optional for callers while the disconnect action is retired. */
  onDisconnect?: () => void;
  hideContent?: boolean;
};

export function TopBar({
  state,
  language,
  loading = false,
  contextPending = false,
  preview = false,
  onManageConnections,
  onState,
  onSelectConnection,
  onSelectScope,
  onScopeError,
  fallbackFocus,
  onCreateScope,
  onRenameScope,
  hideContent = false,
}: Props) {
  const t = messages[language];
  const [open, setOpen] = useState<"connection" | "scope" | null>(null);
  const [exactScopeGeneration, setExactScopeGeneration] = useState<
    number | null
  >(null);
  const wrap = useRef<HTMLDivElement>(null);
  const scopeTrigger = useRef<HTMLButtonElement>(null);
  const openingScopeDialog = useRef(false);
  const active = state?.active;
  const activeProfile = state?.profiles.find(
    (profile) => profile.id === active?.connectionId,
  );
  const hasService = !!activeProfile;
  const canListSpaces = canAttemptOperation(active?.report, "list_scopes");
  const canCreateSpace =
    preview || canAttemptOperation(active?.report, "create_scope");
  const canUpdateSpace =
    preview || canAttemptOperation(active?.report, "update_scope");
  const canSelectById =
    !preview &&
    !!onSelectScope &&
    canAttemptOperation(active?.report, "get_scope");
  const hasScopeMenu =
    hasService &&
    (!!active?.scope ||
      canSelectById ||
      canCreateSpace ||
      (preview && canListSpaces));
  const scopeTitle =
    active?.scope?.title ??
    (language === "zh" ? "选择记忆空间" : "Select a memory space");
  const activeReport = activeCheckReport(state);
  const serviceUnavailable =
    !!activeReport &&
    !!(
      activeReport.liveness.error ||
      activeReport.readiness.error ||
      (activeReport.readiness.value &&
        activeReport.readiness.value.status !== "ready")
    );
  const serviceStatus = loading
    ? "checking"
    : serviceUnavailable
      ? "unavailable"
      : connectionVerified(activeReport)
        ? "ready"
        : "unknown";
  const serviceStatusLabel =
    language === "zh"
      ? {
          checking: "正在检查",
          ready: "连接可用",
          unavailable: "服务异常",
          unknown: "状态未知",
        }[serviceStatus]
      : {
          checking: "Checking",
          ready: "Connection available",
          unavailable: "Service unavailable",
          unknown: "Status unknown",
        }[serviceStatus];

  useEffect(() => {
    if (hideContent || !hasService) setOpen(null);
  }, [hasService, hideContent]);

  useEffect(() => {
    const element = wrap.current;
    if (!element) return;
    const update = () =>
      document.documentElement.style.setProperty(
        "--topbar-height",
        `${element.getBoundingClientRect().height}px`,
      );
    update();
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    observer?.observe(element);
    return () => {
      observer?.disconnect();
      document.documentElement.style.removeProperty("--topbar-height");
    };
  }, []);

  return (
    <div className="topbar" ref={wrap}>
      {hasService && !hideContent && (
        <div className="context-switchers" aria-label={t.globalContext}>
          <DropdownMenu
            open={open === "connection"}
            onOpenChange={(nextOpen) => setOpen(nextOpen ? "connection" : null)}
          >
            <DropdownMenuTrigger asChild>
              <Button
                variant="context"
                size="sm"
                className="context-switcher service-switcher"
                disabled={contextPending}
                aria-label={`${language === "zh" ? "当前服务" : "Current service"}: ${activeProfile.name}, ${serviceStatusLabel}`}
              >
                <span className="context-switcher-label">
                  {activeProfile.name}
                </span>
                <span
                  className={`service-status-dot${serviceStatus === "ready" ? " service-status-dot-success" : serviceStatus === "unavailable" ? " service-status-dot-danger" : ""}`}
                  aria-hidden="true"
                />
                <ChevronsUpDown
                  className="context-swap-icon"
                  aria-hidden="true"
                />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="start"
              aria-label={t.manageConnections}
              className="context-menu min-w-[260px] max-w-[360px]"
            >
              <ConnectionMenu
                state={state}
                activeId={active?.connectionId}
                label={t.manageConnections}
                activeLabel={language === "zh" ? "当前" : "Active"}
                language={language}
                onSelectConnection={(profileId) => {
                  if (onSelectConnection) onSelectConnection(profileId);
                  else onManageConnections(profileId);
                }}
                onManageConnections={onManageConnections}
              />
            </DropdownMenuContent>
          </DropdownMenu>
          {hasScopeMenu && active && (
            <>
              <span className="context-separator" aria-hidden="true">
                /
              </span>
              <DropdownMenu
                open={open === "scope"}
                onOpenChange={(nextOpen) => setOpen(nextOpen ? "scope" : null)}
              >
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="context"
                    size="sm"
                    ref={scopeTrigger}
                    className="context-switcher scope-switcher"
                    disabled={contextPending}
                    aria-label={
                      active.scope
                        ? `${language === "zh" ? "当前记忆空间" : "Current memory space"}: ${scopeTitle}`
                        : scopeTitle
                    }
                  >
                    <span className="context-switcher-label">{scopeTitle}</span>
                    <ChevronsUpDown
                      className="context-swap-icon"
                      aria-hidden="true"
                    />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="start"
                  className="context-menu min-w-[260px] max-w-[360px] scroll-pt-[calc(var(--pc-controls-height-field)+0.5rem)]"
                  onEscapeKeyDown={(event) => {
                    // 输入法取消候选词时保留菜单，普通 Escape 仍由 Radix 关闭。
                    if (event.isComposing || event.keyCode === 229)
                      event.preventDefault();
                  }}
                  onKeyDownCapture={(event) => {
                    if (
                      event.key !== "ArrowUp" ||
                      event.keyCode === 229 ||
                      event.nativeEvent.isComposing
                    )
                      return;
                    const menu = event.currentTarget;
                    const field = menu.querySelector<HTMLInputElement>(
                      'input[type="search"]',
                    );
                    if (
                      field &&
                      menu.querySelector(scopeMenuItems) === event.target
                    ) {
                      event.preventDefault();
                      event.stopPropagation();
                      field.focus();
                    }
                  }}
                  onCloseAutoFocus={(event) => {
                    if (openingScopeDialog.current) {
                      event.preventDefault();
                      openingScopeDialog.current = false;
                    }
                  }}
                >
                  <ScopeMenu
                    key={JSON.stringify([
                      active.connectionId,
                      active.generation,
                      canListSpaces,
                    ])}
                    active={active.scope}
                    generation={active.generation}
                    list={canListSpaces && open === "scope"}
                    canCreate={canCreateSpace && !!onCreateScope}
                    canRename={canUpdateSpace && !!onRenameScope}
                    preview={preview}
                    language={language}
                    onState={onState}
                    onSelect={(scopeId) => {
                      if (scopeId === active.scope?.scope_id) return;
                      void onSelectScope?.(active.generation, scopeId).catch(
                        (error) => onScopeError?.(error),
                      );
                    }}
                    onSelectById={
                      canSelectById
                        ? () => {
                            openingScopeDialog.current = true;
                            setExactScopeGeneration(active.generation);
                          }
                        : undefined
                    }
                    onCreate={() => {
                      const trigger = scopeTrigger.current;
                      if (trigger && onCreateScope) {
                        openingScopeDialog.current = true;
                        onCreateScope(trigger);
                      }
                    }}
                    onRename={(scope) => {
                      const trigger = scopeTrigger.current;
                      if (trigger && onRenameScope) {
                        openingScopeDialog.current = true;
                        onRenameScope(scope, trigger);
                      }
                    }}
                  />
                </DropdownMenuContent>
              </DropdownMenu>
            </>
          )}
        </div>
      )}
      {exactScopeGeneration !== null && onSelectScope && (
        <ExactScopeDialog
          language={language}
          current={
            !hideContent &&
            canSelectById &&
            active?.generation === exactScopeGeneration
          }
          pending={contextPending}
          onSelect={(id) => onSelectScope(exactScopeGeneration, id)}
          onDismiss={() => setExactScopeGeneration(null)}
          returnFocus={() =>
            scopeTrigger.current && !scopeTrigger.current.disabled
              ? scopeTrigger.current
              : (fallbackFocus?.() ?? null)
          }
        />
      )}
      <span
        className="topbar-spacer"
        data-tauri-drag-region
        aria-hidden="true"
      />
    </div>
  );
}

function ConnectionMenu({
  state,
  activeId,
  label,
  activeLabel,
  language,
  onSelectConnection,
  onManageConnections,
}: {
  state: DesktopState | null;
  activeId?: string;
  label: string;
  activeLabel: string;
  language: Language;
  onSelectConnection: (profileId: string) => void;
  onManageConnections: (profileId?: string) => void;
}) {
  return (
    <>
      {state?.profiles.map((profile) => {
        const report = connectionCheckReport(state, profile.id);
        const unavailable = !!(
          report?.liveness.error ||
          report?.readiness.error ||
          (report?.readiness.value && report.readiness.value.status !== "ready")
        );
        const status = unavailable
          ? "unavailable"
          : connectionVerified(report)
            ? "ready"
            : "unknown";
        const statusLabel =
          language === "zh"
            ? {
                ready: "服务正常",
                unavailable: "服务异常",
                unknown: "状态未知",
              }[status]
            : {
                ready: "Service ready",
                unavailable: "Service unavailable",
                unknown: "Status unknown",
              }[status];
        return (
          <DropdownMenuItem
            key={profile.id}
            className="menu-item"
            onSelect={() => onSelectConnection(profile.id)}
          >
            <span className="context-menu-option">
              <span className="context-menu-option-title">
                <span>{profile.name}</span>
                <span
                  className={`service-status-dot${status === "ready" ? " service-status-dot-success" : status === "unavailable" ? " service-status-dot-danger" : ""}`}
                  role="img"
                  aria-label={statusLabel}
                />
              </span>
              {profile.id === activeId && <Check aria-label={activeLabel} />}
            </span>
            <span className="meta">{profile.endpoint}</span>
          </DropdownMenuItem>
        );
      })}
      <DropdownMenuSeparator className="menu-separator" />
      <DropdownMenuItem
        className="menu-item"
        onSelect={() => onManageConnections()}
      >
        {label}
      </DropdownMenuItem>
    </>
  );
}

function appendScopes(
  previous: ScopeDescriptor[],
  next: ScopeDescriptor[],
): ScopeDescriptor[] {
  const seen = new Set(previous.map((scope) => scope.scope_id));
  const items = [...previous];
  for (const scope of next) {
    if (seen.has(scope.scope_id)) continue;
    seen.add(scope.scope_id);
    items.push(scope);
  }
  return items;
}

const scopeMenuItems =
  '[role="menuitemradio"], [role="menuitem"]:not([data-disabled]):not(:disabled)';

function useScopeSearch({
  generation,
  enabled,
  onState,
}: {
  generation: number;
  enabled: boolean;
  onState?: (state: DesktopState) => void;
}) {
  const [composing, setComposing] = useState(false);
  const [query, setQuery] = useState("");
  const [request, setRequest] = useState<{ cursor: string | null }>();
  const [paginationPending, setPaginationPending] = useState(false);
  const [page, setPage] = useState<ScopePage>();
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    if (!enabled || composing) return;
    let current = true;
    const cursor = request?.cursor ?? null;
    async function readPage() {
      setError(null);
      try {
        const next = await desktopApi.scopes(generation, query, cursor);
        if (!current) return;
        setPage((previous) => ({
          ...next,
          items: appendScopes(
            cursor && previous ? previous.items : [],
            next.items,
          ),
        }));
      } catch (reason) {
        if (!current) return;
        setError(reason);
        if (connectionErrorCode(reason) === "forbidden") setPage(undefined);
        if (onState)
          void refreshConnectionState((state) => {
            if (current) onState(state);
          });
      } finally {
        if (current) setPaginationPending(false);
      }
    }
    // 只对新输入延迟发起读取, 重试和翻页直接使用当前查询。
    const timer = query && !request ? setTimeout(readPage, 180) : undefined;
    if (!timer) void readPage();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [query, request, generation, enabled, onState, composing]);

  const denied = connectionErrorCode(error) === "forbidden";
  const nextCursor = page?.next_cursor;
  // Keep page-one recovery available if the restart itself also fails.
  const restart =
    connectionErrorCode(error) === "cursor_expired" ||
    (request?.cursor === null && (paginationPending || error != null));

  function edit(value: string) {
    if (value === query) return;
    setQuery(value);
    setPage(undefined);
    setRequest(undefined);
    setError(null);
    setPaginationPending(false);
  }

  function loadMore() {
    if (paginationPending) return;
    setPaginationPending(true);
    setRequest({ cursor: restart ? null : (nextCursor ?? null) });
  }

  return {
    query,
    edit,
    setComposing,
    page,
    error,
    denied,
    restart,
    nextCursor,
    paginationPending,
    loadMore,
  };
}

function ScopeMenu({
  active,
  generation,
  list,
  canCreate,
  canRename,
  preview,
  language,
  onState,
  onSelect,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  list: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
  onSelect: (scopeId: string) => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const search = useRef<HTMLInputElement>(null);
  const {
    query,
    edit,
    setComposing,
    page,
    error,
    denied,
    restart,
    nextCursor,
    paginationPending,
    loadMore,
  } = useScopeSearch({ generation, enabled: list && !preview, onState });

  useEffect(() => {
    if (list && !preview) search.current?.focus();
  }, [list, preview]);

  const scopes = preview ? previewScopes(language) : (page?.items ?? []);
  let choices = scopes;
  if (active && !query) {
    choices = scopes.some((scope) => scope.scope_id === active.scope_id)
      ? scopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : [active, ...scopes];
  }
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  return (
    <>
      {list && !preview && (
        <div className="sticky top-0 z-10 bg-popover p-1">
          <Input
            ref={search}
            type="search"
            readOnly={denied}
            aria-label={t.searchSpaceTitle}
            placeholder={t.searchSpaceTitle}
            value={query}
            onCompositionStart={() => setComposing(true)}
            onCompositionEnd={() => setComposing(false)}
            onChange={(event) => {
              const value = Array.from(event.target.value)
                .slice(0, 256)
                .join("");
              edit(value);
            }}
            onKeyDown={(event) => {
              // 输入框处理文字和输入法, 列表中的移动与选择仍由 Radix 负责。
              if (event.key === "Escape" || event.key === "Tab") return;
              event.stopPropagation();
              // Safari 确认候选词时，isComposing 可能已变为 false。
              if (event.nativeEvent.isComposing || event.keyCode === 229)
                return;
              const menu = event.currentTarget.closest('[role="menu"]');
              if (event.key === "Enter") {
                event.preventDefault();
                menu
                  ?.querySelector<HTMLElement>('[role="menuitemradio"]')
                  ?.click();
              }
              if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                event.preventDefault();
                if (query && !page && !error) return;
                const items =
                  menu?.querySelectorAll<HTMLElement>(scopeMenuItems);
                items?.[
                  event.key === "ArrowDown" ? 0 : items.length - 1
                ]?.focus();
              }
            }}
          />
        </div>
      )}
      {!preview && !list && (
        <DropdownMenuItem disabled>{t.spaceListUnavailable}</DropdownMenuItem>
      )}
      {query && page && !page.items.length && !error && (
        <DropdownMenuItem disabled>{t.noSpaceMatches}</DropdownMenuItem>
      )}
      <DropdownMenuRadioGroup
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
      >
        {choices.map((scope) => (
          <DropdownMenuRadioItem
            key={scope.scope_id}
            value={scope.scope_id}
            className="menu-item"
          >
            <span className="min-w-0">
              <span className="block wrap-anywhere">{scope.title}</span>
              {!preview && (
                <small className="block break-all">{scope.scope_id}</small>
              )}
            </span>
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
      {error != null && (
        <DropdownMenuItem disabled>
          {connectionError(error, language)}
        </DropdownMenuItem>
      )}
      {!preview && list && !page && error == null && (
        <DropdownMenuItem disabled>
          {messages[language].loadingScopes}
        </DropdownMenuItem>
      )}
      {onSelectById && (
        <>
          {(choices.length > 0 || list) && (
            <DropdownMenuSeparator className="menu-separator" />
          )}
          <DropdownMenuItem className="menu-item" onSelect={onSelectById}>
            {messages[language].selectScopeById}
          </DropdownMenuItem>
        </>
      )}
      {!denied && (restart || nextCursor || error != null) && (
        <DropdownMenuItem
          disabled={paginationPending}
          aria-busy={paginationPending}
          onSelect={(event) => {
            event.preventDefault();
            loadMore();
          }}
        >
          {restart
            ? t.restartScopeSearch
            : !nextCursor
              ? t.retryRead
              : language === "zh"
                ? "加载更多空间"
                : "Load more spaces"}
        </DropdownMenuItem>
      )}
      {showActions && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          {showRename && active && (
            <DropdownMenuItem
              className="menu-item context-menu-action"
              onSelect={() => onRename(active)}
            >
              <Pencil aria-hidden="true" />
              {language === "zh" ? "重命名当前空间" : "Rename current space"}
            </DropdownMenuItem>
          )}
          {canCreate && (
            <DropdownMenuItem
              className="menu-item context-menu-action"
              onSelect={onCreate}
            >
              <Plus aria-hidden="true" />
              {language === "zh" ? "创建记忆空间" : "Create memory space"}
            </DropdownMenuItem>
          )}
        </>
      )}
    </>
  );
}

function ExactScopeDialog({
  language,
  current,
  pending,
  onSelect,
  onDismiss,
  returnFocus,
}: {
  language: Language;
  current: boolean;
  pending: boolean;
  onSelect: (id: string) => Promise<void>;
  onDismiss: () => void;
  returnFocus: () => HTMLElement | null;
}) {
  const t = messages[language];
  const inputId = useId();
  const input = useRef<HTMLInputElement>(null);
  const [scopeId, setScopeId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const selectionPending = useRef(false);
  const feedback = error ?? (current ? null : { code: "stale_context" });
  const canSubmit =
    current && !pending && !busy && /\P{White_Space}/u.test(scopeId);

  function close() {
    // A submitted native selection can still switch the active space.
    if (!selectionPending.current) onDismiss();
  }

  async function select() {
    if (!canSubmit || selectionPending.current) return;
    selectionPending.current = true;
    setBusy(true);
    setError(null);
    try {
      // A Scope ID is an exact identifier. Preserve the text as entered.
      await onSelect(scopeId);
    } catch (cause) {
      setError(cause);
      return;
    } finally {
      selectionPending.current = false;
      setBusy(false);
    }
    onDismiss();
  }

  return (
    <Dialog open onOpenChange={(open) => !open && close()}>
      <DialogContent
        returnFocus={returnFocus}
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          input.current?.focus();
        }}
      >
        <form
          className="contents"
          onSubmit={(event) => {
            event.preventDefault();
            void select();
          }}
        >
          <DialogHeader>
            <DialogTitle>{t.selectScopeById}</DialogTitle>
            <DialogCloseButton label={t.closeDialog} disabled={busy} />
          </DialogHeader>
          <DialogBody>
            <DialogDescription>{t.scopeIdHelp}</DialogDescription>
            <Field>
              <FieldLabel htmlFor={inputId}>{t.scopeIdLabel}</FieldLabel>
              <Input
                id={inputId}
                ref={input}
                value={scopeId}
                readOnly={busy || !current}
                autoComplete="off"
                spellCheck={false}
                aria-invalid={(current && error != null) || undefined}
                aria-describedby={
                  feedback != null ? `${inputId}-error` : undefined
                }
                onChange={(event) => {
                  setScopeId(event.target.value);
                  setError(null);
                }}
              />
              {feedback != null && (
                <FieldError id={`${inputId}-error`} role="alert">
                  {connectionError(feedback, language)}
                </FieldError>
              )}
            </Field>
          </DialogBody>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={close}
            >
              {t.cancelAction}
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {busy ? t.checkingScope : t.selectScopeAction}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
