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
  useRef,
  useState,
  type KeyboardEvent,
  type RefObject,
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
import { Input, InputIcon } from "@/components/ui/input";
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
  const scopeSearchInput = useRef<HTMLInputElement>(null);
  const scopeMenuContent = useRef<HTMLDivElement>(null);
  const autoFocusScopeSearch = useRef(false);
  const composingScopeSearch = useRef(false);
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
                onOpenChange={(nextOpen) => {
                  autoFocusScopeSearch.current = nextOpen;
                  if (!nextOpen) composingScopeSearch.current = false;
                  setOpen(nextOpen ? "scope" : null);
                }}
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
                  ref={scopeMenuContent}
                  align="start"
                  className="context-menu scope-menu min-w-[280px] max-w-[min(380px,calc(100vw-32px))]"
                  onFocus={(event) => {
                    if (
                      autoFocusScopeSearch.current &&
                      canListSpaces &&
                      !preview &&
                      scopeSearchInput.current &&
                      !scopeSearchInput.current.disabled
                    ) {
                      autoFocusScopeSearch.current = false;
                      // DropdownMenuContent omits onOpenAutoFocus/onEntryFocus;
                      // preventDefault cancels Radix RovingFocusGroup's composed
                      // onFocus entry handler so keyboard open stays on the input.
                      event.preventDefault();
                      if (event.target !== scopeSearchInput.current) {
                        scopeSearchInput.current.focus();
                      }
                    }
                  }}
                  onEscapeKeyDown={(event) => {
                    if (composingScopeSearch.current || event.isComposing) {
                      event.preventDefault();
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
                    key={`${active.connectionId}:${active.generation}`}
                    active={active.scope}
                    generation={active.generation}
                    canList={canListSpaces}
                    open={open === "scope"}
                    canCreate={canCreateSpace && !!onCreateScope}
                    canRename={canUpdateSpace && !!onRenameScope}
                    preview={preview}
                    language={language}
                    searchInputRef={scopeSearchInput}
                    menuContentRef={scopeMenuContent}
                    composingRef={composingScopeSearch}
                    onState={onState}
                    onClose={() => setOpen(null)}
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

const SCOPE_SEARCH_DEBOUNCE_MS = 150;
const SCOPE_SEARCH_MAX_LENGTH = 256;

type ScopeListRequest = {
  query: string;
  cursor: string | null;
  attempt: number;
};

type ScopeResultPage = {
  query: string;
  items: ScopeDescriptor[];
  nextCursor: string | null;
};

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

function getFocusableMenuItems(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      '[role="menuitemradio"], [role="menuitem"]',
    ),
  ).filter(
    (element) =>
      !element.hasAttribute("disabled") &&
      !element.hasAttribute("data-disabled") &&
      element.getAttribute("aria-disabled") !== "true",
  );
}

function ScopeMenu({
  active,
  generation,
  canList,
  open,
  canCreate,
  canRename,
  preview,
  language,
  searchInputRef,
  menuContentRef,
  composingRef,
  onState,
  onClose,
  onSelect,
  onSelectById,
  onCreate,
  onRename,
}: {
  active: ScopeDescriptor | null;
  generation: number;
  canList: boolean;
  open: boolean;
  canCreate: boolean;
  canRename: boolean;
  preview: boolean;
  language: Language;
  searchInputRef: RefObject<HTMLInputElement | null>;
  menuContentRef: RefObject<HTMLDivElement | null>;
  composingRef: RefObject<boolean>;
  onState?: (state: DesktopState) => void;
  onClose: () => void;
  onSelect: (scopeId: string) => void;
  onSelectById?: () => void;
  onCreate: () => void;
  onRename: (scope: ScopeDescriptor) => void;
}) {
  const t = messages[language];
  const [searchInput, setSearchInput] = useState("");
  const [committedInput, setCommittedInput] = useState("");
  const [request, setRequest] = useState<ScopeListRequest>({
    query: "",
    cursor: null,
    attempt: 1,
  });
  const [page, setPage] = useState<ScopeResultPage>();
  const [pending, setPending] = useState(() => open && canList && !preview);
  const [restarting, setRestarting] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [listForbidden, setListForbidden] = useState(false);

  const debounceTimerRef = useRef<number | null>(null);
  const requestSeqRef = useRef(0);

  function cancelPendingDebounce() {
    if (debounceTimerRef.current !== null) {
      window.clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }

  function dispatchRequest(
    query: string,
    cursor: string | null,
    nextRestarting = false,
  ) {
    cancelPendingDebounce();
    requestSeqRef.current += 1;
    setRestarting(nextRestarting);
    setError(null);
    setPending(true);
    setRequest((prev) => ({
      query,
      cursor,
      attempt: prev.attempt + 1,
    }));
  }

  useEffect(() => {
    return () => {
      cancelPendingDebounce();
      requestSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    if (!open || !canList || preview || listForbidden) return;
    const seq = ++requestSeqRef.current;
    const { query, cursor } = request;
    let current = true;
    let settled = false;
    setError(null);
    setPending(true);
    void desktopApi.scopes(generation, query, cursor).then(
      (next) => {
        settled = true;
        if (!current || seq !== requestSeqRef.current) return;
        setPage((previous) => {
          const items =
            cursor && previous && previous.query === query
              ? appendScopes(previous.items, next.items)
              : appendScopes([], next.items);
          return {
            query,
            items,
            nextCursor: next.next_cursor ?? null,
          };
        });
        setRestarting(false);
        setPending(false);
      },
      (reason: unknown) => {
        settled = true;
        if (!current || seq !== requestSeqRef.current) return;
        if (connectionErrorCode(reason) === "forbidden") {
          setListForbidden(true);
        }
        setError(reason);
        setPending(false);
        if (onState) void refreshConnectionState(onState);
      },
    );
    return () => {
      current = false;
      if (!settled) {
        void desktopApi.cancelScopes(generation).catch(() => undefined);
      }
    };
  }, [canList, generation, listForbidden, onState, open, preview, request]);

  const activeQuery = committedInput.trim();
  const isSearching = activeQuery.length > 0;
  const hasCurrentPage = page !== undefined && page.query === activeQuery;
  const isDebouncing = activeQuery !== request.query;
  const visibleError = isDebouncing ? null : error;
  const isPermissionError =
    listForbidden || connectionErrorCode(visibleError) === "forbidden";
  const isCursorExpired =
    connectionErrorCode(visibleError) === "cursor_expired";
  const showRestart = !isPermissionError && (isCursorExpired || restarting);
  const nextCursor = hasCurrentPage ? page.nextCursor : null;
  const showLoadMore = !isPermissionError && !showRestart && !!nextCursor;
  const showRetry =
    !isPermissionError && !showRestart && !showLoadMore && visibleError != null;
  const paginationPending = pending && (request.cursor !== null || restarting);

  const serverScopes = preview
    ? previewScopes(language)
    : hasCurrentPage
      ? page.items
      : [];

  let choices: ScopeDescriptor[];
  let showSeparateActive = false;
  if (isSearching) {
    choices = active
      ? serverScopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : serverScopes;
    showSeparateActive =
      !!active && !choices.some((scope) => scope.scope_id === active.scope_id);
  } else if (active) {
    choices = serverScopes.some((scope) => scope.scope_id === active.scope_id)
      ? serverScopes.map((scope) =>
          scope.scope_id === active.scope_id ? active : scope,
        )
      : [active, ...serverScopes];
  } else {
    choices = serverScopes;
  }

  const showSearchBox = canList && !preview;
  const showMissingListPermission = !preview && !canList;
  const showLoading =
    !preview &&
    canList &&
    open &&
    !isPermissionError &&
    visibleError == null &&
    (pending || isDebouncing) &&
    !hasCurrentPage;
  const showEmpty =
    !preview &&
    canList &&
    open &&
    !isPermissionError &&
    visibleError == null &&
    !pending &&
    !isDebouncing &&
    hasCurrentPage &&
    (isSearching ? choices.length === 0 : serverScopes.length === 0 && !active);
  const showRename = !!active && canRename;
  const showActions = showRename || canCreate;

  function handleSearchChange(nextValue: string) {
    setSearchInput(nextValue);
    if (composingRef.current) return;
    setCommittedInput(nextValue);
    if (!canList || preview || listForbidden) return;
    const normalized = nextValue.trim();
    cancelPendingDebounce();
    if (normalized === request.query) {
      return;
    }
    debounceTimerRef.current = window.setTimeout(() => {
      debounceTimerRef.current = null;
      setRestarting(false);
      setRequest((prev) => ({
        query: normalized,
        cursor: null,
        attempt: prev.attempt + 1,
      }));
    }, SCOPE_SEARCH_DEBOUNCE_MS);
  }

  function clearSearch() {
    setSearchInput("");
    setCommittedInput("");
    if (canList && !preview && !listForbidden) {
      dispatchRequest("", null, false);
    }
    searchInputRef.current?.focus();
  }

  function focusMenuItem(position: "first" | "last") {
    const items = getFocusableMenuItems(menuContentRef.current);
    if (items.length === 0) return;
    const target = position === "first" ? items[0] : items[items.length - 1];
    target.focus();
  }

  function handleSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (
      event.nativeEvent.isComposing ||
      event.nativeEvent.keyCode === 229 ||
      event.key === "Process" ||
      composingRef.current
    ) {
      event.stopPropagation();
      return;
    }
    if (event.key === "Escape") {
      return;
    }
    if (event.key === "Tab") {
      if (!event.shiftKey && searchInput.length > 0 && !listForbidden) {
        // Stop Radix MenuContent from swallowing Tab so the clear button stays reachable.
        event.stopPropagation();
      }
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      focusMenuItem("first");
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      focusMenuItem("last");
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      if (!canList || preview || listForbidden) return;
      if (isDebouncing) {
        dispatchRequest(activeQuery, null, false);
        return;
      }
      if (!pending && visibleError == null && hasCurrentPage) {
        if (choices.length === 1) {
          onSelect(choices[0].scope_id);
          onClose();
        } else if (choices.length > 1) {
          focusMenuItem("first");
        }
      }
      return;
    }
    event.stopPropagation();
  }

  function handleClearButtonKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    if (event.key === "Escape") return;
    if (event.key === "Tab") {
      if (event.shiftKey) {
        event.stopPropagation();
      }
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      focusMenuItem("first");
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      focusMenuItem("last");
      return;
    }
    event.stopPropagation();
  }

  function handleListKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowUp") return;
    if (!showSearchBox || listForbidden || !searchInputRef.current) return;
    const items = getFocusableMenuItems(menuContentRef.current);
    if (items.length > 0 && document.activeElement === items[0]) {
      event.preventDefault();
      event.stopPropagation();
      searchInputRef.current.focus();
    }
  }

  return (
    <>
      {showSearchBox && (
        <div className="scope-menu-search">
          <div className="scope-menu-search-field">
            <InputIcon>
              <Search />
            </InputIcon>
            <Input
              ref={searchInputRef}
              type="text"
              adornment="both"
              value={searchInput}
              disabled={listForbidden}
              maxLength={SCOPE_SEARCH_MAX_LENGTH}
              autoComplete="off"
              spellCheck={false}
              aria-label={t.searchScopesLabel}
              placeholder={t.searchScopesPlaceholder}
              onChange={(event) => handleSearchChange(event.target.value)}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={(event) => {
                composingRef.current = false;
                handleSearchChange(event.currentTarget.value);
              }}
              onKeyDown={handleSearchKeyDown}
            />
            {searchInput.length > 0 && !listForbidden && (
              <Button
                type="button"
                variant="field-icon"
                size="icon-sm"
                className="scope-menu-search-clear"
                aria-label={t.clearScopeSearch}
                onClick={clearSearch}
                onKeyDown={handleClearButtonKeyDown}
              >
                <X aria-hidden="true" />
              </Button>
            )}
          </div>
        </div>
      )}
      <div className="scope-menu-list" onKeyDown={handleListKeyDown}>
        {choices.length > 0 && (
          <DropdownMenuRadioGroup
            value={active?.scope_id ?? ""}
            onValueChange={onSelect}
          >
            {choices.map((scope) => (
              <DropdownMenuRadioItem
                key={scope.scope_id}
                value={scope.scope_id}
                className="menu-item scope-menu-item"
              >
                <span className="min-w-0">
                  <span className="scope-menu-item-title" title={scope.title}>
                    {scope.title}
                  </span>
                  {!preview && (
                    <small
                      className="scope-menu-item-id"
                      title={scope.scope_id}
                    >
                      {scope.scope_id}
                    </small>
                  )}
                </span>
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        )}
        {showMissingListPermission && (
          <div className="scope-menu-status" role="status">
            {t.scopeListPermissionUnavailable}
          </div>
        )}
        {visibleError != null && (
          <DropdownMenuItem
            disabled
            className="scope-menu-status scope-menu-error"
          >
            {connectionError(visibleError, language)}
          </DropdownMenuItem>
        )}
        {showLoading && (
          <DropdownMenuItem disabled className="scope-menu-status">
            {isSearching ? t.searchingScopes : t.loadingScopes}
          </DropdownMenuItem>
        )}
        {showEmpty && (
          <div className="scope-menu-empty" role="status" aria-live="polite">
            {isSearching ? t.noMatchingScopes : t.noAccessibleScopes}
          </div>
        )}
        {showRetry && (
          <DropdownMenuItem
            className="menu-item"
            disabled={pending}
            aria-busy={pending}
            onSelect={(event) => {
              event.preventDefault();
              if (pending) return;
              dispatchRequest(activeQuery, null, false);
            }}
          >
            {t.retryScopeSearch}
          </DropdownMenuItem>
        )}
        {(showRestart || showLoadMore) && (
          <DropdownMenuItem
            className="menu-item"
            disabled={paginationPending}
            aria-busy={paginationPending}
            onSelect={(event) => {
              event.preventDefault();
              if (paginationPending) return;
              dispatchRequest(
                activeQuery,
                showRestart ? null : (nextCursor ?? null),
                showRestart,
              );
            }}
          >
            {showRestart
              ? t.restartScopeSearch
              : language === "zh"
                ? "加载更多空间"
                : "Load more spaces"}
          </DropdownMenuItem>
        )}
        {showSeparateActive && active && (
          <>
            <DropdownMenuSeparator className="menu-separator" />
            <div
              className="scope-menu-current"
              role="group"
              aria-label={t.currentSpaceSection}
            >
              <span className="scope-menu-section-label">
                {t.currentSpaceSection}
              </span>
              <div className="scope-menu-current-item">
                <span className="min-w-0">
                  <span className="scope-menu-item-title" title={active.title}>
                    {active.title}
                  </span>
                  {!preview && (
                    <small
                      className="scope-menu-item-id"
                      title={active.scope_id}
                    >
                      {active.scope_id}
                    </small>
                  )}
                </span>
                <Check
                  className="scope-menu-current-check"
                  aria-label={language === "zh" ? "当前" : "Active"}
                />
              </div>
            </div>
          </>
        )}
        {onSelectById && (
          <>
            {(choices.length > 0 ||
              canList ||
              showMissingListPermission ||
              showSeparateActive) && (
              <DropdownMenuSeparator className="menu-separator" />
            )}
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
