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

import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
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
import { Check, ChevronsUpDown, Pencil, Plus, Search, X } from "lucide-react";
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
                  className="context-menu min-w-[260px] max-w-[360px]"
                  onCloseAutoFocus={(event) => {
                    if (openingScopeDialog.current) {
                      event.preventDefault();
                      openingScopeDialog.current = false;
                    }
                  }}
                >
                  <ScopeMenu
                    key={active.generation}
                    active={active.scope}
                    generation={active.generation}
                    list={canListSpaces && open === "scope"}
                    canCreate={canCreateSpace && !!onCreateScope}
                    canRename={canUpdateSpace && !!onRenameScope}
                    preview={preview}
                    language={language}
                    onState={onState}
                    onSelect={(scopeId) => {
                      // Enter in the search input bypasses Radix's item selection.
                      setOpen(null);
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

function scopeListAccessDenied(error: unknown): boolean {
  const code = connectionErrorCode(error);
  return code === "unauthorized" || code === "forbidden";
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
  const [searchQuery, setSearchQuery] = useState("");
  const [request, setRequest] = useState<{
    query: string;
    cursor: string | null;
    attempt: number;
    isRestartAttempt: boolean;
  }>({ query: "", cursor: null, attempt: 0, isRestartAttempt: false });
  const [loading, setLoading] = useState(false);
  const [paginationPending, setPaginationPending] = useState(false);
  const [page, setPage] = useState<ScopePage>();
  const [error, setError] = useState<unknown>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const menuContainerRef = useRef<HTMLDivElement>(null);
  const paginationRef = useRef<HTMLDivElement>(null);
  const focusScopeId = useRef<string | null>(null);
  const pointer = useRef<{ x: number; y: number } | null>(null);
  const keyboardNavigation = useRef(false);

  function trackPointer(event: ReactPointerEvent<HTMLDivElement>) {
    if (event.pointerType !== "mouse") return;
    const { clientX: x, clientY: y } = event;
    if (
      event.type !== "pointerdown" &&
      keyboardNavigation.current &&
      pointer.current?.x === x &&
      pointer.current.y === y
    ) {
      // WebKit can move the menu under a stationary pointer during keyboard scrolling.
      event.preventDefault();
      return;
    }
    pointer.current = { x, y };
    keyboardNavigation.current = false;
  }

  const requestIdRef = useRef(0);
  const showSearch = !preview && list;
  const trimmedQuery = searchQuery.trim();
  const isSearching = showSearch && trimmedQuery.length > 0;

  useEffect(() => {
    if (!showSearch) return;
    searchInputRef.current?.focus();
  }, [showSearch]);

  useLayoutEffect(() => {
    const id = focusScopeId.current;
    if (!id) return;
    focusScopeId.current = null;
    const option = focusableMenuItems().find(
      (item) => item.dataset.scopeId === id,
    );
    (option ?? searchInputRef.current)?.focus();
  }, [page]);

  useEffect(() => {
    if (!list || preview) return;
    const reqId = ++requestIdRef.current;
    let current = true;
    setError(null);
    if (request.cursor === null) setLoading(true);
    void desktopApi.scopes(generation, request.query, request.cursor).then(
      (next) => {
        if (!current || reqId !== requestIdRef.current) return;
        // The last page removes the focused pager. Do not steal focus if the
        // user moved away while the request was pending.
        if (paginationRef.current === document.activeElement) {
          const listed = new Set(
            focusableMenuItems().map((item) => item.dataset.scopeId),
          );
          const first = next.items.find(
            (item) => !request.cursor || !listed.has(item.scope_id),
          );
          if (first) focusScopeId.current = first.scope_id;
          else searchInputRef.current?.focus();
        }
        setPage((previous) =>
          request.cursor && previous
            ? { ...next, items: appendScopes(previous.items, next.items) }
            : next,
        );
        setLoading(false);
        setPaginationPending(false);
      },
      (reason: unknown) => {
        if (!current || reqId !== requestIdRef.current) return;
        if (scopeListAccessDenied(reason)) {
          setPage(undefined);
          if (paginationRef.current === document.activeElement)
            searchInputRef.current?.focus();
        }
        setError(reason);
        setLoading(false);
        setPaginationPending(false);
        if (onState) void refreshConnectionState(onState);
      },
    );
    return () => {
      current = false;
    };
  }, [request, generation, list, onState, preview]);

  function handleQueryChange(nextValue: string) {
    setSearchQuery(nextValue);
    const nextQuery = nextValue.trim();
    if (nextQuery === request.query) return;
    // Invalidate any in-flight response and reset cursor/results for the new query.
    requestIdRef.current += 1;
    setPage(undefined);
    setError(null);
    setPaginationPending(false);
    setLoading(true);
    setRequest((previous) => ({
      query: nextQuery,
      cursor: null,
      attempt: previous.attempt + 1,
      isRestartAttempt: false,
    }));
  }

  function focusableMenuItems(): HTMLElement[] {
    const menu = menuContainerRef.current?.closest('[role="menu"]');
    if (!menu) return [];
    return Array.from(
      menu.querySelectorAll<HTMLElement>(
        '[role="menuitemradio"]:not([aria-disabled="true"]):not([data-disabled]), [role="menuitem"]:not([aria-disabled="true"]):not([data-disabled])',
      ),
    );
  }

  function focusFirstEnabledItem() {
    focusableMenuItems()[0]?.focus();
  }

  function handleSearchKeyDown(event: ReactKeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape") return;
    // WebKit may emit Enter immediately after compositionend with keyCode 229
    // while isComposing is already false. Keep the menu open for that event.
    if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) {
      event.stopPropagation();
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      focusFirstEnabledItem();
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      if (resultsComplete && matchItems.length === 1) {
        onSelect(matchItems[0].scope_id);
        return;
      }
      focusFirstEnabledItem();
      return;
    }
    event.stopPropagation();
  }

  function handleContainerKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    const target = event.target as HTMLElement | null;
    if (target === searchInputRef.current) return;
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const items = focusableMenuItems();
    const index = items.indexOf(target as HTMLElement);
    if (index === -1) return;
    if (showSearch && index === 0 && event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      searchInputRef.current?.focus();
      return;
    }
    const targetIndex =
      event.key === "ArrowDown"
        ? Math.min(items.length - 1, index + 1)
        : Math.max(0, index - 1);
    if (items[targetIndex]) {
      event.preventDefault();
      event.stopPropagation();
      items[targetIndex].focus();
    }
  }

  const nextCursor = page?.next_cursor;
  // Keep page-one recovery available if the restart itself also fails.
  const denied = scopeListAccessDenied(error);
  const restart =
    !denied &&
    (connectionErrorCode(error) === "cursor_expired" ||
      (request.isRestartAttempt && (paginationPending || error != null)));
  const scopes = preview ? previewScopes(language) : (page?.items ?? []);
  const activeInResults =
    !!active && scopes.some((scope) => scope.scope_id === active.scope_id);
  const matchItems = scopes.map((scope) =>
    active && scope.scope_id === active.scope_id ? active : scope,
  );
  // A matching current space may still be on a later page.
  const resultsComplete = !!page && !nextCursor && !loading && error == null;
  const showSeparateActive = isSearching && !!active && !activeInResults;
  const choices = isSearching
    ? matchItems
    : active
      ? activeInResults
        ? matchItems
        : [active, ...matchItems]
      : matchItems;
  const showRetry =
    !preview &&
    list &&
    error != null &&
    connectionErrorCode(error) !== "cursor_expired" &&
    !denied &&
    request.cursor === null;
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;
  const isZh = language === "zh";

  return (
    <div
      ref={menuContainerRef}
      onKeyDown={handleContainerKeyDown}
      onKeyDownCapture={() => {
        keyboardNavigation.current = true;
      }}
      onPointerMoveCapture={trackPointer}
      onPointerDownCapture={trackPointer}
      onPointerOutCapture={trackPointer}
    >
      {showSearch && (
        <div
          role="presentation"
          className="relative px-2 pt-2 pb-1.5"
          onKeyDown={(event) => {
            if (event.key !== "Escape") event.stopPropagation();
          }}
        >
          <Search
            aria-hidden="true"
            className="pointer-events-none absolute left-4 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground"
          />
          <Input
            ref={searchInputRef}
            type="search"
            value={searchQuery}
            maxLength={256}
            autoComplete="off"
            spellCheck={false}
            placeholder={
              isZh ? "按名称搜索记忆空间" : "Search memory spaces by name"
            }
            aria-label={
              isZh ? "按名称搜索记忆空间" : "Search memory spaces by name"
            }
            className="h-8 pl-8 pr-8 text-[length:var(--pc-text-dropdown)]"
            onChange={(event) => handleQueryChange(event.target.value)}
            onKeyDown={handleSearchKeyDown}
          />
          {searchQuery.length > 0 && (
            <button
              type="button"
              aria-label={isZh ? "清除搜索" : "Clear search"}
              className="absolute right-3.5 top-1/2 grid size-5 -translate-y-1/2 place-items-center rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              onClick={() => {
                handleQueryChange("");
                searchInputRef.current?.focus();
              }}
            >
              <X aria-hidden="true" className="size-3.5" />
            </button>
          )}
        </div>
      )}
      {showSeparateActive && active && (
        <>
          <div
            role="presentation"
            className="px-3 pt-1 pb-0.5 text-[11px] text-muted-foreground"
          >
            {resultsComplete
              ? isZh
                ? "当前空间（不匹配搜索）"
                : "Current space (not a match)"
              : isZh
                ? "当前空间"
                : "Current space"}
          </div>
          <DropdownMenuRadioGroup
            value={active.scope_id}
            onValueChange={onSelect}
          >
            <DropdownMenuRadioItem
              key={`active-${active.scope_id}`}
              value={active.scope_id}
              className="menu-item"
              data-testid={
                resultsComplete ? "active-nonmatching-space" : undefined
              }
            >
              <span className="min-w-0">
                <span className="block truncate" title={active.title}>
                  {active.title}
                </span>
                <small className="block break-all text-muted-foreground">
                  {active.scope_id}
                </small>
              </span>
            </DropdownMenuRadioItem>
          </DropdownMenuRadioGroup>
          <DropdownMenuSeparator className="menu-separator" />
        </>
      )}
      {isSearching && (
        <div
          role="presentation"
          className="px-3 pt-1 pb-0.5 text-[11px] text-muted-foreground"
        >
          {isZh ? "搜索结果" : "Matching spaces"}
        </div>
      )}
      <DropdownMenuRadioGroup
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
      >
        {choices.map((scope) => (
          <DropdownMenuRadioItem
            key={scope.scope_id}
            value={scope.scope_id}
            data-scope-id={scope.scope_id}
            className="menu-item"
          >
            <span className="min-w-0">
              <span className="block truncate" title={scope.title}>
                {scope.title}
              </span>
              {!preview && (
                <small className="block break-all text-muted-foreground">
                  {scope.scope_id}
                </small>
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
      {!preview && list && loading && !page && error == null && (
        <DropdownMenuItem disabled>
          {messages[language].loadingScopes}
        </DropdownMenuItem>
      )}
      {isSearching && !loading && error == null && choices.length === 0 && (
        <DropdownMenuItem disabled>
          {isZh ? "没有匹配的记忆空间" : "No matching spaces"}
        </DropdownMenuItem>
      )}
      {(restart || nextCursor) && (
        <DropdownMenuItem
          ref={paginationRef}
          disabled={paginationPending}
          aria-busy={paginationPending}
          onSelect={(event) => {
            event.preventDefault();
            if (paginationPending) return;
            setPaginationPending(true);
            setRequest((previous) => ({
              ...previous,
              cursor: restart ? null : (nextCursor ?? null),
              attempt: previous.attempt + 1,
              isRestartAttempt: restart,
            }));
          }}
        >
          {restart
            ? messages[language].restartScopeSearch
            : isZh
              ? "加载更多空间"
              : "Load more spaces"}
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
      {showRetry && (
        <DropdownMenuItem
          className="menu-item"
          onSelect={(event) => {
            event.preventDefault();
            searchInputRef.current?.focus();
            setError(null);
            setLoading(true);
            setRequest((previous) => ({
              ...previous,
              attempt: previous.attempt + 1,
            }));
          }}
        >
          {isZh ? "重试" : "Retry"}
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
              {isZh ? "重命名当前空间" : "Rename current space"}
            </DropdownMenuItem>
          )}
          {canCreate && (
            <DropdownMenuItem
              className="menu-item context-menu-action"
              onSelect={onCreate}
            >
              <Plus aria-hidden="true" />
              {isZh ? "创建记忆空间" : "Create memory space"}
            </DropdownMenuItem>
          )}
        </>
      )}
    </div>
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
