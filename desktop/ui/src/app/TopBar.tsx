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

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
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
import { Input, InputIcon } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Check, ChevronsUpDown, Pencil, Plus, Search } from "lucide-react";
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
  const [deniedListSession, setDeniedListSession] = useState<string | null>(
    null,
  );
  const [exactScopeGeneration, setExactScopeGeneration] = useState<
    number | null
  >(null);
  const wrap = useRef<HTMLDivElement>(null);
  const scopeTrigger = useRef<HTMLButtonElement>(null);
  const openingScopeDialog = useRef(false);
  const scopeSelectionPending = useRef(false);
  const active = state?.active;
  const activeProfile = state?.profiles.find(
    (profile) => profile.id === active?.connectionId,
  );
  const hasService = !!activeProfile;
  // Discovery and listing both require server.observe.
  const canListSpaces =
    active?.report.discovery?.status !== "denied" &&
    canAttemptOperation(active?.report, "list_scopes");
  const listSessionKey = active
    ? `${active.connectionId}:${active.report.revision}:${active.report.checkedAt}`
    : null;
  const currentListSession = useRef(listSessionKey);
  currentListSession.current = listSessionKey;
  const listForbidden =
    !preview && listSessionKey !== null && deniedListSession === listSessionKey;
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

  // The trigger is disabled while the selection is pending, so the menu
  // cannot return focus to it on close.
  useEffect(() => {
    if (contextPending || !scopeSelectionPending.current) return;
    scopeSelectionPending.current = false;
    if (document.activeElement === document.body) scopeTrigger.current?.focus();
  }, [contextPending]);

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
                  aria-label={t.spaceListLabel}
                  className="context-menu min-w-[260px] max-w-[360px]"
                  onEscapeKeyDown={(event) => {
                    if (event.isComposing) event.preventDefault();
                  }}
                  onCloseAutoFocus={(event) => {
                    if (openingScopeDialog.current) {
                      event.preventDefault();
                      openingScopeDialog.current = false;
                    }
                  }}
                >
                  <ScopeMenu
                    key={`${listSessionKey}:${active.generation}`}
                    active={active.scope}
                    generation={active.generation}
                    canList={canListSpaces}
                    listForbidden={listForbidden}
                    canCreate={canCreateSpace && !!onCreateScope}
                    canRename={canUpdateSpace && !!onRenameScope}
                    preview={preview}
                    language={language}
                    onState={onState}
                    onDismiss={() => {
                      setOpen(null);
                      scopeTrigger.current?.focus();
                    }}
                    onListForbidden={() => {
                      if (currentListSession.current === listSessionKey) {
                        setDeniedListSession(listSessionKey);
                      }
                    }}
                    onSelect={(scopeId) => {
                      setOpen(null);
                      if (scopeId === active.scope?.scope_id) return;
                      scopeSelectionPending.current = true;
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

const SCOPE_SEARCH_DEBOUNCE_MS = 200;
const MAX_SCOPE_QUERY_LENGTH = 256;
const SCOPE_MENU_CONTROLS =
  'input, [role^="menuitem"]:not([aria-disabled="true"]):not(:disabled)';

type ScopeQueryState = {
  query: string;
  items: ScopeDescriptor[];
  nextCursor: string | null;
  loaded: boolean;
  loading: boolean;
  loadingMore: boolean;
  error: unknown;
  restartRequired: boolean;
};

function createScopeQueryState(
  query: string,
  loading: boolean,
): ScopeQueryState {
  return {
    query,
    items: [],
    nextCursor: null,
    loaded: false,
    loading,
    loadingMore: false,
    error: null,
    restartRequired: false,
  };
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

function ScopeOption({
  scope,
  preview,
}: {
  scope: ScopeDescriptor;
  preview: boolean;
}) {
  return (
    <DropdownMenuRadioItem
      value={scope.scope_id}
      className="menu-item min-w-0 [overflow-wrap:anywhere]"
      aria-label={preview ? scope.title : `${scope.title} ${scope.scope_id}`}
    >
      {scope.title}
      {!preview && (
        <small className="meta break-all [font-family:var(--pc-font-mono)]">
          {scope.scope_id}
        </small>
      )}
    </DropdownMenuRadioItem>
  );
}

function ScopeMenu({
  active,
  generation,
  canList,
  listForbidden,
  canCreate,
  canRename,
  preview,
  language,
  onState,
  onDismiss,
  onListForbidden,
  onSelect,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  canList: boolean;
  listForbidden: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  onState?: (state: DesktopState) => void;
  onDismiss: () => void;
  onListForbidden: () => void;
  onSelect: (scopeId: string) => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const listing = !preview && canList && !listForbidden;
  const showSearch = preview || listing;
  const [queryState, setQueryState] = useState<ScopeQueryState>(() =>
    createScopeQueryState("", listing),
  );
  const isSearching = showSearch && queryState.query.length > 0;

  const menuRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);
  const focusAfterLoad = useRef<number | null>(null);
  const onStateRef = useRef(onState);
  onStateRef.current = onState;
  const requestIdRef = useRef(0);
  const inFlightRef = useRef(false);
  const debounceTimerRef = useRef<number | null>(null);

  function clearDebounce() {
    if (debounceTimerRef.current !== null) {
      window.clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }

  function cancelInFlight() {
    clearDebounce();
    requestIdRef.current++;
    if (inFlightRef.current) {
      void desktopApi.cancelScopes(generation).catch(() => {});
    }
    inFlightRef.current = false;
  }

  function runFetch(
    query: string,
    cursor: string | null,
    mode: "replace" | "append" | "restart",
  ) {
    if (!listing) return;
    clearDebounce();
    const token = ++requestIdRef.current;
    inFlightRef.current = true;
    void desktopApi.scopes(generation, query, cursor).then(
      (next) => {
        if (token !== requestIdRef.current) return;
        inFlightRef.current = false;
        setQueryState({
          query,
          items: appendScopes(
            mode === "append" ? primaryScopes : [],
            next.items,
          ),
          nextCursor: next.next_cursor ?? null,
          loaded: true,
          loading: false,
          loadingMore: false,
          error: null,
          restartRequired: false,
        });
      },
      (reason: unknown) => {
        // A failed read may have retired the connection natively, even when a
        // newer query has superseded it.
        if (onStateRef.current) {
          void refreshConnectionState(onStateRef.current);
        }
        if (token === requestIdRef.current) inFlightRef.current = false;
        const code = connectionErrorCode(reason);
        if (code === "forbidden") {
          clearDebounce();
          onListForbidden();
          return;
        }
        if (token !== requestIdRef.current) return;
        const expired = code === "cursor_expired";
        setQueryState((previous) => ({
          ...previous,
          loading: false,
          loadingMore: false,
          error: reason,
          nextCursor: expired ? null : previous.nextCursor,
          restartRequired:
            expired || (mode === "restart" && previous.restartRequired),
        }));
      },
    );
  }

  useEffect(() => {
    if (!listing) return;
    runFetch(queryState.query, null, "replace");
    return cancelInFlight;
  }, [listing, generation]);

  useLayoutEffect(() => {
    menuRef.current?.querySelector<HTMLElement>(SCOPE_MENU_CONTROLS)?.focus();
  }, [showSearch]);

  function updateSearchQuery(input: HTMLInputElement) {
    if (input.value.length > MAX_SCOPE_QUERY_LENGTH) {
      input.value = Array.from(input.value)
        .slice(0, MAX_SCOPE_QUERY_LENGTH)
        .join("");
    }
    const nextTrimmed = input.value.trim();
    if (nextTrimmed === queryState.query) return;
    focusAfterLoad.current = null;
    setQueryState(createScopeQueryState(nextTrimmed, listing));
    if (!listing) return;
    cancelInFlight();
    debounceTimerRef.current = window.setTimeout(() => {
      debounceTimerRef.current = null;
      runFetch(nextTrimmed, null, "replace");
    }, SCOPE_SEARCH_DEBOUNCE_MS);
  }

  const previewList = preview
    ? appendScopes(previewScopes(language), active ? [active] : [])
    : [];
  const rawScopes = preview
    ? isSearching
      ? previewList.filter((scope) =>
          scope.title.toLowerCase().includes(queryState.query.toLowerCase()),
        )
      : previewList
    : queryState.items;
  // Search matches keep the Server's descriptor so a stale cached title never
  // appears as a match.
  const syncedScopes =
    active && !isSearching
      ? rawScopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : rawScopes;
  const activeInResults =
    !!active &&
    syncedScopes.some((scope) => scope.scope_id === active.scope_id);

  let primaryScopes: ScopeDescriptor[];
  let separateActive: ScopeDescriptor | null = null;
  if (isSearching) {
    primaryScopes = syncedScopes;
    separateActive = active && !activeInResults ? active : null;
  } else if (!preview && !listing) {
    primaryScopes = active ? [active] : [];
  } else {
    primaryScopes =
      active && !activeInResults ? [active, ...syncedScopes] : syncedScopes;
  }

  const hasError = listing && queryState.error != null;
  const canRestart = listing && queryState.restartRequired;
  const canLoadMore = listing && !canRestart && queryState.nextCursor !== null;
  const canRetryInitial =
    hasError && !canRestart && !canLoadMore && !queryState.loaded;
  const isLoadingInitial = listing && queryState.loading;
  const isEmpty =
    !isLoadingInitial &&
    !hasError &&
    (preview || (listing && queryState.loaded)) &&
    primaryScopes.length === 0;
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  function focusResult(index: number) {
    const results = resultsRef.current?.querySelectorAll<HTMLElement>(
      '[role="menuitemradio"]',
    );
    (
      results?.[index < 0 ? results.length - 1 : index] ??
      searchInputRef.current
    )?.focus();
  }

  useLayoutEffect(() => {
    if (queryState.loading || queryState.loadingMore) return;
    const index = focusAfterLoad.current;
    focusAfterLoad.current = null;
    if (index !== null && !queryState.error) focusResult(index);
  }, [queryState]);

  function handleKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.defaultPrevented) return;
    const inSearch = event.target === searchInputRef.current;
    if (event.nativeEvent.isComposing || (inSearch && event.key.length === 1)) {
      event.stopPropagation();
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      onDismiss();
      return;
    }
    if (inSearch && event.key === "Enter") {
      event.preventDefault();
      if (debounceTimerRef.current !== null) {
        runFetch(queryState.query, null, "replace");
      } else if (isSearching && !isLoadingInitial && !hasError) {
        if (primaryScopes.length === 1) onSelect(primaryScopes[0].scope_id);
        else if (primaryScopes.length > 1) focusResult(0);
      }
      return;
    }
    if (
      inSearch &&
      isSearching &&
      !hasError &&
      (event.key === "ArrowDown" || event.key === "ArrowUp")
    ) {
      event.preventDefault();
      const index = event.key === "ArrowDown" ? 0 : -1;
      if (isLoadingInitial) focusAfterLoad.current = index;
      else focusResult(index);
      return;
    }
    if (!["Tab", "ArrowDown", "ArrowUp"].includes(event.key)) return;
    const controls = Array.from(
      event.currentTarget.querySelectorAll<HTMLElement>(SCOPE_MENU_CONTROLS),
    );
    const index = controls.indexOf(event.target as HTMLElement);
    const backwards =
      event.key === "ArrowUp" || (event.key === "Tab" && event.shiftKey);
    event.preventDefault();
    controls.at((index + (backwards ? -1 : 1)) % controls.length)?.focus();
  }

  return (
    <div
      ref={menuRef}
      onKeyDown={handleKeyDown}
      onFocus={() => {
        focusAfterLoad.current = null;
      }}
    >
      {showSearch && (
        <label className="scope-switcher-search">
          <span className="sr-only">{t.searchSpacesPlaceholder}</span>
          <InputIcon>
            <Search />
          </InputIcon>
          <Input
            ref={searchInputRef}
            type="text"
            adornment="leading"
            defaultValue={queryState.query}
            autoComplete="off"
            spellCheck={false}
            placeholder={t.searchSpacesPlaceholder}
            onChange={(event) => updateSearchQuery(event.currentTarget)}
          />
        </label>
      )}
      <DropdownMenuRadioGroup
        asChild
        value={active?.scope_id ?? ""}
        onValueChange={onSelect}
      >
        <div
          ref={resultsRef}
          role="group"
          aria-label={isSearching ? t.spaceSearchMatches : t.spaceListLabel}
        >
          {primaryScopes.map((scope) => (
            <ScopeOption key={scope.scope_id} scope={scope} preview={preview} />
          ))}
          {isEmpty && (
            <div className="scope-switcher-note" role="status">
              {isSearching ? t.noMatchingSpaces : t.noAccessibleSpaces}
            </div>
          )}
        </div>
      </DropdownMenuRadioGroup>
      {!preview && !canList && (
        <div className="scope-switcher-note" role="status">
          {t.spaceListPermissionUnavailable}
        </div>
      )}
      {!preview && canList && listForbidden && (
        <div className="scope-switcher-note" role="alert">
          {connectionError({ code: "forbidden" }, language)}
        </div>
      )}
      {hasError && (
        <div className="scope-switcher-note" role="alert">
          {connectionError(queryState.error, language)}
        </div>
      )}
      {isLoadingInitial && (
        <div className="scope-switcher-note" role="status">
          {t.loadingScopes}
        </div>
      )}
      {canRetryInitial && (
        <DropdownMenuItem
          className="menu-item"
          onSelect={(event) => {
            event.preventDefault();
            searchInputRef.current?.focus();
            setQueryState((previous) => ({
              ...previous,
              loading: true,
              error: null,
            }));
            runFetch(queryState.query, null, "replace");
          }}
        >
          {t.retrySpaceSearch}
        </DropdownMenuItem>
      )}
      {(canRestart || canLoadMore) && (
        <DropdownMenuItem
          className="menu-item"
          disabled={queryState.loadingMore}
          aria-busy={queryState.loadingMore}
          onSelect={(event) => {
            event.preventDefault();
            if (queryState.loadingMore) return;
            focusAfterLoad.current = canRestart ? 0 : primaryScopes.length;
            setQueryState((previous) => ({
              ...previous,
              loadingMore: true,
              error: null,
            }));
            if (canRestart) runFetch(queryState.query, null, "restart");
            else runFetch(queryState.query, queryState.nextCursor, "append");
          }}
        >
          {canRestart
            ? t.restartScopeSearch
            : language === "zh"
              ? "加载更多空间"
              : "Load more spaces"}
        </DropdownMenuItem>
      )}
      {separateActive && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          <div className="scope-switcher-note" aria-hidden="true">
            {t.currentSpaceSection}
          </div>
          <DropdownMenuRadioGroup
            asChild
            value={separateActive.scope_id}
            onValueChange={onSelect}
          >
            <div role="group" aria-label={t.currentSpaceSection}>
              <ScopeOption scope={separateActive} preview={preview} />
            </div>
          </DropdownMenuRadioGroup>
        </>
      )}
      {onSelectById && (
        <>
          <DropdownMenuSeparator className="menu-separator" />
          <DropdownMenuItem className="menu-item" onSelect={onSelectById}>
            {t.selectScopeById}
          </DropdownMenuItem>
        </>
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
