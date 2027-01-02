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
import type { DesktopState, ScopeDescriptor } from "../generated/ipc";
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
                  className="context-menu scope-switcher-menu min-w-[280px] max-w-[380px]"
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
                    canList={canListSpaces}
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
                    onClose={() => {
                      setOpen(null);
                      window.requestAnimationFrame(() => {
                        scopeTrigger.current?.focus();
                      });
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

type ScopeSearchRequest = {
  query: string;
  cursor: string | null;
  attempt: number;
};

type ScopeSearchResults = {
  query: string;
  items: ScopeDescriptor[];
  nextCursor: string | null;
};

const SCOPE_SEARCH_DEBOUNCE_MS = 150;

function ScopeOptionItem({
  scope,
  preview,
}: {
  scope: ScopeDescriptor;
  preview: boolean;
}) {
  return (
    <DropdownMenuRadioItem
      value={scope.scope_id}
      className="menu-item scope-menu-item"
    >
      <span className="min-w-0">
        <span className="scope-option-title" title={scope.title}>
          {scope.title}
        </span>
        {!preview && (
          <small className="scope-option-id" title={scope.scope_id}>
            {scope.scope_id}
          </small>
        )}
      </span>
    </DropdownMenuRadioItem>
  );
}

function ScopeMenu({
  active,
  generation,
  canList,
  list,
  canCreate,
  canRename,
  preview,
  language,
  onState,
  onSelect,
  onClose,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  canList: boolean;
  list: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
  onSelect: (scopeId: string) => void;
  onClose: () => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const [rawQuery, setRawQuery] = useState("");
  const searchQuery = rawQuery.trim();
  const [request, setRequest] = useState<ScopeSearchRequest>({
    query: "",
    cursor: null,
    attempt: 0,
  });
  const [loading, setLoading] = useState(false);
  const [paginationPending, setPaginationPending] = useState(false);
  const [restarting, setRestarting] = useState(false);
  const [results, setResults] = useState<ScopeSearchResults | null>(null);
  const [error, setError] = useState<unknown>(null);

  const requestIdRef = useRef(0);
  const discardedRequestRef = useRef(false);
  const currentContextRef = useRef({ generation, query: searchQuery });
  currentContextRef.current = { generation, query: searchQuery };
  const searchInputRef = useRef<HTMLInputElement>(null);
  const menuWrapRef = useRef<HTMLDivElement>(null);
  const isComposingRef = useRef(false);

  const showSearch = canList || preview;

  useEffect(() => {
    if (showSearch) {
      searchInputRef.current?.focus();
    }
  }, [showSearch]);

  useEffect(() => {
    if (!list || preview) return;
    if (searchQuery === request.query && !discardedRequestRef.current) return;
    setError(null);
    setPaginationPending(false);
    setRestarting(false);
    if (searchQuery === "") {
      discardedRequestRef.current = false;
      setRequest((prev) => ({
        query: "",
        cursor: null,
        attempt: prev.attempt + 1,
      }));
      return;
    }
    const timer = window.setTimeout(() => {
      discardedRequestRef.current = false;
      setRequest((prev) => ({
        query: searchQuery,
        cursor: null,
        attempt: prev.attempt + 1,
      }));
    }, SCOPE_SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [list, preview, searchQuery, request.query]);

  useEffect(() => {
    if (!list || preview) return;
    let activeEffect = true;
    const requestId = ++requestIdRef.current;
    discardedRequestRef.current = false;
    const reqGeneration = generation;
    const reqQuery = request.query;
    const reqCursor = request.cursor;
    setError(null);
    if (reqCursor == null) {
      setLoading(true);
    }
    void desktopApi.scopes(reqGeneration, reqQuery, reqCursor).then(
      (next) => {
        if (
          !activeEffect ||
          requestId !== requestIdRef.current ||
          reqGeneration !== currentContextRef.current.generation ||
          reqQuery !== currentContextRef.current.query
        ) {
          if (
            activeEffect &&
            requestId === requestIdRef.current &&
            reqGeneration === currentContextRef.current.generation &&
            reqQuery !== currentContextRef.current.query &&
            reqCursor == null
          ) {
            discardedRequestRef.current = true;
          }
          return;
        }
        setResults((previous) => {
          const items =
            reqCursor && previous && previous.query === reqQuery
              ? appendScopes(previous.items, next.items)
              : appendScopes([], next.items);
          return {
            query: reqQuery,
            items,
            nextCursor: next.next_cursor ?? null,
          };
        });
        setLoading(false);
        setPaginationPending(false);
        setRestarting(false);
      },
      (reason: unknown) => {
        if (
          !activeEffect ||
          requestId !== requestIdRef.current ||
          reqGeneration !== currentContextRef.current.generation ||
          reqQuery !== currentContextRef.current.query
        ) {
          if (
            activeEffect &&
            requestId === requestIdRef.current &&
            reqGeneration === currentContextRef.current.generation &&
            reqQuery !== currentContextRef.current.query &&
            reqCursor == null
          ) {
            discardedRequestRef.current = true;
          }
          return;
        }
        setError(reason);
        setLoading(false);
        setPaginationPending(false);
        if (connectionErrorCode(reason) === "cursor_expired") {
          setRestarting(true);
        }
        if (onState) void refreshConnectionState(onState);
      },
    );
    return () => {
      activeEffect = false;
    };
  }, [request, generation, list, onState, preview]);

  const hasSearchQuery = searchQuery.length > 0;
  const isQueryPending =
    !preview && list && (searchQuery !== request.query || loading);
  const currentResults =
    !preview && results?.query === searchQuery ? results : null;
  const nextCursor = currentResults?.nextCursor ?? null;
  const errorCode = connectionErrorCode(error);
  const restart =
    errorCode === "cursor_expired" ||
    (restarting &&
      request.cursor === null &&
      (paginationPending || error != null));
  const canRetryPageOne =
    !preview &&
    list &&
    !isQueryPending &&
    !restart &&
    error != null &&
    errorCode !== "forbidden" &&
    currentResults == null;

  const matchedScopes = preview
    ? previewScopes(language).filter(
        (scope) =>
          !hasSearchQuery ||
          scope.title.toLowerCase().includes(searchQuery.toLowerCase()),
      )
    : (currentResults?.items ?? []);

  const activeMatchesSearch =
    !!active &&
    matchedScopes.some((scope) => scope.scope_id === active.scope_id);
  const separateActiveScope =
    hasSearchQuery && active && !activeMatchesSearch ? active : null;

  let choices: ScopeDescriptor[];
  if (hasSearchQuery) {
    choices = matchedScopes.map((scope) =>
      active && scope.scope_id === active.scope_id ? active : scope,
    );
  } else if (active) {
    choices = activeMatchesSearch
      ? matchedScopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : [active, ...matchedScopes];
  } else {
    choices = matchedScopes;
  }

  const showEmptySearch =
    hasSearchQuery &&
    !isQueryPending &&
    error == null &&
    (preview || currentResults != null) &&
    choices.length === 0;
  const showEmptyList =
    !hasSearchQuery &&
    !preview &&
    list &&
    !isQueryPending &&
    error == null &&
    currentResults != null &&
    choices.length === 0;
  const showMissingPermission = !preview && !canList;
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  function focusableItems(): HTMLElement[] {
    const container = menuWrapRef.current;
    if (!container) return [];
    return Array.from(
      container.querySelectorAll<HTMLElement>(
        'input:not(:disabled), [role="menuitem"]:not(:disabled):not([aria-disabled="true"]), [role="menuitemradio"]:not(:disabled):not([aria-disabled="true"])',
      ),
    );
  }

  function isImeComposing(event: React.KeyboardEvent): boolean {
    return (
      isComposingRef.current ||
      event.nativeEvent.isComposing ||
      event.keyCode === 229 ||
      event.key === "Process"
    );
  }

  function handleMenuKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (isImeComposing(event)) {
      event.stopPropagation();
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      const items = focusableItems();
      if (items.length === 0) return;
      const currentIndex = items.indexOf(document.activeElement as HTMLElement);
      const nextIndex =
        event.key === "ArrowDown"
          ? currentIndex < 0
            ? 0
            : (currentIndex + 1) % items.length
          : currentIndex <= 0
            ? items.length - 1
            : currentIndex - 1;
      items[nextIndex]?.focus();
    }
  }

  function handleSearchKeyDown(event: React.KeyboardEvent<HTMLInputElement>) {
    if (isImeComposing(event)) {
      event.stopPropagation();
      return;
    }
    if (
      event.key === "ArrowDown" ||
      event.key === "ArrowUp" ||
      event.key === "Escape"
    ) {
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      if (isQueryPending || error != null) return;
      if (choices.length === 1) {
        onSelect(choices[0].scope_id);
        onClose();
      } else if (choices.length > 1) {
        const container = menuWrapRef.current;
        const firstChoice = container?.querySelector<HTMLElement>(
          '[data-scope-match="true"]:not(:disabled)',
        );
        firstChoice?.focus();
      }
      return;
    }
    event.stopPropagation();
  }

  return (
    <div
      ref={menuWrapRef}
      className="scope-menu-container"
      onKeyDown={handleMenuKeyDown}
    >
      {showSearch && (
        <div className="scope-search-box">
          <Search className="scope-search-icon" aria-hidden="true" />
          <input
            ref={searchInputRef}
            type="search"
            className="scope-search-input"
            value={rawQuery}
            placeholder={t.searchSpacesPlaceholder}
            aria-label={t.searchSpacesLabel}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setRawQuery(event.target.value)}
            onCompositionStart={() => {
              isComposingRef.current = true;
            }}
            onCompositionEnd={() => {
              isComposingRef.current = false;
            }}
            onKeyDown={handleSearchKeyDown}
          />
          {rawQuery.length > 0 && (
            <button
              type="button"
              className="scope-search-clear"
              aria-label={t.clearSpaceSearch}
              tabIndex={-1}
              onClick={() => {
                setRawQuery("");
                searchInputRef.current?.focus();
              }}
            >
              <X aria-hidden="true" />
            </button>
          )}
        </div>
      )}
      {separateActiveScope && (
        <>
          <div className="scope-menu-section-label">
            {t.currentSpaceSection}
          </div>
          <DropdownMenuRadioGroup
            value={active?.scope_id ?? ""}
            onValueChange={onSelect}
          >
            <ScopeOptionItem scope={separateActiveScope} preview={preview} />
          </DropdownMenuRadioGroup>
          <DropdownMenuSeparator className="menu-separator" />
          <div className="scope-menu-section-label">
            {t.matchingSpacesSection}
          </div>
        </>
      )}
      <DropdownMenuRadioGroup
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
      >
        {choices.map((scope) => (
          <DropdownMenuRadioItem
            key={scope.scope_id}
            value={scope.scope_id}
            data-scope-match="true"
            className="menu-item scope-menu-item"
          >
            <span className="min-w-0">
              <span className="scope-option-title" title={scope.title}>
                {scope.title}
              </span>
              {!preview && (
                <small className="scope-option-id" title={scope.scope_id}>
                  {scope.scope_id}
                </small>
              )}
            </span>
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
      {showMissingPermission && (
        <DropdownMenuItem disabled>
          {t.spaceListingUnavailable}
        </DropdownMenuItem>
      )}
      {error != null && (
        <DropdownMenuItem disabled>
          {connectionError(error, language)}
        </DropdownMenuItem>
      )}
      {canRetryPageOne && (
        <DropdownMenuItem
          className="menu-item scope-menu-item"
          onSelect={(event) => {
            event.preventDefault();
            setRequest((prev) => ({
              query: searchQuery,
              cursor: null,
              attempt: prev.attempt + 1,
            }));
          }}
        >
          {t.retryScopeSearch}
        </DropdownMenuItem>
      )}
      {isQueryPending && error == null && (
        <DropdownMenuItem disabled>{t.loadingScopes}</DropdownMenuItem>
      )}
      {showEmptySearch && (
        <DropdownMenuItem disabled>
          {t.noMatchingSpaces(searchQuery)}
        </DropdownMenuItem>
      )}
      {showEmptyList && (
        <DropdownMenuItem disabled>{t.noAccessibleSpaces}</DropdownMenuItem>
      )}
      {(restart || nextCursor) && !isQueryPending && (
        <DropdownMenuItem
          className="menu-item scope-menu-item"
          disabled={paginationPending}
          aria-busy={paginationPending}
          onSelect={(event) => {
            event.preventDefault();
            if (paginationPending) return;
            setPaginationPending(true);
            if (restart) setRestarting(true);
            setRequest((prev) => ({
              query: searchQuery,
              cursor: restart ? null : (nextCursor ?? null),
              attempt: prev.attempt + 1,
            }));
          }}
        >
          {restart ? t.restartScopeSearch : t.loadMoreSpaces}
        </DropdownMenuItem>
      )}
      {onSelectById && (
        <>
          {(choices.length > 0 || list || showMissingPermission) && (
            <DropdownMenuSeparator className="menu-separator" />
          )}
          <DropdownMenuItem
            className="menu-item scope-menu-item"
            onSelect={onSelectById}
          >
            {t.selectScopeById}
          </DropdownMenuItem>
        </>
      )}
      {showActions && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          {showRename && active && (
            <DropdownMenuItem
              className="menu-item scope-menu-item context-menu-action"
              onSelect={() => onRename(active)}
            >
              <Pencil aria-hidden="true" />
              {language === "zh" ? "重命名当前空间" : "Rename current space"}
            </DropdownMenuItem>
          )}
          {canCreate && (
            <DropdownMenuItem
              className="menu-item scope-menu-item context-menu-action"
              onSelect={onCreate}
            >
              <Plus aria-hidden="true" />
              {language === "zh" ? "创建记忆空间" : "Create memory space"}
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
